"""Raw key readers, prompt editing and the @ picker."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from .. import i18n
from .. import select as select_mod
from .common import _ANSI_RE, _AT_TOKEN_RE, _KNOWN_KEYS, _MOUSE_SGR_OFF, _MOUSE_SGR_ON, _PASTE_END, _PICKER_IMAGE_EXTS, _SGR_MOUSE_RE, _SLASH_COMMANDS, _TAB_PREFIX, _TOOL_CARD_ID_RE, _untrusted_text

def _windows_key_sequence(code: str) -> str:
    """msvcrt's second byte -> the equivalent VT escape sequence."""
    return {
        "H": "\x1b[A", "P": "\x1b[B", "K": "\x1b[D", "M": "\x1b[C",
        "G": "\x1b[H", "O": "\x1b[F", "S": "\x1b[3~",
        "I": "\x1b[5~", "Q": "\x1b[6~",
        "<": "\x1bOQ",           # F2 on the Windows console
        "=": "\x1bOR",           # F3 on the Windows console
        "R": "\x1b[2~",          # Insert (recognised as UNKNOWN)
        "\x8f": "\x1b[Z",        # Shift+Tab (TUI-06)
    }.get(code, "")


def _normalize_windows_paste(text: str) -> str:
    """TUI-06: Windows console paste injects CR/LF directly (no bracketed
    paste). CRLF pairs and multi-char `\r` bursts become newlines so a
    multi-line paste inserts instead of submitting every line; a lone `\r`
    (Enter) stays ENTER."""
    if not text:
        return text
    normalized = text.replace("\r\n", "\n")
    if len(normalized) > 1 and "\r" in normalized:
        # A burst of characters: a paste. Remaining lone \r are line breaks.
        normalized = normalized.replace("\r", "\n")
    return normalized


def parse_escape_sequence(buf: str) -> tuple[str, int]:
    """Parse the first key event in `buf`; return `(key_name, consumed)`.

    `key_name` is one of the named navigation/editing keys, a single printable
    character, or `""` when the buffer holds an incomplete sequence (the raw
    reader then waits for more bytes). Bursts of two or more Up/Down arrows in
    the same drain window are classified as WHEEL_UP/WHEEL_DOWN: that is the
    `?1007h` Alternate Scroll contract terminals use for the mouse wheel.
    """
    if not buf:
        return "", 0

    # SGR mouse wheel and click events, before the generic CSI checks.
    match = _SGR_MOUSE_RE.match(buf)
    if match:
        button = int(match.group(1))
        press = match.group(4) == "M"
        key = {64: "WHEEL_UP", 65: "WHEEL_DOWN"}.get(button)
        if key:
            return key, match.end()
        if (button & 0x43) == 0 and press:
            return "MOUSE_CLICK", match.end()
        return "UNKNOWN", match.end()

    # Alternate-scroll bursts. Count repeated sequences so one drain returns
    # WHEEL rather than leaking N history events into the prompt.
    for seq, key in (("\x1b[A", "UP"), ("\x1b[B", "DOWN"),
                     ("\xe0H", "UP"), ("\xe0P", "DOWN")):
        if buf.startswith(seq):
            count = 0
            pos = 0
            while buf.startswith(seq, pos):
                count += 1
                pos += len(seq)
            if count >= 2:
                return ("WHEEL_UP" if key == "UP" else "WHEEL_DOWN", pos)
            return key, len(seq)

    exact = {
        "\x1b[200~": "PASTE_START",
        "\x1b[201~": "PASTE_END",
        "\x1b[13;2u": "SHIFT_ENTER",
        "\x1b[27;2;13~": "SHIFT_ENTER",
        "\x1b\r": "ALT_ENTER",
        "\x1b\n": "ALT_ENTER",
        "\x1b[5~": "PAGE_UP",
        "\x1b[6~": "PAGE_DOWN",
        "\x1b[5;3~": "ALT_PAGE_UP",
        "\x1b[6;3~": "ALT_PAGE_DOWN",
        "\x1b[1;2A": "SHIFT_UP",
        "\x1b[1;2B": "SHIFT_DOWN",
        "\x1b[D": "LEFT",
        "\x1b[C": "RIGHT",
        "\x1b[1;2C": "SHIFT_RIGHT",
        "\x1b[1;2D": "SHIFT_LEFT",
        "\x1b[3~": "DELETE",
        "\x1b[2~": "INSERT",
        "\x1b[H": "HOME",
        "\x1b[F": "END",
        "\x1b[1~": "HOME",
        "\x1b[4~": "END",
        "\x1b[7~": "HOME",
        "\x1b[8~": "END",
        "\x1bOQ": "F2",
        "\x1b[12~": "F2",
        "\x1bOR": "F3",
        "\x1b[13~": "F3",
        "\x1b[Z": "SHIFT_TAB",
        "\x00I": "PAGE_UP", "\xe0I": "PAGE_UP",
        "\x00Q": "PAGE_DOWN", "\xe0Q": "PAGE_DOWN",
        "\x00G": "HOME", "\xe0G": "HOME",
        "\x00O": "END", "\xe0O": "END",
        "\x00S": "DELETE", "\xe0S": "DELETE",
        "\x00<": "F2", "\xe0<": "F2",
        "\x00=": "F3", "\xe0=": "F3",
    }
    for seq, key in exact.items():
        if buf.startswith(seq):
            return key, len(seq)

    # Remaining SS3 sequences (F1-F4 and friends): consume one final byte.
    if buf.startswith("\x1bO"):
        if len(buf) < 3:
            return "", 0
        return "UNKNOWN", 3

    # Generic CSI sequence. Incomplete prefixes wait for more bytes.
    if buf.startswith("\x1b["):
        match = re.match(r"\x1b\[[0-9;?]*[A-Za-z~]", buf)
        if match:
            return "UNKNOWN", match.end()
        return "", 0

    # A lone ESC: the reader gives it a short drain grace before returning it,
    # so Alt+key sequences are not mistaken for Escape.
    if buf.startswith("\x1b"):
        if len(buf) == 1:
            return "ESC", 1
        return "ALT_" + buf[1].upper(), 2

    char = buf[0]
    controls = {
        "\r": "ENTER", "\n": "CTRL_J", "\t": "TAB",
        "\x7f": "BACKSPACE", "\x08": "BACKSPACE",
        "\x01": "HOME", "\x05": "END",
        "\x03": "CTRL_C", "\x04": "CTRL_D",
        "\x0b": "CTRL_K", "\x0c": "CTRL_L",
        "\x10": "CTRL_P",
        "\x0f": "CTRL_O",
        "\x15": "CTRL_U", "\x17": "CTRL_W",
    }
    if char in controls:
        return controls[char], 1
    return char, 1


def extract_at_query(buf: str, cursor_pos: int | None = None
                     ) -> tuple[int, int, str] | None:
    """Extract an active `@query` mention ending at `cursor_pos`.

    Returns `(at_start_index, cursor_end_index, query)` when the cursor is
    positioned right after `@` or `@<query>` (preceded by start-of-input or
    whitespace/opening delimiter), or `None` when no `@` mention is active.
    """
    text = str(buf or "")
    pos = len(text) if cursor_pos is None else max(0, min(int(cursor_pos), len(text)))
    before = text[:pos]
    line_start = before.rfind("\n") + 1
    line_before = before[line_start:]
    match = _AT_TOKEN_RE.search(line_before)
    if not match:
        return None
    query = match.group(1)
    at_start = line_start + match.start()
    return at_start, pos, query


