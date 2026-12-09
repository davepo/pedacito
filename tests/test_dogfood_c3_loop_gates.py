"""Dogfood cycle 3 regressions: B6 (follow-up budget), B8 (test runner), B9
(missing lint binary).

Each test pins the deterministic harness half of a live report: the coverage
follow-up that started a doomed second generation, the wrong test runner that
produced an exit code about code it never ran, and the lint gate that failed
every work package because the script's binary was never installed.
"""
from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import diagnostics, index as index_mod, lang_gates, tools, verify
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.edits import Result
from pedacito.llm import BudgetExhausted
from pedacito.loop import answer as answer_mod


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.log_sessions = False
    cfg.log_events = False
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# ------------------------------------------------------------------ B6
def _coverage_agent(root: Path):
    (root / "addition.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / "other.py").write_text("x = 1\n", encoding="utf-8")
    cfg = _cfg(allow_write=True, backup=False)
    idx = index_mod.build([str(root)], cfg, root=root, summarise=False,
                          verbose=False)
    agent = Agent(idx, None, cfg)
    task = ("1. Append a comment line '# coverage probe' at the end of "
            "addition.py.\n"
            "2. Add the line '# other marker' at the end of other.py.")
    agent.requirements = verify.RequirementTracker(task)
    return agent, task


def test_coverage_followup_skipped_when_remaining_is_below_last_call(
        tmp_path, monkeypatch, capsys):
    """The observed failure: 240s of a 300s task already spent, last call
    took 240s, yet a second full generation was launched and lost the edit."""
    agent, task = _coverage_agent(tmp_path)
    calls: list[int] = []
    monkeypatch.setattr(
        agent, "apply_edit_intents",
        lambda *args, **kw: calls.append(1) or ([], "", []))
    agent.cfg.max_task_seconds = 300
    agent._task_t0 = time.time() - 260
    agent._task_clients = [
        types.SimpleNamespace(last_elapsed_s=240.0, stats={})]

    agent._coverage_pass(task, "", [], "done", [], verbose=False)

    assert calls == [], "a call that cannot finish must not be started"
    assert "coverage follow-up skipped" in capsys.readouterr().err


def test_coverage_followup_skipped_below_fifteen_percent_floor(
        tmp_path, monkeypatch):
    """Even when no call duration is known yet, less than 15% of the task
    budget left is not enough room for an optional generation."""
    agent, task = _coverage_agent(tmp_path)
    calls: list[int] = []
    monkeypatch.setattr(
        agent, "apply_edit_intents",
        lambda *args, **kw: calls.append(1) or ([], "", []))
    agent.cfg.max_task_seconds = 100
    agent._task_t0 = time.time() - 90
    agent._task_clients = [types.SimpleNamespace(last_elapsed_s=5.0,
                                                 stats={})]

    allowed, why = answer_mod._optional_followup_fits(
        agent, "coverage follow-up")
    agent._coverage_pass(task, "", [], "done", [], verbose=False)

    assert not allowed and "left of max_task_seconds" in why
    assert calls == []


def test_coverage_followup_still_runs_with_ample_budget(tmp_path,
                                                       monkeypatch):
    """The guard must not turn into a blanket no-op on healthy tasks."""
    agent, task = _coverage_agent(tmp_path)
    calls: list[int] = []

    def fake_apply(*_args, **_kw):
        calls.append(1)
        return [], "", []

    monkeypatch.setattr(agent, "apply_edit_intents", fake_apply)
    agent.cfg.max_task_seconds = 1000
    agent._task_t0 = time.time() - 100
    agent._task_clients = [types.SimpleNamespace(last_elapsed_s=30.0,
                                                 stats={})]

    agent._coverage_pass(task, "", [], "done", [], verbose=False)

    assert calls == [1]


def test_coverage_followup_budget_exhaustion_keeps_prior_edits(
        tmp_path, monkeypatch, capsys):
    """If the clamp still fires, return the main batch instead of letting the
    error bubble to the coordinator, which would undo the step."""
    agent, task = _coverage_agent(tmp_path)
    prior = [Result(True, "addition.py", "applied")]

    def boom(*_args, **_kw):
        raise BudgetExhausted(
            "budget_exhausted: the resolved time budget expired")

    monkeypatch.setattr(agent, "apply_edit_intents", boom)
    agent.cfg.max_task_seconds = 1000
    agent._task_t0 = time.time()
    agent._task_clients = [types.SimpleNamespace(last_elapsed_s=1.0,
                                                 stats={})]

    results, _reply, _findings = agent._coverage_pass(
        task, "", prior, "done", [], verbose=False)

    assert results is prior and results[0].ok
    assert "coverage follow-up stopped" in capsys.readouterr().err


# ------------------------------------------------------------------ B8
def _run_test(root: Path, target: str) -> str:
    cfg = _cfg(sandbox=False)
    cfg._root = str(root)
    idx = types.SimpleNamespace(root=root)
    return tools.dispatch(idx, cfg,
                          {"action": "run_test", "target": target})


def _node_project(root: Path) -> None:
    (root / "package.json").write_text(
        json.dumps({"scripts": {"test": "node --test"}}), encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "game.test.js").write_text(
        "// node test\n", encoding="utf-8")


def test_run_test_refuses_pytest_on_a_js_target_with_node_hint(tmp_path,
                                                               monkeypatch):
    _node_project(tmp_path)
    monkeypatch.setattr(
        tools.execution.proc, "run",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("the wrong runner must not execute")))

    out = _run_test(tmp_path, "pytest tests/game.test.js")

    assert out.startswith("ERROR: run_test refused")
    assert "JavaScript/TypeScript test file" in out
    assert "npm test" in out
    assert "pass just the file as `target`" in out


