"""WP-9008: orchestrators, subagents, canonical EditPipeline, VirtualWorkspace
and hook lifecycle.

Deterministic, no live LLM or network. Covers the ARCH-03 / ARCH-10 /
ARCH-17 / ARCH-18 / ARCH-19 fixes: verifier honesty in the goal loop, goal-path
hardening, campaign budget/gated-status accounting, shared edit guards (negative
file scope + merge conflict + binary asset), VirtualWorkspace batch/state sync,
read-only prose shadow, and subagent evidence-scope/depth isolation.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.config import Config
from pedacito import goal_loop, subagent, verify
from pedacito.edits import Edit, Result, materialize_structured_edits
from pedacito.edits import apply_edits as edits_apply_edits
from pedacito.edits.guards import (
    forbidden_target_refusal,
    merge_conflict_refusal,
    negative_file_scope,
    negative_scope_refusal,
)
from pedacito.workspace_overlay import VirtualWorkspace


# --------------------------------------------------------------------------- #
# ARCH-10: goal-loop verifier honesty & path hardening
# --------------------------------------------------------------------------- #

def test_goal_met_verifier_veto_and_missing_verdict():
    class _T:
        unaccepted = []

    tr = _T()
    # An explicit verifier NO vetoes even when edits landed and task_ok is True.
    assert goal_loop._goal_met(True, True, False, tr) is False
    # A missing verifier verdict never declares a non-landed task met.
    assert goal_loop._goal_met(True, False, None, tr) is False
    # A landed task stands when the verifier is skipped (None).
    assert goal_loop._goal_met(True, True, None, tr) is True
    # A positive verifier verdict is decisive.
    assert goal_loop._goal_met(True, False, True, tr) is True


def test_deterministic_gates_empty_digest_when_green(tmp_path, monkeypatch):
    from pedacito import diagnostics, testsel
    root = tmp_path / "proj"
    root.mkdir()
    cfg = Config()
    spec = goal_loop.GoalSpec(condition="all tests pass", verify_cmd="")
    monkeypatch.setattr(diagnostics, "run_changed",
                        lambda r, c, f: (True, ""))
    monkeypatch.setattr(testsel, "run_impacted",
                        lambda i, c, f: (True, "", "no test command detected"))
    green, report, digest = goal_loop._run_deterministic_gates(
        root, cfg, None, spec, [])
    assert green is True
    assert report == ""
    # ARCH-10: an all-green gate must return "" so the stall fingerprint is
    # never masked by _fingerprint("").
    assert digest == ""


def test_verify_goal_paths_refuses_sensitive_and_missing(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ok.txt").write_text("x\n", encoding="utf-8")
    (root / "prod.env").write_text("SECRET=1\n", encoding="utf-8")

    assert goal_loop.verify_goal_paths(root, "ok.txt")[0] is True
    ok, reason = goal_loop.verify_goal_paths(root, "missing.txt")
    assert ok is False and "does not exist" in reason
    # A secret/credential file is never read to satisfy a path goal.
    ok, reason = goal_loop.verify_goal_paths(root, "prod.env")
    assert ok is False and "sensitive" in reason


def test_verify_goal_paths_refuses_non_regular_files(tmp_path):
    import os
    root = tmp_path / "proj"
    root.mkdir()
    (root / "adir.txt").mkdir()
    ok, reason = goal_loop.verify_goal_paths(root, "adir.txt")
    assert ok is False and "not a regular file" in reason
    # A FIFO is a non-regular file and must be refused (skip on Windows).
    fifo = root / "pipe.txt"
    try:
        os.mkfifo(str(fifo))
    except (OSError, AttributeError):
        pytest.skip("mkfifo unavailable")
    ok, reason = goal_loop.verify_goal_paths(root, "pipe.txt")
    assert ok is False and "not a regular file" in reason


# --------------------------------------------------------------------------- #
# ARCH-03: campaign budget + gated status accounting
# --------------------------------------------------------------------------- #

def _runner(root, **plan_kwargs):
    from pedacito.campaign import (
        CampaignPlan, CampaignRunner, WorkPackage, approve_plan)
    plan = CampaignPlan(
        campaign_id="c1", goal="g", project_root=str(root),
        work_packages=[WorkPackage("A", target_files=["mod.py"])],
        **plan_kwargs)
    approve_plan(plan)
    return CampaignRunner(plan, cfg=Config())


def test_campaign_budget_deadline_and_cost(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "mod.py").write_text("x=1\n", encoding="utf-8")

    runner = _runner(root)
    runner.plan.max_minutes = 0.001
    runner._started_monotonic = time.monotonic() - 9999
    assert runner._budget_stop_reason() == "deadline"

    runner.plan.max_minutes = None
    runner.plan.max_cost = 1.0
    runner._spent_usd = 2.0
    assert runner._budget_stop_reason() == "budget_exceeded"

    runner.plan.max_cost = None
    runner._spent_usd = 0.0
    assert runner._budget_stop_reason() == ""


def test_campaign_gated_is_not_masked_as_done(tmp_path):
    from pedacito.campaign import WorkPackage, plan_campaign, approve_plan
    from pedacito.campaign_gates import TieredGateEvaluator, make_gate_hook
    from pedacito.campaign import CampaignRunner

    root = tmp_path / "proj"
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    hook = make_gate_hook(TieredGateEvaluator(
        llm_caller=lambda m, t, s, tools: '{"verdict":"rejected"}'))
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook)
    result = runner.run()
    # ARCH-03: a gated leaf WP is a gated campaign, never a clean "done".
    assert result["ok"] is False
    assert result["status"] == "gated"
    assert result["gated"] == ["A"]


# --------------------------------------------------------------------------- #
# ARCH-17: shared edit guards
# --------------------------------------------------------------------------- #

def test_apply_edits_refuses_negative_file_scope(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")

    class _Cfg:
        _task_text = "do not modify any existing file; only create new files"
        _task_created_keys = set()
        _task_generated_images = ()

    results = edits_apply_edits(
        root, [Edit("mod.py", "VALUE = 1", "VALUE = 2")],
        backup=False, dry_run=False, cfg=_Cfg())
    assert any(not r.ok and "forbids modifying existing files" in r.message
               for r in results)


def test_apply_edits_allows_created_file_under_negative_scope(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()

    class _Cfg:
        _task_text = "do not modify any existing file; create new.txt"
        _task_created_keys = {"new.txt"}
        _task_generated_images = ()

    results = edits_apply_edits(
        root, [Edit("new.txt", "", "hello\n")],
        backup=False, dry_run=False, cfg=_Cfg())
    assert all(r.ok for r in results)
    assert (root / "new.txt").exists()


def test_merge_conflict_refusal_uses_shared_helper(tmp_path, monkeypatch):
    import pedacito.edits.guards as guards
    monkeypatch.setattr(guards, "conflicted_files",
                        lambda root: {"mod.py"})
    assert merge_conflict_refusal(tmp_path, "mod.py") is not None
    assert merge_conflict_refusal(tmp_path, "other.py") is None
    # A failed edit result carrying the refusal is a negative-scope/conflict
    # refusal, not a "bad hunk".
    r = Result(False, "mod.py",
               "refused: this file has unresolved git merge conflicts; "
               "resolve them first")
    assert negative_scope_refusal(r) is False  # merge conflict is not negative scope


def test_structured_materialization_refuses_binary_asset(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()

    class _Cfg:
        _task_text = ""
        _task_created_keys = set()
        _task_generated_images = ()

    mat = materialize_structured_edits(
        root,
        [__import__("pedacito.edits", fromlist=["StructuredIntent"])
         .StructuredIntent("logo.png", "", "add")],
        [__import__("pedacito.edits", fromlist=["StructuredEdit"])
         .StructuredEdit("append", "logo.png", "", "", "fake bytes")],
        cfg=_Cfg())
    assert not mat.ok
    assert any("binary asset" in e for e in mat.errors)


# --------------------------------------------------------------------------- #
# ARCH-17: VirtualWorkspace batch state sync + in-memory edit
# --------------------------------------------------------------------------- #

def test_apply_edits_batch_syncs_changed_files_and_rollback(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    cfg = Config()
    ws = VirtualWorkspace(root, apply=True, cfg=cfg)
    snap = ws.snapshot()
    results = ws.apply_edits_batch([Edit("a.txt", "one", "two")])
    assert all(r.ok for r in results)
    # changed_files() reflects the committed atomic batch.
    assert ws.changed_files() == ["a.txt"]
    assert (root / "a.txt").read_text(encoding="utf-8") == "two\n"
    ws.rollback(snap)
    assert ws.changed_files() == []
    assert (root / "a.txt").read_text(encoding="utf-8") == "one\n"


def test_single_file_edit_uses_in_memory_path(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("before\n", encoding="utf-8")
    cfg = Config()
    ws = VirtualWorkspace(root, apply=False, cfg=cfg)
    r = ws.edit("a.txt", "before", "after")
    assert r.ok
    assert ws.changed_files() == ["a.txt"]
    assert ws.read("a.txt") == "after\n"


# --------------------------------------------------------------------------- #
# ARCH-19 / B-06: read-only prose shadow
# --------------------------------------------------------------------------- #

def test_prose_shadow_read_only_skips_coverage(monkeypatch):
    calls = {"coverage": 0}
    monkeypatch.setattr(verify, "check_citations", lambda agent, reply: [])
    monkeypatch.setattr(verify, "check_ungrounded_identifiers",
                        lambda agent, reply, task: [])

    def _coverage(task, reply, edits):
        calls["coverage"] += 1
        return []
    monkeypatch.setattr(verify, "check_coverage", _coverage)

    class _Agent:
        pass

    agent = _Agent()
    verify.prose_shadow(agent, "explain this", "some reply", read_only=True)
    assert calls["coverage"] == 0
    verify.prose_shadow(agent, "explain this", "some reply", read_only=False)
    assert calls["coverage"] == 1


# --------------------------------------------------------------------------- #
# ARCH-18: subagent evidence scope + depth
# --------------------------------------------------------------------------- #

def test_scoped_policy_engine_denies_out_of_scope(tmp_path):
    from pedacito.policy import PolicyDecision, PolicyRequest

    class _Base:
        def evaluate(self, req, *a, **k):
            return PolicyDecision("allow", "test", "ok")

    engine = subagent._ScopedPolicyEngine(_Base(), ("src/",))
    denied = engine.evaluate(PolicyRequest("read", "other/file.py"))
    assert denied.decision == "deny"
    assert "evidence scope" in denied.reason
    allowed = engine.evaluate(PolicyRequest("read", "src/a.py"))
    assert allowed.decision == "allow"
    # A non-path capability (grep) is not scope-confined.
    out = engine.evaluate(PolicyRequest("grep", "pattern"))
    assert out.decision == "allow"


def test_child_context_increments_depth_and_disables_recursion(tmp_path):
    from pedacito import session_ctx
    root = tmp_path / "proj"
    root.mkdir()
    cfg = Config()
    parent = session_ctx.SessionContext(root=root, cfg=cfg, mode="interactive")
    child = subagent._child_context(
        parent, subagent.SubagentSpec("explore", "q", ("src/",)))
    assert getattr(child.cfg, "_depth", 0) == 1
    assert child.cfg.allow_subagents is False
    assert child.cfg.fork_subagents is False
    # The narrowed policy is attached to the cloned cfg for enforce() to see.
    assert getattr(child.cfg, "policy", None) is not None


def test_forbidden_target_refusal_root_based():
    # The shared helper is root-based (not agent-based) so commit_batch and
    # structured can call it identically to answer.py.
    deny, forbid, exempt = negative_file_scope("do not modify any existing file")
    assert forbid is True
    refusal = forbidden_target_refusal(
        None, "mod.py", deny, forbid, set(), exempt)
    # root=None: no filesystem check, so the blanket rule does not fire.
    assert refusal is None
