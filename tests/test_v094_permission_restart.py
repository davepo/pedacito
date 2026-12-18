"""WP-A: durable parked permissions across a real daemon restart (SH-2 F4).

Covers atomic persistence before notification, recovery from the same daemon
state directory with the original ids and absolute deadline, restart
preservation versus ordinary cancellation, explicit decisions (including
standing grants), stale/duplicate rejection, exactly one alert, and a real
subprocess restart with a PID change and no automatic replay/self-approval.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import daemon, permission_recovery  # noqa: E402


def _request(info, method, path, body=None, *, token=None, timeout=5.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Pedacito-Token"] = token
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data, headers=headers,
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload


def _wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _park_permission(srv, info, root, *, timeout_s=30.0):
    code, created = _request(
        info, "POST", "/v1/sessions",
        {"root": str(root), "background": True}, token=info["token"])
    assert code == 201, created
    sid = created["session_id"]
    ws = srv.get_session(sid)
    ws.ctx.permission_broker.timeout_s = timeout_s
    notified = threading.Event()

    def _on_permission_emitted(env):
        if getattr(env, "kind", "") == "permission_request":
            notified.set()

    # Registered after DaemonServer._on_bus_event, so `notified` fires only
    # after durable persistence and notification dispatch have completed.
    ws.ctx.event_bus.add_listener(_on_permission_emitted)
    result: dict = {}

    def ask():
        result["answer"] = ws.ctx.permission_broker.request({
            "category": "shell", "action_summary": "Run echo hi",
            "detail": "echo hi", "key": "echo hi"})

    worker = threading.Thread(target=ask, daemon=True)
    try:
        worker.start()
        assert notified.wait(timeout=5.0)
        assert _wait_until(lambda: bool(ws.ctx.permission_broker.pending()))
    finally:
        ws.ctx.event_bus.remove_listener(_on_permission_emitted)
    ws.state = "waiting_permission"
    return sid, ws, worker, result, ws.ctx.permission_broker.pending()[0]


def test_pending_permission_is_persisted_before_notification(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    try:
        store = permission_recovery.PermissionRecoveryStore(state)
        seen: dict = {}

        def notify(ws, event, detail):
            seen.setdefault("events", []).append(event)
            seen["persisted"] = store.load_pending()

        srv._notify = notify
        sid, ws, worker, result, pending = _park_permission(srv, info, root)
        assert seen["events"] == ["permission"]
        persisted = seen["persisted"]
        assert persisted and persisted[0]["session"]["session_id"] == sid
        row = persisted[0]["pending"][0]
        assert row["request"]["request_id"] == pending["request_id"]
        assert row["deadline"] == pytest.approx(pending["deadline"])
        # The state file is one atomic JSON document, never a partial write.
        raw = store.path.read_text(encoding="utf-8")
        assert json.loads(raw)["sessions"][sid]["pending"]
        ws.ctx.permission_broker.decide(
            sid, pending["request_id"], "deny")
        worker.join(timeout=3)
        assert result["answer"][0] is False
    finally:
        srv.stop()


def test_restart_recovers_original_ids_deadline_and_one_alert(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    alerts: list[str] = []
    srv._notify = lambda _ws, event, _detail: alerts.append(event)
    try:
        sid, ws, worker, result, before = _park_permission(srv, info, root)
        assert alerts == ["permission"]
        srv.stop(drain_timeout_s=2.0)
        worker.join(timeout=2)
        assert result["answer"][0] is False
    finally:
        try:
            srv.stop(drain_timeout_s=0.2)
        except Exception:
            pass

    srv2 = daemon.DaemonServer(state_dir=state)
    info2 = srv2.start()
    alerts2: list[str] = []
    srv2._notify = lambda _ws, event, _detail: alerts2.append(event)
    try:
        code, meta = _request(
            info2, "GET", f"/v1/sessions/{sid}", token=info2["token"])
        assert code == 200, meta
        assert meta["state"] == "waiting_permission"
        assert meta["pending_permission_ids"] == [before["request_id"]]
        assert meta["pending_permission_count"] == 1
        recovered = meta["pending_permissions"][0]
        for key in ("request_id", "session_id", "created_at", "deadline",
                    "expires_at", "category", "detail", "key"):
            assert recovered[key] == before[key], key
        assert recovered["id"] == before["id"]
        # Recovery re-arms the prompt without a second alert or self-approval.
        assert alerts2 == []
        assert alerts == ["permission"]
        ws2 = srv2.get_session(sid)
        assert ws2.state == "waiting_permission"
        assert ws2.ctx.permission_broker.pending()
        assert not ws2.workers
        assert "permission_decision" not in [
            e.kind for e in ws2.ctx.event_bus.replay(0)[0]
        ]
        # Explicit decision is accepted exactly once.
        code, body = _request(
            info2, "POST", f"/v1/sessions/{sid}/permission",
            {"request_id": before["request_id"], "decision": "allow_once"},
            token=info2["token"])
        assert code == 200 and body["ok"] is True, body
        code, body = _request(
            info2, "POST", f"/v1/sessions/{sid}/permission",
            {"request_id": before["request_id"], "decision": "allow_once"},
            token=info2["token"])
        assert code == 409 and body["ok"] is False, body
        code, meta2 = _request(
            info2, "GET", f"/v1/sessions/{sid}", token=info2["token"])
        assert code == 200
        assert meta2["pending_permission_count"] == 0
        assert meta2["state"] != "running"
    finally:
        srv2.stop()


def test_ordinary_cancel_and_delete_clear_parked_permissions(tmp_path):
    for action in ("cancel", "delete"):
        state = tmp_path / f"state-{action}"
        root = tmp_path / f"proj-{action}"
        root.mkdir()
        srv = daemon.DaemonServer(state_dir=state)
        info = srv.start()
        try:
            sid, ws, worker, result, _pending = _park_permission(
                srv, info, root)
            if action == "cancel":
                code, _body = _request(
                    info, "POST", f"/v1/sessions/{sid}/cancel", {},
                    token=info["token"])
            else:
                code, _body = _request(
                    info, "DELETE", f"/v1/sessions/{sid}",
                    token=info["token"])
            assert code == 200
            worker.join(timeout=3)
            assert result["answer"][0] is False
            srv.stop(drain_timeout_s=2.0)
        finally:
            try:
                srv.stop(drain_timeout_s=0.2)
            except Exception:
                pass
        srv2 = daemon.DaemonServer(state_dir=state)
        info2 = srv2.start()
        try:
            code, _body = _request(
                info2, "GET", f"/v1/sessions/{sid}", token=info2["token"])
            assert code == 404
            assert permission_recovery.PermissionRecoveryStore(
                state).load_pending() == []
        finally:
            srv2.stop()


def test_stale_and_duplicate_decisions_are_rejected(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    try:
        sid, ws, worker, result, before = _park_permission(
            srv, info, root, timeout_s=0.35)
        srv.stop(drain_timeout_s=2.0)
        worker.join(timeout=2)
    finally:
        try:
            srv.stop(drain_timeout_s=0.2)
        except Exception:
            pass
    # Wait past the original deadline, then restart: the stale request must
    # not be actionable (and must not be refreshed to a new timeout).
    time.sleep(0.45)
    srv2 = daemon.DaemonServer(state_dir=state)
    info2 = srv2.start()
    try:
        code, meta = _request(
            info2, "GET", f"/v1/sessions/{sid}", token=info2["token"])
        assert code == 200
        assert meta["pending_permission_count"] == 0
        code, body = _request(
            info2, "POST", f"/v1/sessions/{sid}/permission",
            {"request_id": before["request_id"], "decision": "allow_once"},
            token=info2["token"])
        assert code == 409 and body["ok"] is False
        assert permission_recovery.PermissionRecoveryStore(
            state).load_pending() == []
    finally:
        srv2.stop()


def test_recovered_explicit_standing_grant_is_preserved(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    try:
        sid, _ws, worker, _result, before = _park_permission(
            srv, info, root)
        srv.stop(drain_timeout_s=2.0)
        worker.join(timeout=2)
    finally:
        try:
            srv.stop(drain_timeout_s=0.2)
        except Exception:
            pass
    srv2 = daemon.DaemonServer(state_dir=state)
    info2 = srv2.start()
    try:
        code, body = _request(
            info2, "POST", f"/v1/sessions/{sid}/permission",
            {"request_id": before["request_id"], "decision": "allow_run"},
            token=info2["token"])
        assert code == 200 and body["ok"] is True, body
        ws2 = srv2.get_session(sid)
        # Explicit authorization is recorded as a standing grant, but the
        # original operation is still not replayed automatically.
        assert not ws2.workers
        allowed, _msg = ws2.ctx.permission_broker.request({
            "category": "shell", "detail": "echo hi", "key": "echo hi"})
        assert allowed is True
    finally:
        srv2.stop()


_SUBPROCESS_DAEMON = r"""
import sys, time
from pathlib import Path
from pedacito import daemon
from pedacito.config import Config

