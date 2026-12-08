
from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "config.json"
REQUIREMENTS_FILE = HERE / "requirements.txt"

# --------------------------------------------------------------------------- #
# dependency bootstrap
# --------------------------------------------------------------------------- #

# import name -> distribution name on the index
PACKAGES = {
    "requests": "requests",
    "bs4": "beautifulsoup4",
    "openai": "openai",
}
if os.name == "nt":
    PACKAGES["truststore"] = "truststore"

_INSTALL_DONE = False


def missing_packages() -> list[str]:
    """Distribution names whose import module is not installed."""
    out = []
    for module, dist in PACKAGES.items():
        try:
            spec = importlib.util.find_spec(module)
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            out.append(dist)
    return out


def ensure_dependencies(auto: bool = True) -> bool:
    """Install whatever requirements.txt lists but the interpreter lacks.

    Returns True when every module is importable afterwards. Runs once per
    process; a second call is a no-op.
    """
    global _INSTALL_DONE
    if _INSTALL_DONE:
        return True
    missing = missing_packages()
    if not missing:
        _INSTALL_DONE = True
        return True
    if not auto:
        print("missing packages: " + ", ".join(missing), file=sys.stderr)
        return False

    print(f"installing missing packages: {', '.join(missing)}")
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    if REQUIREMENTS_FILE.is_file():
        cmd += ["-r", str(REQUIREMENTS_FILE)]
    else:
        cmd += missing
    try:
        subprocess.check_call(cmd)
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"pip failed: {exc}", file=sys.stderr)
        print("run this by hand:  " + " ".join(cmd), file=sys.stderr)
        return False

    importlib.invalidate_caches()
    still = missing_packages()
    if still:
        print("still missing after install: " + ", ".join(still), file=sys.stderr)
        return False
    _INSTALL_DONE = True
    print("dependencies ready")
    return True


if not ensure_dependencies():
    sys.exit(1)

from madrasati import AuthError, Madrasati, SessionExpired, Subject, Assignment
from solve import answer_question, load_state, save_state, STATE_FILE

try:  # Windows key input
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows fallback
    msvcrt = None

# --------------------------------------------------------------------------- #
# terminal
# --------------------------------------------------------------------------- #


def init_console() -> None:
    """UTF-8 codepage + ANSI escapes on the real Windows console."""
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            k32.SetConsoleOutputCP(65001)
            k32.SetConsoleCP(65001)
            handle = k32.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if k32.GetConsoleMode(handle, ctypes.byref(mode)):
                # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                k32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


init_console()


def console_font() -> str:
    """Current raster font face name, lowercased. Empty when unknown."""
    if os.name != "nt":
        return ""
    try:
        class COORD(ctypes.Structure):
            _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

        class CONSOLE_FONT_INFO_EX(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_ulong),
                ("nFont", ctypes.c_ulong),
                ("dwFontSize", COORD),
                ("FontFamily", ctypes.c_uint),
                ("FontWeight", ctypes.c_uint),
                ("FaceName", ctypes.c_wchar * 32),
            ]

        info = CONSOLE_FONT_INFO_EX()
        info.cbSize = ctypes.sizeof(info)
        handle = ctypes.windll.kernel32.GetStdHandle(-11)
        if ctypes.windll.kernel32.GetCurrentConsoleFontEx(handle, False, ctypes.byref(info)):
            return info.FaceName.lower()
    except Exception:
        pass
    return ""


# cmd.exe defaults to Consolas, which has no Arabic glyphs — every letter
# lands as a hollow box. Windows Terminal usually ships a font that covers it.
_ARABIC_FONTS = ("consolas", "lucida console", "courier new", "terminal", "raster", "fixedsys")
FONT = console_font()
ARABIC_OK = bool(FONT) and not any(f in FONT for f in _ARABIC_FONTS)
if not FONT:  # not a Windows console (or a pipe): trust the codepage
    enc = (sys.stdout.encoding or "").lower()
    ARABIC_OK = enc in ("utf-8", "utf8", "utf_8")

