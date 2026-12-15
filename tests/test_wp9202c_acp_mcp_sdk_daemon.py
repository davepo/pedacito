"""WP-9202 section 3: ACP cancel ownership, MCP cache invalidation,
SDK protocol parity/permissions/recovery, daemon SSE replay and restart CLI.

Every test exercises a real boundary: the ACP JSON-RPC bridge over
queue-backed stdio, real MCP stdio child processes, real SDK subprocesses
(Python + Node), a real loopback daemon HTTP/SSE server, and the real CLI
argparse parser.
"""
from __future__ import annotations

import asyncio
import builtins
import io
import json
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, daemon, mcp, rpc, security, session_ctx  # noqa: E402
from pedacito import acp, config as config_mod, secrets_store, workspace  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.sdk import (  # noqa: E402
    AsyncPedacitoClient,
    PedacitoClient,
    ProtocolMismatchError,
    RpcClosedError,
    check_protocol,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean_hooks_and_mcp():
    yield
    security.install_permission_hook(None)
    mcp.close_all()


# ---------------------------------------------------------------------------
# ACP session-targeted cancel
# ---------------------------------------------------------------------------

class _LineIn:
    def __init__(self):
        self.q: "queue.Queue[str]" = queue.Queue()

    def feed(self, obj) -> None:
        self.q.put(json.dumps(obj) + "\n")

    def close(self) -> None:
        self.q.put("")

    def readline(self) -> str:
        return self.q.get()


class _LineOut:
    def __init__(self):
        self._frames: list[dict] = []
        self._lock = threading.Lock()

    def write(self, s: str) -> None:
        with self._lock:
            for line in s.splitlines():
                if line.strip():
                    self._frames.append(json.loads(line))

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def frames(self) -> list[dict]:
        with self._lock:
            return list(self._frames)


class _FakeRes:
    reply = "done"
    applied = False
    results: list = []
    steps: list = []
    tests_ok = None
    ok = True
    stats = {"calls": 1, "prompt_tokens": 1, "completion_tokens": 1,
             "cost": 0.0, "seconds": 0.01, "session": "s-1"}


class _AcpBridge:
    def __init__(self, tmp_path: Path, run):
        self.root = Path(tmp_path).resolve()
        self.inp = _LineIn()
        self.out = _LineOut()
        self.server = rpc.RpcServer(
            run=run, explain=lambda q: f"about {q}",
            status=lambda: {"model": "fake"}, switch=lambda r, k: r,
            permission_timeout=5.0)
        self.bridge = acp.AcpServer(
            self.server, project_root=self.root, input_stream=self.inp,
            output_stream=self.out)
        self.thread = threading.Thread(target=self.bridge.serve, daemon=True)
        self.thread.start()
        assert self.server.wait_ready(5.0), "ACP server did not become ready"

    def send(self, method, params=None, *, id=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if id is not None:
            msg["id"] = id
        if params is not None:
            msg["params"] = params
        self.inp.feed(msg)
        return id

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
            lambda f: f.get("id") == req_id
            and ("result" in f or "error" in f),
            f"response to {req_id}", timeout)

    def new_session(self, req_id):
        self.send("session/new", {"cwd": str(self.root)}, id=req_id)
        result = self.response(req_id)["result"]
        return result["sessionId"]

    def stop(self):
        self.inp.close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


def test_acp_cancel_is_scoped_to_the_active_session(tmp_path):
    gates = {
        task: (threading.Event(), threading.Event())
        for task in ("slow-b", "slow-a", "slow-own")
    }

    def run(task, apply=False, refine=None, plan=None):
        started, release = gates[task]
        started.set()
        release.wait(timeout=5)
        res = _FakeRes()
        res.reply = f"done:{task}"
        return res

    b = _AcpBridge(tmp_path, run)
    sid_a = b.new_session("new-a")
    sid_b = b.new_session("new-b")
    try:
        # Active run belongs to B; cancelling inactive A must be a no-op and
        # leave B's run to finish normally.
        b.send("session/prompt", {
            "sessionId": sid_b,
            "prompt": [{"type": "text", "text": "slow-b"}],
        }, id=10)
        assert gates["slow-b"][0].wait(5)
        b.send("session/cancel", {"sessionId": sid_a}, id=11)
        noop = b.response(11)["result"]
        assert noop["cancelled"] is False and noop["active"] is True
        gates["slow-b"][1].set()
        finished_b = b.response(10, timeout=10)
        assert finished_b["result"]["stopReason"] == "end_turn", finished_b

        # Reverse direction: active A, cancel inactive B must not kill A.
        b.send("session/prompt", {
            "sessionId": sid_a,
            "prompt": [{"type": "text", "text": "slow-a"}],
        }, id=12)
        assert gates["slow-a"][0].wait(5)
        b.send("session/cancel", {"sessionId": sid_b}, id=13)
        noop2 = b.response(13)["result"]
        assert noop2["cancelled"] is False and noop2["active"] is True
        gates["slow-a"][1].set()
        finished_a = b.response(12, timeout=10)
        assert finished_a["result"]["stopReason"] == "end_turn", finished_a

        # Own-session cancel still dispatches the RPC cancel and cancels it.
        b.send("session/prompt", {
            "sessionId": sid_a,
            "prompt": [{"type": "text", "text": "slow-own"}],
        }, id=14)
        assert gates["slow-own"][0].wait(5)
        b.send("session/cancel", {"sessionId": sid_a}, id=15)
        own = b.response(15)["result"]
        assert own["cancelled"] is True
        gates["slow-own"][1].set()
        cancelled = b.response(14, timeout=10)
        assert cancelled["result"]["stopReason"] == "cancelled", cancelled
    finally:
        for _started, release in gates.values():
            release.set()
        b.stop()


# ---------------------------------------------------------------------------
# MCP cache invalidation + logout without optional keyring
# ---------------------------------------------------------------------------

_MCP_CHILD = r'''
import json, sys
TAG = sys.argv[1]
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    if rid is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {},
                  "serverInfo": {"name": TAG, "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{
            "name": "echo_" + TAG,
            "description": "echo " + TAG,
            "inputSchema": {"type": "object", "properties": {}}}]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": TAG}]}
    else:
        result = {}
    sys.stdout.write(json.dumps(
        {"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
    sys.stdout.flush()
'''


def _named_cfg(tmp_path: Path, tag: str) -> Config:
    script = tmp_path / "mcp_child.py"
    script.write_text(_MCP_CHILD, encoding="utf-8")
    cfg = Config()
    cfg.enable_mcp = True
    cfg.sources = {}
    cfg.mcp_servers = {
        "docs": {"command": sys.executable,
                 "args": [str(script), tag],
                 "trusted": True},
    }
    return cfg


def test_mcp_spec_fingerprint_edit_delete_reaps_children_across_roots(
        tmp_path, monkeypatch):
    mcp.close_all()
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    cfg_v1 = _named_cfg(tmp_path, "v1")
    cfg_v2 = _named_cfg(tmp_path, "v2")
    ctx_a = session_ctx.SessionContext(session_id="sess-a", root=root_a)
    ctx_b = session_ctx.SessionContext(session_id="sess-b", root=root_b)

    with session_ctx.use_session(ctx_a):
        assert mcp.list_mcp_tools(cfg_v1)[0]["name"] == "echo_v1"
    session_a_v1 = mcp._NAMED_SESSIONS["sess-a\x00docs"]
    assert session_a_v1.proc.poll() is None
    pid_a1 = session_a_v1.proc.pid
    with session_ctx.use_session(ctx_b):
        assert mcp.list_mcp_tools(cfg_v1)[0]["name"] == "echo_v1"
    session_b = mcp._NAMED_SESSIONS["sess-b\x00docs"]
    assert session_b.proc.poll() is None
    pid_b = session_b.proc.pid

    # Editing the spec changes its fingerprint: the old session in that
    # session is reaped and the tool catalog is rebuilt with the new tool.
    with session_ctx.use_session(ctx_a):
        assert mcp.list_mcp_tools(cfg_v2)[0]["name"] == "echo_v2"
    session_a_v2 = mcp._NAMED_SESSIONS["sess-a\x00docs"]
    assert session_a_v2 is not session_a_v1
    assert session_a_v2.proc.pid != pid_a1
    assert session_a_v1.proc.poll() is not None
    old_a_keys = [
        k for k in mcp._NAMED_TOOLS
        if isinstance(k, tuple) and len(k) >= 2
        and k[0] == str(root_a.resolve()) and k[1] == "docs"
        and k[2] == mcp._named_spec_fingerprint(
            mcp.named_servers(cfg_v1)["docs"])
    ]
    assert old_a_keys == []

    # Delete/forget from a context with no session id invalidates every cached
    # named session and tool catalog across sessions and project roots.
    assert any(
        isinstance(k, tuple) and k[1] == "docs"
        and k[0] == str(root_b.resolve())
        for k in mcp._NAMED_TOOLS
    )
    mcp.forget_server("docs")
    assert "sess-a\x00docs" not in mcp._NAMED_SESSIONS
    assert "sess-b\x00docs" not in mcp._NAMED_SESSIONS
    assert not any(
        isinstance(k, tuple) and k[1] == "docs" for k in mcp._NAMED_TOOLS
    )
    assert not any(
        isinstance(k, tuple) and k[1] == "docs"
        for k in mcp._NAMED_TOOLS_TIME
    )
    assert session_a_v2.proc.poll() is not None
    assert session_b.proc.poll() is not None
    # Old pids are gone (no live orphan child left behind). Use the
    # cross-platform probe: os.kill(pid, 0) is not an existence check on
    # Windows (it is TerminateProcess for signal 0).
    for pid in (pid_a1, pid_b):
        assert not workspace._pid_alive(pid)


def test_mcp_logout_non_oauth_does_not_require_keyring(
        tmp_path, capsys, monkeypatch):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[server]\nbase_url = "http://127.0.0.1:1/v1"\nmodel = "m"\n'
        '[mcp_servers.docs]\ncommand = "python"\nargs = ["s.py"]\n',
        encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)

    def _no_keyring(*_a, **_k):
        raise secrets_store.SecretStoreError(
            "keyring package is not installed (blocked in test)")

    monkeypatch.setattr(secrets_store, "_load_keyring", _no_keyring)
    # Also simulate the package being absent for any other import path.
    real_import = builtins.__import__

    def _blocked_import(name, *args, **kwargs):
        if name == "keyring":
            raise ImportError("keyring blocked in test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)

    rc = cli.main(["mcp", "logout", "docs", "--root", str(tmp_path)])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert "Logged out of docs" in captured.out


# ---------------------------------------------------------------------------
# SDK protocol parity, permissions, changed and crashed-worker recovery
# ---------------------------------------------------------------------------

_SDK_FAKE_SERVER = r'''
import json, os, sys

VERSION = sys.argv[1] if len(sys.argv) > 1 else "0.5.2"
CAPS = {"sessions": True, "sdk_conformance": True, "disabled": False}
DECISIONS = ["allow_once", "allow_run", "allow_session",
             "allow_always", "always_allow", "deny"]
pending = None

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def result_frame(rid, reply, changed=None):
    return {"kind": "result", "id": rid, "req_id": str(rid),
            "reply": reply, "applied": changed is not None,
            "changed": changed, "blockers": [], "steps": 1,
            "tests_ok": None, "cost": {"calls": 1, "seconds": 0.01},
            "session": "fake-1"}

def response(rid, method, result=None, error=None):
    frame = {"kind": "rpc_response", "id": rid, "method": method,
             "ok": error is None}
    if error is not None:
        frame["error"] = str(error)
    else:
        frame["result"] = result if result is not None else {}
    return frame

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method == "hello":
        emit(response(rid, method, {
            "protocol_version": VERSION, "capabilities": CAPS,
            "additive_field": 42}))
    elif method == "status":
        emit(response(rid, method, {
            "busy": False, "pid": os.getpid(), "additive_status": True}))
    elif method == "explain":
        question = str(params.get("question") or "")
        if question == "crash":
            os._exit(7)
        emit({"kind": "reply", "id": rid, "req_id": str(rid),
              "reply": "about " + question})
        emit(response(rid, method, {"reply": "about " + question}))
    elif method == "ask":
        task = str(params.get("task") or "")
        if task == "crash":
            os._exit(9)
        if task == "edit":
            # Reproduce the real engine streamed frame: changed is null, while
            # the terminal rpc_response carries the applied changed list.
            emit(result_frame(rid, "applied", changed=None))
            emit(response(rid, method, {
                "reply": "applied", "applied": True,
                "changed": ["alpha.py"], "blockers": [], "steps": 2,
                "tests_ok": True, "cost": {"calls": 1}}))
        elif task in ("perm-vocab", "perm-novocab"):
            frame = {
                "kind": "permission_request", "id": rid,
                "req_id": str(rid), "request_id": "perm-1",
                "category": "shell", "key": "touch x",
                "action_summary": "touch x", "detail": "",
                "risk_level": "medium", "timeout_seconds": 5.0,
            }
            if task == "perm-vocab":
                frame["decision_vocabulary"] = list(DECISIONS)
            emit(frame)
            pending = {"rid": rid, "method": method}
        else:
            emit(result_frame(rid, "ok", changed=[]))
            emit(response(rid, method, {
                "reply": "ok", "applied": False, "changed": []}))
    elif method == "permission_reply":
        decision = str(params.get("decision") or "")
        request_id = str(params.get("request_id") or "")
        emit(response(rid, method,
                      {"request_id": request_id, "decision": decision}))
        if pending is not None and decision in DECISIONS:
            ask_rid = pending["rid"]
            emit(result_frame(ask_rid, "decision:" + decision, changed=None))
            emit(response(ask_rid, pending["method"], {
                "reply": "decision:" + decision, "applied": False,
                "changed": []}))
            pending = None
    elif method == "cancel":
        emit(response(rid, method, {"cancelled": True, "active": False}))
    else:
        emit(response(rid, method, error="unknown method " + method))
'''


def _write_sdk_fake(tmp_path: Path) -> Path:
    script = tmp_path / "fake_sdk_server.py"
    script.write_text(_SDK_FAKE_SERVER, encoding="utf-8")
    return script


def test_rpc_permission_request_includes_full_decision_vocabulary():
    buf = io.StringIO()

    def run(task, apply=False, refine=None, plan=None):
        ok, _detail = security.request_permission(
            "shell", "touch probe", key="touch probe")
        res = _FakeRes()
        res.reply = str(ok)
        return res

    out = rpc.RpcOut(buf, lambda: None)
    server = rpc.RpcServer(
        run=run, explain=lambda q: q, status=lambda: {},
        switch=lambda r, k: r, output=out, permission_timeout=5.0)
    prev = security.permission_handler()
    security.install_permission_hook(server._permission_request)
    try:
        assert server.dispatch({
            "id": 1, "method": "ask",
            "params": {"task": "gate", "events": False}}) is None
        perm = None
        deadline = time.time() + 5
        while time.time() < deadline:
            frames = [json.loads(line) for line in buf.getvalue().splitlines()
                      if line.strip()]
            perm = next((f for f in frames
                         if f.get("kind") == "permission_request"), None)
            if perm is not None:
                break
            time.sleep(0.02)
        assert perm is not None, buf.getvalue()
        vocab = perm.get("decision_vocabulary")
        assert isinstance(vocab, list)
        assert "allow_session" in vocab
        assert set(vocab) == set(rpc._DECISIONS)
        reply = server.dispatch({
            "id": 2, "method": "permission_reply",
            "params": {"request_id": perm["request_id"],
                       "decision": "allow_session"}})
        assert reply is not None and reply.get("ok") is True
        deadline = time.time() + 5
        while time.time() < deadline and server._busy.is_set():
            time.sleep(0.02)
        assert not server._busy.is_set()
    finally:
        security.install_permission_hook(prev)


def test_python_sdk_protocol_parity_permissions_changed_and_crash(tmp_path):
    # Shared normative protocol matrix.
    for version in ("0.5.2", "0.4.0", "0.6.0"):
        check_protocol(version)
    for version in ("1.0.0", "0.5.2-beta", "0.5.foo", "0.5.2.1",
                    "0x.5", "0.6.0-extra", "v0.5.2", "", "nonsense"):
        with pytest.raises(ProtocolMismatchError):
            check_protocol(version)

    fake = _write_sdk_fake(tmp_path)
    seen: list[tuple[str, ...]] = []

    def on_permission(request):
        seen.append(tuple(request.decision_vocabulary))
        return "allow_session"

    client = PedacitoClient(
        tmp_path, argv=[sys.executable, str(fake), "0.6.0"],
        timeout_s=10.0, on_permission=on_permission)
    try:
        hello = client.start()
        assert hello["protocol_version"] == "0.6.0"
        assert hello["additive_field"] == 42

        edited = client.ask("edit")
        assert edited.applied is True
        assert edited.changed == ("alpha.py",)

        with_vocab = client.ask("perm-vocab", events=False)
        assert with_vocab.reply == "decision:allow_session"
        assert "allow_session" in seen[-1]

        without_vocab = client.ask("perm-novocab", events=False)
        assert without_vocab.reply == "decision:allow_session"
        assert "allow_session" in seen[-1]

        # Crashed idle worker: direct next call detects/reaps it, respawns and
        # returns a fresh PID; explicit start() reuses the live replacement.
        pid1 = client.status()["pid"]
        client._proc.kill()
        client._proc.wait(timeout=5)
        pid2 = client.status()["pid"]
        assert pid2 != pid1
        assert client.start()["protocol_version"] == "0.6.0"
        assert client.status()["pid"] == pid2

        # Crash mid-request raises once, then the next call recovers cleanly.
        with pytest.raises(RpcClosedError):
            client.explain("crash")
        pid3 = client.status()["pid"]
        assert pid3 != pid2
    finally:
        client.close()

    # Malformed or major-mismatch server versions are rejected on start and
    # the child is not left running.
    for bad in ("0.5.2-beta", "0.5.foo", "1.0.0"):
        bad_client = PedacitoClient(
            tmp_path, argv=[sys.executable, str(fake), bad],
            timeout_s=10.0)
        with pytest.raises(ProtocolMismatchError):
            bad_client.start()
        bad_client.close()


def test_async_python_sdk_changed_permission_and_crash_recovery(tmp_path):
    fake = _write_sdk_fake(tmp_path)
    seen: list[tuple[str, ...]] = []

    def on_permission(request):
        seen.append(tuple(request.decision_vocabulary))
        return "allow_session"

    async def scenario():
        client = AsyncPedacitoClient(
            tmp_path, argv=[sys.executable, str(fake), "0.6.0"],
            timeout_s=10.0, on_permission=on_permission)
        try:
            await client.start()
            edited = await client.ask("edit")
            assert edited.applied is True
            assert edited.changed == ("alpha.py",)
            perm = await client.ask("perm-novocab", events=False)
            assert perm.reply == "decision:allow_session"
            assert "allow_session" in seen[-1]
            pid1 = (await client.status())["pid"]
            client._proc.kill()
            await client._proc.wait()
            pid2 = (await client.status())["pid"]
            assert pid2 != pid1
        finally:
            await client.close()

    asyncio.run(scenario())


def test_js_sdk_matches_protocol_permissions_capabilities_and_changed(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    fake = _write_sdk_fake(tmp_path)
    sdk_url = (REPO_ROOT / "sdks" / "js" / "src" / "index.mjs").as_uri()
    js_script = f"""
import assert from "node:assert/strict";
import {{ checkProtocol, PedacitoClient, ProtocolMismatchError, DECISIONS }} from {json.dumps(sdk_url)};

for (const good of ["0.5.2", "0.4.0", "0.6.0"]) checkProtocol(good);
for (const bad of ["1.0.0", "0.5.2-beta", "0.5.foo", "0.5.2.1",
                   "0x.5", "0.6.0-extra", "v0.5.2", "", "nonsense"]) {{
  assert.throws(() => checkProtocol(bad), ProtocolMismatchError, bad);
}}
assert.ok(DECISIONS.includes("allow_session"));

const seen = [];
const make = (version) => new PedacitoClient(".", {{
  argv: [{json.dumps(sys.executable)}, {json.dumps(str(fake))}, version],
  timeoutMs: 10000,
  onPermission: (request) => {{
    seen.push(Array.from(request.decision_vocabulary || []));
    return "allow_session";
  }},
}});

const client = make("0.6.0");
const hello = await client.start();
assert.equal(hello.protocol_version, "0.6.0");
assert.equal(hello.additive_field, 42);
assert.ok(Array.isArray(client.capabilities));
assert.ok(client.capabilities.includes("sessions"));
assert.ok(client.capabilities.includes("sdk_conformance"));
assert.ok(!client.capabilities.includes("disabled"));

const edit = await client.ask("edit");
assert.equal(edit.applied, true);
assert.deepEqual(edit.changed, ["alpha.py"]);
const p1 = await client.ask("perm-vocab", {{ events: false }});
assert.equal(p1.reply, "decision:allow_session");
assert.ok(seen[seen.length - 1].includes("allow_session"));
const p2 = await client.ask("perm-novocab", {{ events: false }});
assert.equal(p2.reply, "decision:allow_session");
assert.ok(seen[seen.length - 1].includes("allow_session"));
await client.close();

for (const bad of ["0.5.2-beta", "0.5.foo", "1.0.0"]) {{
  const badClient = make(bad);
  await assert.rejects(() => badClient.start(), ProtocolMismatchError, bad);
  await badClient.close();
}}
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", js_script],
        cwd=str(REPO_ROOT), capture_output=True, text=True,
        encoding="utf-8", timeout=40)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# Daemon SSE Last-Event-ID and CLI restart
# ---------------------------------------------------------------------------

def _daemon_http(info, path, *, headers=None, timeout=5.0):
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path,
        headers={"X-Pedacito-Token": info["token"], **(headers or {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        return status, resp.read().decode("utf-8")


def test_daemon_sse_last_event_id_replays_only_missed_events(tmp_path):
    state = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state)
    info = srv.start()
    root = tmp_path / "repo"
    root.mkdir()
    try:
        ws = srv.create_session(root)
        bus = ws.ctx.event_bus
        base = bus.seq
        bus.emit("probe", n=1)
        bus.emit("probe", n=2)
        bus.emit("probe", n=3)
        assert bus.seq == base + 3

        # once=1 JSON replay honors Last-Event-ID when `after` is absent.
        status, raw = _daemon_http(
            info, f"/v1/sessions/{ws.session_id}/events?once=1",
            headers={"Last-Event-ID": str(base + 1)})
        assert status == 200
        payload = json.loads(raw)
        assert payload["after"] == base + 1
        assert [e["seq"] for e in payload["events"]] == [base + 2, base + 3]
        assert [e["n"] for e in payload["events"]] == [2, 3]

        # Streaming SSE reconnect with the same header emits only missed ids.
        status, body = _daemon_http(
            info, f"/v1/sessions/{ws.session_id}/events?timeout=0.25",
            headers={"Last-Event-ID": str(base + 1)})
        assert status == 200
        ids = [line.split(":", 1)[1].strip() for line in body.splitlines()
               if line.startswith("id:")]
        assert ids == [str(base + 2), str(base + 3)]
        assert '"seq": 1' not in body and '"n": 1' not in body
        assert f'"seq": {base + 2}' in body and f'"seq": {base + 3}' in body
    finally:
        srv.stop()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_cli_parser_and_daemon_restart_stop_then_start(
        tmp_path, capsys, monkeypatch):
    parser = cli.build_parser()
    parsed = parser.parse_args(["daemon", "restart"])
    assert parsed.action == "restart"

    state = tmp_path / "daemon-state"
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    port = _free_port()
    try:
        rc = cli.main(["daemon", "start", "--state-dir", str(state),
                       "--port", str(port), "--json"])
        assert rc == 0, capsys.readouterr()
        first_out = capsys.readouterr().out.strip()
        first = json.loads(first_out)
        info1 = daemon.read_daemon_info(state)
        assert first["ok"] is True and info1 is not None
        pid1 = info1["pid"]
        assert first["pid"] == pid1

        rc = cli.main(["daemon", "restart", "--state-dir", str(state),
                       "--port", str(port), "--json"])
        assert rc == 0, capsys.readouterr()
        second_out = capsys.readouterr().out.strip()
        assert len(second_out.splitlines()) == 1
        second = json.loads(second_out)
        info2 = daemon.read_daemon_info(state)
        assert second["ok"] is True and second["restarted"] is True
        assert second["previous_pid"] == pid1
        assert info2 is not None and info2["pid"] != pid1
        assert second["pid"] == info2["pid"]
        status = daemon.daemon_status(state)
        assert status["running"] is True
        assert status["info"]["pid"] == info2["pid"]

        deadline = time.time() + 3.0
        while time.time() < deadline and daemon.workspace._pid_alive(pid1):
            time.sleep(0.05)
        assert not daemon.workspace._pid_alive(pid1)
    finally:
        try:
            cli.main(["daemon", "stop", "--state-dir", str(state)])
        except Exception:
            pass
        capsys.readouterr()
