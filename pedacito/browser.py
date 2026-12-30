"""Optional headless-browser driver for the gather-loop `browser` action.

Navigates to a URL, presses keys/clicks/evaluates JS, waits, and captures the
page using Playwright (an optional extra)::

    pip install "pedacito[browser]"
    python -m playwright install chromium

Without Playwright, a system Chrome/Chromium `--headless --screenshot` fallback
can load and capture a page but cannot interact; with neither, the tool
returns an install hint.
"""

from __future__ import annotations

import inspect
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import proc

_DEFAULT_VIEWPORT = {"width": 1280, "height": 800}
_VIEWPORT_RE = re.compile(r"^\s*(\d+)\s*[xX\u00d7]\s*(\d+)\s*$")


def parse_viewport(value=None):
    """Normalise a browser viewport to ``{"width": w, "height": h}``.

    Accepts ``None`` (the 1280x800 default), ``"320x640"`` / ``"320X640"``,
    a mapping with ``width``/``height`` (or ``w``/``h``), or a 2-item
    sequence. Both dimensions must be whole numbers in 1..10000.
    """
    if value is None:
        return dict(_DEFAULT_VIEWPORT)
    width = height = None
    if isinstance(value, str):
        m = _VIEWPORT_RE.match(value)
        if not m:
            raise ValueError(
                f"viewport must be WxH (for example 320x640), got {value!r}")
        width, height = int(m.group(1)), int(m.group(2))
    elif isinstance(value, dict):
        width = value.get("width", value.get("w"))
        height = value.get("height", value.get("h"))
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        width, height = value
    else:
        raise ValueError(
            f"viewport must be WxH or {{width, height}}, got {value!r}")
    if isinstance(width, bool) or isinstance(height, bool):
        raise ValueError("viewport dimensions must be integers, not booleans")
    try:
        if isinstance(width, float) and not width.is_integer():
            raise ValueError
        if isinstance(height, float) and not height.is_integer():
            raise ValueError
        width, height = int(width), int(height)
    except (TypeError, ValueError):
        raise ValueError(
            f"viewport dimensions must be whole numbers, got "
            f"{width!r} x {height!r}") from None
    if not (1 <= width <= 10000 and 1 <= height <= 10000):
        raise ValueError(
            f"viewport dimensions must be between 1 and 10000, got "
            f"{width}x{height}")
    return {"width": width, "height": height}


def _viewport_string(viewport) -> str:
    vp = parse_viewport(viewport)
    return f"{vp['width']}x{vp['height']}"


