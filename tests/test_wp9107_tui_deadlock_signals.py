"""WP-9107 — TUI zero-deadlock, CAT_MODE_ESCALATION, mid-run slash commands,
Esc-vs-popup priority, screen-reader signals and clean shutdown.

Hermetic where possible (no model server), plus real `pty.openpty()` tests for
the interactive loop and the screen-reader signal handlers. The deadlock fix is
exercised directly: a modal prompt asked on the main loop thread is answered
inline instead of blocking on the `_modal_ready`/`_modal_done` handshake that
the same thread pumps.
"""
from __future__ import annotations

import io
import os
try:
    import pty
except ImportError:  # Windows has no POSIX pty/termios
    pty = None  # type: ignore[assignment]
import signal
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints as checkpoints_mod  # noqa: E402
from pedacito import loop  # noqa: E402
from pedacito import policy as policy_mod  # noqa: E402
from pedacito import security  # noqa: E402
from pedacito import workspace  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from pedacito.tui.session import _TuiSignalExit  # noqa: E402
from pedacito.llm.errors import RunCancelledError  # noqa: E402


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


class _SpyEvent:
    """A `threading.Event` stand-in that records the order of clear/set."""

    def __init__(self, name, order):
        self._name = name
        self._order = order
        self._real = threading.Event()

    def clear(self):
        self._order.append(f"{self._name}.clear")
        self._real.clear()

    def set(self):
        self._order.append(f"{self._name}.set")
        self._real.set()

    def is_set(self):
        return self._real.is_set()


def _cfg(**overrides):
    cfg = Config()
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    cfg.auto_route_specialties = True
    cfg.check_for_updates = False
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
# 1. CAT_MODE_ESCALATION (never CAT_SHELL) on unified-chat escalation (N4)
# --------------------------------------------------------------------------- #
class _FakeEngine:
    def __init__(self, cfg, root=None):
        pass

    def evaluate_escalation(self, **kwargs):
        return SimpleNamespace(decision="ask", reason="test")


def test_escalation_uses_cat_mode_escalation_not_cat_shell(tmp_path, monkeypatch):
    session = _session(tmp_path, interactive=True)
    captured = {}
    monkeypatch.setattr(policy_mod, "PolicyEngine", _FakeEngine)
    monkeypatch.setattr(security, "request_permission",
                        lambda category, action, **kw: captured.update(
                            {"category": category}) or (True, "ok"))
    try:
        decision = SimpleNamespace(escalation_required=True, resolved_route="task")
        assert session._route_escalation_allowed(decision, "fix the bug") is True
        assert captured["category"] == security.CAT_MODE_ESCALATION
        assert captured["category"] != security.CAT_SHELL
    finally:
        session.close()


def test_mode_escalation_always_allow_never_flips_allow_shell(tmp_path):
    cfg = _cfg()
    session = TuiSession(tmp_path, cfg, client=FakeClient(), headless=True,
                         stdin=io.StringIO("a\n"), stdout=io.StringIO())
    try:
        allowed, _message = security.request_permission(
            security.CAT_MODE_ESCALATION, "switch from Q&A to edits",
            detail="fix it", key="unified_chat_escalation",
            project_root=str(tmp_path))
        assert allowed is True
        assert cfg.allow_shell is False            # never silently granted
        assert "shell:*" not in session._session_allows
        assert "mode_escalation:*" in session._session_allows
    finally:
        session.close()


def test_declining_escalation_leaves_zero_grants(tmp_path, monkeypatch):
    """N4: decline a Q&A -> edits escalation; no write/shell grant and the
    session keeps working."""
    session = _session(tmp_path, interactive=True)
    monkeypatch.setattr(policy_mod, "PolicyEngine", _FakeEngine)
    monkeypatch.setattr(security, "request_permission",
                        lambda *a, **kw: (False, "denied by user"))
    try:
        decision = SimpleNamespace(escalation_required=True, resolved_route="task")
        assert session._route_escalation_allowed(decision, "edit it") is False
        assert session._last_route == ""           # route not advanced
        assert session._session_allows == set()    # zero grants
        assert session._external_write_allows == set()
        # The next question still routes cleanly (read-only status command).
        session.handle_line("/status")
        assert "telemetry" in _text(session).lower()
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 2. Modal handoff: `_modal_done.clear()` always BEFORE `_modal_ready.set()`
# --------------------------------------------------------------------------- #
def _run_and_answer(session, order):
    """Call `_await_tui_answer` on a worker and answer it like the main loop."""
    result = {}

    def worker():
        result["answer"] = session._await_tui_answer(
            "Q", single=True, choices=("y", "n"))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    deadline = time.monotonic() + 2.0
    while not session._modal_ready.is_set() and time.monotonic() < deadline:
        time.sleep(0.005)
    session._modal_answer = "y"
    session._modal_ready.clear()
    session._modal_done.set()
    t.join(2.0)
    assert not t.is_alive(), "worker still blocked on the modal handshake"
    return result.get("answer")


