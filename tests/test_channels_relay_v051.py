"""WP-5104: webhook permission relay (100% offline, loopback only, no network)."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler

import pytest

from pedacito import daemon, security
from pedacito.local_server import LocalHTTPServer
from pedacito.channels import (
    CHANNEL_ADAPTERS,
    PermissionRelay,
    RelayChannel,
    RelayPrompt,
    build_channels,
    canonical_callback_body,
    select_channels,
)
from pedacito.config import Config


def _prompt(request_id="perm-1", session_id="ses_a", **kw) -> RelayPrompt:
    defaults = dict(
        request_id=request_id,
        session_id=session_id,
        capability="shell",
        target="pytest -q",
        reason="the model wants to run tests",
        callback_token="nonce-token",
        expires_at=time.time() + 120.0,
    )
    defaults.update(kw)
    return RelayPrompt(**defaults)


# --------------------------------------------------------------------------- #
# dataclass / helper contracts
# --------------------------------------------------------------------------- #

def test_channel_adapters_is_the_documented_tuple():
    assert CHANNEL_ADAPTERS == ("ntfy", "pushover", "slack", "telegram", "pwa")


def test_build_channels_coerces_dicts_and_drops_unknown():
    entries = [
        {"name": "phone", "kind": "ntfy", "url": "https://ntfy.sh/topic",
         "secret_env": "SECRET"},
        {"kind": "unknown-kind", "url": "https://x.example"},
        {"kind": "telegram"},                       # no URL -> dropped
        RelayChannel("desk", "pushover", "https://pushover.example"),
    ]
    out = build_channels(entries)
    assert [c.name for c in out] == ["phone", "desk"]
    assert out[0].secret_env == "SECRET"
    assert all(c.kind in CHANNEL_ADAPTERS for c in out)


def test_select_channels_filters_by_name_and_kind():
    cfg = Config()
    cfg.permission_relay_channels = [
        {"name": "phone", "kind": "ntfy", "url": "https://a"},
        {"name": "desk", "kind": "pushover", "url": "https://b"},
        {"name": "channel", "kind": "telegram", "url": "https://c"},
    ]
    assert [e["name"] for e in select_channels(cfg, "phone")] == ["phone"]
    assert [e["name"] for e in select_channels(cfg, "pushover")] == ["desk"]
    assert [e["name"] for e in select_channels(cfg, "phone,telegram")] == \
        ["phone", "channel"]
    assert len(select_channels(cfg, None)) == 3      # empty = all configured
    assert select_channels(cfg, "missing") == []


def test_canonical_callback_body_is_stable_and_sorted():
    a = canonical_callback_body("perm-1", "allow")
    b = canonical_callback_body("perm-1", "allow")
    assert a == b
    assert json.loads(a) == {"decision": "allow", "request_id": "perm-1"}


# --------------------------------------------------------------------------- #
# callback verification (HMAC-SHA256, one-time, expires)
# --------------------------------------------------------------------------- #

def _sign(secret: bytes, body: bytes) -> str:
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


def test_verify_callback_accepts_valid_signature_once():
    relay = PermissionRelay([], Config())
    relay.register(_prompt("perm-1"))
    body = canonical_callback_body("perm-1", "allow")
    sig = _sign(relay._secret, body)
    assert relay.verify_callback("perm-1", "allow", sig, body) is True
    # One-time nonce: a replay with the same (still valid) signature is refused.
    assert relay.verify_callback("perm-1", "allow", sig, body) is False


def test_verify_callback_rejects_bad_signature():
    relay = PermissionRelay([], Config())
    relay.register(_prompt("perm-1"))
    body = canonical_callback_body("perm-1", "allow")
    assert relay.verify_callback("perm-1", "allow", "deadbeef", body) is False


def test_verify_callback_rejects_unknown_request_id():
    relay = PermissionRelay([], Config())
    body = canonical_callback_body("perm-nope", "allow")
    sig = _sign(relay._secret, body)
    assert relay.verify_callback("perm-nope", "allow", sig, body) is False


def test_verify_callback_rejects_unrecognized_decision():
    relay = PermissionRelay([], Config())
    relay.register(_prompt("perm-1"))
    body = canonical_callback_body("perm-1", "sudo")
    sig = _sign(relay._secret, body)
    assert relay.verify_callback("perm-1", "sudo", sig, body) is False


def test_verify_callback_expires_closed():
    relay = PermissionRelay([], Config())
    relay.register(_prompt("perm-1", expires_at=time.time() - 1.0))
    body = canonical_callback_body("perm-1", "allow")
    sig = _sign(relay._secret, body)
    assert relay.verify_callback("perm-1", "allow", sig, body) is False


def test_secret_env_sets_the_hmac_secret(monkeypatch):
    monkeypatch.setenv("RELAY_SECRET", "s3cret-value")
    relay = PermissionRelay(
        [RelayChannel("phone", "ntfy", "https://ntfy.sh/x",
                      secret_env="RELAY_SECRET")], Config())
    relay.register(_prompt("perm-1"))
    body = canonical_callback_body("perm-1", "allow")
    sig = _sign(b"s3cret-value", body)
    assert relay.verify_callback("perm-1", "allow", sig, body) is True


def test_release_session_and_release_all_drop_pending_callbacks():
    relay = PermissionRelay([], Config())
    relay.register(_prompt("perm-1", session_id="ses_a"))
    relay.register(_prompt("perm-2", session_id="ses_b"))
    assert relay.release_session("ses_a") == 1
    body = canonical_callback_body("perm-1", "allow")
    assert relay.verify_callback("perm-1", "allow",
                                 _sign(relay._secret, body), body) is False
    assert relay.release_all() == 1


# --------------------------------------------------------------------------- #
# outbound dispatch against a local loopback server
# --------------------------------------------------------------------------- #

class _CapturingHandler(BaseHTTPRequestHandler):
    captured: list[dict] = []

    def log_message(self, *_args):  # noqa: D401
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        _CapturingHandler.captured.append({
            "path": self.path,
            "body": body,
            "headers": dict(self.headers),
        })
        payload = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def loopback_server():
    _CapturingHandler.captured = []
    server = LocalHTTPServer(("127.0.0.1", 0), _CapturingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _loopback_cfg(port: int) -> Config:
    cfg = Config()
    cfg.fetch_allowed_hosts = ("127.0.0.1",)
    cfg.permission_relay_channels = [
        {"name": "phone", "kind": "ntfy",
         "url": f"http://127.0.0.1:{port}/capture",
         "token_env": "RELAY_TOKEN"},
    ]
    return cfg


def test_send_prompt_posts_redacted_body_to_loopback(loopback_server, monkeypatch):
    monkeypatch.setenv("RELAY_TOKEN", "bearer-token")
    port = loopback_server.server_address[1]
    cfg = _loopback_cfg(port)
    relay = PermissionRelay(build_channels(cfg.permission_relay_channels), cfg)
    outcomes = relay.send_prompt(_prompt("perm-1"),
                                 callback_url="http://127.0.0.1/cb")
    assert outcomes == {"phone": "sent"}
    assert len(_CapturingHandler.captured) == 1
    sent = _CapturingHandler.captured[0]
    body = json.loads(sent["body"].decode("utf-8"))
    assert body["request_id"] == "perm-1"
    assert body["session_id"] == "ses_a"
    assert body["capability"] == "shell"
    assert body["target"] == "pytest -q"
    assert body["callback_url"] == "http://127.0.0.1/cb"
    assert sent["headers"].get("Authorization") == "Bearer bearer-token"


def test_send_prompt_redacts_secrets_in_body(loopback_server):
    port = loopback_server.server_address[1]
    cfg = _loopback_cfg(port)
    relay = PermissionRelay(build_channels(cfg.permission_relay_channels), cfg)
    secret = "sk-abcdefghijklmnopqrstuvwxyz1234567890"
    relay.send_prompt(_prompt("perm-1", target=f"run with {secret}"))
    sent_body = _CapturingHandler.captured[0]["body"].decode("utf-8")
    assert secret not in sent_body


def test_send_prompt_aborts_when_a_secret_survives(loopback_server, monkeypatch):
    port = loopback_server.server_address[1]
    cfg = _loopback_cfg(port)
    relay = PermissionRelay(build_channels(cfg.permission_relay_channels), cfg)

    class _FakeFinding:
        pass

    # Simulate a secret that survived redaction: scan reports a finding, so the
    # relay must abort the send (nothing reaches the channel).
    monkeypatch.setattr(
        security, "scan_text_for_secrets", lambda text, label="": [_FakeFinding()])
    outcomes = relay.send_prompt(_prompt("perm-1"))
    assert outcomes == {"phone": "error"}
    assert _CapturingHandler.captured == []


def test_send_prompt_fails_closed_on_ssrf(loopback_server):
    port = loopback_server.server_address[1]
    cfg = Config()
    cfg.fetch_allowed_hosts = ()     # 127.0.0.1 is private and NOT allowed
    relay = PermissionRelay(
        build_channels([{"name": "phone", "kind": "ntfy",
                         "url": f"http://127.0.0.1:{port}/x"}]), cfg)
    outcomes = relay.send_prompt(_prompt("perm-1"))
    assert outcomes == {"phone": "error"}
    assert _CapturingHandler.captured == []


# --------------------------------------------------------------------------- #
# daemon relay callback endpoint (loopback, no external network)
# --------------------------------------------------------------------------- #

def _daemon_request(info, method, path, body=None, *, token=None, timeout=4.0):
    import urllib.error
    import urllib.request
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


def test_daemon_relay_callback_verifies_and_decides(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_SECRET", "s3cret-value")
    cfg = Config()
    cfg.fetch_allowed_hosts = ("127.0.0.1",)
    cfg.permission_relay_channels = [
        {"name": "phone", "kind": "ntfy", "url": "http://127.0.0.1:1/never",
         "secret_env": "RELAY_SECRET"},
    ]
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state, cfg=cfg)
    info = srv.start()
    try:
        root = tmp_path / "proj"
        root.mkdir()
        code, created = _daemon_request(
            info, "POST", "/v1/sessions",
            {"root": str(root), "background": True}, token=info["token"])
        assert code == 201, created
        sid = created["session_id"]
        ws = srv.get_session(sid)
        assert ws.relay is not None

        # Park a permission request on a worker thread (mirrors a background run).
        result: dict = {}

        def ask():
            result["answer"] = ws.ctx.permission_broker.request(
                {"category": "shell", "detail": "pytest -q", "key": "pytest"})

        worker = threading.Thread(target=ask)
        worker.start()
        deadline = time.time() + 3
        while time.time() < deadline and not ws.ctx.permission_broker.pending():
            time.sleep(0.01)
        pending = ws.ctx.permission_broker.pending()
        assert pending
        request_id = pending[0]["request_id"]

        # The relay registers the callback slot synchronously in the same
        # `permission_request` emit, but that emit races the broker's slot
        # publication across threads; poll until the slot is visible.
        deadline = time.time() + 3
        while time.time() < deadline and request_id not in ws.relay._pending:
            time.sleep(0.01)
        assert request_id in ws.relay._pending

        body = canonical_callback_body(request_id, "allow")
        sig = hmac.new(b"s3cret-value", body, hashlib.sha256).hexdigest()
        code, resp = _daemon_request(
            info, "POST", f"/v1/sessions/{sid}/permission/relay",
            {"request_id": request_id, "decision": "allow", "signature": sig},
            token=info["token"])
        assert code == 200, resp
        worker.join(timeout=3)
        assert result["answer"][0] is True

        # A replay of the same signed callback is now refused (one-time).
        code, resp = _daemon_request(
            info, "POST", f"/v1/sessions/{sid}/permission/relay",
            {"request_id": request_id, "decision": "allow", "signature": sig},
            token=info["token"])
        assert code == 403
    finally:
        srv.stop()


def test_daemon_relay_callback_rejects_bad_signature(tmp_path):
    cfg = Config()
    cfg.permission_relay_channels = [
        {"name": "phone", "kind": "ntfy", "url": "http://127.0.0.1:1/never"},
    ]
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state, cfg=cfg)
    info = srv.start()
    try:
        root = tmp_path / "proj"
        root.mkdir()
        code, created = _daemon_request(
            info, "POST", "/v1/sessions",
            {"root": str(root), "background": True}, token=info["token"])
        sid = created["session_id"]
        ws = srv.get_session(sid)
        # Register a pending slot directly (no need to park a real permission).
        ws.relay.register(_prompt("perm-1", session_id=sid))
        code, resp = _daemon_request(
            info, "POST", f"/v1/sessions/{sid}/permission/relay",
            {"request_id": "perm-1", "decision": "allow", "signature": "bad"},
            token=info["token"])
        assert code == 403
    finally:
        srv.stop()


def test_daemon_relay_callback_requires_relay(tmp_path):
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)   # no relay channels
    info = srv.start()
    try:
        root = tmp_path / "proj"
        root.mkdir()
        code, created = _daemon_request(
            info, "POST", "/v1/sessions", {"root": str(root)},
            token=info["token"])
        sid = created["session_id"]
        code, resp = _daemon_request(
            info, "POST", f"/v1/sessions/{sid}/permission/relay",
            {"request_id": "perm-1", "decision": "allow", "signature": "x"},
            token=info["token"])
        assert code == 404
        assert "no permission relay" in resp["error"]
    finally:
        srv.stop()


def test_daemon_stop_unblocks_a_waiting_relay_thread(tmp_path):
    cfg = Config()
    cfg.permission_relay_channels = [
        {"name": "phone", "kind": "ntfy", "url": "http://127.0.0.1:1/never"},
    ]
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state, cfg=cfg)
    info = srv.start()
    root = tmp_path / "proj"
    root.mkdir()
    code, created = _daemon_request(
        info, "POST", "/v1/sessions",
        {"root": str(root), "background": True}, token=info["token"])
    sid = created["session_id"]
    ws = srv.get_session(sid)
    result: dict = {}

    def ask():
        result["answer"] = ws.ctx.permission_broker.request(
            {"category": "shell", "detail": "pytest -q", "key": "pytest"})

    worker = threading.Thread(target=ask)
    worker.start()
    deadline = time.time() + 3
    while time.time() < deadline and not ws.ctx.permission_broker.pending():
        time.sleep(0.01)
    assert ws.ctx.permission_broker.pending()

    start = time.time()
    srv.stop(drain_timeout_s=5.0)
    elapsed = time.time() - start
    worker.join(timeout=3)
    # The worker was unblocked (denied) promptly, not left until the timeout.
    assert not worker.is_alive()
    assert result.get("answer", (None,))[0] is False
    assert elapsed < 5.0