def _call_accepts_kwarg(fn, name: str) -> bool:
    """True when ``fn`` accepts keyword ``name`` (explicitly or via **kwargs)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY):
            return True
    return False


_VISUAL_STYLE_PROPS = (
    "display", "position", "box-sizing",
    "width", "height", "min-width", "max-width", "min-height", "max-height",
    "overflow", "overflow-x", "overflow-y",
    "flex", "flex-direction", "grid-template-columns",
    "margin", "padding", "border",
    "font-size", "line-height", "white-space", "visibility", "z-index",
    "opacity", "color", "background-color", "text-overflow", "transform",
)


def _element_probe_script(selector: str | None = None) -> str:
    """In-page JS that collects one element's layout/overflow capture data."""
    sel = str(selector or "body")
    props = json.dumps(list(_VISUAL_STYLE_PROPS))
    return (
        "(() => {"
        f" const sel = {json.dumps(sel)};"
        " let el = null; let qerr = '';"
        " try { el = document.querySelector(sel); }"
        " catch (e) { qerr = String(e); el = null; }"
        " const doc = document.documentElement || {};"
        " const body = document.body || null;"
        " const vw = Math.round(window.innerWidth || doc.clientWidth || 0);"
        " const vh = Math.round(window.innerHeight || doc.clientHeight || 0);"
        " const dsw = Math.max(Number(doc.scrollWidth || 0),"
        "   body ? Number(body.scrollWidth || 0) : 0, vw);"
        " const dsh = Math.max(Number(doc.scrollHeight || 0),"
        "   body ? Number(body.scrollHeight || 0) : 0, vh);"
        " const viewport = {width: vw, height: vh, scroll_width: dsw,"
        "   scroll_height: dsh, inner_width: vw, inner_height: vh,"
        "   client_width: Math.round(Number(doc.clientWidth || vw)),"
        "   client_height: Math.round(Number(doc.clientHeight || vh))};"
        " if (!el) { return {found: false, selector: sel, error: qerr,"
        "   viewport: viewport, viewport_geometry: viewport,"
        "   overflow: {horizontal: false, vertical: false, amount: 0,"
        "     clipped: false, metrics: {overflowing_elements: 0}}}; }"
        f" const props = {props};"
        " const cs = getComputedStyle(el);"
        " const styles = {};"
        " for (const p of props) { styles[p] = cs.getPropertyValue(p); }"
        " const r = el.getBoundingClientRect();"
        " const box = {x: r.x, y: r.y, width: r.width, height: r.height,"
        "   top: r.top, right: r.right, bottom: r.bottom, left: r.left};"
        " const esw = Number(el.scrollWidth || 0);"
        " const ecw = Number(el.clientWidth || 0);"
        " const esh = Number(el.scrollHeight || 0);"
        " const ech = Number(el.clientHeight || 0);"
        " const ovx = Math.max(0, esw - ecw);"
        " const ovy = Math.max(0, esh - ech);"
        " const rightOver = Math.max(0, r.right - vw);"
        " const leftOver = Math.max(0, -r.left);"
        " const bottomOver = Math.max(0, r.bottom - vh);"
        " const topOver = Math.max(0, -r.top);"
        " const docOverX = Math.max(0, dsw - vw);"
        " const docOverY = Math.max(0, dsh - vh);"
        " const elOverX = Math.max(rightOver, leftOver, ovx);"
        " const elOverY = Math.max(bottomOver, topOver, ovy);"
        " const ox = (cs.overflowX || cs.overflow || '').toLowerCase();"
        " const oy = (cs.overflowY || cs.overflow || '').toLowerCase();"
        " const clipX = (ox === 'hidden' || ox === 'clip') && ovx > 0;"
        " const clipY = (oy === 'hidden' || oy === 'clip') && ovy > 0;"
        " const horizontal = elOverX > 0.5 || docOverX > 0.5;"
        " const vertical = elOverY > 0.5 || docOverY > 0.5;"
        " let overflowing = 0;"
        " try {"
        "   const all = document.querySelectorAll('*');"
        "   const cap = Math.min(all.length, 600);"
        "   for (let i = 0; i < cap; i++) {"
        "     const nr = all[i].getBoundingClientRect();"
        "     if (nr.width > 0 && (nr.right > vw + 1 || nr.left < -1)) {"
        "       overflowing += 1; if (overflowing >= 50) break;"
        "     }"
        "   }"
        " } catch (e) {}"
        " const metrics = {inner_width: vw, inner_height: vh,"
        "   document_scroll_width: dsw, document_scroll_height: dsh,"
        "   document_client_width: Math.round(Number(doc.clientWidth || vw)),"
        "   document_client_height: Math.round(Number(doc.clientHeight || vh)),"
        "   element_scroll_width: esw, element_client_width: ecw,"
        "   element_scroll_height: esh, element_client_height: ech,"
        "   element_right: r.right, element_bottom: r.bottom,"
        "   element_left: r.left, element_top: r.top,"
        "   element_overflow_x_px: Math.round(elOverX),"
        "   element_overflow_y_px: Math.round(elOverY),"
        "   document_overflow_x_px: Math.round(docOverX),"
        "   document_overflow_y_px: Math.round(docOverY),"
        "   content_overflow_x_px: Math.round(ovx),"
        "   content_overflow_y_px: Math.round(ovy),"
        "   overflowing_elements: overflowing,"
        "   document_horizontal_overflow: docOverX > 0.5,"
        "   document_vertical_overflow: docOverY > 0.5,"
        "   element_horizontal_overflow: elOverX > 0.5,"
        "   element_vertical_overflow: elOverY > 0.5,"
        "   clipped_horizontal: clipX, clipped_vertical: clipY};"
        " const amount = Math.round(Math.max(elOverX, elOverY, docOverX, docOverY));"
        " const overflow = {horizontal: horizontal, vertical: vertical,"
        "   amount: amount, clipped: clipX || clipY,"
        "   clipped_horizontal: clipX, clipped_vertical: clipY,"
        "   scroll_width: esw, client_width: ecw,"
        "   scroll_height: esh, client_height: ech, metrics: metrics,"
        "   overflow_horizontal_px: Math.round(elOverX),"
        "   overflow_vertical_px: Math.round(elOverY),"
        "   overflow_total_px: amount};"
        " return {found: true, selector: sel,"
        "   outer_html: String(el.outerHTML || '').slice(0, 4000),"
        "   computed_styles: styles, bounding_box: box, viewport: viewport,"
        "   viewport_geometry: viewport, overflow: overflow, metrics: metrics,"
        "   overflowing_elements: overflowing};"
        " })()"
    )

