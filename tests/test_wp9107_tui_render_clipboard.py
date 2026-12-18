"""WP-9107 (Task 7C) — TUI background telemetry, ANSI/Unicode wrapping,
scroll anchoring, narrow/wide PTY rendering, and popup/switcher scrolling.
"""
from __future__ import annotations

import io
import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import gitinfo, servers as servers_mod
from pedacito.config import Config
from pedacito.tui import (
    TuiSession,
    _ANSI_RE,
    _SLASH_COMMANDS,
    _display_width,
)
from pedacito.tui.common import _wrap_ansi_text

_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")


class _TtyIn(io.StringIO):
    def isatty(self):
        return True


class _TtyOut(io.StringIO):
    def isatty(self):
        return True


def _cfg(**overrides) -> Config:
    cfg = Config(check_for_updates=False)
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    cfg.auto_route_specialties = False
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def _session(tmp_path, *, interactive: bool = False, color: bool | None = None,
             width: int = 120, height: int = 30, sidebar: bool = True,
             cfg: Config | None = None, stdin=None, stdout=None) -> TuiSession:
    if stdin is None:
        stdin = _TtyIn("") if interactive else io.StringIO("")
    if stdout is None:
        stdout = _TtyOut() if interactive else io.StringIO()
    return TuiSession(
        tmp_path,
        cfg or _cfg(),
        headless=not interactive,
        stdin=stdin,
        stdout=stdout,
        width=width,
        height=height,
        color=color,
        sidebar=sidebar,
    )


def _sgr_is_balanced(fragment: str) -> bool:
    """Return True if no SGR styling remains active at the end of `fragment`."""
    active = False
    for match in _SGR_RE.finditer(fragment):
        params = match.group(1)
        if params in ("", "0"):
            active = False
        elif params.split(";")[0] == "0" and len(params.split(";")) > 1:
            active = True
        else:
            active = True
    return not active


# --------------------------------------------------------------------------- #
# 1. Non-blocking background telemetry poller in render_frame()
# --------------------------------------------------------------------------- #

def test_render_frame_never_calls_hw_or_git_synchronously(tmp_path, monkeypatch):
    render_thread = threading.current_thread()
    hw_gate = threading.Event()
    git_gate = threading.Event()
    hw_calls: list[threading.Thread] = []
    git_calls: list[threading.Thread] = []

    def slow_hw():
        hw_calls.append(threading.current_thread())
        hw_gate.wait(timeout=2.0)
        return {
            "vram": {"used_gb": 6.4, "total_gb": 16.0},
            "ram": {"used_gb": 12.0, "total_gb": 64.0},
        }

    def slow_git(_root):
        git_calls.append(threading.current_thread())
        git_gate.wait(timeout=2.0)
        return {"branch": "feat/bg-poll", "dirty": ["app.py"],
                "untracked": [], "conflicts": []}

    monkeypatch.setattr(servers_mod, "get_hardware_memory", slow_hw)
    monkeypatch.setattr(gitinfo, "status", slow_git)

    session = _session(tmp_path, interactive=True, color=False, width=120, height=30)
    try:
        t0 = time.monotonic()
        frame1 = session.render_frame(120, 30)
        elapsed = time.monotonic() - t0
        # Must return immediately without waiting on slow subprocesses/probes.
        assert elapsed < 0.25
        assert len(frame1.splitlines()) == 30
        # Zero synchronous calls on the render thread.
        assert render_thread not in hw_calls
        assert render_thread not in git_calls

        # Calling render_frame() repeatedly while inflight must NOT spawn a storm.
        for _ in range(5):
            session.render_frame(120, 30)

        # Unblock background pollers and let them populate the cache.
        hw_gate.set()
        git_gate.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if session._hw_mem and session._git_cache[0] > 0:
                break
            time.sleep(0.01)

        assert len(hw_calls) == 1
        assert len(git_calls) == 1
        assert all(th is not render_thread for th in hw_calls)
        assert all(th is not render_thread for th in git_calls)

        frame2 = session.render_frame(120, 30)
        assert "feat/bg-poll*" in frame2
        assert "6.4/16.0G" not in frame2
        assert "6.4/16.0G" in session.status_report()
    finally:
        hw_gate.set()
        git_gate.set()
        session.close()


