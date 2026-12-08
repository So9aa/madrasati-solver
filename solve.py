

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

from madrasati import (
    Assignment,
    AuthError,
    Madrasati,
    Option,
    Question,
    SessionExpired,
)
from ai_think import think

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "solved_state.json"

SYSTEM = (
    "أنت طالب سعودي متفوق في المرحلة الثانوية، تجيب عن أسئلة الواجبات بدقة. "
    "تلتزم بالخيارات المعطاة ولا تخترع خيارات جديدة. "
    "تكتب فقط ما يطلب منك في السؤال، بدون شرح ولا مقدمات ولا تعليق."
)

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


# --------------------------------------------------------------------------- #
# AI helpers
# --------------------------------------------------------------------------- #


def ask(prompt: str, tries: int = 3) -> str:
    last = ""
    for attempt in range(1, tries + 1):
        try:
            out = think(prompt, SYSTEM).strip()
            if out:
                return out
            last = "empty answer"
        except Exception as exc:  # network, rate limit, provider hiccup
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(1.5 * attempt)
    raise RuntimeError(f"model failed after {tries} tries ({last})")


def _numbers(text: str) -> list[int]:
    text = text.translate(ARABIC_DIGITS)
    return [int(n) for n in re.findall(r"\d+", text)]


def _numbered(options: list[Option]) -> str:
    return "\n".join(f"{i}) {o.text}" for i, o in enumerate(options, 1))


def _clean_text(raw: str) -> str:
    text = raw.strip().strip("\"'«»“”").strip()
    text = re.sub(r"^(الإجابة|الجواب|answer)\s*[:：]\s*", "", text, flags=re.I)
    text = re.sub(r"\s*\n\s*", " ", text).strip()
    return text


# --------------------------------------------------------------------------- #
# per-question answering
# --------------------------------------------------------------------------- #


def answer_question(q: Question) -> list[Option] | str:
    if q.qtype == "4" or q.input_kind == "text":
        prompt = (
            "أجب عن السؤال التالي بإجابة قصيرة دقيقة كما يطلب السؤال.\n"
            f"السؤال: {q.text}\n"
            f"{('نوع السؤال: ' + q.instruction) if q.instruction else ''}\n"
            "اكتب الإجابة فقط، دون أي مقدمة أو شرح."
        )
        return _clean_text(ask(prompt))

    if q.qtype == "6" or q.input_kind == "order":
        if not q.items:
            raise RuntimeError("ordering question without items")
        prompt = (
            "أعد ترتيب العناصر التالية بالترتيب الصحيح.\n"
            f"السؤال: {q.text}\n"
            "العناصر الحالية:\n"
            f"{_numbered(q.items)}\n\n"
            "اكتب أرقام العناصر بالترتيب الصحيح مفصولة بفاصلة، مثال: 3, 1, 2. "
            "اكتب الأرقام فقط."
        )
        order = _parse_permutation(ask(prompt), len(q.items))
        return [q.items[i] for i in order]

    if q.qtype == "3" or q.input_kind == "match":
        return _answer_matching(q)

    # choice family: type 1 (multi), 2/0 (single), any radio/checkbox
    if not q.options:
        raise RuntimeError("choice question without options")
    multi = q.input_kind == "checkbox" or q.qtype == "1"
    prompt = (
        ("اختر كل الإجابات الصحيحة" if multi else "اختر الإجابة الصحيحة") + ".\n"
        + (f"التعليمات: {q.instruction}\n" if q.instruction else "")
        + f"السؤال: {q.text}\n\n"
        + f"الخيارات:\n{_numbered(q.options)}\n\n"
        + (
            "اكتب أرقام الخيارات الصحيحة مفصولة بفاصلة، مثال: 1, 3. أرقام فقط."
            if multi
            else "اكتب رقم الخيار الصحيح فقط، دون أي كلام آخر."
        )
    )
    raw = ask(prompt)
    nums = _numbers(raw)
    if not nums:
        picked = _text_match(raw, q.options)
        if picked is None:
            raise RuntimeError(f"model gave no option number: {raw[:60]!r}")
        return [picked]
    picked = [q.options[n - 1] for n in nums if 1 <= n <= len(q.options)]
    if not picked:
        raise RuntimeError(f"model option out of range: {raw[:60]!r}")
    return picked[:1] if not multi else list({o.answer_id: o for o in picked}.values())


