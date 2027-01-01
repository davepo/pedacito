"""WP-91001 (Plan 02 / Slice 2C): mobile companion one-click pairing, strict
view-only enforcement, the focused mobile PWA, 7-locale parity guards and
regression tests for the four Plan-02 self-hosting audit fixes.

Covers:

* A. Pairing backend/security — 6-digit numeric single-use codes with expiry,
  constant-time ``hmac.compare_digest`` verification, pairing rate limit 429,
  address-only QR (the code is NEVER in the QR/URL), LAN/Tailscale address
  auto-detection, device listing + one-click revocation, loopback-only device
  management, and the strict view-only negative controls (direct API, parked
  permission waiters, mutating routes, PUT/PATCH/DELETE, desktop-view switch).
* B. GUI/PWA — "Pair Phone" wiring (menu + command palette, no default-screen
  button per Invariant 7), GET-only mobile views with the three explicit
  pairing POSTs, touch targets / safe-area / aria, manifest shortcuts and the
  static-shell service worker, plus real Chromium mobile-viewport tests.
* C. Self-hosting audit regressions — spec/webcheck JS optional-param &
  Service-Worker globals, Auto-mode multi-model delegation, per-task sandbox
  deadline refresh, and ``tests/conftest.py`` ``PEDACITO_*`` env stripping.
"""
from __future__ import annotations

import hmac
import inspect
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_gui import Client  # noqa: E402

from pedacito import domcheck  # noqa: E402
from pedacito import i18n  # noqa: E402
from pedacito import qr_svg  # noqa: E402
from pedacito import remote_connect  # noqa: E402
from pedacito import remote_server as rs  # noqa: E402
from pedacito import supervision  # noqa: E402
from pedacito.cli import cmd_ops  # noqa: E402
from pedacito.cli.parser import build_parser  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core as gui_core  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES = ROOT / "pedacito" / "locales"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def remote_ro(tmp_path, monkeypatch):
    """A loopback RemoteHandler server in STRICT read-only mode (the WP-91001
    companion default), plus a Client that can send bearer/CSRF headers."""
    import pedacito.config as config_mod

    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "cfg" / "config.toml")
    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    rs.install_routes(manager)
    handler = rs.RemoteHandler.make(manager)
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    manager.configure_network(host="127.0.0.1", port=port, scheme="http")
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    client = Client(port)
    client.manager = manager
    try:
        yield client, manager, srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def _pair(client, manager, name=None):
    code = manager.pairing.issue_code()
    body = {"code": code}
    if name:
        body["device_name"] = name
    status, _headers, payload = client.req("POST", "/api/remote/pair", body)
    assert status == 200, payload
    return json.loads(payload)


def _auth_headers(token, csrf=None):
    h = {"Authorization": "Bearer " + token}
    if csrf:
        h["X-Pedacito-CSRF"] = csrf
    return h


class _FakeHandler:
    """Minimal handler stand-in for :meth:`RemoteManager.guard`."""

    def __init__(self, path, ip="127.0.0.1", headers=None):
        self.path = path
        self.client_address = (ip, 5555)
        self.headers = headers or {}


