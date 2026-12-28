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


def _critic_diff_for_result(root, tr) -> str:
    """Best-effort bounded diff of a finished TaskResult for the critic."""
    parts: list[str] = []
    for result in (getattr(tr, "results", None) or []):
        diff = str(getattr(result, "diff", "") or "")
        if diff.strip():
            parts.append(diff)
    if parts:
        return "\n".join(parts)
    try:
        import subprocess
        proc = subprocess.run(
            ["git", "diff", "--no-color", "HEAD"],
            cwd=str(root), shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20)
        if proc.returncode == 0:
            return proc.stdout or ""
    except Exception:
        pass
    return ""


def maybe_run_critic(cfg, root, tr, *, task: str = "",
                     client=None) -> dict | None:
    """Run the opt-in Independent Critic once on a non-trivial final result.

    Returns ``None`` (zero imports/events/overhead) when ``cfg.critic_pass``
    is off.  When on, one bounded read-only critic turn runs, the structured
    result is attached to ``tr.critic_result``, an event is emitted, and any
    gaps flag completion (``tr.ok = False``) without retrying the task.
    """
    if not bool(getattr(cfg, "critic_pass", False)):
        return None
    try:
        from ... import critic as critic_mod
    except Exception:
        return None
    diff = ""
    try:
        diff = _critic_diff_for_result(root, tr)
    except Exception:
        diff = ""
    changed = list(getattr(tr, "changed", None) or [])
    task_text = str(task or "")
    tests_ok = getattr(tr, "tests_ok", None)
    evidence: dict = {}
    if tests_ok is not None:
        evidence["passed"] = bool(tests_ok)
    if getattr(tr, "tests_infra", ""):
        evidence["infra"] = str(getattr(tr, "tests_infra", ""))
    try:
        result = critic_mod.run_critic(
            root=root, cfg=cfg, task=task_text,
            requirements=[task_text] if task_text.strip() else [],
            diff=diff, changed_files=changed,
            test_evidence=evidence or None,
            worker_client=client, client=None, skip_trivial=True,
        )
    except Exception as exc:
        result = {
            "verdict": "pass",
            "gaps": [],
            "cost_usd": 0.0,
            "tokens": 0,
            "accuracy_delta": 0.0,
            "cost_delta": 0.0,
            "findings": [],
            "read_only": True,
            "file_writes": 0,
            "reviewer_profile": "",
            "skipped": True,
            "reason": f"critic error: {type(exc).__name__}: {exc}",
        }
    try:
        setattr(tr, "critic_result", result)
    except Exception:
        pass
    gaps = list((result or {}).get("gaps") or [])
    if not (result or {}).get("skipped") and (
            str((result or {}).get("verdict", "pass")) == "fail" or gaps):
        try:
            tr.ok = False
            setattr(tr, "critic_gaps", gaps)
        except Exception:
            pass
    try:
        from ... import events as events_mod
        events_mod.get(root, cfg).emit(
            "critic_result",
            verdict=str((result or {}).get("verdict", "pass")),
            skipped=bool((result or {}).get("skipped")),
            gaps=len(gaps),
            cost_usd=(result or {}).get("cost_usd", 0.0),
            tokens=(result or {}).get("tokens", 0),
            read_only=True,
            file_writes=int((result or {}).get("file_writes", 0)),
            reviewer_profile=str((result or {}).get("reviewer_profile", "")),
            task=task_text[:200],
        )
    except Exception:
        pass
    return result


__all__ = ["_settled_for_plan", "_auto_finish_tally", "maybe_run_critic"]