state = Path(sys.argv[1])
root = Path(sys.argv[2])
alerts = Path(sys.argv[3])
calls = Path(sys.argv[4])

cfg = Config()
cfg.permission_relay_timeout_s = 60.0

def runner(ctx, task, apply_):
    with calls.open("a", encoding="utf-8") as fh:
        fh.write("call\n")
    allowed, _msg = ctx.permission_broker.request({
        "category": "shell", "action_summary": "Run echo hi",
        "detail": "echo hi", "key": "echo hi"})
    with calls.open("a", encoding="utf-8") as fh:
        fh.write("allowed=%s\n" % bool(allowed))
    return {"reply": "done", "changed_files": []}

srv = daemon.DaemonServer(state_dir=state, cfg=cfg, runner=runner)
def notify(ws, event, detail):
    with alerts.open("a", encoding="utf-8") as fh:
        fh.write(event + "\n")
srv._notify = notify
srv.start()
while not srv._stopped.wait(0.1):
    pass
"""


def _start_daemon_process(tmp_path, state, root, alerts, calls, log_path):
    script = tmp_path / "daemon_child.py"
    if not script.exists():
        script.write_text(_SUBPROCESS_DAEMON, encoding="utf-8")
    env = dict(os.environ)
    repo = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = repo + os.pathsep + env.get("PYTHONPATH", "")
    log = log_path.open("ab")
    proc = subprocess.Popen(
        [sys.executable, str(script), str(state), str(root),
         str(alerts), str(calls)],
        cwd=repo, env=env, stdin=subprocess.DEVNULL,
        stdout=log, stderr=log)
    if not _wait_until(lambda: daemon.read_daemon_info(state) is not None,
                       timeout=10.0):
        proc.kill()
        log.close()
        detail = log_path.read_text(encoding="utf-8", errors="replace")
        raise AssertionError(f"daemon child did not start:\n{detail}")
    return proc, log


def _stop_daemon_process(proc, log, info):
    try:
        code, _body = _request(
            info, "POST", "/v1/shutdown", {}, token=info["token"])
        assert code in (200, 202)
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
        proc.wait(timeout=5)
        raise
    finally:
        log.close()


def test_real_daemon_restart_preserves_actionable_parked_permission(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    alerts = tmp_path / "alerts.log"
    calls = tmp_path / "calls.log"
    proc1, log1 = _start_daemon_process(
        tmp_path, state, root, alerts, calls, tmp_path / "daemon1.log")
    info1 = daemon.read_daemon_info(state)
    assert info1 is not None
    try:
        code, created = _request(
            info1, "POST", "/v1/sessions",
            {"root": str(root), "background": True}, token=info1["token"])
        assert code == 201, created
        sid = created["session_id"]
        code, body = _request(
            info1, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "parked task", "background": True},
            token=info1["token"])
        assert code in (200, 202), body
        def _parked_and_notified():
            _c, meta = _request(
                info1, "GET", f"/v1/sessions/{sid}", token=info1["token"])
            return (
                meta.get("pending_permission_count") == 1
                and meta.get("state") == "waiting_permission"
                and alerts.exists()
                and alerts.read_text(encoding="utf-8").splitlines() == [
                    "permission"]
            )

        assert _wait_until(_parked_and_notified, timeout=8.0)
        code, before_meta = _request(
            info1, "GET", f"/v1/sessions/{sid}", token=info1["token"])
        assert code == 200
        before = before_meta["pending_permissions"][0]
        assert before_meta["state"] == "waiting_permission"
        pid1 = info1["pid"]
        _stop_daemon_process(proc1, log1, info1)
        assert not _wait_until(lambda: daemon.workspace._pid_alive(pid1),
                               timeout=3.0)
    finally:
        if proc1.poll() is None:
            proc1.kill()

    calls_before = calls.read_text(encoding="utf-8")
    assert calls_before.count("call\n") == 1
    assert alerts.read_text(encoding="utf-8").splitlines() == ["permission"]

    proc2, log2 = _start_daemon_process(
        tmp_path, state, root, alerts, calls, tmp_path / "daemon2.log")
    info2 = daemon.read_daemon_info(state)
    assert info2 is not None
    try:
        pid2 = info2["pid"]
        assert pid2 != pid1
        # Original session GET is 200 with the original actionable pending
        # permission (same ids/deadline), not a fresh self-approved session.
        code, meta = _request(
            info2, "GET", f"/v1/sessions/{sid}", token=info2["token"])
        assert code == 200, meta
        assert meta["state"] == "waiting_permission"
        assert meta["pending_permission_ids"] == [before["request_id"]]
        recovered = meta["pending_permissions"][0]
        assert recovered["request_id"] == before["request_id"]
        assert recovered["session_id"] == sid
        assert recovered["created_at"] == before["created_at"]
        assert recovered["deadline"] == before["deadline"]
        # No self-approval, no replay, and exactly one alert total.
        assert alerts.read_text(encoding="utf-8").splitlines() == [
            "permission"]
        assert calls.read_text(encoding="utf-8") == calls_before
        code, meta_again = _request(
            info2, "GET", f"/v1/sessions/{sid}", token=info2["token"])
        assert code == 200 and meta_again["state"] == "waiting_permission"
        # Explicit authorization resolves the recovered prompt once.
        code, decided = _request(
            info2, "POST", f"/v1/sessions/{sid}/permission",
            {"request_id": before["request_id"], "decision": "allow_once"},
            token=info2["token"])
        assert code == 200 and decided["ok"] is True, decided
        code, duplicate = _request(
            info2, "POST", f"/v1/sessions/{sid}/permission",
            {"request_id": before["request_id"], "decision": "allow_once"},
            token=info2["token"])
        assert code == 409 and duplicate["ok"] is False
        # Even explicit approval never auto-replays the parked task.
        assert calls.read_text(encoding="utf-8") == calls_before
        _stop_daemon_process(proc2, log2, info2)
    finally:
        if proc2.poll() is None:
            proc2.kill()
