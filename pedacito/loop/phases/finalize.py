"""Accounting & summary finalization phase (WP-8202a).

Owns the ``applied`` vs ``settled`` reconciliation and the finish tally for the
outer loop. The batched ``reindex_files`` work stays in the execute/loop path;
this phase supplies the pure accounting helpers the loop driver consumes.
"""

from __future__ import annotations

from ... import fileio


def _settled_for_plan(tr, plan_rel: str = "") -> tuple[bool, str]:
    """Whether a plan task's work justifies ticking it done (WP-8103).

    Refused when nothing landed -- ``edits_ok == 0``: no successful edit
    Result AND no gather-phase file mutation -- or when the ONLY modified file
    is the plan file itself (harness state, never product work). Returns
    ``(ok, reason)`` so a caller can report exactly why a task is not done."""
    ok_edits = [r for r in (getattr(tr, "results", None) or [])
                if getattr(r, "ok", False)]
    changed = list(getattr(tr, "changed", None) or [])
    plan_key = fileio.path_key(plan_rel) if plan_rel else ""
    non_plan = [f for f in changed if fileio.path_key(f) != plan_key]
    if changed and not non_plan:
        return False, f"the only modified file was the plan file ({plan_rel})"
    if not ok_edits and not non_plan:
        return False, "no successful edits or file changes landed (edits_ok == 0)"
    return True, ""


def _auto_finish_tally(done: int, unverified: int, failed: int,
                       rolled_back: int, strict_bad: bool) -> str:
    """The Complex/Auto finish tally (BUG-008). A run whose verification gate
    ended RED is NOT clean: WP-8104 marks those tasks UNVERIFIED ([?]) instead
    of ticking them done, and the unverified count is surfaced explicitly
    (``N done, M unverified (gate RED), 0 failed``) so a CI wrapper can
    distinguish a clean run from an unverified one at a glance."""
    return (f"[{done} task(s) done"
            + (f", {unverified} unverified (gate RED)" if unverified else "")
            + f", {failed} failed"
            + (f", {rolled_back} step(s) rolled back to the last green "
               f"checkpoint" if rolled_back else "")
            + (", --strict: task(s) left failed blocks or failing tests "
               "-- NOT a clean finish" if strict_bad else "")
            + "]")


__all__ = ["_settled_for_plan", "_auto_finish_tally"]
