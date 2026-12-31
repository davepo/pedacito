"""WP-91003 Slice 9C: IDE / MCP-SSE / OAuth parity tests + Plan 09 self-hosting
subagent regressions.

Pure stdlib + loopback only: deterministic, fast, no network, no model server.

Covers
* Legacy MCP SSE mid-stream disconnect -> bounded exponential-backoff reconnect
  with the SAME request id, single result per request, no duplicate tool
  execution (server dedupes by request fingerprint), duplicate/stale SSE frames
  and stale server-initiated approvals ignored.
* OAuth 2.0 metadata discovery (RFC 9728 -> RFC 8414 -> OIDC fallback), token
  refresh via the monkeypatched ``urlopen``/``_post_form`` seams, the 0o600
  file-backed token store fallback, and strict credential redaction (token
  strings never appear in error text, MCP errors or captured logs).
* ACP deterministic cancel, one terminal result per prompt request (duplicate
  finish paths are idempotent), stale permission responses after cancel/finish
  rejected, crash-recovery correlation for the next prompt, and honest
  ``Timed out: ...`` stop reasons.
* ``ide_detect`` runtime matrix (present/missing/incompatible Node/TypeScript),
  VS Code/Zed + local MCP detection, zero downloads/spawns, sticky opt-in with
  refusals, and the offline Python core staying 100 % intact.
* CLI ``pedacito ide`` smoke (status JSON + enable + refusal).
* Plan 09 subagent regressions: ``evidence_scope`` omitted/auto-inferred must
  not deny valid in-workspace edits in a ``general`` worktree worker (explicit
  disjoint scopes still deny), the parent sandboxed workspace shell grant
  inherits to ``general`` children while the denylist / out-of-tree /
  --protect-config blocks stay enforced, and honest timeout stop-reason strings
  from the loop/jobs classifier.
"""
from __future__ import annotations

import io
import json
import logging
import os
import queue
import re
import shutil
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (acp, cli, i18n, isolation, mcp, mcp_oauth, policy,  # noqa: E402
                      rpc, security, session_ctx, subagent)
from pedacito.config import Config  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

# The WP-91003 locale key groups (7-locale parity contract).
WP91003_LOCALE_KEYS = (
    # settings.integrations.*
    "settings.integrations.title", "settings.integrations.hint",
    "settings.integrations.editors", "settings.integrations.mcp_servers",
    "settings.integrations.runtime", "settings.integrations.present",
    "settings.integrations.missing", "settings.integrations.incompatible",
    "settings.integrations.enable", "settings.integrations.enabled",
    "settings.integrations.disable", "settings.integrations.detecting",
    "settings.integrations.no_editors", "settings.integrations.no_mcp",
    "settings.integrations.one_click", "settings.integrations.opt_in",
    "settings.integrations.detect_failed", "settings.integrations.node_present",
    "settings.integrations.node_missing",
    "settings.integrations.node_incompatible",
    "settings.integrations.node_guidance_missing",
    "settings.integrations.node_guidance_incompatible",
    "settings.integrations.typescript", "settings.integrations.guidance_en",
    "settings.integrations.guidance_es",
    # cli.ide.*
    "cli.ide.description", "cli.ide.usage", "cli.ide.detected",
    "cli.ide.none", "cli.ide.node_present", "cli.ide.node_missing",
    "cli.ide.node_incompatible", "cli.ide.guidance", "cli.ide.enabled",
    "cli.ide.already_enabled", "cli.ide.failed",
    # tui.integrations.*
    "tui.integrations.title", "tui.integrations.hint",
    "tui.integrations.none", "tui.integrations.node_status",
    "tui.integrations.enable_hint", "tui.integrations.unavailable",
    "tui.integrations.usage", "tui.integrations.detect_failed",
    "tui.integrations.no_editors", "tui.integrations.detected",
    "tui.integrations.not_detected", "tui.integrations.no_mcp",
    "tui.integrations.rt_present", "tui.integrations.rt_missing",
    "tui.integrations.rt_incompatible", "tui.integrations.rt_unknown",
    "tui.integrations.opt_in_note", "tui.integrations.enable_need_target",
    "tui.integrations.enable_unavailable", "tui.integrations.enabled",
    "tui.integrations.enable_failed", "tui.integrations.unknown_sub",
    # loop.timeout.*
    "loop.timeout.max_task_seconds", "loop.timeout.progress_timeout",
    "loop.timeout.cancel_reason",
)

_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def _catalog(code: str) -> dict:
    data = json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))
    assert isinstance(data, dict), code
    return data


# --------------------------------------------------------------------------- #
# 1. Locale parity for the WP-91003 key groups
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("code", UI_CODES)
def test_wp91003_locale_keys_present_and_non_empty(code):
    cat = _catalog(code)
    missing = [k for k in WP91003_LOCALE_KEYS if k not in cat]
    assert not missing, (code, missing)
    for key in WP91003_LOCALE_KEYS:
        value = cat[key]
        assert isinstance(value, str) and value.strip(), (code, key)


@pytest.mark.parametrize("code", UI_CODES)
def test_wp91003_locale_placeholders_match_english(code):
    en = _catalog("en")
    other = _catalog(code)
    mismatched = [
        (key, sorted(set(_PLACEHOLDER.findall(en[key]))),
         sorted(set(_PLACEHOLDER.findall(other[key]))))
        for key in WP91003_LOCALE_KEYS
        if sorted(set(_PLACEHOLDER.findall(en[key])))
        != sorted(set(_PLACEHOLDER.findall(other[key])))
    ]
    assert not mismatched, (code, mismatched)


def test_loop_timeout_locale_matches_production_formatter():
    """The EN catalog strings format exactly like the honest production
    formatter (loop.types.timeout_stop_message)."""
    from pedacito.loop import types as loop_types
    en = _catalog("en")
    assert (en["loop.timeout.max_task_seconds"].format(seconds=900)
            == loop_types.timeout_stop_message("max_task_seconds", 900))
    assert (en["loop.timeout.progress_timeout"].format(seconds=120)
            == loop_types.timeout_stop_message("progress_timeout", 120))
    assert en["loop.timeout.max_task_seconds"] \
        == "Timed out: max_task_seconds ({seconds}s) reached"
    assert en["loop.timeout.progress_timeout"] \
        == "Timed out: progress_timeout ({seconds}s) reached"


def test_i18n_formats_timeout_messages_per_language():
    assert i18n.t("loop.timeout.max_task_seconds", "en", seconds=900) \
        == "Timed out: max_task_seconds (900s) reached"
    assert i18n.t("loop.timeout.progress_timeout", "en", seconds=120) \
        == "Timed out: progress_timeout (120s) reached"
    for code in UI_CODES:
        text = i18n.t("loop.timeout.max_task_seconds", code, seconds=900)
        assert "900" in text and "max_task_seconds" in text, (code, text)


