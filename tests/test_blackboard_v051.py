"""WP-5104: daemon cross-session blackboard (100% offline, no network)."""

from __future__ import annotations

import json
import threading

from pedacito.blackboard import (
    BlackboardMessage,
    BlackboardStore,
    FileLockAdvisory,
    DEFAULT_MESSAGE_TTL_S,
)

_SECRET = "sk-abcdefghijklmnopqrstuvwxyz1234567890"


def _store(**kw) -> BlackboardStore:
    return BlackboardStore(**kw)


def test_publish_returns_message_with_fields():
    store = _store()
    msg = store.publish("global", "finding", "ses_a",
                        {"path": "app.py", "note": "review this"})
    assert isinstance(msg, BlackboardMessage)
    assert msg.scope == "global"
    assert msg.topic == "finding"
    assert msg.sender_session_id == "ses_a"
    assert msg.msg_id.startswith("bb_")
    assert msg.expires_at > msg.created_at
    assert abs(msg.expires_at - msg.created_at - DEFAULT_MESSAGE_TTL_S) < 1e-6


def test_payload_is_redacted_before_storage():
    store = _store()
    msg = store.publish("global", "status", "ses_a",
                        {"api_key": _SECRET, "nested": {"token": _SECRET}})
    assert "[REDACTED" in str(msg.payload) or _SECRET not in str(msg.payload)
    assert _SECRET not in str(msg.payload)


def test_query_filters_by_topic_since_and_limit():
    store = _store()
    store.publish("s", "finding", "a", {"n": 1})
    store.publish("s", "status", "a", {"n": 2})
    store.publish("s", "finding", "b", {"n": 3})
    assert len(store.query("s", topic="finding")) == 2
    assert len(store.query("s", topic="status")) == 1
    assert len(store.query("s", limit=1)) == 1
    # since filters by created_at (newest message only)
    newest = store.query("s", limit=1)[0]
    assert store.query("s", since=newest.created_at)[0].msg_id == newest.msg_id


def test_ttl_expiry_prunes_messages():
    store = _store()
    store.publish("s", "status", "a", {}, ttl_s=0.0)
    assert store.query("s") == []
    # A normal TTL survives.
    store.publish("s", "status", "a", {}, ttl_s=3600.0)
    assert len(store.query("s")) == 1


def test_bounded_ring_buffer_per_scope():
    store = _store(max_messages_per_scope=10)
    for i in range(25):
        store.publish("s", "status", "a", {"i": i})
    msgs = store.query("s", limit=100)
    assert len(msgs) == 10
    assert msgs[-1].payload["i"] == 24
    assert msgs[0].payload["i"] == 15


def test_scopes_are_isolated():
    store = _store()
    store.publish("global", "status", "a", {})
    store.publish("/proj/a", "status", "a", {})
    assert len(store.query("global")) == 1
    assert len(store.query("/proj/a")) == 1
    assert len(store.query("/other")) == 0


def test_acquire_and_release_lock():
    store = _store()
    ok, adv = store.acquire_lock("s", "app.py", "ses_a", reason="editing")
    assert ok is True
    assert isinstance(adv, FileLockAdvisory)
    assert adv.holder_session_id == "ses_a"
    locks = store.list_locks("s")
    assert len(locks) == 1 and locks[0].rel_path == "app.py"
    assert store.release_lock("s", "app.py", "ses_a") is True
    assert store.list_locks("s") == []


def test_lock_conflict_returns_false_and_existing():
    store = _store()
    ok1, adv1 = store.acquire_lock("s", "app.py", "ses_a")
    ok2, adv2 = store.acquire_lock("s", "app.py", "ses_b")
    assert ok1 is True
    assert ok2 is False
    assert adv2.holder_session_id == "ses_a"     # reports who holds it
    # The same holder may re-acquire (refresh the lease).
    ok3, _ = store.acquire_lock("s", "app.py", "ses_a")
    assert ok3 is True


def test_lock_expiry_allows_reacquire():
    store = _store()
    store.acquire_lock("s", "app.py", "ses_a", ttl_s=0.0)
    ok, _ = store.acquire_lock("s", "app.py", "ses_b")
    assert ok is True


def test_release_all_for_session():
    store = _store()
    store.acquire_lock("s", "a.py", "ses_a")
    store.acquire_lock("s", "b.py", "ses_a")
    store.acquire_lock("s", "c.py", "ses_b")
    assert store.release_all_for_session("ses_a") == 2
    locks = store.list_locks("s")
    assert [l.rel_path for l in locks] == ["c.py"]
    assert store.release_all_for_session("ses_none") == 0


