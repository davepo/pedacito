"""WP-9015 — TUI Daily-Driver Overhaul (non-blocking loop, streaming, resize,
accurate telemetry, rendering & EN/ES parity).

Hermetic tests: no PTY and no model server. `TuiSession` renders into an
in-memory stream; interactive behaviour is driven with a fake TTY `StringIO`.
"""
from __future__ import annotations

import io
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import security
from pedacito.config import Config
from pedacito.tui import TuiSession, _display_width, _KNOWN_KEYS
from pedacito.tui.input import _normalize_windows_paste


class FakeClient:
    last_prompt_tokens = 8192
    last_completion_tokens = 240
    last_tok_per_s = 48.5
    avg_tok_per_s = 45.0
    context_tokens = 32768
    active_model_role = "qwen3-coder (coding)"
    stats = {"calls": 3, "prompt_tokens": 14200, "completion_tokens": 1900,
             "cached_tokens": 12212, "cache_write_tokens": 0, "seconds": 42.2,
             "cost": 0.0, "by_site": {}}

    def __init__(self):
        self.cancel_event = None
        self.cancelled = 0
        self.echo_stream = True

    @property
    def context_utilization_pct(self):
        return round(self.last_prompt_tokens / self.context_tokens * 100, 1)

    @property
    def cache_hit_pct(self):
        total = int(self.stats.get("prompt_tokens") or 0)
        return round(int(self.stats.get("cached_tokens") or 0) / total * 100, 1) \
            if total else 0.0

    def telemetry(self):
        return {
            "last_prompt_tokens": self.last_prompt_tokens,
            "last_completion_tokens": self.last_completion_tokens,
            "last_tok_per_s": self.last_tok_per_s,
            "avg_tok_per_s": self.avg_tok_per_s,
            "context_tokens": self.context_tokens,
            "context_utilization_pct": self.context_utilization_pct,
            "session_prompt_tokens": self.stats["prompt_tokens"],
            "session_completion_tokens": self.stats["completion_tokens"],
            "cache_hit_pct": self.cache_hit_pct,
            "active_model_role": self.active_model_role,
            "ttft_s": 0.8, "prefill_tok_per_sec": 900.0,
            "decode_tok_per_sec": 48.5,
        }

    def set_cancel_event(self, event):
        self.cancel_event = event

    def cancel(self):
        self.cancelled += 1


class TtyInput(io.StringIO):
    def isatty(self):
        return True


class TtyOutput(io.StringIO):
    def isatty(self):
        return True


def _cfg(**overrides):
    cfg = Config()
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    cfg.auto_route_specialties = True
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _session(tmp_path, cfg=None, *, interactive=False, **kw):
    stdin = TtyInput("") if interactive else io.StringIO("")
    stdout = TtyOutput() if interactive else io.StringIO()
    return TuiSession(tmp_path, cfg or _cfg(), client=FakeClient(),
                      headless=not interactive, stdin=stdin, stdout=stdout, **kw)


def _text(session):
    return "\n".join(line for _kind, line in session.transcript)


# --------------------------------------------------------------------------- #
# TUI-04: _KNOWN_KEYS, resize, _task_running gating
# --------------------------------------------------------------------------- #
def test_known_keys_include_ctrl_p():
    assert "CTRL_P" in _KNOWN_KEYS


def test_size_reports_dynamic_terminal_when_not_pinned(tmp_path):
    session = _session(tmp_path)
    try:
        assert session._size_pinned is False
        width, height = session._size()
        assert width >= 40 and height >= 12
    finally:
        session.close()


def test_session_attention_uses_task_running_not_running(tmp_path):
    session = _session(tmp_path)
    try:
        session._running = True
        session._task_running = False
        assert session._session_attention() == "idle"
        session._task_running = True
        assert session._session_attention() == "running"
    finally:
        session.close()