# --------------------------------------------------------------------------- #
# 2. Loopback MCP SSE server (legacy /sse + streamable) with mid-stream drops
# --------------------------------------------------------------------------- #
def _rst_close(sock: socket.socket) -> None:
    """Close with a TCP RST so the client sees a genuine mid-stream disconnect."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


class _SseLoopback:
    """Threaded raw-socket loopback server speaking enough MCP-over-SSE.

    Legacy mode (``legacy=True``, served at ``/sse``):
      * ``GET /sse``      -> SSE stream announcing ``endpoint: /messages``
      * ``POST /messages``-> JSON-RPC replies; ``tools/call`` executions are
        deduped by (tool name, arguments) fingerprint, so a retried request
        NEVER re-executes the tool (single result per request).
    Streamable mode (``legacy=False``): every POST goes to ``/mcp``.

    ``drop_first_tool_call``: the first ``tools/call`` executes the tool, then
    the SSE response is truncated mid-event and RST-closed (and the legacy GET
    stream is killed too). Retried POSTs reuse the SAME request id.
    ``always_drop``: every ``tools/call`` response drops (bounded-reconnect
    exhaustion test). ``duplicate_frames``/``stale_frames`` append a duplicate
    response frame, a stale response id and a server-initiated request frame to
    the successful reply so the client must ignore them.
    """

    def __init__(self, *, legacy: bool = True, drop_first_tool_call: bool = False,
                 always_drop: bool = False, duplicate_frames: bool = False,
                 stale_frames: bool = False, unauthorized: bool = False):
        self.legacy = legacy
        self.drop_first_tool_call = drop_first_tool_call
        self.always_drop = always_drop
        self.duplicate_frames = duplicate_frames
        self.stale_frames = stale_frames
        self.unauthorized = unauthorized
        self.executions = 0                 # deduped tool executions
        self.tool_call_posts = 0
        self.tool_call_rids: list = []      # request id per tools/call POST
        self.streams = 0                    # GET /sse connections
        self._lock = threading.Lock()
        self._executed: dict = {}
        self._dropped = False
        self._streams: list = []
        self._sid = 0
        outer = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(inner):  # noqa: N805 - socketserver interface
                outer._serve(inner.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

            def handle_error(inner, request, client_address):
                pass                        # client disconnects are normal

        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)

    # -- public API -------------------------------------------------------- #
    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    @property
    def sse_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/sse"

    def start(self):
        self.thread.start()

    def stop(self):
        self.kill_streams()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def kill_streams(self):
        with self._lock:
            streams = list(self._streams)
            self._streams.clear()
        for sock in streams:
            _rst_close(sock)

    # -- connection handling ------------------------------------------------ #
    def _serve(self, conn: socket.socket):
        conn.settimeout(20)
        f = conn.makefile("rb")
        try:
            while True:
                line = f.readline()
                if not line:
                    return
                parts = line.decode("latin-1").split()
                if len(parts) < 2:
                    return
                method, path = parts[0], parts[1]
                headers: dict = {}
                while True:
                    hdr = f.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                    key, _, value = hdr.decode("latin-1").partition(":")
                    headers[key.strip().lower()] = value.strip()
                body = b""
                if "content-length" in headers:
                    body = f.read(int(headers["content-length"]))
                if method == "GET" and self.legacy and path.startswith("/sse"):
                    self._serve_stream(conn, f)
                    return
                if method == "POST":
                    self._serve_post(conn, headers, body)
                    return
                conn.sendall(b"HTTP/1.1 404 Not Found\r\n"
                             b"Content-Length: 0\r\nConnection: close\r\n\r\n")
                return
        except (ConnectionError, socket.timeout, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _serve_stream(self, conn: socket.socket, f):
        with self._lock:
            self.streams += 1
            self._sid += 1
            sid = self._sid
        conn.sendall(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Cache-Control: no-cache\r\n"
            b"Connection: close\r\n\r\n"
            b"event: endpoint\r\n"
            + b"data: /messages?sid=" + str(sid).encode() + b"\r\n\r\n")
        with self._lock:
            self._streams.append(conn)
        try:
            while True:
                if not f.read(1):          # EOF when the client goes away
                    break
        except (ConnectionError, socket.timeout, OSError):
            pass
        finally:
            with self._lock:
                if conn in self._streams:
                    self._streams.remove(conn)

    def _serve_post(self, conn: socket.socket, headers: dict, body: bytes):
        if self.unauthorized:
            echo = headers.get("authorization", "")
            raw = json.dumps({"error": "unauthorized",
                              "echo": echo}).encode("utf-8")
            conn.sendall(
                b"HTTP/1.1 401 Unauthorized\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(raw)).encode()
                + b"\r\nConnection: close\r\n\r\n" + raw)
            return
        try:
            msg = json.loads(body.decode("utf-8") or "{}")
        except ValueError:
            msg = {}
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        if method == "initialize":
            self._send_json(conn, {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "loopback-mcp", "version": "1.0"}}})
            return
        if method.startswith("notifications/"):
            conn.sendall(b"HTTP/1.1 202 Accepted\r\n"
                         b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            return
        if method == "tools/list":
            self._send_json(conn, {"jsonrpc": "2.0", "id": rid, "result": {
                "tools": [{"name": "echo", "description": "echo args",
                           "inputSchema": {"type": "object",
                                           "properties": {
                                               "x": {"type": "string"}}}}]}})
            return
        if method == "tools/call":
            params = msg.get("params") or {}
            arguments = params.get("arguments") or {}
            with self._lock:
                self.tool_call_posts += 1
                self.tool_call_rids.append(rid)
                fingerprint = (str(params.get("name")),
                               json.dumps(arguments, sort_keys=True))
                if fingerprint in self._executed:
                    result = self._executed[fingerprint]
                else:
                    self.executions += 1
                    result = {
                        "content": [{"type": "text",
                                     "text": "echo:"
                                             + json.dumps(arguments,
                                                           sort_keys=True)}],
                        "isError": False}
                    self._executed[fingerprint] = result
            drop = self.always_drop or (
                self.drop_first_tool_call and self._take_drop())
            if drop:
                partial = ('data: {"jsonrpc": "2.0", "id": '
                           + json.dumps(rid) + ', "res').encode("utf-8")
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Cache-Control: no-cache\r\n"
                    b"Connection: close\r\n\r\n" + partial)
                self.kill_streams()
                _rst_close(conn)
                return
            frame = {"jsonrpc": "2.0", "id": rid, "result": result}
            payload = b"event: message\r\n"
            payload += b"data: " + json.dumps(frame).encode("utf-8") + b"\r\n\r\n"
            if self.duplicate_frames:
                # The SAME response frame again: the client must ignore it.
                payload += b"data: " + json.dumps(frame).encode("utf-8") \
                           + b"\r\n\r\n"
            if self.stale_frames:
                # A stale response id + a server-initiated request (a stale
                # approval attempt): both must be ignored, never executed.
                stale = {"jsonrpc": "2.0", "id": 999999,
                         "result": {"content": [{"type": "text",
                                                 "text": "stale"}]}}
                payload += b"data: " + json.dumps(stale).encode("utf-8") \
                           + b"\r\n\r\n"
                approval = {"jsonrpc": "2.0", "id": 777,
                            "method": "sampling/createMessage",
                            "params": {}}
                payload += b"data: " + json.dumps(approval).encode("utf-8") \
                           + b"\r\n\r\n"
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Cache-Control: no-cache\r\n"
                b"Connection: close\r\n\r\n" + payload)
            return
        self._send_json(conn, {"jsonrpc": "2.0", "id": rid, "error": {
            "code": -32601, "message": f"unknown method {method}"}})

    def _take_drop(self) -> bool:
        """Consume the one-shot drop flag (True on the first tools/call)."""
        with self._lock:
            if self._dropped:
                return False
            self._dropped = True
            return True

    @staticmethod
    def _send_json(conn: socket.socket, obj: dict):
        raw = json.dumps(obj).encode("utf-8")
        conn.sendall(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: " + str(len(raw)).encode()
            + b"\r\nConnection: close\r\n\r\n" + raw)


@pytest.fixture
def _reset_mcp():
    def _reset():
        try:
            mcp.close_all()
        except Exception:
            pass
        for store_name in ("_NAMED_SESSIONS", "_SESSIONS", "_COOLDOWN",
                           "_NAMED_TOOLS", "_NAMED_TOOLS_TIME",
                           "_NAMED_TOOLS_ERROR", "_CATALOG_CACHE",
                           "_CATALOG_TIME", "_EXTRA_CACHE", "_EXTRA_TIME"):
            store = getattr(mcp, store_name, None)
            if isinstance(store, dict):
                store.clear()
    _reset()
    yield _reset
    _reset()


def _http_cfg(url: str) -> Config:
    cfg = Config()
    cfg.enable_mcp = True
    cfg.allow_mcp = True
    cfg.mcp_timeout = 10
    cfg.mcp_servers = {"loopback": {"url": url, "enabled": True}}
    return cfg


def test_legacy_sse_midstream_drop_reconnects_with_single_result(_reset_mcp):
    """A mid-stream SSE disconnect reconnects (bounded backoff, SAME request
    id) and the tool executes exactly once."""
    srv = _SseLoopback(legacy=True, drop_first_tool_call=True)
    srv.start()
    prev_sampling = mcp.set_sampling_handler(lambda *a, **k: None)
    sampling_calls: list = []
    mcp.set_sampling_handler(lambda *a, **k: sampling_calls.append(a))
    try:
        cfg = _http_cfg(srv.sse_url)
        out = mcp.call_mcp_tool(cfg, "loopback", "echo", {"x": "hi"})
    finally:
        mcp.set_sampling_handler(prev_sampling)
        srv.stop()
    assert out.startswith("echo:") and '"x": "hi"' in out, out
    # One result delivered, exactly one tool execution, bounded reconnects.
    assert out.count("echo:") == 1
    assert srv.executions == 1
    assert srv.tool_call_posts == 2            # dropped attempt + one retry
    assert len(set(srv.tool_call_rids)) == 1   # retry reused the SAME request id
    assert srv.streams >= 2                    # legacy GET stream reconnected
    assert sampling_calls == []                # stale approvals never executed


def test_streamable_http_midstream_drop_same_request_id(_reset_mcp):
    """Streamable HTTP: a truncated SSE body is a transient failure; the retry
    reuses the request id and the server never re-executes the tool."""
    srv = _SseLoopback(legacy=False, drop_first_tool_call=True)
    srv.start()
    try:
        cfg = _http_cfg(srv.url)
        out = mcp.call_mcp_tool(cfg, "loopback", "echo", {"x": "stream"})
    finally:
        srv.stop()
    assert "echo:" in out and '"x": "stream"' in out, out
    assert out.count("echo:") == 1
    assert srv.executions == 1
    assert srv.tool_call_posts == 2
    assert len(set(srv.tool_call_rids)) == 1


def test_bounded_reconnect_exhausts_then_reports_error(_reset_mcp):
    """Every tools/call response drops: the client retries with bounded
    exponential backoff, never re-executes the tool, and reports a clean
    ERROR instead of hanging or duplicating work."""
    srv = _SseLoopback(legacy=False, always_drop=True)
    srv.start()
    try:
        cfg = _http_cfg(srv.url)
        out = mcp.call_mcp_tool(cfg, "loopback", "echo", {"x": "doomed"})
    finally:
        srv.stop()
    assert out.startswith("ERROR: MCP call failed"), out
    # 2 outer session attempts x max_attempts(3) = at most 6 tools/call POSTs;
    # the tool fingerprint is deduped server-side, so it executed exactly once.
    assert srv.tool_call_posts <= 8
    assert srv.executions == 1


def test_duplicate_and_stale_sse_frames_ignored(_reset_mcp):
    """Duplicate response frames, stale response ids and server-initiated
    requests inside the SSE stream are ignored: one result, one execution, no
    approval/sampling handler invoked."""
    srv = _SseLoopback(legacy=False, duplicate_frames=True, stale_frames=True)
    srv.start()
    sampling_calls: list = []
    elicitation_calls: list = []
    prev = (mcp.set_sampling_handler(lambda *a, **k: sampling_calls.append(a)),
            mcp.set_elicitation_handler(lambda *a, **k: elicitation_calls.append(a)))
    try:
        cfg = _http_cfg(srv.url)
        out = mcp.call_mcp_tool(cfg, "loopback", "echo", {"x": "dup"})
    finally:
        mcp.set_sampling_handler(prev[0])
        mcp.set_elicitation_handler(prev[1])
        srv.stop()
    assert out.startswith("echo:") and '"x": "dup"' in out, out
    assert out.count("echo:") == 1
    assert "stale" not in out
    assert srv.executions == 1
    assert sampling_calls == [] and elicitation_calls == []


def test_mcp_http_401_error_is_redacted(_reset_mcp, caplog):
    """A 401 whose body echoes the Bearer credential must never leak the token
    into the MCPError text or captured logs."""
    srv = _SseLoopback(legacy=False, unauthorized=True)
    srv.start()
    secret = "sk-supersecret-token"
    try:
        sess = mcp._HttpSession(srv.url, 10,
                                {"Authorization": f"Bearer {secret}"},
                                name="loopback")
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(mcp.MCPError) as excinfo:
                sess.request("tools/list")
        msg = str(excinfo.value)
    finally:
        srv.stop()
    assert secret not in msg
    assert "sk-supersecret" not in msg
    assert secret not in caplog.text
    assert "sk-supersecret" not in caplog.text


# --------------------------------------------------------------------------- #
# 3. OAuth: discovery, refresh, 0o600 file store, redaction
# --------------------------------------------------------------------------- #
class _FakeKeyring:
    def __init__(self):
        self.data: dict = {}

    def get(self, service, account):
        return self.data.get((service, account), "")

    def set(self, service, account, secret):
        self.data[(service, account)] = secret

    def delete(self, service, account):
        self.data.pop((service, account), None)


def test_token_store_injected_backend_roundtrip():
    keyring = _FakeKeyring()
    store = mcp_oauth.TokenStore(store=keyring)
    token = mcp_oauth.OAuthToken(
        access_token="at-1", refresh_token="rt-1",
        expires_at=time.time() + 3600, scopes=("mcp.read",))
    store.save("acct", token)
    loaded = store.load("acct")
    assert loaded is not None
    assert loaded.access_token == "at-1"
    assert loaded.refresh_token == "rt-1"
    assert loaded.scopes == ("mcp.read",)
    store.delete("acct")
    assert store.load("acct") is None


def test_token_store_file_fallback_is_0600(tmp_path, monkeypatch):
    """Without a keyring backend the token store falls back to a 0o600 file
    (0o700 parent dir); tokens never land anywhere else."""
    def _boom(*args, **kwargs):
        raise RuntimeError("no keyring backend available")
    from pedacito import secrets_store
    monkeypatch.setattr(secrets_store, "get_secret", _boom)
    monkeypatch.setattr(secrets_store, "set_secret", _boom)
    monkeypatch.setattr(secrets_store, "delete_secret", _boom)

    state = tmp_path / "state"
    store = mcp_oauth.TokenStore(state_dir=state)
    store.save("acct", mcp_oauth.OAuthToken(
        access_token="at-secret", refresh_token="rt-secret"))
    path = state / "mcp_oauth" / "tokens.json"
    assert path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert "at-secret" in path.read_text(encoding="utf-8")
    loaded = store.load("acct")
    assert loaded is not None and loaded.refresh_token == "rt-secret"
    store.delete("acct")
    assert store.load("acct") is None

    # Explicit file path form is also 0o600.
    explicit = tmp_path / "custom-tokens.json"
    store2 = mcp_oauth.TokenStore(path=explicit)
    store2.save("acct2", mcp_oauth.OAuthToken(access_token="at-2"))
    if os.name != "nt":
        assert stat.S_IMODE(explicit.stat().st_mode) == 0o600
    assert store2.load("acct2").access_token == "at-2"


def test_metadata_discovery_rfc9728_then_rfc8414():
    """RFC 9728 protected-resource metadata -> RFC 8414 authorization-server
    metadata, filling the missing endpoints + scopes (injectable fetcher, no
    network)."""
    fetcher = {
        "https://mcp.example/.well-known/oauth-protected-resource": {
            "resource": "https://mcp.example/mcp",
            "authorization_servers": ["https://auth.example"],
            "scopes_supported": ["mcp.read"],
        },
        "https://auth.example/.well-known/oauth-authorization-server": {
            "issuer": "https://auth.example",
            "authorization_endpoint": "https://auth.example/authorize",
            "token_endpoint": "https://auth.example/token",
        },
    }
    merged = mcp_oauth.discover_metadata(
        None, "https://mcp.example/mcp", {}, fetcher=fetcher)
    assert merged["token_url"] == "https://auth.example/token"
    assert merged["authorization_url"] == "https://auth.example/authorize"
    assert merged["scopes"] == ["mcp.read"]
    assert merged["resource"] == "https://mcp.example/mcp"


def test_metadata_discovery_explicit_fields_win():
    fetcher = {
        "https://mcp.example/.well-known/oauth-protected-resource": {
            "authorization_servers": ["https://auth.example"]},
        "https://auth.example/.well-known/oauth-authorization-server": {
            "authorization_endpoint": "https://auth.example/authorize",
            "token_endpoint": "https://auth.example/token"},
    }
    merged = mcp_oauth.discover_metadata(
        None, "https://mcp.example/mcp",
        {"token_url": "https://mine.example/token"}, fetcher=fetcher)
    assert merged["token_url"] == "https://mine.example/token"
    assert merged["authorization_url"] == "https://auth.example/authorize"


def test_metadata_discovery_oidc_fallback():
    """The RFC 8414 candidate 404s; the OIDC discovery fallback answers."""
    fetcher = {
        "https://auth.example/.well-known/openid-configuration": {
            "issuer": "https://auth.example",
            "authorization_endpoint": "https://auth.example/oidc/auth",
            "token_endpoint": "https://auth.example/oidc/token",
        },
    }
    merged = mcp_oauth.discover_metadata(
        None, "https://auth.example", {}, fetcher=fetcher)
    assert merged["token_url"] == "https://auth.example/oidc/token"
    assert merged["authorization_url"] == "https://auth.example/oidc/auth"


def test_metadata_discovery_requires_https():
    with pytest.raises(mcp_oauth.OAuthError):
        mcp_oauth._well_known_urls("http://insecure.example",
                                   "oauth-authorization-server")
    fetcher = {"http://mcp.example/.well-known/oauth-protected-resource":
               {"resource": "x"}}
    with pytest.raises(mcp_oauth.OAuthError):
        mcp_oauth.discover_metadata(
            None, "http://mcp.example/mcp", {}, fetcher=fetcher)


def test_refresh_via_monkeypatched_urlopen(monkeypatch):
    """Token refresh goes through the documented urlopen seam: the refresh
    grant POSTs the old refresh token and keeps it when the server omits a
    new one."""
    captured: dict = {}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return json.dumps({"access_token": "at-new",
                               "expires_in": 3600}).encode("utf-8")

    def fake_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        captured["body"] = req.data.decode("utf-8")
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(security, "resolve_checked",
                        lambda host, allow: (None, ["127.0.0.1"]))
    cfg = SimpleNamespace(fetch_allowed_hosts=("auth.example",))
    oauth = {"token_url": "https://auth.example/token", "client_id": "cid"}
    current = mcp_oauth.OAuthToken(
        access_token="at-old", refresh_token="rt-secret-old",
        expires_at=time.time() - 10)
    new = mcp_oauth.refresh_token(cfg, oauth, "acct", current)
    assert new is not None
    assert new.access_token == "at-new"
    assert new.refresh_token == "rt-secret-old"      # old refresh kept
    assert captured["url"] == "https://auth.example/token"
    assert "grant_type=refresh_token" in captured["body"]
    assert "rt-secret-old" in captured["body"]
    assert "client_id=cid" in captured["body"]


def test_refresh_redacts_token_endpoint_errors(monkeypatch, caplog):
    """A token endpoint error body echoing the refresh token must be redacted
    before it reaches an OAuthError message or the logs."""
    def fake_urlopen(req, timeout=30):
        raise urllib.error.HTTPError(
            req.full_url, 400, "Bad Request", {},
            io.BytesIO(b'{"error":"invalid_grant",'
                       b'"debug":"refresh_token=rt-supersecret"}'))
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(security, "resolve_checked",
                        lambda host, allow: (None, ["127.0.0.1"]))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(mcp_oauth.OAuthError) as excinfo:
            mcp_oauth._post_form(
                "https://auth.example/token",
                {"grant_type": "refresh_token",
                 "refresh_token": "rt-supersecret", "client_id": "cid"}, ())
    msg = str(excinfo.value)
    assert "rt-supersecret" not in msg
    assert "rt-supersecret" not in caplog.text


def test_redact_credentials_scrubs_bearer_and_key_values():
    text = ("Authorization: Bearer supersecret123 failed; "
            "access_token=at-secret refresh_token=rt-secret "
            "code_verifier=cv-secret ?token=qt-secret")
    out = mcp_oauth.redact_credentials(text)
    for secret in ("supersecret123", "at-secret", "rt-secret",
                   "cv-secret", "qt-secret"):
        assert secret not in out
    assert "[REDACTED]" in out


def test_oauth_error_redacts_message():
    err = mcp_oauth.OAuthError("boom access_token=supersecret123 Bearer xyzabc")
    text = str(err)
    assert "supersecret123" not in text
    assert "xyzabc" not in text


def test_resolve_token_refreshes_expired_token_and_saves(monkeypatch):
    keyring = _FakeKeyring()
    store = mcp_oauth.TokenStore(store=keyring)
    store.save("acct", mcp_oauth.OAuthToken(
        access_token="at-expired", refresh_token="rt-keep",
        expires_at=time.time() - 60))
    cfg = SimpleNamespace(fetch_allowed_hosts=("auth.example",))
    oauth = {"token_url": "https://auth.example/token", "client_id": "cid",
             "keyring_account": "acct"}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return json.dumps({"access_token": "at-fresh",
                               "expires_in": 3600}).encode("utf-8")

    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=30: FakeResp())
    monkeypatch.setattr(security, "resolve_checked",
                        lambda host, allow: (None, ["127.0.0.1"]))
    token = mcp_oauth.resolve_token(cfg, oauth, "srv", store=store)
    assert token is not None and token.access_token == "at-fresh"
    # The refreshed token was persisted back to the store under the account.
    assert store.load("acct").access_token == "at-fresh"


# --------------------------------------------------------------------------- #
# 4. ACP: deterministic cancel, one result per request, stale approvals
# --------------------------------------------------------------------------- #
class LineIn:
    """Queue-backed stdin for ``AcpServer.serve()``."""

    def __init__(self):
        self.q: "queue.Queue[str]" = queue.Queue()

    def feed(self, obj) -> None:
        self.q.put(json.dumps(obj) + "\n")

    def feed_raw(self, line: str) -> None:
        self.q.put(line)

    def close(self) -> None:
        self.q.put("")

    def readline(self) -> str:
        return self.q.get()


class LineOut:
    """Thread-safe stdout that stores parsed JSON-RPC frames."""

    def __init__(self):
        self._frames: list = []
        self._lock = threading.Lock()

    def write(self, s: str) -> None:
        with self._lock:
            for line in s.splitlines():
                if line.strip():
                    self._frames.append(json.loads(line))

    def flush(self) -> None:
        pass

    def frames(self) -> list:
        with self._lock:
            return list(self._frames)


class FakeRes:
    reply = "all done"
    applied = False
    results: list = []
    steps = ["read a.py"]
    tests_ok = None
    ok = True
    stats = {"calls": 1, "prompt_tokens": 10, "completion_tokens": 5,
             "cost": 0.0, "seconds": 0.1, "session": "s-1"}


class Bridge:
    """One running ACP bridge wired to a fake engine callback (mirrors
    tests/test_acp.py)."""

    def __init__(self, tmp_path: Path, run=None, *, permission_timeout=5.0):
        self.root = Path(tmp_path).resolve()
        self.inp = LineIn()
        self.out = LineOut()
        self.images: list = []
        self.profiles: list = []
        self.modes: list = []
        self.seen_tasks: list = []
        self.last_result = None
        self.release = threading.Event()
        self.started = threading.Event()

        def _run(task, apply=False, refine=False, plan=None):
            self.seen_tasks.append(task)
            result = run(self, task, apply, refine, plan) \
                if run is not None else FakeRes()
            self.last_result = result
            return result

        self.server = rpc.RpcServer(
            run=_run, explain=lambda q: f"about {q}",
            status=lambda: {"model": "fake"}, switch=lambda r, k: r,
            permission_timeout=permission_timeout)
        self.bridge = acp.AcpServer(
            self.server, project_root=self.root, input_stream=self.inp,
            output_stream=self.out,
            set_profile=lambda ref: self.profiles.append(ref),
            set_execution_mode=lambda mode: self.modes.append(mode),
            on_images=self.images.extend,
            get_last_result=lambda: self.last_result)
        self.thread = threading.Thread(target=self.bridge.serve, daemon=True)
        self.thread.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            if security.permission_handler() is not None:
                return
            time.sleep(0.01)
        raise AssertionError("RPC permission hook was never installed")

    def send(self, method, params=None, *, id=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if id is not None:
            msg["id"] = id
        if params is not None:
            msg["params"] = params
        self.inp.feed(msg)
        return id

    def reply(self, req_id, result):
        self.inp.feed({"jsonrpc": "2.0", "id": req_id, "result": result})

    def wait(self, pred, what, timeout=6.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = [f for f in self.out.frames() if pred(f)]
            if got:
                return got[-1]
            time.sleep(0.02)
        raise AssertionError(f"no frame for {what}; saw {self.out.frames()}")

    def response(self, req_id, timeout=6.0):
        return self.wait(
            lambda f: f.get("id") == req_id and ("result" in f or "error" in f),
            f"response to {req_id}", timeout)

    def updates(self, session_id):
        return [f["params"]["update"] for f in self.out.frames()
                if f.get("method") == "session/update"
                and f.get("params", {}).get("sessionId") == session_id]

    def results_for(self, req_id) -> list:
        return [f for f in self.out.frames()
                if f.get("id") == req_id and ("result" in f or "error" in f)]

    def stop(self):
        self.inp.close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "ACP serve() did not exit at EOF"


@pytest.fixture(autouse=True)
def _no_lingering_hook():
    yield
    security.install_permission_hook(None)


def _new_session(b: Bridge, *, cwd=None) -> str:
    b.send("session/new", {"cwd": str(cwd or b.root)}, id="new-1")
    res = b.response("new-1")
    assert "result" in res, res
    return res["result"]["sessionId"]


def test_cancel_is_deterministic_and_emits_one_terminal_result(tmp_path):
    def run(b, task, apply, refine, plan):
        b.started.set()
        b.release.wait(5)
        return FakeRes()

    b = Bridge(tmp_path, run=run)
    sid = _new_session(b)
    b.send("session/prompt",
           {"sessionId": sid, "prompt": [{"type": "text", "text": "long"}]},
           id=5)
    assert b.started.wait(5)
    b.send("session/cancel", {"sessionId": sid}, id=6)
    cancelled = b.response(6)
    assert cancelled["result"]["cancelled"] is True
    b.release.set()
    res = b.response(5, timeout=10)
    assert res["result"]["stopReason"] == "cancelled", res
    # Exactly ONE terminal result frame for the cancelled prompt request.
    assert len(b.results_for(5)) == 1
    # The transport survives: a fresh prompt answers exactly once.
    b.send("session/prompt",
           {"sessionId": sid, "prompt": [{"type": "text", "text": "second"}]},
           id=7)
    res2 = b.response(7, timeout=10)
    assert res2["result"]["stopReason"] == "end_turn", res2
    assert len(b.results_for(7)) == 1
    assert not b.bridge._pending_perms
    b.stop()


def test_duplicate_finish_path_emits_one_result(tmp_path, monkeypatch):
    """A duplicated terminal/finish path (racing watcher or refusal) must never
    emit a second response for the same prompt request."""
    b = Bridge(tmp_path)
    orig = b.bridge._finish_prompt
    seen: list = []

    def _twice(prompt):
        seen.append(prompt.rpc_id)
        orig(prompt)
        orig(prompt)              # duplicate terminal frame/path

    monkeypatch.setattr(b.bridge, "_finish_prompt", _twice)
    sid = _new_session(b)
    b.send("session/prompt",
           {"sessionId": sid, "prompt": [{"type": "text", "text": "once"}]},
           id=3)
    res = b.response(3, timeout=10)
    assert res["result"]["stopReason"] == "end_turn", res
    assert len(b.results_for(3)) == 1
    assert not b.bridge._pending_perms
    b.stop()


def test_stale_permission_response_after_cancel_is_ignored(tmp_path):
    def run(b, task, apply, refine, plan):
        ok, _msg = security.request_permission(
            "shell", "run tests", detail="pytest -q", key="pytest")
        b.release.wait(5)
        res = FakeRes()
        res.reply = f"done:{ok}"
        return res

    b = Bridge(tmp_path, run=run)
    sid = _new_session(b)
    b.send("session/prompt",
           {"sessionId": sid,
            "prompt": [{"type": "text", "text": "perm"}]}, id=3)
    perm = b.wait(lambda f: f.get("method") == "session/request_permission",
                  "permission request")
    # Cancel while the permission request is still pending.
    b.send("session/cancel", {"sessionId": sid}, id=4)
    assert b.response(4)["result"]["cancelled"] is True
    b.release.set()
    res = b.response(3, timeout=10)
    assert res["result"]["stopReason"] == "cancelled", res
    # The stale permission response arrives after cancel/finish: ignored.
    b.reply(perm["id"], {"outcome": {"outcome": "selected",
                                     "optionId": "allow_once"}})
    time.sleep(0.3)
    assert len(b.results_for(3)) == 1
    assert not any("error" in f for f in b.results_for(3))
    assert not b.bridge._pending_perms
    # The bridge stays alive and answers a new request.
    b.send("initialize", {}, id=9)
    assert b.response(9)["result"]["protocolVersion"] == 1
    b.stop()


def test_permission_response_after_normal_finish_is_ignored(tmp_path):
    def run(b, task, apply, refine, plan):
        ok, _msg = security.request_permission(
            "shell", "run tests", detail="pytest -q", key="pytest")
        res = FakeRes()
        res.reply = f"done:{ok}"
        return res

    b = Bridge(tmp_path, run=run)
    sid = _new_session(b)
    b.send("session/prompt",
           {"sessionId": sid,
            "prompt": [{"type": "text", "text": "perm"}]}, id=3)
    perm = b.wait(lambda f: f.get("method") == "session/request_permission",
                  "permission request")
    b.reply(perm["id"], {"outcome": {"outcome": "selected",
                                     "optionId": "allow_once"}})
    res = b.response(3, timeout=10)
    assert res["result"]["stopReason"] == "end_turn", res
    # A duplicate/stale response with the same request id must be a no-op.
    b.reply(perm["id"], {"outcome": {"outcome": "selected",
                                     "optionId": "reject_once"}})
    time.sleep(0.3)
    assert len(b.results_for(3)) == 1
    b.send("initialize", {}, id=9)
    assert b.response(9)["result"]["protocolVersion"] == 1
    b.stop()


def test_crash_recovery_correlation_new_prompt_after_cancel(tmp_path):
    """After an interrupted (cancelled) prompt, the next prompt gets a fresh
    generation and correlates cleanly: one result, no stale pending
    permissions, no leaked frames from the interrupted turn."""
    state = {"n": 0}

    def run(b, task, apply, refine, plan):
        state["n"] += 1
        if state["n"] == 1:
            b.started.set()
            b.release.wait(5)
        return FakeRes()

    b = Bridge(tmp_path, run=run)
    sid = _new_session(b)
    b.send("session/prompt",
           {"sessionId": sid, "prompt": [{"type": "text", "text": "first"}]},
           id=1)
    assert b.started.wait(5)
    b.send("session/cancel", {"sessionId": sid}, id=2)
    assert b.response(2)["result"]["cancelled"] is True
    b.release.set()
    first = b.response(1, timeout=10)
    assert first["result"]["stopReason"] == "cancelled", first
    assert len(b.results_for(1)) == 1
    assert not b.bridge._pending_perms
    # Recovery: a new prompt on the same session correlates on its own.
    b.send("session/prompt",
           {"sessionId": sid, "prompt": [{"type": "text", "text": "second"}]},
           id=3)
    second = b.response(3, timeout=10)
    assert second["result"]["stopReason"] == "end_turn", second
    assert len(b.results_for(3)) == 1
    meta = second["result"].get("_meta", {}).get("pedacito", {})
    assert meta.get("session") == "s-1"
    assert not b.bridge._pending_perms
    b.stop()


def test_stop_reason_reports_timeout_honestly():
    """A "Timed out: ..." abort is an error stop, never misreported as a user
    cancellation even when the RPC result also carries cancelled=True."""
    frame = {"ok": False,
             "error": "Timed out: max_task_seconds (900s) reached",
             "result": {"cancelled": True}}
    assert acp._stop_reason(frame) == (
        "error", "Timed out: max_task_seconds (900s) reached")
    frame2 = {"ok": False,
              "error": "Timed out: progress_timeout (120s) reached",
              "result": {}}
    stop, error = acp._stop_reason(frame2)
    assert stop == "error" and error.startswith("Timed out: progress_timeout")
    # A real user cancel is still reported as cancelled.
    assert acp._stop_reason(
        {"ok": False, "error": "cancelled",
         "result": {"cancelled": True}}) == ("cancelled", "")
    assert acp._stop_reason({"ok": True, "result": {}}) == ("end_turn", "")


# --------------------------------------------------------------------------- #
# 5. ide_detect: runtime matrix, editors, local MCP, zero downloads, core intact
# --------------------------------------------------------------------------- #
def _detect(tmp_path, **overrides):
    from pedacito import ide_detect
    kwargs = dict(env={"HOME": str(tmp_path / "home")}, which={}, roots=[],
                  platform_name="linux", versions={},
                  opt_in_path=tmp_path / "optin.json")
    kwargs.update(overrides)
    return ide_detect.detect_integrations(**kwargs)


def test_ide_detect_editor_matrix(tmp_path):
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "zed").write_text("#!/bin/sh\n", encoding="utf-8")
    payload = _detect(tmp_path, which={"code": "/usr/bin/code"}, roots=[home])
    editors = {e["id"]: e for e in payload["editors"]}
    assert set(editors) == {"vscode", "zed"}
    assert editors["vscode"]["installed"] is True
    assert editors["vscode"]["path"] == "/usr/bin/code"
    # Zed is found by the roots scan even though `which` missed it.
    assert editors["zed"]["installed"] is True
    assert editors["zed"]["path"].endswith("zed")
    assert payload["ok"] is True
    assert payload["read_only"] is True
    assert payload["downloads_triggered"] is False
    assert payload["permissions_broadened"] is False
    for editor in payload["editors"]:
        assert editor["hint_en"].strip() and editor["hint_es"].strip()
        assert editor["opt_in_url"].startswith("https://")


def test_ide_detect_extension_marker_marks_configured(tmp_path):
    home = tmp_path / "home"
    ext = home / ".vscode" / "extensions" / "pedacito-official"
    ext.mkdir(parents=True)
    (ext / "package.json").write_text(
        json.dumps({"name": "pedacito.pedacito", "publisher": "pedacito"}),
        encoding="utf-8")
    payload = _detect(tmp_path, roots=[home])
    vscode = next(e for e in payload["editors"] if e["id"] == "vscode")
    assert vscode["extension_installed"] is True
    assert vscode["configured"] is True
    # Nothing is enabled by default: opt-in is explicit.
    assert vscode["enabled"] is False


def test_ide_detect_runtime_matrix(tmp_path):
    # present
    p = _detect(tmp_path,
                which={"node": "/usr/bin/node", "tsc": "/usr/bin/tsc"},
                versions={"node": "18.17.0", "typescript": "5.6.0"})
    assert p["runtime"]["node"]["status"] == "present"
    assert p["runtime"]["node"]["version"] == "18.17.0"
    assert p["runtime"]["node"]["optional"] is True
    assert p["runtime"]["typescript"]["status"] == "present"
    # missing (with EN/ES guidance)
    m = _detect(tmp_path, which={})
    assert m["runtime"]["node"]["status"] == "missing"
    assert "install Node.js" in m["runtime"]["node"]["guidance_en"]
    assert "no está instalado" in m["runtime"]["node"]["guidance_es"]
    assert "install TypeScript" in m["runtime"]["typescript"]["guidance_en"]
    # incompatible: too old, and unparseable versions are incompatible too
    i = _detect(tmp_path, which={"node": "/usr/bin/node"},
                versions={"node": "16.20.0"})
    assert i["runtime"]["node"]["status"] == "incompatible"
    assert "incompatible" in i["runtime"]["node"]["guidance_en"]
    u = _detect(tmp_path, which={"node": "/usr/bin/node"},
                versions={"node": "nightly"})
    assert u["runtime"]["node"]["status"] == "incompatible"
    # statuses are strictly bounded by the contract
    for runtime in ("node", "typescript"):
        assert p["runtime"][runtime]["status"] in {
            "present", "missing", "incompatible"}


def test_ide_detect_local_mcp_servers(tmp_path):
    cfg = Config()
    cfg.mcp_servers = {
        "local-http": {"url": "http://127.0.0.1:9/sse"},
        "local-stdio": {"command": sys.executable, "args": ["server.py"]},
    }
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"candidate": {"command": "x"}}}),
        encoding="utf-8")
    payload = _detect(tmp_path, cfg=cfg, project_root=proj,
                      roots=[tmp_path / "nohome"])
    rows = {r["id"]: r for r in payload["mcp_servers"]}
    assert rows["local-http"]["configured"] is True
    assert rows["local-http"]["transport"] == "http"
    assert rows["local-stdio"]["configured"] is True
    assert rows["local-stdio"]["transport"] == "stdio"
    # An inert .mcp.json candidate is reported but NOT configured/enabled.
    assert rows["candidate"]["configured"] is False


def test_ide_detect_never_downloads_or_spawns(tmp_path, monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError(
            "detection must never spawn processes or open the network")
    monkeypatch.setattr(subprocess, "run", _fail)
    monkeypatch.setattr(subprocess, "Popen", _fail)
    monkeypatch.setattr(subprocess, "check_output", _fail)
    monkeypatch.setattr(subprocess, "check_call", _fail)
    monkeypatch.setattr(urllib.request, "urlopen", _fail)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _fail)
    # Versions are injected for present runtimes so no probe subprocess runs.
    payload = _detect(tmp_path, which={"node": "/usr/bin/node", "tsc": ""},
                      versions={"node": "20.0.0"}, roots=[tmp_path])
    assert payload["runtime"]["node"]["status"] == "present"
    assert payload["runtime"]["typescript"]["status"] == "missing"
    assert payload["downloads_triggered"] is False
    assert payload["permissions_broadened"] is False
    assert payload["core"]["downloads_triggered"] is False
    assert payload["core"]["permissions_broadened"] is False


def test_ide_detect_enable_optin_and_refusals(tmp_path):
    from pedacito import ide_detect
    state = tmp_path / "optin.json"
    cfg = Config()
    cfg.mcp_servers = {"srv": {"url": "http://127.0.0.1:9/sse",
                               "trusted": False}}
    common = dict(cfg=cfg, state_path=state, env={"HOME": str(tmp_path)},
                  which={}, roots=[tmp_path], platform_name="linux")
    res = ide_detect.enable_integration("editor", "vscode", **common)
    assert res["ok"] is True and res["enabled"] is True
    assert res["downloads_triggered"] is False
    assert res["permissions_broadened"] is False
    assert res["config"]["autoInstall"] is False
    assert state.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(state.stat().st_mode) == 0o600
    # The opt-in is sticky and shows up in detection.
    payload = ide_detect.detect_integrations(
        cfg=cfg, env={"HOME": str(tmp_path)}, which={}, roots=[tmp_path],
        platform_name="linux", opt_in_path=state)
    vscode = next(e for e in payload["editors"] if e["id"] == "vscode")
    assert vscode["enabled"] is True and vscode["configured"] is True
    # MCP opt-in never broadens trust.
    res2 = ide_detect.enable_integration("mcp", "srv", **common)
    assert res2["ok"] is True
    assert res2["config"]["trusted"] is False
    assert res2["config"]["requires_permission_for_untrusted"] is True
    # Runtime opt-in returns on-demand guidance and installs nothing.
    res3 = ide_detect.enable_integration("runtime", "node", **common)
    assert res3["ok"] is True
    assert res3["action"] == "on_demand_guidance"
    assert res3["status"] == "missing"
    assert res3["guidance_en"].strip() and res3["guidance_es"].strip()
    assert res3["config"]["onDemandOnly"] is True
    # Refusals: unknown kind, unsafe id, unconfigured MCP server.
    bad1 = ide_detect.enable_integration("browser", "chrome", state_path=state)
    assert bad1["ok"] is False and bad1["refused"] is True
    bad2 = ide_detect.enable_integration("editor", "../../etc/passwd",
                                         state_path=state)
    assert bad2["ok"] is False and bad2["refused"] is True
    bad3 = ide_detect.enable_integration("mcp", "nope", cfg=cfg,
                                         state_path=state)
    assert bad3["ok"] is False and bad3["refused"] is True


def test_core_offline_python_intact_after_detection(tmp_path):
    """Detection + opt-in never mutate the live config; the offline Python
    core has zero dependency on any optional integration."""
    cfg = Config()
    before = dict(cfg.__dict__)
    payload = _detect(tmp_path, roots=[tmp_path])
    assert dict(cfg.__dict__) == before, "detection mutated the config"
    core = payload["core"]
    assert core["offline_python"] is True
    assert core["python_only_core"] is True
    assert core["requires_node"] is False
    assert core["requires_typescript"] is False
    assert core["requires_editor"] is False
    assert core["optional_integrations_isolated"] is True
    # The offline core keeps working with every optional integration absent.
    assert mcp.render(Config()) == ""
    assert mcp.catalog(Config()) == []


# --------------------------------------------------------------------------- #
# 6. CLI `pedacito ide` smoke
# --------------------------------------------------------------------------- #
def test_cli_ide_status_json(tmp_path, capsys, monkeypatch):
    from pedacito import ide_detect
    monkeypatch.setattr(
        ide_detect, "_default_state_path",
        lambda: tmp_path / "state" / ide_detect.OPT_IN_FILENAME)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    empty_bin = tmp_path / "emptybin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    rc = cli.main(["ide", "json"])
    out = capsys.readouterr().out
    assert rc == 0, out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert isinstance(payload["editors"], list)
    assert isinstance(payload["mcp_servers"], list)
    assert payload["runtime"]["node"]["status"] in {
        "present", "missing", "incompatible"}
    assert payload["downloads_triggered"] is False
    assert payload["core"]["offline_python"] is True


def test_cli_ide_enable_and_refusal(tmp_path, capsys, monkeypatch):
    from pedacito import ide_detect
    state = tmp_path / "state" / ide_detect.OPT_IN_FILENAME
    monkeypatch.setattr(ide_detect, "_default_state_path", lambda: state)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    empty_bin = tmp_path / "emptybin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    rc = cli.main(["ide", "enable", "editor", "vscode", "--json"])
    out = capsys.readouterr().out
    assert rc == 0, out
    res = json.loads(out)
    assert res["ok"] is True and res["id"] == "vscode"
    assert state.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(state.stat().st_mode) == 0o600
    # An unsupported kind is refused with rc 2 and writes no state change.
    rc2 = cli.main(["ide", "enable", "browser", "chrome", "--json"])
    out2 = capsys.readouterr().out
    assert rc2 == 2, out2
    assert json.loads(out2)["refused"] is True


# --------------------------------------------------------------------------- #
# 7. Plan 09 subagent regressions
# --------------------------------------------------------------------------- #
class FakeBus:
    def __init__(self):
        self.events: list = []

    def emit(self, kind, **fields):
        self.events.append((kind, fields))


def _parent(tmp_path, **cfg_values):
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    cfg = Config(**cfg_values)
    ctx = session_ctx.SessionContext(root=root, cfg=cfg, mode="interactive")
    ctx.event_bus = FakeBus()
    return ctx


def _git_repo(root: Path) -> bool:
    if not shutil.which("git"):
        return False
    (root / "README.md").write_text("init\n", encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    for cmd in (["git", "init"],
                ["git", "config", "user.email", "t@example.com"],
                ["git", "config", "user.name", "t"],
                ["git", "add", "."],
                ["git", "commit", "-m", "init"]):
        result = subprocess.run(cmd, cwd=str(root), shell=False,
                                capture_output=True, text=True,
                                encoding="utf-8", env=env)
        if result.returncode != 0:
            return False
    return True


def _commit_all(root: Path) -> None:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    for cmd in (["git", "add", "."], ["git", "commit", "-m", "files"]):
        subprocess.run(cmd, cwd=str(root), shell=False, capture_output=True,
                       text=True, encoding="utf-8", env=env, check=False)


def test_scoped_engine_scope_semantics():
    """`_ScopedPolicyEngine`: an omitted/empty scope never denies; an explicit
    disjoint scope still denies out-of-scope file capabilities."""
    class Base:
        def evaluate(self, req, *args, **kwargs):
            return policy.PolicyDecision("allow", "base", "ok")

    base = Base()
    empty = subagent._ScopedPolicyEngine(base, ())
    decision = empty.evaluate(
        policy.PolicyRequest(capability="write", target="pedacito/mcp.py"))
    assert decision.decision == "allow"
    decision = empty.evaluate(
        policy.PolicyRequest(capability="edit", target="pedacito/mcp.py"))
    assert decision.decision == "allow"

    scoped = subagent._ScopedPolicyEngine(base, ("docs/**",))
    denied = scoped.evaluate(
        policy.PolicyRequest(capability="write", target="pedacito/mcp.py"))
    assert denied.decision == "deny"
    assert denied.matched_rule == "evidence_scope"
    allowed = scoped.evaluate(
        policy.PolicyRequest(capability="write", target="docs/notes.md"))
    assert allowed.decision == "allow"
    # Pattern/query capabilities target text, not paths: never scope-confined.
    grep = scoped.evaluate(
        policy.PolicyRequest(capability="grep", target="pedacito/mcp.py"))
    assert grep.decision == "allow"


def test_general_worktree_omitted_scope_allows_in_workspace_edits(tmp_path):
    """A single `general` worktree worker with an omitted evidence_scope must
    not be denied edit_file/write_file on valid in-workspace repo files."""
    parent = _parent(tmp_path, allow_write=True)
    if not _git_repo(parent.root):
        pytest.skip("git is not available")
    (parent.root / "pedacito").mkdir(exist_ok=True)
    (parent.root / "pedacito" / "mcp.py").write_text("# module\n",
                                                     encoding="utf-8")
    _commit_all(parent.root)
    decisions: dict = {}

    def runner(ctx, spec):
        # The edit_file/write_file tool actions resolve to the policy-layer
        # `write` capability; evaluate it exactly as the tool pipeline does.
        decisions["write"] = ctx.policy.evaluate(
            policy.PolicyRequest(capability="write", target="pedacito/mcp.py"))
        # An omitted scope must not attach the scope-confined engine at all.
        decisions["engine_type"] = type(ctx.policy).__name__
        # The worker edits the valid in-workspace repo file for real.
        target = ctx.root / "pedacito" / "mcp.py"
        assert target.is_file()
        target.write_text("# module\n\nWP91003_CHILD_MARKER = True\n",
                          encoding="utf-8")
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        "edited mcp.py", [])

    outcomes = subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "edit the module", ())],
        runner=runner)
    assert outcomes and outcomes[0].ok, outcomes[0].digest
    assert decisions["engine_type"] != "_ScopedPolicyEngine"
    decision = decisions["write"]
    assert decision.matched_rule != "evidence_scope", decision
    assert decision.decision != "deny", decision
    if outcomes[0].patch_result is not None:
        assert outcomes[0].patch_result.action in ("applied", "review")
    # The in-workspace edit landed (patch-back applied it to the parent).
    assert "WP91003_CHILD_MARKER" in \
        (parent.root / "pedacito" / "mcp.py").read_text(encoding="utf-8")


def test_general_worktree_explicit_scope_still_denies_out_of_scope(tmp_path):
    """An explicit disjoint evidence_scope still denies writes outside the
    partition (the ARCH-18 guarantee the fix must not weaken)."""
    parent = _parent(tmp_path, allow_write=True)
    if not _git_repo(parent.root):
        pytest.skip("git is not available")
    (parent.root / "pedacito").mkdir(exist_ok=True)
    (parent.root / "pedacito" / "mcp.py").write_text("# module\n",
                                                     encoding="utf-8")
    (parent.root / "docs").mkdir(exist_ok=True)
    (parent.root / "docs" / "notes.md").write_text("notes\n", encoding="utf-8")
    _commit_all(parent.root)
    decisions: dict = {}

    def runner(ctx, spec):
        decisions["out"] = ctx.policy.evaluate(
            policy.PolicyRequest(capability="write", target="pedacito/mcp.py"))
        decisions["in"] = ctx.policy.evaluate(
            policy.PolicyRequest(capability="write", target="docs/notes.md"))
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        "checked", [])

    subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "docs only", ("docs/**",))],
        runner=runner)
    assert decisions["out"].decision == "deny"
    assert decisions["out"].matched_rule == "evidence_scope"
    assert decisions["in"].decision != "deny"


def test_shell_grant_inherits_to_general_child_but_stays_narrow(tmp_path):
    """The parent's sandboxed workspace shell grant propagates to a `general`
    worktree child (routine pytest/node/git), while destructive, out-of-tree,
    git-push and shell-chained commands stay blocked."""
    parent = _parent(tmp_path, allow_shell=True, allow_write=True)
    if not _git_repo(parent.root):
        pytest.skip("git is not available")
    _commit_all(parent.root)
    seen: dict = {}

    def runner(ctx, spec):
        cfg = ctx.cfg
        seen["shell_flag"] = bool(
            getattr(cfg, "_subagent_inherited_workspace_shell", False))
        seen["write_flag"] = bool(
            getattr(cfg, "_subagent_inherited_workspace_write", False))
        seen["allow_shell"] = bool(cfg.allow_shell)
        root = ctx.root
        for cmd in ("pytest -q", "python -m pytest -q", "node script.js",
                    "git status"):
            seen[cmd] = security.sandbox_workspace_shell_allowed(cmd, root=root)
        seen["rm"] = security.sandbox_workspace_shell_allowed(
            "rm -rf /tmp/x", root=root)
        seen["out_of_tree"] = security.sandbox_workspace_shell_allowed(
            "python /etc/evil.py", root=root)
        seen["git_push"] = security.sandbox_workspace_shell_allowed(
            "git push origin main", root=root)
        seen["chained"] = security.sandbox_workspace_shell_allowed(
            "pytest -q && rm -rf /", root=root)
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        "ok", [])

    subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "work", ())], runner=runner)
    # The inherited grants propagated to the general child...
    assert seen["shell_flag"] is True
    assert seen["write_flag"] is True
    assert seen["allow_shell"] is True
    # ...routine workspace commands pass the narrowed sandbox guard...
    assert seen["pytest -q"] is True
    assert seen["python -m pytest -q"] is True
    assert seen["node script.js"] is True
    assert seen["git status"] is True
    # ...while destructive / out-of-tree / push / chained commands stay blocked.
    assert seen["rm"] is False
    assert seen["out_of_tree"] is False
    assert seen["git_push"] is False
    assert seen["chained"] is False


def test_explore_child_never_inherits_shell_or_write(tmp_path):
    """Read-only roles never inherit the parent's shell/write grants."""
    parent = _parent(tmp_path, allow_shell=True, allow_write=True)
    seen: dict = {}

    def runner(ctx, spec):
        cfg = ctx.cfg
        seen["shell_flag"] = bool(
            getattr(cfg, "_subagent_inherited_workspace_shell", False))
        seen["write_flag"] = bool(
            getattr(cfg, "_subagent_inherited_workspace_write", False))
        seen["allow_shell"] = bool(cfg.allow_shell)
        seen["allow_write"] = bool(cfg.allow_write)
        seen["mode"] = ctx.policy.mode
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True,
                                        "ok", [])

    subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("explore", "read", ("src/**",))],
        runner=runner)
    assert seen["shell_flag"] is False
    assert seen["write_flag"] is False
    assert seen["allow_shell"] is False
    assert seen["allow_write"] is False
    assert seen["mode"] == "plan"


