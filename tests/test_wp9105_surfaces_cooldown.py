"""WP-9105 Task 5C: cross-surface rate-limit cooldown surfacing & continuity.

Verifies the observable behavior of in-place wait/resume across the GUI, TUI,
CLI and daemon surfaces -- all offline, never a live hosted API call:

* GUI: ``fn(job)`` executes exactly once (never replayed from the top after a
  429); ``/api/state`` and ``/api/snapshot`` expose the active ``rate_limit``
  countdown metadata and clear it on resume/Stop.
* TUI & CLI: ``RateLimitPausedError`` is caught cleanly with the true reset
  time and an actionable hint (no top-level replay).
* Daemon W041: after a tool edit completes and a later call pauses, the resume
  happens in-place (the parked worker retries the pending call) with ZERO
  ``_spawn_prompt`` replay; cancellation during the wakeup race sends zero
  further requests.
* Daemon W074: run-scoped permission grants are cleared when a call parks, so
  an admin-revoked permission is never revived from a stale grant.
"""
from __future__ import annotations

import io
import time
from pathlib import Path

from pedacito import daemon, journal
from pedacito.config.schema import Config
from pedacito.llm.errors import RateLimitPausedError


def _rl_err(**kw) -> RateLimitPausedError:
    """A ``RateLimitPausedError`` carrying the full cooldown context."""
    err = RateLimitPausedError(
        "Rate limit cooldown is 300s; task paused for automatic resume.",
        provider=kw.get("provider", "openai"),
        retry_after_s=kw.get("retry_after_s", 300.0),
        reset_at=kw.get("reset_at", time.time() + 300.0))
    err.credential_id = kw.get("credential_id", "cred-A")
    err.hard_quota = kw.get("hard_quota", False)
    return err


# --------------------------------------------------------------------------- #
# GUI: fn(job) never replayed + /api/state & /api/snapshot persistence
# --------------------------------------------------------------------------- #

def test_gui_fn_job_executes_once_and_rate_limit_persists(tmp_path, monkeypatch):
    from pedacito.gui import core, jobs

    state = core.State(session_id="gui-5c", load_global_threads=False)
    state.cfg = Config(auto_resume_rate_limits=False)
    calls = []
    events = []

    class _Proxy:
        def _resolve(self):
            return state

        def __getattr__(self, name):
            return getattr(state, name)

    monkeypatch.setattr(jobs, "STATE", _Proxy())
    monkeypatch.setattr(jobs, "_notify_job", lambda *_a: None)
    monkeypatch.setattr(jobs, "_push_hardware", lambda: None)
    monkeypatch.setattr(state, "save_active_thread", lambda **_k: None)
    monkeypatch.setattr(state.bus, "publish",
                        lambda t, **kw: events.append((t, kw)))

    def paused(_job):
        calls.append(1)
        raise _rl_err(provider="openai", credential_id="cred-A")

    job = jobs.spawn("task", "pause test", paused)
    assert job is not None
    job.thread.join(timeout=3)
    assert not job.thread.is_alive()
    # fn(job) ran exactly once: authorized auto-resume waits in-place inside
    # LLMClient._execute_with_retry (5A); this surface never replays fn.
    assert calls == [1]
    assert job.terminal_status == "blocked"

    rl = state.rate_limit
    assert rl is not None
    assert rl["provider"] == "openai"
    assert rl["credential_id"] == "cred-A"
    assert rl["hard_quota"] is False
    assert rl["job_id"] == job.id
    assert rl["reset_at"] > 0

    # Both /api/state (status()) and /api/snapshot (snapshot()["status"]) expose
    # the same record, so a reload or tab switch re-hydrates RateLimitCard.
    assert state.status()["rate_limit"] == rl
    assert state.snapshot()["status"]["rate_limit"] == rl

    # Clearing (resume / Stop) removes it from both surfaces.
    state.clear_rate_limit()
    assert state.rate_limit is None
    assert state.status()["rate_limit"] is None
    assert state.snapshot()["status"]["rate_limit"] is None


def test_gui_set_rate_limit_none_clears_and_is_json_safe():
    from pedacito.gui import core

    state = core.State(session_id="gui-5c-clear", load_global_threads=False)
    state.cfg = Config()
    state.set_rate_limit({"provider": "openai", "reset_at": 123.0})
    assert state.status()["rate_limit"]["provider"] == "openai"
    state.set_rate_limit(None)
    assert state.rate_limit is None


# --------------------------------------------------------------------------- #
# TUI & CLI: RateLimitPausedError caught with reset time + hint
# --------------------------------------------------------------------------- #

