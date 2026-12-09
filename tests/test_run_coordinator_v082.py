"""WP-8202a: RunCoordinator phase-structure, import, and facade-compatibility
tests for the behaviour-preserving decomposition of ``pedacito.loop.
orchestrator``.

Nothing here exercises a live LLM: the checks are structural -- the five phase
modules exist, ``RunCoordinator`` coordinates them, and every symbol the rest
of the codebase (and the existing test-suite) imports from
``pedacito.loop.orchestrator`` still resolves to the same object the phase
modules define.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

PHASE_MODULES = (
    "pedacito.loop.phases",
    "pedacito.loop.phases.prepare",
    "pedacito.loop.phases.execute_step",
    "pedacito.loop.phases.verify",
    "pedacito.loop.phases.repair",
    "pedacito.loop.phases.finalize",
)


# --------------------------------------------------------------------------- #
# fresh-subprocess import (no cycles, no eager heavy imports)                 #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "module_name",
    (
        "pedacito.loop",
        "pedacito.loop.orchestrator",
        "pedacito.loop.coordinator",
        *PHASE_MODULES,
    ),
)
def test_fresh_subprocess_import_without_cycles(module_name: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        cwd=str(REPO_ROOT),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"Failed to import {module_name} in a fresh subprocess:\n"
        f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    )


# --------------------------------------------------------------------------- #
# RunCoordinator phase structure                                              #
# --------------------------------------------------------------------------- #
def test_run_coordinator_exposes_the_five_phases():
    from pedacito.loop.coordinator import RunCoordinator

    for method in ("prepare", "execute_step", "verify", "repair", "finalize",
                   "run"):
        assert callable(getattr(RunCoordinator, method)), method


def test_phase_state_is_the_state_container():
    from dataclasses import fields
    from pedacito.loop.coordinator import PhaseState

    names = {f.name for f in fields(PhaseState)}
    assert "phase" in names
    assert "done" in names and "failed" in names and "rolled_back" in names
    assert PhaseState().phase == "prepare"


def test_run_coordinator_run_delegates_to_run_loop(monkeypatch):
    from pedacito import loop as loop_mod
    from pedacito.loop.coordinator import RunCoordinator, run_loop

    sentinel = object()
    monkeypatch.setattr(RunCoordinator, "run", lambda self: sentinel)
    # The facade's run_loop is the coordinator's thin delegate, and it calls
    # RunCoordinator.run -- so patching the class method is honoured.
    assert loop_mod.run_loop is run_loop
    assert run_loop(Path("."), object(), object(), object(), Path("PLAN.md")) \
        is sentinel


def test_run_coordinator_prepare_binds_budget():
    from pedacito.config import Config
    from pedacito.loop.coordinator import RunCoordinator

    cfg = Config()
    coordinator = RunCoordinator(Path("."), cfg, object(), object(),
                                 Path("PLAN.md"), max_minutes=7)
    state = coordinator.prepare()
    assert state is coordinator.state
    assert state.budget_bound is True
    assert state.max_minutes == 7


# --------------------------------------------------------------------------- #
# facade compatibility: every re-exported symbol is the phase module's object #
# --------------------------------------------------------------------------- #
def test_orchestrator_reexports_phase_symbols_by_identity():
    from pedacito.loop import orchestrator
    from pedacito.loop import phases

    # execute_step phase owns the task runners.
    assert orchestrator.run_task is phases.execute_step.run_task
    assert orchestrator._run_task_once is phases.execute_step._run_task_once
    assert orchestrator._run_ladder is phases.execute_step._run_ladder
    assert orchestrator._run_interleaved_task is \
        phases.execute_step._run_interleaved_task
    assert orchestrator.run_investigation_task is \
        phases.execute_step.run_investigation_task
    assert orchestrator._policy_denied is phases.execute_step._policy_denied
    assert orchestrator._specialist_route is phases.execute_step._specialist_route

    # verify phase owns the verdict/evidence gates.
    assert orchestrator._evidence_failure is phases.verify._evidence_failure
    assert orchestrator._is_noop is phases.verify._is_noop
    assert orchestrator._verdict_of is phases.verify._verdict_of
    assert orchestrator._clip_report is phases.verify._clip_report
    assert orchestrator._environment_blocker_reason is \
        phases.verify._environment_blocker_reason

    # prepare phase owns budget/checkpoint helpers.
    assert orchestrator.ensure_run_budget is phases.prepare.ensure_run_budget
    assert orchestrator.resolve_wall_clock_deadline is \
        phases.prepare.resolve_wall_clock_deadline
    assert orchestrator._rollback_attempt is phases.prepare._rollback_attempt
    assert orchestrator._restore_backups is phases.prepare._restore_backups

    # repair phase owns the bounded-retry notes.
    assert orchestrator._MAX_TASK_RETRIES is phases.repair._MAX_TASK_RETRIES
    assert orchestrator._INCOMPLETE_RETRY_NOTE is \
        phases.repair._INCOMPLETE_RETRY_NOTE

    # finalize phase owns the accounting helpers.
    assert orchestrator._settled_for_plan is phases.finalize._settled_for_plan
    assert orchestrator._auto_finish_tally is phases.finalize._auto_finish_tally


def test_loop_package_still_exposes_the_public_surface():
    from pedacito import loop as loop_mod

    for sym in (
        "run_loop", "run_task", "_run_task_once", "_run_ladder",
        "_run_interleaved_task", "run_investigation_task",
        "install_modules", "ensure_run_budget", "resolve_wall_clock_deadline",
        "_evidence_failure", "_is_noop",
        "_environment_blocker_reason", "_report", "_review",
        "_recover_no_edit_reply",
    ):
        assert hasattr(loop_mod, sym), f"pedacito.loop missing {sym}"


def test_monkeypatch_on_loop_still_reaches_the_coordinator(tmp_path, monkeypatch):
    """A test that monkeypatches ``pedacito.loop.run_task`` must still be
    honoured by ``run_loop`` -- the coordinator resolves patched callables
    through ``_loop_attr``, which reads ``pedacito.loop``."""
    from pedacito import loop as loop_mod
    from pedacito.config import Config

    plan = tmp_path / "PLAN.md"
    loop_mod.write_plan(plan, "goal", ["only task"])
    idx = type("Idx", (), {"root": tmp_path})()

    calls = []

    def fake_run_task(root, cfg, client, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        calls.append(task)
        return loop_mod.TaskResult([], "No changes needed.", True, [], idx_)

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)
    code = loop_mod.run_loop(tmp_path, Config(), None, idx, plan, apply=True)
    assert code == 0
    assert calls == ["only task"]
    assert "- [x] only task" in plan.read_text(encoding="utf-8")


def test_settled_for_plan_and_finish_tally_are_usable():
    from pedacito.loop.orchestrator import _auto_finish_tally, _settled_for_plan

    tr = type("Tr", (), {
        "results": [type("R", (), {"ok": True, "file": "a.py"})()],
        "changed": ["a.py"],
    })()
    assert _settled_for_plan(tr, "PLAN.md") == (True, "")

    plan_only = type("Tr", (), {
        "results": [],
        "changed": ["PLAN.md"],
    })()
    ok, why = _settled_for_plan(plan_only, "PLAN.md")
    assert ok is False and "plan file" in why

    tally = _auto_finish_tally(8, 2, 0, 0, False)
    assert "8 task(s) done" in tally and "2 unverified" in tally
