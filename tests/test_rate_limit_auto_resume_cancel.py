"""Regression tests for cancelling rate-limit auto-resume in DaemonServer._cooldown_watch."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import daemon, journal


def test_daemon_auto_resume_cancelled_when_opt_out_lands_mid_countdown(
    tmp_path, monkeypatch
):
    """If the user opts out during the lock-free TaskJournal.append window
    between session claim and spawn, _cooldown_watch must restore
    paused_rate_limit and never call _spawn_prompt or close with paused_resumed.
    """
    calls: list[str] = []
    root = tmp_path / "project-mid-countdown"
    root.mkdir()
    srv = daemon.DaemonServer(
        state_dir=tmp_path / "state",
        runner=lambda ctx, task, apply_: calls.append(task) or {"reply": "ok"},
    )
    srv.start()
    ws = srv.create_session(root)

    orig_append = journal.TaskJournal.append
    opt_out_fired = threading.Event()
    opt_out_responses: list[tuple[int, dict]] = []

    def hooked_append(self_journal, kind, **data):
        if kind == "rate_limit_resume" and not opt_out_fired.is_set():
            opt_out_responses.append(srv._auto_resume(ws, {"enabled": False}))
            opt_out_fired.set()
        return orig_append(self_journal, kind, **data)

    monkeypatch.setattr(journal.TaskJournal, "append", hooked_append)

    try:
        with srv._lock:
            ws.task = "resume task"
            ws.state = "paused_rate_limit"
            ws.auto_resume_rate_limits = True
            ws.ctx.cfg.auto_resume_rate_limits = True
            ws.rate_limit_reset_at = time.time() - 0.1

        assert opt_out_fired.wait(timeout=5.0), (
            "_cooldown_watch did not reach TaskJournal.append"
        )

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with srv._lock:
                if ws.state == "paused_rate_limit":
                    break
            time.sleep(0.02)

        time.sleep(0.15)
        assert opt_out_responses == [
            (200, {
                "ok": True,
                "session_id": ws.session_id,
                "auto_resume_rate_limits": False,
            })
        ]
        assert calls == []
        assert ws.workers == []
        assert ws.state == "paused_rate_limit"
        assert ws.auto_resume_rate_limits is False
        assert ws.ctx.cfg.auto_resume_rate_limits is False

        journal_dir = root / ".pedacito" / "journal"
        if journal_dir.is_dir():
            for path in journal_dir.glob("*.jsonl"):
                records = journal.read_journal(path)
                assert not any(
                    r.kind == "task_end"
                    and r.data.get("status") == "paused_resumed"
                    for r in records
                )
    finally:
        srv.stop()


def test_daemon_stays_paused_when_opt_out_precedes_the_watcher_pass(tmp_path):
    """If the user opts out before _cooldown_watch runs its pass, the session
    remains paused_rate_limit and never spawns."""
    calls: list[str] = []
    root = tmp_path / "project-pre-pass"
    root.mkdir()
    srv = daemon.DaemonServer(
        state_dir=tmp_path / "state",
        runner=lambda ctx, task, apply_: calls.append(task) or {"reply": "ok"},
    )
    srv.start()
    ws = srv.create_session(root)

    try:
        with srv._lock:
            ws.task = "resume task"
            ws.state = "paused_rate_limit"
            ws.auto_resume_rate_limits = True
            ws.ctx.cfg.auto_resume_rate_limits = True
            ws.rate_limit_reset_at = time.time() + 30.0

        status, body = srv._auto_resume(ws, {"enabled": False})
        assert status == 200
        assert body["auto_resume_rate_limits"] is False

        with srv._lock:
            ws.rate_limit_reset_at = time.time() - 0.1

        time.sleep(1.8)
        assert calls == []
        assert ws.workers == []
        assert ws.state == "paused_rate_limit"
        assert ws.auto_resume_rate_limits is False
    finally:
        srv.stop()