# --------------------------------------------------------------------------- #
# 2. ANSI/Unicode-aware wrapping & zero SGR bleed across sidebar divider │
# --------------------------------------------------------------------------- #

def test_wrap_ansi_text_resets_sgr_on_breaks_and_preserves_cjk_width():
    bold_line = "\x1b[1malpha beta gamma delta epsilon\x1b[0m"
    wrapped = _wrap_ansi_text(bold_line, 12)
    assert len(wrapped) >= 2
    for chunk in wrapped:
        assert _display_width(chunk) <= 12
        assert _sgr_is_balanced(chunk)
        # Continuation lines still keep bold style active before resetting.
        assert chunk.startswith("\x1b[1m")
        assert chunk.endswith("\x1b[0m")

    cjk_mixed = "ab\u4f60\u597d\u4e16\u754c\U0001f680cd"
    cjk_wrapped = _wrap_ansi_text(cjk_mixed, 6)
    assert len(cjk_wrapped) >= 2
    assert all(_display_width(row) <= 6 for row in cjk_wrapped)
    assert "".join(cjk_wrapped) == cjk_mixed


def test_ansi_colors_and_multiline_diff_never_bleed_into_sidebar_divider(tmp_path):
    session = _session(tmp_path, interactive=True, color=True, width=120, height=30)
    try:
        session._git_cache = (time.time(), {"branch": "main", "dirty": [],
                                            "untracked": [], "conflicts": []})
        session._hw_mem = {"vram": {"used_gb": 1.0, "total_gb": 8.0},
                           "ram": {"used_gb": 4.0, "total_gb": 16.0}}
        session._hw_mem_ts = time.monotonic()

        session.append(
            "# Heading that wraps cleanly across sidebar boundaries in narrow left pane\n"
            "Here is **very long bold text that definitely wraps across multiple rows** "
            "and `very_long_inline_code_identifier_that_wraps_across_rows`.\n"
            "```diff\n"
            "--- a/src/example_module_with_long_name.py\n"
            "+++ b/src/example_module_with_long_name.py\n"
            "@@ -10,4 +10,4 @@ def compute_something_very_long():\n"
            "-    removed_value = 'old_extremely_long_string_that_must_wrap_without_bleeding'\n"
            "+    added_value = 'new_extremely_long_string_that_must_wrap_without_bleeding'\n"
            "```",
            "assistant",
        )
        frame = session.render_frame(120, 30)
        lines = frame.splitlines()
        assert len(lines) == 30
        body_lines = [ln for ln in lines[2:-5] if "\u2502" in ln]
        assert body_lines
        for ln in body_lines:
            assert _display_width(ln) == 120
            left_part, _sep, right_part = ln.partition("\u2502")
            assert _sgr_is_balanced(left_part), f"SGR bled into divider: {left_part!r}"
            assert _sgr_is_balanced(right_part), f"SGR unclosed on right: {right_part!r}"
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 3. Narrow (60-80 col) & Wide (140+ col) PTY and frame rendering
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("width", [60, 80, 140])
def test_narrow_and_wide_rendering_with_unicode_and_diffs(tmp_path, width):
    session = _session(tmp_path, interactive=True, color=True, width=width, height=28)
    try:
        session._git_cache = (time.time(), {"branch": "main", "dirty": [],
                                            "untracked": [], "conflicts": []})
        session._hw_mem = {"vram": {"used_gb": 2.0, "total_gb": 8.0},
                           "ram": {"used_gb": 8.0, "total_gb": 32.0}}
        session._hw_mem_ts = time.monotonic()

        session.append("Cambiando \u4f60\u597d\u4e16\u754c \U0001f680 caf\u00e9 e\u0301 \u26a0\ufe0f", "user")
        session.append(
            "```diff\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-msg = '\u65e7\u503c old value repeated to force wrapping across narrow terminals'\n"
            "+msg = '\u65b0\u503c new value repeated to force wrapping across narrow terminals'\n"
            "```\n"
            "**Negrita \u4e2d\u6587** `c\u00f3digo_\u65e5\u672c\u8a9e`",
            "assistant",
        )
        session.activity.append("read \u6d4b\u8bd5.py \U0001f4c4")
        session.modified.append("src/\u6a21\u5757.py")

        frame = session.render_frame(width, 28)
        rows = frame.splitlines()
        assert len(rows) == 28
        for row in rows:
            assert _display_width(row) == width
            assert _sgr_is_balanced(row)
        if width >= 100:
            # Wide terminal renders the sidebar divider cleanly aligned.
            divider_cols = {
                _display_width(r.split("\u2502", 1)[0])
                for r in rows[2:-5] if "\u2502" in r
            }
            assert len(divider_cols) == 1
        else:
            # Narrow terminal hides the sidebar and keeps full-width transcript.
            assert "TRANSCRIPT" in _ANSI_RE.sub("", frame)
            assert all("\u2502" not in r for r in rows[2:-5])
    finally:
        session.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX PTY test")