def _fuzzy_subsequence_score(query: str, target: str) -> int | None:
    """Return a positive fuzzy match score if `query` matches `target`, else None."""
    if not query:
        return 1
    q = query.lower()
    t = target.lower()
    if q == t:
        return 1000
    base = t.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    if base == q:
        return 950 - min(40, len(t))
    if base.startswith(q):
        return 850 - min(60, len(t))
    if t.startswith(q):
        return 800 - min(60, len(t))
    idx = t.find(q)
    if idx != -1:
        boundary_bonus = 60 if (idx == 0 or t[idx - 1] in "/._-:") else 0
        return 650 + boundary_bonus - min(80, idx) - min(60, len(t))
    # Subsequence match with consecutive/boundary bonuses
    q_idx = 0
    score = 300
    last_match = -2
    for t_idx, ch in enumerate(t):
        if q_idx < len(q) and ch == q[q_idx]:
            if t_idx == last_match + 1:
                score += 15
            elif t_idx == 0 or t[t_idx - 1] in "/._-:":
                score += 12
            else:
                score -= min(8, t_idx - last_match)
            last_match = t_idx
            q_idx += 1
            if q_idx == len(q):
                break
    if q_idx < len(q):
        return None
    return max(1, score - min(60, len(t)))


def fuzzy_rank_picker_candidates(query: str, candidates: list[dict],
                                 limit: int = 6) -> list[dict]:
    """Pure deterministic fuzzy ranking over file, symbol, and image candidates.

    Each candidate dict has `{"kind": "file"|"symbol"|"image", "value": str,
    "label": str, "detail": str}`. Returns up to `limit` highest-scoring items.
    """
    q = str(query or "").strip()
    kind_priority = {"file": 0, "image": 1, "symbol": 2}
    scored: list[tuple[int, int, str, dict]] = []
    for item in candidates or ():
        if not isinstance(item, dict):
            continue
        value = str(item.get("value") or "")
        label = str(item.get("label") or value)
        kind = str(item.get("kind") or "file")
        if not value:
            continue
        s_val = _fuzzy_subsequence_score(q, value)
        s_lbl = _fuzzy_subsequence_score(q, label)
        best = max(
            s_val if s_val is not None else -1,
            s_lbl if s_lbl is not None else -1,
        )
        if best < 0:
            continue
        scored.append((-best, kind_priority.get(kind, 9), value.lower(), item))
    scored.sort(key=lambda row: (row[0], row[1], row[2]))
    max_items = max(1, int(limit)) if limit else 6
    return [row[3] for row in scored[:max_items]]