_AR = {
    "ا": "a", "أ": "a", "إ": "i", "آ": "aa", "ب": "b", "ت": "t", "ث": "th",
    "ج": "j", "ح": "h", "خ": "kh", "د": "d", "ذ": "dh", "ر": "r", "ز": "z",
    "س": "s", "ش": "sh", "ص": "s", "ض": "d", "ط": "t", "ظ": "z", "ع": "a",
    "غ": "gh", "ف": "f", "ق": "q", "ك": "k", "ل": "l", "م": "m", "ن": "n",
    "ه": "h", "و": "w", "ي": "y", "ى": "a", "ة": "h", "ء": "'", "ئ": "'",
    "ؤ": "'", "ً": "an", "ٌ": "un", "ٍ": "in", "َ": "a", "ُ": "u", "ِ": "i",
    "ّ": "", "ْ": "", "ـ": "", "،": ",", "؟": "?", "؛": ";", "٪": "%",
    "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4",
    "٥": "5", "٦": "6", "٧": "7", "٨": "8", "٩": "9",
    "\u200e": "", "\u200f": "", "\u202a": "", "\u202b": "",
    "\u202c": "", "\u202d": "", "\u202e": "",
}


def latin(text: str) -> str:
    out = []
    for ch in text:
        if ch in _AR:
            out.append(_AR[ch])
        elif "\u0600" <= ch <= "\u06ff":
            out.append("")
        else:
            out.append(ch)
    return "".join(out)


def T(text: str) -> str:
    """Arabic-safe text for the current console."""
    if not text:
        return text
    if ARABIC_OK:
        return text
    return latin(str(text))


PALETTE = [(56, 189, 248), (129, 140, 248), (244, 114, 182)]  # sky -> indigo -> rose
ACCENT = (56, 189, 248)
OK = (74, 222, 128)
WARN = (251, 191, 36)
ERR = (248, 113, 113)
DIM = (110, 118, 138)

COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def set_color_mode(mode: str) -> None:
    global COLOR
    if mode == "always":
        COLOR = True
    elif mode == "never":
        COLOR = False
    else:
        COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def width() -> int:
    return max(40, shutil.get_terminal_size((100, 30)).columns)


def fg(rgb: tuple[int, int, int]) -> str:
    return f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m" if COLOR else ""


def bold() -> str:
    return "\x1b[1m" if COLOR else ""


def reset() -> str:
    return "\x1b[0m" if COLOR else ""


def paint(text: str, rgb: tuple[int, int, int], is_bold: bool = False) -> str:
    return f"{bold() if is_bold else ''}{fg(rgb)}{text}{reset()}"


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        int(a[0] + (b[0] - a[0]) * t),
        int(a[1] + (b[1] - a[1]) * t),
        int(a[2] + (b[2] - a[2]) * t),
    )


def _sample(stops: list[tuple[int, int, int]], t: float) -> tuple[int, int, int]:
    if len(stops) == 1:
        return stops[0]
    if t < 0.0 or t > 1.0:
        t = t % 1.0
    pos = t * (len(stops) - 1)
    i = min(int(pos), len(stops) - 2)
    return _mix(stops[i], stops[i + 1], pos - i)


def gradient(text: str, phase: float = 0.0, stops: list[tuple[int, int, int]] | None = None,
             is_bold: bool = True) -> str:
    stops = stops or PALETTE
    if not COLOR:
        return text
    n = max(len(text) - 1, 1)
    out = []
    for i, ch in enumerate(text):
        r, g, b = _sample(stops, i / n + phase)
        out.append(f"\x1b[38;2;{r};{g};{b}m{ch}")
    return (f"\x1b[1m" if is_bold else "") + "".join(out) + "\x1b[0m"


def shimmer(text: str, phase: float, stops: list[tuple[int, int, int]] | None = None) -> str:
    """Gradient with a moving white hotspot."""
    stops = stops or PALETTE
    if not COLOR:
        return text
    n = max(len(text) - 1, 1)
    out = []
    for i, ch in enumerate(text):
        r, g, b = _sample(stops, i / n)
        d = abs(i / n - phase)
        k = max(0.0, 1.0 - d * 5.5) ** 2
        r, g, b = _mix((r, g, b), (255, 255, 255), k)
        out.append(f"\x1b[38;2;{r};{g};{b}m{ch}")
    return "\x1b[1m" + "".join(out) + "\x1b[0m"