def test_cycle_profile_is_gated_on_task_running(tmp_path):
    cfg = _cfg(profiles={"default": {}, "fast": {}})
    session = _session(tmp_path, cfg=cfg)
    try:
        session._task_running = True
        session._cycle_profile(1)
        assert "Cannot switch model mid-run" in _text(session)
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# TUI-01 / TUI-02: non-blocking worker, steering, Ctrl+C
# --------------------------------------------------------------------------- #
def test_run_in_worker_is_non_blocking_and_finishes(tmp_path):
    session = _session(tmp_path, interactive=True)
    started = threading.Event()

    def work():
        started.set()
        time.sleep(0.15)
        return "done"

    try:
        holder = session._run_in_worker(work)
        assert started.wait(1.0)
        assert session._task_running is True
        assert holder.get("done") is not True  # returned before finishing
        deadline = time.monotonic() + 3.0
        while session._task_running and time.monotonic() < deadline:
            time.sleep(0.01)
            session._poll_task()
        assert session._task_running is False
        assert holder.get("result") == "done"
    finally:
        session.close()


def test_steering_line_queues_into_cfg_steer(tmp_path):
    session = _session(tmp_path, interactive=True)
    started = threading.Event()

    def work():
        started.set()
        time.sleep(0.2)

    try:
        session._run_in_worker(work)
        started.wait(1.0)
        session._steer_line("stop reading tests")
        q = session._steer_q
        assert q is not None and q.qsize() == 1
        assert q.get_nowait() == "stop reading tests"
        session._cancel_task()
        assert session._cancel_event.is_set()
    finally:
        session.close()


def test_ctrl_c_idle_clears_draft_then_double_press_exits(tmp_path):
    session = _session(tmp_path)
    try:
        session.input_buf = "draft text"
        session._handle_ctrl_c()
        assert session.input_buf == ""
        session._last_ctrl_c = time.monotonic()
        session._handle_ctrl_c()
        assert session._quit is True
    finally:
        session.close()


def test_ctrl_c_cancels_running_task(tmp_path):
    session = _session(tmp_path, interactive=True)
    started = threading.Event()

    def work():
        started.set()
        time.sleep(0.3)

    try:
        session._run_in_worker(work)
        started.wait(1.0)
        assert session._task_running is True
        session._handle_ctrl_c()
        assert session._cancel_event.is_set()
        assert session.client.cancelled >= 1
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# TUI-03: live streaming buffers
# --------------------------------------------------------------------------- #
def test_llm_stream_accumulates_live_content_and_reasoning(tmp_path):
    session = _session(tmp_path)
    try:
        session._apply_event("llm_start", {"provider": "x", "model": "y"})
        assert session._live_content == "" and session._live_active is False
        session._apply_event("llm_stream", {"delta_content": "hello",
                                            "delta_reasoning": "think",
                                            "phase": "reasoning",
                                            "tokens_so_far": 1,
                                            "tok_per_sec": 10.0})
        session._apply_event("llm_stream", {"delta_content": " world",
                                            "delta_reasoning": "ing",
                                            "phase": "content",
                                            "tokens_so_far": 2,
                                            "tok_per_sec": 20.0})
        assert session._live_content == "hello world"
        assert session._live_reasoning == "thinking"
        assert session._live_active is True
    finally:
        session.close()


def test_live_content_renders_into_frame(tmp_path):
    session = _session(tmp_path, interactive=True)
    try:
        session._live_active = True
        session._live_content = "streamed answer"
        frame = session.render_frame(100, 28)
        assert "streamed answer" in frame
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# TUI-06: Unicode width, Windows paste, tab completion collisions
# --------------------------------------------------------------------------- #
def test_display_width_honours_east_asian_and_combining():
    assert _display_width("ab") == 2
    assert _display_width("\u4f60\u597d") == 4       # CJK wide
    assert _display_width("a\u4f60") == 3
    assert _display_width("\x1b[31mabc\x1b[0m") == 3  # ANSI stripped


def test_windows_paste_normalizes_crlf_and_bursts():
    assert _normalize_windows_paste("line1\r\nline2\r\n") == "line1\nline2\n"
    assert _normalize_windows_paste("a\rb\rc") == "a\nb\nc"
    assert _normalize_windows_paste("\r") == "\r"       # lone Enter stays