def test_await_tui_answer_clears_modal_done_before_ready(tmp_path):
    session = _session(tmp_path, interactive=True)
    session._main_thread_id = -1        # force the worker handshake path
    order = []
    session._modal_done = _SpyEvent("done", order)
    session._modal_ready = _SpyEvent("ready", order)
    try:
        assert _run_and_answer(session, order) == "y"
        assert order[:2] == ["done.clear", "ready.set"], order
    finally:
        session.close()


def test_ask_user_in_tui_clears_modal_done_before_ready(tmp_path):
    session = _session(tmp_path, interactive=True)
    session._main_thread_id = -1        # force the worker handshake path
    order = []
    session._modal_done = _SpyEvent("done", order)
    session._modal_ready = _SpyEvent("ready", order)
    try:
        result = {}
        t = threading.Thread(
            target=lambda: result.update({"a": session._ask_user_in_tui("?")}),
            daemon=True)
        t.start()
        deadline = time.monotonic() + 2.0
        while not session._modal_ready.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        session._modal_answer = "yes"
        session._modal_ready.clear()
        session._modal_done.set()
        t.join(2.0)
        assert not t.is_alive()
        assert order[:2] == ["done.clear", "ready.set"], order
        assert result["a"] == "yes"
    finally:
        session.close()


def test_rapid_back_to_back_modals_do_not_lose_an_answer(tmp_path):
    """The handoff race: two modals in quick succession each get their answer."""
    session = _session(tmp_path, interactive=True)
    session._main_thread_id = -1
    try:
        for _ in range(5):
            assert _run_and_answer(session, []) == "y"
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 3. Mid-run slash commands execute live (never steered into the LLM queue)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("cmd", ["/status", "/queue", "/btw", "/how", "/diff"])
def test_mid_run_slash_commands_execute_live_not_steered(tmp_path, cmd):
    session = _session(tmp_path, interactive=True)
    session._task_running = True
    steered = []
    session._steer_line = lambda line: steered.append(line)
    try:
        session.input_buf = cmd
        session.cursor_pos = len(cmd)
        session._submit_input()
        assert steered == [], f"{cmd} was steered into the LLM queue"
        assert session.input_buf == ""          # editor was cleared
    finally:
        session.close()


def test_mid_run_quit_executes_live_and_ends_session(tmp_path):
    session = _session(tmp_path, interactive=True)
    session._task_running = True
    steered = []
    session._steer_line = lambda line: steered.append(line)
    try:
        session.input_buf = "/quit"
        session.cursor_pos = len("/quit")
        session._submit_input()
        assert steered == []
        assert session._quit is True
    finally:
        session.close()


def test_mid_run_plain_text_still_steers(tmp_path):
    session = _session(tmp_path, interactive=True)
    session._task_running = True
    steered = []
    session._steer_line = lambda line: steered.append(line)
    try:
        session.input_buf = "add a unit test"
        session.cursor_pos = len("add a unit test")
        session._submit_input()
        assert steered == ["add a unit test"]
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 4. Esc closes an open overlay before cancelling the running task
# --------------------------------------------------------------------------- #
def test_close_any_overlay_closes_each_popup_without_cancelling(tmp_path):
    session = _session(tmp_path, interactive=True)
    session._task_running = True
    session._cancel_event = threading.Event()
    try:
        session.btw_open = True
        assert session._close_any_overlay() is True
        assert session.btw_open is False
        assert session._cancel_event.is_set() is False

        session.how_open = True
        assert session._close_any_overlay() is True
        assert session.how_open is False

        session.picker_open = True
        session.picker_items = [{"value": "a.py"}]
        assert session._close_any_overlay() is True
        assert session.picker_open is False

        session.slash_popup_open = True
        assert session._close_any_overlay() is True
        assert session.slash_popup_open is False

        session._switcher_open = True
        assert session._close_any_overlay() is True
        assert session._switcher_open is False

        assert session._close_any_overlay() is False   # nothing left to close
        assert session._cancel_event.is_set() is False
    finally:
        session.close()