def test_tui_surfaces_rate_limit_pause_with_reset_time(tmp_path):
    from pedacito.tui import TuiSession

    session = TuiSession(tmp_path, Config(auto_resume_rate_limits=False),
                         headless=True, stdout=io.StringIO())
    try:
        err = _rl_err(provider="anthropic")
        session._show_rate_limit_pause(err)
        text = "\n".join(session.activity)
        assert "anthropic" in text
        assert "paused" in text
        assert "reset" in text
        # The live `rate_limit` event line carries a cancellable countdown.
        session._on_event("rate_limit", {
            "provider": "anthropic", "retry_after_s": 42.0,
            "reset_at": time.time() + 42.0, "remaining_s": 42.0})
        assert "resuming in" in session._stream_status
        assert "cancel" in session._stream_status
        # A waiting-phase countdown does not spam the activity pane.
        before = len(session.activity)
        session._on_event("rate_limit", {
            "provider": "anthropic", "retry_after_s": 42.0,
            "reset_at": time.time() + 42.0, "remaining_s": 41.0,
            "phase": "waiting"})
        assert len(session.activity) == before
    finally:
        session.close()


def test_cli_rate_limit_banner_has_reset_time_and_actionable_hint():
    from pedacito.cli.dispatch import _rate_limit_banner

    msg = _rate_limit_banner(_rl_err(provider="deepseek"))
    assert "deepseek" in msg
    assert "reset" in msg
    assert "auto_resume_rate_limits" in msg


# --------------------------------------------------------------------------- #
# Daemon W041: zero _spawn_prompt replay + in-place resume
# --------------------------------------------------------------------------- #

def _daemon(tmp_path, runner, auto_resume=True):
    root = tmp_path / "project"
    root.mkdir()
    srv = daemon.DaemonServer(
        state_dir=tmp_path / "state",
        cfg=Config(auto_resume_rate_limits=auto_resume), runner=runner)
    srv.start()
    return srv, srv.create_session(root), root


def test_daemon_w041_resumes_in_place_without_spawn_prompt_replay(tmp_path):
    calls = []

    def runner(ctx, task, apply_):
        calls.append(1)
        if len(calls) == 1:
            raise _rl_err(reset_at=time.time() + 30.0)
        return {"reply": "resumed"}

    srv, ws, _root = _daemon(tmp_path, runner, auto_resume=True)
    spawn_calls = []
    original_spawn = srv._spawn_prompt

    def spy_spawn(w, task, apply_, pinned=None):
        spawn_calls.append(task)
        return original_spawn(w, task, apply_, pinned=pinned)

    srv._spawn_prompt = spy_spawn
    try:
        srv._spawn_prompt(ws, "resume task", False)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ws.state != "paused_rate_limit":
            time.sleep(0.05)
        assert ws.state == "paused_rate_limit"
        assert calls == [1]

        # Expire the cooldown: the watcher must wake the parked worker in-place,
        # never re-dispatch the whole task via _spawn_prompt.
        ws.rate_limit_reset_at = time.time() - 0.1
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and len(calls) < 2:
            time.sleep(0.05)
        assert calls == [1, 1]            # resumed in-place by the same worker
        assert spawn_calls == ["resume task"]   # zero _spawn_prompt replay
        assert journal.find_paused_tasks(_root) == []
    finally:
        srv.stop()


def test_daemon_w041_cancel_during_wakeup_race_sends_zero_requests(tmp_path):
    calls = []

    def runner(ctx, task, apply_):
        calls.append(1)
        raise _rl_err(reset_at=time.time() + 30.0)

    srv, ws, _root = _daemon(tmp_path, runner, auto_resume=True)
    try:
        srv._spawn_prompt(ws, "cancel me", False)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ws.state != "paused_rate_limit":
            time.sleep(0.05)
        assert ws.state == "paused_rate_limit"
        assert calls == [1]

        # Cancel while the worker is parked (the wakeup race): the worker must
        # abort with zero further requests, never retry the pending call.
        ws.ctx.cancel("cancelled")
        ws.rate_limit_reset_at = time.time() - 0.1
        time.sleep(2.0)                  # give the watcher a full poll cycle
        assert calls == [1]              # zero requests after cancel
    finally:
        srv.stop()


# --------------------------------------------------------------------------- #
# Daemon W074: run-scoped grants revalidated after a pause
# --------------------------------------------------------------------------- #

def test_daemon_w074_clears_run_grants_after_pause(tmp_path):
    srv, ws, _root = _daemon(tmp_path, lambda *a: {"reply": "ok"},
                             auto_resume=False)
    try:
        broker = ws.ctx.permission_broker
        broker._run_grants.add(("shell", "pytest"))
        broker._run_grants.add(("external_read", "/tmp/data"))

        auto_resume = srv._park_for_rate_limit(ws, _rl_err(), "task", True)
        assert auto_resume is False          # default auto_resume off
        # The stale run-scoped grant is gone: the next protected operation
        # re-requests against current policy (an admin revocation is honoured).
        assert ("shell", "pytest") not in broker._run_grants
        assert ("external_read", "/tmp/data") not in broker._run_grants
        assert ws.rate_limit_credential_id == "cred-A"
        assert ws.rate_limit_hard_quota is False
    finally:
        srv.stop()