def _parse_permutation(raw: str, n: int) -> list[int]:
    nums = [x for x in _numbers(raw) if 1 <= x <= n]
    order: list[int] = []
    for x in nums:
        if x not in order:
            order.append(x)
    missing = [i for i in range(1, n + 1) if i not in order]
    return [x - 1 for x in order + missing]  # zeros-indexed, always complete


def _text_match(raw: str, options: list[Option]) -> Option | None:
    low = raw.strip().lower()
    for o in options:
        if o.text and o.text.strip().lower() in low:
            return o
    return None


def _answer_matching(q: Question) -> list[Option]:
    """Type 3: each slot gets one bank item; the endpoint wants them in DOM order."""
    slots = q.slots or []
    if not slots:
        raise RuntimeError("matching question without selectable slots")
    lines = []
    for i, (_, title, opts) in enumerate(slots, 1):
        lines.append(f"{i}) {title}\n" + "\n".join(f"   - {o.text}" for o in opts))
    prompt = (
        "طابق كل عنصر من العمود الأول بالخيار المناسب من الخيارات المدرجة تحته.\n"
        f"السؤال: {q.text}\n\n" + "\n".join(lines) + "\n\n"
        "اكتب النتيجة على شكل أزواج (رقم العنصر-رقم الخيار) مفصولة بفاصلة، "
        "مثال: 1-2, 2-1. أرقام فقط."
    )
    pairs = re.findall(r"(\d+)\s*[-–]\s*(\d+)", ask(prompt).translate(ARABIC_DIGITS))
    chosen: dict[int, Option] = {}
    for a, b in pairs:
        slot_i, opt_i = int(a), int(b)
        if 1 <= slot_i <= len(slots):
            opts = slots[slot_i - 1][2]
            if 1 <= opt_i <= len(opts):
                chosen[slot_i] = opts[opt_i - 1]
    # fill gaps with unused bank entries so the request always has n answers
    used = {o.answer_id for o in chosen.values()}
    unused = [t for t in q.targets if t.answer_id not in used]
    out: list[Option] = []
    for i, (_, _, opts) in enumerate(slots, 1):
        if i in chosen:
            out.append(chosen[i])
        elif unused:
            out.append(unused.pop(0))
        elif opts:
            out.append(opts[0])
    return out


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #


def solve_assignment(client: Madrasati, assignment: Assignment, dry: bool,
                     opener=None) -> tuple[bool, str]:
    page = (opener or client.open_assignment)(assignment)
    if not page.questions:
        return False, "no questions on page"

    print(f"  questions: {len(page.questions)}")
    answers: dict[str, list[Option] | str] = {}
    for n, q in enumerate(page.questions, 1):
        print(f"  [{n}/{len(page.questions)}] {q.text[:110]}")
        try:
            result = answer_question(q)
        except Exception as exc:
            print(f"      ! {exc}")
            if q.options:  # never leave a choice blank
                result = [q.options[0]]
                print("      ! fallback to the first option")
            else:
                result = ""
        if isinstance(result, list):
            print(f"      -> {', '.join(o.text for o in result)}")
        else:
            print(f"      -> {result}")
        answers[q.qid] = result

    if dry:
        return True, "dry run"

    res = client.submit(page, answers)
    if res.ok:
        print(f"  submitted ok  {('score: ' + res.score) if res.score else ''}")
        return True, res.score or "ok"
    print(f"  rejected: {res.message}")
    if res.html:
        snippet = re.sub(r"<[^>]+>", " ", res.html)
        snippet = re.sub(r"\s+", " ", snippet).strip()
        print(f"    {snippet[:300]}")
    return False, res.message