@pytest.mark.parametrize("width", [60, 140])
def test_real_pty_redraw_narrow_and_wide(tmp_path, width):
    import fcntl
    import pty
    import struct
    import termios

    master_fd, slave_fd = pty.openpty()
    try:
        winsz = struct.pack("HHHH", 24, width, 0, 0)
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsz)
        slave_in = os.fdopen(os.dup(slave_fd), "r", encoding="utf-8", closefd=True)
        slave_out = os.fdopen(os.dup(slave_fd), "w", encoding="utf-8", closefd=True)
        # Keep raw stream off so master can read our rendered frame cleanly.
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

        session = TuiSession(
            tmp_path, _cfg(), headless=False,
            stdin=slave_in, stdout=slave_out,
            width=width, height=24, color=True,
        )
        # On macOS a PTY buffer is only 1024 bytes, so writing a full-screen
        # redraw to the slave without concurrently draining master deadlocks
        # inside os.write(). Drain master_fd on a daemon thread before redraw.
        chunks: list[str] = []
        os.set_blocking(master_fd, False)
        stop_drain = threading.Event()

        def _drain_master() -> None:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    data = os.read(master_fd, 65536)
                    if data:
                        chunks.append(data.decode("utf-8", "replace"))
                        continue
                except BlockingIOError:
                    if stop_drain.is_set():
                        break
                    time.sleep(0.005)
                except OSError:
                    break

        drainer = threading.Thread(target=_drain_master, daemon=True)
        drainer.start()
        try:
            session._git_cache = (time.time(), {"branch": "pty", "dirty": [],
                                                "untracked": [], "conflicts": []})
            session._hw_mem = {"vram": {"used_gb": 1.0, "total_gb": 8.0},
                               "ram": {"used_gb": 4.0, "total_gb": 16.0}}
            session._hw_mem_ts = time.monotonic()
            session.append("PTY \u4f60\u597d \U0001f680 **bold** `code`", "assistant")
            session._redraw(force=True)
            slave_out.flush()
        finally:
            session.close()
            slave_in.close()
            slave_out.close()
            stop_drain.set()
            drainer.join(timeout=3.0)

        output = "".join(chunks)
        assert "PTY" in output
        assert "\u4f60\u597d" in output
    finally:
        os.close(master_fd)
        os.close(slave_fd)


# --------------------------------------------------------------------------- #
# 4. _scroll_seen_width scroll anchoring during live streaming
# --------------------------------------------------------------------------- #

