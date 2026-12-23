"""WP08 (P1): daemon identity and real hunk revision semantics (R09).

Covers authenticated daemon session resolution by explicit identity or an
unambiguous workspace match, authoritative snapshots with staged diffs and
genuine revision targets, review/hunk preimage + base-revision validation,
staging a real replacement only after validation, and the explicit local
attachment path. Also locks the ``prune --keep-events`` parser flag for WP13.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import control_ui, daemon, review  # noqa: E402
from pedacito.cli.cmd_ops import _cmd_agents  # noqa: E402
from pedacito.cli.parser import build_parser  # noqa: E402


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


@pytest.fixture
def server(tmp_path):
    srv = daemon.DaemonServer(state_dir=tmp_path / "state")
    info = srv.start()
    yield srv, info
    srv.stop()


def _create(info, root: Path, **extra):
    code, body = _request(info, "POST", "/v1/sessions",
                          {"root": str(root), **extra},
                          token=info["token"])
    assert code == 201, body
    return body


def _fd(rel: str, before: str, after: str) -> review.FileDiff:
    rows, added, removed, hunks = review.build_diff(before, after)
    return review.FileDiff(
        rel, rows, added, removed, review._sha(before), after, "edit",
        hunks=hunks, before_text=before)


def _stage(ws, root: Path, before="x = 1\n", after="x = 2\n"):
    ref: dict = {}

    def writer():
        return review.write_files(root, ref["review"].diffs, None)

    staged = ws.ctx.review_queue.stage(
        task="change x", diffs=[_fd("a.py", before, after)], writer=writer)
    ref["review"] = staged
    return staged


# --------------------------------------------------------------------------- #
# 1. Session identity: explicit id, unambiguous workspace, deliberate local
# --------------------------------------------------------------------------- #

def test_resolve_session_by_explicit_id_and_unambiguous_workspace(server, tmp_path):
    srv, info = server
    root_a = tmp_path / "AA"
    root_b = tmp_path / "BB"
    root_a.mkdir()
    root_b.mkdir()
    a = _create(info, root_a)
    b = _create(info, root_b)

    # Unauthenticated resolution is refused before any lookup.
    code, _ = _request(info, "POST", "/v1/sessions/resolve",
                       {"session_id": a["session_id"]})
    assert code == 401

    code, body = _request(info, "POST", "/v1/sessions/resolve",
                          {"session_id": a["session_id"]},
                          token=info["token"])
    assert code == 200 and body["session_id"] == a["session_id"]
    assert body["version"] and body["control"]["version"] == body["version"]

    code, body = _request(info, "POST", "/v1/sessions/resolve",
                          {"root": str(root_b), "client_id": "cli"},
                          token=info["token"])
    assert code == 200 and body["session_id"] == b["session_id"]
    assert body["mode"] == "daemon" and body["attached"] is True
    assert "cli" in body["attached_clients"]

    # GET query form is accepted too.
    code, body = _request(info, "GET",
                          f"/v1/sessions/resolve?root={root_a}",
                          token=info["token"])
    assert code == 200 and body["session_id"] == a["session_id"]

    # Explicit id + a different workspace is a conflict, not a silent attach.
    code, body = _request(info, "POST", "/v1/sessions/resolve",
                          {"session_id": a["session_id"], "root": str(root_b)},
                          token=info["token"])
    assert code == 409 and body["ok"] is False
    assert "different workspace" in body["error"]

    # Explicit id through create-or-attach validates the same workspace.
    code, body = _request(info, "POST", "/v1/sessions",
                          {"session_id": a["session_id"], "root": str(root_b)},
                          token=info["token"])
    assert code == 409

    # No match at all is 404.
    missing = tmp_path / "missing"
    missing.mkdir()
    code, body = _request(info, "POST", "/v1/sessions/resolve",
                          {"root": str(missing)}, token=info["token"])
    assert code == 404 and body["ok"] is False


def test_same_root_ambiguity_is_refused_not_guessed(server, tmp_path):
    srv, info = server
    root = tmp_path / "same"
    root.mkdir()
    first = _create(info, root)
    second = _create(info, root, client_id="second")
    code, body = _request(info, "POST", "/v1/sessions/resolve",
                          {"root": str(root)}, token=info["token"])
    assert code == 409
    assert "ambiguous" in body["error"].lower()
    ids = {s["session_id"] for s in body.get("sessions", [])}
    assert ids == {first["session_id"], second["session_id"]}
    # Explicit identity still resolves unambiguously.
    code, body = _request(info, "POST", "/v1/sessions/resolve",
                          {"session_id": second["session_id"]},
                          token=info["token"])
    assert code == 200 and body["session_id"] == second["session_id"]

    # Create-or-attach with attach=true refuses rather than creating a third.
    code, body = _request(info, "POST", "/v1/sessions",
                          {"root": str(root), "attach": True},
                          token=info["token"])
    assert code == 409
    code, listing = _request(info, "GET", "/v1/sessions", token=info["token"])
    assert len(listing["sessions"]) == 2


def test_workspace_attach_cli_and_explicit_local_path(tmp_path, monkeypatch,
                                                      capsys):
    root = tmp_path / "cli-root"
    root.mkdir()
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    try:
        created = _create(info, root)
        monkeypatch.setattr(daemon, "read_daemon_info",
                            lambda state_dir=None: info)
        code = _cmd_agents(SimpleNamespace(
            action="attach", session_id="", root=str(root), json=True,
            state_dir=None, channels=""))
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["session_id"] == created["session_id"]
        assert payload["resolved"] is True
        assert payload["mode"] == "daemon"
        # Explicit local-session path is deliberate, never an accidental
        # daemon/locals mix.
        code, body = control_ui.resolve_attachment(local=True)
        assert code == 200 and body["mode"] == "local" and body["local"] is True
        code, body = _request(info, "POST", "/v1/sessions/resolve",
                              {"session_id": "local"}, token=info["token"])
        assert code == 400 and "local" in body["error"].lower()
    finally:
        srv.stop()


def test_offline_attach_does_not_pretend_to_be_local(tmp_path, monkeypatch,
                                                     capsys):
    monkeypatch.setattr(daemon, "read_daemon_info", lambda *a, **k: None)
    code = _cmd_agents(SimpleNamespace(
        action="attach", session_id="", root=str(tmp_path), json=False,
        state_dir=None, channels=""))
    assert code == 1
    err = capsys.readouterr().err
    assert "daemon not running" in err
    assert "session   " not in err


# --------------------------------------------------------------------------- #
# 2. Authoritative snapshot, staged diff and genuine revision targets
# --------------------------------------------------------------------------- #

def test_snapshot_exposes_version_staged_diff_and_real_targets(server, tmp_path):
    srv, info = server
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    created = _create(info, root)
    ws = srv.get_session(created["session_id"])
    staged = _stage(ws, root)

    code, diff_body = _request(
        info, "GET", f"/v1/sessions/{created['session_id']}/diff",
        token=info["token"])
    assert code == 200
    assert diff_body["version"]
    assert "x = 2" in diff_body["diff"]
    assert diff_body["staged_diff"]["reviews"]
    assert diff_body["revision_targets"]

    code, snap = _request(
        info, "GET", f"/v1/sessions/{created['session_id']}/control",
        token=info["token"])
    assert code == 200
    assert snap["version"] == snap["control"]["version"]
    state = snap["control"]
    assert state["staged_diff"]["files"]
    assert state["staged_diff"]["diff"]
    targets = state["revision_targets"]
    assert len(targets) == 1
    target = targets[0]
    assert target["review_id"] == staged.review_id
    assert target["file"] == "a.py"
    assert target["base_revision"] == 0
    assert target["original"] and target["revised"]
    # The genuine hunk id is discoverable from hunks too.
    assert target["hunk_id"] in state["hunks"]
    assert state["hunks"][target["hunk_id"]] == []


# --------------------------------------------------------------------------- #
# 3. Real hunk revision semantics: validation and staging
# --------------------------------------------------------------------------- #

def test_revise_hunk_rejects_nonexistent_and_invalid_targets(server, tmp_path):
    srv, info = server
    root = tmp_path / "proj"
    root.mkdir()
    target_file = root / "a.py"
    target_file.write_text("x = 1\n", encoding="utf-8")
    created = _create(info, root)
    sid = created["session_id"]
    ws = srv.get_session(sid)
    staged = _stage(ws, root)
    _, snap = _request(info, "GET", f"/v1/sessions/{sid}/control",
                       token=info["token"])
    state = snap["control"]
    target = state["revision_targets"][0]

    def submit(payload, **extra):
        body = {"kind": "revise_hunk", "payload": payload, **extra}
        return _request(info, "POST", f"/v1/sessions/{sid}/control", body,
                        token=info["token"])

    # Nonexistent hunk id.
    code, body = submit({
        "hunk_id": "nope_missing_hunk", "base_revision": 0,
        "revised": "x = 3", "file": "a.py", "original": "x = 1\n"})
    assert code == 409 and body["status"] == "rejected"
    assert "unknown hunk" in body["detail"]
    # Empty file and empty original are refused.
    code, body = submit({
        "hunk_id": target["hunk_id"], "base_revision": 0,
        "revised": "x = 3", "file": "", "original": target["original"]})
    assert code == 409 and "file" in body["detail"].lower()
    code, body = submit({
        "hunk_id": target["hunk_id"], "base_revision": 0,
        "revised": "x = 3", "file": "a.py", "original": ""})
    assert code == 409 and "preimage" in body["detail"].lower()
    # Wrong preimage is refused.
    code, body = submit({
        "hunk_id": target["hunk_id"], "base_revision": 0,
        "revised": "x = 3", "file": "a.py", "original": "wrong = 9\n"})
    assert code == 409 and "preimage" in body["detail"].lower()
    # Wrong cross-review identity is refused.
    code, body = submit({
        "hunk_id": target["hunk_id"], "base_revision": 0,
        "revised": "x = 3", "file": "a.py", "original": target["original"],
        "review_id": "rev_other_1"})
    assert code == 409
    # Nothing was staged or recorded by any rejection.
    assert staged.revision == 1
    assert target_file.read_text(encoding="utf-8") == "x = 1\n"
    _, after = _request(info, "GET", f"/v1/sessions/{sid}/control",
                        token=info["token"])
    assert after["control"]["hunks"][target["hunk_id"]] == []


def test_revise_hunk_changed_disk_is_refused(server, tmp_path):
    srv, info = server
    root = tmp_path / "proj"
    root.mkdir()
    target_file = root / "a.py"
    target_file.write_text("x = 1\n", encoding="utf-8")
    created = _create(info, root)
    sid = created["session_id"]
    ws = srv.get_session(sid)
    _stage(ws, root)
    _, snap = _request(info, "GET", f"/v1/sessions/{sid}/control",
                       token=info["token"])
    target = snap["control"]["revision_targets"][0]
    target_file.write_text("changed outside\n", encoding="utf-8")
    code, body = _request(
        info, "POST", f"/v1/sessions/{sid}/control",
        {"kind": "revise_hunk", "command_id": "r-changed",
         "payload": {"hunk_id": target["hunk_id"], "base_revision": 0,
                     "revised": "x = 3", "file": "a.py",
                     "original": target["original"]}},
        token=info["token"])
    assert code == 409 and body["status"] == "rejected"
    assert "changed on disk" in body["detail"]
    assert target_file.read_text(encoding="utf-8") == "changed outside\n"


def test_revise_hunk_stages_real_replacement_awaiting_acceptance(
        server, tmp_path):
    srv, info = server
    root = tmp_path / "proj"
    root.mkdir()
    target_file = root / "a.py"
    target_file.write_text("x = 1\n", encoding="utf-8")
    created = _create(info, root)
    sid = created["session_id"]
    ws = srv.get_session(sid)
    staged = _stage(ws, root)
    _, snap = _request(info, "GET", f"/v1/sessions/{sid}/control",
                       token=info["token"])
    state = snap["control"]
    target = state["revision_targets"][0]

    cmd = control_ui.command(
        state, "revise-hunk", f"{target['hunk_id']} 0 x = 3")
    assert cmd["payload"]["review_id"] == staged.review_id
    assert cmd["payload"]["file"] == "a.py"
    assert cmd["payload"]["original"]
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/control", cmd,
                          token=info["token"])
    assert code == 200 and body["status"] == "applied", body
    assert body["version"]
    # The replacement is staged in the pending review -- disk is untouched
    # until explicit acceptance.
    latest = ws.ctx.review_queue.get(staged.review_id)
    assert latest is not None and latest.outcome == ""
    assert latest.diffs[0].after_text == "x = 3\n"
    assert target_file.read_text(encoding="utf-8") == "x = 1\n"

    _, snap2 = _request(info, "GET", f"/v1/sessions/{sid}/control",
                        token=info["token"])
    state2 = snap2["control"]
    assert "x = 3" in state2["staged_diff"]["diff"]
    target2 = state2["revision_targets"][0]
    assert target2["hunk_id"] == target["hunk_id"]
    assert target2["base_revision"] == 1
    assert target2["revised"] == "x = 3"
    history = state2["hunks"][target["hunk_id"]]
    assert len(history) == 1 and history[0]["revised"] == "x = 3"
    assert history[0]["review_id"] == staged.review_id

    # Duplicate command id is idempotent (no second staged revision/history).
    code, again = _request(info, "POST", f"/v1/sessions/{sid}/control", cmd,
                           token=info["token"])
    assert code == 200 and again["status"] == "applied"
    assert len(ws.ctx.review_queue.get(staged.review_id).diffs) == 1
    _, snap3 = _request(info, "GET", f"/v1/sessions/{sid}/control",
                        token=info["token"])
    assert len(snap3["control"]["hunks"][target["hunk_id"]]) == 1

    # Stale base revision is rejected, including after a real revision.
    code, stale = _request(
        info, "POST", f"/v1/sessions/{sid}/control",
        {"kind": "revise_hunk", "command_id": "r-stale",
         "payload": {"hunk_id": target["hunk_id"], "base_revision": 0,
                     "revised": "x = 4", "file": "a.py",
                     "original": target["original"]}},
        token=info["token"])
    assert code == 409 and stale["status"] == "rejected"
    assert "stale hunk revision" in stale["detail"]
    assert ws.ctx.review_queue.get(staged.review_id).diffs[0].after_text \
        == "x = 3\n"

    # Stale expected version is superseded before staging anything.
    code, superseded = _request(
        info, "POST", f"/v1/sessions/{sid}/control",
        {"kind": "revise_hunk", "command_id": "r-old-version",
         "expected_version": state["version"],
         "payload": {"hunk_id": target["hunk_id"], "base_revision": 1,
                     "revised": "x = 4", "file": "a.py",
                     "original": target["original"]}},
        token=info["token"])
    assert code == 409 and superseded["status"] == "superseded"
    assert ws.ctx.review_queue.get(staged.review_id).diffs[0].after_text \
        == "x = 3\n"

    # Explicit acceptance writes the revised replacement.
    code, applied = _request(
        info, "POST", f"/v1/sessions/{sid}/review",
        {"review_id": staged.review_id, "action": "apply"},
        token=info["token"])
    assert code == 200 and applied["ok"] is True, applied
    assert target_file.read_text(encoding="utf-8") == "x = 3\n"


def test_revise_hunk_rejection_when_staging_fails(server, tmp_path):
    """Only acknowledge applied after the review queue really staged it."""
    srv, info = server
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    created = _create(info, root)
    sid = created["session_id"]
    ws = srv.get_session(sid)
    _stage(ws, root)
    _, snap = _request(info, "GET", f"/v1/sessions/{sid}/control",
                       token=info["token"])
    target = snap["control"]["revision_targets"][0]
    queue = ws.ctx.review_queue

    def refuse(*_a, **_k):
        return False, "disk refused by store"

    queue.revise = refuse
    code, body = _request(
        info, "POST", f"/v1/sessions/{sid}/control",
        {"kind": "revise_hunk", "command_id": "r-refused",
         "payload": {"hunk_id": target["hunk_id"], "base_revision": 0,
                     "revised": "x = 9", "file": "a.py",
                     "original": target["original"]}},
        token=info["token"])
    assert code == 409 and body["status"] == "rejected"
    assert "disk refused" in body["detail"]
    _, snap2 = _request(info, "GET", f"/v1/sessions/{sid}/control",
                        token=info["token"])
    assert snap2["control"]["hunks"][target["hunk_id"]] == []


# --------------------------------------------------------------------------- #
# 4. WP13 parser hook owned by WP08
# --------------------------------------------------------------------------- #

def test_prune_parser_accepts_keep_events():
    parser = build_parser()
    args = parser.parse_args(["prune", ".", "--keep-events", "3"])
    assert args.keep_events == 3
    args = parser.parse_args(["prune", "--keep-events=0"])
    assert args.keep_events == 0
    args = parser.parse_args(["prune"])
    assert args.keep_events is None


# --------------------------------------------------------------------------- #
# 5. WP-E: stock daemon review routing and canonical pending state
# --------------------------------------------------------------------------- #

def test_stock_runner_propagates_explicit_review_mode(monkeypatch, tmp_path):
    from pedacito import loop, session_ctx
    from pedacito.config import Config

    root = tmp_path / "proj"
    root.mkdir()
    captured: dict = {}

    def fake_run_task(run_root, cfg, client, agent, idx, task, **kwargs):
        captured.update({"root": run_root, "task": task, **kwargs})
        return SimpleNamespace(
            results=[], changed=[], stats={}, reply="staged",
            checkpoint_id="")

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    ctx = session_ctx.SessionContext(
        root=root, cfg=Config(model="offline"), mode="daemon")

    result = daemon.run_task_in_session(
        ctx, "change a.py", False, ["a.py"], review=True)
    assert result["reply"] == "staged"
    assert captured["apply"] is False
    assert captured["review"] is True
    assert captured["pinned"] == ["a.py"]

    # Direct apply stays direct apply (review is not inferred from apply).
    daemon.run_task_in_session(ctx, "change a.py", True)
    assert captured["apply"] is True
    assert captured["review"] is False

    # Dry run keeps both flags false.
    daemon.run_task_in_session(ctx, "preview a.py", False)
    assert captured["apply"] is False
    assert captured["review"] is False


def test_prompt_endpoint_preserves_dry_apply_and_review_modes(tmp_path):
    calls: list[tuple] = []

    def runner(ctx, task, apply_, pinned=None, review=False):
        calls.append((task, apply_, review, list(pinned or [])))
        return {"reply": "done"}

    srv = daemon.DaemonServer(state_dir=tmp_path / "state", runner=runner)
    info = srv.start()
    try:
        root = tmp_path / "proj"
        root.mkdir()
        created = _create(info, root)
        sid = created["session_id"]

        def wait_idle():
            import time
            deadline = time.time() + 5
            while time.time() < deadline:
                session = srv.get_session(sid)
                if session.state == "idle" and not session.workers:
                    return
                time.sleep(0.02)
            raise AssertionError("session did not return to idle")

        for body, expected in (
            ({"task": "preview"}, (False, False)),
            ({"task": "write", "apply": True}, (True, False)),
            ({"task": "stage", "review": True}, (False, True)),
            ({"task": "mode-stage", "mode": "review"}, (False, True)),
            ({"task": "mode-dry", "mode": "dry-run", "apply": True},
             (False, False)),
        ):
            code, reply = _request(info, "POST", f"/v1/sessions/{sid}/prompt",
                                   body, token=info["token"])
            assert code == 202, reply
            assert (reply["apply"], reply["review"]) == expected
            wait_idle()
        assert [(task, apply_, review) for task, apply_, review, _ in calls] == [
            ("preview", False, False),
            ("write", True, False),
            ("stage", False, True),
            ("mode-stage", False, True),
            ("mode-dry", False, False),
        ]

        # A queued review-mode prompt carries its mode through auto-drain.
        code, _ = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                           {"text": "queued review", "mode": "review"},
                           token=info["token"])
        assert code == 200
        code, _ = _request(info, "POST", f"/v1/sessions/{sid}/prompt",
                           {"task": "trigger", "apply": True},
                           token=info["token"])
        assert code == 202
        import time
        deadline = time.time() + 5
        while time.time() < deadline and len(calls) < 7:
            time.sleep(0.02)
        assert ("queued review", False, True) in [
            (task, apply_, review) for task, apply_, review, _ in calls]
    finally:
        srv.stop()


def test_daemon_control_publishes_separate_permission_and_review_state(
        server, tmp_path):
    import threading
    import time

    srv, info = server
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    created = _create(info, root)
    sid = created["session_id"]
    ws = srv.get_session(sid)
    staged = _stage(ws, root)

    code, snap = _request(info, "GET", f"/v1/sessions/{sid}/control",
                          token=info["token"])
    assert code == 200
    state = snap["control"]
    assert state["pending_review_count"] == 1
    assert state["review_count"] == 1
    assert state["pending_review_ids"] == [staged.review_id]
    assert state["review_ids"] == [staged.review_id]
    assert state["pending_reviews"][0]["review_id"] == staged.review_id
    assert state["pending_permission_count"] == 0
    assert state["pending_permission_ids"] == []
    # Top-level response and session metadata carry the same identities.
    assert snap["pending_review_ids"] == [staged.review_id]
    assert snap["pending_permission_count"] == 0
    code, meta = _request(info, "GET", f"/v1/sessions/{sid}",
                          token=info["token"])
    assert code == 200
    assert meta["pending_review_ids"] == [staged.review_id]
    assert meta["pending_review_count"] == 1
    assert meta["pending_permission_count"] == 0
    # The backward-compatible pending approvals list is never empty while a
    # durable/live staged review exists.
    assert state["pending_approvals"]
    assert any(str(a.get("review_id") or a.get("id")) == staged.review_id
               for a in state["pending_approvals"] if isinstance(a, dict))

    broker = ws.ctx.permission_broker
    worker = threading.Thread(target=lambda: broker.request({
        "category": "shell", "detail": "pytest -q", "key": "pytest"}),
        daemon=True)
    worker.start()
    deadline = time.time() + 3
    while time.time() < deadline and not broker.pending():
        time.sleep(0.01)
    pending = broker.pending()
    assert pending
    request_id = pending[0]["request_id"]
    code, snap2 = _request(info, "GET", f"/v1/sessions/{sid}/control",
                           token=info["token"])
    assert code == 200
    state2 = snap2["control"]
    assert state2["pending_permission_count"] == 1
    assert state2["pending_permission_ids"] == [request_id]
    assert state2["pending_permissions"][0]["request_id"] == request_id
    # Review state remains separate from the permission identity.
    assert state2["pending_review_count"] == 1
    assert state2["pending_review_ids"] == [staged.review_id]
    assert {a.get("kind") for a in state2["pending_approvals"]
            if isinstance(a, dict)} == {"permission", "review"}
    broker.decide(sid, request_id, "deny")
    worker.join(timeout=2)

    # Deciding the review clears both the canonical review state and approvals.
    code, applied = _request(
        info, "POST", f"/v1/sessions/{sid}/review",
        {"review_id": staged.review_id, "action": "apply"},
        token=info["token"])
    assert code == 200 and applied["ok"]
    code, snap3 = _request(info, "GET", f"/v1/sessions/{sid}/control",
                           token=info["token"])
    state3 = snap3["control"]
    assert state3["pending_review_count"] == 0
    assert state3["pending_review_ids"] == []
    assert state3["pending_reviews"] == []
    assert state3["pending_approvals"] == []
