"""Regression tests for durable queued drafts across daemon restart.

Covers the R15 disappearing-draft defect: queued prompts/drafts persisted in
``daemon_sessions.json`` must survive clean restarts and abrupt stops without
auto-dispatching, must preserve exact queue identity/order/metadata, must
never resurrect cancelled/cleared/drained items, and must scrub secrets before
writing to disk.
"""
from __future__ import annotations

import json
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import daemon, daemon_sessions  # noqa: E402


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


def test_queued_draft_survives_daemon_restart_without_dispatch(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    calls: list[str] = []

    def runner(_ctx, task, _apply):
        calls.append(str(task))
        return {"reply": "ok", "changed_files": []}

    srv1 = daemon.DaemonServer(state_dir=state, runner=runner)
    info1 = srv1.start()
    tok1 = info1["token"]
    try:
        code, created = _request(
            info1, "POST", "/v1/sessions", {"root": root.as_posix()},
            token=tok1)
        assert code == 201, created
        sid = created["session_id"]

        # Enqueue two drafts, reorder them, cancel a third.
        code, e1 = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "enqueue",
             "text": "abandoned draft: finish the export helper",
             "mode": "ask", "pinned": ["greet.py"]},
            token=tok1)
        assert code == 200, e1
        draft_id = e1["item"]["item_id"]
        draft_created_at = e1["item"]["created_at"]

        code, e2 = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "enqueue", "text": "second queued draft",
             "mode": "task"},
            token=tok1)
        assert code == 200, e2
        second_id = e2["item"]["item_id"]

        code, e3 = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "enqueue", "text": "to be cancelled"},
            token=tok1)
        assert code == 200, e3
        cancel_id = e3["item"]["item_id"]

        code, _ = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "cancel", "item_id": cancel_id}, token=tok1)
        assert code == 200

        code, _ = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "reorder", "item_id": second_id, "to_index": 0},
            token=tok1)
        assert code == 200

        # On-disk snapshot reflects exact queue immediately (before stop).
        doc_before = daemon_sessions.DaemonSessionStore(state).load_document()
        persisted_q = doc_before["sessions"][sid]["prompt_queue"]
        assert [i["item_id"] for i in persisted_q] == [second_id, draft_id]
        assert cancel_id not in [i["item_id"] for i in persisted_q]
    finally:
        srv1.stop()

    assert calls == []

    # First restart: both surviving drafts return in order, zero dispatches.
    srv2 = daemon.DaemonServer(state_dir=state, runner=runner)
    info2 = srv2.start()
    tok2 = info2["token"]
    try:
        code, q_after = _request(
            info2, "GET", f"/v1/sessions/{sid}/queue", token=tok2)
        assert code == 200, q_after
        assert [i["item_id"] for i in q_after["queue"]] == [
            second_id, draft_id]
        restored_draft = q_after["queue"][1]
        assert restored_draft["text"] == (
            "abandoned draft: finish the export helper")
        assert restored_draft["mode"] == "ask"
        assert restored_draft["pinned"] == ["greet.py"]
        assert restored_draft["held"] is False
        assert restored_draft["created_at"] == draft_created_at

        code, meta = _request(
            info2, "GET", f"/v1/sessions/{sid}", token=tok2)
        assert code == 200
        assert meta["queue_len"] == 2
        assert meta["state"] == "idle"
        assert calls == []

        # Edit and cancel using original ids after restart.
        code, edited = _request(
            info2, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "edit", "item_id": draft_id,
             "text": "updated draft after restart"},
            token=tok2)
        assert code == 200, edited
        code, cancelled = _request(
            info2, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "cancel", "item_id": second_id},
            token=tok2)
        assert code == 200, cancelled
    finally:
        srv2.stop()

    # Second restart: edited draft survives and cancelled item stays gone.
    srv3 = daemon.DaemonServer(state_dir=state, runner=runner)
    info3 = srv3.start()
    tok3 = info3["token"]
    try:
        code, q_third = _request(
            info3, "GET", f"/v1/sessions/{sid}/queue", token=tok3)
        assert code == 200, q_third
        assert len(q_third["queue"]) == 1
        assert q_third["queue"][0]["item_id"] == draft_id
        assert q_third["queue"][0]["text"] == "updated draft after restart"
        assert calls == []
    finally:
        srv3.stop()


