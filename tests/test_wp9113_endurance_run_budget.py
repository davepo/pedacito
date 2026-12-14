"""WP-9113: Endurance run wall-clock deadline separation (whole-run vs per-task).

Verifies that:
1. Unbounded multi-task Auto runs (``max_minutes=0`` with ``max_task_seconds``)
   refresh ``RunBudget.deadline_monotonic`` at the start of every task on the
   same ``RunBudget`` instance, so an expired deadline in an earlier task never
   poisons subprocess launches (``proc._run_deadline()`` / ``proc.run``) or
   ``LLMClient._run_deadline()`` in later tasks, while cumulative spend and
   strict-cost state survive across tasks.
2. Bounded multi-task Auto runs (``max_minutes > 0`` or a pre-bound whole-run
   ``RunBudget``) never extend the whole-run deadline, clamp each task to
   ``min(whole_run_deadline, now + max_task_seconds)``, and stop the loop
   cleanly once expired instead of launching a doomed task.
3. Single-task ``ensure_run_budget`` and ``resolve_wall_clock_deadline``
   contracts remain backward-compatible.
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import loop as loop_mod  # noqa: E402
from pedacito import proc as proc_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import LLMClient  # noqa: E402
from pedacito.loop.coordinator import RunCoordinator  # noqa: E402
from pedacito.loop.phases.prepare import (  # noqa: E402
    ensure_run_budget,
    refresh_task_run_budget,
    resolve_wall_clock_deadline,
)
from pedacito.session_ctx import (  # noqa: E402
    RunBudget,
    SessionContext,
    current_run_budget,
    set_run_budget,
    use_session,
)

_PRICES = {"input": 1.0, "output": 3.0}


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.auto_green_ratchet = False
    cfg.interface_lock = False
    cfg.auto_diagnostics = False
    cfg.use_memory = False
    cfg.checkpoints = False
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _ok_result(idx, rel: str = "a.py"):
    return loop_mod.TaskResult(
        [loop_mod.Result(True, rel, "applied")],
        "done",
        True,
        [rel],
        idx,
        ok=True,
        settled=True,
    )


# ------------------------------------------- backward-compatible single-task
def test_ensure_run_budget_marks_per_task_vs_whole_run_deadlines():
    cfg_per_task = _cfg(max_task_seconds=900)
    b_task = ensure_run_budget(cfg_per_task, max_minutes=0, now=1000.0)
    assert b_task.deadline_monotonic == 1900.0
    assert b_task.is_whole_run_deadline is False
    assert b_task.whole_run_deadline_monotonic is None
    # Re-calling ensure_run_budget reuses the already-bound budget.
    assert ensure_run_budget(cfg_per_task, max_minutes=0, now=5000.0) is b_task

    cfg_whole = _cfg(max_task_seconds=900)
    b_whole = ensure_run_budget(cfg_whole, max_minutes=60, now=1000.0)
    # Non-coordinator callers (e.g. scaffold.run_new) keep the full max_minutes
    # deadline without premature clamping to max_task_seconds.
    assert b_whole.deadline_monotonic == 4600.0
    assert b_whole.is_whole_run_deadline is True
    assert b_whole.whole_run_deadline_monotonic == 4600.0

    # resolve_wall_clock_deadline contract is unchanged.
    assert resolve_wall_clock_deadline(cfg_per_task, 0, now=1000.0) == (
        1900.0, 900.0)
    assert resolve_wall_clock_deadline(cfg_whole, 10, now=1000.0) == (
        1600.0, 600.0)


def test_ensure_run_budget_uncapped_when_both_zero():
    cfg = _cfg(max_task_seconds=0)
    budget = ensure_run_budget(cfg, max_minutes=0, now=1000.0)
    assert budget.deadline_monotonic is None
    assert budget.is_whole_run_deadline is False
    assert budget.whole_run_deadline_monotonic is None


def test_run_budget_snapshot_and_whole_run_tightening(monkeypatch):
    monkeypatch.setattr("pedacito.session_ctx.time.monotonic", lambda: 100.0)
    budget = RunBudget(
        deadline_monotonic=200.0,
        max_cost_usd=5.0,
        spent_usd=0.25,
        is_whole_run_deadline=True,
    )
    assert budget.whole_run_deadline_monotonic == 200.0
    # Never loosens an existing earlier whole-run deadline.
    assert budget.set_whole_run_deadline(500.0) == 200.0
    # Can tighten to an earlier whole-run deadline.
    assert budget.set_whole_run_deadline(150.0) == 150.0
    assert budget.deadline_monotonic == 150.0
    snap = budget.snapshot()
    assert snap["is_whole_run_deadline"] is True
    assert snap["whole_run_deadline_monotonic"] == 150.0
    assert snap["remaining_seconds"] == 50.0
    json.dumps(snap)


# ------------------------------------ endurance run (max_minutes=0) refresh
def test_coordinator_max_minutes_zero_refreshes_expired_deadline_and_preserves_cost(
    tmp_path, monkeypatch
):
    """Exact Step 5 endurance regression:

    Task 1 runs past ``max_task_seconds`` so its ``RunBudget.deadline_monotonic``
    expires before Task 2 begins. With ``max_minutes=0``, Task 2 must receive a
    refreshed deadline on the SAME ``RunBudget`` instance (preserving
    ``spent_usd``), visible to both ``proc._run_deadline()`` (so ``proc.run``
    and ``proc.clamp_timeout`` succeed) and ``LLMClient._run_deadline()``.
    """
    plan = tmp_path / "PLAN.md"
    loop_mod.write_plan(plan, "endurance", ["task one", "task two"])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg(max_task_seconds=900, strict_cost_budget=True, max_cost=10.0)
    client = LLMClient(cfg)

    clock = [1000.0]
    monkeypatch.setattr("pedacito.loop.coordinator.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.loop.phases.prepare.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.session_ctx.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.proc.time.monotonic", lambda: clock[0])

    observed: dict[str, dict] = {}
    budgets_seen: list[RunBudget] = []

    def fake_run_task(root, cfg_, client_, agent, idx_, task, apply=True,
                      review=False, answer_system=None, is_repair=False):
        rb = current_run_budget(cfg_)
        assert rb is not None
        budgets_seen.append(rb)
        proc_dl = proc_mod._run_deadline()
        llm_dl = client._run_deadline()
        clamped_t, refusal = proc_mod.clamp_timeout(
            30.0, proc_dl, now=clock[0])

        # Record billable cost on the shared RunBudget.
        tok = rb.reserve_call(1000, 100, _PRICES)
        title = task.splitlines()[0].strip()
        if title == "task one":
            rb.settle_call(tok, 0.35)
            observed["task one"] = {
                "deadline": rb.deadline_monotonic,
                "proc_dl": proc_dl,
                "llm_dl": llm_dl,
                "clamped": (clamped_t, refusal),
                "spent": rb.spent_usd,
            }
            # Simulate Task 1 hitting and slightly exceeding max_task_seconds.
            clock[0] += 905.0
            # Verify the deadline really IS expired at the end of Task 1.
            assert rb.remaining_seconds() == 0.0
            _, post_t1_refusal = proc_mod.clamp_timeout(
                30.0, proc_mod._run_deadline(), now=clock[0])
            assert "run deadline passed" in post_t1_refusal
        else:
            rb.settle_call(tok, 0.25)
            # Execute a real subprocess in Task 2 to prove proc.run succeeds.
            rc, out, stopped, _elapsed = proc_mod.run(
                [sys.executable, "-c", "print('task2-ok')"],
                cwd=tmp_path,
                timeout=15.0,
            )
            observed["task two"] = {
                "deadline": rb.deadline_monotonic,
                "proc_dl": proc_dl,
                "llm_dl": llm_dl,
                "clamped": (clamped_t, refusal),
                "spent": rb.spent_usd,
                "subproc": (rc, out.strip(), stopped),
            }
        return _ok_result(idx_)

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)

    ctx = SessionContext(root=tmp_path, cfg=cfg)
    with use_session(ctx):
        coord = RunCoordinator(
            tmp_path, cfg, client, idx, plan,
            apply=True, max_minutes=0, stop_on_fail=False, validate_plan=False,
        )
        code = coord.run()

    assert code == 0
    assert len(budgets_seen) == 2
    # Exact same RunBudget instance across tasks (cost/reservations preserved).
    assert budgets_seen[0] is budgets_seen[1]
    assert budgets_seen[0].is_whole_run_deadline is False

    # Task 1 started at t=1000 -> deadline 1900.
    assert observed["task one"]["deadline"] == 1900.0
    assert observed["task one"]["proc_dl"] == 1900.0
    assert observed["task one"]["llm_dl"] == 1900.0
    assert observed["task one"]["clamped"] == (30.0, "")

    # Task 2 started at t=1905 -> refreshed deadline 2805, cumulative spend $0.60.
    assert observed["task two"]["deadline"] == 2805.0
    assert observed["task two"]["proc_dl"] == 2805.0
    assert observed["task two"]["llm_dl"] == 2805.0
    assert observed["task two"]["clamped"] == (30.0, "")
    assert abs(observed["task two"]["spent"] - 0.60) < 1e-9
    assert observed["task two"]["subproc"] == (0, "task2-ok", "")


def test_coordinator_max_minutes_zero_with_zero_task_seconds_stays_uncapped(
    tmp_path, monkeypatch
):
    plan = tmp_path / "PLAN.md"
    loop_mod.write_plan(plan, "uncapped", ["t1", "t2"])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg(max_task_seconds=0)
    seen_deadlines: list[float | None] = []

    def fake_run_task(root, cfg_, client_, agent, idx_, task, **kw):
        seen_deadlines.append(proc_mod._run_deadline())
        return _ok_result(idx_)

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)
    ctx = SessionContext(root=tmp_path, cfg=cfg)
    with use_session(ctx):
        code = RunCoordinator(
            tmp_path, cfg, None, idx, plan,
            apply=True, max_minutes=0, validate_plan=False,
        ).run()
    assert code == 0
    assert seen_deadlines == [None, None]


# ------------------------------------ whole-run cap (max_minutes > 0)
def test_coordinator_max_minutes_stops_cleanly_when_whole_run_expires(
    tmp_path, monkeypatch, capsys
):
    """When ``max_minutes > 0`` expires during Task 1, Task 2 is never started."""
    plan = tmp_path / "PLAN.md"
    loop_mod.write_plan(plan, "bounded", ["first", "second"])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg(max_task_seconds=900)

    clock = [500.0]
    monkeypatch.setattr("pedacito.loop.coordinator.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.loop.phases.prepare.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.session_ctx.time.monotonic",
                        lambda: clock[0])

    ran: list[str] = []

    def fake_run_task(root, cfg_, client_, agent, idx_, task, **kw):
        ran.append(task)
        rb = current_run_budget(cfg_)
        assert rb is not None
        assert rb.is_whole_run_deadline is True
        assert rb.whole_run_deadline_monotonic == 560.0
        assert rb.deadline_monotonic == 560.0
        clock[0] = 565.0  # whole-run 1-minute cap elapsed during Task 1
        return _ok_result(idx_)

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)

    ctx = SessionContext(root=tmp_path, cfg=cfg)
    with use_session(ctx):
        coord = RunCoordinator(
            tmp_path, cfg, None, idx, plan,
            apply=True, max_minutes=1, validate_plan=False,
        )
        code = coord.run()

    assert code == 1
    assert ran == ["first"]
    assert coord.state.stop_reason == "max_minutes"
    err = capsys.readouterr().err
    assert "time limit reached (1 min)" in err
    text = plan.read_text(encoding="utf-8")
    assert "- [x] first" in text
    assert "- [ ] second" in text


def test_coordinator_max_minutes_clamps_each_task_and_stops_at_whole_cap(
    tmp_path, monkeypatch
):
    """With ``max_minutes=60`` (3600s) and ``max_task_seconds=900``:
    - Task 1 at t=0 gets deadline 900 (per-task cap < whole-run cap).
    - Task 2 at t=905 gets refreshed deadline 1805 (still < whole-run cap 3600).
    - Task 3 at t=3500 is clamped to whole-run cap 3600 (remaining 100s).
    - Task 4 at t=3605 never starts because the whole-run cap expired.
    """
    plan = tmp_path / "PLAN.md"
    loop_mod.write_plan(plan, "multi", ["t1", "t2", "t3", "t4"])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg(max_task_seconds=900)

    clock = [0.0]
    monkeypatch.setattr("pedacito.loop.coordinator.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.loop.phases.prepare.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.session_ctx.time.monotonic",
                        lambda: clock[0])

    deadlines: list[tuple[str, float | None]] = []

    def fake_run_task(root, cfg_, client_, agent, idx_, task, **kw):
        title = task.splitlines()[0].strip()
        deadlines.append((title, proc_mod._run_deadline()))
        if title == "t1":
            clock[0] = 905.0
        elif title == "t2":
            clock[0] = 3500.0
        elif title == "t3":
            clock[0] = 3605.0
        return _ok_result(idx_)

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)

    ctx = SessionContext(root=tmp_path, cfg=cfg)
    with use_session(ctx):
        coord = RunCoordinator(
            tmp_path, cfg, None, idx, plan,
            apply=True, max_minutes=60, validate_plan=False,
        )
        code = coord.run()

    assert code == 1
    assert deadlines == [
        ("t1", 900.0),
        ("t2", 1805.0),
        ("t3", 3600.0),
    ]
    assert coord.state.stop_reason == "max_minutes"
    text = plan.read_text(encoding="utf-8")
    assert "- [x] t3" in text
    assert "- [ ] t4" in text


def test_coordinator_honors_prebound_whole_run_budget_even_when_max_minutes_zero(
    tmp_path, monkeypatch, capsys
):
    """An outer whole-run RunBudget (e.g. scheduler/workflow) is never extended
    by ``RunCoordinator(..., max_minutes=0)`` and stops the loop cleanly."""
    plan = tmp_path / "PLAN.md"
    loop_mod.write_plan(plan, "outer-cap", ["t1", "t2"])
    idx = types.SimpleNamespace(root=tmp_path)
    cfg = _cfg(max_task_seconds=900)

    clock = [100.0]
    monkeypatch.setattr("pedacito.loop.coordinator.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.loop.phases.prepare.time.monotonic",
                        lambda: clock[0])
    monkeypatch.setattr("pedacito.session_ctx.time.monotonic",
                        lambda: clock[0])

    outer_budget = RunBudget(
        deadline_monotonic=160.0,
        is_whole_run_deadline=True,
    )
    ran: list[str] = []

    def fake_run_task(root, cfg_, client_, agent, idx_, task, **kw):
        ran.append(task)
        assert proc_mod._run_deadline() == 160.0
        clock[0] = 165.0
        return _ok_result(idx_)

    monkeypatch.setattr(loop_mod, "run_task", fake_run_task)

    ctx = SessionContext(root=tmp_path, cfg=cfg)
    with use_session(ctx):
        set_run_budget(outer_budget, cfg)
        coord = RunCoordinator(
            tmp_path, cfg, None, idx, plan,
            apply=True, max_minutes=0, validate_plan=False,
        )
        code = coord.run()

    assert code == 1
    assert ran == ["t1"]
    assert coord.state.stop_reason == "run_deadline"
    assert "run budget deadline expired" in capsys.readouterr().err


def test_refresh_task_run_budget_syncs_session_and_cfg():
    """If ``cfg._run_budget`` was bound before entering ``SessionContext``,
    ``refresh_task_run_budget`` binds it onto the active session too so
    ``proc._run_deadline()`` observes the refreshed deadline."""
    cfg = _cfg(max_task_seconds=300)
    rb = ensure_run_budget(cfg, max_minutes=0, now=100.0)
    assert rb.deadline_monotonic == 400.0

    ctx = SessionContext(cfg=cfg)
    with use_session(ctx):
        assert ctx.run_budget is None
        refreshed, expired = refresh_task_run_budget(
            cfg, max_minutes=0, now=500.0, started_at=100.0)
        assert expired is False
        assert refreshed is rb
        assert ctx.run_budget is rb
        assert proc_mod._run_deadline() == 800.0
        assert LLMClient(cfg)._run_deadline() == 800.0