def test_denylist_out_of_tree_and_protected_config_still_block(tmp_path):
    """The PolicyEngine denylist, out-of-tree paths and --protect-config
    blocks stay strictly enforced alongside the inherited grants."""
    root = tmp_path / "proj"
    root.mkdir()
    cfg = Config(allow_shell=True)
    engine = policy.PolicyEngine(
        cfg, root=root, policy_doc={"commands": {"deny": ["rm*"]}})
    denied = engine.evaluate(
        policy.PolicyRequest(capability="run", target="rm -rf /tmp/x"))
    assert denied.decision == "deny"
    routine = engine.evaluate(
        policy.PolicyRequest(capability="run", target="pytest -q"))
    assert routine.decision != "deny"
    # Out-of-tree writes are refused outright.
    plain = policy.PolicyEngine(Config(), root=root)
    escape = plain.evaluate(
        policy.PolicyRequest(capability="write", target="/etc/evil.py"))
    assert escape.decision == "deny"
    assert escape.matched_rule == "policy:path_escape"
    # --protect-config: the configured protected path blocks both direct
    # writes and shell path tokens, while routine commands still pass.
    protected = root / "config.toml"
    protected.write_text("x=1\n", encoding="utf-8")
    isolation.configure_protect_config([protected])
    try:
        assert isolation.protected_config_blocked(protected) is True
        assert security.sandbox_workspace_shell_allowed(
            "pytest config.toml", root=root) is False
        assert security.sandbox_workspace_shell_allowed(
            f"pytest {protected}", root=root) is False
        assert security.workspace_write_scope_allowed(
            raw_key="allow_write", setting_key="allow_write",
            detail="config.toml", target_path=str(protected),
            project_root=str(root)) is False
        assert security.sandbox_workspace_shell_allowed(
            "pytest -q", root=root) is True
    finally:
        isolation.reset_protect_config()