def test_control_queue_next_draft_survives_restart_without_dispatch(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    calls: list[str] = []

    def runner(_ctx, task, _apply):
        calls.append(str(task))
        return {"reply": "ok"}

    srv1 = daemon.DaemonServer(state_dir=state, runner=runner)
    info1 = srv1.start()
    try:
        code, created = _request(
            info1, "POST", "/v1/sessions", {"root": root.as_posix()},
            token=info1["token"])
        assert code == 201
        sid = created["session_id"]

        code, ctrl = _request(
            info1, "POST", f"/v1/sessions/{sid}/control",
            {"kind": "queue_next", "command_id": "cmd_q_persist_1",
             "payload": {"text": "control queued draft", "mode": "ask"}},
            token=info1["token"])
        assert code == 200, ctrl
        item_id = ctrl["item"]["item_id"]
    finally:
        srv1.stop()

    srv2 = daemon.DaemonServer(state_dir=state, runner=runner)
    info2 = srv2.start()
    try:
        code, q = _request(
            info2, "GET", f"/v1/sessions/{sid}/queue", token=info2["token"])
        assert code == 200
        assert len(q["queue"]) == 1
        assert q["queue"][0]["item_id"] == item_id
        assert q["queue"][0]["text"] == "control queued draft"
        assert calls == []
    finally:
        srv2.stop()


def test_persisted_prompt_queue_redacts_secrets_and_survives_abrupt_crash(
        tmp_path):
    state = tmp_path / "state"
    crash_state = tmp_path / "crash_state"
    root = tmp_path / "proj"
    root.mkdir()
    secret = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz123456789"

    srv1 = daemon.DaemonServer(state_dir=state)
    info1 = srv1.start()
    try:
        code, created = _request(
            info1, "POST", "/v1/sessions", {"root": root.as_posix()},
            token=info1["token"])
        assert code == 201
        sid = created["session_id"]

        code, enq = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "enqueue",
             "text": f"deploy using token {secret} later"},
            token=info1["token"])
        assert code == 200, enq
        item_id = enq["item"]["item_id"]

        # Snapshot state dir BEFORE stop() to simulate SIGKILL / power loss.
        raw_disk = daemon_sessions.sessions_path(state).read_text(
            encoding="utf-8")
        assert secret not in raw_disk
        assert item_id in raw_disk
        shutil.copytree(state, crash_state)
        (crash_state / daemon.DISCOVERY_FILENAME).unlink(missing_ok=True)
    finally:
        srv1.stop()

    srv2 = daemon.DaemonServer(state_dir=crash_state)
    info2 = srv2.start()
    try:
        code, q = _request(
            info2, "GET", f"/v1/sessions/{sid}/queue", token=info2["token"])
        assert code == 200
        assert len(q["queue"]) == 1
        assert q["queue"][0]["item_id"] == item_id
        assert secret not in q["queue"][0]["text"]
        assert "deploy using token" in q["queue"][0]["text"]
    finally:
        srv2.stop()


def test_cleared_and_drained_items_do_not_resurrect_across_restart(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()
    calls: list[str] = []

    def runner(_ctx, task, _apply):
        calls.append(str(task))
        return {"reply": "done"}

    srv1 = daemon.DaemonServer(state_dir=state, runner=runner)
    info1 = srv1.start()
    tok1 = info1["token"]
    try:
        code, created = _request(
            info1, "POST", "/v1/sessions", {"root": root.as_posix()},
            token=tok1)
        assert code == 201
        sid = created["session_id"]

        code, _ = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "enqueue", "text": "drained follow-up"}, token=tok1)
        assert code == 200
        code, _ = _request(
            info1, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "initial prompt"}, token=tok1)
        assert code == 202
        assert _wait_until(
            lambda: calls == ["initial prompt", "drained follow-up"]
            and srv1.get_session(sid).state == "idle")

        # Enqueue another item then explicitly clear it.
        code, _ = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "enqueue", "text": "cleared draft"}, token=tok1)
        assert code == 200
        code, clr = _request(
            info1, "POST", f"/v1/sessions/{sid}/queue",
            {"action": "clear"}, token=tok1)
        assert code == 200 and clr["removed"] == 1
    finally:
        srv1.stop()

    srv2 = daemon.DaemonServer(state_dir=state, runner=runner)
    info2 = srv2.start()
    try:
        code, q = _request(
            info2, "GET", f"/v1/sessions/{sid}/queue", token=info2["token"])
        assert code == 200
        assert q["queue"] == []
        # Neither the submitted prompt nor the drained item re-fired on restart.
        assert calls == ["initial prompt", "drained follow-up"]
    finally:
        srv2.stop()


def test_finished_turn_cannot_drain_a_replacement_draft(tmp_path):
    srv = daemon.DaemonServer(state_dir=tmp_path / "state")
    info = srv.start()
    try:
        code, created = _request(info, "POST", "/v1/sessions",
                                 {"root": tmp_path.as_posix()}, token=info["token"])
        assert code == 201
        ws = srv.get_session(created["session_id"])
        old = ws.enqueue_prompt("previous")
        assert ws.pop_next_prompt() is old
        new = ws.enqueue_prompt("unsent")
        assert ws.pop_next_prompt(eligible=frozenset({old.item_id})) is None
        assert ws.pop_next_prompt() is new
    finally:
        srv.stop()


def test_malformed_prompt_queue_entries_on_disk_are_ignored_safely(tmp_path):
    state = tmp_path / "state"
    root = tmp_path / "proj"
    root.mkdir()

    srv1 = daemon.DaemonServer(state_dir=state)
    info1 = srv1.start()
    try:
        code, created = _request(
            info1, "POST", "/v1/sessions", {"root": root.as_posix()},
            token=info1["token"])
        assert code == 201
        sid = created["session_id"]
    finally:
        srv1.stop()

    store = daemon_sessions.DaemonSessionStore(state)
    corrupt_entries = [
        "not-a-dict",
        {"item_id": "", "text": "missing id"},
        {"item_id": "q_empty", "text": "   "},
        {"item_id": "q_ok_1", "text": "valid one", "mode": "ask",
         "pinned": ["a.py"], "held": True, "created_at": 1234.5},
        {"item_id": "q_ok_1", "text": "duplicate id ignored"},
    ] + [
        {"item_id": f"q_extra_{i}", "text": f"item {i}"}
        for i in range(daemon.MAX_QUEUED_PROMPTS + 5)
    ]
    assert store.update_session(sid, prompt_queue=corrupt_entries)

    srv2 = daemon.DaemonServer(state_dir=state)
    info2 = srv2.start()
    try:
        code, q = _request(
            info2, "GET", f"/v1/sessions/{sid}/queue", token=info2["token"])
        assert code == 200
        assert len(q["queue"]) == daemon.MAX_QUEUED_PROMPTS
        assert q["queue"][0]["item_id"] == "q_ok_1"
        assert q["queue"][0]["text"] == "valid one"
        assert q["queue"][0]["held"] is True
        assert q["queue"][0]["pinned"] == ["a.py"]
        assert q["queue"][0]["created_at"] == 1234.5
    finally:
        srv2.stop()
