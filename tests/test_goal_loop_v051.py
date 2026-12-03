"""WP-5103: continuous `/goal` loop (`pedacito/goal_loop.py`)."""
from __future__ import annotations

import dataclasses
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import goal_loop, sandbox  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.session_store import SessionStore  # noqa: E402


class _Tr:
    def __init__(self, ok=True, applied=True, changed=("a.py",), stats=None):
        self.ok = ok
        self.applied = applied
        self.changed = list(changed)
        self.stats = stats or {"cost": 0.0}


def _fake_run_task(task_result):
    def run_task(root, cfg, client, agent, idx, task, apply=True):
        return task_result
    return run_task


class _FakeAgent:
    def __init__(self, idx, client, cfg):
        pass


def _spec(**kw):
    return goal_loop.GoalSpec(condition="all tests pass", **kw)


def _run(root, spec, *, task_result=None, gate_green=True, gate_report="",
         gate_fingerprint="", monkeypatch=None, cancel_event=None, **kw):
    import pedacito.agent as agent_mod
    import pedacito.loop as loop_mod
    cfg = Config()
    client = object()
    idx = object()
    if monkeypatch is not None:
        monkeypatch.setattr(loop_mod, "run_task", _fake_run_task(
            task_result if task_result is not None else _Tr()))
        monkeypatch.setattr(agent_mod, "Agent", _FakeAgent)
        monkeypatch.setattr(goal_loop, "_run_deterministic_gates",
                            lambda r, c, i, s, ch: (gate_green, gate_report,
                                                    gate_fingerprint))
        monkeypatch.setattr(goal_loop, "_run_verifier",
                            lambda client, cond, timeout_s=5.0,
                            evidence="", max_tokens=256: (True, "ok"))
    return goal_loop.run_goal_loop(root, cfg, client, idx, spec,
                                   cancel_event=cancel_event, **kw)


# --------------------------------------------------------------------------- #
# dataclass contracts                                                        #
# --------------------------------------------------------------------------- #

def test_goal_spec_contract():
    assert dataclasses.is_dataclass(goal_loop.GoalSpec)
    s = goal_loop.GoalSpec("c", verify_cmd="pytest", max_iterations=3,
                           max_cost_usd=1.5, max_minutes=2.0,
                           use_scout_verifier=False, stop_on_stall=4)
    assert s.max_iterations == 3 and s.max_cost_usd == 1.5
    assert s.max_minutes == 2.0 and s.stop_on_stall == 4
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.condition = "x"  # type: ignore[misc]


def test_goal_iteration_and_result_contract():
    assert dataclasses.is_dataclass(goal_loop.GoalIteration)
    fields = {f.name for f in dataclasses.fields(goal_loop.GoalIteration)}
    assert fields == {"iteration", "task_ok", "deterministic_green",
                      "verifier_met", "verifier_reason", "changed_files",
                      "cost_usd", "elapsed_s", "failure_fingerprint",
                      "gate_report"}
    r = goal_loop.GoalResult(True, "goal_met")
    assert r.met is True and r.iterations == ()


# --------------------------------------------------------------------------- #
# loop behaviour                                                            #
# --------------------------------------------------------------------------- #

def test_loop_meets_goal_after_one_green_iteration(tmp_path, monkeypatch):
    result = _run(tmp_path, _spec(), monkeypatch=monkeypatch)
    assert result.met is True
    assert result.stop_reason == "goal_met"
    assert len(result.iterations) == 1
    assert result.iterations[0].deterministic_green is True


def test_loop_stops_at_max_iterations(tmp_path, monkeypatch):
    result = _run(tmp_path, _spec(max_iterations=3, stop_on_stall=99),
                  task_result=_Tr(ok=False),
                  gate_green=False, gate_report="tests failed",
                  gate_fingerprint="abc", monkeypatch=monkeypatch)
    assert result.met is False
    assert result.stop_reason == "max_iterations"
    assert len(result.iterations) == 3


def test_loop_stops_on_stall(tmp_path, monkeypatch):
    result = _run(tmp_path, _spec(max_iterations=10, stop_on_stall=2),
                  task_result=_Tr(ok=False), gate_green=False,
                  gate_report="same failure", gate_fingerprint="same",
                  monkeypatch=monkeypatch)
    assert result.met is False
    assert result.stop_reason == "stalled"
    assert len(result.iterations) <= 3


def test_loop_honours_cancel_event(tmp_path, monkeypatch):
    ev = threading.Event()
    ev.set()
    result = _run(tmp_path, _spec(), monkeypatch=monkeypatch, cancel_event=ev)
    assert result.stop_reason == "cancelled"
    assert result.met is False