def main() -> int:
    ap = argparse.ArgumentParser(description="Solve Madrasati assignments over the API.")
    ap.add_argument("--email", default=os.environ.get("MADRASATI_EMAIL", ""))
    ap.add_argument("--password", default=os.environ.get("MADRASATI_PASSWORD", ""))
    ap.add_argument("--list", action="store_true", help="list subjects/assignments and exit")
    ap.add_argument("--subject", help="subject index (1-based) or SubjectId")
    ap.add_argument("--only", help="only assignments whose AAID starts with this")
    ap.add_argument("--limit", type=int, default=0, help="max assignments to solve")
    ap.add_argument(
        "--status",
        default="Current",
        choices=("Current", "Missed", "Finished", "All"),
        help="which tab to read (default Current)",
    )
    ap.add_argument("--exams", action="store_true",
                    help="work the exam list instead of assignments")
    ap.add_argument("--dry-run", action="store_true", help="print AI answers, don't submit")
    ap.add_argument("--force", action="store_true", help="re-solve even if marked done")
    ap.add_argument("--delay", type=float, default=0.8, help="seconds between assignments")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    if not args.email or not args.password:
        print("need --email and --password (or MADRASATI_EMAIL / MADRASATI_PASSWORD)")
        return 2

    client = Madrasati(args.email, args.password)
    try:
        client.login()
    except AuthError as exc:
        print(f"login failed: {exc}")
        return 1

    subjects = client.subjects()
    if not subjects:
        print("no subjects on the account page")
        return 1

    if args.subject:
        if args.subject.isdigit():
            idx = int(args.subject) - 1
            if not 0 <= idx < len(subjects):
                print(f"subject index out of range (1..{len(subjects)})")
                return 1
            subjects = [subjects[idx]]
        else:
            needle = args.subject.lower()
            subjects = [
                s for s in subjects
                if s.subject_id.lower() == needle or needle in (s.name or "").lower()
            ]

    state = load_state()
    todo: list[Assignment] = []
    seen_ids: set[str] = set()
    tabs = ("Current", "Missed", "Finished") if args.status == "All" else (args.status,)
    noun = "exam" if args.exams else "assignment"
    for s in subjects:
        label = s.name or s.subject_id
        per_subject = 0
        for tab in (tabs if not args.exams else ("Exams",)):
            try:
                items = (client.exams(s) if args.exams
                         else client.assignments(s, status=tab))
            except SessionExpired:
                print("session expired; sign in again")
                return 1
            for a in items:
                if a.aaid in seen_ids:
                    continue
                seen_ids.add(a.aaid)
                per_subject += 1
                marks = [tab.lower()] if tab != "Current" else []
                if not a.available:
                    marks.append("not open")
                if a.published != "false":
                    marks.append("published")
                prefix = f"[{'/'.join(marks)}] " if marks else ""
                print(f"  {a.aaid}  {prefix}{a.title}"
                      f"{('  — ' + a.due) if a.due else ''}")
                if tab != "Finished" and (a.available or args.force):
                    todo.append(a)
        print(f"{label}: {per_subject} {noun}s")

    if args.list:
        return 0

    if args.only:
        todo = [a for a in todo if a.aaid.lower().startswith(args.only.lower())]
    if not args.force:
        todo = [a for a in todo if state.get(a.aaid, {}).get("status") != "ok"]
    if args.limit:
        todo = todo[: args.limit]

    if not todo:
        print("nothing to solve")
        return 0

    print(f"\nsolving {len(todo)} {noun}(s){' [dry run]' if args.dry_run else ''}\n")
    ok = 0
    fail = 0
    opener = client.open_exam if args.exams else None
    for a in todo:
        print(f"{a.title}  [{a.aaid}]")
        try:
            good, note = solve_assignment(client, a, args.dry_run, opener=opener)
        except SessionExpired:
            print("session expired; sign in again")
            return 1
        except Exception as exc:
            print(f"  error: {type(exc).__name__}: {exc}")
            good, note = False, str(exc)
        if good:
            ok += 1
            if not args.dry_run:
                state[a.aaid] = {"status": "ok", "title": a.title, "note": note,
                                 "at": time.strftime("%Y-%m-%d %H:%M:%S")}
                save_state(state)
        else:
            fail += 1
        time.sleep(max(args.delay, 0))

    print(f"\ndone: {ok} solved, {fail} failed")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
