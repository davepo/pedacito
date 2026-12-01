"""WP-6003: resumable workflow DAGs, budgets, handoffs and persistence."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from pedacito import sandbox, workflow_dag
from pedacito.blackboard import BlackboardStore
from pedacito.config import Config


@pytest.fixture(autouse=True)
def _allow_mutating_nodes(monkeypatch):
    """Unit tests inject runners; the real D14 gate has its own test below."""
    monkeypatch.setattr(sandbox, "enforce_unattended_gate",
                        lambda *args, **kwargs: None)


def _cfg(**kwargs) -> Config:
    cfg = Config()
    for key, value in kwargs.items():
        setattr(cfg, key, value)
    return cfg


def _node(node_id: str, **kwargs) -> workflow_dag.WorkflowNode:
    return workflow_dag.WorkflowNode(id=node_id, **kwargs)


def _spec(*nodes, **kwargs) -> workflow_dag.WorkflowSpec:
    return workflow_dag.WorkflowSpec(
        name=kwargs.pop("name", "demo"),
        description=kwargs.pop("description", ""),
        nodes=tuple(nodes),
        **kwargs)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------- loading ----

def test_load_toml_spec(tmp_path):
    path = _write(
        tmp_path / ".pedacito" / "workflows" / "demo.toml",
        """
name = "review-loop"
description = "plan then build"
max_cost_usd = 1.5
max_minutes = 12
max_parallel = 2

[[nodes]]
id = "plan"
kind = "persona_task"
persona = "planner"
prompt = "Plan it"
publish_topic = "plan"

[[nodes]]
id = "build"
kind = "persona_task"
persona = "builder"
prompt = "Build it"
depends_on = ["plan"]
subscribe_topics = ["plan"]
max_retries = 2
""",
    )
    spec = workflow_dag.load_workflow_spec(path, tmp_path)
    assert spec.name == "review-loop"
    assert spec.max_cost_usd == 1.5
    assert spec.max_minutes == 12.0
    assert spec.max_parallel == 2
    assert [node.id for node in spec.nodes] == ["plan", "build"]
    build = spec.nodes[1]
    assert build.depends_on == ("plan",)
    assert build.subscribe_topics == ("plan",)
    assert build.max_retries == 2
    assert build.to_dict()["id"] == "build"


def test_load_yaml_subset_spec(tmp_path):
    path = _write(
        tmp_path / ".pedacito" / "workflows" / "demo.yaml",
        """
name: yaml-loop
nodes:
  - id: plan
    kind: persona_task
    persona: planner
    prompt: |
      Investigate the change.
      Write a short plan.
  - id: verify
    kind: goal
    prompt: tests pass
    verify_cmd: pytest -q
    depends_on: [plan]