def clear() -> None:
    sys.stdout.write("\x1b[H\x1b[2J")
    sys.stdout.flush()


def hide_cursor() -> None:
    if COLOR:
        sys.stdout.write("\x1b[?25l")
        sys.stdout.flush()


def show_cursor() -> None:
    if COLOR:
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()


def rule(ch: str = "─", shade: tuple[int, int, int] = DIM) -> str:
    return paint(ch * min(width() - 4, 84), shade)


# --------------------------------------------------------------------------- #
# logo
# --------------------------------------------------------------------------- #

GLYPHS: dict[str, list[str]] = {
    "M": ["███╗   ███╗", "████╗ ████║", "██╔████╔██║", "██║╚██╔╝██║", "██║ ╚═╝ ██║", "╚═╝     ╚═╝"],
    "A": [" █████╗ ", "██╔══██╗", "███████║", "██╔══██║", "██║  ██║", "╚═╝  ╚═╝"],
    "D": ["██████╗ ", "██╔══██╗", "██║  ██║", "██║  ██║", "██████╔╝", "╚═════╝ "],
    "R": ["██████╗ ", "██╔══██╗", "██████╔╝", "██╔══██╗", "██║  ██║", "╚═╝  ╚═╝"],
    "S": ["███████╗", "██╔════╝", "███████╗", "╚════██║", "███████║", "╚══════╝"],
    "T": ["████████╗", "╚══██╔══╝", "   ██║   ", "   ██║   ", "   ██║   ", "   ╚═╝   "],
    "I": ["██╗", "██║", "██║", "██║", "██║", "╚═╝"],
    "B": ["██████╗ ", "██╔══██╗", "██████╔╝", "██╔══██╗", "██████╔╝", "╚═════╝ "],
    "O": [" ██████╗ ", "██╔═══██╗", "██║   ██║", "██║   ██║", "╚██████╔╝", " ╚═════╝ "],
    " ": [" ", " ", " ", " ", " ", " "],
}

WORD = "MADRASATI"
TAGLINE = "by @funcult on dc <3"


def build_logo(word: str) -> list[str]:
    rows = [""] * 6
    for ch in word:
        glyph = GLYPHS.get(ch, GLYPHS[" "])
        w = max(len(r) for r in glyph)
        for i in range(6):
            rows[i] += glyph[i].ljust(w) + " "
    wmax = max(len(r) for r in rows)
    return [r.ljust(wmax) for r in rows]


LOGO = build_logo(WORD)
LOGO_W = max(len(r) for r in LOGO)


def animate_logo() -> None:
    clear()
    hide_cursor()
    print()
    if width() < LOGO_W + 6:
        line = gradient(WORD, 0.0)
        print("  " + line)
        print("  " + paint(TAGLINE, DIM))
        return
    for row in LOGO:
        sys.stdout.write("  ")
        for i, ch in enumerate(row):
            r, g, b = _sample(PALETTE, i / max(len(row) - 1, 1))
            sys.stdout.write(paint(ch, (r, g, b), True) if COLOR else ch)
        sys.stdout.write("\n")
        sys.stdout.flush()
        time.sleep(0.012)
    time.sleep(0.15)
    if COLOR:
        for frame in range(16):
            sys.stdout.write(f"\x1b[{len(LOGO)}A")
            phase = (frame / 16) * 1.4 - 0.2
            for row in LOGO:
                sys.stdout.write("\r\x1b[2K  " + shimmer(row, phase) + "\n")
            sys.stdout.flush()
            time.sleep(0.045)
    sys.stdout.write("\n  ")
    for ch in TAGLINE:
        sys.stdout.write(paint(ch, DIM))
        sys.stdout.flush()
        time.sleep(0.012)
    print("\n")


