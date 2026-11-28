"""Regression coverage for the v0.4.2 dogfood loop fixes."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, loop, plan, tools
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.index import Index
from pedacito.llm import estimate_tokens


class _DoneClient:
    stream_truncated = False
    step_truncated = False

    def __init__(self):
        self.systems = []

    def chat_json(self, messages, schema, max_tokens=0, **kwargs):
        self.systems.append(messages[0]["content"])
        return {"action": "done", "reasoning": "enough context"}


def test_lean_prompt_keeps_root_instructions_within_budget(tmp_path):
    (tmp_path / "AGENTS.md").write_text(
        "Always preserve the established public API.", encoding="utf-8")
    cfg = Config()
    cfg.prompt_profile = "lean"
    cfg.log_sessions = False
    client = _DoneClient()
    Agent(Index(tmp_path, []), client, cfg).gather("inspect the project",
                                                    verbose=False)
    system = client.systems[0]
    assert "Always preserve the established public API." in system
    schema = tools.schema_for(cfg)
    assert estimate_tokens(system) + estimate_tokens(
        json.dumps(schema)) <= 1450
    assert "skill catalog" not in system.lower()


def test_short_compound_sentence_stays_one_plan_step():
    task = ("Update app.py to add a menu, and add scoring, and fix "
            "collisions, and update tests.")
    assert plan.requirement_titles(task) == []
    assert plan.make_plan(task, None, None, Config(), Path(".")) == (
        [task], "requirements")


def test_plan_does_not_replan_after_prior_edits_landed(tmp_path, monkeypatch):
    cfg = Config()
    cfg.log_sessions = False
    monkeypatch.setattr(plan, "make_plan",
                        lambda *args: (["first edit", "remaining task"],
                                       "requirements"))
    calls = []

    def fake_loop(root, cfg_, client, idx, plan_path, **kwargs):
        calls.append(plan_path)
        loop.mark_done(plan_path, "first edit")
        loop.mark_failed(plan_path, "remaining task")
        cfg_._plan_landed_edits = True
        return 1

    monkeypatch.setattr(loop, "run_loop", fake_loop)
    monkeypatch.setattr(plan, "replan",
                        lambda *args, **kwargs: pytest.fail("unexpected replan"))
    import pytest
    code = plan.run_planned(tmp_path, cfg, None, None, "goal", apply=True)
    assert code == 1
    assert len(calls) == 1


def test_policy_denial_is_terminal_and_safe_mode_fails_loop(tmp_path, monkeypatch,
                                                             capsys):
    plan_path = tmp_path / "PLAN.md"
    loop.write_plan(plan_path, "goal", ["edit protected file"])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = Config()
    cfg.safe_mode = True
    denied = types.SimpleNamespace(
        ok=False, file="a.py", message="denied by policy (write): blocked")
    calls = []

    def fake_run_task(*args, **kwargs):
        calls.append(1)
        return loop.TaskResult([denied], "attempted edit", False, [], idx)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    code = loop.run_loop(tmp_path, cfg, None, idx, plan_path, apply=True,
                         stop_on_fail=True)
    assert code == 1
    assert len(calls) == 1
    assert "SAFE MODE REFUSAL" in capsys.readouterr().err


def test_policy_denial_skips_model_escalation(monkeypatch):
    cfg = Config()
    idx = types.SimpleNamespace(root=Path("."), files=[])
    denied = types.SimpleNamespace(
        ok=False, file="a.py", message="denied by policy (write): blocked")
    task_result = loop.TaskResult([denied], "attempted edit", False, [], idx)
    calls = []

    def fake_once(*args, **kwargs):
        calls.append(1)
        return task_result

    def unexpected_escalation(*args, **kwargs):
        raise AssertionError("policy denials must not escalate")

    from pedacito import roles
    monkeypatch.setattr(loop, "_run_task_once", fake_once)
    monkeypatch.setattr(roles, "client_for", unexpected_escalation)
    assert loop._run_ladder(Path("."), cfg, object(), object(), idx,
                            "edit protected file") is task_result
    assert calls == [1]


def test_safe_mode_cli_refusal_requires_requested_apply():
    cfg = Config()
    cfg.safe_mode = True
    cfg._safe_mode_requested_apply = True
    tr = types.SimpleNamespace(results=[
        types.SimpleNamespace(message="denied by policy")
    ])
    assert cli._safe_mode_policy_refusal(cfg, tr)
    cfg._safe_mode_requested_apply = False
    assert not cli._safe_mode_policy_refusal(cfg, tr)


def test_read_rejects_inverted_and_negative_end_ranges(tmp_path):
    (tmp_path / "source.py").write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    index = types.SimpleNamespace(
        root=tmp_path,
        resolve_file=lambda name: name,
        in_file=lambda _rel: [],
    )
    cfg = Config()
    assert "invalid line range" in tools.tool_read(
        index, cfg, "source.py", 4, 2)
    assert "start must be <= end" in tools.tool_read(
        index, cfg, "source.py", 1, -1)
    # end=0 is the whole-file default sentinel and must return lines, not empty
    whole = tools.tool_read(index, cfg, "source.py", 1, 0)
    assert "source.py lines 1-4:" in whole and "1 | one" in whole


def test_read_keeps_zero_zero_whole_file_sentinel(tmp_path):
    (tmp_path / "source.py").write_text("one\ntwo\n", encoding="utf-8")
    index = types.SimpleNamespace(
        root=tmp_path,
        resolve_file=lambda name: name,
        in_file=lambda _rel: [],
    )
    result = tools.tool_read(index, Config(), "source.py", 0, 0)
    assert "source.py lines 1-2:" in result
    assert "1 | one" in result and "2 | two" in result


def test_run_command_schema_explains_length_and_single_argv_limit():
    schema = tools.build_gather_json_schema(
        ["run", "browser"], step_reasoning_first=False)
    description = schema["properties"]["command"][
        "description"]
    assert "<= 300 chars" in description
    assert "single argv command" in description
    assert "no shell pipes/&&" in description


def test_policy_denial_breaks_agent_reanchor_repair_loop(tmp_path):
    from pedacito import agent as agent_mod
    from pedacito.edits import Result

    cfg = Config()
    cfg.repair_rounds = 3
    idx = types.SimpleNamespace(root=tmp_path, files=[], units=[])
    ag = agent_mod.Agent.__new__(agent_mod.Agent)
    ag.cfg = cfg
    ag.cfg.post_edit_check = False
    ag.index = idx
    ag.client = types.SimpleNamespace(
        stream_truncated=False,
        chat=lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("re-anchor LLM call must not fire on policy denial")))
    ag._apply_counted = lambda *a, **kw: [
        Result(file="nope.py", ok=False,
               message="denied by policy (mode:plan): capability 'write' is refused")
    ]
    ag._baseline_findings = lambda *a, **kw: None
    ag._task_budget_exceeded = lambda *a, **kw: False
    emitted = []
    ag.events = types.SimpleNamespace(
        emit=lambda kind, **kw: emitted.append((kind, kw)))

    results, _reply = ag.apply(
        "--- FILE: nope.py\n<<<<<<< SEARCH\n=======\nx = 1\n>>>>>>> REPLACE\n",
        dry_run=False, repair_rounds=3, backup_dir=None,
    )
    assert len(results) == 1 and not results[0].ok
    assert any(k == "gate_error" and kw.get("gate") == "policy" for k, kw in emitted)