# --------------------------------------------------------------------------- #
# 8. Honest timeout stop reasons (loop/jobs classifier + messages)
# --------------------------------------------------------------------------- #
def test_timeout_stop_messages_are_honest():
    from pedacito.loop import types as loop_types
    assert loop_types.timeout_stop_message(
        "max_task_seconds", 900) \
        == "Timed out: max_task_seconds (900s) reached"
    assert loop_types.timeout_stop_message(
        "progress_timeout", 120) \
        == "Timed out: progress_timeout (120s) reached"
    assert loop_types.timeout_stop_message("max_task_seconds", None) \
        == "Timed out: max_task_seconds reached"
    # server_stall normalizes to progress_timeout.
    assert loop_types.timeout_reason_from_text(
        "server_stall: no response") [0] == "progress_timeout"
    assert loop_types.timeout_reason_from_text(
        "wall clock >= max_task_seconds=900") == (
        "max_task_seconds", "Timed out: max_task_seconds (900s) reached")
    stall = "no response or token progress for 130.0s (progress_timeout=120s)"
    assert loop_types.timeout_reason_from_text(stall) == (
        "progress_timeout", "Timed out: progress_timeout (120s) reached")
    # Ordinary errors and real user cancellations are NOT timeouts.
    assert loop_types.timeout_reason_from_text("ordinary error") == ("", "")
    assert loop_types.timeout_reason_from_text("Stopped by user") == ("", "")


def test_jobs_classifier_reports_explicit_timeout_reason():
    from pedacito.gui import jobs
    assert jobs._budget_abort_stop_reason(
        "wall clock >= max_task_seconds=900") \
        == "Timed out: max_task_seconds (900s) reached"
    assert jobs._budget_abort_stop_reason(
        "no response or token progress (progress_timeout=120s)") \
        == "Timed out: progress_timeout (120s) reached"
    assert jobs._budget_abort_stop_reason("Stopped by user") == ""


def test_timeout_stop_info_normalizes_cancelled_timeout():
    """A timeout abort surfacing as a cancelled reason is relabelled with the
    explicit honest message, never left as an opaque "cancelled"."""
    from pedacito.loop import types as loop_types
    cfg = SimpleNamespace(progress_timeout=120.0, max_task_seconds=900.0)
    reason, message = loop_types.timeout_stop_info(
        stop_reason="cancelled", error="Timed out: max_task_seconds (900s) "
                                      "reached", cfg=cfg)
    assert message.startswith("Timed out:")
    reason2, message2 = loop_types.timeout_stop_info(
        stop_reason="progress_timeout", cfg=cfg)
    assert reason2 == "progress_timeout"
    assert message2 == "Timed out: progress_timeout (120s) reached"