def print_logo(phase: float = 0.0, animated: bool = False) -> None:
    """Draw the block wordmark; `animated` sweeps the highlight once."""
    if width() < LOGO_W + 6:
        print("  " + gradient(WORD, phase))
        print("  " + paint(TAGLINE, DIM))
        return
    if animated and COLOR:
        return animate_logo()
    for row in LOGO:
        sys.stdout.write("  " + shimmer(row, phase) + "\n")
    print("  " + paint(TAGLINE, DIM))


# --------------------------------------------------------------------------- #
# spinner
# --------------------------------------------------------------------------- #


class Spinner:
    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if ARABIC_OK else "|/-\\"

    def __init__(self, label: str):
        self.label = label
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = 0.0

    def set_label(self, label: str) -> None:
        self.label = label

    def start(self) -> "Spinner":
        self._started = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        i = 0
        frames = self.FRAMES if ARABIC_OK else "|/-\\"
        while not self._stop.is_set():
            frame = frames[i % len(frames)]
            elapsed = time.time() - self._started
            color = _sample(PALETTE, (i * 0.06) % 1.0)
            line = (
                f"{paint(frame, color, True)} {paint(self.label, DIM)}"
                f"  {paint(f'{elapsed:4.1f}s', _mix(DIM, (255, 255, 255), 0.15))}"
            )
            sys.stdout.write("\r\x1b[2K  " + line)
            sys.stdout.flush()
            i += 1
            time.sleep(0.075)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        sys.stdout.write("\r\x1b[2K")
        sys.stdout.flush()

    def __enter__(self) -> "Spinner":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def with_spinner(label: str, fn, *args, **kwargs):
    sp = Spinner(label)
    sp.start()
    try:
        return fn(*args, **kwargs)
    finally:
        sp.stop()


# --------------------------------------------------------------------------- #
# app state
# --------------------------------------------------------------------------- #