def test_loop_honours_deadline(tmp_path, monkeypatch):
    result = _run(tmp_path, _spec(max_minutes=1e-9, max_cost_usd=0.0),
                  monkeypatch=monkeypatch)
    assert result.stop_reason == "deadline"
    assert result.met is False


def test_loop_records_iterations_in_session_store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    sess = store.create_session(title="goal", mode="goal")
    result = _run(tmp_path, _spec(), monkeypatch=monkeypatch,
                  session_store=store, session_id=sess.session_id)
    assert result.met is True
    lineage = store.lineage(sess.session_id)
    store.close()
    assert any(t.role == "summary" for t in lineage)


def test_loop_sandbox_gate_refuses_unattended_without_backend(tmp_path, monkeypatch):
    import pedacito.agent as agent_mod
    import pedacito.loop as loop_mod
    cfg = Config()
    cfg.permission_mode = "workspace-write"
    cfg.sandbox = False
    cfg.sandbox_strict = True
    spec = _spec()
    monkeypatch.setattr(loop_mod, "run_task", _fake_run_task(_Tr()))
    monkeypatch.setattr(agent_mod, "Agent", _FakeAgent)
    with pytest.raises(sandbox.SandboxRefused):
        goal_loop.run_goal_loop(tmp_path, cfg, object(), object(), spec)


# --------------------------------------------------------------------------- #
# deterministic gates (R2-03)                                                 #
# --------------------------------------------------------------------------- #

def test_deterministic_gates_green_when_impacted_tests_pass(tmp_path, monkeypatch):
    """R2-03: a passing `run_impacted` description must NOT be appended to the
    failure reasons -- otherwise green is permanently False whenever a test
    runner exists but `verify_cmd` is omitted."""
    import pedacito.diagnostics as diagnostics_mod
    import pedacito.testsel as testsel_mod

    monkeypatch.setattr(diagnostics_mod, "run_changed",
                        lambda root, cfg, changed: (True, ""))
    monkeypatch.setattr(
        testsel_mod, "run_impacted",
        lambda idx, cfg, changed: (
            True, "all good",
            "`pytest -q tests/test_x.py` -- impacted tests: "
            "tests/test_x.py (named after x.py)"))

    green, report, digest = goal_loop._run_deterministic_gates(
        tmp_path, Config(), object(), goal_loop.GoalSpec(condition="c"),
        ["a.py"])
    assert green is True
    assert report == ""


def test_deterministic_gates_red_reports_failing_impacted_tests(
        tmp_path, monkeypatch):
    import pedacito.diagnostics as diagnostics_mod
    import pedacito.testsel as testsel_mod

    monkeypatch.setattr(diagnostics_mod, "run_changed",
                        lambda root, cfg, changed: (True, ""))
    monkeypatch.setattr(
        testsel_mod, "run_impacted",
        lambda idx, cfg, changed: (
            False, "FAILED", "`pytest -q tests/test_x.py` -- impacted tests"))

    green, report, digest = goal_loop._run_deterministic_gates(
        tmp_path, Config(), object(), goal_loop.GoalSpec(condition="c"),
        ["a.py"])
    assert green is False
    assert "tests:" in report
    assert "FAILED" in report


# --------------------------------------------------------------------------- #
# verifier (R2-04)                                                            #
# --------------------------------------------------------------------------- #

def test_run_verifier_includes_evidence_and_raises_token_budget(tmp_path):
    """R2-04: the verifier prompt carries workspace evidence and the reply
    budget is raised (with thinking disabled) so reasoning models emit their
    YES/NO verdict instead of truncating mid-thought."""
    captured: dict = {}

    class _FakeClient:
        def chat(self, messages, **kwargs):
            captured["messages"] = messages
            captured["kwargs"] = kwargs
            return "YES: count() is present"

    met, reason = goal_loop._run_verifier(
        _FakeClient(), "add count() to Ledger",
        evidence="Changed files:\n  ledger.py\n\nDiff snippet:\n--- ledger.py")
    assert met is True
    user = captured["messages"][1]["content"]
    assert "ledger.py" in user
    assert captured["kwargs"].get("max_tokens", 0) >= 256
    assert captured["kwargs"].get("disable_thinking") is True


def test_run_verifier_no_client_is_not_met():
    met, reason = goal_loop._run_verifier(None, "c")
    assert met is None
    assert "no verifier" in reason
