"""Shared constants, text helpers, and ANSI primitives for the TUI.

This module is the leaves of the package DAG: it imports no sibling module, so
``input``, ``diff``, ``render``, ``commands`` and ``session`` can all depend on
it without a cycle.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import textwrap
import unicodedata

from ..command_aliases import TUI_COMMAND_ALIASES

_ALT_SCREEN_ON = ("\x1b[?1049h\x1b[?1007h\x1b[?1000l\x1b[?1006l"
                  "\x1b[?2004h\x1b[?25l\x1b[2J\x1b[H")

_ALT_SCREEN_OFF = ("\x1b[?2004l\x1b[?2026l\x1b[0m\x1b[r\x1b[?1007l\x1b[?1000l"
                   "\x1b[?1006l\x1b[?1049l\x1b[?25h")

_PASTE_START = "\x1b[200~"

_PASTE_END = "\x1b[201~"

MAX_PROMPT_ROWS = 6

_MAP_FILE_LIMIT = 40

_MAP_SYMBOL_LIMIT = 4

_MAP_SYMBOL_KINDS = ("function", "class", "classheader", "method")

_FILES_LIMIT = 60

_MOUSE_SGR_ON = "\x1b[?1007l\x1b[?1000h\x1b[?1006h"

_MOUSE_SGR_OFF = "\x1b[?1000l\x1b[?1006l\x1b[?1007h"

_SYNC_ON = "\x1b[?2026h"

_SYNC_OFF = "\x1b[?2026l"

_CLEAR = "\x1b[2J\x1b[H"

_HOME = "\x1b[H"

_HIDE_CURSOR = "\x1b[?25l"

_SHOW_CURSOR = "\x1b[?25h"

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_TERM_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b[PX^_][^\x1b]*(?:\x1b\\)?"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[@-Z\\-_]"
    r"|\x1b")

_TERM_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

_SGR_MOUSE_RE = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")

_PLAN_RE = re.compile(r"^\s*[-*]\s*\[([ xX!?])\]\s*(.*)$")

_SWAP_ARROW = "\u2192"


def _safe_glyph(unicode_ch: str, ascii_fallback: str) -> str:
    """BUG-010: ``unicode_ch`` when the active stdout encoding can represent it,
    else ``ascii_fallback``. A Windows ``cp1252`` console cannot encode arrows
    (``→``/``↳``) or box-drawing characters; emitting them bare raises
    UnicodeEncodeError or garbles the line. Call this at the point of output so
    the real (possibly redirected) stdout encoding is consulted."""
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        unicode_ch.encode(enc)
        return unicode_ch
    except (UnicodeEncodeError, LookupError):
        return ascii_fallback

_TAB_PREFIX = {
    "/con": "/consolidate ",
    "/pro": "/profile ",
    "/pre": "/preset ",
    "/pin": "/pin ",
    "/per": "/persona ",
    "/pic": "/picard ",
    "/aut": "/auto-delegate ",
    "/auto-r": "/auto-route ",
    "/cre": "/creative ",
    "/thi": "/think ",
    "/eff": "/effort ",
    "/mod": "/mode ",
    "/ser": "/servers",
    "/unl": "/unload ",
    "/hy": "/hybrid ",
    "/ar": "/arena ",
    "/la": "/lang ",
    "/im": "/image ",
    "/at": "/attach ",
    "/col": "/collapse ",
    "/br": "/branch ",
    "/sw": "/switch ",
}

_SLASH_COMMANDS = [
    "/help", "/keys", "/status", "/telemetry", "/cost", "/new", "/auto", "/auto!", "/plan",
    "/plan clear", "/plan execute",
    "/goal", "/consolidate", "/compact", "/profile", "/profiles", "/model", "/models",
    "/auto-delegate", "/auto-route", "/think", "/effort", "/mode", "/exec-mode",
    "/loop", "/bucle",
    "/creative", "/critic", "/issue", "/servers", "/unload", "/voice",
    "/apply", "/verify", "/skills", "/skill", "/skill-doctor", "/memory",
    "/procs", "/campaign", "/security", "/bench",
    "/theme", "/lang", "/persona", "/picard", "/image", "/attach",
    "/pin", "/rules", "/hybrid", "/arena",
    "/preset", "/presets", "/preajuste", "/preajustes",
    "/diff", "/btw", "/checkpoints", "/export", "/undo", "/checkout", "/run", "/fix", "/tools",
    "/tree", "/sessions", "/branch", "/switch", "/fork", "/clone", "/rewind",
    "/context", "/queue", "/worktree",
    "/git",
    "/update", "/reload",
    "/expand", "/collapse", "/steps",
    "/map", "/files",
    "/reset", "/sidebar", "/scroll", "/mouse", "/a11y", "/clear",
    "/visual",
    "/quit", "/exit",
    *TUI_COMMAND_ALIASES,
]

_KNOWN_KEYS = {
    "ENTER", "SHIFT_ENTER", "ALT_ENTER", "CTRL_J",
    "PASTE_START", "PASTE_END",
    "TAB", "BACKSPACE", "DELETE", "INSERT", "ESC",
    "UP", "DOWN", "LEFT", "RIGHT", "HOME", "END",
    "PAGE_UP", "PAGE_DOWN", "SHIFT_UP", "SHIFT_DOWN",
    "SHIFT_LEFT", "SHIFT_RIGHT", "ALT_PAGE_UP", "ALT_PAGE_DOWN",
    "WHEEL_UP", "WHEEL_DOWN", "MOUSE_CLICK",
    "CTRL_C", "CTRL_D", "CTRL_K", "CTRL_L",
    "CTRL_O", "CTRL_P", "CTRL_U", "CTRL_W", "F2", "F3", "SHIFT_TAB",
}

_PICKER_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

_AT_TOKEN_RE = re.compile(r"(?:^|(?<=[\s(\"'\[{]))@([^\s\"'()\]{}]*)$")

_TOOL_CARD_ID_RE = re.compile(r"^\s*\[(\d+)\]\s+[\u2713\u2717]")

def _untrusted_text(text) -> str:
    """`text` with terminal escape sequences and control characters removed
    (tabs and newlines kept), so repo or log content cannot retitle the window,
    write to the clipboard or move the cursor outside the pane it was given."""
    return _TERM_CONTROL_RE.sub("", _TERM_ESCAPE_RE.sub("", str(text or "")))

def enable_vt_mode(stream=None) -> bool:
    """Turn on VT100 processing where the platform needs permission.

    POSIX terminals already understand ANSI, so this is a no-op there. On
    Windows, `ENABLE_VIRTUAL_TERMINAL_PROCESSING` (0x0004) is set on
    STD_OUTPUT_HANDLE. Non-console handles (pipes, StringIO, redirected
    output) are expected to fail and must never crash the caller.
    """
    if os.name != "nt":
        return True
    try:                                  # ctypes.windll exists on Windows
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)          # STD_OUTPUT_HANDLE
        if handle in (0, -1):
            return False
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False

def _isatty(stream) -> bool:
    try:
        return bool(stream is not None and stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False

def _char_width(ch: str) -> int:
    """Cell width of one Unicode character: combining marks / variation
    selectors / zero-width formatters take 0, East Asian Wide/Fullwidth
    glyphs (CJK, many emoji) take 2, everything else 1."""
    if not ch:
        return 0
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(text: str) -> int:
    """Printable width of a string that may contain CSI escape sequences,
    honouring East Asian wide/fullwidth cells so box borders never misalign
    on emoji/CJK content (TUI-06)."""
    plain = _ANSI_RE.sub("", text)
    return sum(_char_width(ch) for ch in plain)


def _update_sgr_state(active_sgr: list[str], seq: str) -> None:
    """Track active SGR ANSI sequences across line breaks."""
    if not (seq.startswith("\x1b[") and seq.endswith("m")):
        return
    body = seq[2:-1]
    if body == "" or body == "0":
        active_sgr.clear()
        return
    parts = body.split(";")
    if parts[0] == "0":
        active_sgr.clear()
        if len(parts) > 1:
            active_sgr.append("\x1b[" + ";".join(parts[1:]) + "m")
        return
    active_sgr.append(seq)


def _wrap_ansi_text(text: str, width: int, *,
                    subsequent_indent: str = "") -> list[str]:
    """Wrap one logical line to at most `width` printable cells, preserving
    grapheme clusters, East Asian wide characters, and ANSI SGR styling.

    Never splits an ANSI escape sequence or detaches a combining mark from its
    base character. Any SGR style active across a line break is reset with
    ``\\x1b[0m`` at the end of the line and re-applied at the start of the
    continuation line so colors/bold never bleed into adjacent panes.

    ``subsequent_indent`` is prepended to every continuation line and its
    display width is subtracted from the available cells, giving transcripts
    a hanging/gutter indent instead of ragged column-0 wraps.
    """
    width = max(1, int(width))
    s = str(text or "")
    if not s:
        return [""]

    # Tokenize into ("ansi", seq) and ("char", cluster, cell_width)
    tokens: list[tuple] = []
    i = 0
    n = len(s)
    while i < n:
        match = _ANSI_RE.match(s, i)
        if match:
            tokens.append(("ansi", match.group(0), 0))
            i = match.end()
            continue
        ch = s[i]
        cw = _char_width(ch)
        if cw == 0 and tokens and tokens[-1][0] == "char":
            prev_kind, prev_str, prev_w = tokens[-1]
            tokens[-1] = (prev_kind, prev_str + ch, prev_w)
        else:
            tokens.append(("char", ch, cw))
        i += 1

    if not any(tok[0] == "char" for tok in tokens):
        return [s]

    lines: list[str] = []
    cur: list[tuple] = []
    cur_sgr: list[str] = []
    line_w = 0
    has_nonspace = False
    # (token_index_in_cur, sgr_snapshot_after_space, width_after_space)
    last_space: tuple[int, list[str], int] | None = None
    cont_prefix = str(subsequent_indent or "")
    cont_w = _display_width(cont_prefix)

    def _line_prefix() -> str:
        return cont_prefix if lines else ""

    def _line_limit() -> int:
        return max(1, width - (cont_w if lines else 0))

    def _emit_tokens(toks: list[tuple], sgr_end: list[str]) -> str:
        raw = "".join(t[1] for t in toks)
        if sgr_end and not raw.endswith("\x1b[0m"):
            raw += "\x1b[0m"
        return _line_prefix() + raw

    idx = 0
    total_toks = len(tokens)
    while idx < total_toks:
        kind, val, cw = tokens[idx]
        if kind == "ansi":
            cur.append((kind, val, 0))
            _update_sgr_state(cur_sgr, val)
            idx += 1
            continue

        limit = _line_limit()
        # Attach trailing reset-SGR right after a line reaches full width
        # rather than wrapping just `\x1b[0m` onto a blank continuation line.
        if line_w + cw <= limit or line_w == 0:
            cur.append((kind, val, cw))
            line_w += cw
            if val != " ":
                has_nonspace = True
            elif has_nonspace:
                last_space = (len(cur), list(cur_sgr), line_w)
            idx += 1
            # Greedily consume any immediately following SGR reset if we are
            # now at the exact width boundary.
            if line_w >= limit:
                while idx < total_toks and tokens[idx][0] == "ansi":
                    nval = tokens[idx][1]
                    if nval in ("\x1b[0m", "\x1b[m"):
                        cur.append(("ansi", nval, 0))
                        _update_sgr_state(cur_sgr, nval)
                        idx += 1
                    else:
                        break
            continue

        # Overflow: break at last_space if available, else hard-break.
        if last_space is not None:
            split_at, space_sgr, _ = last_space
            head_toks = cur[:split_at]
            tail_toks = cur[split_at:]
            lines.append(_emit_tokens(head_toks, space_sgr))
            # Re-process the tail against the continuation line's narrower
            # limit (it may contain a long word or further wrap points).
            cur = [("ansi", seq, 0) for seq in space_sgr]
            cur_sgr = list(space_sgr)
            tokens = tail_toks + tokens[idx:]
            idx = 0
            total_toks = len(tokens)
            line_w = 0
            has_nonspace = False
            last_space = None
            continue

        lines.append(_emit_tokens(cur, cur_sgr))
        cur = [("ansi", seq, 0) for seq in cur_sgr]
        line_w = 0
        has_nonspace = False
        last_space = None

    if cur or not lines:
        lines.append(_emit_tokens(cur, cur_sgr))
    return lines

def _truncate_visible(text: str, width: int) -> str:
    """Cut `text` to `width` printable cells without splitting ANSI or a
    wide (2-cell) character, and never split a combining mark off its base."""
    width = max(0, int(width))
    out: list[str] = []
    used = 0
    i = 0
    while i < len(text) and used < width:
        match = _ANSI_RE.match(text, i)
        if match:
            out.append(match.group(0))
            i = match.end()
            continue
        ch = text[i]
        w = _char_width(ch)
        if w and used + w > width:
            break
        out.append(ch)
        used += w
        i += 1
    result = "".join(out)
    # Do not let a truncated colored string bleed into the next pane.
    if "\x1b[" in result and not result.endswith("\x1b[0m"):
        result += "\x1b[0m"
    return result


def _fit(text: str, width: int) -> str:
    """Truncate (ANSI-aware) and pad one rendered line to `width`."""
    width = max(0, int(width))
    cut = _truncate_visible(str(text), width)
    pad = width - _display_width(cut)
    return cut + (" " * max(0, pad))

def _headless_rows(label: str, text, width: int) -> list[str]:
    """Plain `label: text` rows for headless output, wrapped to `width`.
    Continuation rows keep the label and the source line's indentation."""
    width = max(20, int(width or 80))
    prefix = f"{label}: "
    rows: list[str] = []
    for raw in str(text).splitlines() or [""]:
        indent = min(len(raw) - len(raw.lstrip(" ")), width // 4)
        rows.extend(textwrap.wrap(
            prefix + raw, width=width,
            subsequent_indent=" " * (len(prefix) + indent),
            replace_whitespace=False, break_long_words=True,
            break_on_hyphens=False) or [prefix.rstrip()])
    return rows

_SR_TRUE = ("1", "true", "yes", "on")

_SR_GLYPHS = {
    "\u2713": "ok", "\u2717": "failed", "\u2192": "->", "\u25b8": ">",
    "\u2502": "|", "\u2026": "...", "\u2588": "#", "\u2591": "-",
    "\u2014": "-", "\u2013": "-",
}

_SR_BOX_RE = re.compile(r"[\u2500-\u257f\u2580-\u259f]")

_SR_SPINNER_RE = re.compile(r"[\u2800-\u28ff]")

_SR_KIND_TAGS = {"tool_card": "TOOL", "diff": "DIFF", "error": "ERROR",
                 "assistant": "ANSWER", "usage": "USAGE"}


def screen_reader_requested(cfg=None, environ=None) -> bool:
    """True when the screen-reader TUI is requested: ``ACCESSIBLE=1``,
    ``PEDACITO_SCREEN_READER=1``, or ``screen_reader_mode`` in the config."""
    env = os.environ if environ is None else environ
    for name in ("ACCESSIBLE", "PEDACITO_SCREEN_READER"):
        if str(env.get(name) or "").strip().lower() in _SR_TRUE:
            return True
    return bool(getattr(cfg, "screen_reader_mode", False))


def sr_tag(kind, text) -> str:
    """The semantic label of one transcript row: TOOL, DIFF, ERROR, ANSWER,
    PERMISSION, or STATUS for everything else."""
    tag = _SR_KIND_TAGS.get(str(kind))
    if tag:
        return tag
    body = str(text or "").lstrip()
    if body.startswith(("[Permission Required", "permission:")):
        return "PERMISSION"
    return "STATUS"


def sr_plain(text) -> str:
    """`text` with box-drawing and block glyphs turned into ASCII and braille
    spinner frames removed, so a screen reader hears words, not art."""
    out = str(text or "")
    for glyph, word in _SR_GLYPHS.items():
        out = out.replace(glyph, word)
    out = _SR_BOX_RE.sub("-", out)
    return _SR_SPINNER_RE.sub("", out)


def sr_encode(text: str, encoding: str = "utf-8") -> str:
    """`text` restricted to what `encoding` can store, so a cp1252 console
    shows '?' for an unrepresentable character instead of raising."""
    try:
        return text.encode(encoding, errors="replace").decode(encoding)
    except LookupError:
        return text.encode("ascii", errors="replace").decode("ascii")


def sr_rows(tag: str, text, encoding: str = "utf-8") -> list[str]:
    """One ``[TAG] line`` per source line: plain text, never wrapped, so each
    line is announced on its own."""
    rows = []
    for line in sr_plain(text).splitlines() or [""]:
        rows.append(sr_encode(f"[{tag}] {line}".rstrip(), encoding))
    return rows


def _compact_tokens(n) -> str:
    """14,200 -> 14.2k; small values stay exact (the telemetry footer)."""
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        return "0"
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.1f}m"
    if abs(n) >= 1000:
        return f"{n / 1000:.1f}k"
    return f"{n:,}"

def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default

def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

def _meter(pct: float, width: int = 16) -> tuple[str, str, str]:
    """(bar, ANSI color, state): green <70, amber 70-85, red >85."""
    pct = max(0.0, min(100.0, _as_float(pct)))
    filled = max(0, min(width, int(round(pct / 100 * width))))
    bar = "\u2588" * filled + "\u2591" * (width - filled)
    if pct > 85:
        return bar, "31", "high"
    if pct >= 70:
        return bar, "33", "warn"
    return bar, "32", "ok"

def _active_label(value) -> str:
    """Normalise `active_model_role` (dict or display string) to one line."""
    if value is None:
        return "worker"
    if isinstance(value, str):
        return value.strip() or "worker"
    if isinstance(value, dict):
        profile = str(value.get("profile") or "")
        model = str(value.get("model") or "")
        role = str(value.get("role") or "")
        specialty = str(value.get("specialty") or "")
        label = profile or model or "model"
        detail = "/".join(part for part in (role, specialty) if part)
        if detail:
            return f"{label} [{detail}]"
        return label
    return str(value)

def _screen_size(default=(100, 30)) -> tuple[int, int]:
    try:
        size = shutil.get_terminal_size(default)
    except (OSError, ValueError):
        size = os.terminal_size(default)
    return max(40, int(size.columns)), max(12, int(size.lines))


# --- WP-91104: explicit timeout stops + one-click Resume copy ---------------

def tui_localized(key: str, fallback: str, lang: str | None = None,
                  **params) -> str:
    """i18n with an explicit English fallback.

    ``i18n.t`` degrades to the raw key when a locale is missing the entry; a
    timeout/resume key that has not been translated into all 7 locales yet
    must still read as a sentence, so an untranslated key falls back to the
    bundled English copy here."""
    from .. import i18n
    text = i18n.t(key, lang=lang, **params)
    if text == key:
        return fallback.format(**params) if params else fallback
    return text


def timeout_stop_notice(text: str, lang: str | None = None) -> str:
    """The explicit stop line for a timeout-stopped task.

    Returns ``""`` when ``text`` is not a timeout stop. Never rewrites a
    user cancel into a timeout: the loop's ``timeout_reason_from_text``
    classifier does the recognition (it deliberately returns ``("", "")``
    for real user cancellations), and this wrapper only localizes the copy
    with the same limit the canonical message carries."""
    try:
        from ..loop.types import timeout_reason_from_text as _classify
        kind, msg = _classify(str(text or ""))
    except Exception:
        kind, msg = "", ""
    if not kind:
        return ""
    key = "timeout.progress" if kind == "progress_timeout" \
        else "timeout.max_task_seconds"
    fallback = ("Timed out after {seconds}s waiting on model"
                if kind == "progress_timeout"
                else "Reached max_task_seconds ({seconds}s)")
    seconds = _timeout_limit_text(str(msg or text or "")) \
        or _timeout_limit_text(str(text or ""))
    if not seconds:
        return ("Timed out waiting on model"
                if kind == "progress_timeout" else "Reached max_task_seconds")
    return tui_localized(key, fallback, lang=lang, seconds=seconds)


def _timeout_limit_text(text: str) -> str:
    """The ``(123s)`` / ``=123`` limit in a timeout stop text, as text."""
    m = re.search(r"[((=]\s*(\d+(?:\.\d+)?)\s*s?\)?", str(text or ""))
    return m.group(1) if m else ""


def timeout_resume_hint(lang: str | None = None,
                        checkpoint_id: str = "") -> str:
    """The one-step Resume hint after a timeout stop."""
    cp = str(checkpoint_id or "").strip()
    if cp:
        return tui_localized(
            "resume.hint",
            "Resume: run the same task again \u2014 it continues from the "
            "saved turn context and checkpoint ({checkpoint_id}).",
            lang=lang, checkpoint_id=cp)
    return tui_localized(
        "resume.hint",
        "Resume: run the same task again \u2014 it continues from the saved "
        "turn context.",
        lang=lang)