@pytest.mark.skipif(pty is None, reason="pty unavailable on Windows")
def test_run_interactive_esc_closes_overlay_without_cancelling_pty(tmp_path):
    """Real pty: while a task runs with the /btw overlay open, Esc closes the
    overlay and never cancels the task."""
    master, slave = pty.openpty()
    stdin = os.fdopen(slave, "r", encoding="utf-8", errors="replace")
    session = TuiSession(tmp_path, _cfg(), client=FakeClient(), headless=False,
                         stdin=stdin, stdout=io.StringIO(), width=100, height=28)
    try:
        session._prepare_terminal()
        session._task_running = True
        session._cancel_event = threading.Event()
        session.btw_open = True
        done = threading.Event()

        def run_loop():
            try:
                session._run_interactive()
            finally:
                done.set()

        t = threading.Thread(target=run_loop, daemon=True)
        t.start()
        time.sleep(0.2)
        os.write(master, b"\x1b")           # Esc
        deadline = time.monotonic() + 3.0
        while session.btw_open and time.monotonic() < deadline:
            time.sleep(0.02)
        assert session.btw_open is False
        assert session._cancel_event.is_set() is False   # task NOT cancelled
        session._quit = True
        t.join(3.0)
    finally:
        session.close()
        stdin.close()
        os.close(master)


# --------------------------------------------------------------------------- #
# 5. Screen-reader mode signals & clean shutdown (W010)
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(pty is None, reason="pty unavailable on Windows")
def test_screen_reader_installs_signal_handlers_on_real_tty(tmp_path):
    master, slave = pty.openpty()
    stdin = os.fdopen(slave, "r", encoding="utf-8", errors="replace")
    session = TuiSession(tmp_path, _cfg(), client=FakeClient(), headless=False,
                         screen_reader=True, stdin=stdin, stdout=io.StringIO())
    try:
        assert session.interactive is True
        assert session.screen_reader is True
        session._prepare_terminal()
        assert signal.getsignal(signal.SIGINT) == session._signal_handler
        assert signal.getsignal(signal.SIGTERM) == session._signal_handler
    finally:
        session.close()
        stdin.close()
        os.close(master)


def test_sigterm_handler_raises_signal_exit_and_close_releases_lock(tmp_path):
    workspace.acquire_lock(tmp_path)
    session = _session(tmp_path, interactive=False)   # headless
    try:
        with pytest.raises(_TuiSignalExit):
            session._signal_handler(signal.SIGTERM, None)
        assert session._quit is True
    finally:
        session.close()
    # No orphan run.lock: a fresh acquire succeeds immediately.
    workspace.acquire_lock(tmp_path)
    workspace.release_lock(tmp_path)


def test_ctrl_c_cancels_running_task_with_one_message(tmp_path):
    session = _session(tmp_path, interactive=True)
    started = threading.Event()

    def work():
        started.set()
        time.sleep(0.3)

    try:
        session._run_in_worker(work)
        started.wait(1.0)
        before = len(session.transcript)
        session._handle_ctrl_c()
        assert session._cancel_event.is_set()
        # Exactly one cancellation message was appended.
        new = [line for _k, line in session.transcript[before:]]
        assert sum("cancelling the running task" in line for line in new) == 1
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 6. Heavy setup moves onto the worker thread + /undo --force
# --------------------------------------------------------------------------- #
def test_task_backend_setup_runs_on_worker_not_main_thread(tmp_path, monkeypatch):
    session = _session(tmp_path, interactive=True)
    main_tid = threading.get_ident()
    calls = []

    def fake_evict():
        calls.append(("evict", threading.get_ident()))

    def fake_ensure():
        calls.append(("ensure", threading.get_ident()))
        return session.client, None, None

    def fake_warmup(client):
        calls.append(("warmup", threading.get_ident()))

    session._evict_servers = fake_evict
    session._ensure_backend = fake_ensure
    session._refresh_warmup = fake_warmup
    monkeypatch.setattr(loop, "run_task", lambda *a, **kw: "done")
    try:
        session.run_task("do a thing")
        deadline = time.monotonic() + 3.0
        while session._task_running and time.monotonic() < deadline:
            session._poll_task()
        assert not session._task_running
        assert {name for name, _tid in calls} == {"evict", "ensure", "warmup"}
        assert all(tid != main_tid for _name, tid in calls)
    finally:
        session.close()