def test_scroll_seen_width_stays_anchored_during_live_streaming(tmp_path):
    session = _session(tmp_path, interactive=True, color=False,
                       width=120, height=24, sidebar=True)
    try:
        session._git_cache = (time.time(), {"branch": "main", "dirty": [],
                                            "untracked": [], "conflicts": []})
        session._hw_mem = {"vram": {"used_gb": 1.0, "total_gb": 8.0},
                           "ram": {"used_gb": 4.0, "total_gb": 16.0}}
        session._hw_mem_ts = time.monotonic()

        for i in range(30):
            session.append(f"transcript-row-{i:02d}", "system")

        t_width = session._transcript_width(120)
        assert t_width < 120  # sidebar active -> transcript pane narrower than 120

        session.render_frame(120, 24)
        assert session._scroll_seen_width == t_width

        session.scroll_transcript(6)
        assert session.scroll_offset == 6
        assert session._scroll_seen_width == t_width

        before_frame = session.render_frame(120, 24)
        visible_before = [
            ln.split("\u2502", 1)[0].strip()
            for ln in before_frame.splitlines()
            if "transcript-row-" in ln
        ]
        assert visible_before

        # Simulate live streaming adding 5 new lines without going through _append.
        session._apply_event("llm_stream", {
            "delta_content": "stream-0\nstream-1\nstream-2\nstream-3\nstream-4",
            "phase": "content",
            "tokens_so_far": 15,
            "tok_per_sec": 35.0,
        })
        after_frame = session.render_frame(120, 24)
        visible_after = [
            ln.split("\u2502", 1)[0].strip()
            for ln in after_frame.splitlines()
            if "transcript-row-" in ln
        ]
        assert session.scroll_offset > 6
        assert visible_after == visible_before
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 5. _watch_loop concurrent mutations without stalling redraws
# --------------------------------------------------------------------------- #

def test_redraw_concurrent_mutations_do_not_drop_dirty_or_stall(tmp_path):
    first_write_started = threading.Event()
    release_first_write = threading.Event()
    writes: list[str] = []

    class SlowOnceOut:
        encoding = "utf-8"

        def __init__(self):
            self._first = True

        def isatty(self):
            return True

        def write(self, text):
            writes.append(text)
            if self._first:
                self._first = False
                first_write_started.set()
                release_first_write.wait(timeout=2.0)
            return len(text)

        def flush(self):
            return None

    out = SlowOnceOut()
    session = _session(tmp_path, interactive=True, color=False,
                       width=100, height=24, stdout=out)
    try:
        session._git_cache = (time.time(), {"branch": "main", "dirty": [],
                                            "untracked": [], "conflicts": []})
        session._hw_mem = {"vram": {"used_gb": 1.0, "total_gb": 8.0},
                           "ram": {"used_gb": 4.0, "total_gb": 16.0}}
        session._hw_mem_ts = time.monotonic()

        session.append("initial-line", "system")
        t1 = threading.Thread(target=session._redraw)
        t1.start()
        assert first_write_started.wait(1.0)

        # Non-forced concurrent _redraw (like _watch_loop) must NOT block/stall.
        t0 = time.monotonic()
        session._redraw(force=False)
        assert time.monotonic() - t0 < 0.2

        # Mutation arriving mid-redraw must leave _dirty=True so it is never lost.
        session.append("mid-frame-update", "system")
        release_first_write.set()
        t1.join(timeout=2.0)

        assert session._dirty is True
        session._redraw()
        assert any("mid-frame-update" in w for w in writes)
    finally:
        release_first_write.set()
        session.close()


