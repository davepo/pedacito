"""WP-E: canonical pending permission and review state on the daemon.

Locks the separation between permission identities and review identities,
derivation of actionable pending reviews from both the live review queue and
durable staged records, and the stable counts/ids published to clients.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import control_ui, daemon, review  # noqa: E402
from pedacito.steering import ControlPlane  # noqa: E402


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


def _fd(rel: str, before: str, after: str) -> review.FileDiff:
    rows, added, removed, hunks = review.build_diff(before, after)
    return review.FileDiff(
        rel, rows, added, removed, review._sha(before), after, "edit",
        hunks=hunks, before_text=before)


def _stage(queue, root, rid="a.py"):
    ref: dict = {}

    def writer():
        return review.write_files(root, ref["review"].diffs, None)

    staged = queue.stage(
        task="change file", diffs=[_fd(rid, "x = 1\n", "x = 2\n")],
        writer=writer)
    ref["review"] = staged
    return staged


def test_live_review_is_pending_review_and_approval_state(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    queue = review.ReviewQueue("ses_pending_live", root=root, durable=True)
    try:
        staged = _stage(queue, root)
        state = control_ui.snapshot(
            ControlPlane(root_task_id="root"),
            review_queue=queue, root=root)
        assert state["pending_review_count"] == 1
        assert state["pending_review_ids"] == [staged.review_id]
        assert state["review_ids"] == [staged.review_id]
        assert state["pending_reviews"][0]["id"] == staged.review_id
        assert state["pending_reviews"][0]["review_id"] == staged.review_id
        assert state["pending_reviews"][0]["status"] == "pending"
        assert state["pending_permission_count"] == 0
        assert state["pending_permission_ids"] == []
        assert state["pending_permissions"] == []
        # Legacy clients still see a pending approval for the staged review.
        assert any(
            isinstance(a, dict) and a.get("kind") == "review"
            and a.get("review_id") == staged.review_id
            for a in state["pending_approvals"])
        # The review count matches the identity list at all times.
        assert state["pending_review_count"] == len(
            state["pending_review_ids"])
    finally:
        queue.close()


def test_permissions_and_reviews_have_independent_counts_and_ids(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    queue = review.ReviewQueue("ses_pending_split", root=root, durable=True)
    plane = ControlPlane(root_task_id="root")
    plane.request_approval({"id": "gate-1", "action": "write a.py"})
    try:
        staged = _stage(queue, root)
        permissions = [
            {"request_id": "perm-1", "category": "shell",
             "action_summary": "run tests"},
            {"request_id": "perm-2", "category": "external_write",
             "action_summary": "write outside root"},
        ]
        state = control_ui.snapshot(
            plane, review_queue=queue, root=root, permissions=permissions)
        assert state["pending_permission_count"] == 3
        assert set(state["pending_permission_ids"]) == {
            "gate-1", "perm-1", "perm-2"}
        assert len(state["pending_permission_ids"]) == 3
        assert state["pending_review_count"] == 1
        assert state["pending_review_ids"] == [staged.review_id]
        assert {p["id"] for p in state["pending_permissions"]} == {
            "gate-1", "perm-1", "perm-2"}
        # No permission identity leaked into the review list or vice versa.
        assert staged.review_id not in state["pending_permission_ids"]
        assert not any(
            rid in {"gate-1", "perm-1", "perm-2"}
            for rid in state["pending_review_ids"])
        # Combined approvals preserve both categories with stable kinds.
        kinds = [a.get("kind") for a in state["pending_approvals"]
                 if isinstance(a, dict)]
        assert kinds.count("permission") == 3
        assert kinds.count("review") == 1
    finally:
        queue.close()


def test_snapshot_permission_broker_is_authoritative(tmp_path):
    from pedacito import security

    root = tmp_path / "proj"
    root.mkdir()
    broker = security.SessionPermissionBroker(
        "ses_pending_broker", approval_policy="ask",
        interactive=True, timeout_s=5.0, root=root)
    queue = review.ReviewQueue("ses_pending_broker", root=root, durable=True)
    try:
        # Use the broker's own slots through a real request in a thread.
        import threading
        import time
        worker = threading.Thread(target=lambda: broker.request({
            "category": "shell", "detail": "echo hi", "key": "echo hi"}),
            daemon=True)
        worker.start()
        deadline = time.time() + 3
        while time.time() < deadline and not broker.pending():
            time.sleep(0.01)
        state = control_ui.snapshot(
            ControlPlane(root_task_id="root"),
            review_queue=queue, root=root, permission_broker=broker)
        pending = broker.pending()
        assert pending
        rid = pending[0]["request_id"]
        assert state["pending_permission_count"] == 1
        assert state["pending_permission_ids"] == [rid]
        assert state["pending_reviews"] == []
        assert state["pending_review_count"] == 0
        broker.decide("ses_pending_broker", rid, "deny")
        worker.join(timeout=2)
        state2 = control_ui.snapshot(
            ControlPlane(root_task_id="root"),
            review_queue=queue, root=root, permission_broker=broker)
        assert state2["pending_permission_count"] == 0
        assert state2["pending_permissions"] == []
    finally:
        queue.close()


def test_daemon_durable_pending_review_is_actionable_over_control_and_review(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    srv = daemon.DaemonServer(state_dir=tmp_path / "state")
    info = srv.start()
    try:
        code, created = _request(
            info, "POST", "/v1/sessions", {"root": str(root)},
            token=info["token"])
        assert code == 201, created
        sid = created["session_id"]
        ws = srv.get_session(sid)

        # Simulate a durable pending record that is not in the live queue
        # (e.g. the process restarted with the same session identity).
        q = ws.ctx.review_queue
        staged = q.stage(task="durable change",
                         diffs=[_fd("a.py", "x = 1\n", "x = 2\n")],
                         writer=lambda: (True, "ok"))
        rid = staged.review_id
        with q._lock:
            q._reviews.pop(rid, None)
        assert q.pending_reviews() == []

        code, snap = _request(
            info, "GET", f"/v1/sessions/{sid}/control", token=info["token"])
        assert code == 200
        state = snap["control"]
        assert state["pending_review_count"] == 1
        assert state["pending_review_ids"] == [rid]
        assert state["pending_approvals"]

        # The durable pending review is still actionable through the stock
        # daemon review endpoint, which re-attaches it with a host writer.
        code, applied = _request(
            info, "POST", f"/v1/sessions/{sid}/review",
            {"review_id": rid, "action": "apply"}, token=info["token"])
        assert code == 200 and applied["ok"] is True, applied
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 2\n"
        code, snap2 = _request(
            info, "GET", f"/v1/sessions/{sid}/control", token=info["token"])
        assert snap2["control"]["pending_review_count"] == 0
        assert snap2["control"]["pending_approvals"] == []
    finally:
        srv.stop()


def test_prompt_mode_resolution_keeps_three_modes_distinct():
    assert daemon.resolve_prompt_mode({}) == (False, False, "dry_run")
    assert daemon.resolve_prompt_mode({"apply": True}) == (
        True, False, "apply")
    assert daemon.resolve_prompt_mode({"review": True}) == (
        False, True, "review")
    assert daemon.resolve_prompt_mode({"mode": "review"}) == (
        False, True, "review")
    assert daemon.resolve_prompt_mode({"mode": "dry-run",
                                       "apply": True}) == (
        False, False, "dry_run")
    # A review request never silently equals a direct apply.
    assert daemon.resolve_prompt_mode({"apply": True, "review": True}) == (
        False, True, "review")
