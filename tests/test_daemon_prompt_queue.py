"""WP-5403b: daemon busy-session prompt queue layer.

Covers the ``GET/POST /v1/sessions/<id>/queue`` control surface on the
loopback daemon, the ``MAX_QUEUED_PROMPTS`` cap, redacted ``queue_updated``
event emission, and the auto-drain / cancel-pauses-drain state machine."""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import daemon  # noqa: E402


def _request(info, method, path, body=None, *, token=None, timeout=4.0):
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
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    yield srv, info, state
    srv.stop()


def _make_session(info, srv, root, *, runner=None):
    if runner is not None:
        srv._runner = runner
    code, created = _request(
        info, "POST", "/v1/sessions", {"root": str(root)},
        token=info["token"])
    assert code == 201, created
    return created["session_id"]


def _wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_queue_crud_and_max_cap(server, tmp_path):
    srv, info, _state = server
    root = tmp_path / "q"
    root.mkdir()
    token = info["token"]
    sid = _make_session(info, srv, root)

    # Empty queue initially.
    code, body = _request(info, "GET", f"/v1/sessions/{sid}/queue",
                          token=token)
    assert code == 200 and body["ok"] is True
    assert body["session_id"] == sid
    assert body["queue"] == []

    # Enqueue (default action) with mode + pinned.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"text": "first task", "mode": "ask",
                           "pinned": ["a.py"]}, token=token)
    assert code == 200 and body["ok"] is True
    item = body["item"]
    assert item["item_id"].startswith("q_")
    assert item["text"] == "first task"
    assert item["mode"] == "ask"
    assert item["pinned"] == ["a.py"]
    assert "created_at" in item
    assert len(body["queue"]) == 1

    # Empty text is refused, not silently enqueued.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"text": "   "}, token=token)
    assert code == 400

    # Edit the queued item in place.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"action": "edit", "item_id": item["item_id"],
                           "text": "edited task"}, token=token)
    assert code == 200 and body["item"]["text"] == "edited task"
    assert body["queue"][0]["text"] == "edited task"

    # Edit of an unknown id -> 404.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"action": "edit", "item_id": "q_nope_1",
                           "text": "x"}, token=token)
    assert code == 404

    # Cancel the queued item.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"action": "cancel", "item_id": item["item_id"]},
                          token=token)
    assert code == 200 and body["queue"] == []

    # Cancel of an unknown id -> 404.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"action": "cancel", "item_id": "q_nope_2"},
                          token=token)
    assert code == 404

    # Clear empties and reports the removed count.
    for i in range(3):
        code, _ = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                           {"text": f"t{i}"}, token=token)
        assert code == 200
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"action": "clear"}, token=token)
    assert code == 200 and body["removed"] == 3 and body["queue"] == []

    # Unknown action is refused.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"action": "explode"}, token=token)
    assert code == 400

    # Max-cap enforcement: 20 fit, the 21st is refused with 429.
    for i in range(daemon.MAX_QUEUED_PROMPTS):
        code, _ = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                           {"text": f"cap-{i}"}, token=token)
        assert code == 200
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                          {"text": "overflow"}, token=token)
    assert code == 429
    code, body = _request(info, "GET", f"/v1/sessions/{sid}/queue",
                          token=token)
    assert len(body["queue"]) == daemon.MAX_QUEUED_PROMPTS

    # The supervision metadata exposes the queue length.
    assert srv.get_session(sid).metadata()["queue_len"] \
        == daemon.MAX_QUEUED_PROMPTS


def test_requires_bearer_token_for_queue_routes(server, tmp_path):
    srv, info, _state = server
    root = tmp_path / "auth"
    root.mkdir()
    sid = _make_session(info, srv, root)

    # The bearer token gate is centralized in `_handle` before any routing, so
    # a missing or wrong token answers 401 for every queue method.
    status, payload = _request(info, "GET", f"/v1/sessions/{sid}/queue")
    assert status == 401 and payload["error"] == "unauthorized"
    status, payload = _request(info, "GET", f"/v1/sessions/{sid}/queue",
                               token="wrong-token")
    assert status == 401

    # Unknown session still 404s for an authorized client.
    status, payload = _request(info, "GET", "/v1/sessions/ses_nope/queue",
                               token=info["token"])
    assert status == 404