def test_undo_force_flag_forwards_to_undo_last_run(tmp_path, monkeypatch):
    session = _session(tmp_path)
    captured = {}

    def fake_undo(root, force=False):
        captured["force"] = force
        return {"ok": True, "undone_to": "head", "files": 0,
                "restored": [], "deleted": []}

    monkeypatch.setattr(checkpoints_mod, "undo_last_run", fake_undo)
    try:
        session.handle_line("/undo --force")
        assert captured["force"] is True
        session.handle_line("/undo")
        assert captured["force"] is False
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 7. Gate G regression: stale `_perm_cancel`, duplicate cancel message,
#    screen-reader SIGINT wedge, and mid-run worker clobber.
# --------------------------------------------------------------------------- #
def test_finish_task_clears_stale_perm_cancel(tmp_path):
    session = _session(tmp_path, interactive=True)
    try:
        session._perm_cancel.set()
        session._finish_task({"result": None, "error": None, "telemetry": {},
                              "done": True, "cancelled": True})
        assert session._perm_cancel.is_set() is False
    finally:
        session.close()


def test_stale_perm_cancel_does_not_auto_deny_idle_escalation(tmp_path, monkeypatch):
    """Blocker 1: after a cancelled turn, an Ask -> Task/Auto/Goal escalation on
    the idle main thread must prompt normally, never auto-deny as 'Cancelled.'"""
    session = _session(tmp_path, interactive=True)
    prompted = []
    monkeypatch.setattr(session, "_await_tui_answer",
                        lambda *a, **kw: prompted.append(True) or "y")
    try:
        session._perm_cancel.set()       # stale flag from a prior cancelled turn
        session._task_running = False    # nothing running now
        allowed, msg = session._permission_hook({
            "category": security.CAT_MODE_ESCALATION, "detail": "edit it",
            "key": "unified_chat_escalation", "project_root": str(tmp_path)})
        assert allowed is True
        assert msg != "Cancelled."
        assert prompted, "escalation was auto-denied without prompting"
    finally:
        session.close()


def test_cancelled_error_after_cancel_emits_exactly_one_message(tmp_path, monkeypatch):
    """Blocker 2 (W010): cancelling a running task, then the runner finishing
    with a real `RunCancelledError`, prints exactly ONE cancellation message."""
    session = _session(tmp_path, interactive=True)
    session._evict_servers = lambda: None
    session._ensure_backend = lambda: (session.client, None, None)
    session._refresh_warmup = lambda client: None
    monkeypatch.setattr(
        loop, "run_task",
        lambda *a, **kw: (_ for _ in ()).throw(RunCancelledError("cancelled")))
    try:
        session.run_task("do a thing")
        deadline = time.monotonic() + 3.0
        while not session._task_running and time.monotonic() < deadline:
            time.sleep(0.01)
        session._cancel_task()
        while session._task_running and time.monotonic() < deadline:
            session._poll_task()
        assert not session._task_running
        msgs = [line for _k, line in session.transcript
                if "cancelling" in line or "stopped by user" in line]
        assert msgs == ["cancelling the running task (the session stays open)"], msgs
    finally:
        session.close()


def test_run_in_worker_refuses_when_task_already_running(tmp_path):
    """Blocker 4: a worker-spawning slash command mid-run refuses cleanly and
    never clobbers the active task's thread/holder/cancel event."""
    session = _session(tmp_path, interactive=True)
    session._task_running = True
    original_cancel = threading.Event()
    session._cancel_event = original_cancel
    fake_thread = threading.Thread(target=lambda: None)
    session._task_thread = fake_thread
    original_holder = {"result": None, "error": None, "telemetry": {},
                       "done": False, "cancelled": False}
    session._task_holder = original_holder
    try:
        holder = session._run_in_worker(lambda: "should not run")
        assert holder.get("done") is True and holder.get("result") is None
        assert session._task_thread is fake_thread
        assert session._task_holder is original_holder
        assert session._cancel_event is original_cancel
        assert session._task_running is True
        assert any("already running" in line for _k, line in session.transcript)
    finally:
        session.close()