def test_run_test_refuses_node_on_a_python_target_with_pytest_hint(tmp_path,
                                                                  monkeypatch):
    _node_project(tmp_path)
    (tmp_path / "tests" / "test_game.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8")
    monkeypatch.setattr(
        tools.execution.proc, "run",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("the wrong runner must not execute")))

    out = _run_test(tmp_path, "node --test tests/test_game.py")

    assert out.startswith("ERROR: run_test refused")
    assert "Python test file" in out
    assert "npm test" in out


def test_run_test_refuses_python_target_in_a_node_only_project(tmp_path,
                                                              monkeypatch):
    _node_project(tmp_path)
    (tmp_path / "game.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        tools.execution.proc, "run",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("pytest must not run on a Node-only project")))

    out = _run_test(tmp_path, "game.py")

    assert out.startswith("ERROR: run_test target")
    assert "npm test" in out
    assert "no Python test files exist" in out


def test_run_test_plain_js_target_is_not_a_mismatch(tmp_path):
    _node_project(tmp_path)
    assert tools.execution._test_runner_mismatch(
        tmp_path, _cfg(), "tests/game.test.js") == ""
    assert tools.execution._test_runner_mismatch(
        tmp_path, _cfg(), "pytest tests/game.test.js").startswith("ERROR")


# ------------------------------------------------------------------ B9
def test_diagnostics_reports_missing_npm_lint_binary_as_unavailable(
        tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"lint": "eslint ."}}), encoding="utf-8")
    monkeypatch.setattr(
        diagnostics, "_which",
        lambda name, environment=None: "/usr/bin/npm" if name == "npm" else "")
    monkeypatch.setattr(
        diagnostics.proc, "run",
        lambda argv, **kw: (1, "sh: 1: eslint: not found\n", "", 0.2))

    ok, report = diagnostics.run(tmp_path, _cfg())

    assert ok is True
    assert "CHECK npm lint: UNAVAILABLE" in report
    assert "eslint not installed" in report
    assert "CHECK npm lint: FAIL" not in report


def test_diagnostics_keeps_a_real_npm_lint_failure(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"lint": "eslint ."}}), encoding="utf-8")
    monkeypatch.setattr(
        diagnostics, "_which",
        lambda name, environment=None: "/usr/bin/npm" if name == "npm" else "")
    monkeypatch.setattr(
        diagnostics.proc, "run",
        lambda argv, **kw: (1, "a.js:1:1: error no-unused-vars\n", "", 0.2))

    ok, report = diagnostics.run(tmp_path, _cfg())

    assert ok is False
    assert "CHECK npm lint: FAIL" in report
    assert "no-unused-vars" in report


def test_lang_gate_treats_missing_eslint_binary_as_unavailable(
        tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.js").write_text("const x = 1;\n",
                                             encoding="utf-8")
    monkeypatch.setattr(lang_gates, "_resolve_cmd",
                        lambda name, environment: ["npx", "--no-install",
                                                   "eslint"])
    monkeypatch.setattr(
        lang_gates, "_run_tool",
        lambda *a, **k: (1, "sh: 1: eslint: not found", "", 0.2))

    results = lang_gates.run_ts_gate(tmp_path, ["src/app.js"])

    eslint = next(r for r in results if r.tool == "eslint")
    assert eslint.status == "unavailable"
    assert "eslint" in eslint.raw_summary
