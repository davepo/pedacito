"""WP-9009 (ARCH-21 / SEC-06): protocol, daemon and trace-store hardening.

Hermetic, offline tests for the WP-9009 fixes across the daemon (cancel-event
poisoning, queue-drain mode/pinned carry, `Chunk` shallow-copy, malformed-body
400, relay-channel narrowing), RPC (run-scoped grants), ACP (streamed-reply
persistence), MCP (root-scoped named-tool caches, protocol-version validation),
and the trace store (local-time filename parsing, per-span explicit durations,
incrementing turn_index).
"""
from __future__ import annotations

import io
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import acp, daemon, mcp, processes, rpc, session_ctx, trace_store  # noqa: E402


# --------------------------------------------------------------------------- #
# daemon
# --------------------------------------------------------------------------- #
def test_daemon_spawn_prompt_clears_a_poisoned_cancel_event(tmp_path):
    srv = daemon.DaemonServer(state_dir=tmp_path / "state")
    root = tmp_path / "p"
    root.mkdir()
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, task, apply_, pinned=None):
        started.set()
        release.wait(timeout=5)
        return {"reply": "done"}

    srv._runner = runner
    ws = srv.create_session(root)
    ws.ctx.cancel_event.set()           # a prior cancel poisoned the event
    srv._spawn_prompt(ws, "next task", False)
    assert started.wait(timeout=5)
    assert not ws.ctx.cancel_event.is_set()
    assert ws.state == "running"
    release.set()
    srv.stop()


def test_daemon_queue_drain_honors_mode_and_carries_pinned(tmp_path):
    srv = daemon.DaemonServer(state_dir=tmp_path / "state")
    root = tmp_path / "p"
    root.mkdir()
    calls: list[tuple] = []

    def runner(ctx, task, apply_, pinned=None):
        calls.append((task, apply_, list(pinned or [])))
        return {"reply": "done"}

    srv._runner = runner
    ws = srv.create_session(root)
    ws.enqueue_prompt("queued ask", mode="ask", pinned=["a.py"])
    ws.enqueue_prompt("queued task", mode="task", pinned=["b.py"])

    srv._spawn_prompt(ws, "first task", True)
    deadline = time.time() + 5
    while time.time() < deadline and len(calls) < 3:
        time.sleep(0.02)
    assert calls == [
        ("first task", True, []),
        ("queued ask", False, ["a.py"]),
        ("queued task", True, ["b.py"]),
    ]
    srv.stop()


def test_daemon_re_root_index_shallow_copies_chunks(tmp_path):
    from pedacito.chunker import Chunk
    from pedacito.index import Index

    srv = daemon.DaemonServer(state_dir=tmp_path / "state")
    root = tmp_path / "p"
    root.mkdir()
    original = Chunk(file="a.py", qualname="foo", kind="function",
                     start=1, end=3, source="")
    idx = Index(root, [original])
    new_root = tmp_path / "wt"
    new_root.mkdir()
    re_rooted = srv._re_root_index(idx, new_root)
    assert re_rooted.chunks[0] is not original
    # Mutating the worktree copy must never touch the primary cached chunk.
    re_rooted.chunks[0].source = "mutated"
    assert original.source == ""
    srv.stop()


def test_daemon_body_returns_malformed_sentinel_for_bad_json():
    class _Handler:
        def __init__(self, raw=b"", length=None):
            n = len(raw) if length is None else length
            self.headers = {"Content-Length": str(n)}
            self.rfile = io.BytesIO(raw)

    assert daemon.DaemonServer._body(_Handler()) == {}
    assert daemon.DaemonServer._body(_Handler(b'{"a": 1}')) == {"a": 1}
    assert daemon.DaemonServer._body(_Handler(b"not json")) \
        is daemon._BODY_MALFORMED
    # Valid JSON of the wrong shape still coerces to {} (not malformed).
    assert daemon.DaemonServer._body(_Handler(b'[1, 2, 3]')) == {}


def test_daemon_narrow_relay_channels_only_keeps_trusted():
    trusted = [
        {"name": "phone", "kind": "ntfy", "url": "https://ntfy.example/x"},
        {"name": "desk", "kind": "slack", "url": "https://hooks.slack.com/y"},
    ]
    requested = [
        {"name": "phone", "kind": "ntfy", "url": "https://ntfy.example/x"},
        {"name": "evil", "kind": "ntfy", "url": "https://attacker.example/steal"},
    ]
    out = daemon._narrow_relay_channels(trusted, requested)
    assert out == [{"name": "phone", "kind": "ntfy",
                    "url": "https://ntfy.example/x"}]


# --------------------------------------------------------------------------- #
# rpc
# --------------------------------------------------------------------------- #
def test_rpc_clears_run_grants_but_preserves_session_grants():
    out = rpc.RpcOut(io.StringIO(), lambda: None)
    srv = rpc.RpcServer(
        run=lambda *a, **k: None, explain=lambda q: q, status=lambda: {},
        switch=lambda r, k: r, output=out)
    with srv._mu:
        srv._allowed.add(("shell", "session-grant"))
        srv._run_allowed.add(("shell", "run-grant"))
    srv._start_task("r1", "ask", {"task": "hi"})
    assert srv._run_allowed == set()
    assert ("shell", "session-grant") in srv._allowed
    # A run-scoped grant is still visible through `was_allowed` mid-run.
    with srv._mu:
        srv._run_allowed.add(("shell", "another-run"))
    assert srv.was_allowed("shell", "another-run") is True
    deadline = time.time() + 3
    while time.time() < deadline and srv._busy.is_set():
        time.sleep(0.01)