def _svg_modules(svg_text, *, border=4):
    """Decode the painted dark modules from a ``qr_svg.svg_for`` string.

    ``svg_for`` emits one ``M<rx> <ry>h<s>v<s>h-<s>z`` subpath per dark module
    at ``scale`` with a ``border`` quiet zone, so the module grid is recovered
    exactly (quiet zone subtracted): this proves what the QR actually encodes
    without a scanner.
    """
    segs = re.findall(r"M(\d+) (\d+)h(\d+)v(\d+)h-(\d+)z", svg_text)
    assert segs, "SVG has no module subpaths"
    pts = set()
    for rx, ry, sh, sv, bh in segs:
        assert sh == sv == bh, "non-square module subpath"
        scale = int(sh)
        pts.add((int(rx) // scale - border, int(ry) // scale - border))
    return pts


def _matrix_points(matrix):
    n = len(matrix)
    return {(x, y) for y in range(n) for x in range(n) if matrix[y][x]}


# ---------------------------------------------------------------------------
# A1. pairing codes: 6-digit numeric, single use, expiry, constant time, 429
# ---------------------------------------------------------------------------

def test_pairing_code_is_six_numeric_digits():
    pm = rs.PairingManager(rs.RemoteTokenStore())
    for _ in range(25):
        code = pm.issue_code()
        assert re.fullmatch(r"\d{6}", code), code
    assert rs.PAIRING_CODE_LENGTH == 6


def test_pairing_code_single_use_and_status():
    pm = rs.PairingManager(rs.RemoteTokenStore())
    code = pm.issue_code()
    assert pm.current_code() == code
    assert pm.verify_code(code) is True
    assert pm.current_code() is None              # consumed
    assert pm.verify_code(code) is False          # single-use
    assert pm.code_status(code) == "consumed"
    assert pm.code_status("999999") in ("invalid", "consumed")  # never crashes
    # a fresh code works again
    fresh = pm.issue_code()
    assert pm.code_status(fresh) == "valid"
    assert pm.pair(fresh) is not None
    assert pm.pair(fresh) is None                 # consumed


def test_pairing_code_expiry_rejects_with_repair_reason(monkeypatch):
    manager = rs.RemoteManager(read_only=True)
    manager.pairing = rs.PairingManager(manager.token_store, code_ttl_s=0.01)
    real_time = time.time
    code = manager.pairing.issue_code()
    monkeypatch.setattr(rs.time, "time", lambda: real_time() + 1.0)
    status, body = manager.handle_pair({"code": code})
    assert status == 403 and body["ok"] is False
    assert body.get("reason") == "expired"
    assert body.get("re_pair") is True
    # the code is never echoed back into the response (logs/shell safety)
    assert code not in json.dumps(body)


def test_pairing_verification_uses_constant_time_compare(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def counting(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(rs.hmac, "compare_digest", counting)
    pm = rs.PairingManager(rs.RemoteTokenStore())
    code = pm.issue_code()
    assert pm.verify_code(code) is True
    assert calls, "verify_code must compare through hmac.compare_digest"
    assert "compare_digest" in inspect.getsource(rs.PairingManager.verify_code)
    # the token-signature verification path is constant-time too
    store = rs.RemoteTokenStore()
    issued = store.issue(60)
    calls.clear()
    assert store.validate(issued["token"]) is True
    assert calls, "token validate must compare through hmac.compare_digest"


def test_nonascii_pairing_code_and_token_fail_closed_not_500(remote_ro):
    """Regression: ``hmac.compare_digest`` raises TypeError on non-ASCII
    strings, which used to turn a junk pairing code / bearer header into an
    unhandled 500. Both must now answer a clean 403/401."""
    client, manager, _port = remote_ro
    for bad in ("\uff11\uff12\uff13\uff14\uff15\uff16", "abc\u00e9", "123456\uff7f"):
        status, _headers, payload = client.req(
            "POST", "/api/remote/pair", {"code": bad})
        assert status == 403, (bad, status)
        assert json.loads(payload)["ok"] is False
    pm = rs.PairingManager(rs.RemoteTokenStore())
    pm.issue_code()
    assert pm.verify_code("\uff11\uff12\uff13\uff14\uff15\uff16") is False
    assert pm.code_status("abc\u00e9") == "invalid"
    store = rs.RemoteTokenStore()
    assert store.validate("abc.9999999999.\u00e9") is False
    assert store.validate("abc.9999999999." + "0" * 64) is False


def test_pair_endpoint_rate_limited_429(remote_ro):
    client, _manager, _port = remote_ro
    # No code was issued, so every attempt is invalid (403) until the
    # per-IP pairing bucket (5 / 5 min) is exhausted -> 429.
    for _ in range(rs.PAIRING_RATE_CAPACITY):
        status, _headers, payload = client.req(
            "POST", "/api/remote/pair", {"code": "000000"})
        assert status == 403, payload
    status, _headers, payload = client.req(
        "POST", "/api/remote/pair", {"code": "000000"})
    assert status == 429
    assert json.loads(payload)["ok"] is False


# ---------------------------------------------------------------------------
# A2. QR secret-absence: address-only URL + QR payload, code never embedded
# ---------------------------------------------------------------------------

def test_pair_code_payload_is_address_only_and_qr_encodes_only_the_url(
        monkeypatch):
    canned = [
        {"kind": "lan", "address": "192.168.1.50", "hostname": "",
         "url": "http://192.168.1.50:8756/"},
        {"kind": "loopback", "address": "127.0.0.1", "hostname": "localhost",
         "url": "http://127.0.0.1:8756/"},
    ]
    monkeypatch.setattr(rs, "detect_addresses",
                        lambda *a, **k: [dict(e) for e in canned])
    manager = rs.RemoteManager(read_only=True)
    manager.configure_network(host="0.0.0.0", port=8756, scheme="http")
    status, payload = manager.handle_pair_code({}, lang="en")
    assert status == 200 and payload["ok"] is True

    code = payload["code"]
    assert re.fullmatch(r"\d{6}", code)

    # URLs are bare addresses: no query string, no pairing/secret parameters.
    for url in (payload["primary_url"], payload["manual_url"]):
        assert url.startswith(("http://", "https://")), url
        assert "?" not in url, url
        low = url.lower()
        for secret in ("pair=", "code=", "token", "csrf", "secret"):
            assert secret not in low, (url, secret)
        assert code not in url, url

    # The SVG is a plain address-only QR: no script, no code, generic label.
    svg = payload["qr_svg"]
    assert svg.startswith("<svg")
    low_svg = svg.lower()
    assert "<script" not in low_svg
    assert "pair=" not in low_svg
    assert code not in svg
    assert 'aria-label="QR code"' in svg   # no payload text in the markup

    # The painted modules decode EXACTLY to the address-only URL matrix.
    painted = _svg_modules(svg)
    expected = _matrix_points(qr_svg.qr_matrix(payload["primary_url"]))
    assert painted == expected

    # TLS guidance rides along in the payload.
    assert payload["tls"]["guidance"]


def test_pair_code_endpoint_live_server_is_address_only(remote_ro):
    client, manager, _port = remote_ro
    status, _headers, payload = client.req("POST", "/api/remote/pair-code", {})
    assert status == 200, payload
    body = json.loads(payload)
    code = body["code"]
    assert re.fullmatch(r"\d{6}", code)
    for url in (body["primary_url"], body["manual_url"]):
        assert url.startswith(("http://", "https://"))
        assert "?" not in url and "pair=" not in url.lower()
        assert code not in url
    assert body["qr_svg"].startswith("<svg")
    assert code not in body["qr_svg"]
    # every advertised address entry is itself an address-only URL
    for entry in body["addresses"]:
        assert entry["url"].startswith(("http://", "https://"))
        assert "?" not in entry["url"]
        assert code not in entry["url"]


# ---------------------------------------------------------------------------
# A3. address auto-detection (LAN / Tailscale / loopback semantics)
# ---------------------------------------------------------------------------

def test_detect_lan_addresses_returns_rfc1918_only(monkeypatch):
    resolved = [
        (2, 1, 6, "", ("192.168.1.20", 0)),
        (2, 1, 6, "", ("10.0.0.5", 0)),
        (2, 1, 6, "", ("172.31.9.9", 0)),
        (2, 1, 6, "", ("8.8.8.8", 0)),          # public: must be dropped
        (2, 1, 6, "", ("203.0.113.7", 0)),      # public: must be dropped
    ]
    monkeypatch.setattr(rs.socket, "getaddrinfo", lambda *a, **k: resolved)

    def _no_udp(*a, **k):
        raise OSError("no network in test")

    monkeypatch.setattr(rs.socket, "socket", _no_udp)
    entries = rs.detect_lan_addresses(8756, scheme="http", bind_host=None)
    addrs = [e["address"] for e in entries]
    assert addrs == ["10.0.0.5", "172.31.9.9", "192.168.1.20"]
    assert all(e["kind"] == "lan" for e in entries)
    assert all(e["url"] == f"http://{a}:8756/" for e, a in
               zip(entries, addrs))


def test_detect_lan_addresses_honours_concrete_bind(monkeypatch):
    monkeypatch.setattr(rs.socket, "getaddrinfo", lambda *a, **k: [])

    def _no_udp(*a, **k):
        raise OSError("no network in test")

    monkeypatch.setattr(rs.socket, "socket", _no_udp)
    entries = rs.detect_lan_addresses(9000, scheme="https",
                                      bind_host="192.168.1.50")
    assert entries[0]["address"] == "192.168.1.50"
    assert entries[0]["url"] == "https://192.168.1.50:9000/"


def test_detect_tailscale_addresses_uses_magicdns_and_private_ip(monkeypatch):
    monkeypatch.setattr(rs, "_tailscale_status", lambda: {
        "Self": {
            "TailscaleIPs": ["100.98.1.2", "fd7a:115c:a1e0::abcd"],
            "DNSName": "mybox.ts.net.",
        },
    })
    entries = rs.detect_tailscale_addresses(8756, scheme="https")
    assert len(entries) == 1
    entry = entries[0]
    assert entry["kind"] == "tailscale"
    assert entry["address"] == "100.98.1.2"          # IPv4 preferred
    assert entry["hostname"] == "mybox.ts.net"       # trailing dot stripped
    # Tailscale URLs use the MagicDNS name (needed for trusted HTTPS certs)
    assert entry["url"] == "https://mybox.ts.net:8756/"


def test_detect_tailscale_offline_hostname_fallback(monkeypatch):
    monkeypatch.setattr(rs, "_tailscale_status", lambda: {})
    monkeypatch.setattr(rs.socket, "gethostname", lambda: "box.ts.net")
    monkeypatch.setattr(
        rs.socket, "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("100.64.5.6", 0))])
    entries = rs.detect_tailscale_addresses(8756)
    assert len(entries) == 1
    assert entries[0]["address"] == "100.64.5.6"
    assert entries[0]["hostname"] == "box.ts.net"
    assert entries[0]["url"] == "http://box.ts.net:8756/"


def test_detect_addresses_kinds_and_loopback_bind(monkeypatch):
    # A loopback bind advertises loopback ONLY (never a misleading LAN URL).
    entries = rs.detect_addresses(8756, scheme="http", bind_host="127.0.0.1")
    assert [e["kind"] for e in entries] == ["loopback"]
    assert entries[0]["address"] == "127.0.0.1"
    assert rs.detect_addresses(8756, bind_host="::1",
                               include_loopback=False) == []

    # A concrete non-loopback bind advertises that address (+ loopback).
    entries = rs.detect_addresses(8756, scheme="http",
                                  bind_host="192.168.1.50")
    assert [(e["kind"], e["address"]) for e in entries] == [
        ("lan", "192.168.1.50"), ("loopback", "127.0.0.1")]

    # A Tailscale bind is advertised as such.
    entries = rs.detect_addresses(8756, scheme="http",
                                  bind_host="100.98.1.2")
    assert entries[0]["kind"] == "tailscale"

    # Wildcard bind: lan + tailscale + loopback.
    monkeypatch.setattr(
        rs, "detect_lan_addresses",
        lambda port, **k: [{"kind": "lan", "address": "192.168.1.5",
                            "hostname": "", "url": "http://192.168.1.5:8756/"}])
    monkeypatch.setattr(
        rs, "detect_tailscale_addresses",
        lambda port, **k: [{"kind": "tailscale", "address": "100.98.1.2",
                            "hostname": "box.ts.net",
                            "url": "http://box.ts.net:8756/"}])
    entries = rs.detect_addresses(8756, bind_host="0.0.0.0")
    kinds = [e["kind"] for e in entries]
    assert kinds == ["lan", "tailscale", "loopback"]
    entries = rs.detect_addresses(8756, bind_host="0.0.0.0",
                                  include_loopback=False)
    assert [e["kind"] for e in entries] == ["lan", "tailscale"]


def test_select_primary_url_prefers_lan_then_tailscale_then_loopback():
    entries = [
        {"kind": "loopback", "address": "127.0.0.1", "hostname": "localhost",
         "url": "http://127.0.0.1:8756/"},
        {"kind": "tailscale", "address": "100.98.1.2", "hostname": "b.ts.net",
         "url": "http://b.ts.net:8756/"},
        {"kind": "lan", "address": "192.168.1.5", "hostname": "",
         "url": "http://192.168.1.5:8756/"},
    ]
    assert rs.select_primary_url(entries) == "http://192.168.1.5:8756/"
    # A concrete bind matches its own entry first.
    assert rs.select_primary_url(entries, bind_host="100.98.1.2") == \
        "http://b.ts.net:8756/"
    assert rs.select_primary_url([]) == ""


# ---------------------------------------------------------------------------
# A4. devices: list, one-click revoke kills immediately, loopback-only admin
# ---------------------------------------------------------------------------

def test_devices_list_revoke_and_status_reflect_active_count(remote_ro):
    client, manager, _port = remote_ro
    first = _pair(client, manager, name="phone")
    second = _pair(client, manager, name="tablet")
    id1, id2 = first["device_id"], second["device_id"]
    assert id1 and id2 and id1 != id2

    status, _headers, payload = client.req("GET", "/api/remote/devices")
    assert status == 200
    body = json.loads(payload)
    assert body["ok"] is True and body["read_only"] is True
    assert body["active_count"] == 2
    names = {d.get("name") for d in body["devices"]}
    assert {"phone", "tablet"} <= names
    assert all(d["read_only"] is True for d in body["devices"])

    # One-click revoke kills the device immediately.
    status, _headers, payload = client.req(
        "POST", "/api/remote/revoke-device", {"device_id": id1})
    assert status == 200 and json.loads(payload)["revoked"] is True

    # The revoked token is dead ...
    status, _headers, _payload = client.req(
        "GET", "/api/remote/status", headers=_auth_headers(first["token"]))
    assert status == 401
    # ... while the other device keeps working.
    status, _headers, payload = client.req(
        "GET", "/api/remote/status", headers=_auth_headers(second["token"]))
    assert status == 200
    status_body = json.loads(payload)
    assert status_body["paired_devices"] == 1
    assert status_body["devices_active"] == 1

    # The device registry reflects the revocation honestly.
    status, _headers, payload = client.req("GET", "/api/remote/devices")
    body = json.loads(payload)
    dev1 = next(d for d in body["devices"] if d["id"] == id1)
    dev2 = next(d for d in body["devices"] if d["id"] == id2)
    assert dev1["revoked"] is True and dev1["active"] is False
    assert dev2["revoked"] is False and dev2["active"] is True
    assert body["active_count"] == 1

    # Honest errors: unknown device 404, missing id 400.
    status, _headers, _payload = client.req(
        "POST", "/api/remote/revoke-device", {"device_id": "nope"})
    assert status == 404
    status, _headers, _payload = client.req(
        "POST", "/api/remote/revoke-device", {})
    assert status == 400


def test_management_endpoints_are_loopback_only():
    manager = rs.RemoteManager(read_only=True)
    issued = manager.pairing.pair(manager.pairing.issue_code())
    for path in ("/api/remote/pair-code", "/api/remote/devices",
                 "/api/remote/revoke-device"):
        # Even WITH a valid bearer token, a remote client cannot manage.
        remote = _FakeHandler(path, ip="192.168.1.50",
                              headers=_auth_headers(issued["token"]))
        status, body = manager.guard(remote, "GET")
        assert status == 403, (path, status)
        assert "local machine" in body["detail"]
        # Loopback gets through without a token (host-local admin).
        local = _FakeHandler(path)
        assert manager.guard(local, "GET") is None
        assert getattr(manager._local, "local_admin", False) is True
    # Non-loopback clients may still READ the API normally.
    api = _FakeHandler("/api/state", ip="192.168.1.50",
                       headers=_auth_headers(issued["token"]))
    assert manager.guard(api, "GET") is None


# ---------------------------------------------------------------------------
# A5. STRICT view-only negative controls
# ---------------------------------------------------------------------------

def test_viewonly_permission_post_403_and_waiter_not_decided(remote_ro):
    client, manager, _port = remote_ro
    issued = _pair(client, manager)
    headers = _auth_headers(issued["token"], issued["csrf"])

    # Park a real GUI permission waiter.
    result: dict = {}

    def worker():
        ok, detail = gui_core.STATE.request_permission({
            "category": "shell",
            "action_summary": "Run command: `echo viewonly`",
            "detail": "echo viewonly",
            "key": "echo viewonly",
        })
        result.update(ok=ok, detail=detail)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    deadline = time.monotonic() + 5.0
    pending = None
    while time.monotonic() < deadline:
        pending = gui_core.STATE.pending_permission
        if pending:
            break
        time.sleep(0.02)
    assert pending and pending.get("id"), "permission request never parked"
    pid = pending["id"]
    try:
        # Direct API call with a VALID bearer + CSRF: still refused.
        status, _headers, payload = client.req(
            "POST", "/api/remote/permission",
            {"id": pid, "decision": "allow_once"}, headers=headers)
        assert status == 403, (status, payload)
        assert "permission responses are disabled" in \
            json.loads(payload)["detail"]
        # The parked waiter is NOT decided/resolved by the refusal.
        time.sleep(0.3)
        assert t.is_alive(), "view-only refusal must not resolve the waiter"
        assert result == {}
        current = gui_core.STATE.pending_permission
        assert current and current.get("id") == pid
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


def test_viewonly_direct_handle_permission_403():
    manager = rs.RemoteManager(read_only=True)
    status, body = manager.handle_permission(
        {"request_id": "req-1", "decision": "allow"})
    assert status == 403
    assert "read-only" in body["detail"]
    # ... and with no broker at all the write-mode path still fails closed.
    manager2 = rs.RemoteManager(read_only=False)
    # (read_only=False with request_id missing -> honest 400, not a bypass)
    status, body = manager2.handle_permission({})
    assert status == 400


def test_viewonly_mutating_routes_all_403(remote_ro):
    client, manager, _port = remote_ro
    issued = _pair(client, manager)
    headers = _auth_headers(issued["token"], issued["csrf"])
    mutations = [
        ("POST", "/api/settings/theme", {"theme": "slate"}),
        ("POST", "/api/runner/exec", {"command": ["echo", "hi"]}),
        ("POST", "/api/git/commit", {"message": "nope"}),
        ("POST", "/api/project", {"path": "/tmp/whatever"}),
        ("POST", "/api/run", {"mode": "task", "text": "x"}),
        ("PUT", "/api/settings", {}),
        ("PATCH", "/api/settings", {}),
        ("DELETE", "/api/settings", {}),
    ]
    for method, path, body in mutations:
        status, _headers, payload = client.req(method, path, body,
                                               headers=headers)
        assert status == 403, (method, path, status, payload)
        assert "read-only" in json.loads(payload)["detail"], (method, path)


def test_viewonly_allows_only_self_revocation(remote_ro):
    client, manager, _port = remote_ro
    issued = _pair(client, manager)
    headers = _auth_headers(issued["token"], issued["csrf"])
    # Revoking its OWN token is the one mutation a read-only session keeps.
    status, _headers, payload = client.req(
        "POST", "/api/remote/revoke", {}, headers=headers)
    assert status == 200 and json.loads(payload)["revoked"] is True
    status, _headers, _payload = client.req(
        "GET", "/api/remote/status", headers=headers)
    assert status == 401


def test_remote_write_permission_path_still_works():
    """Negative control for the read-only gate: with ``--remote-write``
    (read_only=False) the permission decision path still resolves a parked
    waiter through the real broker."""
    manager = rs.RemoteManager(read_only=False)
    issued = manager.pairing.pair(manager.pairing.issue_code(),
                                  device_name="writer")
    assert issued is not None

    result: dict = {}

    def worker():
        ok, detail = gui_core.STATE.request_permission({
            "category": "shell",
            "action_summary": "Run command: `echo write`",
            "detail": "echo write",
            "key": "echo write",
        })
        result.update(ok=ok, detail=detail)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    deadline = time.monotonic() + 5.0
    pending = None
    while time.monotonic() < deadline:
        pending = gui_core.STATE.pending_permission
        if pending:
            break
        time.sleep(0.02)
    assert pending and pending.get("id")
    pid = pending["id"]
    try:
        status, body = manager.handle_permission(
            {"request_id": pid, "decision": "allow_once"})
        assert status == 200, body
        assert body["decided"] == "allow_once"
        t.join(timeout=5)
        assert not t.is_alive()
        assert result.get("ok") is True
    finally:
        if t.is_alive():
            gui_core.STATE.decide_permission(pid, "deny")
        t.join(5)


# ---------------------------------------------------------------------------
# A6. CLI: parser, _cmd_remote actions, QR file, exit codes, serve honesty
# ---------------------------------------------------------------------------

def test_cli_parser_remote_and_serve_qr_out():
    parser = build_parser(lang="en")
    ns = parser.parse_args(["remote", "pair"])
    assert ns.cmd == "remote" and ns.action == "pair"
    ns = parser.parse_args(["remote", "devices"])
    assert ns.action == "devices"
    ns = parser.parse_args(["remote", "revoke", "DEV1",
                            "--url", "http://10.0.0.5:8756", "--json"])
    assert ns.action == "revoke" and ns.device_id == "DEV1"
    assert ns.url == "http://10.0.0.5:8756" and ns.json is True
    ns = parser.parse_args(["remote", "revoke", "--all"])
    assert ns.all is True
    ns = parser.parse_args(["remote", "pair", "--qr-out", "/tmp/q.svg",
                            "--name", "phone", "--json"])
    assert ns.qr_out == "/tmp/q.svg" and ns.name == "phone"
    ns = parser.parse_args(["serve", "--qr-out", "out.svg"])
    assert ns.cmd == "serve" and ns.qr_out == "out.svg"
    # registry wiring
    from pedacito.cli import registry
    assert registry.COMMAND_HANDLERS["remote"] == ("cmd_ops", "_cmd_remote")
    assert "remote" in registry.LIGHT_COMMANDS


def _remote_args(argv):
    return build_parser(lang="en").parse_args(argv)


def test_cmd_remote_pair_writes_address_only_qr_and_no_code_in_url(
        monkeypatch, tmp_path, capsys):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8" '
           'viewBox="0 0 8 8"><path d="M0 0h8v8h-8z" fill="#000"/></svg>')
    payload = {
        "ok": True, "code": "482913", "expires_in": 300, "ttl_s": 300,
        "addresses": [{"kind": "lan", "address": "192.168.1.5",
                       "hostname": "", "url": "http://192.168.1.5:8756/"}],
        "primary_url": "http://192.168.1.5:8756/",
        "manual_url": "http://192.168.1.5:8756/",
        "qr_svg": svg, "read_only": True,
        "tls": {"enabled": False, "guidance": "Use a trusted certificate."},
    }
    calls = []

    def fake(base_url, method, path, body=None, *, timeout=5.0):
        calls.append((base_url, method, path, body))
        assert path == "/api/remote/pair-code"
        return 200, payload

    monkeypatch.setattr(remote_connect, "remote_request", fake)
    qr = tmp_path / "sub" / "pair.svg"
    rc = cmd_ops._cmd_remote(_remote_args(
        ["remote", "pair", "--url", "http://192.168.1.5:8756",
         "--qr-out", str(qr)]))
    out = capsys.readouterr().out
    assert rc == 0
    assert calls and calls[0][0] == "http://192.168.1.5:8756"
    assert qr.exists() and qr.read_text(encoding="utf-8") == svg
    assert "482913" not in qr.read_text(encoding="utf-8")
    assert "pairing code: 482913" in out
    assert "address: http://192.168.1.5:8756/" in out
    assert "?pair=" not in out


def test_cmd_remote_pair_failure_and_connect_error_exit_codes(monkeypatch,
                                                              capsys):
    def refused(base_url, method, path, body=None, *, timeout=5.0):
        return 403, {"ok": False, "detail":
                     "pairing and device management is only available "
                     "from the local machine"}

    monkeypatch.setattr(remote_connect, "remote_request", refused)
    rc = cmd_ops._cmd_remote(_remote_args(["remote", "pair"]))
    assert rc == 1
    assert "remote pair failed" in capsys.readouterr().err

    def unreachable(base_url, method, path, body=None, *, timeout=5.0):
        raise remote_connect.ConnectError(
            "no remote workspace server reachable at http://127.0.0.1:1")

    monkeypatch.setattr(remote_connect, "remote_request", unreachable)
    rc = cmd_ops._cmd_remote(_remote_args(
        ["remote", "pair", "--url", "http://127.0.0.1:1"]))
    assert rc == 2
    assert "no remote workspace server" in capsys.readouterr().err


def test_cmd_remote_devices_and_revoke(monkeypatch, capsys):
    calls = []
    devices = {"ok": True, "active_count": 1, "devices": [
        {"id": "d1", "name": "phone", "active": True, "revoked": False,
         "read_only": True, "last_seen": 1, "expires_at": 2},
        {"id": "d2", "name": "tablet", "active": False, "revoked": True,
         "read_only": True, "last_seen": 1, "expires_at": 2},
    ]}

    def fake(base_url, method, path, body=None, *, timeout=5.0):
        calls.append((method, path, body))
        if path == "/api/remote/devices":
            return 200, devices
        if path == "/api/remote/revoke-device":
            return 200, {"ok": True, "revoked": True,
                         "device_id": (body or {}).get("device_id")}
        return 404, {"ok": False}

    monkeypatch.setattr(remote_connect, "remote_request", fake)

    rc = cmd_ops._cmd_remote(_remote_args(["remote", "devices"]))
    out = capsys.readouterr().out
    assert rc == 0 and "phone" in out and "d1" in out

    rc = cmd_ops._cmd_remote(_remote_args(["remote", "revoke", "d1"]))
    assert rc == 0
    assert ("POST", "/api/remote/revoke-device", {"device_id": "d1"}) \
        in calls

    calls.clear()
    rc = cmd_ops._cmd_remote(_remote_args(["remote", "revoke", "--all"]))
    out = capsys.readouterr().out
    assert rc == 0
    # one listing + one revoke per ACTIVE device only
    assert sum(1 for m, p, _ in calls if p == "/api/remote/revoke-device") \
        == 1
    assert "Revoked 1 active device" in out

    # revoke without an id and without --all is a usage error (exit 2)
    rc = cmd_ops._cmd_remote(_remote_args(["remote", "revoke"]))
    assert rc == 2
    assert "DEVICE_ID" in capsys.readouterr().err


def test_cmd_remote_json_output(monkeypatch, capsys):
    payload = {"ok": True, "code": "123456", "expires_in": 300,
               "addresses": [], "primary_url": "http://127.0.0.1:8756/",
               "manual_url": "http://127.0.0.1:8756/", "qr_svg": "<svg/>",
               "read_only": True, "tls": {"guidance": ""}}
    monkeypatch.setattr(remote_connect, "remote_request",
                        lambda *a, **k: (200, payload))
    rc = cmd_ops._cmd_remote(_remote_args(["remote", "pair", "--json"]))
    assert rc == 0
    emitted = json.loads(capsys.readouterr().out)
    assert emitted["code"] == "123456" and emitted["ok"] is True


def test_cmd_remote_pair_against_real_loopback_server(remote_ro, tmp_path,
                                                     capsys):
    _client, _manager, port = remote_ro
    qr = tmp_path / "pair.svg"
    rc = cmd_ops._cmd_remote(_remote_args(
        ["remote", "pair", "--url", f"http://127.0.0.1:{port}",
         "--qr-out", str(qr)]))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert qr.exists()
    svg = qr.read_text(encoding="utf-8")
    assert svg.startswith("<svg") and "<script" not in svg.lower()
    m = re.search(r"pairing code: (\d{6})", out)
    assert m, out
    code = m.group(1)
    # The QR/URL payload never carries the code.
    assert code not in svg
    addr_line = next(ln for ln in out.splitlines()
                     if ln.startswith("address: "))
    assert addr_line.split("address: ", 1)[1].startswith("http")
    assert "?" not in addr_line and "pair=" not in addr_line.lower()


def test_serve_never_emits_pair_query_in_urls():
    src = inspect.getsource(rs.run_remote)
    assert "?pair=" not in src
    assert "qr_out" in src
    assert "pairing code:" in src          # code announced on its own line
    serve_src = inspect.getsource(cmd_ops._cmd_serve)
    assert "?pair=" not in serve_src
    assert "qr_out" in serve_src           # serve forwards --qr-out


# ---------------------------------------------------------------------------
# A7. honest TLS guidance (EN/ES), never a warning bypass
# ---------------------------------------------------------------------------

_BYPASS_PHRASES = (
    "ignore the warning", "click through", "continue anyway",
    "proceed anyway", "accept the risk", "acknowledge the risk",
    "you can ignore", "puedes ignorar", "ignora la advertencia",
    "ignoriert", "fortsetzen", "continua de todos modos",
)


def test_tls_guidance_en_es_is_honest_and_never_advises_bypass():
    en = rs.tls_guidance_text("en")
    es = rs.tls_guidance_text("es")
    assert "certificate" in en.lower() and "mkcert" in en \
        and "tailscale" in en.lower()
    assert "certificado" in es.lower() and "mkcert" in es \
        and "tailscale" in es.lower()
    # explicit anti-bypass directives
    assert "Do not continue past that warning" in en
    assert "No contin\u00faes tras esa advertencia" in es
    for text in (en, es):
        low = text.lower()
        for phrase in _BYPASS_PHRASES:
            assert phrase not in low, (phrase, text[:120])


def test_tls_guidance_present_in_every_locale_and_pair_payload():
    for code in UI_CODES:
        text = i18n.t("gui.remote.tls_guidance", lang=code)
        assert text and text != "gui.remote.tls_guidance", code
    manager = rs.RemoteManager(read_only=True)
    manager.configure_network(host="127.0.0.1", port=8756, scheme="http")
    _status, en_payload = manager.handle_pair_code({}, lang="en")
    _status, es_payload = manager.handle_pair_code({}, lang="es")
    assert en_payload["tls"]["guidance"]
    assert "certificate" in es_payload["tls"]["guidance"].lower() or \
        "certificado" in es_payload["tls"]["guidance"].lower()
    assert es_payload["tls"]["lang"] == "es"


# ---------------------------------------------------------------------------
# B8. Pair Phone wiring: menu + palette, DOM ids, sanitization, Invariant 7
# ---------------------------------------------------------------------------

def test_pair_phone_wired_into_menu_and_palette_only():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    palette = (STATIC / "views" / "palette.js").read_text(encoding="utf-8")
    assert "gui.menu.pair_phone" in app
    assert "gui.menu.pair_phone_title" in app
    assert "openPairPhoneModal" in app
    # The menu item lives INSIDE an open <${Menu}> block (never the default
    # screen): htm closes components with <//>, and no close may sit between
    # the opening tag and the item.
    idx = app.index("gui.menu.pair_phone")
    open_idx = app.rfind("<${Menu}", 0, idx)
    assert open_idx != -1
    assert app.find("<//>", open_idx, idx) == -1
    # Command palette entry runs the same modal.
    assert "act-pair-phone" in palette
    assert "gui.palette.pair_phone" in palette
    assert "run: openPairPhoneModal" in palette
    # Invariant 7: no Pair Phone button on the default screen / index.html.
    index_html = (STATIC / "index.html").read_text(encoding="utf-8").lower()
    assert "pair" not in index_html


def test_pair_phone_modal_dom_ids_and_qr_sanitization():
    mob = (STATIC / "views" / "mobile.js").read_text(encoding="utf-8")
    for dom_id in ("pairPhoneStatus", "pairPhoneQr", "pairPhoneManualUrl",
                   "pairPhoneCode", "pairPhoneCountdown", "pairPhoneDevices",
                   "pairPhoneCopyBtn", "pairPhoneNewCode", "pairPhoneRefresh",
                   "pairPhoneTlsNote", "pairCodeInput", "pairCodeNote",
                   "mobilePairCodeBtn", "mobileShell", "mobileTabbar",
                   "mobileStateBanner"):
        assert dom_id in mob, dom_id
    # QR sanitization: dangerous elements rejected, on* handlers and
    # javascript: hrefs stripped, size-capped.
    assert "function safeQrNode" in mob
    assert "script, foreignObject, iframe, object, embed, use, animate, set" \
        in mob
    assert "indexOf('on') === 0" in mob
    assert "javascript:" in mob
    assert "200000" in mob                     # size cap
    # Countdown cleanup on modal close.
    assert "stopTimer" in mob and "clearInterval" in mob
    assert re.search(r"onClose:\s*\(\)\s*=>\s*\{\s*stopTimer\(\)", mob)
    # One-click device revoke uses the management endpoint.
    assert "'/api/remote/revoke-device'" in mob
    # A paired companion never sees host admin controls.
    assert "remote_client_note" in mob


def test_mobile_module_imports_resolve():
    ws = (STATIC / "views" / "workspace.js").read_text(encoding="utf-8")
    dialogs = (STATIC / "views" / "dialogs.js").read_text(encoding="utf-8")
    mob = (STATIC / "views" / "mobile.js").read_text(encoding="utf-8")
    assert "handleTablistKeyDown" in ws and "liveTelemetryOf" in ws
    assert "copyText" in dialogs
    assert "from './workspace.js'" in mob
    assert "from './dialogs.js'" in mob


# ---------------------------------------------------------------------------
# B9. mobile views: GET-only + explicit pairing POSTs, a11y, manifest, SW
# ---------------------------------------------------------------------------

def test_mobile_views_use_get_only_plus_three_pairing_posts():
    mob = (STATIC / "views" / "mobile.js").read_text(encoding="utf-8")
    paths = re.findall(r"PDC\.api\(\s*'([^']+)'", mob)
    assert paths, "mobile.js issues no API calls?"
    allowed = {"/api/inbox", "/api/inbox/detail", "/api/review",
               "/api/state", "/api/remote/pair-code", "/api/remote/pair",
               "/api/remote/devices", "/api/remote/revoke-device"}
    for p in paths:
        base = p.split("?", 1)[0]
        assert base in allowed, p
    forbidden = ("/api/chat", "/api/ask", "/api/runner", "/api/run",
                 "/api/model", "/api/completions", "/api/generate",
                 "/api/agents", "/api/sessions")
    for p in paths:
        for bad in forbidden:
            assert not p.startswith(bad), (p, bad)
    # POSTs (a body argument) are exactly the three explicit pairing actions.
    posts = set(re.findall(r"PDC\.api\(\s*'([^']+)'\s*,\s*\{", mob))
    assert posts == {"/api/remote/pair-code", "/api/remote/pair",
                     "/api/remote/revoke-device"}, posts


def test_mobile_inbox_inherits_silence_by_default_and_readonly_contract():
    mob = (STATIC / "views" / "mobile.js").read_text(encoding="utf-8")
    # The module header documents the read-only / zero-model-call contract.
    head = mob[:1200]
    assert "Read-only by contract" in head
    assert "never touch model/runner/chat endpoints" in head
    # Inbox categories come from the WP-9902 /api/inbox snapshot.
    for cat in ("blocked", "approvals", "agents", "results"):
        assert f"'{cat}'" in mob, cat
    assert "inbox.requirements" in mob
    # The WP-9902 server route exists and the silence-by-default posture is
    # a real shipped contract (supervision notification gating).
    sessions_routes = (ROOT / "pedacito" / "gui" / "routes" / "sessions.py")
    assert '@get("/api/inbox")' in \
        sessions_routes.read_text(encoding="utf-8")
    assert "SILENCE_BY_DEFAULT" in supervision.__dict__ or \
        hasattr(supervision, "SILENCE_BY_DEFAULT") or \
        "silence_by_default" in inspect.getsource(supervision)


def test_mobile_css_touch_targets_safe_area_and_aria():
    css = (STATIC / "styles" / "components.css").read_text(encoding="utf-8")
    assert re.search(r"\.mobile-btn\s*\{[^}]*min-height:\s*44px", css)
    assert re.search(r"\.mobile-btn\s*\{[^}]*min-width:\s*44px", css)
    assert re.search(r"\.mobile-tab\s*\{[^}]*min-height:\s*4[48]px", css)
    for inset in ("top", "right", "bottom", "left"):
        assert f"env(safe-area-inset-{inset})" in css, inset
    mob = (STATIC / "views" / "mobile.js").read_text(encoding="utf-8")
    assert 'role="tablist"' in mob
    assert "aria-selected" in mob
    assert 'aria-label' in mob


def test_manifest_is_valid_with_mobile_shortcuts():
    man = json.loads((STATIC / "manifest.webmanifest")
                     .read_text(encoding="utf-8"))
    assert man["start_url"] == "/" and man["scope"] == "/"
    assert "standalone" in man.get("display_override", [])
    shortcuts = man.get("shortcuts") or []
    assert shortcuts
    urls = {s.get("url") for s in shortcuts}
    assert "/?view=mobile" in urls
    assert any("tab=review" in u for u in urls)
    assert man.get("icons")


def test_sw_version_0910_shell_and_never_caches_sensitive_paths():
    from pedacito import __version__
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert f"const PED_VERSION = '{__version__}';" in sw
    assert "'/views/mobile.js'" in sw
    assert "'/static/views/mobile.js'" in sw
    # Sensitive/volatile paths are never served from or written to Cache.
    assert "url.pathname.startsWith('/api/')" in sw
    assert "url.pathname.startsWith('/preview/')" in sw
    assert "url.pathname === '/events'" in sw
    # Same-origin + no-query gate (a `/?pair=` landing never persists).
    assert "url.origin !== self.location.origin || url.search" in sw
    assert "SHELL.includes(url.pathname)" in sw


# ---------------------------------------------------------------------------
# B10. real Chromium mobile viewports (375x812 portrait / 812x375 landscape)
# ---------------------------------------------------------------------------

def _open_page(p, width, height):
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": width, "height": height})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    return browser, page, errors


@requires_pw
def test_mobile_viewports_tabs_switch_and_no_horizontal_overflow(remote_ro):
    from playwright.sync_api import sync_playwright

    _client, _manager, port = remote_ro
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        for width, height in ((375, 812), (812, 375)):
            browser, page, errors = _open_page(p, width, height)
            try:
                page.goto(base + "/", wait_until="domcontentloaded",
                          timeout=20000)
                page.wait_for_function("() => window.PDC && PDC.api",
                                       timeout=20000)
                page.wait_for_selector("#mobileShell", timeout=15000)
                assert page.evaluate(
                    "() => document.body.dataset.mobileUi") == "1"
                # Each focused view switches with honest aria-selected.
                for tab in ("inbox", "session", "review"):
                    page.click(f"#mobileTab-{tab}")
                    page.wait_for_function(
                        "(t) => document.getElementById('mobileTab-' + t)"
                        ".getAttribute('aria-selected') === 'true'",
                        arg=tab, timeout=8000)
                assert page.locator("#mobileTabbar [role=tab]").count() == 3
                # No horizontal overflow at either orientation.
                scroll_w = page.evaluate(
                    "() => document.scrollingElement.scrollWidth")
                assert scroll_w <= width + 1, \
                    f"overflow at {width}x{height}: {scroll_w}"
                assert not errors, errors
            finally:
                browser.close()


@requires_pw
def test_pair_phone_modal_renders_address_only_qr_and_countdown(remote_ro):
    from playwright.sync_api import sync_playwright

    _client, _manager, port = remote_ro
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        browser, page, errors = _open_page(p, 375, 812)
        try:
            page.goto(base + "/", wait_until="domcontentloaded",
                      timeout=20000)
            page.wait_for_function("() => window.PDC && PDC.api",
                                   timeout=20000)
            page.wait_for_selector("#mobileShell", timeout=15000)
            page.evaluate(
                "() => import('/static/views/mobile.js')"
                ".then((m) => m.openPairPhoneModal())")
            page.wait_for_selector("#pairPhoneCode", timeout=10000)
            page.wait_for_function(
                "() => /^\\d{6}$/.test(document.getElementById"
                "('pairPhoneCode').textContent.trim())", timeout=10000)
            code = page.inner_text("#pairPhoneCode").strip()
            # QR renders as a sanitized SVG element (no script inside).
            page.wait_for_selector("#pairPhoneQr svg", timeout=10000)
            assert page.locator("#pairPhoneQr script").count() == 0
            # Manual URL is address-only: no query, no code anywhere.
            url_val = page.input_value("#pairPhoneManualUrl")
            assert url_val.startswith("http")
            assert "?" not in url_val and "pair=" not in url_val.lower()
            assert code not in url_val
            # Countdown shows mm:ss.
            page.wait_for_function(
                "() => document.getElementById('pairPhoneCountdown')"
                ".textContent.includes(':')", timeout=8000)
            # Devices list loaded (empty => friendly hint).
            page.wait_for_function(
                "() => document.getElementById('pairPhoneDevices')"
                ".textContent.length > 0", timeout=10000)
            assert page.locator("#pairPhoneNewCode").count() == 1
            assert page.locator("#pairPhoneRefresh").count() == 1
            assert page.locator("#pairPhoneCopyBtn").count() == 1
            # New code re-issues a different code without closing the modal.
            page.click("#pairPhoneNewCode")
            page.wait_for_function(
                "(c) => document.getElementById('pairPhoneCode')"
                ".textContent.trim() !== c", arg=code, timeout=10000)
            # Close clears the countdown timer cleanly.
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            assert not errors, errors
        finally:
            browser.close()


@requires_pw
def test_mobile_refresh_makes_zero_model_calls(remote_ro):
    from playwright.sync_api import sync_playwright

    _client, _manager, port = remote_ro
    base = f"http://127.0.0.1:{port}"
    model_markers = ("/api/chat", "/api/ask", "/api/runner", "/api/run",
                     "/api/model", "/api/completions", "/api/generate")
    pairing_posts = ("/api/remote/pair-code", "/api/remote/pair",
                     "/api/remote/revoke-device")
    with sync_playwright() as p:
        browser, page, errors = _open_page(p, 375, 812)
        requests: list = []
        page.on("request",
                lambda r: requests.append((r.method, r.url)))
        try:
            page.goto(base + "/", wait_until="domcontentloaded",
                      timeout=20000)
            page.wait_for_function("() => window.PDC && PDC.api",
                                   timeout=20000)
            page.wait_for_selector("#mobileShell", timeout=15000)
            # Cycle every tab + refresh: only read endpoints may fire.
            for tab in ("session", "review", "inbox"):
                page.click(f"#mobileTab-{tab}")
                page.wait_for_timeout(400)
            page.click("#mobileRefresh")
            page.wait_for_timeout(600)
            seen_paths = set()
            for method, url in requests:
                path = urlparse(url).path
                seen_paths.add(path)
                assert not any(path.startswith(m) for m in model_markers), \
                    (method, url)
                if method not in ("GET", "HEAD"):
                    assert path in pairing_posts, (method, url)
            # The mobile data endpoints were actually exercised.
            assert seen_paths & {"/api/inbox", "/api/review",
                                 "/api/state"}, sorted(seen_paths)
            assert not errors, errors
        finally:
            browser.close()


@requires_pw
def test_phone_side_pairing_stays_strictly_view_only(remote_ro):
    from playwright.sync_api import sync_playwright

    client, manager, port = remote_ro
    code = manager.pairing.issue_code()
    base = f"http://127.0.0.1:{port}"
    with sync_playwright() as p:
        browser, page, errors = _open_page(p, 375, 812)
        try:
            page.goto(base + "/?pair=" + code, wait_until="domcontentloaded",
                      timeout=20000)
            page.wait_for_function(
                "() => window.PDC && PDC.remote && "
                "(PDC.remote.token || PDC.remote.csrf)", timeout=20000)
            # The paired companion can read (GET) normally.
            read_status = page.evaluate(
                "async () => (await PDC.api('/api/inbox'))._status")
            assert read_status in (200, 404), read_status
            # Mutations with the SAME token are refused by the read-only
            # gate -- including after a client-only "desktop view" switch.
            run_res = page.evaluate(
                """async () => {
                    const j = await PDC.api('/api/run',
                        { mode: 'task', text: 'x' });
                    return { status: j._status, detail: j.detail || '' };
                }""")
            assert run_res["status"] == 403 and "read-only" in \
                run_res["detail"], run_res
            perm_res = page.evaluate(
                """async () => {
                    const j = await PDC.api('/api/remote/permission',
                        { id: 'x', decision: 'allow' });
                    return { status: j._status, detail: j.detail || '' };
                }""")
            assert perm_res["status"] == 403 and "permission" in \
                perm_res["detail"], perm_res
            # Switching to the desktop view is client-side only: the same
            # token still cannot mutate anything.
            page.evaluate(
                "() => import('/static/views/mobile.js')"
                ".then((m) => m.setViewModePref('desktop'))")
            page.wait_for_timeout(400)
            run_res2 = page.evaluate(
                """async () => {
                    const j = await PDC.api('/api/git/commit',
                        { message: 'x' });
                    return { status: j._status, detail: j.detail || '' };
                }""")
            assert run_res2["status"] == 403 and "read-only" in \
                run_res2["detail"], run_res2
            assert not errors, errors
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# C11. spec/webcheck regressions: JS optional params + Service Worker globals
# ---------------------------------------------------------------------------

def test_webcheck_js_globals_include_service_worker_names():
    from pedacito import webcheck
    for name in ("caches", "clients", "self", "registration"):
        assert name in webcheck.JS_GLOBAL_NAMES, name


def test_frontend_contracts_no_false_positives_on_slice_2b_files():
    from pedacito import spec
    errs = spec.verify_frontend_contracts(
        STATIC, ["views/mobile.js", "views/palette.js", "sw.js",
                 "views/workspace.js", "views/dialogs.js"])
    assert errs == [], errs
    cross = spec.verify_cross_file_contracts(
        STATIC, ["app.js", "views/mobile.js", "views/palette.js"])
    assert cross == [], cross


def test_app_js_optional_param_calls_are_not_flagged():
    from pedacito import spec
    errs = spec.verify_frontend_contracts(
        STATIC, ["app.js", "views/workspace.js"])
    # The only app.js findings may be pre-existing DOM-id diagnostics
    # (FrontendContractError on '#path'); the arity gate ("ContractError ...
    # expects N argument(s)") and the SW-globals gate must stay silent for
    # swapTranscript()/refreshState()/handleTablistKeyDown()/loadFiles()/
    # openCutover()/caches.
    for e in errs:
        assert not e.startswith("ContractError"), e
        assert "argument(s)" not in e, e
        assert "caches" not in e and "clients" not in e, e


def test_synthetic_optional_vs_required_param_contract(tmp_path):
    from pedacito import spec
    (tmp_path / "index.html").write_text(
        '<!doctype html><script type="module" src="src/main.js"></script>',
        encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "helpers.js").write_text(
        "export function loadFiles(force) { if (!force) force = false;"
        " return force; }\n"
        "export function refreshState(opts) { if (!opts) opts = {};"
        " return opts; }\n"
        "export function swapTranscript(a, b) { if (!b) b = 0;"
        " return a + b; }\n"
        "export function needArg(x) { return x.value; }\n", encoding="utf-8")
    (tmp_path / "src" / "main.js").write_text(
        "import { loadFiles, refreshState, swapTranscript, needArg }"
        " from './helpers.js';\n"
        "loadFiles();\nrefreshState();\nswapTranscript(1);\n"
        "needArg();\n", encoding="utf-8")
    errs = spec.verify_frontend_contracts(tmp_path, None)
    # Guarded/defaulted trailing params called with fewer args: accepted.
    arity = [e for e in errs if "argument(s)" in e]
    assert len(arity) == 1, errs
    # A truly required argument still gets flagged.
    assert "needArg" in arity[0] and "expects exactly 1" in arity[0]


def test_synthetic_service_worker_globals_clean(tmp_path):
    from pedacito import webcheck
    (tmp_path / "index.html").write_text(
        '<!doctype html><script src="sw.js"></script>', encoding="utf-8")
    (tmp_path / "sw.js").write_text(
        "const CACHE = 'shell-1';\n"
        "self.addEventListener('install', (e) => { e.waitUntil(precache());"
        " });\n"
        "async function precache() { const c = await caches.open(CACHE); }\n"
        "self.addEventListener('activate', (e) => {"
        " e.waitUntil(caches.keys()); });\n"
        "self.addEventListener('fetch', (event) => {\n"
        "  const url = new URL(event.request.url);\n"
        "  if (url.origin !== self.location.origin || url.search) return;\n"
        "  event.respondWith(caches.match(event.request));\n"
        "});\n"
        "async function reg() { const r = await registration;"
        " const list = await clients.matchAll(); return [r, list]; }\n",
        encoding="utf-8")
    assert webcheck.run(tmp_path) == []


# ---------------------------------------------------------------------------
# C12. Auto-mode multi-model delegation regression
# ---------------------------------------------------------------------------

def _delegation_cfg(*, allow_subagents=True, depth=0):
    cfg = Config()
    cfg.active_profile = "qwen35_local"
    cfg.base_url = "http://127.0.0.1:8080/v1"
    cfg.model = "Qwen3.5-35B-A3B"
    cfg.allow_subagents = allow_subagents
    cfg.auto_route_allow_hosted = True
    cfg.allow_write = True
    cfg.allow_shell = True
    cfg.max_cost = 0.0
    cfg._depth = depth
    cfg.profiles = {
        "qwen35_local": {
            "model": "Qwen3.5-35B-A3B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["Qwen 35B"],
        },
        "qwen27_local": {
            "model": "Qwen3-27B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["Qwen 27B"],
        },
        "deepseek_strata": {
            "model": "DeepSeek-Flash",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["DeepSeek Flash"],
        },
        "gemini_hydrogen": {
            "model": "gemini-4-hydrogen",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "provider": "gemini",
            "api_key": "test-gemini-key",
            "aliases": ["Gemini Hydrogen"],
        },
    }
    return cfg


_DELEGATION_PROMPT = (
    "Refactor the project in stages. Have local Qwen 35B orchestrate and "
    "delegate to a separate Qwen 35B worker, Qwen 27B and DeepSeek Flash "
    "on local Strata. Have hosted Gemini Hydrogen review at low effort. "
    "Preserve my edits, run the project checks and finish unattended."
)


def test_explicit_delegation_prompt_attaches_approved_plan():
    from pedacito.loop import planner
    cfg = _delegation_cfg()
    plan = planner.maybe_attach_delegation_plan(_DELEGATION_PROMPT, cfg)
    assert plan is not None
    assert cfg._delegation_plan is plan
    assert plan.valid, plan.issues
    assert len(plan.workers) >= 2
    # Idempotent: the approved roster is reused, never rebuilt.
    assert planner.maybe_attach_delegation_plan(_DELEGATION_PROMPT, cfg) \
        is plan
    note = planner._delegation_plan_note(plan)
    assert "MULTI-PROFILE DELEGATION MODE" in note
    assert "qwen27_local" in note


def test_delegation_generates_one_coordination_task_not_serial_plan():
    from pedacito.loop import planner
    cfg = _delegation_cfg()
    titles = planner.generate_tasks(_DELEGATION_PROMPT, None, cfg)
    assert isinstance(titles, list) and len(titles) == 1, titles
    assert titles[0].startswith("Coordinate delegated multi-profile work")
    # with_deps returns the single coordination task + empty deps.
    cfg2 = _delegation_cfg()
    titles2, deps = planner.generate_tasks(_DELEGATION_PROMPT, None, cfg2,
                                           with_deps=True)
    assert len(titles2) == 1 and deps == [[]]


def test_delegation_negative_controls():
    from pedacito.loop import planner
    # allow_subagents off -> never attaches.
    cfg = _delegation_cfg(allow_subagents=False)
    assert planner.maybe_attach_delegation_plan(_DELEGATION_PROMPT, cfg) \
        is None
    assert getattr(cfg, "_delegation_plan", None) is None
    # A plain prompt without a delegation directive -> no plan.
    cfg2 = _delegation_cfg()
    assert planner.maybe_attach_delegation_plan(
        "Fix the typo in README.md and run the tests.", cfg2) is None
    assert getattr(cfg2, "_delegation_plan", None) is None
    # Nested delegation (depth >= 1) is denied.
    cfg3 = _delegation_cfg(depth=1)
    assert planner.maybe_attach_delegation_plan(_DELEGATION_PROMPT, cfg3) \
        is None


def test_gather_path_attaches_profile_roster():
    gather_src = (ROOT / "pedacito" / "loop" / "gather.py").read_text(
        encoding="utf-8")
    assert "build_profile_roster" in gather_src
    assert "_delegation_plan" in gather_src
    assert "When delegating, call task with role=... and" in gather_src
    assert "from this roster" in gather_src


# ---------------------------------------------------------------------------
# C13. per-task sandbox deadline refresh regression
# ---------------------------------------------------------------------------

def test_expired_per_task_deadline_is_refreshed_before_verify():
    from pedacito import proc as proc_mod
    from pedacito.loop.phases.prepare import (ensure_run_budget,
                                              refresh_task_run_budget)
    cfg = Config()
    cfg.max_task_seconds = 300
    rb = ensure_run_budget(cfg, max_minutes=0, now=100.0)
    assert rb.deadline_monotonic == 400.0
    # The task consumed its whole wall clock right before verification ...
    timeout, refusal = proc_mod.clamp_timeout(30.0, rb.deadline_monotonic,
                                              now=500.0)
    assert refusal == "run deadline passed before the child launched"
    # ... so the step-boundary refresh must hand the next step a fresh
    # per-task deadline (same RunBudget instance, spend preserved).
    refreshed, expired = refresh_task_run_budget(cfg, 0, now=500.0)
    assert refreshed is rb
    assert expired is False
    assert rb.deadline_monotonic == 800.0
    # A trivial child launch after the refresh is no longer refused.
    timeout, refusal = proc_mod.clamp_timeout(30.0, rb.deadline_monotonic,
                                              now=500.0)
    assert refusal == "" and timeout == 30.0


def test_whole_run_cap_is_never_extended_by_task_refresh():
    from pedacito.loop.phases.prepare import (ensure_run_budget,
                                              refresh_task_run_budget)
    cfg = Config()
    cfg.max_task_seconds = 300
    rb = ensure_run_budget(cfg, max_minutes=10, now=100.0)
    assert rb.is_whole_run_deadline is True
    assert rb.whole_run_deadline_monotonic == 700.0
    # Mid-run refresh: the task deadline clamps to the whole-run cap ...
    _budget, expired = refresh_task_run_budget(cfg, 10, now=650.0)
    assert expired is False
    assert rb.whole_run_deadline_monotonic == 700.0     # never extended
    assert rb.deadline_monotonic <= 700.0               # min(700, 950)
    # ... and once the whole-run cap passed, refresh reports expiry without
    # touching the cap (the run honestly ends instead of leaking budget).
    _budget, expired = refresh_task_run_budget(cfg, 10, now=750.0)
    assert expired is True
    assert rb.whole_run_deadline_monotonic == 700.0


def test_deadline_refresh_wired_into_coordinator_and_execute_step():
    from pedacito.loop.coordinator import RunCoordinator
    from pedacito.loop.phases import execute_step
    coord_src = inspect.getsource(RunCoordinator)
    assert "def _refresh_step_budget" in coord_src
    assert "refresh_task_run_budget" in coord_src
    # verify + diagnostics + repair + final verify all refresh first.
    assert coord_src.count("_refresh_step_budget()") >= 3
    step_src = inspect.getsource(execute_step._run_task_impl)
    assert "refresh_task_run_budget" in step_src
    assert "maybe_attach_delegation_plan" in step_src


# ---------------------------------------------------------------------------
# C14. tests/conftest.py strips ambient PEDACITO_* before importing pedacito
# ---------------------------------------------------------------------------

def test_conftest_strips_pedacito_env_before_pedacito_import():
    code = (
        "import os, sys\n"
        "sys.path.insert(0, os.path.join(os.getcwd(), 'tests'))\n"
        "import conftest\n"
        "leaked = sorted(k for k in os.environ if k.startswith('PEDACITO_'))\n"
        "assert not leaked, leaked\n"
        "import pedacito.config  # imported only after the strip\n"
        "print('STRIP-OK')\n"
    )
    env = dict(os.environ)
    env["PEDACITO_INSTANCE"] = "builder"
    env["PEDACITO_REMOTE_URL"] = "http://example.invalid"
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                          env=env, capture_output=True, text=True,
                          encoding="utf-8", timeout=240)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "STRIP-OK" in proc.stdout


def test_pytest_subprocess_collection_is_env_strip_clean():
    probe = ROOT / "tests" / "_wp91001a_envstrip_probe.py"
    probe.write_text(
        "import os\n\n\n"
        "def test_ambient_pedacito_instance_env_is_stripped():\n"
        "    # The conftest import-time strip must remove every ambient\n"
        "    # PEDACITO_* instance var BEFORE pedacito is imported.\n"
        "    for name in ('PEDACITO_INSTANCE', 'PEDACITO_PROFILE',\n"
        "                 'PEDACITO_REMOTE_URL'):\n"
        "        assert name not in os.environ, name\n"
        "    # The only PEDACITO_* keys left at test time are the hermetic\n"
        "    # offline opt-outs the autouse fixture sets on purpose.\n"
        "    hermetic = {'PEDACITO_CHECK_FOR_UPDATES',\n"
        "                'PEDACITO_AUTO_REFRESH_MODEL_CATALOG'}\n"
        "    for key in os.environ:\n"
        "        if key.startswith('PEDACITO_'):\n"
        "            assert key in hermetic, key\n"
        "            assert os.environ[key] == 'false', (key,\n"
        "                                               os.environ[key])\n",
        encoding="utf-8")
    try:
        env = dict(os.environ)
        env["PEDACITO_INSTANCE"] = "builder"
        env["PEDACITO_PROFILE"] = "leak-probe"
        proc = subprocess.run(
            [sys.executable, "-m", "pytest",
             "tests/_wp91001a_envstrip_probe.py", "-q", "-n0"],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", timeout=300)
        assert proc.returncode == 0, \
            proc.stdout[-2000:] + proc.stderr[-2000:]
        assert "1 passed" in proc.stdout
    finally:
        probe.unlink(missing_ok=True)
