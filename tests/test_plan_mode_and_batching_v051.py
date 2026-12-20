from __future__ import annotations

import contextvars
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import acp, session_ctx
from pedacito.interleaved import (
    ModelTurn, ToolCall, ToolOutcome, _Loop, READ_ONLY_INTERLEAVED_TOOLS,
)
from pedacito.plan import diff_plan_text
from pedacito.tui.input import parse_escape_sequence
from pedacito.tui.session import TuiSession


def _bare_loop(run_tool, names=()):
    loop = object.__new__(_Loop)
    loop.result = SimpleNamespace(turns=1, tool_calls=0, summary="")
    loop.runner = SimpleNamespace(run=run_tool, turn=1)
    loop.cfg = SimpleNamespace(
        max_read_batch_workers=4, max_task_seconds=0,
        max_no_progress_steps=0,
    )
    loop.agent = None
    loop.cancel_event = None
    loop.ws = SimpleNamespace(revision=0)
    loop.seen = set()
    loop.text_nudges = 0
    loop.t0 = time.time()
    loop.events = []
    loop.records = []
    loop.emit = lambda kind, **fields: loop.events.append((kind, fields))
    loop._append = loop.records.append
    loop._progress_stop = lambda: ""
    loop._action_recorder = None
    loop._pending_calls = {}
    loop._action_reply_recorded = False
    loop._turn_window = None
    loop._economy = None
    loop._economy_tool_refusals = 0
    loop._file_state_history = {}
    loop._patch_fp_history = []
    loop._patch_oscillation_recoveries = 0
    loop._patch_oscillation_detected = False
    loop._ws_state_history = []
    loop._prose_turns = []
    loop._prose_fp_counts = {}
    loop._prose_loop_recoveries = 0
    loop._attempt_id = 1
    loop._total_schema_nudges = 0
    loop._user0 = ""
    loop._system = None
    return loop


def test_contiguous_read_batch_is_parallel_and_results_merge_by_call_order():
    gate = threading.Barrier(2)
    active = 0
    max_active = 0
    lock = threading.Lock()
    context_value = contextvars.ContextVar("batch-value", default="missing")

    def run(call):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        gate.wait(timeout=3)
        if call.id == "first":
            time.sleep(0.03)  # force completion order to differ from call order
        value = context_value.get()
        active_session = session_ctx.current_session()
        session_id = active_session.session_id if active_session else "missing"
        with lock:
            active -= 1
        return ToolOutcome(f"{call.id}:{value}:{session_id}")

    loop = _bare_loop(run)
    calls = [
        ToolCall("first", "read", {"file": "a.py"}),
        ToolCall("second", "grep", {"pattern": "x"}),
    ]
    token = context_value.set("copied-context")
    try:
        with session_ctx.use_session(session_ctx.SessionContext(
                session_id="batch-session")):
            loop._run_calls(ModelTurn(tool_calls=calls), calls)
    finally:
        context_value.reset(token)

    assert max_active == 2
    assert [event[1]["id"] for event in loop.events
            if event[0] == "tool_result"] == ["first", "second"]
    assert loop.records[-1]["results"] == [
        "first:copied-context:batch-session",
        "second:copied-context:batch-session",
    ]
    assert len(loop.seen) == 2
    assert READ_ONLY_INTERLEAVED_TOOLS == frozenset({
        "read", "grep", "find", "outline", "callers", "context", "usages",
        "lsp", "api", "diff", "git",
        "change_impact", "failure_extraction", "recipe", "completion_evidence",
    })


def test_mutating_call_is_a_serial_full_barrier_on_main_thread():
    active_reads = 0
    peak_reads = 0
    events = []
    lock = threading.Lock()
    main_thread = threading.current_thread()

    def run(call):
        nonlocal active_reads, peak_reads
        if call.name == "read":
            with lock:
                active_reads += 1
                peak_reads = max(peak_reads, active_reads)
            time.sleep(0.02)
            with lock:
                active_reads -= 1
            return ToolOutcome(call.id)
        if call.name == "write_file":
            events.append(("write", threading.current_thread(),
                           active_reads))
            return ToolOutcome("written", staged=True)
        return ToolOutcome(call.id)

    loop = _bare_loop(run)
    calls = [
        ToolCall("r1", "read", {"file": "one.py"}),
        ToolCall("r2", "read", {"file": "two.py"}),
        ToolCall("w", "write_file", {"file": "x.py"}),
        ToolCall("r3", "read", {"file": "three.py"}),
        ToolCall("r4", "read", {"file": "four.py"}),
    ]
    loop._run_calls(ModelTurn(tool_calls=calls), calls)
    assert peak_reads >= 2
    assert events == [("write", main_thread, 0)]
    assert loop.records[-1]["results"] == ["r1", "r2", "written", "r3", "r4"]