@dataclass
class App:
    email: str = ""
    password: str = ""
    client: Madrasati | None = None
    subjects: list[Subject] = field(default_factory=list)
    items: list[Assignment] = field(default_factory=list)
    state: dict = field(default_factory=dict)
    anim: bool = True

    @property
    def signed_in(self) -> bool:
        return self.client is not None and bool(self.client.student_id)


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(email: str, password: str) -> None:
    CONFIG_FILE.write_text(
        json.dumps({"email": email, "password": password}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


def ask(prompt: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    try:
        value = input(paint(f"  {prompt}{hint}: ", ACCENT)).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    return value or default


def pause() -> None:
    try:
        time.sleep(1)
    except (EOFError, KeyboardInterrupt):
        print()


def error(text: str) -> None:
    print(f"  {paint('x', ERR, True)} {paint(text, ERR)}")


def good(text: str) -> None:
    print(f"  {paint('+', OK, True)} {text}")


# --------------------------------------------------------------------------- #
# actions
# --------------------------------------------------------------------------- #


def ensure_login(app: App) -> bool:
    if app.signed_in:
        return True
    if not app.email:
        app.email = ask("email")
    if not app.password:
        # typed in the clear on purpose — masked input hides typos
        app.password = ask("password")
        if not app.password:
            return False
    if not app.email or not app.password:
        error("email and password are required")
        return False
    app.client = Madrasati(app.email, app.password)
    try:
        with_spinner("authenticating with entra id", app.client.login)
    except AuthError as exc:
        error(str(exc))
        app.client = None
        return False
    except Exception as exc:
        error(f"{type(exc).__name__}: {exc}")
        app.client = None
        return False
    good("signed in")
    print(f"    {paint('school ', DIM)}{app.client.school_id}")
    print(f"    {paint('student', DIM)} {app.client.student_id}")
    return True


def scan(app: App) -> bool:
    if not ensure_login(app):
        return False
    sp = Spinner("reading subjects")
    sp.start()
    try:
        app.subjects = app.client.subjects()
        app.items = []
        seen: set[str] = set()
        for s in app.subjects:
            sp.set_label(f"scanning {T(s.name) or s.subject_id[:8]}")
            for a in app.client.assignments(s):
                if a.aaid not in seen:
                    seen.add(a.aaid)
                    app.items.append(a)
    except SessionExpired:
        sp.stop()
        error("session expired; sign in again")
        app.client = None
        return False
    except Exception as exc:
        sp.stop()
        error(f"{type(exc).__name__}: {exc}")
        return False
    sp.stop()
    return True


def show_assignments(app: App) -> None:
    if not scan(app):
        return
    open_now = [a for a in app.items if a.available]
    summary = (
        f"{paint(str(len(open_now)), OK)} open  ·  "
        f"{paint(str(len(app.items)), DIM)} listed  ·  "
        f"{paint(str(len(app.subjects)), DIM)} subjects"
    )
    print(f"  {summary}")
    print(f"  {rule()}")
    print()
    print(f"  {gradient('OPEN ASSIGNMENTS', 0.0)}")
    if not app.items:
        print(f"   {paint('none', DIM)}  every subject is clear")
        return
    for a in app.items:
        if a.available:
            tag = paint("open     ", OK)
        elif a.status:
            tag = paint(T(a.status)[:9].ljust(9), DIM)
        else:
            tag = paint("not open ", DIM)
        print(f"   {paint(a.aaid[:8], DIM)}  {tag}  {T(a.title)}")
        if a.due:
            print(f"            {paint(T(a.due), DIM)}")


def run_batch(app: App, items: list[Assignment], dry: bool, opener=None,
              noun: str = "assignment") -> None:
    opener = opener or app.client.open_assignment
    if not items:
        error("nothing to solve")
        return
    if not dry:
        answer = ask(f"solve {len(items)} {noun}(s)? [y/N]", "n").lower()
        if answer not in ("y", "yes", "نعم"):
            print("  cancelled")
            return
    solved = failed = 0
    for index, assignment in enumerate(items, 1):
        print()
        print(f"  {gradient(f'{index:02d}/{len(items):02d}', 0.0)}  {T(assignment.title)}")
        try:
            page = with_spinner(f"loading {noun}", opener, assignment)
            if not page.questions:
                print(f"    {paint('skip', WARN)} no questions on the page")
                failed += 1
                continue
            answers: dict = {}
            for n, q in enumerate(page.questions, 1):
                label = f"thinking {n}/{len(page.questions)}"
                try:
                    result = with_spinner(label, answer_question, q)
                except Exception as exc:
                    print(f"    {paint('!', WARN)} {exc}")
                    result = [q.options[0]] if q.options else ""
                if isinstance(result, list):
                    text = ", ".join(T(o.text) for o in result)
                else:
                    text = T(result)
                print(f"    {paint(str(n).rjust(2), DIM)}  {T(q.text)[:80]}")
                print(f"        {paint('->', ACCENT)} {text}")
                answers[q.qid] = result
            if dry:
                continue
            res = with_spinner("submitting", app.client.submit, page, answers)
            if res.ok:
                solved += 1
                app.state[assignment.aaid] = {
                    "status": "ok",
                    "title": assignment.title,
                    "note": res.score or "ok",
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                save_state(app.state)
                good(f"submitted  {paint(res.score, OK) if res.score else ''}")
            else:
                failed += 1
                error(f"rejected: {T(res.message)}")
        except SessionExpired:
            error("session expired; sign in again")
            app.client = None
            return
        except Exception as exc:
            failed += 1
            error(f"{type(exc).__name__}: {exc}")
        time.sleep(0.4)
    print()
    if dry:
        print(f"  {paint('dry run complete', ACCENT, True)}  nothing submitted")
    else:
        print(f"  {paint('done', OK, True)}  {solved} solved  ·  {failed} failed")


def solve_all(app: App, dry: bool = False) -> None:
    if not scan(app):
        return
    todo = [
        a for a in app.items
        if a.available and app.state.get(a.aaid, {}).get("status") != "ok"
    ]
    if not todo:
        open_count = sum(1 for a in app.items if a.available)
        print()
        print(f"  {paint('nothing open', WARN)}  {len(app.items)} listed, {open_count} solvable")
        return
    run_batch(app, todo, dry)


def solve_subject(app: App, dry: bool = False) -> None:
    if not scan(app):
        return
    usable = [s for s in app.subjects]
    if not usable:
        error("no subjects on the account")
        return
    print()
    for i, s in enumerate(usable, 1):
        count = sum(1 for a in app.items if a.subject_id == s.subject_id)
        print(f"   {paint(str(i).rjust(2), ACCENT)}  {T(s.name) or s.subject_id[:12]}  {paint(str(count), DIM)}")
    choice = ask("subject number or name")
    picked = None
    if choice.isdigit() and 1 <= int(choice) <= len(usable):
        picked = usable[int(choice) - 1]
    else:
        needle = choice.lower()
        picked = next(
            (
                s for s in usable
                if needle and (needle in s.name.lower() or needle in latin(s.name).lower()
                               or s.subject_id.lower() == needle)
            ),
            None,
        )
    if picked is None:
        error("no such subject")
        return
    ids = {a.aaid for a in app.items if a.subject_id == picked.subject_id}
    todo = [
        a for a in app.items
        if a.aaid in ids
        and a.available
        and app.state.get(a.aaid, {}).get("status") != "ok"
    ]
    run_batch(app, todo, dry)


def solve_tests(app: App) -> None:
    """Exams: `/Student/Home/Exams` -> `SolveLectureExam` -> `SolveStudentExam`."""
    if not ensure_login(app):
        return
    sp = Spinner("reading exams")
    sp.start()
    exams: list[Assignment] = []
    seen: set[str] = set()
    try:
        if not app.subjects:
            app.subjects = app.client.subjects()
        for s in app.subjects:
            sp.set_label(f"exams in {T(s.name) or s.subject_id[:8]}")
            for e in app.client.exams(s):
                if e.aaid in seen:
                    continue
                seen.add(e.aaid)
                exams.append(e)
    except SessionExpired:
        sp.stop()
        error("session expired; sign in again")
        app.client = None
        return
    except Exception as exc:
        sp.stop()
        error(f"{type(exc).__name__}: {exc}")
        return
    sp.stop()

    open_now = [e for e in exams if e.available]
    print(f"  {paint(str(len(open_now)), OK)} open  ·  {paint(str(len(exams)), DIM)} listed")
    print(f"  {rule()}")
    if not exams:
        print(f"  {paint('none', DIM)}  no exams on the account right now")
        return
    for e in exams:
        tag = paint("open     ", OK) if e.available else paint("not open ", DIM)
        print(f"   {paint(e.aaid[:8], DIM)}  {tag}  {T(e.title)}")
        if e.due:
            print(f"            {paint(T(e.due), DIM)}")

    todo = [
        e for e in open_now if app.state.get(e.aaid, {}).get("status") != "ok"
    ]
    if not todo:
        print()
        print(f"  {paint('nothing open', WARN)}  exams appear here while their window is live")
        return
    run_batch(app, todo, dry=False, opener=app.client.open_exam, noun="exam")


def show_log(app: App) -> None:
    app.state = load_state()
    print()
    if not app.state:
        print(f"  {paint('empty', DIM)}  nothing submitted from this machine yet")
        return
    for aaid, row in app.state.items():
        print(f"   {paint(aaid[:8], ACCENT)}  {T(row.get('title', ''))}")
        print(f"            {paint(row.get('at', ''), DIM)}  {T(row.get('note', ''))}")


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #


def settings(app: App) -> None:
    while True:
        clear()
        print()
        print(f"  {gradient('SETTINGS', 0.0)}")
        print(f"  {rule()}")
        print(f"   {paint('1', ACCENT)}  email      {app.email or paint('not set', DIM)}")
        shown = paint(app.password, WARN) if app.password else paint("not set", DIM)
        print(f"   {paint('2', ACCENT)}  password   {shown}")
        print(f"   {paint('3', ACCENT)}  save       {paint('config.json (plain text)', DIM)}")
        print(f"   {paint('4', ACCENT)}  animation  {'on' if app.anim else 'off'}")
        print(f"   {paint('5', ACCENT)}  clear      solved_state.json")
        print(f"   {paint('6', ACCENT)}  back")
        print()
        key = read_key()
        if key in ("1",):
            app.email = ask("email", app.email)
            app.client = None
        elif key in ("2",):
            new = ask("password", app.password)
            if new:
                app.password = new
                app.client = None
        elif key in ("3",):
            if app.email and app.password:
                save_config(app.email, app.password)
                good("saved to config.json")
            else:
                error("set email and password first")
            pause()
        elif key in ("4",):
            app.anim = not app.anim
        elif key in ("5",):
            if ask("delete solved_state.json? [y/N]", "n").lower() in ("y", "yes"):
                try:
                    STATE_FILE.unlink()
                    app.state = {}
                    good("state cleared")
                except FileNotFoundError:
                    print("  nothing to clear")
            pause()
        elif key in ("6", "esc", "q"):
            return


# --------------------------------------------------------------------------- #
# menu
# --------------------------------------------------------------------------- #

MENU = [
    ("1", "sign in", ""),
    ("2", "assignments", ""),
    ("3", "solve all", ""),
    ("4", "solve subject", ""),
    ("5", "tests", ""),
    ("6", "quit", ""),
]


def draw_menu(app: App, sel: int, phase: float) -> None:
    w = min(width() - 4, 84)
    out: list[str] = []
    out.append("")
    if width() >= LOGO_W + 6:
        for row in LOGO:
            out.append("  " + shimmer(row, phase))
        out.append("  " + paint(TAGLINE, DIM))
    else:
        out.append("  " + gradient(WORD, phase) + "  " + paint(TAGLINE, DIM))
    out.append("  " + paint("─" * w, DIM))
    status = (
        paint("● online ", OK) + paint(app.email or "", DIM)
        if app.signed_in
        else paint(":< offline", WARN)
    )
    extra = ""
    if app.signed_in:
        extra = paint(f"   school {app.client.school_id}", DIM)
    out.append("  " + status + extra)
    out.append("  " + paint("─" * w, DIM))
    out.append("")
    for i, (num, name, desc) in enumerate(MENU):
        if i == sel:
            pointer = paint(">", ACCENT, True)
            label = gradient(name.ljust(16), phase)
        else:
            pointer = " "
            label = paint(name.ljust(16), (210, 214, 226))
        out.append(f"  {pointer} {paint(num, ACCENT if i == sel else DIM)}  {label} {paint(desc, DIM)}")
    out.append("")
    out.append("  " + paint("", DIM))
    sys.stdout.write("\x1b[H")
    for line in out:
        sys.stdout.write("\x1b[2K" + line + "\n")
    sys.stdout.write("\x1b[J")
    sys.stdout.flush()


def _kbhit() -> bool:
    if msvcrt is not None:
        return msvcrt.kbhit()
    return False


def read_key() -> str:
    """Blocking key read. Windows: raw, no echo. Else: line input."""
    if msvcrt is None or not sys.stdin.isatty():
        try:
            line = input(paint("  > ", DIM)).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "q"
        return line[:1] if line else "enter"
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        return {"H": "up", "P": "down", "K": "left", "M": "right"}.get(msvcrt.getwch(), "")
    if ch in ("\r", "\n"):
        return "enter"
    if ch == "\x03":
        raise KeyboardInterrupt
    if ch == "\x1b":
        return "esc"
    return ch.lower()


def wait_key(app: App, sel: int, phase: float) -> tuple[str, float]:
    """Idle until a key lands, repainting the frame every tick."""
    if msvcrt is None or not sys.stdin.isatty():
        return read_key(), phase
    ticks = 0
    while True:
        if _kbhit():
            return read_key(), phase
        if not app.anim:
            time.sleep(0.12)
            continue
        time.sleep(0.05)
        ticks += 1
        phase = (phase + 0.014) % 1.0
        draw_menu(app, sel, phase)
        if ticks % 20 == 0:
            # long idle: re-read the solved log so scores land on screen
            app.state = load_state()


def menu(app: App) -> None:
    sel = 0
    phase = 0.0
    draw_menu(app, sel, phase)
    while True:
        key, phase = wait_key(app, sel, phase)
        if key in ("up", "k"):
            sel = (sel - 1) % len(MENU)
            draw_menu(app, sel, phase)
        elif key in ("down", "j"):
            sel = (sel + 1) % len(MENU)
            draw_menu(app, sel, phase)
        elif key.isdigit() and 1 <= int(key) <= len(MENU):
            sel = int(key) - 1
            key = "enter"
        elif key in ("esc", "q"):
            sel = len(MENU) - 1
            key = "enter"

        if key != "enter":
            continue
        action = MENU[sel][1]
        if action == "quit":
            return
        clear()
        print()
        print("  " + gradient(WORD, 0.35) + paint("  ·  " + action, DIM))
        print(f"  {rule()}\n")
        try:
            if action == "sign in":
                ensure_login(app)
            elif action == "assignments":
                show_assignments(app)
            elif action == "solve all":
                solve_all(app)
            elif action == "solve subject":
                solve_subject(app)
            elif action == "tests":
                solve_tests(app)
            elif action == "dry run":
                solve_all(app, dry=True)
            elif action == "solved log":
                show_log(app)
            elif action == "settings":
                settings(app)
        except KeyboardInterrupt:
            print("\n  interrupted")
        except Exception as exc:
            error(f"{type(exc).__name__}: {exc}")
        pause()
        phase = (phase + 0.1) % 1.0
        draw_menu(app, sel, phase)


# --------------------------------------------------------------------------- #
# entry
# --------------------------------------------------------------------------- #


def demo(app: App) -> None:
    animate_logo()
    with Spinner("warming the api"):
        pass
    draw_menu(app, 1, 0.15)
    print()


def selftest(app: App) -> int:
    if not app.email or not app.password:
        print("need --email/--password or config.json")
        return 2
    app.client = Madrasati(app.email, app.password)
    with Spinner("authenticating with entra id"):
        app.client.login()
    print(f"  signed in: {app.email}")
    print(f"  school    {app.client.school_id}")
    print(f"  student   {app.client.student_id}")
    subjects = with_spinner("reading subjects", app.client.subjects)
    total = 0
    for s in subjects:
        items = with_spinner(f"scanning {T(s.name) or s.subject_id[:8]}", app.client.assignments, s)
        total += len(items)
        if items:
            print(f"  {T(s.name) or s.subject_id[:12]:<32} {len(items)}")
    print(f"  {len(subjects)} subjects · {total} assignments")
    return 0


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Madrasati multi-tool console")
    ap.add_argument("--email", default=os.environ.get("MADRASATI_EMAIL", ""))
    ap.add_argument("--password", default=os.environ.get("MADRASATI_PASSWORD", ""))
    ap.add_argument("--demo", action="store_true", help="banner + one menu frame, no input")
    ap.add_argument("--selftest", action="store_true", help="login + scan, no TUI")
    ap.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    ap.add_argument("--ascii", action="store_true", help="force latin transliteration")
    ap.add_argument("--arabic", action="store_true", help="keep arabic even when the font looks wrong")
    args = ap.parse_args()

    global ARABIC_OK
    if args.arabic:
        ARABIC_OK = True
    elif args.ascii:
        ARABIC_OK = False

    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetConsoleTitleW("we getting FULL gradess! <3")
        except Exception:
            pass

    set_color_mode(args.color)
    cfg = load_config()
    app = App(
        email=args.email or cfg.get("email", ""),
        password=args.password or cfg.get("password", ""),
        state=load_state(),
    )

    if args.demo:
        demo(app)
        return 0
    if args.selftest:
        try:
            return selftest(app)
        except AuthError as exc:
            print(f"login failed: {exc}")
            return 1
        except Exception as exc:
            print(f"{type(exc).__name__}: {exc}")
            return 1

    try:
        if app.anim:
            animate_logo()
        menu(app)
    except KeyboardInterrupt:
        pass
    finally:
        show_cursor()
        print()
        print("  " + gradient("bye", 0.3))
    return 0


if __name__ == "__main__":
    sys.exit(main())