# A URL printed by a dev server, including the bind-all 0.0.0.0 spelling
# (`normalise_url` makes it openable).
_URL_RE = re.compile(
    r"https?://(?:\[[0-9a-fA-F:]+\]|localhost|127\.0\.0\.1|0\.0\.0\.0|"
    r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::\d{1,5})?"
    r"(?:/[^\s'\"<>]*)?", re.IGNORECASE)

_CHROME_NAMES = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "chrome", "msedge", "microsoft-edge",
)
# GUI installs not on PATH (macOS app bundles, Windows defaults).
_CHROME_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def normalise_url(url: str) -> str:
    """Make a server-printed URL openable by a browser on this machine."""
    u = (url or "").strip().strip("`'\"")
    u = re.sub(r"^(https?://)0\.0\.0\.0(?=[:/]|$)", r"\g<1>127.0.0.1", u,
               flags=re.IGNORECASE)
    u = re.sub(r"^(https?://)\[::\](?=[:/]|$)", r"\g<1>127.0.0.1", u,
               flags=re.IGNORECASE)
    return u


def find_server_url(text: str) -> str:
    """First plausible server URL in command output, or ''.

    Trailing punctuation is stripped because dev servers often print
    `Running on http://127.0.0.1:5000 (Press CTRL+C to quit)`.
    """
    text = _ANSI_RE.sub("", text or "")
    for m in _URL_RE.finditer(text):
        url = normalise_url(m.group(0).rstrip(".,;:)]}"))
        if url:
            return url
    return ""


def available() -> bool:
    """True when Playwright's Python package can be imported."""
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except Exception:
        return False


def chrome_executable() -> str:
    """Path to a Chrome/Chromium binary usable for a navigation-only fallback."""
    for name in _CHROME_NAMES:
        path = shutil.which(name)
        if path:
            return path
    for path in _CHROME_PATHS:
        if Path(path).is_file():
            return path
    return ""


def install_hint() -> str:
    """Actionable error text when no browser backend is present."""
    return ("Browser automation is not installed. Install Playwright and a "
            "Chromium build:\n"
            "  pip install \"pedacito[browser]\"\n"
            "  python -m playwright install chromium\n"
            "A system Chrome/Chromium enables a navigation-only fallback "
            "(no key presses or clicks). Without either, do NOT treat a "
            "desktop screenshot as evidence of the web page: use `run` with "
            "a console/headless check instead, or report that the UI could "
            "not be driven.")


def parse_actions(spec: str) -> list[tuple]:
    """Parse the step's `pattern` field into (kind, arg) actions. A tiny
    grammar, separated by semicolons:

        Enter                    -> press Enter
        press Enter              -> press a key
        hold ArrowUp 1.5         -> keep a key DOWN for N seconds (default 1,
                                    capped at 30): `press` is an instant
                                    down+up pair a fixed-timestep game loop
                                    can miss entirely between two samples
        click #start             -> click a CSS/text selector
        fill #name Ada           -> fill a field
        type hello               -> type into the focused element
        wait 2                   -> wait two seconds
        eval x.y = 3             -> run JS in the page and report its value;
                                     an eval consumes the REST of the spec
                                     (put it last; `;` inside it is fine)
    """
    out: list[tuple] = []
    parts = [raw.strip() for raw in (spec or "").split(";")]
    for i, part in enumerate(parts):
        if not part:
            continue
        head, _, rest = part.partition(" ")
        kind = head.lower()
        rest = rest.strip()
        if kind in ("eval", "js"):
            # The rest of the pattern is one JS expression: splitting on `;`
            # would shred multi-statement code.
            expr = "; ".join(p for p in (rest, *parts[i + 1:]) if p)
            if expr:
                out.append(("eval", expr))
            break
        if kind in ("press", "key"):
            out.append(("press", rest or "Enter"))
        elif kind == "hold":
            key, _, secs = rest.partition(" ")
            if key:
                try:
                    dur = max(0.05, min(float(secs), 30.0))
                except (TypeError, ValueError):
                    dur = 1.0
                out.append(("hold", (key, dur)))
        elif kind == "click":
            if rest:
                out.append(("click", rest))
        elif kind == "fill":
            selector, _, text = rest.partition(" ")
            if selector:
                out.append(("fill", (selector, text)))
        elif kind == "type":
            out.append(("type", rest))
        elif kind == "wait":
            try:
                out.append(("wait", max(0.0, min(float(rest), 60.0))))
            except (TypeError, ValueError):
                pass
        elif len(part.split()) == 1:
            out.append(("press", part))
    return out


