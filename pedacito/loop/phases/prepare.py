"""Workspace / context / budget / plan / checkpoint preparation phase (WP-8202a).

Owns the unified wall-clock budget binding, the rollback/restore helpers and
the task-checkpoint bookkeeping used before a task mutates anything.
"""

from __future__ import annotations

import time
from pathlib import Path

from ... import index as index_mod
from ... import workspace
from ..types import LoopServices


def ensure_run_budget(cfg, max_minutes: int = 0, *, now: float | None = None):
    """Establish the run's :class:`RunBudget` before any model work, if none is
    already bound.

    The monotonic deadline derives from ``max_minutes`` (the run's own
    wall-clock budget) and starts before any model load/lease, so leases,
    backoff, streaming, gates, tests, teardown and child launches are all
    clamped to the same deadline. ``now`` is the monotonic anchor for the
    deadline (defaults to ``time.monotonic()``); callers that already captured
    the run start pass it so the anchor is not re-read. A strict cost cap
    (``strict_cost_budget``) turns ``max_cost`` into a reservation-based cap;
    without it the run is uncapped and retains legacy estimate-only behavior.
    """
    from ... import session_ctx
    existing = session_ctx.current_run_budget(cfg)
    if existing is not None:
        return existing
    deadline, _seconds = resolve_wall_clock_deadline(
        cfg, max_minutes, now=now)
    is_whole_run = float(max_minutes or 0) > 0.0
    strict = bool(getattr(cfg, "strict_cost_budget", False))
    max_cost = float(getattr(cfg, "max_cost", 0) or 0)
    if not strict:
        max_cost = 0.0
    budget = session_ctx.RunBudget(
        deadline_monotonic=deadline,
        max_cost_usd=max_cost,
        grace_seconds=max(0.0, float(getattr(
            cfg, "budget_grace_seconds", 8.0) or 0.0)),
        is_whole_run_deadline=is_whole_run,
        whole_run_deadline_monotonic=deadline if is_whole_run else None,
    )
    # The grace value is intentionally not a declared Config field (no docs/
    # settings parity churn); profiles may still provide it.
    session_ctx.set_run_budget(budget, cfg)
    return budget


def refresh_task_run_budget(
    cfg,
    max_minutes: int = 0,
    *,
    now: float | None = None,
    started_at: float | None = None,
):
    """Advance or refresh the active :class:`RunBudget` at a task boundary.

    Returns ``(budget, expired)`` where ``expired`` is ``True`` iff a
    whole-run wall-clock deadline (from ``max_minutes > 0`` or a pre-bound
    whole-run ``RunBudget``) has already elapsed as of ``now``.

    - Whole-run cap (``max_minutes > 0`` or ``budget.is_whole_run_deadline``):
      never extends the whole-run deadline, reports ``expired=True`` once
      passed, and otherwise clamps the task's effective ``deadline_monotonic``
      to ``min(whole_run_deadline, now + max_task_seconds)`` when
      ``max_task_seconds > 0``.
    - Per-task cap only (``max_minutes <= 0`` and not a whole-run budget):
      refreshes ``budget.deadline_monotonic`` to ``now + max_task_seconds``
      (or ``None`` when ``max_task_seconds <= 0``) in place on the SAME
      ``RunBudget`` instance, preserving accumulated spend and reservations so
      later tasks in an unbounded multi-task Auto loop never inherit an expired
      deadline from an earlier task.
    """
    from ... import session_ctx

    anchor = time.monotonic() if now is None else float(now)
    budget = session_ctx.current_run_budget(cfg)
    if budget is None:
        budget = ensure_run_budget(
            cfg,
            max_minutes,
            now=anchor if started_at is None else float(started_at),
        )
    else:
        # Keep the bound SessionContext (if any) and cfg._run_budget pointing
        # at the exact same RunBudget instance so proc._run_deadline() and
        # LLMClient._run_deadline() always observe the refreshed deadline.
        session_ctx.set_run_budget(budget, cfg)

    if float(max_minutes or 0) > 0.0:
        run_anchor = anchor if started_at is None else float(started_at)
        whole_cap = run_anchor + float(max_minutes) * 60.0
        if hasattr(budget, "set_whole_run_deadline"):
            budget.set_whole_run_deadline(whole_cap)

    if hasattr(budget, "whole_run_expired") and budget.whole_run_expired(now=anchor):
        return budget, True

    task_seconds = max(0.0, float(getattr(cfg, "max_task_seconds", 0) or 0))
    if hasattr(budget, "refresh_task_deadline"):
        budget.refresh_task_deadline(task_seconds, now=anchor)
    return budget, False


def resolve_wall_clock_deadline(cfg, max_minutes: int = 0, *,
                                now: float | None = None
                                ) -> tuple[float | None, float]:
    """The ONE resolved wall-clock budget for this run.

    ``--max-minutes`` (whole run) wins when given; otherwise the task's
    ``max_task_seconds`` is the budget, so a caller can never end up with a
    deadline of None while a task deadline exists. Returns
    ``(monotonic_deadline_or_None, seconds)``.
    """
    anchor = time.monotonic() if now is None else float(now)
    seconds = float(max_minutes or 0) * 60.0
    if seconds <= 0:
        seconds = max(0.0, float(getattr(cfg, "max_task_seconds", 0) or 0))
    if seconds <= 0:
        return None, 0.0
    return anchor + seconds, seconds


def _restore_backups(root: Path, cfg, bdir, cur_idx=None):
    """Put every file a backup directory holds back to its pre-task bytes and
    remove the files it created; re-index what came back. Returns the index."""
    bpath = Path(bdir)
    if not bpath.is_dir():
        return cur_idx
    restored = workspace.restore(root, bpath)
    workspace.delete_created(root, bpath)
    if cur_idx is not None:
        try:
            cur_idx = index_mod.reindex_files(cur_idx, list(restored), cfg)
        except Exception:
            pass
    return cur_idx


def _rollback_attempt(root: Path, cfg, attempt_tr, idx=None):
    bdir = getattr(attempt_tr, "backup_dir", None) if attempt_tr else None
    cur_idx = idx if idx is not None else getattr(attempt_tr, "idx", None)
    if not bdir:
        return cur_idx
    return _svc._restore_backups(root, cfg, bdir, cur_idx)


def _bind_task_checkpoints(tr, pre_entry, post_entry) -> None:
    """Attach cp ids to a TaskResult so the CLI's SessionStore can mirror them
    (BUG-5107). Best-effort: a test double or an odd checkpoint shape must
    never fail the task."""
    try:
        if isinstance(pre_entry, dict) and pre_entry.get("id"):
            tr.pre_checkpoint_id = str(pre_entry["id"])
        if isinstance(post_entry, dict) and post_entry.get("id"):
            tr.checkpoint_id = str(post_entry["id"])
    except Exception:
        pass


__all__ = [
    "ensure_run_budget",
    "refresh_task_run_budget",
    "resolve_wall_clock_deadline",
    "_restore_backups",
    "_rollback_attempt",
    "_bind_task_checkpoints",
]


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("_restore_backups", _restore_backups)
