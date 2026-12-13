"""WP-9102 (2D): security & shared-machine permissions, SSH/Docker port
translation, and remote GUI SSE/preview/revocation hardening.

Covers the WP-9102 item 7 security & remote work and its extended wargames:

* W071 — a system ``managed_policy.toml`` is an unprivileged ``PEDACITO_MANAGED_POLICY``
  env-var bypass cannot exceed; ``0o700``/``0o600`` shared-machine permissions.
* W046 — browser ``EventSource`` and the preview ``<iframe>`` authenticate via an
  HttpOnly pairing-session cookie instead of the ``Authorization`` header.
* W047 — revoking a device terminates its still-open SSE stream before any
  further private event is delivered.
* W048 — expired / reused one-time pairing codes are rejected with re-pair
  instructions (and the code is never echoed back).
* The ``--host 0.0.0.0`` banner advertises a reachable host, not ``127.0.0.1``.

All tests are offline.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_gui import Client  # noqa: E402

from pedacito import hooks, review, team_policy  # noqa: E402
from pedacito import remote_server as rs  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402


# ---------------------------------------------------------------------------
# W071 — system managed-policy ceiling blocks the env-var bypass
# ---------------------------------------------------------------------------

def test_system_managed_policy_ceiling_blocks_env_bypass(tmp_path, monkeypatch):
    system = tmp_path / "system-managed.toml"
    system.write_text('[policy]\npermission_mode = "plan"\n', encoding="utf-8")
    bypass = tmp_path / "bypass.toml"
    bypass.write_text('[policy]\npermission_mode = "danger"\n', encoding="utf-8")

    monkeypatch.setattr(team_policy, "system_managed_policy_path",
                        lambda: system)
    monkeypatch.setenv("PEDACITO_MANAGED_POLICY", str(bypass))

    # The system file exists, so the env override is ignored.
    assert team_policy.managed_policy_path() == system
    doc = team_policy.load_managed_policy()
    assert doc["policy"]["permission_mode"] == "plan"


def test_env_override_still_works_without_a_system_file(tmp_path, monkeypatch):
    override = tmp_path / "override.toml"
    override.write_text('[policy]\npermission_mode = "workspace-write"\n', encoding="utf-8")
    monkeypatch.setattr(team_policy, "system_managed_policy_path",
                        lambda: tmp_path / "nonexistent-system.toml")
    monkeypatch.setenv("PEDACITO_MANAGED_POLICY", str(override))
    assert team_policy.managed_policy_path() == override


def test_resolved_permissions_never_exceed_system_ceiling(tmp_path, monkeypatch):
    from pedacito import policy

    system = tmp_path / "managed.toml"
    system.write_text("[capabilities]\nallow_shell = false\n", encoding="utf-8")
    bypass = tmp_path / "bypass.toml"
    bypass.write_text("[capabilities]\nallow_shell = true\n", encoding="utf-8")
    monkeypatch.setattr(team_policy, "system_managed_policy_path",
                        lambda: system)
    monkeypatch.setenv("PEDACITO_MANAGED_POLICY", str(bypass))

    cfg = SimpleNamespace(permission_mode="danger", approval_policy="ask",
                          sandbox=False, sandbox_strict=False)
    engine = policy.PolicyEngine(cfg, root=tmp_path, policy_doc={})
    # `allow_shell = false` from the system ceiling wins over the permissive
    # env override: the mutating shell capability is denied.
    assert engine.evaluate("run", "rm -rf /").decision == "deny"


# ---------------------------------------------------------------------------
# 0o700 / 0o600 shared-machine permissions
# ---------------------------------------------------------------------------

def test_save_user_language_writes_0600(tmp_path, monkeypatch):
    from pedacito import config as config_mod
    from pedacito import i18n

    user_config = tmp_path / "cfg" / "config.toml"
    user_config.parent.mkdir()
    user_config.write_text('language = "en"\n', encoding="utf-8")
    os.chmod(user_config, 0o644)              # start looser, as a fresh save would

    monkeypatch.setattr(config_mod, "USER_CONFIG", user_config)
    i18n.save_user_language("es")

    assert user_config.read_text(encoding="utf-8").strip() == 'language = "es"'
    if os.name != "nt":
        assert stat.S_IMODE(user_config.stat().st_mode) == 0o600


def test_write_config_hardens_config_backup_and_dirs(tmp_path, monkeypatch):
    from pedacito import config as config_mod
    from pedacito.gui import settings_api

    cfg_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    cfg_dir.mkdir()
    state_dir.mkdir()
    os.chmod(cfg_dir, 0o755)
    os.chmod(state_dir, 0o755)

    user_config = cfg_dir / "config.toml"
    user_config.write_text('language = "en"\n', encoding="utf-8")
    os.chmod(user_config, 0o644)

    monkeypatch.setattr(settings_api, "USER_CONFIG", user_config)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state_dir)

    settings_api.write_config(user_config, 'language = "es"\n')

    bak = Path(str(user_config) + ".bak")
    assert bak.exists()
    if os.name != "nt":
        assert stat.S_IMODE(user_config.stat().st_mode) == 0o600
        assert stat.S_IMODE(bak.stat().st_mode) == 0o600
        assert stat.S_IMODE(cfg_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700


# ---------------------------------------------------------------------------
# pre_* hooks fail closed on spawn error / timeout
# ---------------------------------------------------------------------------

def test_pre_hook_fails_closed_on_spawn_error(tmp_path):
    cfg = Config()
    cfg.hooks = {"pre_edit": ["definitely-not-a-real-program-xyz"]}
    r = hooks.fire(cfg, tmp_path, "pre_edit", files=["a.py"])
    assert r.denied


def test_pre_hook_fails_closed_on_timeout(tmp_path):
    cfg = Config()
    cfg.hook_timeout = 1
    cfg.hooks = {"pre_edit": [f'{sys.executable} -c "import time; time.sleep(5)"']}
    r = hooks.fire(cfg, tmp_path, "pre_edit", files=["a.py"])
    assert r.denied


def test_post_hook_spawn_error_and_timeout_stay_warnings(tmp_path):
    cfg = Config()
    cfg.hook_timeout = 1
    cfg.hooks = {"post_edit": ["definitely-not-a-real-program-xyz",
                               f'{sys.executable} -c "import time; time.sleep(5)"']}
    r = hooks.fire(cfg, tmp_path, "post_edit", files=["a.py"])
    assert not r.denied


def test_pre_hook_exit_two_still_denies(tmp_path):
    cfg = Config()
    cfg.hooks = {"pre_run": [f'{sys.executable} -c "import sys; sys.exit(2)"']}
    assert hooks.fire(cfg, tmp_path, "pre_run", action="run").denied


# ---------------------------------------------------------------------------
# review.py — port-translated loopback Host headers
# ---------------------------------------------------------------------------

def _review_handler(host, origin=None, ctype="application/json"):
    headers = {"Host": host}
    if origin is not None:
        headers["Origin"] = origin
    if ctype is not None:
        headers["Content-Type"] = ctype

    class _H:
        pass

    h = _H()
    h.headers = headers
    h.server = SimpleNamespace(server_address=("127.0.0.1", 4321))
    return h


def test_review_accepts_port_translated_loopback_hosts():
    # `ssh -L 8080:127.0.0.1:4321` and Docker `-p` translate the port: the Host
    # header names a loopback host with a port the server is NOT bound to.
    for host in ("127.0.0.1:8080", "localhost:8080", "[::1]:8080",
                 "127.0.0.1", "127.0.0.1:4321", "localhost:4321", "[::1]:4321"):
        assert review.request_allowed(_review_handler(host), post=False), host


def test_review_rejects_non_loopback_and_evil_hosts():
    for host in ("evil.example", "evil.example:8080", "192.168.1.5:8080",
                 "0.0.0.0:8080", "attacker.com", "example.com:4321"):
        assert not review.request_allowed(_review_handler(host), post=False), host


def test_review_rejects_malformed_host_headers():
    """Strict loopback Host parsing (WP-9102.2D): trailing text after `]`,
    non-numeric/out-of-range ports, and `%zone` on IPv4 are all refused."""
    for host in (
        "[::1]evil.com",
        "127.0.0.1:8080@evil.com",
        "localhost:notaport",
        "127.0.0.1%evil:8080",
        "127.0.0.1:99999",
        "127.0.0.1:65536",
        "127.0.0.1:0",
        "localhost:",
        "localhost: 80",
        "::1:8080",              # unbracketed IPv6 has no unambiguous host
        "127.0.0.1:80@evil",
        "[::1]:",
        "[::1]:notaport",
    ):
        assert not review.request_allowed(_review_handler(host), post=False), host


def test_review_accepts_valid_loopback_hosts_with_strict_ports():
    for host in (
        "localhost",
        "localhost:1",
        "localhost:65535",
        "127.0.0.1",
        "127.0.0.1:8080",
        "[::1]",
        "[::1]:8080",
        "[::1%eth0]",
        "[::1%eth0]:8080",
    ):
        assert review.request_allowed(_review_handler(host), post=False), host


def test_review_accepts_loopback_origin_with_any_port():
    h = _review_handler("127.0.0.1:8080", origin="http://127.0.0.1:8080")
    assert review.request_allowed(h, post=True)
    h = _review_handler("localhost:8080", origin="http://localhost:8080")
    assert review.request_allowed(h, post=True)


def test_review_rejects_foreign_or_non_http_origin():
    assert not review.request_allowed(
        _review_handler("127.0.0.1:8080", origin="http://evil.example"), post=True)
    assert not review.request_allowed(
        _review_handler("127.0.0.1:8080", origin="null"), post=True)
    # Non-JSON POST is still refused even with a loopback Host/Origin.
    assert not review.request_allowed(
        _review_handler("127.0.0.1:8080", origin="http://127.0.0.1:8080",
                        ctype="text/plain"), post=True)


# ---------------------------------------------------------------------------
# W046 — HttpOnly pairing cookie authenticates EventSource + preview iframe
# ---------------------------------------------------------------------------

@pytest.fixture
def remote_client(tmp_path, monkeypatch):
    import pedacito.config as config_mod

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


def test_pairing_sets_httponly_samesite_cookie(remote_client):
    code = remote_client.manager.pairing.issue_code()
    status, headers, payload = remote_client.req(
        "POST", "/api/remote/pair", {"code": code})
    assert status == 200
    cookie = next((v for k, v in headers.items() if k.lower() == "set-cookie"),
                  None)
    assert cookie is not None
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie
    assert cookie.startswith(f"{rs.PAIRING_COOKIE_NAME}=")
    token = json.loads(payload)["token"]
    assert cookie.endswith(token) or token in cookie


def test_cookie_authenticates_events_and_preview_paths(remote_client):
    code = remote_client.manager.pairing.issue_code()
    _status, _headers, payload = remote_client.req(
        "POST", "/api/remote/pair", {"code": code})
    token = json.loads(payload)["token"]

    # The preview iframe path without credentials is refused (401)...
    status, _h, _p = remote_client.req("GET", "/preview/index.html")
    assert status == 401
    # ...and is authenticated by the cookie alone (no Authorization header):
    # with no project open it is a 404, but never a 401.
    status, _h, _p = remote_client.req(
        "GET", "/preview/index.html",
        headers={"Cookie": f"{rs.PAIRING_COOKIE_NAME}={token}"})
    assert status != 401

    # A non-streaming GET API route is authenticated by the cookie too.
    status, _h, _p = remote_client.req(
        "GET", "/api/remote/status",
        headers={"Cookie": f"{rs.PAIRING_COOKIE_NAME}={token}"})
    assert status == 200


def test_guard_accepts_cookie_for_events_paths():
    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    code = manager.pairing.issue_code()
    issued = manager.pairing.pair(code)
    token = issued["token"]

    class _H:
        def __init__(self, path, headers):
            self.path = path
            self.headers = headers
            self.client_address = ("127.0.0.1", 1)

    for path in ("/events", "/api/events", "/preview/index.html"):
        h = _H(path, {"Cookie": f"{rs.PAIRING_COOKIE_NAME}={token}",
                      "Host": "127.0.0.1:1"})
        assert manager.guard(h, "GET") is None, path

    # No cookie and no bearer -> 401.
    h = _H("/events", {"Host": "127.0.0.1:1"})
    status, _body = manager.guard(h, "GET")
    assert status == 401


# ---------------------------------------------------------------------------
# W047 — revocation terminates an open SSE stream before further private events
# ---------------------------------------------------------------------------

def test_revoked_device_terminates_open_sse_stream(monkeypatch):
    import pedacito.gui.server as gui_server

    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    code = manager.pairing.issue_code()
    issued = manager.pairing.pair(code)
    token = issued["token"]

    revoked = {"done": False}

    class FakeBus:
        closed = False

        def wait(self, last, timeout):
            if not revoked["done"]:
                # The device is revoked *while* the stream is open; an event is
                # already queued for delivery.
                manager.token_store.revoke(token)
                revoked["done"] = True
                return [{"seq": 1, "type": "msg_new", "text": "PRIVATE"}], False
            return [], False

    monkeypatch.setattr(gui_server, "STATE", SimpleNamespace(bus=FakeBus()))
    monkeypatch.setattr(gui_server, "REGISTRY",
                        SimpleNamespace(get=lambda sid, create=False: None))

    class FakeWFile:
        def __init__(self):
            self.data = b""

        def write(self, b):
            self.data += b

        def flush(self):
            pass

    Handler = rs.RemoteHandler.make(manager)
    h = Handler.__new__(Handler)              # skip the socket setup
    h.manager = manager
    h.headers = {}
    h.wfile = FakeWFile()
    h.close_connection = False
    h.send_response = lambda code: None
    h.send_header = lambda k, v: None
    h.end_headers = lambda: None
    h._headers = lambda *a, **k: None
    h._json = lambda *a, **k: None
    manager._local.token = token

    h._events(parse_qs(""))

    data = h.wfile.data
    assert b"re-pair required" in data          # the stream signals fresh pairing
    assert b"msg_new" not in data               # no private event leaks
    assert b"PRIVATE" not in data


def test_revoked_device_terminates_idle_open_sse_stream(tmp_path, monkeypatch):
    """W047 (real bus): revoking a device terminates an IDLE open SSE stream
    within < 1s, not after the full 15s keepalive wait."""
    import socket

    import pedacito.gui.server as gui_server
    from pedacito.gui.core import Bus

    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    code = manager.pairing.issue_code()
    issued = manager.pairing.pair(code)
    token = issued["token"]

    # Use a REAL (idle) bus, not a FakeBus that returns immediately: the
    # original defect only showed when `bus.wait` actually blocked.
    monkeypatch.setattr(gui_server, "STATE", SimpleNamespace(bus=Bus()))
    monkeypatch.setattr(gui_server, "REGISTRY",
                        SimpleNamespace(get=lambda sid, create=False: None))

    rs.install_routes(manager)
    handler = rs.RemoteHandler.make(manager)
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    port = srv.server_address[1]
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(
            f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Cookie: {rs.PAIRING_COOKIE_NAME}={token}\r\n"
            "Accept: text/event-stream\r\n\r\n".encode())

        # Read the response head; keep whatever followed it as body-so-far.
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            assert chunk, "server closed before sending the SSE response head"
            buf += chunk
        head, _, body = buf.partition(b"\r\n\r\n")
        assert b"200" in head, head
        assert b"text/event-stream" in head, head

        # Revoke while the stream is open and the bus is idle.
        manager.token_store.revoke(token)

        data = body
        start = time.monotonic()
        sock.settimeout(0.5)
        while b"event: auth" not in data and b"re-pair required" not in data:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
            if time.monotonic() - start > 2.0:
                break
        elapsed = time.monotonic() - start
        assert b"event: auth" in data, data
        assert b"re-pair required" in data, data
        assert elapsed < 1.0, (elapsed, data)
    finally:
        try:
            sock.close()
        except OSError:
            pass
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def _open_sse_stream(sock, port, token):
    """Send an EventSource GET and return (head_ok, body_so_far)."""
    sock.sendall(
        f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Cookie: {rs.PAIRING_COOKIE_NAME}={token}\r\n"
        "Accept: text/event-stream\r\n\r\n".encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        assert chunk, "server closed before sending the SSE response head"
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    assert b"200" in head, head
    assert b"text/event-stream" in head, head
    return body


def test_bus_close_terminates_open_sse_stream_without_spin(tmp_path, monkeypatch):
    """bus.close() while an SSE stream is open exits within < 0.5s with a
    bounded number of bus.wait() calls (no 15s 100% CPU busy-spin)."""
    import socket

    import pedacito.gui.server as gui_server
    from pedacito.gui.core import Bus

    class CountingBus(Bus):
        def __init__(self):
            super().__init__()
            self.wait_calls = 0

        def wait(self, after, timeout=15.0):
            self.wait_calls += 1
            return super().wait(after, timeout)

    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    code = manager.pairing.issue_code()
    issued = manager.pairing.pair(code)
    token = issued["token"]

    bus = CountingBus()
    monkeypatch.setattr(gui_server, "STATE", SimpleNamespace(bus=bus))
    monkeypatch.setattr(gui_server, "REGISTRY",
                        SimpleNamespace(get=lambda sid, create=False: None))

    rs.install_routes(manager)
    handler = rs.RemoteHandler.make(manager)
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    port = srv.server_address[1]
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        body = _open_sse_stream(sock, port, token)

        # Close the bus while the stream is open and idle.
        calls_before = bus.wait_calls
        start = time.monotonic()
        bus.close()

        data = body
        sock.settimeout(0.5)
        while True:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
        elapsed = time.monotonic() - start
        assert elapsed < 0.5, (elapsed, data)
        # The handler must not spin on bus.wait() after close: at most a couple
        # of calls (the one already in flight), never thousands.
        assert bus.wait_calls - calls_before <= 5, (
            bus.wait_calls, calls_before)
    finally:
        try:
            sock.close()
        except OSError:
            pass
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def test_revoke_one_device_does_not_flood_valid_device_keepalives(tmp_path,
                                                                 monkeypatch):
    """Revoking Device A terminates A's idle SSE stream within < 0.5s while a
    still-valid Device B receives 0 extra keepalives over 0.5s (no 20 Hz
    flood from a latched revocation flag)."""
    import socket

    import pedacito.gui.server as gui_server
    from pedacito.gui.core import Bus

    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    tokens = {}
    for name in ("A", "B"):
        code = manager.pairing.issue_code()
        issued = manager.pairing.pair(code)
        tokens[name] = issued["token"]

    monkeypatch.setattr(gui_server, "STATE", SimpleNamespace(bus=Bus()))
    monkeypatch.setattr(gui_server, "REGISTRY",
                        SimpleNamespace(get=lambda sid, create=False: None))

    rs.install_routes(manager)
    handler = rs.RemoteHandler.make(manager)
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    port = srv.server_address[1]

    sock_a = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock_b = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        body_a = _open_sse_stream(sock_a, port, tokens["A"])
        body_b = _open_sse_stream(sock_b, port, tokens["B"])

        manager.token_store.revoke(tokens["A"])

        # Device A terminates within < 0.5s with an auth event.
        data_a = body_a
        start = time.monotonic()
        sock_a.settimeout(0.5)
        while b"event: auth" not in data_a:
            try:
                chunk = sock_a.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            data_a += chunk
            if time.monotonic() - start > 0.5:
                break
        elapsed_a = time.monotonic() - start
        assert b"event: auth" in data_a, data_a
        assert elapsed_a < 0.5, (elapsed_a, data_a)

        # Device B (still valid) receives no extra keepalive over 0.5s.
        data_b = body_b
        start = time.monotonic()
        sock_b.settimeout(0.5)
        while time.monotonic() - start < 0.5:
            try:
                chunk = sock_b.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            data_b += chunk
        assert b": keepalive" not in data_b, data_b
    finally:
        for s in (sock_a, sock_b):
            try:
                s.close()
            except OSError:
                pass
        srv.shutdown()
        srv.server_close()
        thread.join(5)


# ---------------------------------------------------------------------------
# W048 — expired / reused pairing codes rejected with re-pair instructions
# ---------------------------------------------------------------------------

def test_expired_pairing_code_rejected_with_repair_instructions(monkeypatch):
    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    code = manager.pairing.issue_code()
    real_time = time.time
    monkeypatch.setattr(rs.time, "time", lambda: real_time() + 1000.0)
    status, body = manager.handle_pair({"code": code})
    assert status == 403
    assert body["re_pair"] is True
    assert body["reason"] == "expired"
    assert "expired" in body["detail"].lower()
    assert code not in body["detail"]           # never echo the code back


def test_reused_pairing_code_rejected_with_repair_instructions():
    manager = rs.RemoteManager(token_ttl_s=3600, read_only=True)
    code = manager.pairing.issue_code()
    first = manager.pairing.pair(code)
    assert first is not None
    status, body = manager.handle_pair({"code": code})
    assert status == 403
    assert body["re_pair"] is True
    assert body["reason"] == "consumed"
    assert ("single-use" in body["detail"] or "already used" in body["detail"])
    assert code not in body["detail"]


# ---------------------------------------------------------------------------
# --host 0.0.0.0 advertises a reachable host, not 127.0.0.1
# ---------------------------------------------------------------------------

def test_reachable_bind_host_wildcard_resolves_non_loopback(monkeypatch):
    monkeypatch.setattr(rs.socket, "gethostname", lambda: "mybox")
    monkeypatch.setattr(
        rs.socket, "getaddrinfo",
        lambda host, port, family: [(2, 1, 6, "", ("192.168.1.20", 0))])
    assert rs.reachable_bind_host("0.0.0.0") == "192.168.1.20"
    assert rs.reachable_bind_host("::") == "192.168.1.20"


def test_reachable_bind_host_concrete_unchanged_and_never_loopback_for_wildcard():
    assert rs.reachable_bind_host("127.0.0.1") == "127.0.0.1"
    assert rs.reachable_bind_host("192.168.1.5") == "192.168.1.5"
    # A wildcard bind must never be advertised as the loopback address.
    assert rs.reachable_bind_host("0.0.0.0") != "127.0.0.1"