def test_release_lock_wrong_holder_is_refused():
    store = _store()
    store.acquire_lock("s", "app.py", "ses_a")
    assert store.release_lock("s", "app.py", "ses_b") is False
    assert len(store.list_locks("s")) == 1


def test_concurrent_publish_is_thread_safe():
    store = _store(max_messages_per_scope=200)
    errors: list[Exception] = []

    def worker(prefix: str) -> None:
        try:
            for i in range(50):
                store.publish("s", "status", prefix, {"i": i})
        except Exception as exc:  # pragma: no cover - only on a real bug
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"ses_{n}",))
               for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(store.query("s", limit=500)) == 200


def test_to_dict_serializes_without_the_store():
    store = _store()
    msg = store.publish("global", "status", "a", {"x": 1})
    d = msg.to_dict()
    assert d["payload"] == {"x": 1}
    assert d["msg_id"] == msg.msg_id
    import json
    json.dumps(d)  # JSON-safe


# --------------------------------------------------------------------------- #
# daemon blackboard HTTP endpoints (loopback, no external network)
# --------------------------------------------------------------------------- #

def _daemon_request(info, method, path, body=None, *, token=None, timeout=4.0):
    import json as _json
    import urllib.error
    import urllib.request
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = _json.dumps(body).encode("utf-8")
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
    payload = _json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload


def test_daemon_blackboard_endpoints_require_auth_and_round_trip(tmp_path):
    from pedacito import daemon
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    try:
        token = info["token"]
        # Unauthenticated publish is refused.
        code, payload = _daemon_request(
            info, "POST", "/v1/blackboard/publish",
            {"scope": "global", "topic": "status", "payload": {"a": 1}})
        assert code == 401
        # Authenticated publish succeeds and is queryable.
        code, payload = _daemon_request(
            info, "POST", "/v1/blackboard/publish",
            {"scope": "global", "topic": "finding",
             "sender_session_id": "ses_a",
             "payload": {"path": "app.py", "secret": _SECRET}},
            token=token)
        assert code == 200 and payload["ok"] is True
        msg = payload["message"]
        assert msg["topic"] == "finding"
        assert _SECRET not in json.dumps(msg["payload"])
        code, payload = _daemon_request(
            info, "GET", "/v1/blackboard/messages?scope=global&topic=finding",
            token=token)
        assert code == 200
        assert len(payload["messages"]) == 1
        assert payload["messages"][0]["msg_id"] == msg["msg_id"]
    finally:
        srv.stop()


def test_daemon_blackboard_locks_release_on_close(tmp_path):
    from pedacito import daemon
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    try:
        root = tmp_path / "proj"
        root.mkdir()
        code, created = _daemon_request(
            info, "POST", "/v1/sessions", {"root": str(root)},
            token=info["token"])
        sid = created["session_id"]
        code, payload = _daemon_request(
            info, "POST", "/v1/blackboard/locks",
            {"scope": "global", "rel_path": "app.py", "session_id": sid,
             "reason": "editing"},
            token=info["token"])
        assert code == 200 and payload["ok"] is True
        code, payload = _daemon_request(
            info, "GET", "/v1/blackboard/locks?scope=global", token=info["token"])
        assert code == 200 and len(payload["locks"]) == 1
        # A competing session cannot acquire the same advisory lock.
        code, second = _daemon_request(
            info, "POST", "/v1/sessions",
            {"root": str(root)}, token=info["token"])
        other_sid = second["session_id"]
        code, payload = _daemon_request(
            info, "POST", "/v1/blackboard/locks",
            {"scope": "global", "rel_path": "app.py",
             "session_id": other_sid},
            token=info["token"])
        assert code == 409 and payload["ok"] is False
        # Closing the session releases its advisory locks.
        _daemon_request(info, "DELETE", f"/v1/sessions/{sid}", token=info["token"])
        code, payload = _daemon_request(
            info, "GET", "/v1/blackboard/locks?scope=global", token=info["token"])
        assert code == 200 and payload["locks"] == []
    finally:
        srv.stop()


def test_daemon_protocol_version_is_bumped():
    from pedacito import daemon
    assert daemon.DAEMON_PROTOCOL_VERSION == "0.5.2"