class _OutputReader:
    """Drain a child's combined stdout/stderr into a bounded buffer (the first
    `limit` bytes) on a background thread."""

    def __init__(self, stream, limit: int = 20_000):
        self.stream = stream
        self.limit = limit
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        if self.stream is None:
            return
        while True:
            try:
                chunk = self.stream.read1(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            with self._lock:
                if len(self._buf) < self.limit:
                    self._buf.extend(chunk[:self.limit - len(self._buf)])

    def text(self) -> str:
        with self._lock:
            return bytes(self._buf).decode("utf-8", "replace")


def launch_server(argv: list[str], *, cwd, env: dict | None = None,
                  wait_seconds: int = 15) -> tuple:
    """Start a server and wait for it to print a URL.

    Returns (process, url, output); the process is left RUNNING and the caller
    must `proc.terminate` it. Returns (None, "", error) if it cannot start.
    """
    try:
        p = proc.spawn(argv, cwd=cwd, env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT)
    except OSError as e:
        return None, "", str(e)
    _register_browser(p, " ".join(str(a) for a in argv)[:120])
    reader = _OutputReader(p.stdout)
    deadline = time.monotonic() + max(1, int(wait_seconds or 1))
    url = ""
    while time.monotonic() < deadline:
        url = find_server_url(reader.text())
        if url:
            break
        if p.poll() is not None:
            break
        time.sleep(0.1)
    if url:
        _wait_until_listening(url)
    return p, url, reader.text()


def _register_browser(p, label: str) -> str | None:
    """Register a live browser/serve process as a session `browser` resource."""
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
    except Exception:
        return None
    if sess is None or sess.resource_registry is None:
        return None
    try:
        return sess.resource_registry.register(
            "browser", label, lambda: proc.terminate(p))
    except Exception:
        return None


def _wait_until_listening(url: str, timeout: float = 3.0) -> None:
    """Give the HTTP listener up to `timeout` seconds to bind after it prints
    its URL."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0):
                return
        except urllib.error.HTTPError:
            return                       # server is up; 4xx is still a server
        except Exception:
            time.sleep(0.15)


def _page_text(page) -> str:
    try:
        text = page.inner_text("body")
    except Exception:
        return ""
    text = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
    return text[:4000]


def _canvas_info(page) -> str:
    try:
        canvases = page.evaluate(
            "() => Array.from(document.querySelectorAll('canvas'))"
            ".slice(0, 5).map(c => ({w: c.width, h: c.height}))")
    except Exception:
        return ""
    if not canvases:
        return ""
    return ", ".join(f"{c.get('w')}x{c.get('h')}" for c in canvases)


def run(url: str, *, actions: str = "", wait: float = 3.0, out=None,
        timeout: int = 20, headless: bool = True,
        viewport: dict | str | None = None, selector: str | None = None,
        extract_element: bool = False) -> tuple[bool, dict | str]:
    """Open `url`, perform `actions`, wait, and capture a screenshot.

    Returns (True, info) where info has url/title/text/console/
    network_errors/canvas/method/viewport on success, or (False, error_text).
    The caller formats the observation. ``viewport`` resizes the actual page
    (default 1280x800 when omitted); ``selector``/``extract_element`` ask the
    same page session to record one element's computed styles, bounding box
    and overflow/clipping metrics under ``visual_capture``.
    """
    url = normalise_url(url)
    try:
        vp = parse_viewport(viewport)
    except ValueError as e:
        return False, f"invalid viewport: {e}"
    out = Path(out) if out is not None else None
    if out is not None:
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return False, f"could not create the screenshot directory: {e}"

    if available():
        return _run_playwright(url, actions=actions, wait=wait, out=out,
                               timeout=timeout, headless=headless,
                               viewport=vp, selector=selector,
                               extract_element=bool(extract_element
                                                    or selector))

    exe = chrome_executable()
    if not exe:
        return False, install_hint()
    if parse_actions(actions):
        return False, ("A system Chrome/Chromium can load and capture a page, "
                       "but cannot press keys, click, or run scripts. "
                       "Install Playwright for interactions:\n"
                       "  pip install \"pedacito[browser]\"\n"
                       "  python -m playwright install chromium")
    return _run_chrome(exe, url, wait=wait, out=out, timeout=timeout,
                       viewport=vp)


def _raced_eval(expr: str, timeout_s: int) -> str:
    """Wrap a model-authored eval in an in-page race against a timer.

    page.evaluate() has no timeout, so a Promise that never settles would hang
    the whole loop. Racing inside the page keeps the completion-value
    semantics, adopts a returned Promise, calls a bare function result, and
    turns a never-settling eval into a rejection reported as an action error.
    A synchronous infinite loop still starves the timer (not handled).
    """
    ms = max(1, int(timeout_s)) * 1000
    src = json.dumps(expr)
    return ("Promise.race([Promise.resolve().then(() => eval(" + src + "))"
            ".then(v => typeof v === 'function' ? v() : v), "
            "new Promise((_, reject) => setTimeout(() => reject(new Error("
            f"'eval did not settle within {ms // 1000}s -- a Promise whose "
            "callback threw never resolves; wrap risky page code in "
            "try/catch and always resolve')), " + str(ms) + "))])")


def _unclosed_brackets(expr: str) -> str:
    """Describe the brackets still open at the end of a JS expression.

    V8 reports an unclosed construct as a bare "Unexpected end of input" with
    no position. This scanner tracks (), [] and {} outside strings and
    comments and names the openers left on the stack, with position and
    context. Regex literals are not distinguished from division, which is fine
    since the hint is only attached to an eval that already failed to parse.
    """
    stack: list[tuple[str, int]] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    quote: str | None = None
    i, n = 0, len(expr)
    while i < n:
        c = expr[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
            elif quote != "`" and c == "\n":
                quote = None      # unterminated one-line string; JS flags it
        elif c in "'\"`":
            quote = c
        elif c == "/" and expr[i + 1:i + 2] == "/":
            j = expr.find("\n", i)
            i = n if j < 0 else j
            continue
        elif c == "/" and expr[i + 1:i + 2] == "*":
            j = expr.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        elif c in "([{":
            stack.append((c, i))
        elif c in ")]}":
            if stack and stack[-1][0] == pairs[c]:
                stack.pop()
            elif stack:
                ch, pos = stack[-1]
                return (f"brackets cross at char {i}: found `{c}` but the "
                        f"innermost still-open bracket is `{ch}` from char "
                        f"{pos} (`{expr[max(0, pos - 16):pos + 16]}`)")
        i += 1
    if quote:
        return (f"a {quote}-quoted string is still open at end of the "
                "expression (unterminated string literal)")
    if stack:
        bits = []
        for ch, pos in stack[-3:]:
            ctx = expr[max(0, pos - 16):pos + 16].replace("\n", " ")
            bits.append(f"`{ch}` from char {pos} (`{ctx}`)")
        extra = f" (+{len(stack) - 3} more)" if len(stack) > 3 else ""
        return ("unclosed at end of the expression: " + "; ".join(bits)
                + extra + " -- the source ends before these close; the "
                "missing closer belongs near the tail")
    return ""


def _eval_syntax_error(arg: str, msg: str) -> str:
    """Action-error text for an eval that failed to parse: the length received
    (so the model does not blame truncation), the bracket report V8 omits, and
    the source tail where a missing closer belongs."""
    first = msg.split("\n", 1)[0].strip()[:120]
    text = (f"eval SYNTAX ERROR -- {first} -- the tool received all "
            f"{len(arg)} chars of the source intact; nothing was "
            "truncated in transit.")
    hint = _unclosed_brackets(arg)
    if hint:
        text += " " + hint + "."
    return text + f" Source tail: {arg[-70:]}"


def _run_playwright(url: str, *, actions: str, wait: float, out,
                    timeout: int, headless: bool,
                    viewport: dict | str | None = None,
                    selector: str | None = None,
                    extract_element: bool = False) -> tuple[bool, dict | str]:
    """Run the Playwright session in a bounded worker subprocess.

    `page.evaluate()` has no timeout, and a synchronous infinite loop in page
    code starves even the in-page race timer: the session would block the
    gather loop forever. The child gets `timeout` plus the scripted wait/hold
    dwell plus a launch/report grace, then its whole process group is stopped
    and the caller gets an honest failure -- the page is NOT verified.

    A test-injected fake `playwright` module (no `__file__`) runs in-process
    so the injected page stays observable.
    """
    vp = parse_viewport(viewport)
    try:
        import playwright
    except Exception:
        return False, install_hint()
    if getattr(playwright, "__file__", None) is None:
        kw = {"actions": actions, "wait": wait, "out": out, "timeout": timeout,
              "headless": headless}
        if _call_accepts_kwarg(_playwright_inproc, "viewport"):
            kw["viewport"] = vp
        if _call_accepts_kwarg(_playwright_inproc, "selector"):
            kw["selector"] = selector
        if _call_accepts_kwarg(_playwright_inproc, "extract_element"):
            kw["extract_element"] = bool(extract_element or selector)
        return _playwright_inproc(url, **kw)

    dwell = max(0.0, float(wait or 0))
    for kind, arg in parse_actions(actions):
        if kind == "wait":
            dwell += float(arg)
        elif kind == "hold":
            dwell += float(arg[1])
    cap = int(max(1, timeout) + dwell + 15)
    cmd = [sys.executable, "-m", "pedacito.browser", "--worker",
           "--url", url, "--actions", actions or "",
           "--wait", str(wait or 0), "--timeout", str(max(1, int(timeout))),
           "--viewport", _viewport_string(vp)]
    if selector:
        cmd += ["--selector", str(selector)]
    if extract_element or selector:
        cmd.append("--extract-element")
    if out is not None:
        cmd += ["--out", str(Path(out).resolve())]
    if not headless:
        cmd.append("--headed")
    # The package's own parent dir: `-m pedacito.browser` resolves from a
    # source checkout as well as an installed wheel.
    cwd = Path(__file__).resolve().parent.parent
    rc, text, stopped, _secs = proc.run(cmd, cwd=cwd, timeout=cap,
                                        max_output=400_000)
    if stopped == "timeout":
        return False, (
            f"the headless browser did not finish within {cap}s; a page "
            "script may be looping, so the browser was stopped. The page is "
            "NOT verified.")
    if stopped == "error":
        return False, f"headless browser could not run: {text.strip()[:300]}"
    payload = None
    for line in (text or "").splitlines():
        if line.startswith(_WORKER_MARK):
            try:
                payload = json.loads(line[len(_WORKER_MARK):])
            except ValueError:
                payload = None
    if payload is None:
        tail = " | ".join((text or "").strip().splitlines()[-4:])[:600]
        return False, ("headless browser ended without a result "
                       f"(exit {rc}): {tail}")
    if payload.get("ok"):
        info = payload.get("info")
        if isinstance(info, dict):
            return True, info
        return False, "headless browser returned an empty result"
    return False, str(payload.get("error") or "headless browser failed")


_WORKER_MARK = "__PEDACITO_BROWSER_JSON__"


def _worker_main(argv: list[str]) -> int:
    """Child entry: run the Playwright session and print one JSON line."""
    import argparse

    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--worker", action="store_true")
    ap.add_argument("--url", required=True)
    ap.add_argument("--actions", default="")
    ap.add_argument("--wait", type=float, default=3.0)
    ap.add_argument("--out", default="")
    ap.add_argument("--timeout", type=int, default=20)
    ap.add_argument("--viewport", default="")
    ap.add_argument("--selector", default="")
    ap.add_argument("--extract-element", dest="extract_element",
                    action="store_true")
    ap.add_argument("--headed", action="store_true")
    a = ap.parse_args(argv)
    try:
        vp = parse_viewport(a.viewport or None)
    except ValueError as exc:
        payload = {"ok": False, "error": f"invalid viewport: {exc}"}
        print(_WORKER_MARK + json.dumps(payload))
        return 0
    ok, info = _playwright_inproc(
        a.url, actions=a.actions, wait=a.wait,
        out=Path(a.out) if a.out else None,
        timeout=a.timeout, headless=not a.headed, viewport=vp,
        selector=a.selector or None,
        extract_element=bool(a.extract_element or a.selector))
    payload = {"ok": True, "info": info} if ok else {"ok": False,
                                                     "error": info}
    print(_WORKER_MARK + json.dumps(payload))
    return 0


def _playwright_inproc(url: str, *, actions: str, wait: float, out,
                       timeout: int, headless: bool,
                       viewport: dict | str | None = None,
                       selector: str | None = None,
                       extract_element: bool = False) -> tuple[bool, dict | str]:
    """The actual Playwright session, called by the worker child (and in
    process when a test injects a fake playwright module)."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return False, install_hint()
    try:
        vp = parse_viewport(viewport)
    except ValueError as e:
        return False, f"invalid viewport: {e}"

    console: list[str] = []
    net_errors: list[str] = []
    action_log: list[str] = []
    action_errors: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=headless)
            try:
                page = browser.new_page(
                    viewport={"width": vp["width"], "height": vp["height"]})
                page.set_default_timeout(max(1, timeout) * 1000)

                def on_console(msg):
                    if msg.type in ("error", "warning"):
                        console.append(f"{msg.type}: {msg.text}"[:240])

                def on_response(resp):
                    # A 404/500 on a script, stylesheet or image is exactly
                    # what a browser capture exists to catch: the page still
                    # "loads", the console may stay quiet, and the missing
                    # asset only shows up as a feature that never appeared.
                    try:
                        if resp.status >= 400:
                            net_errors.append(
                                f"{resp.status} {resp.request.method} "
                                f"{resp.url}"[:240])
                    except Exception:
                        pass

                def on_request_failed(req):
                    # net::ERR_* -- refused, aborted, name not resolved,
                    # blocked by an extension or a CSP: no response at all.
                    try:
                        why = getattr(req, "failure", "") or ""
                        kind = getattr(req, "resource_type", "") or ""
                        line = (f"FAILED {req.method} {req.url}"
                                + (f" [{kind}]" if kind else "")
                                + (f" -- {why}" if why else ""))
                        net_errors.append(line[:240])
                    except Exception:
                        pass

                page.on("console", on_console)
                page.on("pageerror",
                        lambda exc: console.append(f"pageerror: {exc}"[:240]))
                page.on("response", on_response)
                page.on("requestfailed", on_request_failed)
                page.goto(url, wait_until="domcontentloaded",
                          timeout=max(1, timeout) * 1000)

                for kind, arg in parse_actions(actions):
                    try:
                        if kind == "press":
                            page.keyboard.press(arg)
                            action_log.append(f"pressed {arg}")
                        elif kind == "hold":
                            key, secs = arg
                            page.keyboard.down(key)
                            page.wait_for_timeout(int(secs * 1000))
                            page.keyboard.up(key)
                            action_log.append(f"held {key} for {secs:g}s")
                        elif kind == "click":
                            page.click(arg)
                            action_log.append(f"clicked {arg}")
                        elif kind == "fill":
                            selector, text = arg
                            page.fill(selector, text)
                            action_log.append(f"filled {selector}")
                        elif kind == "type":
                            page.keyboard.type(arg)
                            action_log.append(f"typed {arg[:40]}")
                        elif kind == "wait":
                            page.wait_for_timeout(int(float(arg) * 1000))
                            action_log.append(f"waited {arg:g}s")
                        elif kind == "eval":
                            try:
                                value = page.evaluate(
                                    _raced_eval(arg, timeout))
                            except Exception as ee:
                                msg = str(ee)
                                low2 = msg.lower()
                                if ("content security policy" in low2
                                        or "refused to evaluate" in low2):
                                    # A strict CSP forbids the in-page
                                    # eval() the race needs; fall back to the
                                    # CSP-immune, unbounded CDP evaluate.
                                    value = page.evaluate(arg)
                                elif "syntaxerror" in low2:
                                    action_errors.append(
                                        _eval_syntax_error(arg, msg))
                                    continue
                                else:
                                    raise
                            action_log.append(
                                f"eval'd {arg[:60]} -> {str(value)[:2000]}")
                    except Exception as e:
                        action_errors.append(
                            f"{kind} {str(arg)[:60]}: {str(e)[:160]}")

                page.wait_for_timeout(int(max(0.0, float(wait or 0)) * 1000))
                visual: dict | None = None
                if selector or extract_element:
                    try:
                        visual = page.evaluate(
                            _element_probe_script(selector or "body"))
                    except Exception as ee:
                        visual = {
                            "found": False,
                            "selector": selector or "body",
                            "error": str(ee)[:200],
                            "viewport": dict(vp),
                            "viewport_geometry": dict(vp),
                        }
                    if not isinstance(visual, dict):
                        visual = {"found": False,
                                  "selector": selector or "body",
                                  "viewport": dict(vp)}
                if out is not None:
                    page.screenshot(path=str(out), full_page=False)
                info = {
                    "method": "Playwright/Chromium",
                    "url": page.url,
                    "final_url": page.url,
                    "title": page.title(),
                    "text": _page_text(page),
                    "canvas": _canvas_info(page),
                    "console": console[-10:],
                    # Requests that failed outright or answered >= 400,
                    # deduped (a missing asset is often requested per frame).
                    "network_errors": list(dict.fromkeys(net_errors))[:10],
                    "actions": action_log,
                    "action_errors": action_errors,
                    "viewport": dict(vp),
                }
                if visual is not None:
                    info["visual_capture"] = visual
                    if visual.get("found"):
                        info["element"] = {
                            "selector": visual.get("selector")
                            or selector or "body",
                            "outer_html": visual.get("outer_html", ""),
                            "computed_styles":
                                visual.get("computed_styles") or {},
                            "bounding_box":
                                visual.get("bounding_box") or {},
                            "found": True,
                        }
                    else:
                        info["element"] = {
                            "selector": visual.get("selector")
                            or selector or "body",
                            "outer_html": "",
                            "computed_styles": {},
                            "bounding_box": {},
                            "found": False,
                        }
                    info["viewport_geometry"] = (
                        visual.get("viewport_geometry")
                        or visual.get("viewport") or dict(vp))
                    info["overflow"] = visual.get("overflow") or {}
                    info["metrics"] = visual.get("metrics") or {}
                return True, info
            finally:
                browser.close()
    except Exception as e:
        msg = str(e)
        hint = ""
        low = msg.lower()
        if "executable doesn't exist" in low or "browsertype.launch" in low:
            hint = ("\nPlaywright is installed but Chromium is not. Run:\n"
                    "  python -m playwright install chromium")
        return False, f"browser launch failed: {msg[:400]}{hint}"