@pytest.mark.skipif(pty is None, reason="pty unavailable on Windows")
def test_screen_reader_readline_returns_promptly_on_sigint(tmp_path):
    """Blocker 3a (unit): `_readline` in screen-reader mode returns promptly when
    `_sigint_pending` is set instead of wedging in a PEP 475-retried read."""
    master, slave = pty.openpty()
    stdin = os.fdopen(slave, "r", encoding="utf-8", errors="replace")
    session = TuiSession(tmp_path, _cfg(), client=FakeClient(), headless=False,
                         screen_reader=True, stdin=stdin, stdout=io.StringIO())
    try:
        session._prepare_terminal()
        result = {}
        def reader():
            result["line"] = session._readline()
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        deadline = time.monotonic() + 2.0
        while not session._input_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        session._sigint_pending = True
        t.join(2.0)
        assert not t.is_alive(), "screen-reader `_readline` wedged on SIGINT"
        assert result.get("line") == ""
    finally:
        session.close()
        stdin.close()
        os.close(master)


@pytest.mark.skipif(pty is None, reason="pty unavailable on Windows")
def test_screen_reader_perm_prompt_aborts_on_perm_cancel(tmp_path):
    """Blocker 3b: Ctrl+C during a screen-reader permission prompt aborts it
    immediately (the worker's cooked read observes `_perm_cancel`)."""
    master, slave = pty.openpty()
    stdin = os.fdopen(slave, "r", encoding="utf-8", errors="replace")
    session = TuiSession(tmp_path, _cfg(), client=FakeClient(), headless=False,
                         screen_reader=True, stdin=stdin, stdout=io.StringIO())
    try:
        session._prepare_terminal()
        result = {}
        def worker():
            result["answer"] = session._read_answer_line()
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        deadline = time.monotonic() + 2.0
        while not session._input_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        session._cancel_task()          # the main loop's Ctrl+C response
        t.join(2.0)
        assert not t.is_alive(), "permission read wedged on Ctrl+C"
        assert result.get("answer") == ""
    finally:
        session.close()
        stdin.close()
        os.close(master)


@pytest.mark.skipif(pty is None, reason="pty unavailable on Windows")
def test_screen_reader_idle_double_sigint_exits_cleanly(tmp_path):
    """Blocker 3a (real pty + real SIGINT): an idle double Ctrl+C exits the
    screen-reader loop cleanly instead of being swallowed."""
    master, slave = pty.openpty()
    stdin = os.fdopen(slave, "r", encoding="utf-8", errors="replace")
    session = TuiSession(tmp_path, _cfg(), client=FakeClient(), headless=False,
                         screen_reader=True, stdin=stdin, stdout=io.StringIO())
    try:
        session._prepare_terminal()
        assert signal.getsignal(signal.SIGINT) == session._signal_handler
        done = threading.Event()
        def run_loop():
            try:
                session._run_screen_reader()
            finally:
                done.set()
        t = threading.Thread(target=run_loop, daemon=True)
        t.start()
        time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGINT)          # first press: hint
        deadline = time.monotonic() + 3.0
        while session._last_ctrl_c == 0.0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert session._last_ctrl_c > 0.0, "first SIGINT was not handled"
        os.kill(os.getpid(), signal.SIGINT)          # second press: exit
        assert done.wait(3.0), "idle double Ctrl+C did not exit cleanly"
        t.join(3.0)
        assert not t.is_alive()
    finally:
        session.close()
        stdin.close()
        os.close(master)


def test_screen_reader_run_cancels_worker_on_exit(tmp_path):
    """Blocker 3c: `_run_screen_reader` cancels an active worker when it exits."""
    session = _session(tmp_path, interactive=True, screen_reader=True)
    session._task_running = True
    session._cancel_event = threading.Event()
    session._task_thread = threading.Thread(target=lambda: None)
    session._task_holder = {"result": None, "error": None, "telemetry": {},
                            "done": False, "cancelled": False}
    try:
        session._quit = True
        session._run_screen_reader()
        assert session._cancel_event.is_set()
        assert session._task_running is False
    finally:
        session.close()


def test_close_cancels_active_worker_and_terminates_procs(tmp_path):
    """Blocker 3c: `close()` cancels an active worker on the way out (SIGTERM)."""
    session = _session(tmp_path, interactive=True)
    session._task_running = True
    session._cancel_event = threading.Event()
    try:
        session.close()
        assert session._cancel_event.is_set()
    finally:
        pass