class InputMixin:
    """Raw key readers, prompt editing and the @ picker."""

    # --- raw key input -----------------------------------------------------
    def _readline(self) -> str | None:
        """One line, or None at EOF. Headless scripts use this stream reader.

        A pipe can deliver several commands in one read, and a lone ``\\r`` is
        a line break too (``printf '/status\\r/quit\\r'``). Split on any line
        ending, keep the remainder FIFO for the next call, and never drop a
        command (H5-37): ``_run_headless`` then executes every line in order,
        with ``/quit`` last.
        """
        with self._input_lock:
            pending = getattr(self, "_line_pending", None)
            if pending:
                return pending.pop(0)
            stream = self.stdin
            if stream is None:
                return None
            # WP-9107 / W010: a screen-reader cooked read must never wedge on
            # PEP 475's EINTR retry — poll the fd and honour the signal/cancel
            # flags between polls (idle double Ctrl+C exits, Ctrl+C during a
            # permission prompt aborts it).
            if getattr(self, "screen_reader", False) and getattr(self, "interactive", False):
                return self._readline_screen_reader(stream)
            return self._readline_from_stream(stream)

    def _readline_from_stream(self, stream) -> str | None:
        readline = getattr(stream, "readline", None)
        if callable(readline):
            try:
                raw = readline()
            except (EOFError, KeyboardInterrupt, OSError):
                return None
        else:
            try:
                raw = next(iter(stream))
            except (StopIteration, TypeError):
                return None
        if raw == "" or raw is None:
            return None
        text = str(raw).replace("\r\n", "\n").replace("\r", "\n")
        parts = text.split("\n")
        if parts and parts[-1] == "":
            parts.pop()
        if not parts:
            return ""
        if len(parts) > 1:
            self._line_pending = parts[1:]
        return parts[0]

    def _readline_screen_reader(self, stream) -> str | None:
        """Cooked line read for screen-reader mode that never wedges on Ctrl+C.

        `stdin.readline()` blocks inside a PEP 475-retried syscall after EINTR,
        so a bare read swallows `SIGINT` until Enter. Instead poll `select` and
        check the signal/cancel/quit flags between polls (W010).

        Returns a full line (newline stripped), ``""`` when an interrupt or
        cancel arrived (the caller then observes the flag), or None at EOF.
        """
        fd = None
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            fd = None
        if fd is None:
            # StringIO / fake-TTY stdin: no real fd to poll, fall back.
            return self._readline_from_stream(stream)
        import select
        buf = getattr(self, "_sr_buf", b"")
        while True:
            if getattr(self, "_sigint_pending", False):
                return ""
            cancel = getattr(self, "_perm_cancel", None)
            if cancel is not None and cancel.is_set():
                return ""
            if getattr(self, "_quit", False) or getattr(self, "_closed", False):
                return None
            if b"\n" in buf:
                raw, self._sr_buf = buf.split(b"\n", 1)
                return self._sr_line(raw)
            try:
                ready, _w, _x = select.select([fd], [], [], 0.05)
            except (OSError, ValueError):
                return None
            if not ready:
                continue
            try:
                chunk = os.read(fd, 4096)
            except (KeyboardInterrupt, OSError):
                return None
            if not chunk:
                if buf:
                    raw, self._sr_buf = buf, b""
                    return self._sr_line(raw)
                return None
            buf += chunk

    def _sr_line(self, raw: bytes) -> str:
        try:
            return raw.decode("utf-8", "replace").rstrip("\r")
        except Exception:
            return str(raw)

    def _enter_raw_mode(self) -> None:
        """cbreak on POSIX; msvcrt needs no mode."""
        if os.name == "nt":
            return
        try:
            import termios
            import tty
            fd = self.stdin.fileno()
            self._old_termios = termios.tcgetattr(fd)
            # From the first tty mutation onward even a partial setup must
            # restore ECHO on exit (including a signal during setcbreak).
            self._raw_mode = True
            tty.setcbreak(fd)
            # Disable ICRNL so Enter arrives as \r and Ctrl+J arrives as \n.
            attrs = termios.tcgetattr(fd)
            attrs[0] &= ~termios.ICRNL
            # TUI-02: disable ISIG so Ctrl+C arrives as \x03 (decoded to the
            # CTRL_C key) instead of raising KeyboardInterrupt straight out of
            # the loop and killing the whole TUI. A safe SIGINT handler is
            # installed as a fallback for external kill -INT.
            attrs[3] &= ~termios.ISIG
            termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
        except (AttributeError, ImportError, OSError, ValueError):
            self._restore_raw_mode()

    def _restore_raw_mode(self) -> None:
        if not self._raw_mode:
            return
        self._raw_mode = False
        attrs = self._old_termios
        self._old_termios = None
        if attrs is None or os.name == "nt":
            return
        try:
            import termios
            fd = self.stdin.fileno()
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except (AttributeError, ImportError, OSError, ValueError):
            pass

    def _read_raw_chunk(self, wait: float) -> bool:
        """Read available bytes/keys into `self._raw_buf`; False on timeout."""
        wait = max(0.0, float(wait))
        fd = None
        try:
            fd = self.stdin.fileno()
        except (AttributeError, OSError, ValueError):
            fd = None
        # StringIO/fake TTY tests (and redirected stdin) use the deterministic
        # line-backed fallback on every platform, including Windows CI.
        if fd is None:
            return self._read_fake_chunk(wait)
        if os.name == "nt":
            return self._read_windows_chunk(wait)
        try:
            import select
            ready, _w, _x = select.select([fd], [], [], wait)
        except (ImportError, OSError, ValueError):
            return False
        if not ready:
            return False
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            return False
        if not chunk:
            return False
        self._raw_buf += self._decoder.decode(chunk)
        return True

    def _read_windows_chunk(self, wait: float) -> bool:
        try:
            import msvcrt
        except ImportError:
            return False
        deadline = time.monotonic() + wait
        while not msvcrt.kbhit():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        text = ""
        while msvcrt.kbhit():
            char = msvcrt.getwch()
            if char in ("\x00", "\xe0"):
                code = msvcrt.getwch() if msvcrt.kbhit() else ""
                text += _windows_key_sequence(code)
            else:
                text += char
        if not text:
            return False
        text = _normalize_windows_paste(text)
        self._raw_buf += text
        return True

    def _read_fake_chunk(self, wait: float) -> bool:
        """Deterministic fallback for StringIO/fake TTY tests."""
        if self._raw_buf:
            return True
        line = self._readline()
        if line is None:
            return False
        self._raw_buf += line + "\r"
        return True

    def _read_bracketed_paste(self, idle_timeout: float = 0.5,
                              max_bytes: int = 262144) -> str:
        """Buffer pasted bytes after PASTE_START until PASTE_END arrives."""
        deadline = time.monotonic() + max(0.05, float(idle_timeout))
        while True:
            end_idx = self._raw_buf.find(_PASTE_END)
            if end_idx != -1:
                pasted = self._raw_buf[:end_idx]
                self._raw_buf = self._raw_buf[end_idx + len(_PASTE_END):]
                return pasted
            if len(self._raw_buf) >= max_bytes:
                pasted = self._raw_buf[:max_bytes]
                self._raw_buf = self._raw_buf[max_bytes:]
                return pasted
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pasted = self._raw_buf
                self._raw_buf = ""
                return pasted
            if self._read_raw_chunk(min(0.05, remaining)):
                deadline = time.monotonic() + max(0.05, float(idle_timeout))

    def read_key_event(self, timeout: float = 0.05) -> str | None:
        """Read one parsed key event, or None when `timeout` expires.

        POSIX uses cbreak + `select`; Windows uses `msvcrt.kbhit`/`getwch`.
        After the first bytes arrive, a 12 ms drain window catches wheel
        bursts from `?1007h` terminls and complete escape sequences.
        """
        if not self.interactive:
            return None
        deadline = time.monotonic() + max(0.0, float(timeout))
        if not self._raw_buf:
            while not self._raw_buf:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._read_raw_chunk(min(0.02, remaining))
        # A wheel notch arrives as a rapid burst of arrows. Wait 12 ms once
        # data is present, without extending a tiny explicit timeout.
        drain_until = time.monotonic() + 0.012
        stop = min(deadline, drain_until) if timeout < 0.012 else drain_until
        while time.monotonic() < stop:
            remaining = stop - time.monotonic()
            if not self._read_raw_chunk(max(0.0, remaining)):
                break
        while True:
            key, used = parse_escape_sequence(self._raw_buf)
            if key:
                # A lone ESC might be the start of Alt+key or a CSI sequence.
                if key == "ESC" and len(self._raw_buf) == 1:
                    if self._read_raw_chunk(0.012):
                        continue
                if key in ("WHEEL_UP", "WHEEL_DOWN", "MOUSE_CLICK"):
                    match = _SGR_MOUSE_RE.match(self._raw_buf)
                    if match:
                        self._last_mouse_col = int(match.group(2))
                        self._last_mouse_row = int(match.group(3))
                    else:
                        self._last_mouse_col = 0
                        self._last_mouse_row = 0
                self._raw_buf = self._raw_buf[used:]
                return key
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if not self._read_raw_chunk(min(0.02, remaining)):
                return None

    # --- prompt editing ----------------------------------------------------
    def _line_bounds(self, pos: int | None = None) -> tuple[int, int]:
        """Return `(start, end)` offsets of the logical line containing `pos`."""
        buf = self.input_buf
        p = max(0, min(int(self.cursor_pos if pos is None else pos), len(buf)))
        start = buf.rfind("\n", 0, p) + 1
        end = buf.find("\n", p)
        if end == -1:
            end = len(buf)
        return start, end

    def _cursor_line_col(self) -> tuple[int, int, list[str]]:
        """Return `(line_idx, col, lines)` for the current cursor position."""
        buf = self.input_buf
        pos = max(0, min(int(self.cursor_pos), len(buf)))
        lines = buf.split("\n")
        before = buf[:pos]
        line_idx = before.count("\n")
        last_nl = before.rfind("\n")
        col = pos - (last_nl + 1)
        return line_idx, col, lines

    def _offset_for_line_col(self, lines: list[str], line_idx: int,
                             col: int) -> int:
        line_idx = max(0, min(int(line_idx), len(lines) - 1))
        col = max(0, min(int(col), len(lines[line_idx])))
        return sum(len(ln) + 1 for ln in lines[:line_idx]) + col

    def _has_line_continuation(self) -> int | None:
        """Return index of a lone trailing `\\` right before cursor, or None.

        Only active in interactive mode so headless scripted inputs are never
        intercepted.
        """
        if self.headless or not self.input_buf:
            return None
        pos = max(0, min(int(self.cursor_pos), len(self.input_buf)))
        idx = pos - 1
        if idx < 0 or self.input_buf[idx] != "\\":
            return None
        slashes = 0
        i = idx
        while i >= 0 and self.input_buf[i] == "\\":
            slashes += 1
            i -= 1
        return idx if (slashes % 2 == 1) else None

    def handle_paste(self, text: str) -> str:
        """Insert sanitized bracketed-paste text at cursor without submitting."""
        normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
        cleaned = _untrusted_text(normalized)
        if self._switcher_open:
            self._switcher_set_query(self._switcher_query + cleaned.replace("\n", " "))
            return self.input_buf
        if getattr(self, "_sessions_browser_open", False):
            self._sessions_browser_set_query(
                self._sessions_browser_query
                + cleaned.replace("\n", " "))
            return self.input_buf
        if cleaned:
            self._insert_text(cleaned)
        return self.input_buf

    def _insert_text(self, text: str) -> None:
        pos = max(0, min(int(self.cursor_pos), len(self.input_buf)))
        self.input_buf = (self.input_buf[:pos] + text
                          + self.input_buf[pos:])
        self.cursor_pos = pos + len(text)
        self._sync_picker()
        self._dirty = True

    def _history_prev(self) -> None:
        if not self.command_history:
            return
        # A caller may seed command_history directly; treat a mismatched
        # position as "at the draft" so the typed text is saved and restored.
        if (self._history_pos >= len(self.command_history)
                or (self._history_pos == 0 and self.input_buf
                    and not self._history_draft
                    and self.input_buf != self.command_history[0])):
            self._history_draft = self.input_buf
            self._history_pos = len(self.command_history)
        self._history_pos = max(0, self._history_pos - 1)
        self.input_buf = self.command_history[self._history_pos]
        self.cursor_pos = len(self.input_buf)
        self._dirty = True

    def _history_next(self) -> None:
        if not self.command_history:
            return
        if self._history_pos < len(self.command_history) - 1:
            self._history_pos += 1
            self.input_buf = self.command_history[self._history_pos]
        else:
            self._history_pos = len(self.command_history)
            self.input_buf = self._history_draft
        self.cursor_pos = len(self.input_buf)
        self._dirty = True

    def _submit_input(self) -> bool:
        line = self.input_buf.strip()
        # A decision can arrive while the main loop is reading Enter. Don't
        # consume the draft or send it to the steering inbox in that window.
        if self._perm_waiting or self._modal_ready.is_set():
            return not self._quit
        if not line.startswith("/") or line.startswith(("/steer ", "/control steer ")):
            state = self._control_snapshot
            if not self._control_remote and self._task_running:
                state = self._local_snapshot()
            if self._control_blocked(state):
                return not self._quit
        self.input_buf = ""
        self.cursor_pos = 0
        self.picker_open = False
        self.picker_items = []
        self.picker_index = 0
        self._picker_dismissed_at = None
        self.slash_popup_open = False
        self.slash_popup_items = []
        self.slash_popup_index = 0
        self._slash_popup_scroll = 0
        self._slash_popup_navigated = False
        self.scroll_to_bottom()
        self.sidebar_scroll_offset = 0
        self._history_pos = len(self.command_history)
        self._history_draft = ""
        if not line:
            self._dirty = True
            return not self._quit
        if not self.command_history or self.command_history[-1] != line:
            self.command_history.append(line)
        self._history_pos = len(self.command_history)
        self._last_sent_input = line
        # TUI-01: a line typed while a task runs steers mid-run instead of
        # dispatching a competing task.
        if (not line.startswith("/") and getattr(self, "_task_running", False)
                and self.interactive):
            self._steer_line(line)
            self._dirty = True
            return not self._quit
        result = self.handle_line(line)
        self._dirty = True
        return result

    def _restore_last_sent(self) -> None:
        """Esc on an empty editor: pull the last sent line back for correction."""
        self.input_buf = self._last_sent_input
        self.cursor_pos = len(self.input_buf)
        self._last_sent_input = ""
        self._preferred_col = None
        self._append("Restored last message for editing", "system")
        self._dirty = True

    def _complete(self) -> None:
        text = self.input_buf
        pos = max(0, min(int(self.cursor_pos), len(text)))
        pre, post = text[:pos], text[pos:]
        stripped = pre.lstrip()
        if not stripped.startswith("/"):
            return
        # A slash command name with no argument yet.
        if " " not in stripped:
            completion = _TAB_PREFIX.get(stripped)
            if completion is None:
                matches = [cmd for cmd in _SLASH_COMMANDS
                           if cmd.startswith(stripped)]
                if stripped in matches:
                    completion = stripped + " "
                elif len(matches) == 1:
                    completion = matches[0] + " "
                elif len(matches) > 1:
                    common = os.path.commonprefix(matches)
                    if len(common) > len(stripped):
                        completion = common
            if completion and completion != stripped:
                self.input_buf = completion + post
                self.cursor_pos = len(completion)
                self._sync_picker()
                self._dirty = True
            return
        # Profile-name completion after /profile or /profiles.
        head, _sep, tail = stripped.partition(" ")
        if head not in ("/profile", "/profiles"):
            return
        token = tail.split()[-1] if tail.split() else ""
        names = sorted(str(n) for n in (getattr(self.cfg, "profiles", None)
                                        or {}))
        matches = [name for name in names if name.startswith(token)]
        if not matches:
            return
        completed = os.path.commonprefix(matches)
        if len(matches) == 1:
            completed += " "
        self.input_buf = f"{head} {completed}" + (
            post if post and not post.startswith(" ") else "")
        self.cursor_pos = len(self.input_buf)
        self._sync_picker()
        self._dirty = True

    # --- @ mention picker --------------------------------------------------
    def _collect_picker_candidates(self) -> list[dict]:
        """Collect project files, symbols, and local images for the `@` picker."""
        now = time.monotonic()
        cached = self._picker_candidates_cache
        if cached is not None and now - cached[0] < 1.5:
            return cached[1]

        candidates: list[dict] = []
        seen_values: set[str] = set()
        files = select_mod._workspace_files(self.root, self.idx)
        for rel in files:
            norm = str(rel).replace("\\", "/")
            if not norm or norm in seen_values:
                continue
            seen_values.add(norm)
            ext = Path(norm).suffix.lower()
            if ext in _PICKER_IMAGE_EXTS:
                candidates.append({
                    "kind": "image",
                    "value": norm,
                    "label": f"[img] {norm}",
                    "detail": "image",
                })
            else:
                candidates.append({
                    "kind": "file",
                    "value": norm,
                    "label": norm,
                    "detail": "file",
                })

        # Also check any top-level/workspace image files that might not be in index.files
        try:
            matcher = select_mod.Matcher.from_files(self.root)
            for dirpath, dirnames, filenames in os.walk(self.root):
                d = Path(dirpath)
                base = "" if d == self.root else d.relative_to(self.root).as_posix()
                dirnames[:] = [
                    name for name in dirnames
                    if not select_mod.is_venv_dir(d / name)
                    and not matcher.prunable_dir(f"{base}/{name}" if base else name)
                ]
                for fname in sorted(filenames):
                    if Path(fname).suffix.lower() not in _PICKER_IMAGE_EXTS:
                        continue
                    rel_img = f"{base}/{fname}" if base else fname
                    if rel_img in seen_values or matcher.excluded(rel_img):
                        continue
                    seen_values.add(rel_img)
                    candidates.append({
                        "kind": "image",
                        "value": rel_img,
                        "label": f"[img] {rel_img}",
                        "detail": "image",
                    })
        except OSError:
            pass

        # Symbols from index or workspace AST scan
        try:
            records = select_mod._symbol_records(self.root, self.idx)
        except Exception:
            records = []
        for chunk in records[:800]:
            c_file = str(getattr(chunk, "file", "") or "").replace("\\", "/")
            qual = str(getattr(chunk, "qualname", "") or "").strip()
            c_kind = str(getattr(chunk, "kind", "symbol") or "symbol")
            if not c_file or not qual or c_kind == "module":
                continue
            val = f"{c_file}:{qual}"
            if val in seen_values:
                continue
            seen_values.add(val)
            candidates.append({
                "kind": "symbol",
                "value": val,
                "label": f"{c_file}:{qual}",
                "detail": c_kind,
            })

        self._picker_candidates_cache = (now, candidates)
        return candidates

    def _sync_picker(self) -> None:
        """Update the `@` fuzzy picker popup state from `input_buf` and `cursor_pos`."""
        self._sync_slash_popup()
        extracted = extract_at_query(self.input_buf, self.cursor_pos)
        if extracted is None:
            self.picker_open = False
            self.picker_query = ""
            self.picker_items = []
            self.picker_index = 0
            self._picker_dismissed_at = None
            return
        at_start, _end, query = extracted
        if self._picker_dismissed_at == at_start:
            self.picker_open = False
            return
        self._picker_dismissed_at = None
        candidates = self._collect_picker_candidates()
        ranked = fuzzy_rank_picker_candidates(query, candidates, limit=6)
        if not ranked:
            self.picker_open = False
            self.picker_query = query
            self.picker_items = []
            self.picker_index = 0
            return
        if not self.picker_open or query != self.picker_query:
            self.picker_index = 0
        self.picker_query = query
        self.picker_items = ranked
        self.picker_index = max(0, min(self.picker_index, len(ranked) - 1))
        self.picker_open = True

    # --- inline `/` slash-command popup (F-01) -----------------------------
    def _collect_slash_commands(self) -> list[str]:
        """Built-in slash commands plus custom `.pedacito/commands/*.md`
        templates (and package command assets), cached briefly."""
        now = time.monotonic()
        cached = getattr(self, "_slash_cmds_cache", None)
        if cached is not None and now - cached[0] < 3.0:
            return cached[1]
        cmds: set[str] = set(_SLASH_COMMANDS)
        try:
            from .. import packages as packages_mod
            paths = packages_mod.package_asset_paths("commands", cfg=self.cfg)
            try:
                paths += packages_mod.package_asset_paths(
                    "commands",
                    root=packages_mod._packages_root("project", self.root),
                    cfg=self.cfg)
            except Exception:
                pass
            for asset in paths:
                if asset.is_file() and asset.suffix.lower() == ".md":
                    cmds.add("/" + asset.stem)
                elif asset.is_dir():
                    for p in asset.rglob("*.md"):
                        if p.is_file():
                            cmds.add("/" + p.stem)
        except Exception:
            pass
        result = sorted(cmds)
        self._slash_cmds_cache = (now, result)
        return result

    def _sync_slash_popup(self) -> None:
        """Show the filtered `/` command popup while the cursor is inside the
        leading slash word; close it once an argument space appears."""
        buf = self.input_buf
        pos = max(0, min(int(self.cursor_pos), len(buf)))
        if not buf.startswith("/") or " " in buf[:pos]:
            self.slash_popup_open = False
            self.slash_popup_query = ""
            self.slash_popup_items = []
            self.slash_popup_index = 0
            self._slash_popup_scroll = 0
            self._slash_popup_navigated = False
            return
        query = buf[:pos]
        matches = [c for c in self._collect_slash_commands()
                   if c.startswith(query)]
        # A single exact match with nothing typed after is not a popup.
        if not matches or (len(matches) == 1 and matches[0] == query):
            self.slash_popup_open = False
            self.slash_popup_query = query
            self.slash_popup_items = []
            self.slash_popup_index = 0
            self._slash_popup_scroll = 0
            self._slash_popup_navigated = False
            return
        if not self.slash_popup_open or query != self.slash_popup_query:
            self.slash_popup_index = 0
            self._slash_popup_scroll = 0
            self._slash_popup_navigated = False
        self.slash_popup_open = True
        self.slash_popup_query = query
        self.slash_popup_items = matches
        self.slash_popup_index = max(
            0, min(self.slash_popup_index, len(matches) - 1))

    def _slash_popup_move(self, delta: int) -> None:
        if not self.slash_popup_items:
            return
        n = len(self.slash_popup_items)
        self.slash_popup_index = (self.slash_popup_index + int(delta)) % n
        self._slash_popup_navigated = True
        self._dirty = True

    def _slash_popup_accept(self) -> None:
        """Insert the selected slash command (plus a trailing space)."""
        if not self.slash_popup_open or not self.slash_popup_items:
            return
        idx = max(0, min(self.slash_popup_index,
                         len(self.slash_popup_items) - 1))
        chosen = self.slash_popup_items[idx]
        q_len = len(str(getattr(self, "slash_popup_query", "") or ""))
        post = self.input_buf[q_len:]
        if post.startswith(" "):
            self.input_buf = chosen + post
        else:
            self.input_buf = chosen + " " + post
        self.cursor_pos = len(chosen) + 1
        self.slash_popup_open = False
        self.slash_popup_items = []
        self.slash_popup_index = 0
        self._slash_popup_scroll = 0
        self._slash_popup_navigated = False
        self._sync_picker()
        self._dirty = True

    def _slash_popup_dismiss(self) -> None:
        self.slash_popup_open = False
        self.slash_popup_items = []
        self.slash_popup_index = 0
        self._slash_popup_scroll = 0
        self._slash_popup_navigated = False
        self._dirty = True

    def picker_state(self) -> dict:
        """Pure snapshot of the `@` fuzzy picker popup state for deterministic tests."""
        return {
            "open": bool(self.picker_open),
            "query": str(self.picker_query),
            "index": int(self.picker_index),
            "items": list(self.picker_items),
            "selected": (self.picker_items[self.picker_index]
                         if self.picker_open and 0 <= self.picker_index < len(self.picker_items)
                         else None),
        }

    def picker_move(self, delta: int) -> int:
        """Move the `@` fuzzy picker selection up (-1) or down (+1)."""
        if not self.picker_open or not self.picker_items:
            return 0
        n = len(self.picker_items)
        self.picker_index = (self.picker_index + int(delta)) % n
        self._dirty = True
        return self.picker_index

    def picker_dismiss(self) -> None:
        """Dismiss the `@` fuzzy picker cleanly (Esc)."""
        extracted = extract_at_query(self.input_buf, self.cursor_pos)
        if extracted is not None:
            self._picker_dismissed_at = extracted[0]
        self.picker_open = False
        self.picker_items = []
        self.picker_index = 0
        self._dirty = True

    def picker_accept(self) -> str | None:
        """Insert the selected `@<path>` or `@<file>:<symbol>` into `input_buf`."""
        if not self.picker_open or not self.picker_items:
            return None
        idx = max(0, min(self.picker_index, len(self.picker_items) - 1))
        chosen = self.picker_items[idx]
        value = str(chosen.get("value") or "").strip()
        if not value:
            self.picker_dismiss()
            return None
        extracted = extract_at_query(self.input_buf, self.cursor_pos)
        if extracted is None:
            self.picker_dismiss()
            return None
        at_start, cur_end, _query = extracted
        replacement = f"@{value} "
        post = self.input_buf[cur_end:]
        if post.startswith(" "):
            replacement = f"@{value}"
        self.input_buf = self.input_buf[:at_start] + replacement + post
        self.cursor_pos = at_start + len(replacement)
        self.picker_open = False
        self.picker_items = []
        self.picker_index = 0
        self._picker_dismissed_at = None
        self._dirty = True
        return value

    # --- mouse and key dispatch --------------------------------------------
    def handle_mouse_click(self, col: int, row: int) -> str | None:
        """Map 1-based SGR mouse `(col, row)` coordinates to clickable UI zones.

        Zones:
          - `"lang_badge"`: toggles EN <-> ES on header line 2 `[EN|es]` / `[en|ES]`
          - `"sidebar_toggle"`: toggles sidebar on header line 2 `sidebar: on|off`
          - `"sidebar_tab:<tab>"`: switches/scrolls sidebar section when clicking
            sidebar headers (`ACTIVITY & PLAN`, `PLAN:`, `LIVE ACTIVITY`, `MODIFIED FILES`)
          - `"tool_card:<id>"`: toggles expand/collapse on a tool-call card row
          - `"scrollbar_up"` / `"scrollbar_down"`: clicks near the transcript right edge
        """
        metrics = self._layout_metrics()
        width = metrics["width"]
        col = max(1, int(col))
        row = max(1, int(row))
        show_sidebar = metrics["show_sidebar"]
        side_width = metrics["side_width"]
        left_width = metrics["left_width"]

        # Header line 2 (1-based row 2): [EN|es] language badge & sidebar toggle
        if row == 2:
            raw_h2 = _ANSI_RE.sub("", self.header_lines(width)[1])
            for pill in ("[EN|es]", "[en|ES]"):
                idx = raw_h2.find(pill)
                if idx != -1:
                    lang_label = i18n.t("tui.header.lang", lang=self.lang)
                    lbl_idx = raw_h2.find(lang_label + ":")
                    start_c = (lbl_idx + 1) if lbl_idx != -1 else (idx + 1)
                    end_c = idx + len(pill) + 1
                    if start_c <= col <= end_c:
                        self._toggle_lang()
                        return "lang_badge"
            sb_label = i18n.t("tui.header.sidebar", lang=self.lang) + ":"
            sb_idx = raw_h2.find(sb_label)
            if sb_idx != -1 and (sb_idx + 1) <= col <= (sb_idx + len(sb_label) + 5):
                self.sidebar = not self.sidebar
                self._dirty = True
                return "sidebar_toggle"

        body_top = metrics["body_top"]
        body_h = metrics["body_height"]
        body_bottom = metrics["body_bottom"]
        if not (body_top <= row <= body_bottom):
            return None

        # Sidebar click zones
        if show_sidebar and col >= left_width + 2:
            vis_side = self._sidebar_lines(side_width - 1, body_h)
            s_idx = row - body_top
            clicked_line = _ANSI_RE.sub("", vis_side[s_idx]).strip() \
                if 0 <= s_idx < len(vis_side) else ""
            title_lbl = i18n.t("tui.sidebar.title", lang=self.lang)
            act_lbl = i18n.t("tui.sidebar.activity", lang=self.lang)
            mod_lbl = i18n.t("tui.sidebar.modified", lang=self.lang)
            if clicked_line.startswith(title_lbl):
                order = ("all", "plan", "activity", "files")
                cur = str(getattr(self, "sidebar_tab", "all") or "all")
                nxt = order[(order.index(cur) + 1) % len(order)] \
                    if cur in order else "all"
                self.sidebar_tab = nxt
                self.sidebar_scroll_offset = 0
                self._dirty = True
                return f"sidebar_tab:{nxt}"
            if clicked_line.startswith("PLAN:"):
                self.sidebar_tab = "plan" if self.sidebar_tab != "plan" else "all"
                self.sidebar_scroll_offset = 0
                self._dirty = True
                return f"sidebar_tab:{self.sidebar_tab}"
            if clicked_line.startswith(act_lbl):
                self.sidebar_tab = "activity" if self.sidebar_tab != "activity" else "all"
                self.sidebar_scroll_offset = 0
                self._dirty = True
                return f"sidebar_tab:{self.sidebar_tab}"
            if clicked_line.startswith(mod_lbl):
                self.sidebar_tab = "files" if self.sidebar_tab != "files" else "all"
                self.sidebar_scroll_offset = 0
                self._dirty = True
                return f"sidebar_tab:{self.sidebar_tab}"
            return "sidebar"

        # Transcript pane (rows body_top + 1 .. body_bottom)
        if row == body_top:
            return "transcript_header"
        t_row_idx = row - (body_top + 1)
        t_height = metrics["transcript_viewport_height"]
        t_width = metrics["transcript_width"]

        # Rightmost column of transcript pane acts as a clickable scrollbar
        if col in (left_width, left_width + 1):
            half = max(1, t_height // 2)
            if t_row_idx < t_height // 2:
                self.scroll_transcript(half)
                return "scrollbar_up"
            self.scroll_transcript(-half)
            return "scrollbar_down"

        vis_rows = self._transcript_rows(t_width, t_height)
        if 0 <= t_row_idx < len(vis_rows):
            plain = _ANSI_RE.sub("", vis_rows[t_row_idx])
            m = _TOOL_CARD_ID_RE.match(plain)
            if m:
                cid = int(m.group(1))
                if self.toggle_tool_card(cid):
                    return f"tool_card:{cid}"
        return None

    def _sidebar_column(self, col: int) -> bool:
        width, _height = self._size()
        if not self._show_sidebar(width):
            return False
        side_width = min(46, max(32, width // 3))
        left_width = width - side_width - 1
        return int(col) >= left_width + 2

    def _toggle_mouse(self, on: bool | None = None) -> bool:
        self.mouse_sgr = (not self.mouse_sgr) if on is None else bool(on)
        if self.interactive and self._terminal_ready:
            self._write(_MOUSE_SGR_ON if self.mouse_sgr else _MOUSE_SGR_OFF)
        described = "SGR wheel capture ON (click capture on; use F2 to restore "\
                    "native selection)" if self.mouse_sgr else \
                    "native selection ON (?1007h wheel-to-arrow; SGR mouse off)"
        self._append(f"Mouse mode: {described}", "system")
        self._dirty = True
        return self.mouse_sgr

    def handle_key(self, key: str, *, col: int | None = None,
                   row: int | None = None) -> bool:
        """Apply one parsed key event to the prompt or viewport."""
        key = str(key)
        if getattr(self, "_switcher_open", False):
            return self._switcher_handle_key(key)
        if getattr(self, "_sessions_browser_open", False):
            return self._sessions_browser_handle_key(key)
        # Ephemeral /how and /btw overlays scroll independently of the main
        # transcript (PgUp/PgDn, arrows and mouse wheel) while open.
        if (getattr(self, "btw_open", False) or getattr(self, "how_open", False)):
            if key in ("PAGE_UP", "PAGE_DOWN", "UP", "DOWN",
                       "SHIFT_UP", "SHIFT_DOWN", "WHEEL_UP", "WHEEL_DOWN"):
                attr = "btw_scroll" if getattr(self, "btw_open", False) \
                    else "how_scroll"
                step = 5
                up = key in ("PAGE_UP", "SHIFT_UP", "UP", "WHEEL_UP")
                cur = int(getattr(self, attr, 0) or 0)
                setattr(self, attr, max(0, cur + (-step if up else step)))
                self._dirty = True
                return True
        # Inline `/` slash-command popup: Up/Down move, Enter accepts, Esc
        # dismisses, while the user keeps typing to filter (F-01). Tab keeps
        # the existing completion path (`_complete`).
        if (getattr(self, "slash_popup_open", False)
                and key in ("ENTER", "UP", "DOWN", "ESC")):
            if key == "ENTER":
                query = str(getattr(self, "slash_popup_query", "") or "")
                exact = (not getattr(self, "_slash_popup_navigated", False)
                         and self.input_buf == query
                         and query in list(getattr(self, "slash_popup_items",
                                                   ()) or ()))
                if exact:
                    # The user typed a complete command (`/think`, `/profile`,
                    # `/mode`, `/plan`): Enter submits it instead of inserting
                    # a trailing space from the prefix-matching popup.
                    self._slash_popup_dismiss()
                else:
                    self._slash_popup_accept()
                    self._dirty = True
                    return True
            else:
                if key == "ESC":
                    self._slash_popup_dismiss()
                elif key == "UP":
                    self._slash_popup_move(-1)
                elif key == "DOWN":
                    self._slash_popup_move(1)
                self._dirty = True
                return True
        width, height = self._size()
        half = max(1, self._transcript_viewport_height(height) // 2)
        side_half = max(1, self._body_height(height) // 2)
        handled = True
        if key not in ("UP", "DOWN"):
            self._preferred_col = None

        if key == "F2":
            self._toggle_mouse()
        elif key == "F3":
            self._toggle_lang()
        elif key == "SHIFT_TAB":
            self._toggle_plan_mode()
        elif key == "CTRL_O":
            if getattr(self, "_live_reasoning", ""):
                self._live_reasoning_expanded = not bool(
                    getattr(self, "_live_reasoning_expanded", False))
                self._dirty = True
            else:
                self.toggle_tool_card()
        elif key == "MOUSE_CLICK":
            use_col = self._last_mouse_col if col is None else int(col)
            use_row = self._last_mouse_row if row is None else int(row)
            if use_col and use_row:
                self.handle_mouse_click(use_col, use_row)
        elif key == "PAGE_UP":
            self.scroll_transcript(half)
        elif key == "PAGE_DOWN":
            self.scroll_transcript(-half)
        elif key == "SHIFT_UP":
            self.scroll_transcript(3)
        elif key == "SHIFT_DOWN":
            self.scroll_transcript(-3)
        elif key == "ALT_PAGE_UP":
            self.scroll_sidebar(side_half)
        elif key == "ALT_PAGE_DOWN":
            self.scroll_sidebar(-side_half)
        elif key in ("WHEEL_UP", "WHEEL_DOWN"):
            delta = 3 if key == "WHEEL_UP" else -3
            use_col = self._last_mouse_col if col is None else int(col)
            if use_col and self._sidebar_column(use_col):
                self.scroll_sidebar(delta)
            else:
                self.scroll_transcript(delta)
        elif key == "CTRL_U":
            if self.input_buf:
                start, _end = self._line_bounds()
                if self.cursor_pos > start:
                    self.input_buf = (self.input_buf[:start]
                                      + self.input_buf[self.cursor_pos:])
                    self.cursor_pos = start
                self._sync_picker()
                self._dirty = True
            else:
                self.scroll_transcript(half)
        elif key == "CTRL_D":
            if self.input_buf:
                pos = self.cursor_pos
                self.input_buf = self.input_buf[:pos] + self.input_buf[pos + 1:]
                self._sync_picker()
                self._dirty = True
            else:
                self.scroll_transcript(-half)
        elif key == "CTRL_K":
            self._toggle_session_switcher()
        elif key == "CTRL_P":
            self._cycle_profile(+1)
        elif key == "CTRL_L":
            self._cycle_profile(-1)
        elif key == "CTRL_W":
            pos = self.cursor_pos
            start = pos
            while start > 0 and self.input_buf[start - 1].isspace():
                start -= 1
            while start > 0 and not self.input_buf[start - 1].isspace():
                start -= 1
            self.input_buf = self.input_buf[:start] + self.input_buf[pos:]
            self.cursor_pos = start
            self._sync_picker()
            self._dirty = True
        elif key in ("SHIFT_ENTER", "ALT_ENTER", "CTRL_J"):
            self._insert_text("\n")
        elif key == "ENTER":
            if self.picker_open and self.picker_items:
                self.picker_accept()
            else:
                cont_idx = self._has_line_continuation()
                if cont_idx is not None:
                    self.input_buf = (self.input_buf[:cont_idx] + "\n"
                                      + self.input_buf[cont_idx + 1:])
                    self.cursor_pos = cont_idx + 1
                    self._sync_picker()
                    self._dirty = True
                else:
                    self._submit_input()
        elif key in ("PASTE_START", "PASTE_END"):
            pass
        elif key == "TAB":
            if self.picker_open and self.picker_items:
                self.picker_accept()
            elif getattr(self, "slash_popup_open", False) and self.slash_popup_items:
                if (getattr(self, "_slash_popup_navigated", False)
                        or self.slash_popup_index != 0
                        or len(self.slash_popup_items) == 1):
                    self._slash_popup_accept()
                else:
                    self._complete()
            else:
                self._complete()
        elif key == "ESC":
            if self.picker_open:
                self.picker_dismiss()
            elif self.btw_open:
                self.btw_open = False
                self._dirty = True
            elif self.how_open:
                self.how_open = False
                self._dirty = True
            elif self._switcher_open:
                self._close_session_switcher()
            elif self.input_buf:
                self._dirty = True
            elif self.scroll_offset > 0:
                self.scroll_to_bottom()
                self.sidebar_scroll_offset = 0
            elif self._last_sent_input:
                self._restore_last_sent()
            else:
                self.scroll_to_bottom()
                self.sidebar_scroll_offset = 0
        elif key == "UP":
            if self.picker_open and self.picker_items:
                self.picker_move(-1)
            elif "\n" in self.input_buf:
                line_idx, line_col, lines = self._cursor_line_col()
                if line_idx > 0:
                    target_col = (self._preferred_col
                                  if self._preferred_col is not None
                                  else line_col)
                    self._preferred_col = target_col
                    self.cursor_pos = self._offset_for_line_col(
                        lines, line_idx - 1, target_col)
                    self._sync_picker()
                    self._dirty = True
                else:
                    self._preferred_col = None
                    self._history_prev()
            elif not self.input_buf and self.scroll_offset > 0:
                self.scroll_transcript(1)
            else:
                self._history_prev()
        elif key == "DOWN":
            if self.picker_open and self.picker_items:
                self.picker_move(1)
            elif "\n" in self.input_buf:
                line_idx, line_col, lines = self._cursor_line_col()
                if line_idx < len(lines) - 1:
                    target_col = (self._preferred_col
                                  if self._preferred_col is not None
                                  else line_col)
                    self._preferred_col = target_col
                    self.cursor_pos = self._offset_for_line_col(
                        lines, line_idx + 1, target_col)
                    self._sync_picker()
                    self._dirty = True
                else:
                    self._preferred_col = None
                    self._history_next()
            elif not self.input_buf and self.scroll_offset > 0:
                self.scroll_transcript(-1)
            else:
                self._history_next()
        elif key == "LEFT":
            self.cursor_pos = max(0, self.cursor_pos - 1)
            self._sync_picker()
            self._dirty = True
        elif key == "RIGHT":
            self.cursor_pos = min(len(self.input_buf), self.cursor_pos + 1)
            self._sync_picker()
            self._dirty = True
        elif key == "HOME":
            start, _end = self._line_bounds()
            self.cursor_pos = start
            self._sync_picker()
            self._dirty = True
        elif key == "END":
            _start, end = self._line_bounds()
            self.cursor_pos = end
            self.scroll_to_bottom()
            self.sidebar_scroll_offset = 0
            self._sync_picker()
            self._dirty = True
        elif key == "BACKSPACE":
            if self.cursor_pos > 0:
                pos = self.cursor_pos
                self.input_buf = self.input_buf[:pos - 1] + self.input_buf[pos:]
                self.cursor_pos = pos - 1
                self._sync_picker()
                self._dirty = True
        elif key == "DELETE":
            pos = self.cursor_pos
            if pos < len(self.input_buf):
                self.input_buf = self.input_buf[:pos] + self.input_buf[pos + 1:]
                self._sync_picker()
                self._dirty = True
        elif key == "CTRL_C":
            if self.input_buf:
                self.input_buf = ""
                self.cursor_pos = 0
                self._sync_picker()
                self._dirty = True
        elif len(key) == 1 and key >= " ":
            self._insert_text(key)
        else:
            handled = False
        if handled:
            self._dirty = True
        return handled

    def feed_key_event(self, key: str, *, col: int | None = None,
                       row: int | None = None) -> bool:
        return self.handle_key(key, col=col, row=row)

    def feed_key(self, key: str, *, col: int | None = None,
                 row: int | None = None) -> bool:
        return self.handle_key(key, col=col, row=row)

    def handle_key_event(self, key: str, *, col: int | None = None,
                         row: int | None = None) -> bool:
        """Alias used by programmatic drivers and tests."""
        return self.handle_key(key, col=col, row=row)

    def feed_keys(self, keys, *, col: int | None = None,
                  row: int | None = None) -> str:
        """Apply key names, raw escape sequences or literal text in order."""
        if isinstance(keys, str):
            if keys in _KNOWN_KEYS or keys.startswith("ALT_"):
                keys = [keys]
            else:
                keys = list(keys)
        for item in keys:
            item = str(item)
            if item in _KNOWN_KEYS or item.startswith("ALT_") or len(item) <= 1:
                self.handle_key(item, col=col, row=row)
            elif item.startswith("\x1b") or item.startswith("\x00") \
                    or item.startswith("\xe0"):
                raw = item
                while raw:
                    mouse = _SGR_MOUSE_RE.match(raw)
                    key, used = parse_escape_sequence(raw)
                    if not key or used <= 0:
                        break
                    if key == "PASTE_START":
                        rest = raw[used:]
                        end_idx = rest.find(_PASTE_END)
                        if end_idx != -1:
                            self.handle_paste(rest[:end_idx])
                            raw = rest[end_idx + len(_PASTE_END):]
                        else:
                            self.handle_paste(rest)
                            raw = ""
                        continue
                    self.handle_key(
                        key,
                        col=(int(mouse.group(2)) if mouse else col),
                        row=(int(mouse.group(3)) if mouse else row))
                    raw = raw[used:]
            else:
                for char in item:
                    self.handle_key(char)
        return self.input_buf

    def type_text(self, text: str) -> str:
        """Insert literal text at the cursor (tests and scripted drivers)."""
        self._insert_text(str(text))
        return self.input_buf

    def feed_key_events(self, keys, *, col: int | None = None) -> str:
        """Alias for `feed_keys` used by deterministic key-event tests."""
        return self.feed_keys(keys, col=col)

    # --- permission/confirmation input -------------------------------------
    def _read_headless_answer(self) -> str | None:
        """A scripted answer. A slash command piped while a prompt waits is
        not an answer: queue it to run, in order, once the task finishes."""
        while True:
            line = self._readline()
            if line is None or not line.strip().startswith("/"):
                return line
            self._headless_pending.append(line.strip())
            self._append(f"queued until the task finishes: {line.strip()}",
                         "system")

    def _read_answer_line(self) -> str | None:
        """Permission/confirmation input: raw keystrokes when interactive.

        The user's unsent draft is preserved across the prompt (TUI-05): the
        answer is collected into `input_buf` for display, then the draft is
        restored before returning.
        """
        if not self.interactive:
            return self._read_headless_answer()
        if getattr(self, "screen_reader", False):
            # Accessible linear mode: cooked line read (the worker answers
            # permission prompts here while the main loop pumps events).
            line = self._readline()
            return None if line is None else str(line).rstrip("\r\n")
        buf = ""
        saved_input = self.input_buf
        saved_cursor = self.cursor_pos
        self.input_buf = ""
        self.cursor_pos = 0
        try:
            while True:
                # A cancelled prompt abandons its stdin read immediately, so a
                # Ctrl+C on the main loop never leaves an orphaned worker
                # competing with `_run_interactive()` for the tty (SEC-04).
                cancel = getattr(self, "_perm_cancel", None)
                if cancel is not None and cancel.is_set():
                    self.input_buf = ""
                    self.cursor_pos = 0
                    return ""
                key = self.read_key_event(0.05)
                if key is None:
                    self._poll_events()
                    if self._dirty:
                        self._redraw()
                    continue
                if key == "PASTE_START":
                    pasted = self._read_bracketed_paste()
                    if pasted:
                        cleaned = _untrusted_text(
                            pasted.replace("\r\n", " ").replace("\r", " ")
                            .replace("\n", " "))
                        buf += cleaned
                        self.input_buf = buf
                        self.cursor_pos = len(buf)
                        self._redraw(force=True)
                    continue
                if key == "ENTER":
                    self.input_buf = ""
                    self.cursor_pos = 0
                    return buf
                if key in ("CTRL_C", "ESC"):
                    self.input_buf = ""
                    self.cursor_pos = 0
                    return ""
                if key in ("BACKSPACE", "DELETE"):
                    buf = buf[:-1] if buf else ""
                elif len(key) == 1 and key >= " ":
                    buf += key
                self.input_buf = buf
                self.cursor_pos = len(buf)
                self._redraw(force=True)
        finally:
            self.input_buf = saved_input
            self.cursor_pos = saved_cursor
