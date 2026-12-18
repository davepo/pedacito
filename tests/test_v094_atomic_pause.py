"""R09: pause must reach the owner before an atomic review write settles."""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import checkpoints, control_ui, daemon, fileio, review
from pedacito.cli.cmd_ops import _cmd_agents


def test_pause_during_atomic_review_rename(tmp_path, monkeypatch, capsys):
    root = tmp_path / "project"
    root.mkdir()
    state = tmp_path / "state"
    target = root / "a.py"
    before, after = "x = 1\n", "x = 2\n"
    target.write_text(before, encoding="utf-8")
    staged, renaming, release = (threading.Event() for _ in range(3))
    writes = []
    replace = fileio._os_replace

    def delayed_replace(src, dst):
        if Path(dst) == target:
            writes.append(dst)
            renaming.set()
            # Hold the real rename beyond the client's timeout unless pause
            # has already been acknowledged. No timing race with a fixed sleep.
            assert release.wait(10)
        replace(src, dst)

    def runner(ctx, task, apply, pins):
        rows, added, removed, hunks = review.build_diff(before, after)
        diffs = [review.FileDiff("a.py", rows, added, removed,
                                 review._sha(before), after, "edit",
                                 hunks=hunks, before_text=before)]
        rows, added, removed, hunks = review.build_diff("", after)
        diffs.append(review.FileDiff("b.py", rows, added, removed,
                                     review._sha(""), after, "create", hunks=hunks))
        item = ctx.review_queue.stage(
            task=task, diffs=diffs,
            writer=lambda: review.write_files(root, diffs, None))
        staged.set()
        assert item.done.wait(15)
        return {"reply": item.outcome}

    monkeypatch.setattr(fileio, "_os_replace", delayed_replace)
    server = daemon.DaemonServer(state_dir=state, runner=runner)
    server.start()
    try:
        ws = server.create_session(root)
        sid = ws.session_id
        plane = ws.ensure_control()
        plane.set_identity(attempt_id=3, revision=7)
        assert server._prompt(ws, {"task": "edit", "review": True})[0] == 202
        assert staged.wait(5)
        worker, = ws.workers
        item, = ws.ctx.review_queue.pending_reviews()
        rid = item.review_id
        args = SimpleNamespace(action="pause", command_id="pause-once",
                               session_id=sid, state_dir=state, json=True)
        capsys.readouterr()
        with ThreadPoolExecutor(max_workers=2) as pool:
            def apply():
                return daemon.daemon_request(
                    "POST", f"/v1/sessions/{sid}/review",
                    {"review_id": rid, "action": "apply", "files": ["a.py"]},
                    state_dir=state, timeout=15)

            first = pool.submit(apply)
            try:
                assert renaming.wait(5)
                replay = pool.submit(apply)
                rendered = []
                with monkeypatch.context() as patch:
                    patch.setattr(control_ui, "staged_snapshot",
                                  lambda *a, **k: rendered.append(True) or {})
                    assert _cmd_agents(args) == 0
                assert not rendered
                result = json.loads(capsys.readouterr().out)
                assert result["status"] == "pending_boundary"
                assert not plane.paused and plane.in_flight
                assert target.read_text(encoding="utf-8") == before
                # Other clients still see the staged proposal rather than
                # the writer's temporary partial selection.
                code, snap = control_ui.remote(sid, state_dir=state)
                assert code == 200 and snap["pending_review_ids"] == [rid]
                assert snap["pending_reviews"][0]["files"] == ["a.py", "b.py"]
                # Workspace resolution and replay cannot queue another pause.
                args.session_id, args.root = "", root
                assert _cmd_agents(args) == 0
                assert json.loads(capsys.readouterr().out) == result
                assert plane.snapshot()["pending"] == ["pause-once"]
                assert not first.done() and not replay.done()
            finally:
                release.set()
            assert first.result()[0] == 200
            assert replay.result()[0] == 409
        deadline = time.monotonic() + 3
        while not plane.paused and time.monotonic() < deadline:
            time.sleep(0.01)
        assert plane.paused and worker.is_alive()
        assert not plane.in_flight
        assert writes == [target]
        assert target.read_text(encoding="utf-8") == after
        assert not (root / "b.py").exists()
        assert len(checkpoints.list_accepted_effects(root, acceptance_id=rid)) == 1
        args.action, args.command_id, args.session_id = "resume", "continue", sid
        assert _cmd_agents(args) == 0
        worker.join(3)
        assert not worker.is_alive() and not plane.paused
    finally:
        release.set()
        server.stop()


def test_pause_context_preserves_fences(tmp_path, capsys):
    server = daemon.DaemonServer(state_dir=tmp_path / "state")
    server.start()
    try:
        ws = server.create_session(tmp_path)
        sid = ws.session_id
        plane = ws.ensure_control()
        plane.set_identity(attempt_id=4, revision=2)
        original = plane.snapshot()
        code, body = control_ui.command_context(sid, "pause", state_dir=server.state_dir)
        assert code == 200 and plane.snapshot() == original
        cmd = control_ui.command(body["control"], "pause", command_id="old")
        plane.set_identity(attempt_id=5)
        code, response = control_ui.remote(sid, cmd, state_dir=server.state_dir)
        assert code == 409 and response["status"] == "superseded"
        args = SimpleNamespace(action="pause", command_id="stale",
                               expected_version="obsolete", session_id=sid,
                               state_dir=server.state_dir, json=True)
        assert _cmd_agents(args) == 1
        assert json.loads(capsys.readouterr().out)["status"] == "superseded"
        args.action, args.expected_version = "resume", ""
        assert _cmd_agents(args) == 1
        assert "command_id reused" in json.loads(capsys.readouterr().out)["detail"]
        assert not plane.paused
    finally:
        server.stop()


@pytest.mark.parametrize("sid", ["", "ses_timeout"])
@pytest.mark.parametrize("json_out", [True, False])
def test_transport_timeout_is_not_missing_discovery(monkeypatch, capsys, sid, json_out):
    error = "TimeoutError: timed out"
    monkeypatch.setattr(daemon, "daemon_request", lambda *a, **k: (0, {"error": error}))
    assert _cmd_agents(SimpleNamespace(action="pause", session_id=sid, json=json_out)) == 1
    output = capsys.readouterr()
    message = json.loads(output.out)["error"] if json_out else output.err
    assert error in message and "daemon not running" not in message
