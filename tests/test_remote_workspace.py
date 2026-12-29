"""WP-5204: the secure remote workspace server (pairing, tokens, CSRF, rate
limits, TLS gate, read-only default) — all offline.

Covers `pedacito.remote_server`'s `RateLimiter`, `RemoteTokenStore`,
`PairingManager`, `validate_bind` / `is_loopback_host`, and the live
`/api/remote/*` HTTP surface through a loopback `RemoteHandler`.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_gui import Client  # noqa: E402

from pedacito import remote_server as rs  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402


# --- RateLimiter ---------------------------------------------------------------

def test_rate_limiter_capacity_and_refill():
    rl = rs.RateLimiter(5, 5.0 / 300.0)   # 5 tokens per 5 minutes
    assert [rl.allow("ip") for _ in range(5)] == [True] * 5
    assert rl.allow("ip") is False
    assert rl.remaining("ip") == 0


def test_rate_limiter_is_per_key():
    rl = rs.RateLimiter(2, 2.0)
    assert rl.allow("a") and rl.allow("a") and not rl.allow("a")
    assert rl.allow("b") is True


def test_rate_limiter_refills_over_time(monkeypatch):
    rl = rs.RateLimiter(1, 1.0)
    now = [10.0]

    class FakeTime:
        @staticmethod
        def monotonic():
            return now[0]

    monkeypatch.setattr(rs.time, "monotonic", FakeTime.monotonic)
    assert rl.allow("ip") is True
    assert rl.allow("ip") is False
    now[0] += 2.0
    assert rl.allow("ip") is True


# --- RemoteTokenStore ----------------------------------------------------------

def test_token_issue_validate_and_revoke():
    store = rs.RemoteTokenStore(default_ttl_s=3600)
    issued = store.issue(100)
    assert issued["ttl_s"] == 100
    assert store.validate(issued["token"]) is True
    assert store.validate_csrf(issued["token"], issued["csrf"]) is True
    assert store.validate_csrf(issued["token"], "wrong") is False
    assert store.revoke(issued["token"]) is True
    assert store.validate(issued["token"]) is False


def test_token_ttl_is_capped_at_max():
    store = rs.RemoteTokenStore(default_ttl_s=3600, max_ttl_s=86400)
    issued = store.issue(10_000_000)
    assert issued["ttl_s"] == 86400


def test_token_garbage_is_rejected():
    store = rs.RemoteTokenStore()
    for bad in ("", "nope", "a.b", "a.b.c.d", "a.b.nothex"):
        assert store.validate(bad) is False


def test_token_expiry_is_enforced(monkeypatch):
    store = rs.RemoteTokenStore(default_ttl_s=3600)
    issued = store.issue(1)
    monkeypatch.setattr(rs.time, "time", lambda: issued["expires_at"] + 10)
    assert store.validate(issued["token"]) is False


def test_token_signature_cannot_be_forged():
    store = rs.RemoteTokenStore()
    issued = store.issue(100)
    token_id, expiry, sig = issued["token"].split(".")
    forged = f"{token_id}.{expiry}.{'0' * 64}"
    assert store.validate(forged) is False


# --- PairingManager ------------------------------------------------------------

def test_pairing_code_shape_and_single_use():
    pm = rs.PairingManager(rs.RemoteTokenStore())
    code = pm.issue_code()
    assert len(code) == rs.PAIRING_CODE_LENGTH
    # WP-91001: pairing codes are six NUMERIC digits (leading zeros are
    # meaningful), not the old 8-char alphanumeric alphabet.
    assert all(c in "0123456789" for c in code)
    assert pm.current_code() == code
    assert pm.verify_code(code) is True
    assert pm.current_code() is None
    assert pm.verify_code(code) is False        # single-use


def test_pairing_code_is_case_insensitive():
    pm = rs.PairingManager(rs.RemoteTokenStore())
    code = pm.issue_code()
    assert pm.verify_code(code.lower()) is True


def test_pairing_code_expires(monkeypatch):
    pm = rs.PairingManager(rs.RemoteTokenStore(), code_ttl_s=0.01)
    code = pm.issue_code()
    real_time = time.time
    monkeypatch.setattr(rs.time, "time", lambda: real_time() + 1.0)
    assert pm.current_code() is None
    assert pm.verify_code(code) is False


def test_pair_returns_signed_token():
    pm = rs.PairingManager(rs.RemoteTokenStore(), token_ttl_s=300)
    code = pm.issue_code()
    issued = pm.pair(code)
    assert issued is not None and issued["token"] and issued["csrf"]
    assert pm.pair(code) is None                 # code already consumed


# --- bind validation -----------------------------------------------------------

def test_validate_bind_loopback_is_always_allowed():
    for host in ("127.0.0.1", "localhost", "::1"):
        assert rs.validate_bind(host)[0] is True


def test_validate_bind_non_loopback_refused_without_allow_remote():
    ok, reason = rs.validate_bind("0.0.0.0")
    assert ok is False and "--allow-remote" in reason


def test_validate_bind_requires_tls_or_insecure():
    ok, reason = rs.validate_bind("0.0.0.0", allow_remote=True)
    assert ok is False
    assert "TLS" in reason
    ok, _ = rs.validate_bind("0.0.0.0", allow_remote=True, tls_self_signed=True)
    assert ok is True
    ok, _ = rs.validate_bind("0.0.0.0", allow_remote=True,
                             tls_cert="c.pem", tls_key="k.pem")
    assert ok is True
    ok, reason = rs.validate_bind("0.0.0.0", allow_remote=True,
                                  insecure_lan_http=True)
    assert ok is True and "insecure" in reason


def test_is_loopback_host():
    assert rs.is_loopback_host("127.0.0.1")
    assert rs.is_loopback_host("localhost")
    assert rs.is_loopback_host("::1")
    assert not rs.is_loopback_host("0.0.0.0")
    assert not rs.is_loopback_host("192.168.1.5")


def test_is_loopback_host_rejects_empty_and_mdns():
    # The empty string (wildcard bind 0.0.0.0) and *.local (mDNS LAN) are NOT
    # loopback: they must not bypass the --allow-remote / TLS gate.
    assert not rs.is_loopback_host("")
    assert not rs.is_loopback_host("mybox.local")
    assert not rs.is_loopback_host("nas.local")
    # Loopback literals across the 127.0.0.0/8 range still pass.
    assert rs.is_loopback_host("127.0.0.1")
    assert rs.is_loopback_host("127.8.8.8")
    assert rs.is_loopback_host("::1")
    assert rs.is_loopback_host("localhost")
    # A non-loopback name is never loopback.
    assert not rs.is_loopback_host("example.com")


def test_service_worker_never_caches_query_or_cross_origin():
    # The offline-shell service worker must gate Cache Storage reads AND writes
    # on same-origin + no-query, so `/?pair=<code>` (the one-time pairing code)
    # can never be persisted to Cache Storage.
    sw = (Path(__file__).resolve().parents[1]
          / "pedacito" / "gui" / "static" / "sw.js").read_text(encoding="utf-8")
    assert "url.origin !== self.location.origin" in sw
    assert "url.search" in sw
    assert "SHELL.includes(url.pathname)" in sw


# --- live HTTP surface ---------------------------------------------------------

@pytest.fixture
def remote_client(tmp_path, monkeypatch):
    """A loopback RemoteHandler server, with the routes installed, plus a
    Client that can send the bearer/CSRF headers."""
    import pedacito.config as config_mod

    # Keep the remote server's relay wiring from touching the real user config.
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "cfg" / "config.toml")
    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    rs.install_routes(manager)
    handler = rs.RemoteHandler.make(manager)
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    client = Client(srv.server_address[1])
    client.manager = manager
    yield client
    srv.shutdown()
    srv.server_close()
    thread.join(5)


def _pair(client, code):
    status, _h, payload = client.req("POST", "/api/remote/pair", {"code": code})
    return status, json.loads(payload)


def _auth_headers(token, csrf=None):
    h = {"Authorization": "Bearer " + token}
    if csrf:
        h["X-Pedacito-CSRF"] = csrf
    return h


def test_api_requires_bearer_token(remote_client):
    status, _h, payload = remote_client.req("GET", "/api/state")
    assert status == 401
    assert json.loads(payload)["ok"] is False


def test_pairing_bootstrap_and_authenticated_status(remote_client):
    code = remote_client.manager.pairing.issue_code()
    status, issued = _pair(remote_client, code)
    assert status == 200 and issued["ok"] is True
    token = issued["token"]

    status, _h, payload = remote_client.req(
        "GET", "/api/remote/status", headers=_auth_headers(token))
    assert status == 200
    assert json.loads(payload)["ok"] is True

    # Authenticated read of /api/state now works.
    status, _h, _payload = remote_client.req(
        "GET", "/api/state", headers=_auth_headers(token))
    assert status == 200


def test_pairing_rejects_bad_code(remote_client):
    status, issued = _pair(remote_client, "AAAAAAAA")
    assert status == 403 and issued["ok"] is False


def test_pairing_rate_limited(remote_client):
    for _ in range(5):
        _pair(remote_client, "AAAAAAAA")
    status, issued = _pair(remote_client, "AAAAAAAA")
    assert status == 429
    assert issued["ok"] is False


def test_mutating_request_needs_csrf(remote_client):
    code = remote_client.manager.pairing.issue_code()
    _status, issued = _pair(remote_client, code)
    token = issued["token"]
    # Bearer but no CSRF on a mutating request -> 403.
    status, _h, payload = remote_client.req(
        "POST", "/api/remote/revoke", {},
        headers={"Authorization": "Bearer " + token})
    assert status == 403


def test_read_only_default_blocks_writes(remote_client):
    code = remote_client.manager.pairing.issue_code()
    _status, issued = _pair(remote_client, code)
    token, csrf = issued["token"], issued["csrf"]
    status, _h, payload = remote_client.req(
        "POST", "/api/run", {"mode": "task", "text": "x"},
        headers=_auth_headers(token, csrf))
    assert status == 403
    assert "read-only" in json.loads(payload)["detail"]


def test_remote_write_permits_writes():
    manager = rs.RemoteManager(token_ttl_s=3600, read_only=False)
    # The gate only blocks mutating non-remote-control POSTs when read-only.
    class FakeHandler:
        path = "/api/run"
        headers = {"Authorization": "", "X-Pedacito-CSRF": ""}
        client_address = ("127.0.0.1", 1)

    code = manager.pairing.issue_code()
    issued = manager.pairing.pair(code)
    FakeHandler.headers = {"Authorization": "Bearer " + issued["token"],
                           "X-Pedacito-CSRF": issued["csrf"]}
    # read_only=False -> the guard returns None (allowed through to dispatch).
    assert manager.guard(FakeHandler, "POST") is None


def test_revoke_invalidates_token(remote_client):
    code = remote_client.manager.pairing.issue_code()
    _status, issued = _pair(remote_client, code)
    token, csrf = issued["token"], issued["csrf"]
    status, _h, payload = remote_client.req(
        "POST", "/api/remote/revoke", {}, headers=_auth_headers(token, csrf))
    assert status == 200
    assert json.loads(payload)["revoked"] is True
    # The revoked token no longer authenticates.
    status, _h, _payload = remote_client.req(
        "GET", "/api/remote/status", headers=_auth_headers(token))
    assert status == 401


def test_rate_limiter_buckets_stay_bounded_under_ip_churn():
    rl = rs.RateLimiter(5, 1.0)
    for i in range(4200):
        rl.allow(f"10.0.{i // 256}.{i % 256}")
    assert len(rl._buckets) <= 4096


def test_revoked_tokens_evict_when_expired(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rs.time, "time", lambda: now[0])
    store = rs.RemoteTokenStore(default_ttl_s=10)
    t1 = store.issue(10)
    assert store.revoke(t1["token"]) is True
    assert len(store._revoked) == 1
    # After t1 expires, revoking a fresh token prunes the expired entry.
    now[0] = 1020.0
    t2 = store.issue(10)
    assert store.revoke(t2["token"]) is True
    assert t1["token_id"] not in store._revoked
    assert t2["token_id"] in store._revoked