def test_shift_tab_toggles_permission_mode_and_plan_execute_uses_code_mode(
        tmp_path, monkeypatch):
    cfg = SimpleNamespace(permission_mode="workspace-write")
    output = []
    session = object.__new__(TuiSession)
    session.cfg = cfg
    session.root = tmp_path
    session.width, session.height = 80, 24
    session.input_buf = ""
    session.sidebar = False
    session.lang = "en"
    session._append = lambda text, kind="system": output.append((text, kind))
    session._redraw = lambda **kwargs: None
    session._dirty = False

    assert parse_escape_sequence("\x1b[Z") == ("SHIFT_TAB", 3)
    session.handle_key("SHIFT_TAB")
    assert cfg.permission_mode == "plan"
    session.handle_key("SHIFT_TAB")
    assert cfg.permission_mode == "workspace-write"

    plan_path = tmp_path / ".pedacito" / "plans" / "sample.md"
    plan_path.parent.mkdir(parents=True)
    plan_path.write_text("Goal: test\n\n- [ ] one step\n", encoding="utf-8")
    cfg.permission_mode = "plan"
    cfg._permission_mode_before_plan = "ask"
    session._active_plan_path = plan_path
    session.apply = True
    session._ensure_backend = lambda: (object(), object(), object())
    session._refresh_warmup = lambda client: None
    session._run_in_worker = lambda work: {"result": work()}
    session._sync_telemetry = lambda: None
    monkeypatch.setattr(session, "_redraw", lambda **kwargs: None)
    seen = {}

    def run_loop(root, current_cfg, client, idx, path, **kwargs):
        seen.update(mode=current_cfg.permission_mode, path=Path(path),
                    kwargs=kwargs)
        return 0

    monkeypatch.setattr("pedacito.tui.commands.loop.run_loop", run_loop)
    session._execute_plan()
    assert seen["mode"] == "workspace-write"
    assert seen["path"] == plan_path
    assert cfg.permission_mode == "workspace-write"


def test_plan_diff_is_a_unified_diff():
    diff = diff_plan_text("# Plan\n- [ ] old\n", "# Plan\n- [ ] new\n")
    assert "--- plan (before)" in diff
    assert "+++ plan (after)" in diff
    assert "-[ ] old" not in diff
    assert "-- [ ] old" in diff
    assert "+- [ ] new" in diff


def test_gui_plan_mode_toggle_and_diff_route(tmp_path, monkeypatch):
    from pedacito.gui import server

    cfg = SimpleNamespace(permission_mode="workspace-write")
    path = tmp_path / ".pedacito" / "plans" / "one.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Plan\n- [ ] new\n", encoding="utf-8")
    monkeypatch.setattr(server.STATE, "cfg", cfg)
    monkeypatch.setattr(server.STATE, "root", tmp_path)
    monkeypatch.setattr(server.STATE, "plan_path", path)
    monkeypatch.setattr(server.STATE, "job", None)

    status, result = server._plan_toggle_mode({}, {"mode": "plan"})
    assert status == 200 and result["permission_mode"] == "plan"
    assert cfg._permission_mode_before_plan == "workspace-write"
    status, result = server._plan_diff(
        {"old": ["# Plan\n- [ ] old\n"], "new": ["# Plan\n- [ ] new\n"]})
    assert status == 200 and "-- [ ] old" in result["diff"]


def test_gui_plan_execute_transitions_out_of_plan_mode(tmp_path, monkeypatch):
    from pedacito.gui import server

    cfg = SimpleNamespace(permission_mode="plan", auto_plan_file="PLAN.md",
                          _permission_mode_before_plan="workspace-write")
    path = tmp_path / ".pedacito" / "plans" / "one.md"
    path.parent.mkdir(parents=True)
    path.write_text("# Plan\n- [ ] one\n", encoding="utf-8")
    monkeypatch.setattr(server.STATE, "cfg", cfg)
    monkeypatch.setattr(server.STATE, "root", tmp_path)
    monkeypatch.setattr(server.STATE, "plan_path", path)
    monkeypatch.setattr(server.STATE, "job", None)
    monkeypatch.setattr(
        server.jobs, "spawn",
        lambda kind, title, fn, **kwargs: SimpleNamespace(id="job-1"),
    )

    status, result = server._plan_execute({}, {})
    assert status == 200
    assert result["ok"] is True
    assert result["permission_mode"] == "workspace-write"
    assert cfg.permission_mode == "workspace-write"


def test_acp_set_mode_restores_permission_and_requires_execution_confirmation(
        tmp_path):
    cfg = SimpleNamespace(permission_mode="workspace-write")
    artifact = tmp_path / ".pedacito" / "plans" / "one.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("# Plan\n- [ ] one\n", encoding="utf-8")
    server = object.__new__(acp.AcpServer)
    server._sessions = {
        "sid": {"id": "sid", "cfg": cfg, "root": tmp_path},
    }
    updates = []
    server._session_update = lambda sid, update: updates.append((sid, update))
    server._active_session_id = lambda: "sid"

    assert server._session_set_mode(
        1, {"sessionId": "sid", "mode": "plan"})["permission_mode"] == "plan"
    assert server._session_set_mode(
        2, {"sessionId": "sid", "mode": "code"})["permission_mode"] \
        == "workspace-write"
    with pytest.raises(acp.AcpError, match="confirmed=true"):
        server._session_set_mode(3, {
            "sessionId": "sid", "mode": "code", "execute": True,
        })

    executed = []
    server._execute_plan = lambda req_id, session: executed.append(
        (req_id, session["id"]))
    assert server._session_set_mode(4, {
        "sessionId": "sid", "mode": "code", "execute": True,
        "confirmed": True,
    }) is None
    assert executed == [(4, "sid")]
    assert any(update["sessionUpdate"] == "plan"
               for _sid, update in updates)