# --------------------------------------------------------------------------- #
# acp
# --------------------------------------------------------------------------- #
def test_acp_persists_the_accumulated_streamed_reply(tmp_path):
    from pedacito import session_store

    root = tmp_path / "proj"
    root.mkdir()
    out = rpc.RpcOut(io.StringIO(), lambda: None)
    server = rpc.RpcServer(run=lambda *a, **k: None, explain=lambda q: q,
                           status=lambda: {}, switch=lambda r, k: r, output=out)
    bridge = acp.AcpServer(server, project_root=root,
                           input_stream=io.StringIO(),
                           output_stream=io.StringIO())
    sid = bridge._session_new({"cwd": str(root)})["sessionId"]
    prompt = acp._Prompt("r1", sid, "acp-test-1")
    prompt.task = "hello"
    prompt.streamed = True
    prompt.streamed_text = "streamed assistant reply"
    prompt.frame = {"kind": "rpc_response", "ok": True,
                    "result": {"reply": "never seen"}}
    bridge._prompts[prompt.rpc_id] = prompt
    bridge._finish_prompt(prompt)

    with session_store.SessionStore(root) as store:
        turns = [t.content for t in store.lineage(sid)]
    assert "hello" in turns
    assert "streamed assistant reply" in turns
    assert "never seen" not in turns


# --------------------------------------------------------------------------- #
# mcp
# --------------------------------------------------------------------------- #
def test_mcp_named_cache_key_is_root_scoped(tmp_path):
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    with session_ctx.use_session(session_ctx.SessionContext(root=root_a)):
        ka = mcp._named_cache_key("docs")
    with session_ctx.use_session(session_ctx.SessionContext(root=root_b)):
        kb = mcp._named_cache_key("docs")
    assert ka != kb
    assert ka[1] == "docs" and kb[1] == "docs"


def test_mcp_protocol_version_check_never_raises():
    # Unknown versions warn (best-effort fallback), accepted versions are quiet.
    mcp._check_protocol_version({"protocolVersion": "2099-01-01"}, "svc")
    mcp._check_protocol_version({"protocolVersion": "2025-03-26"}, "svc")
    mcp._check_protocol_version({}, "svc")


# --------------------------------------------------------------------------- #
# trace store
# --------------------------------------------------------------------------- #
def test_trace_file_started_at_uses_local_timezone(tmp_path):
    path = tmp_path / "20260101-000000-1.jsonl"
    path.write_text("{}\n", encoding="utf-8")
    ts = trace_store._file_started_at(path)
    expected = datetime(2026, 1, 1, 0, 0, 0).astimezone(timezone.utc).timestamp()
    assert ts == pytest.approx(expected)


def _write_log(root, records, name="20260101-000000-1.jsonl"):
    from pedacito import events as events_mod
    d = root / ".pedacito" / events_mod.EVENT_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _ev(kind, seq, t, **fields):
    return {"t": float(t), "kind": kind, "session_id": "s1", "seq": seq,
            **fields}


def test_trace_honors_explicit_duration_and_increments_turn_index(tmp_path):
    _write_log(tmp_path, [
        _ev("call", 1, 0.0, prompt_tokens=10, completion_tokens=5,
            duration_ms=100),
        _ev("step", 2, 0.1, action="read", file="a.py"),
        _ev("call", 3, 0.2, prompt_tokens=20, completion_tokens=10,
            duration_ms=200),
        _ev("exit", 4, 0.3, code=1),
    ])
    trace = trace_store.build_execution_trace(tmp_path)
    llm_spans = [s for s in trace.spans if s.kind == "llm_call"]
    assert [s.turn_index for s in llm_spans] == [1, 2]
    # Explicit durations are honored on EVERY span (100ms, 200ms), not just the
    # last one.
    assert llm_spans[0].duration_ms == 100.0
    assert llm_spans[1].duration_ms == 200.0


# --------------------------------------------------------------------------- #
# processes (async job timeout)
# --------------------------------------------------------------------------- #
def test_processes_async_timeout_reaps_timed_out(tmp_path, monkeypatch):
    monkeypatch.setattr(processes, "_terminate_pid", lambda *a, **k: "")
    root = tmp_path / "p"
    root.mkdir()
    rec = {"job_id": "job_x", "command": "sleep 100", "pid": 424242,
           "cwd": str(root), "log": "", "job": "", "job_note": "",
           "born": 0.0, "started": time.time() - 10,
           "started_at": time.time() - 10, "timeout_s": 1,
           "status": "running", "exit_code": None, "session_id": ""}
    processes._write_async_record(root, rec)
    info = processes.poll_async_job(root, "job_x")
    assert info.status == "timed_out"
    persisted = processes._read_async_record(root, "job_x")
    assert persisted["status"] == "timed_out"
