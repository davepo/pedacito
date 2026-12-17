"""WP-9310 (10B): Unified cancellation, monotonic attempt fencing,
WorkspaceRevision/shell invalidation, normalized fingerprints, bounded
oscillation/malformed/prose recovery, and transition budget/evidence carry.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod  # noqa: E402
from pedacito import interleaved  # noqa: E402
from pedacito import loop  # noqa: E402
from pedacito import session_ctx  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result  # noqa: E402
from pedacito.llm import CancelledError  # noqa: E402
from pedacito.loop import coordinator as coord_mod  # noqa: E402
from pedacito.loop import gather as gather_mod  # noqa: E402
from pedacito.loop import types as loop_types  # noqa: E402


def _make_project(tmp_path: Path, files: dict[str, str] | None = None):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, body in (files or {
        "app.py": "def compute(x: int) -> int:\n    return x + 1\n",
        "helper.py": "def double(n: int) -> int:\n    return n * 2\n",
    }).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.post_edit_check = False
    cfg.checkpoints = False
    cfg.backup = True
    cfg.verify_answer = "off"
    cfg.sources = {}
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


class ScriptedInterleavedClient:
    """Minimal scripted tool-calling client compatible with interleaved._ModelIO."""

    def __init__(self, turns):
        self._turns = list(turns)
        self.requests: list[tuple] = []
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.cancel_event = None

    def chat_tools(self, messages, tools, max_tokens, cancel_event=None):
        idx = len(self.requests)
        self.requests.append((list(messages), list(tools), max_tokens))
        self.stats["calls"] += 1
        step = self._turns[idx] if idx < len(self._turns) else self._turns[-1]
        if callable(step):
            step = step(messages, self)
        if isinstance(step, dict):
            raw_calls = step.get("calls", [])
            content = step.get("content", "")
            finish_reason = step.get("finish_reason", "tool_calls" if raw_calls else "stop")
            usage = step.get("usage", {"completion_tokens": 10})
            from_text = bool(step.get("from_text", False))
        else:
            raw_calls = step
            content = ""
            finish_reason = "tool_calls" if raw_calls else "stop"
            usage = {"completion_tokens": 10}
            from_text = False
        tcs = []
        for n, item in enumerate(raw_calls, 1):
            if isinstance(item, interleaved.ToolCall):
                tcs.append(item)
            else:
                name, args = item
                tcs.append(interleaved.ToolCall(f"call_{idx}_{n}", name, dict(args)))
        self.stats["completion_tokens"] += int(usage.get("completion_tokens", 0) or 0)
        return interleaved.ModelTurn(
            content=content,
            tool_calls=tcs,
            usage=usage,
            finish_reason=finish_reason,
            from_text=from_text,
        )


# ---------------------------------------------------------------------------
# 1. Unified cancellation (N0-C2) & interleaved parallel read batches
# ---------------------------------------------------------------------------

def test_unified_cancellation_shares_session_context_truth(tmp_path):
    root, idx, cfg = _make_project(tmp_path)
    client = ScriptedInterleavedClient([])
    agent = Agent(idx, client, cfg)

    sess_ev = threading.Event()
    sess = session_ctx.SessionContext(session_id="sess_cancel", cancel_event=sess_ev)
    with session_ctx.use_session(sess):
        assert agent._run_cancelled() is False
        assert interleaved._cancelled(None, agent) is False
        sess_ev.set()
        assert agent._run_cancelled() is True
        assert interleaved._cancelled(None, agent) is True
        assert loop_types._cancel_requested(cfg, client) is True


def test_interleaved_parallel_read_batch_checks_cancel_before_submit_and_merge(
    tmp_path, monkeypatch,
):
    root, idx, cfg = _make_project(tmp_path)
    ev = threading.Event()
    ran_reads: list[str] = []

    orig_read = interleaved._ToolRunner._t_read

    def wrapped_read(self, args):
        file_name = args.get("file", "")
        ran_reads.append(file_name)
        # Cancel fires during the parallel read batch BEFORE merging or continuing.
        ev.set()
        return orig_read(self, args)

    monkeypatch.setattr(interleaved._ToolRunner, "_t_read", wrapped_read)

    client = ScriptedInterleavedClient([
        [
            ("read", {"file": "app.py"}),
            ("read", {"file": "helper.py"}),
            ("edit_file", {"file": "app.py", "search": "return x + 1", "replace": "return 999"}),
        ],
        [("finish", {"summary": "never"})],
    ])
    agent = Agent(idx, client, cfg)
    events: list[tuple[str, dict]] = []
    res = interleaved.run_interleaved(
        agent, "Update app.py", apply=True, cancel_event=ev,
        on_event=lambda k, f: events.append((k, f)),
    )

    assert res.stop_reason == interleaved.STOP_CANCELLED
    assert res.ok is False
    # Subsequent mutating edit_file NEVER executed.
    assert "return x + 1" in (root / "app.py").read_text(encoding="utf-8")
    # Outcomes from the cancelled batch were NOT merged as completed tool_results.
    assert not [f for k, f in events if k == "tool_result"]
    # Transcript stays structurally valid: every tool_call has a tool message.
    tool_msgs = [m for m in res.transcript if m.get("role") == "tool"]
    assert len(tool_msgs) == 3
    assert all("cancelled" in m["content"] for m in tool_msgs)


def test_interleaved_parallel_read_batch_skips_unsubmitted_when_cancel_mid_submit(
    tmp_path, monkeypatch,
):
    root, idx, cfg = _make_project(tmp_path)
    ev = threading.Event()
    submitted_files: list[str] = []

    orig_read = interleaved._ToolRunner._t_read

    def wrapped_read(self, args):
        submitted_files.append(args.get("file", ""))
        return orig_read(self, args)

    monkeypatch.setattr(interleaved._ToolRunner, "_t_read", wrapped_read)

    # Cancel event triggers right after the 1st emit_call before 2nd submit.
    orig_cancelled = interleaved._cancelled
    calls_to_cancel = {"n": 0}

    def pred_cancel(cancel_ev, ag=None):
        calls_to_cancel["n"] += 1
        # _lease_stop (1), _run_calls top (2), batch submit 0 (3), batch submit 1 (4 -> True!)
        if calls_to_cancel["n"] >= 4:
            ev.set()
        return orig_cancelled(cancel_ev, ag)

    monkeypatch.setattr(interleaved, "_cancelled", pred_cancel)

    client = ScriptedInterleavedClient([
        [
            ("read", {"file": "app.py"}),
            ("read", {"file": "helper.py"}),
        ],
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "Read files", apply=False, cancel_event=ev)
    assert res.stop_reason == interleaved.STOP_CANCELLED
    assert "helper.py" not in submitted_files


def test_coordinator_checks_cancel_inside_repair_loop(tmp_path, monkeypatch):
    root, idx, cfg = _make_project(tmp_path)
    plan_path = root / "PLAN.md"
    plan_path.write_text("- [ ] Fix app.py\n", encoding="utf-8")

    cancel_ev = threading.Event()
    cfg._cancel_event = cancel_ev
    dispatched: list[str] = []

    def fake_run_task(r, c, cl, ag, ix, task, **kw):
        dispatched.append("repair" if kw.get("is_repair") else "initial")
        return loop_types.TaskResult(
            [Result(True, "app.py", "applied", "", "", "", "")],
            "edited", True, ["app.py"], ix,
        )

    def fake_verify(r, cmd, cfg=None):
        # User cancels right after verification fails, before repair round runs.
        cancel_ev.set()
        return False, "FAILED test_app.py"

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "run_verify", fake_verify)

    with pytest.raises(CancelledError):
        coord_mod.run_loop(
            root, cfg, SimpleNamespace(stats={}, cancel_event=cancel_ev),
            idx, plan_path, apply=True, verify="pytest -q", repair_rounds=2,
            validate_plan=False,
        )
    # Repair round was NEVER dispatched after cancellation.
    assert dispatched == ["initial"]
    # Plan task was NOT falsely marked failed.
    assert "- [ ] Fix app.py" in plan_path.read_text(encoding="utf-8")




# ---------------------------------------------------------------------------
# 2. Monotonic attempt_id fencing (N0-C2)
# ---------------------------------------------------------------------------

def test_attempt_id_fencing_blocks_stale_agent_and_coordinator_publish(tmp_path, monkeypatch):
    root, idx, cfg = _make_project(tmp_path)
    ctx = loop_types.task_context(cfg)
    ctx.attempt_id = 1
    cfg._attempt_id = 1

    agent = Agent(idx, SimpleNamespace(stats={}), cfg)
    # Transition moves TaskRunContext to attempt 2; attempt-1 agent is now stale.
    ctx.attempt_id = 2
    cfg._attempt_id = 2

    reply = (
        "--- FILE: app.py\n"
        "<<<<<<< SEARCH\nreturn x + 1\n=======\nreturn x + 100\n>>>>>>> REPLACE\n"
    )
    res_once = agent._apply_once(reply, dry_run=False)
    assert res_once and all(not r.ok for r in res_once)
    assert "stale" in res_once[0].message.lower()
    assert "return x + 1" in (root / "app.py").read_text(encoding="utf-8")

    res_apply, _ = agent.apply(reply, dry_run=False)
    assert res_apply and all(not r.ok for r in res_apply)
    assert "return x + 1" in (root / "app.py").read_text(encoding="utf-8")

    # Coordinator rejects publishing a stale TaskResult whose _attempt_id < ctx.attempt_id.
    plan_path = root / "PLAN.md"
    plan_path.write_text("- [ ] Update app.py\n", encoding="utf-8")
    marked: list[str] = []

    def stale_run_task(r, c, cl, ag, ix, task, **kw):
        # Simulate external transition bumping attempt_id before stale result arrives.
        loop_types.task_context(c).attempt_id = 99
        c._attempt_id = 99
        tr = loop_types.TaskResult(
            [Result(True, "app.py", "ok", "", "", "", "")],
            "done", True, ["app.py"], ix,
        )
        tr._attempt_id = 2
        return tr

    def stop_on_second_loop(*a, **kw):
        if marked:
            return None
        if loop_types.task_context(cfg).attempt_id >= 99 and len(seen_calls) >= 2:
            return None
        return (1, "Update app.py")

    seen_calls: list[int] = []

    def fake_next(lines):
        seen_calls.append(1)
        if len(seen_calls) > 1:
            return None
        return (1, "Update app.py")

    monkeypatch.setattr(loop, "run_task", stale_run_task)
    monkeypatch.setattr(loop, "next_task", fake_next)
    monkeypatch.setattr(loop, "mark_done", lambda *a, **k: marked.append("done"))
    monkeypatch.setattr(loop, "mark_failed", lambda *a, **k: marked.append("failed"))
    monkeypatch.setattr(loop, "mark_unverified", lambda *a, **k: marked.append("unverified"))

    coord_mod.run_loop(
        root, cfg, SimpleNamespace(stats={}), idx, plan_path,
        apply=True, verify="", validate_plan=False,
    )
    assert marked == []


def test_interleaved_attempt_fencing_blocks_stale_mutation(tmp_path):
    root, idx, cfg = _make_project(tmp_path)
    ctx = loop_types.task_context(cfg)
    ctx.attempt_id = 1

    def bump_attempt(messages, client):
        ctx.attempt_id = 2
        return [("edit_file", {"file": "app.py", "search": "return x + 1", "replace": "return 42"})]

    client = ScriptedInterleavedClient([
        bump_attempt,
        [("finish", {"summary": "done"})],
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "Update app.py", apply=True)
    assert res.ok is False
    assert "return x + 1" in (root / "app.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 3. Unified WorkspaceRevision, _t_run invalidation & span/diagnostics checks (N0-C3)
# ---------------------------------------------------------------------------

def test_interleaved_t_run_in_apply_mode_bumps_revision_and_invalidates_test_verdict(
    tmp_path, monkeypatch,
):
    root, idx, cfg = _make_project(tmp_path)
    cfg.allow_shell = True

    def fake_tool_run(ix, c, cmd, **kw):
        # Simulate shell command mutating app.py on disk.
        (root / "app.py").write_text("def compute(x: int) -> int:\n    return x + 2\n", encoding="utf-8")
        return "EXIT: 0\nmutated"

    def fake_tool_run_test(ix, c, target="", filt=""):
        return "EXIT: 0\n1 passed"

    monkeypatch.setattr(interleaved.tools_mod, "tool_run", fake_tool_run)
    monkeypatch.setattr(interleaved.tools_mod, "tool_run_test", fake_tool_run_test)

    client = ScriptedInterleavedClient([
        [("read", {"file": "app.py"})],
        [("run_test", {})],
        [("run", {"command": "python -c 'mutate()'"})],
        [("read", {"file": "app.py"})],
        [("finish", {"summary": "checked"})],
    ])
    agent = Agent(idx, client, cfg)
    events: list[tuple[str, dict]] = []
    res = interleaved.run_interleaved(
        agent, "Inspect app.py", apply=True,
        on_event=lambda k, f: events.append((k, f)),
    )

    # Workspace revision bumped on shell command in apply=True mode.
    assert res.workspace.revision >= 1
    # Test verdict was invalidated by _t_run, and pre-stop gate did NOT falsely
    # treat tests as still green after the shell mutation.
    assert res.tests_green is None
    # The second `read("app.py")` AFTER the shell mutation must be `novel=True`!
    read_results = [f for k, f in events if k == "tool_result" and f.get("name") == "read"]
    assert len(read_results) == 2
    assert read_results[0]["novel"] is True
    assert read_results[1]["novel"] is True
    # TaskRunContext WorkspaceRevision reflects the bumped mutation_seq.
    ctx_rev = loop_types.task_context(cfg).workspace_revision
    assert isinstance(ctx_rev, loop_types.WorkspaceRevision)
    assert ctx_rev.mutation_seq == res.workspace.revision


def test_agent_read_spans_and_diagnostics_invalidation_and_preimage_guard(tmp_path):
    root, idx, cfg = _make_project(tmp_path)
    agent = Agent(idx, SimpleNamespace(stats={}), cfg)

    agent.record_read_span("app.py", 1, 2)
    agent.record_read_span("helper.py", 1, 2)
    agent.bind_active_diagnostics({"app.py": ["unused var"], "helper.py": ["warn"]})
    assert "app.py" in agent._read_spans
    assert "app.py" in agent.valid_active_diagnostics()

    # Targeted invalidation on move/rename (both old and new keys) or edit.
    agent.invalidate_files("app.py", "renamed.py", reason="move")
    assert "app.py" not in agent._read_spans
    assert "app.py" not in agent.active_diagnostics
    assert "helper.py" in agent._read_spans
    assert "helper.py" in agent.valid_active_diagnostics()

    # External edit triggers preimage stale-write guard on _apply_once!
    (root / "helper.py").write_text("def double(n: int) -> int:\n    return n * 3\n", encoding="utf-8")
    reply = (
        "--- FILE: helper.py\n"
        "<<<<<<< SEARCH\nreturn n * 3\n=======\nreturn n * 4\n>>>>>>> REPLACE\n"
    )
    results = agent._apply_once(reply, dry_run=False)
    assert results and not results[0].ok
    assert "stale preimage" in results[0].message.lower()
    assert "return n * 3" in (root / "helper.py").read_text(encoding="utf-8")

    # Full rollback invalidation clears all spans and diagnostics.
    agent.record_read_span("helper.py", 1, 2)
    agent.bind_active_diagnostics({"helper.py": ["warn"]})
    agent.invalidate_all(reason="rollback")
    assert agent._read_spans == {}
    assert agent.active_diagnostics == {}


# ---------------------------------------------------------------------------
# 4. Normalized fingerprints, alternating patch oscillation, malformed & prose loops
# ---------------------------------------------------------------------------

def test_normalized_fingerprints_and_cycle_detection():
    s1 = gather_mod.normalize_action_fingerprint({"action": "read", "file": "./app.py", "start": 1, "end": 10})
    s2 = gather_mod.normalize_action_fingerprint("read_file", {"path": "app.py", "start_line": 1, "end_line": 10})
    assert s1 == s2

    p1 = gather_mod.normalize_patch_fingerprint([Result(True, "./app.py", "ok", "@@ -1,2 +1,2 @@\n-a\n+b", "", "", "")])
    p2 = gather_mod.normalize_patch_fingerprint([Result(True, "app.py", "ok", "@@ -10,2 +10,2 @@\n-a\n+b", "", "", "")])
    assert p1 == p2

    t1 = gather_mod.normalize_test_outcome_fingerprint("FAILED app.py at 0x1234 in 0.45s /tmp/abc", tests_ok=False)
    t2 = gather_mod.normalize_test_outcome_fingerprint("FAILED app.py at 0xdeadbeef in 1.23s /tmp/xyz", tests_ok=False)
    assert t1 == t2

    assert gather_mod.detect_cycle_period(["a", "b", "a", "b"]) == 2
    assert gather_mod.detect_cycle_period(["a", "b", "c", "a", "b", "c"]) == 3
    assert gather_mod.detect_cycle_period(["a", "b", "c", "d"]) == 0


def test_interleaved_alternating_patch_oscillation_terminates_boundedly(tmp_path):
    root, idx, cfg = _make_project(tmp_path)
    cfg.adaptive_execution = True
    cfg.max_no_progress_steps = 0
    cfg.max_total_model_calls = 40

    # Model ping-pongs x+1 -> x+2 -> x+1 -> x+2 -> x+1 -> x+2 forever.
    flip_ab = [
        [("edit_file", {"file": "app.py", "search": "return x + 1", "replace": "return x + 2"})],
        [("edit_file", {"file": "app.py", "search": "return x + 2", "replace": "return x + 1"})],
    ]
    client = ScriptedInterleavedClient(flip_ab * 10)
    agent = Agent(idx, client, cfg)
    events: list[tuple[str, dict]] = []
    res = interleaved.run_interleaved(
        agent, "Fix compute in app.py", apply=True,
        on_event=lambda k, f: events.append((k, f)),
    )

    assert res.ok is False
    assert "oscillation" in res.error.lower() or res.stop_reason == "patch_oscillation"
    # Terminated well before max_total_model_calls=40!
    assert len(client.requests) <= 6
    assert any(k == "patch_oscillation" for k, _ in events)


def test_interleaved_malformed_tool_call_recovery_and_bounded_prose_loop(tmp_path):
    root, idx, cfg = _make_project(tmp_path)
    cfg.adaptive_execution = True

    # 1. Malformed JSON tool call gets 1 corrective nudge, then recovers and succeeds!
    client_rec = ScriptedInterleavedClient([
        {"content": '{"tool": "read", "arguments": {bad json', "calls": [], "from_text": True},
        [("read", {"file": "app.py"}), ("finish", {"summary": "recovered"})],
    ])
    agent_rec = Agent(idx, client_rec, cfg)
    res_rec = interleaved.run_interleaved(agent_rec, "Read app.py", apply=False)
    assert res_rec.ok is True
    assert res_rec.summary == "recovered"
    assert len(client_rec.requests) == 2

    # 2. Repeated malformed JSON tool calls fail boundedly with STOP_ERROR (never STOP_TEXT ok=True).
    client_bad = ScriptedInterleavedClient([
        {"content": '{"tool": "read", "arguments": {bad json', "calls": [], "from_text": True},
    ] * 5)
    agent_bad = Agent(idx, client_bad, cfg)
    res_bad = interleaved.run_interleaved(agent_bad, "Read app.py", apply=False)
    assert res_bad.ok is False
    assert res_bad.stop_reason == interleaved.STOP_ERROR
    assert len(client_bad.requests) == 2

    # 3. Prose loop interspersed with a no-op read still caught via persistent prose fingerprints.
    client_prose = ScriptedInterleavedClient([
        {"content": "Let me read app.py to check the function.", "calls": []},
        [("read", {"file": "app.py"})],
        {"content": "Let me read app.py to check the function.", "calls": []},
        [("finish", {"summary": "never"})],
    ])
    agent_prose = Agent(idx, client_prose, cfg)
    res_prose = interleaved.run_interleaved(agent_prose, "Update app.py", apply=False)
    assert res_prose.ok is False
    assert res_prose.stop_reason == interleaved.STOP_ERROR
    assert len(client_prose.requests) == 3


# ---------------------------------------------------------------------------
# 5. Remaining budget & evidence carried across transitions + clarify + N0-C5
# ---------------------------------------------------------------------------

def test_coordinator_carries_budget_evidence_and_hypotheses_across_repair_without_dupes(
    tmp_path, monkeypatch,
):
    root, idx, cfg = _make_project(tmp_path)
    cfg.adaptive_execution = True
    cfg.max_task_seconds = 90
    cfg.max_task_completion_tokens = 1000
    cfg.max_total_model_calls = 10

    plan_path = root / "PLAN.md"
    plan_path.write_text("- [ ] Fix app.py\n", encoding="utf-8")

    observed: list[dict] = []
    fake_client = SimpleNamespace(stats={"completion_tokens": 0, "calls": 0})

    def fake_run_task(r, c, cl, ag, ix, task, **kw):
        observed.append({
            "is_repair": bool(kw.get("is_repair")),
            "attempt_id": loop_types.task_context(c).attempt_id,
            "max_tok": c.max_task_completion_tokens,
            "max_calls": c.max_total_model_calls,
            "carried_spans": len(ag.evidence.spans),
            "carried_hypotheses": list(ag._failed_hypotheses),
        })
        if not kw.get("is_repair"):
            # Seed valid evidence + a failed hypothesis on initial agent, and spend budget.
            disk_lines = "\n".join((root / "app.py").read_text(encoding="utf-8").splitlines()[:2])
            ag.evidence.record("app.py", 1, 2, disk_lines, 1)
            ag.record_read_span("app.py", 1, 2)
            ag._record_failed_hypothesis("app.py", "wrong constant")
            fake_client.stats["completion_tokens"] += 400
            fake_client.stats["calls"] += 3
            return loop_types.TaskResult(
                [Result(True, "app.py", "ok", "", "", "", "")],
                "edited", True, ["app.py"], ix,
                stats={"seconds": 5.0, "completion_tokens": 400, "calls": 3},
            )
        # Repair round succeeds.
        fake_client.stats["completion_tokens"] += 150
        fake_client.stats["calls"] += 1
        return loop_types.TaskResult(
            [Result(True, "app.py", "repaired", "", "", "", "")],
            "fixed", True, ["app.py"], ix,
            stats={"seconds": 2.0, "completion_tokens": 150, "calls": 1},
        )

    verify_calls = {"n": 0}

    def fake_verify(r, cmd, cfg=None):
        verify_calls["n"] += 1
        if verify_calls["n"] == 1:
            return False, "AssertionError: expected 2"
        return True, "1 passed"

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "run_verify", fake_verify)

    rc = coord_mod.run_loop(
        root, cfg, fake_client, idx, plan_path,
        apply=True, verify="pytest -q", repair_rounds=2, validate_plan=False,
    )
    assert rc == 0
    assert len(observed) == 2
    init_obs, rep_obs = observed
    assert init_obs["is_repair"] is False and init_obs["attempt_id"] == 1
    assert rep_obs["is_repair"] is True and rep_obs["attempt_id"] == 2
    # Remaining budget inherited (not reset to 1000 / 10).
    assert rep_obs["max_tok"] == 600
    assert rep_obs["max_calls"] == 7
    # Valid EvidenceStore span & _failed_hypotheses carried into repair agent!
    assert rep_obs["carried_spans"] == 1
    assert rep_obs["carried_hypotheses"] == [("app.py", "wrong constant")]
    # Original config ceilings restored after loop exit.
    assert cfg.max_task_completion_tokens == 1000
    assert cfg.max_total_model_calls == 10


def test_coordinator_reconciles_worse_repair_and_stops_unchanged_failures(tmp_path, monkeypatch):
    root, idx, cfg = _make_project(tmp_path)
    cfg.adaptive_execution = True
    plan_path = root / "PLAN.md"
    plan_path.write_text("- [ ] Fix app.py\n", encoding="utf-8")

    app_path = root / "app.py"
    orig_text = app_path.read_text(encoding="utf-8")
    bdir = root / ".pedacito" / "backups" / "rep_bak"
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "app.py").write_text(orig_text, encoding="utf-8")

    repair_calls = {"n": 0}

    def fake_run_task(r, c, cl, ag, ix, task, **kw):
        if kw.get("is_repair"):
            repair_calls["n"] += 1
            # Worse repair writes bogus file and modifies app.py (valid Python).
            app_path.write_text("def compute(x: int) -> int:\n    return x - 1\n", encoding="utf-8")
            (root / "extra_dup.py").write_text("dup\n", encoding="utf-8")
            (bdir / ".created").write_text("extra_dup.py\n", encoding="utf-8")
            return loop_types.TaskResult(
                [Result(True, "app.py", "bad", "", "", "", "")],
                "bad", True, ["app.py"], ix, backup_dir=bdir,
            )
        return loop_types.TaskResult(
            [Result(True, "app.py", "ok", "", "", "", "")],
            "edited", True, ["app.py"], ix,
        )

    def fake_verify(r, cmd, cfg=None):
        if repair_calls["n"] == 0:
            return False, "FAILED test_a\n1 failed"
        # Repair made it worse (2 failures).
        return False, "FAILED test_a\nFAILED test_b\n2 failed"

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "run_verify", fake_verify)

    rc = coord_mod.run_loop(
        root, cfg, SimpleNamespace(stats={}), idx, plan_path,
        apply=True, verify="pytest -q", repair_rounds=3, validate_plan=False,
    )
    assert rc == 1
    assert repair_calls["n"] == 1
    # Worse repair changes were rolled back and created file deleted (no duplicate writes left).
    assert app_path.read_text(encoding="utf-8") == orig_text
    assert not (root / "extra_dup.py").exists()


def test_coordinator_stops_on_unchanged_test_failure_within_bounds(tmp_path, monkeypatch):
    root, idx, cfg = _make_project(tmp_path)
    cfg.adaptive_execution = True
    plan_path = root / "PLAN.md"
    plan_path.write_text("- [ ] Fix app.py\n", encoding="utf-8")

    repair_calls = {"n": 0}

    def fake_run_task(r, c, cl, ag, ix, task, **kw):
        if kw.get("is_repair"):
            repair_calls["n"] += 1
            return loop_types.TaskResult([], "no new patch", False, [], ix)
        return loop_types.TaskResult(
            [Result(True, "app.py", "ok", "", "", "", "")],
            "edited", True, ["app.py"], ix,
        )

    def fake_verify(r, cmd, cfg=None):
        return False, "FAILED test_a at 0x1234 in 0.21s"

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "run_verify", fake_verify)

    rc = coord_mod.run_loop(
        root, cfg, SimpleNamespace(stats={}), idx, plan_path,
        apply=True, verify="pytest -q", repair_rounds=5, validate_plan=False,
    )
    assert rc == 1
    assert repair_calls["n"] == 1


def test_coordinator_clarifies_ambiguous_intent_only_when_adaptive_enabled(
    tmp_path, monkeypatch,
):
    for adaptive, expect_ask in ((True, True), (False, False)):
        sub = tmp_path / f"adaptive_{adaptive}"
        root, idx, cfg = _make_project(sub)
        cfg.adaptive_execution = adaptive
        plan_path = root / "PLAN.md"
        plan_path.write_text("- [ ] fix it\n", encoding="utf-8")

        asked: list[str] = []
        seen_prompts: list[str] = []

        def fake_ask(q):
            asked.append(q)
            return "Fix compute in app.py"

        cfg._ask_user = fake_ask

        def fake_run_task(r, c, cl, ag, ix, task, **kw):
            seen_prompts.append(task)
            return loop_types.TaskResult(
                [Result(True, "app.py", "ok", "", "", "", "")],
                "done", True, ["app.py"], ix,
            )

        monkeypatch.setattr(loop, "run_task", fake_run_task)
        rc = coord_mod.run_loop(
            root, cfg, SimpleNamespace(stats={}), idx, plan_path,
            apply=True, verify="", validate_plan=False,
        )
        assert rc == 0
        assert bool(asked) is expect_ask
        if expect_ask:
            assert "USER CLARIFICATION" in seen_prompts[0]
            assert "Fix compute in app.py" in seen_prompts[0]
        else:
            assert "USER CLARIFICATION" not in seen_prompts[0]


def test_gather_preserves_carried_evidence_only_when_adaptive_enabled(tmp_path):
    root, idx, cfg = _make_project(tmp_path)
    prev_agent = Agent(idx, SimpleNamespace(stats={}), cfg)
    disk_lines = "\n".join((root / "app.py").read_text(encoding="utf-8").splitlines()[:2])
    prev_agent.evidence.record("app.py", 1, 2, disk_lines, 1)
    prev_agent.record_read_span("app.py", 1, 2)
    prev_agent._record_failed_hypothesis("app.py", "old failure")

    # Adaptive enabled: valid evidence and hypotheses carry across transition.
    cfg.adaptive_execution = True
    next_agent = Agent(idx, SimpleNamespace(stats={}), cfg)
    carried = next_agent.carry_evidence_from(prev_agent)
    assert carried == 1
    assert len(next_agent.evidence.spans) == 1
    assert "app.py" in next_agent._read_spans
    assert next_agent._failed_hypotheses == [("app.py", "old failure")]

    # If file on disk changed after prev_agent read it, stale evidence is NOT carried!
    (root / "app.py").write_text("def compute(x: int) -> int:\n    return x + 99\n", encoding="utf-8")
    stale_agent = Agent(idx, SimpleNamespace(stats={}), cfg)
    assert stale_agent.carry_evidence_from(prev_agent) == 0
    assert stale_agent.evidence.spans == []


# ---------------------------------------------------------------------------
# 6. Gate N1 fixes: real RunCoordinator+ladder escalation, specialist fallback,
#    EvidenceStore/diagnostics invalidation, and Advisories 1 & 2
# ---------------------------------------------------------------------------

class _ScriptedChatClient:
    """Minimal chat client for real two-phase Agent.gather/answer runs."""

    def __init__(self, replies, *, cfg=None):
        self._replies = list(replies)
        self.cfg = cfg
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.cancel_event = None
        self.stream_truncated = False

    def chat(self, messages, max_tokens=1000, stream=False, **kw):
        self.stats["calls"] += 1
        self.stats["completion_tokens"] += 10
        if self._replies:
            item = self._replies.pop(0)
            return item(messages) if callable(item) else item
        return '{"action": "finish"}'

    def chat_json(self, messages, schema, max_tokens=1000, **kw):
        import json as _json
        raw = self.chat(messages, max_tokens=max_tokens, **kw)
        if isinstance(raw, dict):
            return raw
        return _json.loads(raw)


def test_coordinator_with_real_run_task_ladder_escalation_and_rollback(tmp_path, monkeypatch):
    from pedacito import roles as roles_mod
    from pedacito.loop.phases import execute_step

    # Case A: worker lands nothing (attempt 1) -> _run_ladder_inner escalates to
    # `escalate` client (attempt 2), which lands the edit; RunCoordinator publishes it.
    root, idx, cfg = _make_project(tmp_path / "case_a")
    cfg.auto_escalate = True
    cfg.adaptive_execution = True
    cfg.auto_green_ratchet = False
    cfg.incremental_edit_loop = False
    cfg.interface_lock = False
    cfg.best_of = 1
    cfg.verify_answer = "off"
    plan_path = root / "PLAN.md"
    plan_path.write_text("- [ ] Update compute in app.py\n", encoding="utf-8")

    worker_client = _ScriptedChatClient([
        '{"action": "read", "file": "app.py", "start": 1, "end": 5}',
        '{"action": "done"}',
        "I am not sure what to edit.",
        "Still no blocks.",
        "Still no blocks.",
    ], cfg=cfg)
    esc_client = _ScriptedChatClient([
        '{"action": "read", "file": "app.py", "start": 1, "end": 5}',
        '{"action": "done"}',
        "--- FILE: app.py\n<<<<<<< SEARCH\nreturn x + 1\n=======\nreturn x + 10\n>>>>>>> REPLACE\n",
    ], cfg=cfg)

    monkeypatch.setattr(
        roles_mod, "client_for",
        lambda c, role, default: esc_client if role == "escalate" else default,
    )
    # Restore real run_task on pedacito.loop in case another test patched it,
    # and run through RunCoordinator.
    monkeypatch.setattr(loop, "run_task", execute_step.run_task)

    rc = coord_mod.RunCoordinator(
        root, cfg, worker_client, idx, plan_path,
        apply=True, verify="", validate_plan=False,
    ).run()
    assert rc == 0
    assert "return x + 10" in (root / "app.py").read_text(encoding="utf-8")
    assert "- [x] Update compute in app.py" in plan_path.read_text(encoding="utf-8")
    assert loop_types.task_context(cfg).attempt_id >= 2

    # Case B: worker lands an edit with a pending escalation reason (attempt 1),
    # escalate client runs (attempt 2) and lands nothing -> _run_ladder_inner
    # rolls back tr2 and returns tr stamped with current attempt_id (2),
    # and RunCoordinator still publishes tr cleanly.
    root_b, idx_b, cfg_b = _make_project(tmp_path / "case_b")
    cfg_b.auto_escalate = True
    cfg_b.adaptive_execution = True
    cfg_b.auto_green_ratchet = False
    cfg_b.incremental_edit_loop = False
    cfg_b.interface_lock = False
    cfg_b.best_of = 1
    cfg_b.verify_answer = "off"
    cfg_b._pending_escalation_reason = "prior semantic miss"
    plan_b = root_b / "PLAN.md"
    plan_b.write_text("- [ ] Update compute in app.py\n", encoding="utf-8")

    worker_b = _ScriptedChatClient([
        '{"action": "read", "file": "app.py", "start": 1, "end": 5}',
        '{"action": "done"}',
        "--- FILE: app.py\n<<<<<<< SEARCH\nreturn x + 1\n=======\nreturn x + 20\n>>>>>>> REPLACE\n",
    ], cfg=cfg_b)
    esc_b = _ScriptedChatClient([
        '{"action": "read", "file": "app.py", "start": 1, "end": 5}',
        '{"action": "done"}',
        "Prose without blocks.",
        "Prose without blocks.",
        "Prose without blocks.",
    ], cfg=cfg_b)

    monkeypatch.setattr(
        roles_mod, "client_for",
        lambda c, role, default: esc_b if role == "escalate" else default,
    )
    rc_b = coord_mod.RunCoordinator(
        root_b, cfg_b, worker_b, idx_b, plan_b,
        apply=True, verify="", validate_plan=False,
    ).run()
    assert rc_b == 0
    assert "- [x] Update compute in app.py" in plan_b.read_text(encoding="utf-8")
    assert loop_types.task_context(cfg_b).attempt_id >= 2


def test_coordinator_does_not_mutate_stub_task_result_attempt_id_across_retries(tmp_path, monkeypatch):
    root, idx, cfg = _make_project(tmp_path)
    cfg.adaptive_execution = True
    plan_path = root / "PLAN.md"
    plan_path.write_text("- [ ] Update app.py\n", encoding="utf-8")

    # Shared stub TaskResult with _attempt_id unset (None) reused across retry & repair.
    shared_noop_tr = loop_types.TaskResult([], "No changes: wait", False, [], idx)
    shared_ok_tr = loop_types.TaskResult(
        [Result(True, "app.py", "applied", "", "", "", "")],
        "edited", True, ["app.py"], idx,
    )
    calls = {"n": 0}

    def fake_run_task(r, c, cl, ag, ix, task, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            # First call triggers a retry (incomplete with no edits).
            shared_noop_tr.reply = "I still need to update app.py later."
            return shared_noop_tr
        return shared_ok_tr

    verify_n = {"n": 0}

    def fake_verify(r, cmd, cfg=None):
        verify_n["n"] += 1
        return (verify_n["n"] >= 2), ("FAILED" if verify_n["n"] == 1 else "1 passed")

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "run_verify", fake_verify)

    rc = coord_mod.run_loop(
        root, cfg, SimpleNamespace(stats={}), idx, plan_path,
        apply=True, verify="pytest -q", repair_rounds=1, validate_plan=False,
    )
    assert rc == 0
    assert calls["n"] == 3  # initial (retried), retry (succeeded), repair (passed verify)
    assert getattr(shared_noop_tr, "_attempt_id", None) is None
    assert getattr(shared_ok_tr, "_attempt_id", None) is None
    assert "- [x] Update app.py" in plan_path.read_text(encoding="utf-8")


def test_specialist_zero_edit_fallback_guards_and_budget_inheritance(tmp_path, monkeypatch):
    from pedacito import roles as roles_mod
    from pedacito.llm import BudgetExceeded
    from pedacito.loop.phases import execute_step

    root, idx, cfg = _make_project(tmp_path)
    cfg.max_task_seconds = 30.0
    cfg.max_task_completion_tokens = 1000
    cfg.max_total_model_calls = 10
    specialist = SimpleNamespace(
        cfg=cfg, stats={}, active_model_role={"role": "specialist", "profile": "math"},
    )
    fb_client = SimpleNamespace(
        cfg=cfg, stats={}, cancel_event=None,
        active_model_role={"role": "specialist", "profile": "coder"},
    )
    monkeypatch.setattr(roles_mod, "select_coding_fallback", lambda c, exclude=(): "coder")
    monkeypatch.setattr(roles_mod, "switch_specialist_client", lambda c, cl, name: fb_client)

    # 1. Short-circuit when tr.budget_hit is True.
    ladder_calls = {"n": 0}
    monkeypatch.setattr(
        loop, "_run_ladder",
        lambda *a, **kw: ladder_calls.__setitem__("n", ladder_calls["n"] + 1),
    )
    tr_budget = loop_types.TaskResult([], "stopped", False, [], idx, budget_hit=True, budget_reason="max_task_seconds")
    out = execute_step._specialist_zero_edit_fallback(
        root, cfg, specialist, idx, "Edit app.py", tr_budget,
        {"apply": True, "review": False, "is_repair": False, "answer_system": None},
    )
    assert out is tr_budget
    assert ladder_calls["n"] == 0

    # 2. Short-circuit when remaining budget from tr.stats is already exhausted.
    tr_spent_all = loop_types.TaskResult(
        [], "attempted edit but failed", False, [], idx,
        stats={"seconds": 5.0, "completion_tokens": 1000, "calls": 4},
    )
    out2 = execute_step._specialist_zero_edit_fallback(
        root, cfg, specialist, idx, "Edit app.py", tr_spent_all,
        {"apply": True, "review": False, "is_repair": False, "answer_system": None},
    )
    assert out2.budget_hit is True
    assert ladder_calls["n"] == 0

    # 3. Remaining budget inherited inside _run_ladder and restored in finally; _attempt_id stamped.
    seen_caps = {}

    def fake_ladder(r, c, cl, ag, ix, t, **kw):
        seen_caps["sec"] = c.max_task_seconds
        seen_caps["tok"] = c.max_task_completion_tokens
        seen_caps["calls"] = c.max_total_model_calls
        return loop_types.TaskResult([], "still empty", False, [], ix)

    monkeypatch.setattr(loop, "_run_ladder", fake_ladder)
    tr_partial = loop_types.TaskResult(
        [], "attempted edit but failed", False, [], idx,
        stats={"seconds": 10.0, "completion_tokens": 350, "calls": 3},
    )
    out3 = execute_step._specialist_zero_edit_fallback(
        root, cfg, specialist, idx, "Edit app.py", tr_partial,
        {"apply": True, "review": False, "is_repair": False, "answer_system": None},
    )
    assert seen_caps == {"sec": 20.0, "tok": 650, "calls": 7}
    assert cfg.max_task_seconds == 30.0
    assert cfg.max_task_completion_tokens == 1000
    assert cfg.max_total_model_calls == 10
    assert out3._attempt_id == loop_types.task_context(cfg).attempt_id

    # 4. Cancellation check before _run_ladder and BudgetExceeded re-raise.
    def raise_budget(*a, **kw):
        raise BudgetExceeded("cap")

    monkeypatch.setattr(loop, "_run_ladder", raise_budget)
    with pytest.raises(BudgetExceeded):
        execute_step._specialist_zero_edit_fallback(
            root, cfg, specialist, idx, "Edit app.py",
            loop_types.TaskResult([], "attempted edit but failed", False, [], idx, stats={"seconds": 1.0, "completion_tokens": 10, "calls": 1}),
            {"apply": True, "review": False, "is_repair": False, "answer_system": None},
        )
    assert cfg.max_task_seconds == 30.0

    cancel_ev = threading.Event()
    cancel_ev.set()
    fb_client.cancel_event = cancel_ev
    with pytest.raises(CancelledError):
        execute_step._specialist_zero_edit_fallback(
            root, cfg, specialist, idx, "Edit app.py",
            loop_types.TaskResult([], "attempted edit but failed", False, [], idx, stats={"seconds": 1.0, "completion_tokens": 10, "calls": 1}),
            {"apply": True, "review": False, "is_repair": False, "answer_system": None},
        )


def test_invalidate_prunes_evidence_store_and_active_diagnostics(tmp_path):
    from pedacito.loop import answer as answer_mod
    from pedacito.loop import verify as loop_verify_mod

    root, idx, cfg = _make_project(tmp_path)
    agent = Agent(idx, _ScriptedChatClient([]), cfg)
    agent.evidence.record("app.py", 1, 2, "def compute(x: int) -> int:\n    return x + 1", 1)
    agent.evidence.record("helper.py", 1, 2, "def double(n: int) -> int:\n    return n * 2", 1)
    agent.record_read_span("app.py", 1, 2)
    agent.record_read_span("helper.py", 1, 2)

    # Targeted invalidation prunes EvidenceStore spans for app.py only.
    agent.invalidate_files("app.py", reason="mutation")
    assert [s.file for s in agent.evidence.spans] == ["helper.py"]

    # Full rollback invalidation clears all EvidenceStore spans.
    agent.invalidate_all(reason="rollback")
    assert agent.evidence.spans == []

    # bind_active_diagnostics + valid_active_diagnostics evict stale entries on file change.
    agent.bind_active_diagnostics({"app.py": ["line 2: bad"], "helper.py": ["line 1: warn"]})
    (root / "app.py").write_text("def compute(x: int) -> int:\n    return x + 9\n", encoding="utf-8")
    valid = agent.valid_active_diagnostics()
    assert "app.py" not in valid
    assert "helper.py" in valid

    # answer.intent_source uses valid_active_diagnostics() (evicts changed helper.py too).
    (root / "helper.py").write_text("def double(n: int) -> int:\n    return n * 9\n", encoding="utf-8")
    _ = answer_mod.intent_source(agent, "### app.py\nx\n", max_source_tokens=100)
    assert agent.active_diagnostics == {}

    # loop.verify._post_edit_lint_incremental binds diagnostics via bind_active_diagnostics.
    cfg.post_edit_check = True
    cfg.repair_rounds = 1
    from pedacito import diagnostics as diag_mod
    orig_qf = diag_mod.quick_findings
    orig_nf = diag_mod.new_findings
    try:
        diag_mod.quick_findings = lambda r, ch: {"app.py": ["err"]}
        diag_mod.new_findings = lambda b, c: {"app.py": ["err"]}
        agent.client = _ScriptedChatClient(["NOTHING MORE"])
        loop_verify_mod._post_edit_lint_incremental(
            root, cfg, agent, "fix", [Result(True, "app.py", "ok", "", "", "", "")],
            "", None, {},
        )
        assert agent._diagnostics_revision is not None
        assert "app.py" in agent._diagnostics_hashes
    finally:
        diag_mod.quick_findings = orig_qf
        diag_mod.new_findings = orig_nf


def test_coordinator_budget_snap_keyed_by_client_and_stale_added_files_reindexed(tmp_path, monkeypatch):
    # Advisory 1: specialist task_client and worker client have independent stats snapshots.
    root, idx, cfg = _make_project(tmp_path / "adv1")
    cfg.adaptive_execution = True
    cfg.max_total_model_calls = 10
    cfg.max_task_completion_tokens = 1000
    plan_path = root / "PLAN.md"
    plan_path.write_text("- [ ] Fix app.py\n", encoding="utf-8")

    worker = SimpleNamespace(stats={"calls": 50, "completion_tokens": 5000})
    spec_client = SimpleNamespace(stats={"calls": 0, "completion_tokens": 0})
    monkeypatch.setattr(
        loop, "_specialist_route",
        lambda r, c, cl, ag, ix, t, is_repair=False: (spec_client, ag),
    )

    seen_caps = []

    def fake_run_task(r, c, cl, ag, ix, task, **kw):
        seen_caps.append((kw.get("is_repair", False), c.max_total_model_calls, c.max_task_completion_tokens))
        cl.stats["calls"] += 2
        cl.stats["completion_tokens"] += 100
        return loop_types.TaskResult(
            [Result(True, "app.py", "ok", "", "", "", "")],
            "ok", True, ["app.py"], ix,
            stats={"calls": 2, "completion_tokens": 100, "seconds": 1.0},
        )

    v_n = {"n": 0}

    def fake_verify(r, cmd, cfg=None):
        v_n["n"] += 1
        return (v_n["n"] >= 2), ("FAIL" if v_n["n"] == 1 else "PASS")

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(loop, "run_verify", fake_verify)
    rc = coord_mod.run_loop(
        root, cfg, worker, idx, plan_path,
        apply=True, verify="pytest -q", repair_rounds=1, validate_plan=False,
    )
    assert rc == 0
    # Repair round ran on `worker` (which already had lifetime calls=50, tokens=5000);
    # remaining budget must be 10-2=8 calls and 1000-100=900 tokens, NOT exhausted!
    assert seen_caps == [(False, 10, 1000), (True, 8, 900)]

    # Advisory 2: gather & interleaved pass idx.added_files to reindex_files on stale().
    root2, idx2, cfg2 = _make_project(tmp_path / "adv2")
    (root2 / "new_mod.py").write_text("def added_fn():\n    return 7\n", encoding="utf-8")
    ag2 = Agent(idx2, _ScriptedChatClient(['{"action": "done"}']), cfg2)
    ag2.gather("Inspect project", verbose=False)
    assert "new_mod.py" in ag2.index.files

    (root2 / "new_mod2.py").write_text("def added_fn2():\n    return 8\n", encoding="utf-8")
    cl2 = ScriptedInterleavedClient([[("finish", {"summary": "done"})]])
    ag3 = Agent(ag2.index, cl2, cfg2)
    res2 = interleaved.run_interleaved(ag3, "Inspect project", apply=False)
    assert res2.ok is True
    assert "new_mod2.py" in ag3.index.files
