"""API-only client for Madrasati (schools.madrasati.sa) student assignments.

Everything runs over plain HTTPS requests: Microsoft Entra ID sign-in, page
scraping for the IDs the SPA embeds, and the JSON endpoints the site itself
calls. No browser, no WebDriver.

Only the pieces the solver needs are implemented:
  - login()                Microsoft account -> madrasati session cookies
  - subjects()             subject IDs/names from the student home page
  - assignments()          assignment cards for one subject
  - open_assignment()      questions + anti-forgery token for one assignment
  - submit()               POST SolveStudentLectureAssignment, parse the result
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

try:  # Windows certificate store; falls back to certifi when missing.
    import truststore

    truststore.inject_into_ssl()
except Exception:  # pragma: no cover - optional dependency
    pass

log = logging.getLogger("madrasati")

BASE = "https://schools.madrasati.sa"
AAD = "https://login.microsoftonline.com"
CLIENT_ID = "6cc8d488-f7c2-454c-8403-fe16e07c71a5"

# Chrome gets the tenant's desktop-SSO interstitial on a cold session and the
# login page never renders. Firefox is served the normal credential page.
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:141.0) Gecko/20100101 Firefox/141.0"

AUTH_PAGE_IDS = {
    "ConvergedSignIn",
    "ConvergedLogin",
    "KmsiInterrupt",
    "ConvergedError",
    "ConvergedTFA",
    "SasInterrupt",
    "SasStart",
    "ProofUpInterrupt",
}


class AuthError(RuntimeError):
    """Sign-in failed: bad password, MFA challenge, tenant policy, etc."""


class SessionExpired(RuntimeError):
    """The madrasati cookie jar no longer identifies a student."""


# --------------------------------------------------------------------------- #
# dataclasses
# --------------------------------------------------------------------------- #


@dataclass
class Subject:
    subject_id: str
    name: str = ""


@dataclass
class Assignment:
    aaid: str
    subject_id: str
    school_id: str
    uid: str
    published: str
    type: str
    title: str = ""
    due: str = ""
    url: str = ""
    status: str = ""          # site text: منتظر / لم يتم حل الواجب / تم حل الواجب
    available: bool = True    # false when the card says the window is closed
    kind: str = "assignment"  # assignment | exam

    @property
    def solve_url(self) -> str:
        if self.url:
            return self.url
        q = {
            "SchoolId": self.school_id,
            "UId": self.uid,
            "published": self.published,
            "SubjectId": self.subject_id,
            "type": self.type,
        }
        from urllib.parse import urlencode

        if self.kind == "exam":
            return f"{BASE}/Student/Exams/SolveLectureExam/{self.aaid}?{urlencode(q)}"
        return f"{BASE}/Student/Assignments/SolveLectureAssignment/{self.aaid}?{urlencode(q)}"


@dataclass
class Option:
    answer_id: str
    text: str


@dataclass
class Question:
    qid: str
    qtype: str
    instruction: str
    text: str
    options: list[Option] = field(default_factory=list)
    input_kind: str = "radio"  # radio | checkbox | text | order | match
    short_inputs: list[str] = field(default_factory=list)
    # type 3 (matching/ordering) raw material
    items: list[Option] = field(default_factory=list)
    targets: list[Option] = field(default_factory=list)
    # matching slots: (select id, prompt text, options in that select)
    slots: list[tuple[str, str, list[Option]]] = field(default_factory=list)

    def describe(self) -> str:
        head = f"[{self.qid}] type={self.qtype} {self.text[:80]!r}"
        return head + f" options={len(self.options)}"


@dataclass
class AssignmentPage:
    assignment: Assignment
    questions: list[Question]
    csrf: str
    solve_url: str


@dataclass
class SubmissionResult:
    ok: bool
    message: str
    html: str = ""
    url: str = ""
    score: str = ""


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def _config_of(html: str) -> dict[str, Any] | None:
    """Decode the `$Config={...}` blob Entra embeds in its pages."""
    marker = "$Config="
    i = html.find(marker)
    if i < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(html[i + len(marker):])[0]
    except ValueError:
        return None


def _page_id(html: str) -> str | None:
    m = re.search(r'name="PageID" content="([^"]+)"', html)
    return m.group(1) if m else None


def _hidden_form(html: str) -> tuple[str | None, dict[str, str]]:
    """Read the auto-submit form Entra posts back to the relying party."""
    m = re.search(r"<form[^>]+action=\"([^\"]+)\"[^>]*>(.*?)</form>", html, re.S | re.I)
    if not m:
        return None, {}
    action = m.group(1).replace("&amp;", "&")
    fields: dict[str, str] = {}
    for name, value in re.findall(
        r"<input[^>]+name=\"([^\"]+)\"[^>]+value=\"([^\"]*)\"", m.group(2)
    ):
        fields[name] = value.replace("&amp;", "&")
    return action, fields


def _text(node) -> str:
    if node is None:
        return ""
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def _token_from_script(html: str, name: str) -> str:
    m = re.search(r"var\s+" + re.escape(name) + r"\s*=\s*'([^']+)'", html)
    return m.group(1) if m else ""


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #


class Madrasati:
    def __init__(self, email: str, password: str, timeout: int = 45):
        self.email = email.strip()
        self.password = password
        self.timeout = timeout
        self.s = requests.Session()
        # A local proxy (mitm) answers 403 for this host; go direct.
        self.s.trust_env = False
        self.s.headers.update(
            {
                "User-Agent": UA,
                "Accept-Language": "ar,en-US;q=0.8,en;q=0.7",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )
        self.school_id = ""
        self.student_id = ""
        self._home_url = ""
        self._home_html = ""

    # -- auth ------------------------------------------------------------- #

    def login(self) -> None:
        log.info("signing in as %s", self.email)
        r = self.s.get(f"{BASE}/Auth/SignIn", timeout=self.timeout)
        cfg = _config_of(r.text)
        if cfg is None:
            if "/Student/" in r.url:
                self._home_url = r.url
                self._home_html = r.text
                self._load_identity(r.text)
                return
            raise AuthError(f"unexpected authorize page ({r.status_code})")

        page_id = _page_id(r.text)
        if page_id not in AUTH_PAGE_IDS and page_id is not None:
            log.debug("authorize page id %s", page_id)

        sft = cfg.get("sFT", "")
        sctx = cfg.get("sCtx", "")
        canary = cfg.get("canary", "")
        if not sft or not sctx:
            raise AuthError(
                "Entra returned the SSO interstitial instead of a login form; "
                "a non-Chromium user agent is required"
            )

        if not cfg.get("sPOST_Username"):
            self._get_credential_type(sctx, sft, canary, cfg, r.url)

        r = self._post_login(sctx, sft, canary, r.url)
        seen: set[str] = set()
        for _ in range(8):
            pid = _page_id(r.text)
            action, fields = _hidden_form(r.text)
            if action and "id_token" in fields:
                r = self._post_form(action, fields)
                break
            if pid == "KmsiInterrupt":
                r = self._post_kmsi(r)
                continue
            if pid in ("ConvergedTFA", "SasInterrupt", "SasStart", "ProofUpInterrupt"):
                raise AuthError(
                    f"tenant requires interactive verification ({pid}); "
                    "this account cannot be used headless without an MFA cookie"
                )
            if pid in seen:
                raise AuthError(f"login loop at page {pid}")
            seen.add(pid or "")
            break
        else:
            raise AuthError("login did not converge")

        if "/Student/Home" not in r.url and not self._is_student_page(r.text):
            # Some tenants land on "/" and let the app redirect itself.
            r = self.s.get(r.url or BASE, timeout=self.timeout)
        if not self._is_student_page(r.text) and "/Student" not in r.url:
            code = re.search(r'"sErrorCode":"([^"]*)"', r.text)
            raise AuthError(
                "sign-in did not reach the student portal"
                + (f" (AAD error {code.group(1)})" if code else "")
            )
        self._home_url = r.url
        self._home_html = r.text
        self._load_identity(r.text)
        log.info("signed in: school=%s student=%s", self.school_id, self.student_id)

    def _get_credential_type(
        self, sctx: str, sft: str, canary: str, cfg: dict[str, Any], referer: str
    ) -> dict[str, Any]:
        payload = {
            "username": self.email,
            "isOtherIdpSupported": True,
            "checkPhones": False,
            "isRemoteNGCSupported": True,
            "isCookieBannerShown": False,
            "isFidoSupported": True,
            "originalRequest": sctx,
            "country": "SA",
            "forceotclogin": False,
            "isExternalFederationDisallowed": False,
            "isRemoteConnectSupported": False,
            "federationFlags": 0,
            "isSignup": False,
            "flowToken": sft,
            "isAccessPassSupported": True,
        }
        r = self.s.post(
            f"{AAD}/common/GetCredentialType?mkt=en-US",
            json=payload,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json; charset=UTF-8",
                "canary": canary,
                "client-request-id": str(uuid.uuid4()),
                "hpgid": str(cfg.get("hpgid", 0)),
                "hpgact": str(cfg.get("hpgact", 0)),
                "Origin": AAD,
                "Referer": referer,
            },
            timeout=self.timeout,
        )
        try:
            data = r.json()
        except ValueError:
            raise AuthError("GetCredentialType returned non-JSON") from None
        if data.get("IfExistsResult") not in (0, 5, None):
            raise AuthError(f"account not found (IfExistsResult={data.get('IfExistsResult')})")
        cred = data.get("Credentials") or {}
        if cred.get("PrefCredential") not in (None, 1) and not cred.get("HasPassword"):
            raise AuthError("account has no password credential (FIDO/passkey only)")
        return data

    def _post_login(self, sctx: str, sft: str, canary: str, referer: str):
        form = {
            "i13": "0",
            "login": self.email,
            "loginfmt": self.email,
            "type": "11",
            "LoginOptions": "3",
            "lrt": "",
            "lrtPartition": "",
            "hisRegion": "",
            "hisScaleUnit": "",
            "passwd": self.password,
            "ps": "2",
            "psRNGCDefaultType": "",
            "psRNGCEntropy": "",
            "psRNGCSLK": "",
            "canary": canary,
            "ctx": sctx,
            "hpgrequestid": str(uuid.uuid4()),
            "flowToken": sft,
        }
        r = self.s.post(
            f"{AAD}/common/login",
            data=form,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Origin": AAD,
                "Referer": referer,
                "Upgrade-Insecure-Requests": "1",
            },
            timeout=self.timeout,
        )
        if _page_id(r.text) in ("ConvergedError", "CbWebError"):
            cfg = _config_of(r.text) or {}
            code = cfg.get("sErrorCode") or "unknown"
            raise AuthError(f"credential rejected (AAD error {code}); check email/password")
        return r

    def _post_kmsi(self, page):
        cfg = _config_of(page.text) or {}
        form = {
            "LoginOptions": "1",
            "type": "28",
            "ctx": cfg.get("sCtx", ""),
            "hpgrequestid": str(uuid.uuid4()),
            "flowToken": cfg.get("sFT", ""),
            "canary": cfg.get("canary", ""),
            "i19": "4014",
        }
        r = self.s.post(
            f"{AAD}/kmsi",
            data=form,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Origin": AAD,
                "Referer": page.url,
                "Upgrade-Insecure-Requests": "1",
            },
            timeout=self.timeout,
        )
        return r

    def _post_form(self, action: str, fields: dict[str, str]):
        return self.s.post(
            action,
            data=fields,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": AAD,
                "Referer": f"{AAD}/",
            },
            timeout=self.timeout,
        )

    @staticmethod
    def _is_student_page(html: str) -> bool:
        return "studentId" in html or "hSchoolId" in html or "Student/Home" in html

    # -- navigation ------------------------------------------------------- #

    def _get(self, url: str, **kwargs) -> requests.Response:
        r = self.s.get(url, timeout=self.timeout, **kwargs)
        if "login.microsoftonline.com" in r.url:
            raise SessionExpired("session dropped; sign in again")
        return r

    def _load_identity(self, html: str | None = None) -> None:
        if html is None:
            html = self.home()
        m = re.search(r'id="hSchoolId"[^>]*value="([^"]+)"', html)
        if m:
            self.school_id = m.group(1)
        m = re.search(r"var\s+starsStudentId\s*=\s*'([^']+)'", html)
        if not m:
            m = re.search(r"[Ss]tudentId=([0-9A-Fa-f]{32})", html)
        if m:
            self.student_id = m.group(1)
        if not self.school_id or not self.student_id:
            raise AuthError("could not read school/student id from the portal page")

    def home(self) -> str:
        if self._home_url:
            try:
                return self._get(self._home_url).text
            except SessionExpired:
                raise
            except Exception:
                pass
        if self._home_html:
            return self._home_html
        return self._get(f"{BASE}/Student/Home/Index").text

    def subjects(self) -> list[Subject]:
        """Every enrolled course on the AllSubjects page (names included)."""
        html = self.home()
        nav_ids = set(
            re.findall(r"/Student/Home/Assignments\?SubjectId=([0-9A-Fa-f]{32})", html)
        )
        ordered: dict[str, Subject] = {}
        if nav_ids:
            first = next(iter(nav_ids))
            page = self._get(
                f"{BASE}/Student/Home/AllSubjects?SubjectId={first}"
                f"&SchoolId={self.school_id}&UId={self.student_id}"
            ).text
            soup = BeautifulSoup(page, "html.parser")
            for card in soup.select("div.card"):
                link = card.select_one("a[href*='SubjectId=']")
                head = card.select_one("h5.card-title")
                if not link:
                    continue
                m = re.search(r"SubjectId=([0-9A-Fa-f]{32})", link.get("href", ""))
                if m:
                    ordered.setdefault(m.group(1), Subject(m.group(1), _text(head)))
        for sid in nav_ids:
            ordered.setdefault(sid, Subject(sid, ""))
        return list(ordered.values())

    def assignments(self, subject: Subject | str, status: str = "Current",
                    max_pages: int = 12) -> list[Assignment]:
        """Assignment cards for one subject.

        `status` is the site's own tab filter: Current, Missed (window closed,
        not answered) or Finished. The page defaults to Current, so a past due
        date silently empties the list unless the tab is named.

        Cards come in two shapes: a solve anchor (open assignments) or a
        details button whose onclick carries the encrypted id. Both are read;
        the list body is paginated, so walk pages until an empty one.
        """
        sid = subject.subject_id if isinstance(subject, Subject) else subject
        out: list[Assignment] = []
        seen: set[str] = set()
        page_no = 1
        while page_no <= max_pages:
            url = (
                f"{BASE}/Student/Home/Assignments?SubjectId={sid}"
                f"&SchoolId={self.school_id}&UId={self.student_id}"
            )
            if status and status.lower() != "current":
                url += f"&searchByStatus={status}"
            if page_no > 1:
                url += f"&pageNumber={page_no}&type=Current"
            soup = BeautifulSoup(self._get(url).text, "html.parser")
            cards = soup.select("#tableAssignments .dga-defualt-card")
            found = 0
            for card in cards:
                parsed = self._parse_card(card, sid, status)
                if parsed is None or parsed.aaid in seen:
                    continue
                seen.add(parsed.aaid)
                out.append(parsed)
                found += 1
            if not cards or not found:
                break
            page_no += 1
        return out

    def _parse_card(self, card, sid: str, status: str, kind: str = "assignment") -> Assignment | None:
        aaid = ""
        href = ""
        marker = "SolveLectureExam" if kind == "exam" else "SolveLectureAssignment"
        link = card.select_one(f"a[href*='{marker}']")
        if link is not None:
            href = link.get("href", "").replace("&amp;", "&")
            m = re.search(rf"{marker}/([0-9A-Fa-f]{{32}})", href)
            aaid = m.group(1) if m else ""
        if not aaid:
            # details button: onclick="view('<id>', '', false, <numeric>)"
            trigger = card.select_one("a[onclick*='view(']")
            if trigger is not None:
                m = re.search(r"view\('([0-9A-Fa-f]{32})'", trigger.get("onclick", ""))
                aaid = m.group(1) if m else ""
        if not aaid:
            return None
        q = parse_qs(urlsplit(href).query) if href else {}
        head = card.select_one("h4") or card.find(["h3", "h5", "h6"])
        badge = card.select_one(".status-badge")
        clock = card.select_one(".badge-timeago")
        badge_text = _text(badge) if badge else ""
        return Assignment(
            aaid=aaid,
            subject_id=(q.get("SubjectId") or [sid])[0],
            school_id=(q.get("SchoolId") or [self.school_id])[0],
            uid=(q.get("UId") or [self.student_id])[0],
            published=(q.get("published") or ["false"])[0],
            type=(q.get("type") or ["Current"])[0],
            title=(_text(head) if head else "") or aaid,
            due=_text(clock) if clock else "",
            url=urljoin(BASE, href) if href else "",
            status=badge_text,
            # the card only carries a solve link while the window is open
            available=bool(href),
            kind=kind,
        )

    def exams(self, subject: Subject | str, max_pages: int = 6) -> list[Assignment]:
        """Exam cards for one subject. Same card shell, `SolveLectureExam` links."""
        sid = subject.subject_id if isinstance(subject, Subject) else subject
        out: list[Assignment] = []
        seen: set[str] = set()
        page_no = 1
        while page_no <= max_pages:
            url = (
                f"{BASE}/Student/Home/Exams?SubjectId={sid}"
                f"&SchoolId={self.school_id}&UId={self.student_id}"
            )
            if page_no > 1:
                url += f"&pageNumber={page_no}"
            soup = BeautifulSoup(self._get(url).text, "html.parser")
            cards = soup.select("#tableAssignments .dga-defualt-card") or soup.select(
                ".dga-defualt-card"
            )
            found = 0
            for card in cards:
                parsed = self._parse_card(card, sid, "Exams", kind="exam")
                if parsed is None or parsed.aaid in seen:
                    continue
                seen.add(parsed.aaid)
                out.append(parsed)
                found += 1
            if not cards or not found:
                break
            page_no += 1
        return out

    # -- assignment page -------------------------------------------------- #

    def resolve_solve_url(self, assignment: Assignment) -> str:
        """Ask the details endpoint for the real solve URL when the card lacks one."""
        if assignment.url:
            return assignment.url
        try:
            r = self.s.get(
                f"{BASE}/Student/Home/GetAssignmentInfo",
                params={
                    "id": assignment.aaid,
                    "UId": assignment.uid,
                    "schoolId": assignment.school_id,
                    "published": assignment.published,
                },
                headers={
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=self.timeout,
            )
            row = (r.json().get("List") or [{}])[0]
        except Exception:
            row = {}
        url = row.get("SolvingURL") or ""
        if url:
            if url.startswith("/"):
                url = BASE + url
            assignment.url = url
            return url
        return assignment.solve_url

    def open_assignment(self, assignment: Assignment) -> AssignmentPage:
        url = self.resolve_solve_url(assignment)
        r = self._get(url)
        html = r.text
        if "divQuestion" not in html and "divContainer" not in html:
            where = "closed" if not assignment.available else "already answered or not open yet"
            raise RuntimeError(
                f"assignment {assignment.aaid} has no question container ({where})"
                f"{' — status: ' + assignment.status if assignment.status else ''}"
            )
        csrf = _token_from_script(html, "csrfToken")
        q = parse_qs(urlsplit(assignment.solve_url).query)
        subject_id = (q.get("SubjectId") or [assignment.subject_id])[0]
        uid = (q.get("UId") or [assignment.uid])[0]
        solve_url = (
            f"{BASE}/Student/Assignments/SolveStudentLectureAssignment"
            f"?SubjectId={subject_id}&UId={uid}"
        )
        return AssignmentPage(
            assignment=assignment,
            questions=self._parse_questions(html),
            csrf=csrf,
            solve_url=solve_url,
        )

    def open_exam(self, exam: Assignment) -> AssignmentPage:
        """Same page shape as an assignment; the POST target differs."""
        r = self._get(exam.solve_url)
        html = r.text
        if "divQuestion" not in html and "qidtype" not in html:
            raise RuntimeError(
                f"exam {exam.aaid} has no question container (closed or already solved)"
                f"{' — status: ' + exam.status if exam.status else ''}"
            )
        csrf = _token_from_script(html, "csrfToken")
        q = parse_qs(urlsplit(exam.solve_url).query)
        subject_id = (q.get("SubjectId") or [exam.subject_id])[0]
        uid = (q.get("UId") or [exam.uid])[0]
        if not subject_id:
            subject_id = exam.subject_id
        return AssignmentPage(
            assignment=exam,
            questions=self._parse_questions(html),
            csrf=csrf,
            solve_url=(
                f"{BASE}/Student/Exams/SolveStudentExam"
                f"?SubjectId={subject_id}&UId={uid}"
            ),
        )

    @staticmethod
    def _parse_questions(html: str) -> list[Question]:
        soup = BeautifulSoup(html, "html.parser")
        questions: list[Question] = []
        for card in soup.select("div.dqc"):
            qid_el = card.select_one("input.qid")
            type_el = card.select_one("input.qidtype")
            if not qid_el or not type_el:
                continue
            qid = qid_el.get("value", "")
            qtype = type_el.get("value", "")
            body = card.select_one(".dqa")
            instruction = ""
            head = card.select_one(".card-header h6")
            if head:
                instruction = _text(head)
            text = ""
            for el in card.select(".eldetail"):
                if body and el in body.parents:
                    continue
                text = _text(el)
                break
            if not text and body:
                prev = body.find_previous("div", class_="eldetail")
                text = _text(prev)

            q = Question(qid=qid, qtype=qtype, instruction=instruction, text=text)

            if qtype in ("1", "2", "0"):
                scope = body or card
                for el in scope.select(".eldetail"):
                    aid = el.select_one("#qaid, .qaid")
                    if not aid:
                        continue
                    inp = el.select_one("input[type=radio], input[type=checkbox], #element")
                    if inp is None:
                        continue
                    q.options.append(Option(aid.get("value", ""), _label_of(el)))
                    if inp.get("type") == "checkbox":
                        q.input_kind = "checkbox"
                    else:
                        q.input_kind = "radio"
            elif qtype == "4":
                scope = body or card
                for inp in scope.select(".shortanswer, textarea, input.shortanswer"):
                    q.short_inputs.append(inp.get("name") or inp.get("id") or "")
                q.input_kind = "text"
                if body:
                    # prompt sometimes lives inside the answer body for short answers
                    only = _text(body)
                    if only and only not in q.text:
                        q.text = (q.text + " " + only).strip()
            elif qtype == "6":
                scope = body or card
                for li in scope.select("li"):
                    aid = li.select_one(".qaid")
                    if aid:
                        q.items.append(Option(aid.get("value", ""), _text(li)))
                q.input_kind = "order"
            elif qtype == "3":
                scope = body or card
                for li in scope.select(".answer li"):
                    aid = li.select_one(".qaid")
                    if aid:
                        q.targets.append(Option(aid.get("value", ""), _text(li)))
                for li in scope.select(".question li"):
                    sel = li.select_one("select")
                    if sel is None:
                        continue
                    slot_tag = li.select_one(".qaid")
                    if slot_tag:
                        q.items.append(Option(slot_tag.get("value", ""), ""))
                    opts: list[Option] = []
                    for o in sel.find_all("option"):
                        val = (o.get("value") or "").strip()
                        if not val or val == "-1":
                            continue
                        opts.append(Option(val, _text(o) or val))
                    clone = BeautifulSoup(str(li), "html.parser")
                    for junk in clone.select("select, .qaid, input, .move-up, .move-down"):
                        junk.decompose()
                    prompt = _text(clone)
                    q.slots.append((sel.get("id", ""), prompt, opts))
                q.input_kind = "match"

            questions.append(q)
        return questions

    # -- submit ----------------------------------------------------------- #

    def submit(
        self, page: AssignmentPage, answers: dict[str, list[Option] | str]
    ) -> SubmissionResult:
        """answers: qid -> list[Option] (choice/order) or str (short answer)."""
        data: dict[str, str] = {}
        for i, q in enumerate(page.questions):
            data[f"StudentAnswer[{i}][Id_Enc]"] = q.qid
            data[f"StudentAnswer[{i}][QuestionTypeCode]"] = q.qtype
            chosen = answers.get(q.qid)
            if q.qtype == "4":
                text = chosen if isinstance(chosen, str) else ""
                data[f"StudentAnswer[{i}][UserAnswers][0][AnswerId_Enc]"] = "-1"
                data[f"StudentAnswer[{i}][UserAnswers][0][ShortAnswer]"] = text
                data[f"StudentAnswer[{i}][UserAnswers][0][ShortAnswerValid]"] = "True"
            elif q.qtype == "3":
                picked = chosen if isinstance(chosen, list) else []
                for j, opt in enumerate(picked):
                    data[f"StudentAnswer[{i}][UserAnswers][{j}][AnswerId_Enc]"] = opt.answer_id
                    data[f"StudentAnswer[{i}][UserAnswers][{j}][ShortAnswer]"] = ""
                    data[f"StudentAnswer[{i}][UserAnswers][{j}][ShortAnswerValid]"] = "False"
                for j, item in enumerate(q.items):
                    data[f"StudentAnswer[{i}][MatchingQuestion][{j}][QuestionId_Enc]"] = item.answer_id
            else:
                picked = chosen if isinstance(chosen, list) else []
                for j, opt in enumerate(picked):
                    data[f"StudentAnswer[{i}][UserAnswers][{j}][AnswerId_Enc]"] = opt.answer_id
                    data[f"StudentAnswer[{i}][UserAnswers][{j}][ShortAnswer]"] = ""
                    data[f"StudentAnswer[{i}][UserAnswers][{j}][ShortAnswerValid]"] = (
                        "True" if q.qtype == "1" else "False"
                    )
        data["AAID"] = page.assignment.aaid
        data["SchoolId"] = page.assignment.school_id
        data["published"] = page.assignment.published

        r = self.s.post(
            page.solve_url,
            data=data,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "RequestVerificationToken": page.csrf,
                "Origin": BASE,
                "Referer": page.assignment.solve_url,
            },
            timeout=self.timeout,
        )
        if "login.microsoftonline.com" in r.url:
            raise SessionExpired("session dropped during submit")
        try:
            payload = r.json()
        except ValueError:
            return SubmissionResult(False, f"non-JSON response ({r.status_code})", html=r.text[:400])
        ok = bool(payload.get("IsSuccess"))
        html = payload.get("html") or ""
        score = ""
        m = re.search(r"درجة الطالب.*?<h6[^>]*>(.*?)</h6>", html, re.S)
        if m:
            score = BeautifulSoup(m.group(1), "html.parser").get_text(" ", strip=True)
        return SubmissionResult(
            ok=ok,
            message=payload.get("Message") or ("submitted" if ok else "unknown error"),
            html=html,
            url=payload.get("url") or "",
            score=score,
        )


def _label_of(el) -> str:
    """Choose the visible text for an answer option, ignoring hidden inputs."""
    clone = BeautifulSoup(str(el), "html.parser")
    for hidden in clone.select("input[type=hidden], script, style"):
        hidden.decompose()
    return re.sub(r"\s+", " ", clone.get_text(" ", strip=True)).strip()


__all__ = [
    "Assignment",
    "AssignmentPage",
    "AuthError",
    "Madrasati",
    "Option",
    "Question",
    "SessionExpired",
    "Subject",
    "SubmissionResult",
]