def test_queue_updated_event_redacts_prompt_text(server, tmp_path):
    srv, info, _state = server
    root = tmp_path / "redact"
    root.mkdir()
    sid = _make_session(info, srv, root)
    secret = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz123456789"
    code, body = _request(
        info, "POST", f"/v1/sessions/{sid}/queue",
        {"text": f"please use token {secret} for the deploy"}, token=info["token"])
    assert code == 200

    ws = srv.get_session(sid)
    events, _ = ws.ctx.event_bus.replay(0)
    kinds = [e.kind for e in events]
    assert "queue_updated" in kinds
    queued = next(e for e in events if e.kind == "queue_updated")
    serialized = json.dumps(queued.to_dict())
    # The secret never leaves the daemon in the event stream.
    assert secret not in serialized
    assert "REDACTED" in serialized


def test_auto_drain_fires_next_queued_prompt(server, tmp_path):
    srv, info, _state = server
    root = tmp_path / "drain"
    root.mkdir()
    tasks: list[str] = []

    def runner(ctx, task, apply_):
        tasks.append(task)
        return {"reply": "done"}

    sid = _make_session(info, srv, root, runner=runner)

    code, _ = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                       {"text": "queued task"}, token=info["token"])
    assert code == 200

    code, body = _request(info, "POST", f"/v1/sessions/{sid}/prompt",
                          {"task": "first task"}, token=info["token"])
    assert code == 202

    drained = _wait_until(
        lambda: "queued task" in tasks
        and srv.get_session(sid).state == "idle")
    assert drained, tasks
    assert tasks == ["first task", "queued task"]
    assert srv.get_session(sid).state == "idle"

    # The queue is empty once auto-drained.
    code, body = _request(info, "GET", f"/v1/sessions/{sid}/queue",
                          token=info["token"])
    assert code == 200 and body["queue"] == []


@pytest.mark.parametrize("change", ["edit", "release", "remove", "enqueue"])
def test_idle_draft_changes_do_not_join_finished_turn(server, tmp_path, monkeypatch, change):
    srv, info, _ = server
    tasks = []

    def runner(ctx, task, apply_):
        tasks.append(task)
        return {"reply": "done"}

    sid = _make_session(info, srv, tmp_path, runner=runner)
    ws = srv.get_session(sid)
    if change != "enqueue":
        first = ws.enqueue_prompt("first")
        first.held = change in ("release", "remove")
        ws.enqueue_prompt("second")
    persist = srv._persist_durable_session
    settling = threading.Event()
    release = threading.Event()

    def pause(session, *args, **kwargs):
        if tasks and session is ws and ws.state == "idle":
            settling.set()
            release.wait(10)
        return persist(session, *args, **kwargs)

    monkeypatch.setattr(srv, "_persist_durable_session", pause)
    try:
        code, _ = _request(info, "POST", f"/v1/sessions/{sid}/prompt",
                           {"task": "run"}, token=info["token"])
        assert code == 202 and settling.wait(5)
        worker, = ws.workers
        if change == "enqueue":
            ws.enqueue_prompt("draft")
        elif change == "remove":
            assert ws.cancel_queued_prompt(first.item_id)
        else:
            assert ws.edit_queued_prompt(first.item_id, "draft")
    finally:
        release.set()
    worker.join(5)
    assert not worker.is_alive() and tasks == ["run"]
    assert ws.prompt_queue[0].text == ("second" if change == "remove" else "draft")


def test_cancel_pauses_auto_drain_and_keeps_queue(server, tmp_path):
    srv, info, _state = server
    root = tmp_path / "cancel"
    root.mkdir()
    tasks: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, task, apply_):
        tasks.append(task)
        if task == "first task":
            started.set()
            release.wait(5)
        return {"reply": "done"}

    sid = _make_session(info, srv, root, runner=runner)

    code, _ = _request(info, "POST", f"/v1/sessions/{sid}/queue",
                       {"text": "queued task"}, token=info["token"])
    assert code == 200

    code, _ = _request(info, "POST", f"/v1/sessions/{sid}/prompt",
                       {"task": "first task"}, token=info["token"])
    assert code == 202
    assert started.wait(3)

    # User Stop cancels the active run.
    code, body = _request(info, "POST", f"/v1/sessions/{sid}/cancel",
                          {}, token=info["token"])
    assert code == 200 and body["cancelled"] is True

    # Release the blocked runner so the worker settles.
    release.set()

    # Give any (incorrect) auto-drain a chance to fire before asserting.
    settled = _wait_until(lambda: "queued task" in tasks, timeout=2.0)
    assert not settled, "cancel must not auto-drain the queued prompt"
    assert tasks == ["first task"]

    # The queued prompt stays intact for the user to edit/resume/clear.
    code, body = _request(info, "GET", f"/v1/sessions/{sid}/queue",
                          token=info["token"])
    assert code == 200
    assert len(body["queue"]) == 1
    assert body["queue"][0]["text"] == "queued task"