def test_tab_prefix_no_longer_hijacks_exit_run_checkout(tmp_path):
    session = _session(tmp_path)
    try:
        session.feed_keys("/ex")
        session.handle_key("TAB")
        assert session.input_buf == "/ex"       # not hijacked to /expand
        session.input_buf = "/exi"
        session.cursor_pos = len("/exi")
        session.handle_key("TAB")
        assert session.input_buf == "/exit "
        session.input_buf = "/ru"
        session.cursor_pos = len("/ru")
        session.handle_key("TAB")
        assert session.input_buf == "/ru"       # /run reachable by typing /run
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# TUI-06: diff fence spanning a multi-line assistant message + single chevron
# --------------------------------------------------------------------------- #
def test_multiline_assistant_keeps_diff_fence_and_single_marker(tmp_path):
    session = _session(tmp_path)
    try:
        session.append("```diff\n--- a/f.py\n+++ b/f.py\n-old\n+new\n```\n"
                       "second line", "assistant")
        # One entry (not line-split), so the fence and marker apply correctly.
        assert len(session.transcript) == 1
        frame = session.render_frame(100, 24)
        assert "\u25c6" in frame  # role marker present once
        # User chevron is a single » (text already carries it).
        session.append("\u00bb my question", "user")
        user_frame = session.render_frame(100, 24)
        assert "\u00bb \u00bb" not in user_frame
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# ARCH-27: calibration badge + telemetry extras + /compact
# --------------------------------------------------------------------------- #
def test_calibration_badge_is_honest(tmp_path):
    cfg = _cfg()
    session = _session(tmp_path, cfg=cfg)
    try:
        assert "Uncalibrated" in session._calibration_badge()
        cfg._card = {"measured": {"overall": 8.4}, "version": 2, "ts": 0}
        assert "Calibrated" in session._calibration_badge()
        cfg._card = {"measured": {"overall": 8.4}, "version": 1, "ts": 0,
                     "_needs_recalibrate": True}
        assert "Recalibrate" in session._calibration_badge()
    finally:
        session.close()


def test_telemetry_surfaces_ttft_prefill_decode_and_cache_write(tmp_path):
    session = _session(tmp_path)
    try:
        t = session.telemetry()
        assert t["ttft_s"] == 0.8
        assert t["prefill_tok_per_sec"] == 900.0
        assert t["decode_tok_per_sec"] == 48.5
        assert "cache_write_tokens" in t
    finally:
        session.close()


def test_compact_does_not_reset_session_prompt_tokens(tmp_path):
    session = _session(tmp_path)
    try:
        session._event_session_prompt = 12345
        session._event_prompt = 500
        session._context_override = 500
        # The cumulative session counter must survive a context override.
        assert session.telemetry()["session_prompt_tokens"] >= 12345
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# TUI-05: single-key permission scheme + setting_key honoured
# --------------------------------------------------------------------------- #
def test_permission_single_key_session_and_always(tmp_path):
    cfg = _cfg()
    session = TuiSession(tmp_path, cfg, client=FakeClient(), headless=True,
                         stdin=io.StringIO("a\n"), stdout=io.StringIO())
    try:
        allowed, message = security.request_permission(
            security.CAT_SHELL, "run", detail="pytest -q", key="pytest",
            setting_key="allow_shell")
        assert allowed is True
        assert "Always allowed" in message
        assert cfg.allow_shell is True   # setting_key flipped the right knob
    finally:
        session.close()

    session = TuiSession(tmp_path, _cfg(), client=FakeClient(), headless=True,
                         stdin=io.StringIO("s\n"), stdout=io.StringIO())
    try:
        allowed, message = security.request_permission(
            security.CAT_SHELL, "run", detail="pytest -q", key="pytest")
        assert allowed is True
        assert "session" in message
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# New slash commands: /copy /auth /ignore /bell /think-view dispatch
# --------------------------------------------------------------------------- #
def test_new_slash_commands_dispatch(tmp_path):
    session = _session(tmp_path)
    try:
        session.handle_line("/bell off")
        assert session._bell is False
        session.handle_line("/copy")            # no reply yet -> graceful
        assert "no assistant reply" in _text(session)
        session.handle_line("/auth list")
        assert "auth:" in _text(session)
        session.handle_line("/ignore list")
        assert "Index scope" in _text(session)
    finally:
        session.close()


def test_slash_popup_filters_and_accepts(tmp_path):
    session = _session(tmp_path)
    try:
        session.feed_keys("/cop")
        assert session.slash_popup_open is True
        assert "/copy" in session.slash_popup_items
        session.handle_key("ENTER")
        assert session.input_buf.startswith("/copy ")
        assert session.slash_popup_open is False
    finally:
        session.close()
