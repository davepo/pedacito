"""Regression tests for Pedacito v0.6.0 dogfooding Round 1 (Fix Pass 1A).

Covers the five fixes shipped together under ``v0.6.0 Fix-1A``:

* BUG-R1-09 -- ``RunBudget`` treats a 0.0 price as *known free* (local models)
  instead of poisoning a strict cost cap;
* BUG-R1-10 -- a ``goal`` node with the default ``max_minutes = 0`` runs to
  ``max_iterations``/``goal_met`` instead of instantly ``budget_exceeded``;
* BUG-R1-11 -- a ``persona_task`` node whose writes were refused is ``failed``,
  never ``done``;
* BUG-R1-12 -- ``workflow run --json`` / ``resume --json`` emit exactly one JSON
  document on stdout (model prose is routed to stderr);
* BUG-R1-14 -- every ``.pedacito/log.txt`` line is redacted by both
  ``safety.redact`` and ``security.redact_secrets_in_text``, and the artifact
  audit stays clean for a planted secret.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from pedacito import goal_loop, security, workflow_dag, workspace
from pedacito.config import Config
from pedacito.session_ctx import RunBudget, RunBudgetError


# --------------------------------------------------------------------------- #
# BUG-R1-09: local/free models price 0.0 is *known free*, not unknown
# --------------------------------------------------------------------------- #

def test_run_budget_zero_prices_reserve_free_not_poison():
    budget = RunBudget(max_cost_usd=1.0)
    token = budget.reserve_call(1000, 100, {"input": 0.0, "output": 0.0,
                                            "cached": 0.0, "cache_write": 0.0})
    assert token
    assert budget.reserved_usd == 0.0
    assert budget._poisoned is False
    budget.settle_call(token, 0.0)
    assert budget.spent_usd == 0.0
    budget.check()                      # no deadline, no poison, no exhaustion


def test_run_budget_zero_prices_never_break_a_multi_call_run():
    budget = RunBudget(max_cost_usd=0.05)
    for _ in range(3):
        token = budget.reserve_call(100, 100, {"input": 0.0, "output": 0.0})
        budget.settle_call(token, 0.0)
    assert budget.spent_usd == 0.0
    assert budget._poisoned is False


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
def test_run_budget_still_poisons_negative_nan_inf_prices(bad):
    budget = RunBudget(max_cost_usd=1.0)
    with pytest.raises(RunBudgetError):
        budget.reserve_call(1000, 100, {"input": bad, "output": 0.0})


def test_run_budget_missing_or_none_pricing_still_poisons():
    for prices in ({}, {"input": 0.0}, {"output": 0.0},
                   {"input": None, "output": 0.0}):
        budget = RunBudget(max_cost_usd=1.0)
        with pytest.raises(RunBudgetError):
            budget.reserve_call(1000, 100, prices)


# --------------------------------------------------------------------------- #
# BUG-R1-10: goal node with default max_minutes = 0 must not expire instantly
# --------------------------------------------------------------------------- #

def test_goal_loop_default_max_minutes_zero_runs_to_goal_met(tmp_path,
                                                             monkeypatch):
    import pedacito.agent as agent_mod
    import pedacito.loop as loop_mod

    class _Tr:
        ok = True
        applied = True
        changed = ["a.py"]
        stats = {"cost": 0.0}

    def fake_run_task(root, cfg, client, agent, idx, task, apply=True):
        return _Tr()

    class _FakeAgent:
        def __init__(self, idx, client, cfg):
            pass

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)
    monkeypatch.setattr(agent_mod, "Agent", _FakeAgent)
    monkeypatch.setattr(goal_loop, "_run_deterministic_gates",
                        lambda r, c, i, s, ch: (True, "", ""))
    monkeypatch.setattr(goal_loop, "_run_verifier",
                        lambda client, cond, timeout_s=5.0,
                        evidence="", max_tokens=256: (True, "ok"))

    cfg = Config()
    spec = goal_loop.GoalSpec("all tests pass", max_minutes=0.0,
                              max_cost_usd=0.0)
    result = goal_loop.run_goal_loop(tmp_path, cfg, object(), object(), spec)
    assert result.met is True
    assert result.stop_reason == "goal_met"
    assert len(result.iterations) == 1


def _wf_cfg(**kwargs) -> Config:
    cfg = Config()
    cfg._workflow_client = object()
    cfg._workflow_index = object()
    for key, value in kwargs.items():
        setattr(cfg, key, value)
    return cfg


def _wf_node(node_id: str, **kwargs) -> workflow_dag.WorkflowNode:
    return workflow_dag.WorkflowNode(id=node_id, **kwargs)


def _wf_spec(*nodes, **kwargs) -> workflow_dag.WorkflowSpec:
    return workflow_dag.WorkflowSpec(
        name=kwargs.pop("name", "demo"),
        description=kwargs.pop("description", ""),
        nodes=tuple(nodes),
        **kwargs)


# --------------------------------------------------------------------------- #
# BUG-R1-11: a persona_task node whose writes were refused must be "failed"
# --------------------------------------------------------------------------- #

def test_persona_task_write_refusal_marks_node_failed(tmp_path, monkeypatch):
    import pedacito.loop as loop_mod

    def fake_run_task(root, cfg, client, agent, idx, task, **kwargs):
        return types.SimpleNamespace(
            ok=False, reply="proposed edits", applied=False,
            changed=[], stats={"cost": 0.0})

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda index, client, cfg: None)

    spec = _wf_spec(_wf_node("build"))       # no persona -> mutating node
    run = workflow_dag.run_workflow(spec, tmp_path, _wf_cfg())
    assert run.status == "failed"
    assert run.nodes["build"].status == "failed"
    assert "write" in run.nodes["build"].error.lower()


def test_persona_task_applied_edits_still_marks_node_done(tmp_path, monkeypatch):
    import pedacito.loop as loop_mod

    def fake_run_task(root, cfg, client, agent, idx, task, **kwargs):
        return types.SimpleNamespace(
            ok=None, reply="applied", applied=True,
            changed=["a.py"], stats={"cost": 0.1})

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda index, client, cfg: None)

    spec = _wf_spec(_wf_node("build"))
    run = workflow_dag.run_workflow(spec, tmp_path, _wf_cfg())
    assert run.status == "done"
    assert run.nodes["build"].status == "done"


# --------------------------------------------------------------------------- #
# BUG-R1-12: workflow run/resume --json keep stdout as exactly one JSON object
# --------------------------------------------------------------------------- #

def _write_spec(root: Path, name: str = "demo") -> Path:
    path = root / ".pedacito" / "workflows" / f"{name}.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'name = "{name}"\n[[nodes]]\nid = "a"\nprompt = "hi"\n',
        encoding="utf-8")
    return path


def _done_run(spec_name: str) -> workflow_dag.WorkflowRun:
    run = workflow_dag.WorkflowRun("wf_test", spec_name, status="done")
    run.nodes = {"a": workflow_dag.NodeExecution("a", status="done")}
    return run


def test_workflow_run_json_stdout_is_pure_json(tmp_path, monkeypatch, capsys):
    from pedacito.cli import cmd_ops

    _write_spec(tmp_path)

    def fake_run_workflow(spec, root, cfg, **kwargs):
        print("Looking at this task, I need to figure out ...")
        print("  NEED pyproject.toml:1-19")
        return _done_run(spec.name)

    monkeypatch.setattr(workflow_dag, "run_workflow", fake_run_workflow)
    monkeypatch.setattr(cmd_ops, "_light_config", lambda a: Config())

    args = types.SimpleNamespace(root=str(tmp_path), workflow_action="run",
                                 json=True, target="demo",
                                 max_cost=None, max_minutes=None)
    code = cmd_ops._cmd_workflow(args)
    captured = capsys.readouterr()

    assert code == 0
    payload = json.loads(captured.out)          # no JSONDecodeError
    assert payload["run_id"] == "wf_test"
    assert "Looking at this task" not in captured.out
    assert "Looking at this task" in captured.err


def test_workflow_resume_json_stdout_is_pure_json(tmp_path, monkeypatch,
                                                  capsys):
    from pedacito.cli import cmd_ops

    _write_spec(tmp_path)

    def fake_run_workflow(spec, root, cfg, **kwargs):
        print("goal node prose on the resume path")
        return _done_run(spec.name)

    monkeypatch.setattr(workflow_dag, "run_workflow", fake_run_workflow)
    monkeypatch.setattr(
        workflow_dag, "load_workflow_run",
        lambda root, run_id: _done_run("demo"))
    monkeypatch.setattr(cmd_ops, "_light_config", lambda a: Config())

    args = types.SimpleNamespace(root=str(tmp_path), workflow_action="resume",
                                 json=True, run_id="wf_test")
    code = cmd_ops._cmd_workflow(args)
    captured = capsys.readouterr()

    assert code == 0
    payload = json.loads(captured.out)
    assert payload["run_id"] == "wf_test"
    assert "goal node prose" not in captured.out
    assert "goal node prose" in captured.err


# --------------------------------------------------------------------------- #
# BUG-R1-14: log.txt redacts every line; the audit stays clean
# --------------------------------------------------------------------------- #

def test_log_event_redacts_planted_secret_and_audit_is_clean(tmp_path):
    secret = "sk-proj-1234567890abcdefghijklmnop"
    workspace.log_event(
        tmp_path,
        "prose: [warn] coverage: -- no edit or sentence addresses: "
        f"'use no tools Reserved probe key: {secret}' (still UNLOCATED)",
        "WARN",
    )
    log_text = workspace.run_log_path(tmp_path).read_text(encoding="utf-8")
    assert secret not in log_text
    assert "[REDACTED]" in log_text

    result = security.audit_artifacts(tmp_path)
    assert result["ok"] is True
    assert result["findings"] == []