def test_watch_loop_survives_concurrent_mutations(tmp_path):
    session = _session(tmp_path, interactive=True, color=True, width=110, height=26)
    session._git_cache = (time.time(), {"branch": "main", "dirty": [],
                                        "untracked": [], "conflicts": []})
    session._hw_mem = {"vram": {"used_gb": 1.0, "total_gb": 8.0},
                       "ram": {"used_gb": 4.0, "total_gb": 16.0}}
    session._hw_mem_ts = time.monotonic()
    errors: list[BaseException] = []

    def mutator():
        try:
            for i in range(60):
                session.append(f"msg-{i} **bold** \u4f60\u597d", "assistant")
                session._apply_event("llm_stream", {
                    "delta_content": f"chunk-{i} ",
                    "phase": "content",
                    "tokens_so_far": i + 1,
                    "tok_per_sec": 40.0,
                })
                session.activity.append(f"step-{i}")
                session.modified.append(f"f_{i}.py")
                session.add_tool_card("read", f"f_{i}.py", output="ok")
                time.sleep(0.002)
        except BaseException as exc:
            errors.append(exc)

    try:
        session._start_watcher()
        worker = threading.Thread(target=mutator)
        worker.start()
        for _ in range(30):
            session._redraw(force=False)
            time.sleep(0.003)
        worker.join(timeout=3.0)
        assert not errors
        assert session._watch_thread is not None and session._watch_thread.is_alive()
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 6. Slash popup (no `//`, Tab insert, 8-item scroll), Ctrl+K (60 items),
#    and _SLASH_COMMANDS registration
# --------------------------------------------------------------------------- #

def test_missing_slash_commands_registered():
    for cmd in ("/map", "/files", "/voice", "/cost", "/steps"):
        assert cmd in _SLASH_COMMANDS


def test_slash_popup_no_double_slash_tab_insert_and_8_item_scroll(tmp_path):
    session = _session(tmp_path, interactive=False, color=False, width=100, height=30)
    try:
        session.feed_keys("/")
        assert session.slash_popup_open is True
        assert len(session.slash_popup_items) > 8

        popup_lines = session._slash_popup_lines(90)
        # Header + 8 visible command items (no // double slash).
        assert len(popup_lines) == 9
        assert "//" not in popup_lines[0]
        assert "/_" in popup_lines[0]

        # Navigate down past the 8-item boundary to scroll the window.
        for _ in range(10):
            session.handle_key("DOWN")
        assert session.slash_popup_index == 10
        scrolled_lines = session._slash_popup_lines(90)
        assert len(scrolled_lines) == 9
        expected_cmd = session.slash_popup_items[10]
        assert any(expected_cmd in ln and "\u25b8" in ln for ln in scrolled_lines)

        # Pressing Tab inserts the highlighted popup item cleanly and closes popup.
        session.handle_key("TAB")
        assert session.slash_popup_open is False
        assert session.input_buf == expected_cmd + " "
        assert session.cursor_pos == len(expected_cmd) + 1

        # Also verify filtering with /ex + DOWN -> /exit via Tab.
        session.input_buf = ""
        session.cursor_pos = 0
        session.feed_keys("/ex")
        assert "//" not in session._slash_popup_lines(90)[0]
        assert "/ex_" in session._slash_popup_lines(90)[0]
        exit_idx = session.slash_popup_items.index("/exit")
        for _ in range(exit_idx):
            session.handle_key("DOWN")
        session.handle_key("TAB")
        assert session.input_buf == "/exit "
        assert session.slash_popup_open is False
    finally:
        session.close()


def test_ctrl_k_switcher_60_item_scrolling_window(tmp_path):
    session = _session(tmp_path, interactive=False, color=False, width=110, height=30)
    try:
        for i in range(59):
            session._session_ui_state[f"sess-{i:02d}"] = {
                "title": f"Session Item {i:02d}",
                "attention": "idle",
            }
        session.handle_key("CTRL_K")
        assert session._switcher_open is True
        assert len(session._switcher_items) == 60

        # Uncapped popup renders all 60 items (not clipped at 6).
        full_popup = session._switcher_popup_lines(100)
        assert len(full_popup) == 61  # header + 60 items

        # Inside a 30-row frame, switcher shows >6 items, keeps header intact,
        # and scrolls smoothly down to the 45th item.
        for _ in range(44):
            session.handle_key("DOWN")
        assert session._switcher_index == 44
        target_title = session._switcher_items[44]["title"]
        frame = session.render_frame(110, 30)
        assert "Switch session" in frame
        assert target_title in frame
        assert "(45/60)" in frame
    finally:
        session.close()