""",
    )
    spec = workflow_dag.load_workflow_spec(path, tmp_path)
    assert spec.name == "yaml-loop"
    assert spec.nodes[0].prompt.startswith("Investigate the change.")
    assert spec.nodes[1].kind == "goal"
    assert spec.nodes[1].verify_cmd == "pytest -q"


def test_load_rejects_containment_escape_and_unknown_suffix(tmp_path):
    outside = _write(tmp_path.parent / "outside.toml", "name = 'x'\n")
    with pytest.raises(workflow_dag.WorkflowSpecError):
        workflow_dag.load_workflow_spec(outside, tmp_path)
    bad = _write(tmp_path / ".pedacito" / "workflows" / "bad.json",
                 '{"name": "x"}')
    with pytest.raises(workflow_dag.WorkflowSpecError):
        workflow_dag.load_workflow_spec(bad, tmp_path)


def test_find_and_list_specs(tmp_path):
    _write(tmp_path / ".pedacito" / "workflows" / "one.toml",
           'name = "one"\n')
    _write(tmp_path / ".pedacito" / "workflows" / "two.yaml",
           "name: two\nnodes: []\n")
    found = workflow_dag.find_workflow_spec(tmp_path, "one")
    assert found is not None and found.name == "one.toml"
    assert workflow_dag.find_workflow_spec(tmp_path, "missing") is None
    assert workflow_dag.load_workflow_spec(Path("one"), tmp_path).name == "one"
    names = [spec.name for spec in workflow_dag.list_workflow_specs(tmp_path)]
    assert names == ["one", "two"]


# ------------------------------------------------------------- validation ----

def test_validate_catches_duplicates_unknown_deps_and_cycles():
    duplicate = _spec(_node("a"), _node("a"))
    assert "duplicate node id: a" in workflow_dag.validate_workflow_dag(duplicate)

    unknown = _spec(_node("a", depends_on=("missing",)))
    errors = workflow_dag.validate_workflow_dag(unknown)
    assert any("unknown node 'missing'" in error for error in errors)

    cycle = _spec(_node("a", depends_on=("b",)),
                  _node("b", depends_on=("a",)))
    errors = workflow_dag.validate_workflow_dag(cycle)
    assert any("cycle detected" in error for error in errors)

    self_cycle = _spec(_node("a", depends_on=("a",)))
    assert any("cycle detected" in error
               for error in workflow_dag.validate_workflow_dag(self_cycle))

    assert workflow_dag.validate_workflow_dag(
        _spec(_node("a"), _node("b", depends_on=("a",)))) == []
    assert workflow_dag.validate_workflow_dag(
        _spec()) == ["workflow has no nodes"]


# --------------------------------------------------------------- execution --

def test_linear_run_persists_redacted_state(tmp_path):
    secret = "sk-" + "a" * 30
    calls: list[str] = []

    def runner(node, ctx):
        calls.append(node.id)
        return {"status": "done", "summary": f"did {node.id} token={secret}"}

    spec = _spec(_node("a"), _node("b", depends_on=("a",)))
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(), runner=runner)
    assert calls == ["a", "b"]
    assert run.status == "done"
    assert run.nodes["a"].status == "done"
    assert run.nodes["b"].status == "done"
    assert run.total_cost_usd == 0.0

    path = workflow_dag.workflow_runs_dir(tmp_path) / f"{run.run_id}.json"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert secret not in text
    assert "[REDACTED]" in text
    payload = json.loads(text)
    assert payload["run_id"] == run.run_id
    assert payload["nodes"]["a"]["status"] == "done"

    loaded = workflow_dag.load_workflow_run(tmp_path, run.run_id)
    assert loaded is not None
    assert loaded.run_id == run.run_id
    assert loaded.nodes["b"].status == "done"
    assert workflow_dag.workflow_status(tmp_path, run.run_id).run_id == run.run_id
    assert workflow_dag.workflow_status(tmp_path).run_id == run.run_id


def test_resume_skips_done_nodes_and_retries_failed(tmp_path):
    spec = _spec(_node("a"), _node("b", depends_on=("a",)))

    def failing(node, ctx):
        if node.id == "b":
            raise RuntimeError("boom")
        return "ok"

    first = workflow_dag.run_workflow(spec, tmp_path, _cfg(), runner=failing)
    assert first.status == "failed"
    assert first.nodes["a"].status == "done"
    assert first.nodes["b"].status == "failed"
    assert "boom" in first.nodes["b"].error
    first_attempts = first.nodes["b"].attempts
    assert first_attempts >= 1

    calls: list[str] = []

    def succeeding(node, ctx):
        calls.append(node.id)
        return {"status": "done", "summary": f"redo {node.id}"}

    resumed = workflow_dag.run_workflow(
        spec, tmp_path, _cfg(), resume_run_id=first.run_id, runner=succeeding)
    assert calls == ["b"]
    assert resumed.status == "done"
    assert resumed.nodes["a"].status == "done"
    assert resumed.nodes["b"].status == "done"
    assert resumed.nodes["b"].attempts == first_attempts + 1
    assert resumed.nodes["a"].attempts == first.nodes["a"].attempts


def test_resume_rejects_unknown_run_and_mismatched_spec(tmp_path):
    with pytest.raises(workflow_dag.WorkflowSpecError):
        workflow_dag.run_workflow(_spec(_node("a")), tmp_path, _cfg(),
                                  resume_run_id="wf_missing")
    spec = _spec(_node("a"), name="one")
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(),
                                    runner=lambda node, ctx: "ok")
    other = _spec(_node("a"), name="two")
    with pytest.raises(workflow_dag.WorkflowSpecError):
        workflow_dag.run_workflow(other, tmp_path, _cfg(),
                                  resume_run_id=run.run_id)


def test_resume_state_resets_running_nodes_after_interruption(tmp_path):
    spec = _spec(_node("a"), _node("b", depends_on=("a",)))
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(),
                                    runner=lambda node, ctx: "ok")
    raw = json.loads(
        (workflow_dag.workflow_runs_dir(tmp_path)
         / f"{run.run_id}.json").read_text(encoding="utf-8"))
    raw["nodes"]["b"]["status"] = "running"
    raw["status"] = "running"
    (workflow_dag.workflow_runs_dir(tmp_path)
     / f"{run.run_id}.json").write_text(json.dumps(raw), encoding="utf-8")

    calls: list[str] = []

    def runner(node, ctx):
        calls.append(node.id)
        return "ok"

    resumed = workflow_dag.run_workflow(
        spec, tmp_path, _cfg(), resume_run_id=run.run_id, runner=runner)
    assert calls == ["b"]
    assert resumed.status == "done"


def test_shared_budget_stops_before_further_nodes(tmp_path):
    spec = _spec(_node("a"), _node("b", depends_on=("a",)),
                 max_cost_usd=0.10)

    def expensive(node, ctx):
        return {"status": "done", "cost_usd": 1.0}

    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(), runner=expensive)
    assert run.status == "budget_exceeded"
    assert run.total_cost_usd == 1.0
    assert run.nodes["a"].status == "done"
    assert run.nodes["b"].status == "pending"


def test_cancel_event_stops_before_running_anything(tmp_path):
    cancel = threading.Event()
    cancel.set()
    calls: list[str] = []
    run = workflow_dag.run_workflow(
        _spec(_node("a")), tmp_path, _cfg(),
        runner=lambda node, ctx: calls.append(node.id) or "ok",
        cancel_event=cancel)
    assert run.status == "cancelled"
    assert calls == []
    assert run.nodes["a"].status == "pending"


def test_retries_bounded_by_max_retries(tmp_path):
    calls: list[int] = []

    def always_fails(node, ctx):
        calls.append(1)
        return {"status": "failed", "error": "nope"}

    spec = _spec(_node("a", max_retries=2))
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(),
                                    runner=always_fails)
    assert run.status == "failed"
    assert run.nodes["a"].attempts == 3
    assert len(calls) == 3


def test_ready_nodes_run_in_parallel(tmp_path):
    barrier = threading.Barrier(2, timeout=5.0)
    lock = threading.Lock()
    active = 0
    max_active = 0

    def runner(node, ctx):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            current = active
        try:
            if current <= 2:
                barrier.wait(timeout=5.0)
            time.sleep(0.02)
        except threading.BrokenBarrierError:
            pass
        finally:
            with lock:
                active -= 1
        return {"status": "done", "summary": node.id}

    spec = _spec(_node("a"), _node("b"), _node("c"), max_parallel=2)
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(), runner=runner)
    assert run.status == "done"
    assert max_active == 2


def test_mutating_node_requires_the_d14_sandbox(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise sandbox.SandboxRefused("no sandbox")

    monkeypatch.setattr(sandbox, "enforce_unattended_gate", refuse)
    with pytest.raises(sandbox.SandboxRefused):
        workflow_dag.run_workflow(
            _spec(_node("edit")), tmp_path, _cfg(),
            runner=lambda node, ctx: "should not run")

    # A read-only persona node does not trip the unattended-mutation gate.
    run = workflow_dag.run_workflow(
        _spec(_node("plan", persona="planner")), tmp_path, _cfg(),
        runner=lambda node, ctx: {"status": "done", "summary": "planned"})
    assert run.status == "done"


# ------------------------------------------------------------- handoffs ------

def test_blackboard_handoff_is_published_and_subscribed(tmp_path):
    board = BlackboardStore()
    seen: list[tuple[dict, ...]] = []

    def runner(node, ctx):
        if node.id == "build":
            seen.append(ctx.handoffs)
            return {"status": "done", "summary": "built"}
        return {"status": "done", "summary": "plan ready"}

    spec = _spec(
        _node("plan", publish_topic="plan"),
        _node("build", depends_on=("plan",), subscribe_topics=("plan",)),
    )
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(), blackboard=board,
                                    runner=runner)
    assert run.status == "done"
    assert seen and seen[0]
    assert seen[0][0]["payload"]["summary"] == "plan ready"
    messages = board.query(str(tmp_path.resolve()), topic="plan")
    assert any(message.payload["node_id"] == "plan" for message in messages)


def test_blackboard_sync_node_publishes_its_summary(tmp_path):
    board = BlackboardStore()
    spec = _spec(_node("sync", kind="blackboard_sync",
                       publish_topic="status", prompt="publish me"))
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(), blackboard=board)
    assert run.status == "done"
    messages = board.query(str(tmp_path.resolve()), topic="status")
    assert messages[-1].payload["summary"] == "publish me"


# --------------------------------------------------------------- run ids ----

def test_run_ids_are_validated_before_path_resolution(tmp_path):
    for bad in ("../evil", "a/b", "a\\b", "with space", ""):
        with pytest.raises(workflow_dag.WorkflowSpecError):
            workflow_dag.load_workflow_run(tmp_path, bad)
    assert workflow_dag.load_workflow_run(tmp_path, "wf_missing") is None


def test_status_reports_the_newest_run(tmp_path):
    first = workflow_dag.run_workflow(_spec(_node("a")), tmp_path, _cfg(),
                                      runner=lambda node, ctx: "ok")
    time.sleep(0.01)
    second = workflow_dag.run_workflow(_spec(_node("b")), tmp_path, _cfg(),
                                       runner=lambda node, ctx: "ok")
    runs = workflow_dag.list_workflow_runs(tmp_path)
    assert {run.run_id for run in runs} == {first.run_id, second.run_id}
    assert workflow_dag.workflow_status(tmp_path).run_id == second.run_id


def test_default_runner_builds_goal_loop_result(tmp_path, monkeypatch):
    def fake_goal(root, cfg, client, index, spec, **kwargs):
        return SimpleGoalResult(met=True, stop_reason="goal_met",
                                total_cost_usd=0.2,
                                final_checkpoint_id="cp_1")

    monkeypatch.setattr("pedacito.goal_loop.run_goal_loop", fake_goal)
    node = _node("goal", kind="goal", prompt="tests pass",
                 verify_cmd="pytest -q")
    ctx = workflow_dag.WorkflowRunContext(
        root=tmp_path, cfg=_cfg(_workflow_client=object(),
                                _workflow_index=object()),
        spec=_spec(node), run=workflow_dag.WorkflowRun("wf_x", "demo"),
        node=node)
    result = workflow_dag._default_node_runner(node, ctx)
    assert result["status"] == "done"
    assert result["cost_usd"] == 0.2
    assert "goal_met" in result["summary"]


class SimpleGoalResult:
    def __init__(self, *, met, stop_reason, total_cost_usd,
                 final_checkpoint_id=""):
        self.met = met
        self.stop_reason = stop_reason
        self.total_cost_usd = total_cost_usd
        self.iterations = (1,)
        self.final_checkpoint_id = final_checkpoint_id


# ------------------------------------------------------------- default board --
def test_default_blackboard_when_none(tmp_path):
    """R2-02: `run_workflow` without a `blackboard` arg must instantiate a
    run-scoped board so publish/subscribe handoffs work out of the box."""
    seen: dict = {}

    def runner(node, ctx):
        seen["blackboard"] = ctx.blackboard
        if node.id == "build":
            seen["handoffs"] = ctx.handoffs
            return {"status": "done", "summary": "built"}
        return {"status": "done", "summary": "plan ready"}

    spec = _spec(
        _node("plan", publish_topic="plan"),
        _node("build", depends_on=("plan",), subscribe_topics=("plan",)),
    )
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg(), runner=runner)
    assert run.status == "done"
    assert seen["blackboard"] is not None
    assert seen["handoffs"] and seen["handoffs"][0]["payload"]["summary"] == "plan ready"


def test_blackboard_sync_node_uses_default_board(tmp_path):
    spec = _spec(_node("sync", kind="blackboard_sync",
                       publish_topic="status", prompt="publish me"))
    run = workflow_dag.run_workflow(spec, tmp_path, _cfg())
    assert run.status == "done"
    assert run.nodes["sync"].summary == "publish me"
    assert "unavailable" not in run.nodes["sync"].summary


# ------------------------------------------------------------ persona errors --
def test_validate_rejects_unknown_persona(tmp_path):
    """R2-06: a referenced persona that does not exist fails validation."""
    spec = _spec(_node("n1", persona="nonexistent_ghost"))
    errors = workflow_dag.validate_workflow_dag(spec, root=tmp_path)
    assert any("unknown persona" in error for error in errors)


def test_run_workflow_rejects_unknown_persona_upfront(tmp_path):
    """R2-06: a nonexistent persona fails `run_workflow` before any run state
    is persisted, so no zombie "running" file is left on disk."""
    spec = _spec(_node("n1", persona="nonexistent_ghost"))
    with pytest.raises(workflow_dag.WorkflowSpecError):
        workflow_dag.run_workflow(spec, tmp_path, _cfg())
    assert workflow_dag.list_workflow_runs(tmp_path) == []


def test_run_workflow_persona_error_marks_run_failed(tmp_path):
    """R2-06: a PersonaError raised during node execution is caught, marks the
    node and run failed, and is persisted (not a zombie "running" state)."""
    cfg = _cfg(default_persona="nonexistent_ghost")
    spec = _spec(_node("n1"))
    run = workflow_dag.run_workflow(spec, tmp_path, cfg)
    assert run.status == "failed"
    assert run.nodes["n1"].status == "failed"
    assert "persona" in run.nodes["n1"].error.lower()
    loaded = workflow_dag.load_workflow_run(tmp_path, run.run_id)
    assert loaded.status == "failed"
    assert loaded.nodes["n1"].status == "failed"


# --------------------------------------------------------------- CLI guards --
def test_cli_workflow_status_catches_invalid_run_id(tmp_path, capsys):
    """R2-01: `pdc workflow status` on an invalid run id prints a clean error
    and exits 2 instead of dumping a WorkflowSpecError traceback."""
    from types import SimpleNamespace

    from pedacito.cli import cmd_ops
    args = SimpleNamespace(root=str(tmp_path), workflow_action="status",
                           run_id="../../etc/passwd", json=False)
    assert cmd_ops._cmd_workflow(args) == 2
    err = capsys.readouterr().err
    assert "invalid run id" in err
    assert "Traceback" not in err


def test_dispatch_guards_config_error_on_workflow_run(tmp_path, capsys):
    """R2-05: an invalid `.pedacito.toml` key surfaces a clean config error
    (exit 2) for `workflow run`, not an unhandled traceback."""
    from pedacito import cli
    _write(tmp_path / ".pedacito" / "workflows" / "demo.toml",
           '[[nodes]]\nid = "n1"\nkind = "persona_task"\n')
    _write(tmp_path / ".pedacito.toml", '[policy]\npermission_mode = "ask"\n')
    code = cli.main(["workflow", "run", "demo", "--root", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 2
    assert "Config error" in err
    assert "unknown setting" in err
    assert "Traceback" not in err