def _run_chrome(exe: str, url: str, *, wait: float, out,
                timeout: int,
                viewport: dict | str | None = None) -> tuple[bool, dict | str]:
    if out is None:
        return False, "the Chrome fallback needs an output screenshot path"
    u = str(url or "").strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        return False, f"the Chrome fallback needs an http(s) URL, got {url!r}"
    try:
        vp = parse_viewport(viewport)
    except ValueError as e:
        return False, f"invalid viewport: {e}"
    budget = max(1000, int(float(wait or 0) * 1000) + 3000)
    detail = ""
    # Chrome 109+ prefers --headless=new; older builds only know --headless.
    for mode in ("--headless=new", "--headless"):
        cmd = [
            exe, mode, "--disable-gpu", "--hide-scrollbars",
            f"--window-size={vp['width']},{vp['height']}",
            f"--virtual-time-budget={budget}",
            f"--screenshot={out}", "--", url,
        ]
        try:
            rc, out_text, stopped, _el = proc.run(
                cmd, cwd=".", timeout=max(5, int(timeout) + 15),
                idle_timeout=0, max_output=8000)
        except Exception as e:
            return False, f"could not run {Path(exe).name}: {e}"
        if stopped == "error":
            return False, f"could not run {Path(exe).name}: {out_text}"
        if out.is_file():
            return True, {
                "method": f"{Path(exe).name} {mode} (navigation only)",
                "url": url,
                "final_url": url,
                "title": "",
                "text": "",
                "canvas": "",
                "console": [],
                "network_errors": [],
                "actions": [],
                "action_errors": [],
                "viewport": dict(vp),
                "visual_capture": {
                    "found": False,
                    "selector": "",
                    "outer_html": "",
                    "computed_styles": {},
                    "bounding_box": {},
                    "viewport": dict(vp),
                },
                "element": {},
                "viewport_geometry": dict(vp),
                "overflow": {},
            }
        detail = (out_text or "").strip()
    return False, ("Chrome did not produce a screenshot: "
                   + (detail[:400] or "no output"))


if __name__ == "__main__":
    sys.exit(_worker_main(sys.argv[1:]))
