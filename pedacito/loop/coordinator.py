"""RunCoordinator and the phase state container (WP-8202a).

The outer loop's ``run_loop`` monolith was moved here and coordinated through
five explicit phase modules (``pedacito.loop.phases``): ``prepare``,
``execute_step``, ``verify``, ``repair`` and ``finalize``. ``pedacito.loop.
orchestrator`` remains the backwards-compatible facade that delegates
``run_loop`` to :class:`RunCoordinator`.
"""

from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import checkpoint_gc
from .. import diagnostics
from .. import events as events_mod
from .. import index as index_mod
from .. import ratchet as ratchet_mod
from .. import safety
from .. import workspace
from ..llm import (CancelledError, CircuitOpenError, LLMError,
                    SecretConfirmationRequired)

from .planner import (
    _REMEDIATION_TITLE,
    _is_investigation_task,
    _is_unchecked,
    _lint_plan_titles,
    _prune_notes,
    emit_plan_updated,
    insert_task_before,
    mark_done,
    mark_failed,
    mark_unverified,
    maybe_attach_delegation_plan,
    next_task,
    read_plan,
    read_plan_goal,
    reopen_failed,
)
from .repair import (
    _injected_lessons,
    _note_lesson_run,
    _record_repair_lesson,
    distill_repair_lesson,
)
from .gather import (
    detect_cycle_period,
    normalize_patch_fingerprint,
    normalize_test_outcome_fingerprint,
)
from .types import (
    _cancel_requested,
    _emit_run_cancelled,
    _fire,
    _snapshot_stats,
    _transport_outage,
    timeout_stop_message,
    timeout_reason_from_text,
    LoopServices,
    bind_agent_attempt,
    resume_task_lineage,
    task_context,
)
from .verify import (
    _capture_contract_baseline,
    _capture_frontend_baseline,
    _capture_lang_baseline,
    _capture_static_baseline,
    _failure_score,
    _frontend_enabled,
    _new_contract_errors,
    _new_frontend_errors,
    _new_static_errors,
    _verify_unlaunchable,
    missing_modules,
    pip_name,
    run_verify,
)
from .phases.prepare import ensure_run_budget, refresh_task_run_budget
from .phases.finalize import _auto_finish_tally, _settled_for_plan
from .phases.repair import (
    _EMPTY_REPORT_RETRY_NOTE,
    _INCOMPLETE_RETRY_NOTE,
    _MAX_TASK_RETRIES,
    _NOOP_EDIT_RETRY_NOTE,
    _NOOP_EDIT_RETRY_NOTE_MOVE,
    _NOOP_EVIDENCE_RETRY_NOTE,
    _CREATE_FILE_RETRY_NOTE,
)
from .phases.verify import (
    _PendingTestCheck,
    _build_procedural_retry_note,
    _clip_report,
    _conditional_repair_miss,
    _conditional_repair_satisfied,
    _declares_incomplete,
    _environment_blocker_reason,
    _evidence_failure,
    _evidence_hint,
    _evidence_miss_is_procedural,
    _is_conditional_repair_task,
    _is_noop,
    _is_noop_verify_item,
    _is_verification_task,
    _noop_verify_already_green,
    _task_requires_passing_tests,
    _used_live_evidence,
    install_modules,
)
from .phases.execute_step import (
    _policy_denied,
    _specialist_route,
    run_investigation_task,
    run_task,
)


_CONDITIONAL_REPAIR_RETRY_NOTE = (
    "### RETRY -- CONDITIONAL REPAIR NEEDS FRESH GREEN TEST EVIDENCE\n"
    "This task is a conditional repair ('fix any failures' / 'until all "
    "tests pass'). A no-op reply is only accepted when the current workspace "
    "has a fresh, successful, relevant `run_test` execution covering the "
    "project's tests. Previous prose or an earlier/failed/empty/unrelated "
    "test result is not evidence. Run the relevant tests with `run_test` "
    "now; if they pass, reply exactly `No changes: <reason>` citing that "
    "green run. If any fail, fix them with edit blocks and re-run the tests.")


# TUI-03: a plain task-mode run whose answer was pure prose ("I updated the
# header ...") with ZERO edit blocks applied used to fall straight through to
# "no changes". One bounded retry states the edit protocol before the loop
# gives up; the task is still free to declare `No changes: <reason>`.
_PROSE_ONLY_EDIT_RETRY_NOTE = (
    "### RETRY -- YOUR PREVIOUS REPLY DESCRIBED THE CHANGES IN PROSE\n"
    "Your previous reply described changes in prose without emitting an edit "
    "block, so nothing was written. Emit ONLY the SEARCH/REPLACE or create "
    "edit block(s) now: one block per file, with the file's current text "
    "quoted exactly in SEARCH (an empty SEARCH creates a new file). Do not "
    "re-explain the change -- just emit the blocks. If -- and only if -- this "
    "task genuinely needs no change, write exactly `No changes: <reason>` as "
    "your first line and emit no blocks.")

# The verbs that name a file-modifying ask (the same family the planner and
# mode check use, so a task routed here as an edit agrees with them).
_FILE_EDIT_INTENT_RE = re.compile(
    r"(?<!\w)(?:replace|create|rewrite|update|add|fix|implement)(?![\w-])",
    re.IGNORECASE)


def _prose_edit_intent(task: str) -> bool:
    """TUI-03: True when a zero-edit task clearly asked to modify a file.

    Requires an edit verb AND a concrete file target: a bare "fix the bug"
    with no file named keeps the old "no applied edits" verdict, while
    "replace the greeting in app.py" earns one spoken-protocol retry.
    """
    text = str(task or "")
    if not text or not _FILE_EDIT_INTENT_RE.search(text):
        return False
    try:
        from .. import verify as _verify_mod
        if _verify_mod.create_targets(text):
            return True
    except Exception:
        pass
    try:
        from .planner import _mode_file_mentions
        if _mode_file_mentions(text):
            return True
    except Exception:
        pass
    return False


@dataclass
class PhaseState:
    """The mutable state container carried across the five run phases.

    ``RunCoordinator`` advances ``phase`` through ``prepare`` ->
    ``execute_step`` -> ``verify`` -> ``repair`` -> ``finalize`` and records
    the run's accounting here so the finalize phase can render the tally.
    """

    phase: str = "prepare"
    root: Any = None
    plan_path: str = ""
    max_minutes: int = 0
    apply: bool = True
    budget_bound: bool = False
    attempted: int = 0
    done: int = 0
    failed: int = 0
    rolled_back: int = 0
    strict_bad: bool = False
    red_tasks: list = field(default_factory=list)
    partial_tasks: list = field(default_factory=list)
    stop_reason: str = ""


class RunCoordinator:
    """Coordinate ``prepare`` / ``execute_step`` / ``verify`` / ``repair`` /
    ``finalize`` for one outer-loop run, preserving the v0.8.1 invariants.

    The five phase modules own their slice of the logic; this class carries
    the :class:`PhaseState` between them and runs the loop to completion.
    """

    def __init__(self, root: Path, cfg, client, idx, plan_path: Path, *,
                 apply: bool = True, verify: str = "", repair_rounds: int = 2,
                 max_tasks: int = 0, max_minutes: int = 0,
                 stop_on_fail: bool = True,
                 answer_system: str | None = None, auto_install: bool = False,
                 goal: str = "", on_task: Callable | None = None,
                 strict: bool = False, verify_final: bool = False,
                 validate_plan: bool = True, pinned: list | None = None):
        self.root = root
        self.cfg = cfg
        self.client = client
        self.idx = idx
        self.plan_path = Path(plan_path)
        self.apply = apply
        self.verify = verify
        self.repair_rounds = repair_rounds
        self.max_tasks = max_tasks
        self.max_minutes = max_minutes
        self.stop_on_fail = stop_on_fail
        self.answer_system = answer_system
        self.auto_install = auto_install
        self.goal = goal
        self.on_task = on_task
        self.strict = strict
        self.verify_final = verify_final
        self.validate_plan = validate_plan
        self.pinned = pinned
        self.state = PhaseState(root=root, plan_path=str(self.plan_path),
                                max_minutes=max_minutes, apply=apply)

    def prepare(self) -> PhaseState:
        """Prepare phase: bind the unified run budget before any model work."""
        self.state.phase = "prepare"
        ensure_run_budget(self.cfg, self.max_minutes)
        self.state.budget_bound = True
        self.state.phase = "execute_step"
        return self.state

    def execute_step(self, task: str, agent, task_client, *,
                     is_repair: bool = False):
        """Execute one task through the gather/answer/tool phase."""
        self.state.phase = "execute_step"
        return run_task(self.root, self.cfg, task_client, agent, self.idx,
                        task, apply=self.apply, review=False,
                        answer_system=self.answer_system, is_repair=is_repair)

    def verify(self, task_result) -> Callable:
        """Verify phase: return the verdict-evaluation gate for a step."""
        self.state.phase = "verify"
        return _evidence_failure

    def repair(self) -> int:
        """Repair phase: expose the bounded retry ceiling."""
        self.state.phase = "repair"
        return _MAX_TASK_RETRIES

    def finalize(self, *, done: int = 0, unverified: int = 0, failed: int = 0,
                 rolled_back: int = 0, strict_bad: bool = False) -> str:
        """Finalize phase: render the finish tally from the run accounting."""
        self.state.phase = "finalize"
        return _auto_finish_tally(done, unverified, failed, rolled_back,
                                  strict_bad)

    def run(self) -> int:
        """Run the Ralph loop until the plan is empty (or a cap/stop is hit).

        Each iteration: read the plan, take the first unchecked task, run it in
        a fresh ``Agent`` (fresh context), optionally verify, then tick the
        task off and continue. Returns a process exit code (0 = no failed
        tasks). See ``pedacito.loop.orchestrator.run_loop`` for the full
        contract; this method is the behaviour-preserving implementation.
        """
        root = self.root
        cfg = self.cfg
        client = self.client
        idx = self.idx
        plan_path = self.plan_path
        apply = self.apply
        verify = self.verify
        repair_rounds = self.repair_rounds
        max_tasks = self.max_tasks
        max_minutes = self.max_minutes
        stop_on_fail = self.stop_on_fail
        answer_system = self.answer_system
        auto_install = self.auto_install
        goal = self.goal
        on_task = self.on_task
        strict = self.strict
        verify_final = self.verify_final
        validate_plan = self.validate_plan
        pinned = self.pinned

        # TUI-01/P3-01: a multi-file scaffold build (complex `new` / GUI
        # `/api/new`) hands the loop an `answer_system`; a single failed file
        # must not abort the whole build, so it keeps going past failures and
        # relies on the bounded final repair pass (and the non-zero exit when
        # tasks remain) instead of halting on task one.
        scaffold_build = bool(answer_system)
        if scaffold_build:
            stop_on_fail = False

        # WP-9103 3A-B3: snapshot the run-scoped state this method mutates
        # BEFORE any mutation or early return (including the `gate_code` return
        # below), so a cancelled or gate-blocked run never leaks `PLAN.md` into
        # `cfg.protected_paths` nor pops a pre-existing `cfg._pinned_refs`.
        _MISSING = object()
        saved_protected = cfg.__dict__.get("protected_paths", _MISSING)
        saved_pinned = cfg.__dict__.get("_pinned_refs", _MISSING)
        saved_task_sec = cfg.__dict__.get("max_task_seconds", _MISSING)
        saved_task_tok = cfg.__dict__.get("max_task_completion_tokens", _MISSING)
        saved_task_calls = cfg.__dict__.get("max_total_model_calls", _MISSING)
        saved_auto_delegation = cfg.__dict__.get("_auto_delegation", _MISSING)
        try:
            cfg._auto_delegation = bool(apply)
        except Exception:
            pass

        if getattr(cfg, "safe_mode", False):
            from .. import config as config_mod
            config_mod.apply_safe_mode(cfg)
            apply = False
            verify = ""
            auto_install = False

        try:
            if pinned is not None:
                cfg._pinned_refs = [str(p).lstrip("@").strip()
                                    for p in pinned if str(p).strip()]
            elif goal:
                # An Auto goal's @file/@symbol mentions apply to every generated
                # task, even when the planner shortens a task title and drops them.
                try:
                    from .. import select as select_mod
                    refs = [str(p).lstrip("@").strip()
                            for p in (getattr(cfg, "_pinned_refs", None) or ())
                            if str(p).strip()]
                    for pin in select_mod.parse_pinned_references(
                            goal, idx if idx is not None else root):
                        ref = pin.symbol_name if pin.kind == "symbol" else pin.path
                        if ref and ref not in refs:
                            refs.append(ref)
                    cfg._pinned_refs = refs
                except Exception:
                    pass

            # WP-4104C: validate the checklist at the actual execution boundary,
            # before any task can write. Warnings are logged only; a definite
            # plan error stops the run, and an unreadable/escaping plan is
            # invalid (exit 2).
            if validate_plan:
                try:
                    from .. import plan as plan_mod
                    # One bounded self-repair per run/plan: a fresh run resets
                    # the per-plan attempt marker; gate_plan itself enforces
                    # max 1 pass across repeated direct calls.
                    if cfg is not None and isinstance(
                            cfg.__dict__.get("_plan_repair_attempted_paths"),
                            set):
                        cfg.__dict__.pop("_plan_repair_attempted_paths", None)
                    gate_code = plan_mod.gate_plan(
                        root, Path(plan_path), idx, cfg=cfg, client=client)
                except Exception as exc:  # validation must not become a new failure
                    gate_code = None
                    try:
                        workspace.log_event(root, f"plan check skipped: "
                                                  f"{type(exc).__name__}", "WARN")
                    except Exception:
                        pass
                if gate_code is not None:
                    return gate_code

            return self._run_loop_body(
                root, cfg, client, idx, plan_path, apply, verify,
                repair_rounds, max_tasks, max_minutes, stop_on_fail,
                answer_system, auto_install, goal, on_task, strict,
                verify_final, validate_plan, pinned, scaffold_build)
        finally:
            # Restore `protected_paths` and `_pinned_refs` to their pre-run
            # value (or drop them when they were absent), then drop the
            # remaining run-scoped blackboard/baseline attributes, so a later
            # run (or a sibling surface sharing this config) never inherits a
            # leaked run state.
            if saved_protected is _MISSING:
                cfg.__dict__.pop("protected_paths", None)
            else:
                try:
                    cfg.protected_paths = saved_protected
                except Exception:
                    pass
            if saved_pinned is _MISSING:
                cfg.__dict__.pop("_pinned_refs", None)
            else:
                try:
                    cfg._pinned_refs = saved_pinned
                except Exception:
                    pass
            if saved_auto_delegation is _MISSING:
                cfg.__dict__.pop("_auto_delegation", None)
            else:
                try:
                    cfg._auto_delegation = saved_auto_delegation
                except Exception:
                    pass
            for _cap_name, _cap_val in (
                ("max_task_seconds", saved_task_sec),
                ("max_task_completion_tokens", saved_task_tok),
                ("max_total_model_calls", saved_task_calls),
            ):
                if _cap_val is _MISSING:
                    cfg.__dict__.pop(_cap_name, None)
                else:
                    try:
                        setattr(cfg, _cap_name, _cap_val)
                    except Exception:
                        pass
            for attr in ("_auto_step", "_static_baseline", "_contract_baseline",
                         "_frontend_baseline", "_lang_baseline",
                         "_plan_pending_files"):
                try:
                    cfg.__dict__.pop(attr, None)
                except Exception:
                    pass
            # Ticking a checklist item uses atomic_update_text, whose advisory
            # lock leaves a zero-byte PLAN.md.lock behind. Clean it once the
            # run is finished so it is not a stale workspace artifact.
            try:
                workspace.cleanup_empty_lock_file(Path(plan_path))
            except Exception:
                pass

    def _run_loop_body(
        self, root, cfg, client, idx, plan_path, apply, verify,
        repair_rounds, max_tasks, max_minutes, stop_on_fail,
        answer_system, auto_install, goal, on_task, strict,
        verify_final, validate_plan, pinned, scaffold_build,
    ) -> int:
        attempted = 0
        # max_tasks caps distinct plan-task executions, not bounded retries of
        # the same still-unchecked task (procedural re-runs / retry notes).
        # A retry is already bounded per task by _MAX_TASK_RETRIES; charging it
        # against the plan budget could strand the remaining plan after a
        # recovered retry (R05).
        budget_used = 0
        previous_task_key = None
        done = 0
        failed = 0
        strict_bad = False
        import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
        # TUI-01/P3-01: a bounded final repair pass re-attempts the tasks a
        # scaffold build left marked [!]. Capped by the configured repair
        # rounds (never more than one extra shot per failed task). A plain
        # keep-going run (stop_on_fail=False) keeps its existing
        # record-and-continue behaviour without a re-attempt.
        final_repairs_left = max(1, repair_rounds) if scaffold_build else 0
        # Tasks that ticked done with SOME of their blocks not applied: each is
        # reported at the moment it happens and in the finish line -- a partial
        # edit is by design, silence about it was the defect.
        partial_tasks: list[tuple[str, int, int]] = []
        red_tasks: list[str] = []   # WP-8104: marked [?] unverified (gate RED / tests not run)
        started_at = time.monotonic()
        # Resume an interrupted durable root lineage before TaskRunContext can
        # mint a fresh ownership id for this run (P09 interrupt -> resume).
        resume_title = ""
        try:
            _resume_next = next_task(read_plan(plan_path))
            if _resume_next is not None:
                resume_title = _resume_next[1]
        except Exception:
            resume_title = ""
        resume_task_lineage(root, cfg, resume_title)
        # Explicit multi-model delegation prompt in Auto: attach the
        # deterministic approved roster before any task runs so gather
        # dispatches task(role=..., profile=...) children instead of a
        # silent single-model serial loop.
        try:
            _deleg_prompt = goal
            if not _deleg_prompt:
                _deleg_prompt = read_plan_goal(plan_path)
            if _deleg_prompt:
                maybe_attach_delegation_plan(
                    _deleg_prompt, cfg, auto=bool(apply))
        except Exception:
            pass
        # Attach the run's explicit TaskRunContext (ARCH-23) before any model
        # work, so the legacy cfg._* blackboard and its isolated per-run home
        # agree for the whole run.
        task_context(cfg)
        # Establish the run's deadline + strict cost budget from the same anchor
        # the loop already uses, before any model load or lease, so gates, tests,
        # backoff and child launches are all clamped to it.
        run_budget = _svc.ensure_run_budget(cfg, max_minutes, now=started_at)
        # Reports/edit summaries carried into later task prompts so a fresh
        # context still benefits from earlier findings.
        context_notes: list[str] = []
        workspace.log_event(root, f"auto loop: plan={plan_path.name}"
                                  f" verify={verify or '(none)'}")
        _svc._lint_plan_titles(root, plan_path)

        def plan_changed(path: Path, reason: str = "updated") -> None:
            """A box just changed on disk: push it to the page immediately."""
            _svc.emit_plan_updated(path, root=Path(root), cfg=cfg, reason=reason)

        # The plan may have been generated just before the loop started; announce
        # the current checklist so the Plan panel fills before Task 1's first
        # lookup, not when the whole run ends.
        plan_changed(plan_path, "loop_start")
        ratchet_skip: list[str] = []      # loop state the green ratchet must undo
        # The plan file is harness state: only the loop ticks its boxes, so the
        # model may not write it through any tool or edit block.
        plan_rel = ""
        try:
            plan_rel = plan_path.resolve().relative_to(Path(root).resolve()).as_posix()
            if plan_rel not in cfg.protected_paths:
                cfg.protected_paths = tuple(cfg.protected_paths) + (plan_rel,)
            ratchet_skip.append(plan_rel)
        except (ValueError, OSError):
            pass

        remediated: dict[str, int] = {}     # verify title -> repair rounds used
        remediation_fps: dict[str, list[str]] = {}  # verify title -> failure fps
        # A check whose inserted repair applied NO edits was judged unfixable in
        # code (e.g. the repair would re-break behavior the goal froze). Track
        # each repair's outcome per check: False = no applied edits -> when the
        # check misses again, retire it as failed and CONTINUE with the plan.
        repair_outcome: dict[str, bool] = {}  # check title -> last repair edited?
        pending_check: list[str] = []     # check whose repair runs next (0 or 1)
        retried: dict[str, int] = {}      # task title -> corrective re-runs used
        retry_note: list[str] = []        # one-shot note for the next attempt
        retry_edit = None
        pending_tests: dict[str, _PendingTestCheck] = {}
        adaptive_on = bool(getattr(cfg, "adaptive_execution", False))
        clarified_tasks: set[str] = set()
        prev_agent_by_task: dict[str, Any] = {}
        task_budget_track: dict[str, dict] = {}
        _orig_task_caps = (
            hasattr(cfg, "max_task_seconds"),
            float(getattr(cfg, "max_task_seconds", 0) or 0),
            hasattr(cfg, "max_task_completion_tokens"),
            int(getattr(cfg, "max_task_completion_tokens", 0) or 0),
            hasattr(cfg, "max_total_model_calls"),
            int(getattr(cfg, "max_total_model_calls", 0) or 0),
        )

        def _advance_attempt() -> int:
            ctx = task_context(cfg)
            nxt_att = max(1, int(getattr(ctx, "attempt_id", 1) or 1) + 1)
            ctx.attempt_id = nxt_att
            try:
                cfg._attempt_id = nxt_att
            except Exception:
                pass
            return nxt_att

        def _can_publish_result(expected_attempt: int, result_obj=None) -> bool:
            if _svc._cancel_requested(cfg, client):
                return False
            ctx = task_context(cfg)
            cur = int(getattr(ctx, "attempt_id", 1) or 1)
            tr_att = getattr(result_obj, "_attempt_id", None) if result_obj is not None else None
            if tr_att is not None and int(tr_att) < cur:
                return False
            if cur < int(expected_attempt):
                return False
            return True

        def _restore_task_caps() -> None:
            has_s, orig_s, has_t, orig_t, has_c, orig_c = _orig_task_caps
            try:
                if has_s:
                    cfg.max_task_seconds = orig_s
                if has_t:
                    cfg.max_task_completion_tokens = orig_t
                if has_c:
                    cfg.max_total_model_calls = orig_c
            except Exception:
                pass

        def _record_and_apply_remaining_budget(task_key: str, step_client, tr_obj=None) -> str:
            if not adaptive_on:
                return ""
            has_s, orig_s, has_t, orig_t, has_c, orig_c = _orig_task_caps
            cid = id(step_client) if step_client is not None else 0
            state = task_budget_track.get(task_key)
            if state is None:
                state = {
                    "t0": time.monotonic(),
                    "tok": 0,
                    "calls": 0,
                    "snap": {cid: _snapshot_stats(step_client)} if step_client is not None else {},
                }
                task_budget_track[task_key] = state
                return ""
            snaps = state.setdefault("snap", {})
            if not isinstance(snaps, dict):
                snaps = {}
                state["snap"] = snaps
            now_snap = _snapshot_stats(step_client)
            if cid not in snaps and step_client is not None:
                snaps[cid] = now_snap
                prev_snap = now_snap
            else:
                prev_snap = snaps.get(cid) or {}
                if step_client is not None:
                    snaps[cid] = now_snap
            c_tok = max(0, int(now_snap.get("completion_tokens", 0) or 0)
                        - int(prev_snap.get("completion_tokens", 0) or 0))
            c_calls = max(0, int(now_snap.get("calls", 0) or 0)
                          - int(prev_snap.get("calls", 0) or 0))
            tr_stats = (getattr(tr_obj, "stats", None) or {}) if tr_obj is not None else {}
            t_tok = int(tr_stats.get("completion_tokens", 0) or 0)
            t_calls = int(tr_stats.get("calls", 0) or 0)
            state["tok"] += max(c_tok, t_tok)
            state["calls"] += max(c_calls, t_calls)
            spent_sec = max(0.0, time.monotonic() - float(state["t0"]))
            if has_s and orig_s > 0:
                rem_s = orig_s - spent_sec
                if rem_s <= 0:
                    return timeout_stop_message("max_task_seconds", orig_s)
                cfg.max_task_seconds = max(0.001, round(rem_s, 3))
            if has_t and orig_t > 0:
                rem_t = orig_t - int(state["tok"])
                if rem_t <= 0:
                    return f"{state['tok']} tokens >= max_task_completion_tokens={orig_t}"
                cfg.max_task_completion_tokens = int(rem_t)
            if has_c and orig_c > 0:
                rem_c = orig_c - int(state["calls"])
                if rem_c <= 0:
                    return f"{state['calls']} calls >= max_total_model_calls={orig_c}"
                cfg.max_total_model_calls = int(rem_c)
            return ""

        # Green ratchet (TECHNIQUES.md #20): every attempted step snapshots the
        # project first; a step that fails its check after all repair rounds is
        # undone to the last verified-green state. The plan file itself is loop
        # state and must never be rolled back.
        ratchet_on = apply and bool(getattr(cfg, "auto_green_ratchet", True))
        step_no = 0
        step_of: dict[int, int] = {}      # attempt -> ratchet step number
        rolled_back = 0

        def mark_green(attempt_key: int, task: str) -> int:
            """Step *attempt_key* verified green: keep its snapshot as the
            rollback target for everything after it. Returns the step number."""
            k = step_of.pop(attempt_key, None)
            if ratchet_on and k:
                try:
                    ratchet_mod.green(root, k)
                    events_mod.get(root, cfg).emit("green_checkpoint", step=k,
                                                   task=task[:200])
                except Exception:
                    pass
            return k or 0

        def undo_step(attempt_key: int, task: str, why: str,
                      result) -> None:
            """Roll a failed step back to the last verified-green state: restore
            the files it modified, delete the files it created, re-index what
            survived, and leave a context note so later tasks know the code they
            are building on was NOT changed by this step. A step that changed
            nothing (the worker never reached an edit) leaves an empty rollback:
            quiet, not counted, nothing was undone."""
            nonlocal rolled_back, idx
            k = step_of.pop(attempt_key, None)
            if not (ratchet_on and k):
                return
            # WP-8104: preserve the failed step's candidate edits OUTSIDE the
            # ratchet before rolling back, so the rejected content stays
            # inspectable under .pedacito/failed_candidates/.
            try:
                from .. import verify as verify_mod
                saved = verify_mod.save_failed_candidates(
                    root, getattr(result, "results", None),
                    label="failed-step", reason=why)
                if saved is not None:
                    print(f"  [failed candidate edits saved to "
                          f"{saved.relative_to(Path(root)).as_posix()} "
                          "(outside the ratchet)]", file=sys.stderr)
            except Exception:
                pass
            try:
                info = ratchet_mod.rollback(root, k)
            except Exception as e:
                workspace.log_event(root, f"green ratchet rollback failed: {e}",
                                    "ERROR")
                return
            if result is not None:
                try:
                    result.rollback_info = info
                except Exception:
                    pass
            if info.get("error"):
                workspace.log_event(root, f"green ratchet: {info['error']}",
                                    "WARN")
            touched = list(info["restored"]) + list(info["deleted"])
            if not touched and not info["skipped"]:
                return                    # the step never touched a file
            # WP-8102: batched reindex, single save.
            rels = [rel for rel in touched
                    if not (rel in info["deleted"] and not (root / rel).exists())]
            try:
                idx = index_mod.reindex_files(idx, rels, cfg)
            except Exception:
                pass
            rolled_back += 1
            if result is not None:
                try:
                    result.rolled_back = True
                except Exception:
                    pass
            ag_prev = prev_agent_by_task.get(task)
            if ag_prev is not None and hasattr(ag_prev, "invalidate_all"):
                ag_prev.invalidate_all(reason="rollback")
            events_mod.get(root, cfg).emit(
                "green_ratchet", step=k, task=task[:200],
                restored=info["restored"], deleted=info["deleted"],
                skipped=info["skipped"], reason=why[:200])
            workspace.log_event(
                root, f"green ratchet: step {k} rolled back to the last "
                      f"verified-green state ({len(info['restored'])} restored, "
                      f"{len(info['deleted'])} deleted): {why[:160]}", "WARN")
            print(f"  [green ratchet: the step failed after all repair rounds; "
                  f"rolled back {len(info['restored'])} modified and deleted "
                  f"{len(info['deleted'])} created file(s) -- the workspace is "
                  f"back at the last verified-green checkpoint]", file=sys.stderr)
            context_notes.append(
                f"### ROLLED BACK: {task}\nThis step's changes were undone "
                f"(restored: {', '.join(info['restored'][:12]) or 'nothing'}; "
                f"deleted: {', '.join(info['deleted'][:12]) or 'nothing'}). The "
                "workspace is at the last verified-green state -- re-read files "
                "before building on them.")
            _svc._prune_notes(context_notes)
            # BUG-003 (v0.5.2 dogfood): a rollback can restore a test file to its
            # one-line skeleton stub (or delete the only test file). pytest then
            # collects 0 tests and exits 5 -- name the file(s) so "no tests ran"
            # is never a silent green.
            stub_tests = ratchet_mod.empty_test_files(root, info["restored"])
            gone_tests = [rel for rel in info["deleted"]
                          if ratchet_mod.is_test_file(rel)]
            for rel in stub_tests:
                msg = (f"green ratchet: {rel} was rolled back and now contains "
                       "no executable tests (0 `def test_` / `class Test`); "
                       "pytest will collect 0 tests (exit 5)")
                print(f"  [warning] {msg}", file=sys.stderr)
                workspace.log_event(root, msg, "WARN")
            for rel in gone_tests:
                msg = (f"green ratchet: {rel} was removed by the rollback; no "
                       "executable tests remain in it")
                print(f"  [warning] {msg}", file=sys.stderr)
                workspace.log_event(root, msg, "WARN")
            if stub_tests or gone_tests:
                context_notes.append(
                    "### TESTS GONE: "
                    + ", ".join((stub_tests + gone_tests)[:12])
                    + "\nThe rollback left these test file(s) with no executable "
                    "tests. `pytest` collects 0 tests (exit 5) -- that is NOT a "
                    "green verification; rewrite the tests before relying on it.")
                _svc._prune_notes(context_notes)

        def offer_remediation(task: str, tr, miss: str) -> bool:
            """Record a failed verification's report as a context note and insert
            a repair task BEFORE the still-unchecked check, so the loop self-heals
            and the check retries afterwards. Bounded per check by repair_rounds.
            Returns True when a repair was inserted (caller must then continue
            instead of failing the task)."""
            if (tr.reply or "").startswith("No prose report was produced"):
                return False        # empty answer phase: no diagnosis to act on
            used = remediated.get(task, 0)
            max_decomp = (
                min(repair_rounds, max(1, int(getattr(cfg, "max_decomposition_depth", repair_rounds) or repair_rounds)))
                if adaptive_on else repair_rounds
            )
            if used >= max_decomp:
                return False
            if adaptive_on:
                fail_fp = normalize_test_outcome_fingerprint(
                    f"{miss}\n{tr.reply or ''}", tests_ok=False)
                fps = remediation_fps.setdefault(task, [])
                if fps and fps[-1] == fail_fp:
                    return False
                fps.append(fail_fp)
            remediated[task] = used + 1
            context_notes.append(
                f"### FAILED LIVE TEST: {task}\n"
                f"The check did not pass: {miss}.\n"
                f"Its report follows -- treat it as the diagnosis, and re-read "
                f"the current files before acting on any line numbers in it. "
                f"The report's suggested fix is only a hypothesis: if it would "
                f"change behavior the goal freezes (timing, movement, rules), "
                f"do NOT apply it -- explain the conflict in your reply "
                f"instead:\n{_svc._clip_report(tr.reply)}")
            _svc._prune_notes(context_notes)     # run anchor + latest two
            _svc.insert_task_before(plan_path, task, _REMEDIATION_TITLE,
                               notify=plan_changed)
            pending_check[:] = [task]       # the repair's outcome belongs to THIS check
            print(f"  [verification task failed: {miss} -- inserted a repair "
                  f"task ahead of it; the check retries after "
                  f"({repair_rounds - used - 1} repair round(s) left)]",
                  file=sys.stderr)
            workspace.log_event(root, f"verification failed ({miss}); "
                                      f"remediation task inserted", "WARN")
            return True

        def procedural_rerun(task: str, tr, miss: str) -> str:
            """Handle an evidence gap that is about HOW the check ran -- nobody
            drove the app, or somebody ran it and never looked at it -- rather
            than about what the product did: re-run the check once with the
            missing tool spelled out, then retire it as unverified (never a
            repair round; there is no measured defect to repair).

            Returns "rerun" when the caller must `continue` and let the loop pick
            the same, still-unchecked task up again, "retire" when the caller must
            count and mark the failure, and "" when the miss is NOT procedural
            and the normal remediation/failure path applies."""
            blocker = _svc._environment_blocker_reason(task, tr, cfg)
            if blocker:
                events_mod.get(root, cfg).emit(
                    "verification_retired",
                    reason=safety.redact("environment_blocker")[:120],
                    detail=safety.redact(blocker)[:120],
                    task=safety.redact(task)[:120])
                print("  [verification check blocked by the environment: "
                      f"{blocker} -- retiring as unverified and continuing]",
                      file=sys.stderr)
                workspace.log_event(
                    root, f"verification check retired (environment blocker): "
                          f"{blocker}", "WARN")
                return "retire"
            if not _svc._evidence_miss_is_procedural(task, tr):
                return ""
            drove = _svc._used_live_evidence(tr.steps)
            gap = ("it ran the app but never observed it" if drove
                   else "it never drove the app")
            tries = retried.get(task, 0)
            if tries < _MAX_TASK_RETRIES:
                retried[task] = tries + 1
                retry_note[:] = [_svc._build_procedural_retry_note(drove, cfg)]
                print(f"  [verification task failed: {miss} -- but {gap}, so the "
                      f"failure describes the check run, not the product; "
                      f"re-running it once]", file=sys.stderr)
                workspace.log_event(
                    root, f"verification ended without live evidence ({gap}); "
                          f"re-running once, no remediation", "WARN")
                return "rerun"
            print(f"  [verification could not be executed: two attempts ended "
                  f"with {gap} -- retiring the check as unverified (not a product "
                  f"failure) and continuing]", file=sys.stderr)
            workspace.log_event(root, f"verification check retired: two attempts "
                                      f"ended with {gap}", "ERROR")
            return "retire"

        use_diag = (not verify) and bool(getattr(cfg, "auto_diagnostics", False))
        check_label = (f"$ {verify}" if verify else
                       "project diagnostics" if use_diag
                       else "interface contracts")
        spec_mod = None
        if getattr(cfg, "interface_lock", True):
            # Contract-first interface locking: every task sees the project's
            # exact public signatures, and a deterministic cross-file gate runs
            # after every task even with no --verify command configured.
            from .. import spec as spec_mod

        def _open_task_count() -> int:
            return sum(1 for ln in _svc.read_plan(plan_path) if _is_unchecked(ln))

        final_state = {"ran": False}     # did the real shell check ever run?
        if verify and verify_final:
            print(f"  [final-only verification: `{verify}` runs once, after the "
                  f"last unchecked task; the syntax/static/frontend/contract "
                  f"gates still run every step]", file=sys.stderr)
            workspace.log_event(
                root, "final-only verification: the shell check is deferred to "
                      "the last unchecked task (a whole-goal check is expected "
                      "to fail mid-plan; do not roll back valid partial fixes "
                      "for it)", "INFO")

        def _refresh_step_budget() -> bool:
            """Refresh per-step child-launch deadline; returns True expired.

            A long task/repair step can consume its per-task wall clock right
            before verification or the next repair round. Refresh from the
            current max_task_seconds for each step so a trivial verification
            command does not fail with "run deadline passed before the child
            launched"; a whole-run max_minutes budget is never extended.
            """
            nonlocal run_budget
            try:
                run_budget, expired = _svc.refresh_task_run_budget(
                    cfg, max_minutes, started_at=started_at)
                return bool(expired)
            except Exception:
                return False

        def run_check(changed):
            if verify:
                if verify_final and _open_task_count() > 1:
                    # More unchecked tasks follow this one: the whole-goal check
                    # is not due yet. Return as passed; the cheap gates inside
                    # _gated_check still vetoed this step before we got here.
                    return True, ""
                _refresh_step_budget()
                # cfg rides along so the check gets the configured environment
                # (env_passthrough / scrub_env) and run_verify records the outcome
                # in project memory exactly once.
                ok, out = _svc.run_verify(root, verify, cfg=cfg)
                final_state["ran"] = True
                if verify_final:
                    # Tell `auto`'s post-run pass that the whole-goal check has
                    # already run, so it does not run the same command a second
                    # time after the loop.
                    cfg._verify_final_ran = True
                    cfg._verify_final_ok = ok
                return ok, out
            if use_diag:
                _refresh_step_budget()
                return diagnostics.run_changed(root, cfg, changed)
            return True, ""

        def notify(task: str) -> None:
            if on_task is not None:
                try:
                    on_task(task)
                except Exception:
                    pass

        while True:
            if _svc._cancel_requested(cfg, client):
                print(f"\n[stopped by user; {plan_path.name} keeps its "
                      f"remaining unchecked tasks]", file=sys.stderr)
                workspace.log_event(root, "auto stopped by user", "WARN")
                _svc._emit_run_cancelled(root, cfg, "loop", plan=str(plan_path))
                break
            lines = _svc.read_plan(plan_path)
            nxt = _svc.next_task(lines)
            if pending_tests:
                # Leave pending boxes unchecked on disk (also on interruption).
                # Run the remaining plan first, then recheck without another
                # worker call or a second charge against --max-tasks.
                ready = ["" if (m := _is_unchecked(line)) and
                         m.group(3).strip() in pending_tests else line
                         for line in lines]
                nxt = _svc.next_task(ready) or nxt
            if nxt is None:
                # TUI-01/P3-01: a scaffold build that still has failed tasks
                # gets a bounded final repair pass -- reopen the [!] boxes and
                # re-attempt them once, instead of leaving the build half-done.
                if (final_repairs_left > 0 and failed and max_tasks == 0
                        and not _svc._cancel_requested(cfg, client)
                        and not (run_budget is not None
                                 and getattr(run_budget,
                                             "is_whole_run_deadline", False)
                                 and run_budget.whole_run_expired())):
                    final_repairs_left -= 1
                    reopened = _svc.reopen_failed(
                        plan_path, notify=plan_changed)
                    if reopened:
                        print(f"\n[final repair pass: re-attempting "
                              f"{reopened} failed task(s)]", file=sys.stderr)
                        workspace.log_event(
                            root, f"final repair pass: reopening {reopened} "
                                  "failed task(s) for one more attempt", "WARN")
                        failed = 0
                        continue
                if failed:
                    # Nothing unchecked is left, but the plan is NOT finished in
                    # the sense a reader assumes: --keep-going ran past failures,
                    # and those tasks sit marked [!]. Saying "all tasks complete"
                    # here reads as a clean finish in the log and the terminal.
                    print(f"\nPlan exhausted: no unchecked tasks remain, but "
                          f"{failed} task(s) FAILED and are marked [!] in "
                          f"{plan_path.name} -- this is not a clean finish.",
                          file=sys.stderr)
                    workspace.log_event(
                        root, f"plan exhausted with {failed} failed task(s); "
                              f"not a clean finish", "ERROR")
                elif strict_bad:
                    # BUG-313: every box is terminal, but --strict rejected at
                    # least one task's edits/tests. "All tasks complete." read
                    # as a clean finish while the exit code said 1.
                    print("\nAll tasks are attempted, but the run is NOT clean "
                          "under --strict: at least one task left failed edit "
                          "blocks or failing tests (exit 1).", file=sys.stderr)
                    workspace.log_event(
                        root, "all tasks ticked but --strict flagged unclean "
                              "task(s); not a clean finish", "ERROR")
                elif red_tasks:
                    # WP-8104: every box is terminal, but [?] tasks still owe
                    # verification -- "All tasks complete" would be false.
                    print(f"\nAll tasks attempted, but {len(red_tasks)} are "
                          f"marked UNVERIFIED ([?]) in {plan_path.name} -- this "
                          "is not a clean finish.", file=sys.stderr)
                    workspace.log_event(
                        root, f"plan exhausted with {len(red_tasks)} unverified "
                              "task(s); not a clean finish", "WARN")
                else:
                    print("\nAll tasks complete.", file=sys.stderr)
                    workspace.log_event(root, "all tasks complete")
                break
            task_now = time.monotonic()
            run_budget, budget_expired = _svc.refresh_task_run_budget(
                cfg, max_minutes, now=task_now, started_at=started_at)
            if budget_expired:
                reason_code = "max_minutes" if max_minutes else "run_deadline"
                self.state.stop_reason = reason_code
                try:
                    events_mod.get(root, cfg).emit(
                        "budget_stop", reason_code=reason_code)
                except Exception:
                    pass
                if max_minutes:
                    print(f"\n[stopping: time limit reached "
                          f"({max_minutes} min); remaining tasks are still "
                          f"unchecked in {plan_path.name}]", file=sys.stderr)
                    workspace.log_event(
                        root, f"auto stopped: {max_minutes}-minute limit reached",
                        "WARN")
                else:
                    print(f"\n[stopping: run budget deadline expired; "
                          f"remaining tasks are still unchecked in "
                          f"{plan_path.name}]", file=sys.stderr)
                    workspace.log_event(
                        root, "auto stopped: run budget deadline expired",
                        "WARN")
                break
            _, task = nxt
            if task in pending_tests:
                check = pending_tests.pop(task)
                if (not failed and not red_tasks and not strict_bad
                        and check.recheck(root, cfg, idx, task)
                        and not _svc._cancel_requested(cfg, client)
                        and _svc.mark_done(plan_path, task, notify=plan_changed)):
                    check.retry_truth["resolved_by_recheck"] = True
                    done += 1
                    print(f"  [deferred verification passed: {task}]", file=sys.stderr)
                    notify(task)
                else:
                    failed += 1
                    _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue
            task_key = (nxt[0], task)
            is_retry = task_key == previous_task_key
            if max_tasks and budget_used >= max_tasks and not is_retry:
                # The plan-task budget is spent; only a bounded retry of the
                # task already in flight may still run.
                break
            if not is_retry:
                budget_used += 1
                previous_task_key = task_key
            # WP-8104: files the remaining plan tasks (and the goal) still queue
            # are PENDING siblings for the frontend contract gate: an import of
            # a file a later task creates is not a hard contract error.
            try:
                from .. import verify as _verify_mod
                cfg._plan_pending_files = _verify_mod.queued_plan_files(
                    [ln for ln in _svc.read_plan(plan_path)
                     if _svc._is_unchecked(ln)] + [goal])
            except Exception:
                cfg._plan_pending_files = []
            if _svc._is_noop_verify_item(task) and \
                    _svc._noop_verify_already_green(root, task, verify, cfg):
                # A "Run tests / Verify the page" re-check the planner should
                # not have emitted: the loop already verified after every edit
                # task, and the disk evidence says nothing is owed. Tick it
                # without a worker session or a diff -- the zero-edit gate
                # would otherwise fail it ([!]) for doing nothing.
                print(f"\n=== task (already verified): {task} ===",
                      file=sys.stderr)
                print("  [no-op verification item: the workspace already passes "
                      "webcheck" + (f" and `{verify}`" if verify else "")
                      + " with every requirement met on disk -- ticking it done "
                      "without a worker session or a diff]", file=sys.stderr)
                workspace.log_event(
                    root, "no-op verification item ticked done: workspace "
                          "already green on disk (no diff needed)")
                _svc.mark_done(plan_path, task, notify=plan_changed)
                done += 1
                notify(task)
                continue
            attempted += 1
            print(f"\n=== task {attempted}: {task} ===", file=sys.stderr)
            if ratchet_on:
                # Checkpoint quota (§3.7): free eligible history first, and stop
                # new snapshot-dependent writes (the green ratchet) when the quota
                # cannot be met without deleting protected history.
                quota_ok, quota_reason = checkpoint_gc.enforce_quota(root, cfg)
                if not quota_ok:
                    msg = ("checkpoint quota "
                           f"({getattr(cfg, 'checkpoint_quota_mb', 0)} MB) cannot "
                           f"be met safely; stopping: {quota_reason}")
                    workspace.log_event(root, msg, "ERROR")
                    print(f"\n[stopped: {msg}]", file=sys.stderr)
                    break
                step_no += 1
                try:
                    snap = ratchet_mod.begin(
                        root, step_no, task,
                        max_file_bytes=int(getattr(
                            cfg, "auto_checkpoint_max_file_bytes",
                            ratchet_mod.DEFAULT_MAX_FILE_BYTES)),
                        max_files=int(getattr(cfg, "auto_checkpoint_max_files",
                                              ratchet_mod.DEFAULT_MAX_FILES)),
                        skip=ratchet_skip)
                    if snap.get("truncated"):
                        workspace.log_event(
                            root, f"green checkpoint step {step_no} hit the "
                                  f"file cap; its rollback is partial", "WARN")
                except Exception as e:
                    workspace.log_event(root, f"green checkpoint failed: {e}",
                                        "WARN")
                step_of[attempted] = step_no
            # The static gate's baseline belongs to the STEP, not the task: it is
            # taken here (before the worker's first write, and once per step so
            # the step's own errors are repairable, not "pre-existing").
            cfg._auto_step = attempted
            _svc._capture_static_baseline(root, cfg)
            _svc._capture_frontend_baseline(root, cfg)
            _svc._capture_contract_baseline(root, cfg)
            _svc._capture_lang_baseline(root, cfg)

            investigate = _svc._is_investigation_task(task)
            # Pass cfg so the hint never promises a disabled live tool; a 1-arg
            # monkeypatched _evidence_hint keeps working through the fallback.
            _eh = _svc._evidence_hint
            try:
                _hint = _eh(task, cfg)
            except TypeError:
                _hint = _eh(task)
            task_for_agent = task + _hint
            if task != _REMEDIATION_TITLE:
                # TUI-03: a plain "Create <file>" brief must be framed as a
                # creation, or the model emits a SEARCH/REPLACE block against a
                # path that does not exist yet and the task fails with
                # "no edit matched". Name the new files and the empty-SEARCH /
                # write-tool form once, up front.
                try:
                    from .. import verify as _verify_mod
                    _creations = _verify_mod.create_targets(task)
                except Exception:
                    _creations = []
                if _creations:
                    task_for_agent += (
                        "\n\nCREATE-NEW-FILE GUIDANCE\n"
                        "This task creates new file(s): "
                        + ", ".join(f"`{t}`" for t in _creations[:6])
                        + ". A brand-new file is created with an EMPTY SEARCH "
                        "section (nothing between `<<<<<<< SEARCH` and "
                        "`=======`) and the full contents in REPLACE, or with "
                        "the `write` tool. Never fabricate SEARCH text for a "
                        "path that does not exist yet.")
            if goal:
                task_for_agent = (
                    "ORIGINAL USER GOAL (background -- the CURRENT TASK below is "
                    "the step to do now; every constraint in the goal still "
                    "binds it):\n" + _svc._clip_report(goal, budget=4000)
                    + "\n\nCURRENT TASK\n" + task_for_agent)
            if context_notes:
                task_for_agent = (
                    task_for_agent + "\n\nCONTEXT FROM PRIOR INVESTIGATION\n\n"
                    + "\n\n".join(context_notes))
            if spec_mod is not None and not investigate:
                # Interface lock: the live signature map rides ahead of the
                # retry note so no step can forget what an earlier step wrote.
                try:
                    cmap = spec_mod.contract_map_block(root, task=task)
                except Exception:
                    cmap = ""
                if cmap:
                    task_for_agent += "\n\n" + cmap
            if retry_note:
                # One-shot corrective note, appended last (freshest thing the
                # worker reads) and popped so it cannot leak into another task.
                task_for_agent += "\n\n" + retry_note.pop()
            if adaptive_on and task != _REMEDIATION_TITLE and task not in clarified_tasks:
                try:
                    from .. import intent_router as _ir
                    _prof = _ir.classify_task_profile(task, cfg=cfg)
                    _dec = _ir.select_execution_strategy(_prof, cfg=cfg)
                    if _dec.strategy == "clarify":
                        clarified_tasks.add(task)
                        _ask_cb = (getattr(cfg, "_ask_user", None)
                                   or getattr(task_context(cfg), "ask_user", None))
                        if callable(_ask_cb):
                            _q = (f"The task '{task[:160]}' is underspecified. "
                                  "Which file(s) or exact behavior should change?")
                            _ans = str(_ask_cb(_q) or "").strip()
                            try:
                                events_mod.get(root, cfg).emit(
                                    "clarification_requested",
                                    task=safety.redact(task)[:120],
                                    answered=bool(_ans))
                            except Exception:
                                pass
                            if _ans:
                                task_for_agent += (
                                    f"\n\nUSER CLARIFICATION:\n{_ans[:500]}")
                                try:
                                    task_context(cfg).extra["clarification"] = safety.scrub(_ans[:500])
                                except Exception:
                                    pass
                            else:
                                task_for_agent += (
                                    "\n\n[Clarification requested; user gave no "
                                    "answer -- choose the safest interpretation "
                                    "and state your assumption.]")
                        else:
                            try:
                                events_mod.get(root, cfg).emit(
                                    "clarification_requested",
                                    task=safety.redact(task)[:120],
                                    answered=False,
                                    interactive=False)
                            except Exception:
                                pass
                            task_for_agent += (
                                "\n\n[Ambiguous intent: verify targets "
                                "carefully and state any assumptions before "
                                "making broad edits.]")
                except Exception:
                    pass
            try:
                if _svc._cancel_requested(cfg, client):
                    _svc._emit_run_cancelled(root, cfg, "loop_task", task=(task or "")[:200])
                    raise CancelledError("Stopped by user; no further work was done.")
                # Specialist routing at the task boundary (#50): `client` stays
                # the worker for the next task; this task may run on a
                # specialist instead. Scored on the clean title, before the
                # goal/context blocks are layered on.
                task_client, _ = _svc._specialist_route(root, cfg, client, None, idx,
                                                   task)
                if task in prev_agent_by_task:
                    _advance_attempt()
                if adaptive_on:
                    _restore_task_caps()
                    _bud_exhausted = _record_and_apply_remaining_budget(
                        task, task_client)
                    if _bud_exhausted:
                        print(f"  [stopping task retry: {_bud_exhausted}]",
                              file=sys.stderr)
                        failed += 1
                        if stop_on_fail:
                            break
                        _svc.mark_failed(plan_path, task, notify=plan_changed)
                        continue
                expected_attempt = int(getattr(task_context(cfg), "attempt_id", 1) or 1)
                agent = Agent(idx, task_client, cfg)
                bind_agent_attempt(agent, cfg, expected_attempt)
                if adaptive_on and task in prev_agent_by_task:
                    if hasattr(agent, "carry_evidence_from"):
                        agent.carry_evidence_from(prev_agent_by_task[task])
                # Forced reads are mined from the clean title only: prior reports
                # mention files descriptively and would bloat the must-read list.
                agent.task_targets = task
                task_lessons = _svc._injected_lessons(root)
                if investigate:
                    tr = _svc.run_investigation_task(
                        root, cfg, agent, idx,
                        task_for_agent, answer_system=answer_system)
                else:
                    tr = None
                    for _sec_try in range(2):
                        try:
                            tr = _svc.run_task(
                                root, cfg, task_client, agent, idx,
                                task_for_agent, apply=apply, review=False,
                                answer_system=answer_system)
                            break
                        except SecretConfirmationRequired as _sec_exc:
                            from .. import security as _sec_mod
                            _sec_action = (
                                _sec_mod.resolve_outbound_secret_confirmation(
                                    _sec_exc.findings,
                                    getattr(_sec_exc, "host", ""),
                                    cfg, root=root))
                            if _sec_action == _sec_mod.SECRET_DECISION_CANCEL:
                                raise CancelledError(
                                    "Cancelled: outbound secrets were not "
                                    "approved for sending.") from _sec_exc
                            if _sec_try:
                                raise
                tr_att = getattr(tr, "_attempt_id", None)
                if tr_att is not None:
                    try:
                        tr_att_i = int(tr_att)
                        if tr_att_i >= expected_attempt:
                            expected_attempt = tr_att_i
                    except (TypeError, ValueError):
                        pass
                prev_agent_by_task[task] = agent
                if adaptive_on:
                    _record_and_apply_remaining_budget(task, task_client, tr)
            except CancelledError:
                raise
            except SecretConfirmationRequired as e:
                from .. import security as _sec_mod
                _sec_action = _sec_mod.resolve_outbound_secret_confirmation(
                    e.findings, getattr(e, "host", ""), cfg, root=root)
                if _sec_action == _sec_mod.SECRET_DECISION_CANCEL:
                    raise CancelledError(
                        "Cancelled: outbound secrets were not approved for "
                        "sending.") from e
                print("  outbound secrets handled; retrying task "
                      f"({_sec_action})", file=sys.stderr)
                workspace.log_event(
                    root, f"outbound secret confirmation handled: {_sec_action}",
                    "WARN")
                continue
            except LLMError as e:
                _t_reason, _t_msg = timeout_reason_from_text(str(e), cfg=cfg)
                if _t_reason:
                    self.state.stop_reason = _t_msg or _t_reason
                    print(f"  {_t_msg}", file=sys.stderr)
                    workspace.log_event(root, _t_msg, "ERROR")
                else:
                    print(f"  task failed: {e}", file=sys.stderr)
                    workspace.log_event(root, f"task failed: {e}", "ERROR")
                if isinstance(e, CircuitOpenError) \
                        or _transport_outage(e):
                    # A model-server outage (circuit breaker open, connection
                    # dropped) is not a code defect: whatever edits the task
                    # applied are valid, and the run simply could not verify
                    # them. Rolling the green ratchet back here would discard
                    # real work over a broken wire, so leave the tree as-is and
                    # fail the step without an undo.
                    failed += 1
                    if stop_on_fail:
                        break
                    _svc.mark_failed(plan_path, task, notify=plan_changed)
                    continue
                undo_step(attempted, task, f"task failed: {e}", None)
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue
            if not _can_publish_result(expected_attempt, tr):
                if _svc._cancel_requested(cfg, client):
                    _svc._emit_run_cancelled(root, cfg, "post_task", task=(task or "")[:200])
                    raise CancelledError("Stopped by user; stale result discarded.")
                workspace.log_event(root, f"attempt fence rejected stale TaskResult for '{task[:60]}'", "WARN")
                continue
            publish_tr = tr
            idx = tr.idx
            prior_edit, retry_edit = retry_edit, None

            if _svc._policy_denied(tr):
                if getattr(cfg, "safe_mode", False):
                    print("  [SAFE MODE REFUSAL: the requested edit/apply was "
                          "blocked by policy; no changes were applied]",
                          file=sys.stderr)
                    workspace.log_event(
                        root, "safe-mode refusal: requested edit/apply blocked "
                              "by policy", "ERROR")
                else:
                    print("  [edit blocked by policy -- terminal; not retrying]",
                          file=sys.stderr)
                    workspace.log_event(
                        root, f"edit blocked by policy for task '{task[:60]}'; "
                              "not retrying", "ERROR")
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue

            # WP-9903: an explicitly failed/aborted TaskResult must never fall
            # through into a no-op / investigation done-tick path. This covers
            # ok=False (interleaved gate/abort), outbound secret-scanner aborts,
            # and max_task_completion_tokens stops with incomplete edits.
            def _aborted_result_reason(result) -> str:
                if result is None:
                    return ""
                err_text = " ".join(str(x or "") for x in (
                    getattr(result, "terminal_error", ""),
                    getattr(result, "error", ""),
                    getattr(result, "budget_reason", ""),
                ))
                reply_tail = str(getattr(result, "reply", "") or "")[-600:]
                if "Secrets were detected in the outbound prompt" in err_text \
                        or "Secrets were detected in the outbound prompt" in reply_tail:
                    return (str(getattr(result, "terminal_error", "") or "").strip()
                            or "outbound secret-scanner abort")
                if getattr(result, "ok", None) is False:
                    return (str(getattr(result, "terminal_error", "") or "").strip()
                            or str(getattr(result, "budget_reason", "") or "").strip()
                            or "task result ok=False")
                reason_low = str(
                    getattr(result, "budget_reason", "") or "").lower()
                if bool(getattr(result, "budget_hit", False)) \
                        and "max_task_completion_tokens" in reason_low:
                    results_r = getattr(result, "results", None) or ()
                    incomplete = any(
                        not bool(getattr(r, "ok", False)) for r in results_r)
                    if not getattr(result, "settled",
                                   getattr(result, "applied", False)):
                        incomplete = True
                    if incomplete:
                        return (str(getattr(result, "budget_reason", "") or "").strip()
                                or "max_task_completion_tokens with incomplete edits")
                return ""

            if investigate:
                # The report is the deliverable; there is no code change to apply
                # or verify. A failed/empty run is still a failure.
                abort_reason = _aborted_result_reason(tr)
                if abort_reason:
                    print(f"  [task aborted/incomplete ({abort_reason[:160]}) "
                          "-- marking it failed, not done]", file=sys.stderr)
                    workspace.log_event(
                        root, f"task '{task[:60]}' ended aborted/incomplete "
                              f"({abort_reason[:200]}); marking failed, not done",
                        "ERROR")
                    failed += 1
                    if stop_on_fail:
                        break
                    _svc.mark_failed(plan_path, task, notify=plan_changed)
                    continue
                if (tr.reply or "").strip():
                    miss = _svc._evidence_failure(task, tr)
                    if miss:
                        # A check nobody executed -- or nobody OPENED -- says
                        # nothing about the product: re-run it once with the
                        # toolset spelled out, and only retire it (never remediate
                        # it) when the re-run stays source-only too.
                        outcome = procedural_rerun(task, tr, miss)
                        if outcome == "rerun":
                            continue
                        if outcome == "retire":
                            failed += 1
                            _svc.mark_failed(plan_path, task, notify=plan_changed)
                            repair_outcome.pop(task, None)
                            continue
                        if (tr.reply or "").startswith(
                                "No prose report was produced"):
                            # The stand-in is not a verdict and carries no
                            # diagnosis. Re-run the check once; a second empty
                            # answer retires it as unverified (a procedural
                            # failure) and the plan CONTINUES.
                            tries = retried.get(task, 0)
                            if tries < _MAX_TASK_RETRIES:
                                retried[task] = tries + 1
                                retry_note[:] = [_EMPTY_REPORT_RETRY_NOTE]
                                print(f"  [verification task failed: {miss} -- "
                                      f"but the evidence WAS gathered and the "
                                      f"answer phase was empty; that is a "
                                      f"report-writer flake, not a verdict -- "
                                      f"re-running it once]", file=sys.stderr)
                                workspace.log_event(
                                    root, "verification report came back empty "
                                          "despite gathered evidence "
                                          "(procedural failure); re-running "
                                          "once, no remediation", "WARN")
                                continue
                            print("  [verification report was empty twice -- "
                                  "retiring the check as unverified (not a "
                                  "product failure) and continuing]",
                                  file=sys.stderr)
                            workspace.log_event(
                                root, "verification check retired: the answer "
                                      "phase produced no prose on two attempts",
                                "ERROR")
                            failed += 1
                            _svc.mark_failed(plan_path, task, notify=plan_changed)
                            repair_outcome.pop(task, None)
                            continue
                        if repair_outcome.get(task) is False:
                            # The repair for THIS check applied no edits: another
                            # round would refuse again and stopping would strand
                            # every downstream task. Retire the check loudly and
                            # let the plan continue.
                            print(f"  [verification task failed: {miss} -- its "
                                  f"repair applied no edits (a goal conflict or "
                                  f"an already-satisfied check); retiring the "
                                  f"check as failed and continuing]",
                                  file=sys.stderr)
                            workspace.log_event(
                                root, "verification check retired after a "
                                      f"no-edit repair: {miss}", "ERROR")
                            failed += 1
                            _svc.mark_failed(plan_path, task, notify=plan_changed)
                            repair_outcome.pop(task, None)
                            continue
                        if offer_remediation(task, tr, miss):
                            continue    # the check stays unchecked; the repair
                                        # task runs next, then it retries
                        print(f"  [verification task failed: {miss} -- "
                              f"{'stopping' if stop_on_fail else 'skipping'}]",
                              file=sys.stderr)
                        workspace.log_event(
                            root, f"verification task gathered no evidence: {miss}",
                            "ERROR")
                        failed += 1
                        if stop_on_fail:
                            break
                        _svc.mark_failed(plan_path, task, notify=plan_changed)
                        continue
                    context_notes.append(f"### {task}\n{_svc._clip_report(tr.reply)}")
                    _svc._prune_notes(context_notes)   # run anchor + latest two
                    mark_green(attempted, task)
                    _svc.mark_done(plan_path, task, notify=plan_changed)
                    done += 1
                    workspace.log_event(root, "investigation done")
                    notify(task)
                    continue
                print("  [investigation produced no report -- "
                      f"{'stopping' if stop_on_fail else 'skipping'}]",
                      file=sys.stderr)
                workspace.log_event(root, "investigation produced no report", "ERROR")
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue

            ok_edits = [r for r in tr.results if r.ok]
            if (hasattr(cfg, "_plan_landed_edits") and getattr(tr, "settled", tr.applied)
                    and (ok_edits or tr.changed)):
                cfg._plan_landed_edits = True
            # WP-8103: a task is settled when any work landed (an edit Result.ok
            # OR a gather-phase mutation); `applied` alone (any edit Result.ok)
            # would drop gather-only runs from the done path.
            if not getattr(tr, "settled", tr.applied) or not (ok_edits or tr.changed):
                if prior_edit and prior_edit[0] == task:
                    _, prior_agent, original = prior_edit
                    following = _svc.next_task(lines[nxt[0] + 1:])
                    if following and following[1] != task:
                        check = _PendingTestCheck.from_retry(
                            root, task, prior_agent, original, tr, following[1])
                        if check:
                            pending_tests[task] = check
                            print(f"  [required suite still red; deferring "
                                  f"{check.target} until after the remaining plan]",
                                  file=sys.stderr)
                            continue
                if task != _REMEDIATION_TITLE:
                    # TUI-03: a "Create <new file>" brief that emitted a normal
                    # SEARCH/REPLACE block against a not-yet-existing path lands
                    # here with zero applied edits. Retry once with the empty-
                    # SEARCH creation form spelled out, instead of failing the
                    # task over a guidance gap.
                    creation_miss = [
                        r.file for r in tr.results
                        if not r.ok and "does not exist yet" in (r.message or "")]
                    if creation_miss:
                        tries = retried.get(task, 0)
                        if tries < _MAX_TASK_RETRIES:
                            retried[task] = tries + 1
                            retry_note[:] = [_CREATE_FILE_RETRY_NOTE]
                            print("  [task targeted a file that does not exist "
                                  "yet -- retrying with empty-SEARCH creation "
                                  "guidance]", file=sys.stderr)
                            workspace.log_event(
                                root, "task targeted non-existent file(s) "
                                      f"{', '.join(sorted(set(creation_miss))[:6])};"
                                      " retrying with creation guidance", "WARN")
                            continue
                if task != _REMEDIATION_TITLE and _svc._declares_incomplete(tr.reply):
                    # A reply describing work still required is never a no-op,
                    # even if it incidentally contains "already". The deferred
                    # work was possible in the lookup phase, so retry once with
                    # that spelled out, then fail. Repair tasks are exempt:
                    # refusing to edit is their sanctioned conflict-report.
                    tries = retried.get(task, 0)
                    if tries < _MAX_TASK_RETRIES:
                        retried[task] = tries + 1
                        retry_note[:] = [_INCOMPLETE_RETRY_NOTE]
                        print("  [task declared itself incomplete with no edits "
                              "applied -- retrying it once]", file=sys.stderr)
                        workspace.log_event(
                            root, "task declared itself incomplete with no edits "
                                  "applied; retrying once", "WARN")
                        continue
                    print(f"  [task declared itself incomplete twice; marking "
                          f"it failed -- "
                          f"{'stopping' if stop_on_fail else 'continuing'}]",
                          file=sys.stderr)
                    workspace.log_event(
                        root, "task declared itself incomplete on retry; "
                              "marking failed", "ERROR")
                    failed += 1
                    if stop_on_fail:
                        break
                    _svc.mark_failed(plan_path, task, notify=plan_changed)
                    continue
                if tr.fabricated and task != _REMEDIATION_TITLE:
                    # The reply's only blocks were null edits and it did not
                    # itself declare the work complete. Retry once with concrete
                    # move/rename instructions, then fail.
                    tries = retried.get(task, 0)
                    if tries < _MAX_TASK_RETRIES:
                        retried[task] = tries + 1
                        retry_note[:] = [
                            _NOOP_EDIT_RETRY_NOTE_MOVE
                            if getattr(cfg, "allow_write", False)
                            else _NOOP_EDIT_RETRY_NOTE]
                        print("  [task emitted only no-op edit blocks -- "
                              "retrying it once]", file=sys.stderr)
                        workspace.log_event(
                            root, "task emitted only no-op edit blocks; "
                                  "retrying once", "WARN")
                        continue
                    print(f"  [task emitted only no-op edit blocks twice; "
                          f"marking it failed -- "
                          f"{'stopping' if stop_on_fail else 'continuing'}]",
                          file=sys.stderr)
                    workspace.log_event(
                        root, "task emitted only no-op edit blocks on retry; "
                              "marking failed", "ERROR")
                    failed += 1
                    if stop_on_fail:
                        break
                    _svc.mark_failed(plan_path, task, notify=plan_changed)
                    continue
                if (_svc._is_noop(tr.reply) and task != _REMEDIATION_TITLE
                        and _svc._is_verification_task(task)):
                    # "Nothing to change" is still a CLAIM about live behavior,
                    # and this branch used to tick it done before any gate ran:
                    # the same title with an edit applied goes through
                    # _evidence_failure below. Gate the zero-edit reply the same
                    # way, or a verification checkpoint can be closed by prose
                    # alone. Repair tasks stay exempt -- refusing to edit is
                    # their sanctioned conflict report, and the check that
                    # retries after them does the observing.
                    miss = _svc._evidence_failure(task, tr)
                    if miss:
                        outcome = procedural_rerun(task, tr, miss)
                        if outcome == "rerun":
                            continue
                        if outcome == "retire":
                            # The check was never performed, so it says nothing
                            # about the product: counted and marked exactly like
                            # the investigation path, and the plan carries on.
                            failed += 1
                            _svc.mark_failed(plan_path, task, notify=plan_changed)
                            repair_outcome.pop(task, None)
                            continue
                        if offer_remediation(task, tr, miss):
                            continue        # a repair was inserted; the check
                                            # stays unchecked and retries after it
                        print(f"  [verification task reported 'already complete' "
                              f"with no edits and no evidence: {miss} -- "
                              f"{'stopping' if stop_on_fail else 'skipping'}]",
                              file=sys.stderr)
                        workspace.log_event(
                            root, f"no-op verification rejected: {miss}", "ERROR")
                        failed += 1
                        if stop_on_fail:
                            break
                        _svc.mark_failed(plan_path, task, notify=plan_changed)
                        continue
                if _svc._is_noop(tr.reply):
                    # "Already complete" is a CLAIM about the code, and prose
                    # alone is not evidence (BUG-202): a broken task title once
                    # let "the function is already correct" tick a step whose
                    # function was wrong. Ordinary tasks demand at least one
                    # edit clause the run actually READ before ticking it done
                    # (report-only tasks have no edit clauses). A conditional
                    # repair task ("fix any failures" / "until all tests pass")
                    # is instead evidenced by a fresh, successful, relevant
                    # test execution on the current workspace -- prose, empty
                    # suites, collection errors, failed/stale/unrelated checks
                    # never qualify. Explicit repair tasks stay exempt because
                    # the check that retries after them does the observing.
                    conditional = (
                        task != _REMEDIATION_TITLE
                        and _svc._is_conditional_repair_task(task))
                    if conditional:
                        cond_miss = _conditional_repair_miss(root, task, tr)
                        if cond_miss:
                            tries = retried.get(task, 0)
                            if tries < _MAX_TASK_RETRIES:
                                retried[task] = tries + 1
                                retry_note[:] = [_CONDITIONAL_REPAIR_RETRY_NOTE]
                                print("  [conditional repair no-op lacks fresh "
                                      f"green test evidence: {cond_miss} -- "
                                      "retrying it once]", file=sys.stderr)
                                workspace.log_event(
                                    root, "conditional repair no-op lacked "
                                          f"fresh green test evidence ({cond_miss});"
                                          " retrying once", "WARN")
                                continue
                            print(f"  [conditional repair no-op still lacks "
                                  f"fresh green test evidence: {cond_miss} -- "
                                  f"marking it failed -- "
                                  f"{'stopping' if stop_on_fail else 'continuing'}]",
                                  file=sys.stderr)
                            workspace.log_event(
                                root, "conditional repair no-op lacked fresh "
                                      f"green test evidence on retry ({cond_miss});"
                                      " marking failed", "ERROR")
                            failed += 1
                            if stop_on_fail:
                                break
                            _svc.mark_failed(plan_path, task, notify=plan_changed)
                            continue
                        print("  [conditional repair satisfied by fresh green "
                              "test evidence; marking it done]", file=sys.stderr)
                        workspace.log_event(
                            root, "conditional repair complete (fresh green "
                                  "test evidence)")
                    else:
                        from .. import verify as verify_mod
                        tracker = getattr(agent, "requirements", None)
                        edit_reqs = [r for r in (tracker or ()) if r.is_edit]
                        read_states = (verify_mod.REQ_READ, verify_mod.REQ_EDITED,
                                       verify_mod.REQ_VERIFIED, verify_mod.REQ_REPORTED)
                        if (task != _REMEDIATION_TITLE and edit_reqs
                                and not any(r.state in read_states for r in edit_reqs)):
                            tries = retried.get(task, 0)
                            if tries < _MAX_TASK_RETRIES:
                                retried[task] = tries + 1
                                retry_note[:] = [_NOOP_EVIDENCE_RETRY_NOTE]
                                print("  [no-op claim with no read evidence -- "
                                      "retrying it once]", file=sys.stderr)
                                workspace.log_event(
                                    root, "no-op claim lacked requirement evidence; "
                                          "retrying once", "WARN")
                                continue
                            print(f"  [no-op claim with no read evidence twice; "
                                  f"marking it failed -- "
                                  f"{'stopping' if stop_on_fail else 'continuing'}]",
                                  file=sys.stderr)
                            workspace.log_event(
                                root, "no-op claim lacked requirement evidence on "
                                      "retry; marking failed", "ERROR")
                            failed += 1
                            if stop_on_fail:
                                break
                            _svc.mark_failed(plan_path, task, notify=plan_changed)
                            continue
                        print("  [model reports the task is already complete; "
                              "marking it done]", file=sys.stderr)
                        workspace.log_event(root, "task already complete (no-op)")
                    if task == _REMEDIATION_TITLE and pending_check:
                        # The repair refused to edit: remember that for the check
                        # that retries next.
                        repair_outcome[pending_check.pop()] = False
                    abort_reason = _aborted_result_reason(tr)
                    if abort_reason:
                        print(f"  [task aborted/incomplete "
                              f"({abort_reason[:160]}) -- marking it failed, "
                              "not done]", file=sys.stderr)
                        workspace.log_event(
                            root, f"task '{task[:60]}' ended aborted/incomplete "
                                  f"({abort_reason[:200]}); marking failed, "
                                  "not done", "ERROR")
                        failed += 1
                        if stop_on_fail:
                            break
                        _svc.mark_failed(plan_path, task, notify=plan_changed)
                        continue
                    mark_green(attempted, task)
                    _svc.mark_done(plan_path, task, notify=plan_changed)
                    done += 1
                    continue
                if (not (getattr(tr, "results", None) or ())
                        and task != _REMEDIATION_TITLE
                        and not bool(getattr(tr, "no_change_needed", False))
                        and _prose_edit_intent(task)):
                    # TUI-03: the reply answered in prose with zero edit
                    # blocks while the task names a file edit. That is a
                    # protocol miss, not (yet) a verdict: one bounded retry
                    # that spells out the SEARCH/REPLACE form, then the normal
                    # failure path below. A declared `No changes:` reply is
                    # exempt -- that is the sanctioned way to refuse.
                    tries = retried.get(task, 0)
                    if tries < _MAX_TASK_RETRIES:
                        retried[task] = tries + 1
                        retry_note[:] = [_PROSE_ONLY_EDIT_RETRY_NOTE]
                        print("  [task described the change in prose but "
                              "emitted no edit block -- retrying once with the "
                              "edit protocol spelled out]", file=sys.stderr)
                        workspace.log_event(
                            root, "prose-only task reply with zero edit "
                                  "blocks; retrying once", "WARN")
                        continue
                    print("  [task again described changes in prose with no "
                          "edit block; giving up on this task]",
                          file=sys.stderr)
                    workspace.log_event(
                        root, "prose-only task reply twice with zero edit "
                              "blocks", "ERROR")
                print(f"  [task produced no applied edits -- {'stopping' if stop_on_fail else 'skipping'}]",
                      file=sys.stderr)
                workspace.log_event(root, "task produced no applied edits", "ERROR")
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue

            if task == _REMEDIATION_TITLE and pending_check:
                # The repair edited code: a re-failing check stays on the normal
                # remediation path (retiring only applies to refusing repairs).
                repair_outcome[pending_check.pop()] = True

            # Verification gate: on failure, hand the model the command's output
            # to fix. With auto_diagnostics on and no explicit --verify, linter/
            # typechecker findings for the changed files play the same role.
            passed = True
            dep_blocked: list[str] = []
            verify_failures: list[str] = []   # failure blobs this task's check saw
            check_unverified = False          # WP-8104: check retired unlaunchable
            if (verify or use_diag or spec_mod is not None
                    or _svc._frontend_enabled(cfg)):
                from .. import verify as verify_mod

                def _gated_check(result):
                    """Parse the applied buffers before starting any subprocess;
                    a new syntax error is an immediate, structured failure. The
                    static, frontend and cross-file contract gates all get the
                    same veto -- and the contract gate runs BEFORE the verify
                    subprocess, so an import or test-call that cannot satisfy a
                    changed signature fails the step without paying for pytest."""
                    syntax = verify_mod.check_syntax(
                        getattr(result, "results", None))
                    if not syntax:
                        static = _svc._new_static_errors(
                            root, cfg, getattr(result, "changed", None) or [])
                        if static:
                            workspace.log_event(
                                root, "static gate rejected the step; verify "
                                      "subprocess skipped", "ERROR")
                            print(f"  [static gate: {len(static)} new "
                                  f"undefined-name/import error(s); "
                                  f"{check_label} subprocess skipped]",
                                  file=sys.stderr)
                            return False, (
                                "FAST STATIC GATE -- the changed files name "
                                "things that do not exist at the point they are "
                                "used (a missing import, a typo, or a bad "
                                "`__all__` entry); no test or lint subprocess "
                                "was run. Fix these first:\n"
                                + "\n".join(f"- {e}" for e in static[:25]))
                        fe = _svc._new_frontend_errors(
                            root, cfg, getattr(result, "changed", None) or [])
                        if fe:
                            # WP-8104: creation-order awareness -- evaluate the
                            # final applied state against the VERIFIED pre-edit
                            # parse baseline, and treat imports of siblings the
                            # same plan still queues as pending, not errors.
                            fe, fe_pending = verify_mod.creation_aware_frontend_errors(
                                root, fe,
                                results=getattr(result, "results", None),
                                pending_files=getattr(cfg, "_plan_pending_files", ()))
                            for note in fe_pending[:5]:
                                workspace.log_event(
                                    root, f"frontend gate: {note[:200]}", "INFO")
                        if fe:
                            # BUG-218: the step's edits are already on disk; the
                            # gate fails the step, it does not unwrite the files.
                            workspace.log_event(
                                root, "frontend contract gate found violations "
                                      "in the applied edits; verify subprocess "
                                      "skipped (the files stay written pending "
                                      "repair)", "ERROR")
                            # WP-8104: concrete file:line details, never an
                            # opaque count alone.
                            detail = "; ".join(
                                verify_mod.format_frontend_violations(fe, 3))
                            print(f"  [frontend gate: {len(fe)} new DOM contract "
                                  f"violation(s): {detail}; {check_label} "
                                  f"subprocess skipped]", file=sys.stderr)
                            return False, (
                                "FRONTEND DOM CONTRACT GATE -- the changed "
                                "HTML/JS breaks a contract the browser enforces "
                                "at page load (an asset that would 404, a query "
                                "for an element id nothing renders, or JS that "
                                "does not parse); no test or lint subprocess "
                                "was run. Fix these first:\n"
                                + "\n".join(f"- {e}" for e in fe[:25]))
                        bad: list[str] = []
                        if spec_mod is not None:
                            bad = _svc._new_contract_errors(
                                root, cfg, result.changed or [])
                        if bad:
                            workspace.log_event(
                                root, "contract gate rejected the step; verify "
                                      "subprocess skipped", "ERROR")
                            print(f"  [contract gate: {len(bad)} new cross-file "
                                  f"contract violation(s); {check_label} "
                                  f"subprocess skipped]", file=sys.stderr)
                            return False, (
                                "CROSS-FILE INTERFACE CONTRACT VIOLATIONS\n"
                                "(the names below do not exist in the module "
                                "they are imported from, the ES import/export "
                                "surface does not agree, or the call cannot "
                                "satisfy the real signature -- fix the "
                                "exporter and every importer in one step; "
                                "do not rename around the problem)\n\n"
                                + "\n".join(f"- {e}" for e in bad))
                        ok, out = run_check(result.changed)
                        return ok, out
                    print(f"  [syntax: {len(syntax)} new syntax error(s); "
                          f"{check_label} subprocess skipped until the patch "
                          f"parses]", file=sys.stderr)
                    workspace.log_event(
                        root, "syntax gate rejected the patch; verify subprocess "
                              "skipped", "ERROR")
                    return False, verify_mod.render(syntax)

                passed, output = _gated_check(tr)
                if not passed:
                    verify_failures.append(str(output)[:6000])
                rounds = repair_rounds
                installed: set[str] = set()
                # Rollback-if-worse: the current failure's severity. A repair
                # round that raises it gets undone from its own snapshot (which
                # holds the state before that round's writes), keeping the
                # better earlier state, and repair stops.
                prev_score = None if passed else _svc._failure_score(output, use_diag)
                lesson_seen = "" if passed else str(output)[:6000]
                repair_test_fps: list[str] = (
                    [] if passed else [normalize_test_outcome_fingerprint(output, tests_ok=False)]
                )
                repair_patch_fps: list[str] = []
                while not passed:
                    if _svc._cancel_requested(cfg, client):
                        _svc._emit_run_cancelled(root, cfg, "repair", task=(task or "")[:200])
                        raise CancelledError("Stopped by user while repairing; no further work was done.")
                    # BUG-1009: a check that cannot even LAUNCH -- the verify
                    # binary is not on this machine's PATH ("command not found",
                    # rc=127) -- is a config/environment fact, not a product
                    # defect. Run 3 proved the old reading: every task spent
                    # repair rounds asking the model to "fix" a PATH problem
                    # (the model even offered a correct PLAN edit: use
                    # `python -m pytest`), then the green ratchet rolled the
                    # valid steps back over the broken check. Retire the check
                    # once, loudly; the gates and the remaining tasks continue.
                    if _svc._verify_unlaunchable(output):
                        print(f"  [verification check retired: `{check_label}` "
                              "could not launch (the command is missing from "
                              "this environment) -- no code change can install "
                              "it; the rest of the run is UNVERIFIED. Set "
                              "--verify to a runnable command.]",
                              file=sys.stderr)
                        workspace.log_event(
                            root, "verify check retired: command not launchable "
                                  "in this environment", "WARN")
                        verify = ""      # run_check takes the gates-only path
                        passed = True    # the step is not blamed on the code
                        check_unverified = True   # WP-8104: ...but not verified
                        break
                    # A missing third-party package is NOT a code bug: editing
                    # source cannot add a dependency. Install it if the user opted
                    # in, otherwise report and stop.
                    missing = _svc.missing_modules(output, root=root)
                    if missing:
                        dists = ", ".join(_svc.pip_name(m) for m in missing)
                        if auto_install and not installed.issuperset(missing):
                            installed.update(missing)
                            print(f"  [verify needs missing dependencies: {dists}; "
                                  f"installing]", file=sys.stderr)
                            workspace.log_event(
                                root, f"verify missing deps: {dists}; installing",
                                "WARN")
                            if _svc._cancel_requested(cfg, client):
                                _svc._emit_run_cancelled(root, cfg, "repair_install", task=(task or "")[:200])
                                raise CancelledError("Stopped by user before dependency install.")
                            ok, _ = _svc.install_modules(missing, root)
                            workspace.log_event(
                                root, f"pip install {'ok' if ok else 'FAILED'}: {dists}",
                                "INFO" if ok else "ERROR")
                            if ok:
                                passed, output = _gated_check(tr)
                                if not passed:
                                    verify_failures.append(str(output)[:6000])
                                continue          # a dependency is not a repair round
                        elif auto_install:
                            print(f"  [verify still reports missing dependencies "
                                  f"after installing them: {dists}]",
                                  file=sys.stderr)
                            workspace.log_event(
                                root, f"verify blocked by missing deps after "
                                      f"install: {dists}", "ERROR")
                        else:
                            print(f"  [verify cannot run: missing dependencies: "
                                  f"{dists}. Install with `pip install {dists}`, "
                                  f"or rerun with --auto-install.]", file=sys.stderr)
                            workspace.log_event(
                                root, f"verify blocked by missing deps: {dists}",
                                "ERROR")
                        dep_blocked = missing
                        break
                    if rounds <= 0:
                        break
                    if (run_budget is not None
                            and getattr(run_budget, "is_whole_run_deadline", False)
                            and run_budget.whole_run_expired()):
                        print("  [stopping repair: run budget deadline expired]",
                              file=sys.stderr)
                        workspace.log_event(
                            root, "repair stopped: run budget deadline expired",
                            "WARN")
                        break
                    if _svc._cancel_requested(cfg, client):
                        _svc._emit_run_cancelled(root, cfg, "repair", task=(task or "")[:200])
                        raise CancelledError("Stopped by user before repair round.")
                    if adaptive_on:
                        _rep_bud = _record_and_apply_remaining_budget(task, client)
                        if _rep_bud:
                            print(f"  [stopping repair: {_rep_bud}]", file=sys.stderr)
                            workspace.log_event(root, f"repair stopped: {_rep_bud}", "WARN")
                            break
                    _refresh_step_budget()
                    repair_attempt = _advance_attempt()
                    repair_agent = Agent(idx, client, cfg)
                    bind_agent_attempt(repair_agent, cfg, repair_attempt)
                    if adaptive_on and hasattr(repair_agent, "carry_evidence_from"):
                        repair_agent.carry_evidence_from(agent)
                    print(f"  [verification failed; asking the model to fix it "
                          f"({rounds} round(s) left)]", file=sys.stderr)
                    workspace.log_event(root, f"verify failed: {check_label}",
                                        "ERROR")
                    fix_task = (
                        f"Your last change failed this check:\n\n"
                        f"{check_label}\n{output[:6000]}\n\n"
                        f"Fix the code so that check succeeds. Re-run it in your "
                        f"head before answering, and only then emit search/replace "
                        f"blocks for the files that need changing.")
                    try:
                        tr2 = _svc.run_task(root, cfg, client, repair_agent,
                                       idx, fix_task, apply=apply, review=False,
                                       answer_system=answer_system, is_repair=True)
                    except CancelledError:
                        raise
                    except LLMError as e:
                        print(f"  repair failed: {e}", file=sys.stderr)
                        workspace.log_event(root, f"repair failed: {e}", "ERROR")
                        break
                    tr2_att = getattr(tr2, "_attempt_id", None)
                    if tr2_att is not None:
                        try:
                            tr2_att_i = int(tr2_att)
                            if tr2_att_i >= repair_attempt:
                                repair_attempt = tr2_att_i
                        except (TypeError, ValueError):
                            pass
                    if not _can_publish_result(repair_attempt, tr2):
                        if _svc._cancel_requested(cfg, client):
                            _svc._emit_run_cancelled(root, cfg, "repair_post", task=(task or "")[:200])
                            raise CancelledError("Stopped by user during repair.")
                        workspace.log_event(root, f"attempt fence rejected stale repair result for '{task[:60]}'", "WARN")
                        break
                    agent = repair_agent
                    prev_agent_by_task[task] = repair_agent
                    expected_attempt = repair_attempt
                    publish_tr = tr2
                    if adaptive_on:
                        _record_and_apply_remaining_budget(task, client, tr2)
                    idx = tr2.idx
                    if _svc._cancel_requested(cfg, client):
                        _svc._emit_run_cancelled(root, cfg, "repair_verify", task=(task or "")[:200])
                        raise CancelledError("Stopped by user before repair verify.")
                    passed, output = _gated_check(tr2)
                    if not passed:
                        verify_failures.append(str(output)[:6000])
                    if adaptive_on and not passed:
                        cur_test_fp = normalize_test_outcome_fingerprint(output, tests_ok=False)
                        cur_patch_fp = normalize_patch_fingerprint(getattr(tr2, "results", None))
                        prev_test_fp = repair_test_fps[-1] if repair_test_fps else ""
                        prev_patch_fp = repair_patch_fps[-1] if repair_patch_fps else ""
                        repair_test_fps.append(cur_test_fp)
                        if cur_patch_fp:
                            repair_patch_fps.append(cur_patch_fp)
                        osc_p = detect_cycle_period(repair_patch_fps)
                        if osc_p:
                            try:
                                events_mod.get(root, cfg).emit(
                                    "patch_oscillation", period=osc_p,
                                    task=safety.redact(task)[:120])
                            except Exception:
                                pass
                            if tr2.backup_dir and tr2.backup_dir.is_dir():
                                restored = workspace.restore(root, tr2.backup_dir)
                                workspace.delete_created(root, tr2.backup_dir)
                                try:
                                    idx = index_mod.reindex_files(idx, list(restored), cfg)
                                except Exception:
                                    pass
                                if hasattr(agent, "invalidate_all"):
                                    agent.invalidate_all(reason="patch_oscillation")
                            break
                        if cur_test_fp == prev_test_fp and (not cur_patch_fp or cur_patch_fp == prev_patch_fp):
                            try:
                                events_mod.get(root, cfg).emit(
                                    "transition_stopped",
                                    reason="unchanged_test_failure",
                                    task=safety.redact(task)[:120])
                            except Exception:
                                pass
                            break
                    if not passed and prev_score is not None:
                        score = _svc._failure_score(output, use_diag)
                        if score > prev_score and tr2.backup_dir \
                                and tr2.backup_dir.is_dir():
                            restored = workspace.restore(root, tr2.backup_dir)
                            workspace.delete_created(root, tr2.backup_dir)
                            try:
                                idx = index_mod.reindex_files(
                                    idx, list(restored), cfg)
                            except Exception:
                                pass
                            if hasattr(agent, "invalidate_all"):
                                agent.invalidate_all(reason="rollback")
                            print(f"  [repair made the check worse "
                                  f"({prev_score} -> {score} problem(s)); "
                                  f"rolled back {len(restored)} file(s) from "
                                  f"{tr2.backup_dir.name} and stopped repairing]",
                                  file=sys.stderr)
                            workspace.log_event(
                                root, f"repair round made {check_label} worse "
                                      f"({prev_score} -> {score}); restored "
                                      f"{len(restored)} file(s)", "WARN")
                            break
                        prev_score = score
                    rounds -= 1

                if passed and lesson_seen and rounds < repair_rounds:
                    # This task's own repair rounds turned a failing check green:
                    # distill what it was into the lesson ledger, while the
                    # evidence is fresh. One line, mechanical, no LLM prose.
                    _svc._record_repair_lesson(root, cfg, [("verify", lesson_seen)])
                lesson_seen = ""
                # One observed run against the lesson effectiveness counters
                # (R5): a clean check counts as "avoided" for every live lesson,
                # a recurring failure kind as "recurred".
                kinds = set()
                for blob in verify_failures:
                    lesson = _svc.distill_repair_lesson(blob, "verify")
                    if lesson is not None:
                        kinds.add(lesson[0])
                _svc._note_lesson_run(root, cfg, kinds, task_lessons)

            if not passed:
                if dep_blocked:
                    dists = ", ".join(_svc.pip_name(m) for m in dep_blocked)
                    print(f"  [verification blocked by missing dependencies: "
                          f"{dists}]", file=sys.stderr)
                    workspace.log_event(
                        root, f"verify still failing (missing deps: {dists}): "
                              f"{check_label}", "ERROR")
                else:
                    print(f"  [verification still failing: {check_label}]",
                          file=sys.stderr)
                    workspace.log_event(
                        root, f"verify still failing: {check_label}", "ERROR")
                # BUG-1005: this undo_step used to live only in the else branch,
                # so a step that failed verify on a missing third-party package
                # skipped the green ratchet and left its wreckage in the tree --
                # exactly the poisoned baseline #20 exists to prevent. A step
                # that never verified is a failed step whatever blocked it.
                undo_step(attempted, task,
                          (f"verification blocked by missing dependencies: "
                           f"{', '.join(_svc.pip_name(m) for m in dep_blocked)}"
                           if dep_blocked else
                           f"verification still failing: {check_label}"), tr)
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue

            miss = _svc._evidence_failure(task, tr)
            if miss:
                outcome = procedural_rerun(task, tr, miss)
                if outcome == "rerun":
                    if adaptive_on:
                        undo_step(attempted, task,
                                  f"reconciling failed attempt before rerun: {miss}", tr)
                    elif (apply and not stop_on_fail and not verify
                          and tr.tests_ok is False and _task_requires_passing_tests(task)):
                        retry_edit = (task, agent, tr)
                    continue
                if outcome == "retire":
                    if adaptive_on:
                        undo_step(attempted, task,
                                  f"reconciling retired verification attempt: {miss}", tr)
                    failed += 1
                    _svc.mark_failed(
                        plan_path, task, notify=plan_changed)
                    repair_outcome.pop(task, None)
                    continue
                if offer_remediation(task, tr, miss):
                    continue        # the check stays unchecked; the repair
                                    # task runs next, then it retries
                # An applied edit is not evidence, even with the shell verify green.
                print(f"  [verification task failed: {miss} -- "
                      f"{'stopping' if stop_on_fail else 'skipping'}]",
                      file=sys.stderr)
                workspace.log_event(
                    root, f"verification task gathered no evidence: {miss}",
                    "ERROR")
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue

            if getattr(tr, "settled", tr.applied) and tr.changed:
                # Mark earlier notes stale so later tasks do not trust pre-edit
                # reports. Structured list, no reply prose: the model can re-read
                # a file, but tokens spent re-summarising the change are wasted.
                files = "\n".join(f"- {f}" for f in sorted(set(tr.changed)))
                context_notes.append(
                    f"### {task}\nFILES CHANGED:\n{files}\n"
                    "Earlier notes predate these writes; their line numbers and "
                    "defect descriptions may be stale -- re-read the current file "
                    "state before quoting it.")
                _svc._prune_notes(context_notes)   # run anchor + latest two

                if any(f.endswith((".html", ".htm", ".js", ".mjs", ".cjs"))
                       for f in tr.changed):
                    # Contract lint for web files (webcheck): a notice board,
                    # never a task failure -- regex-level checks can misread a
                    # dynamically built id, but the warnings land in the run log
                    # where a later task (or the user) can act on them.
                    try:
                        from .. import webcheck
                        notes = webcheck.run(root, tr.changed)[:8]
                    except Exception:
                        notes = []
                    for note in notes:
                        print(f"  [webcheck] {note}", file=sys.stderr)
                        workspace.log_event(root, f"webcheck: {note}", "WARN")

            bad_blocks = [r for r in tr.results if not r.ok]
            if bad_blocks and (ok_edits or tr.changed):
                # A partial application: the unapplied half is named here, in the
                # run log, and again in the finish line -- never silently. The
                # task is NOT ticked done over a half-applied batch: it gets ONE
                # retry to land the missing targets, and a second miss counts as
                # a failure (the plan marks it [!] instead of [x]).
                where = ", ".join(sorted({r.file for r in bad_blocks}))
                total = len(ok_edits) + len(bad_blocks)
                partial_tasks.append((task, len(ok_edits), len(bad_blocks)))
                print(f"  [partial edit: {len(bad_blocks)} of {total} block(s) "
                      f"did not apply ({where})]", file=sys.stderr)
                workspace.log_event(
                    root, f"partial edit on task '{task[:60]}': {len(bad_blocks)}"
                          f" of {total} block(s) did not apply ({where})", "WARN")
                tries = retried.get(task, 0)
                if task != _REMEDIATION_TITLE and tries < _MAX_TASK_RETRIES:
                    retried[task] = tries + 1
                    retry_note[:] = [
                        "### RETRY -- PART OF YOUR PREVIOUS EDIT DID NOT APPLY\n"
                        f"Your previous attempt applied {len(ok_edits)} block(s) "
                        f"but {len(bad_blocks)} did NOT land ({where}). The files "
                        "already written stay written; re-read their current "
                        f"state and emit ONLY the missing blocks for: {where}."]
                    print("  [partial edit -- retrying once to land the missing "
                          "block(s)]", file=sys.stderr)
                    workspace.log_event(
                        root, "partial edit: retrying once to land the missing "
                              "targets", "WARN")
                    continue
                # The retry (or a repair) still left blocks unapplied: fail it
                # instead of ticking it done.
                print("  [partial edit persisted after a retry -- marking the "
                      "task failed]", file=sys.stderr)
                workspace.log_event(
                    root, f"partial edit persisted after a retry on "
                          f"'{task[:60]}': marking failed", "ERROR")
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue

            # WP-8104: a task whose last gate round was RED, whose tests never
            # ran on an infrastructure stop, or whose check was retired
            # unlaunchable is UNVERIFIED -- never ticked done. A task that
            # explicitly requires passing tests cannot use the pre-existing
            # baseline exemption for its own required red suite.
            tests_required = _task_requires_passing_tests(
                task, getattr(agent, "requirements", None))
            tests_red = (tr.tests_ok is False
                         and (not tr.tests_preexisting_only or tests_required))
            infra_not_run = str(getattr(tr, "tests_infra", "") or "")
            gate_unverified = bool(tests_red or infra_not_run or check_unverified)

            if strict and (tests_red or any(not r.ok for r in tr.results)):
                # The work landed but is not clean: a failed edit block (a
                # partial application) or impacted tests still red after the
                # repair rounds. A purely pre-existing red suite (R2, BUG-220) is
                # not a task failure and stays a run-log note. Without --strict
                # this stays a run-log note.
                strict_bad = True
                workspace.log_event(root, "strict: a task applied edits but left "
                                    "failed blocks or failing tests", "ERROR")

            if gate_unverified:
                if tests_red and tests_required:
                    # This task's declared verification requires tests to pass:
                    # a red final suite is a failed task (nonzero exit), not a
                    # silently ticked done or soft-unverified item.
                    print("  [verification red: this task requires tests to "
                          "pass and the final suite is RED -- marking it "
                          "failed, not done; the files stay written]",
                          file=sys.stderr)
                    workspace.log_event(
                        root, f"required tests remain red on task "
                              f"'{task[:60]}': marking failed", "ERROR")
                    failed += 1
                    if stop_on_fail:
                        break
                    _svc.mark_failed(plan_path, task, notify=plan_changed)
                    continue
                # BUG-808 named the silence; WP-8104 removes the false done tick:
                # the plan box becomes [?] (unverified), not [x].
                red_tasks.append(task)
                if infra_not_run:
                    print(f"  [verification unverified: tests NOT RUN "
                          f"(infrastructure: {infra_not_run}) -- marking the task "
                          "unverified, not done; the files stay written]",
                          file=sys.stderr)
                elif tests_red:
                    print("  [verification red: the last gate round was RED -- "
                          "marking the task unverified, not done; the files stay "
                          "written, the checks did not pass]", file=sys.stderr)
                else:
                    print("  [verification unverified: the check could not "
                          "launch in this environment -- marking the task "
                          "unverified, not done]", file=sys.stderr)
                workspace.log_event(
                    root, f"verification unverified on task '{task[:60]}': "
                          + (f"tests NOT RUN (infrastructure: {infra_not_run})"
                             if infra_not_run else
                             "last gate round red" if tests_red else
                             "check retired unlaunchable"), "WARN")

            # WP-8103: even a settled task is refused the done tick when its only
            # product was a plan-file change, or when nothing actually landed.
            settle_ok, settle_why = _svc._settled_for_plan(
                tr, plan_rel)
            if not settle_ok:
                print(f"  [task not ticked done: {settle_why}]", file=sys.stderr)
                workspace.log_event(
                    root, f"task '{task[:60]}' not ticked done: {settle_why}",
                    "ERROR")
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue

            if not _can_publish_result(expected_attempt, publish_tr):
                if _svc._cancel_requested(cfg, client):
                    _svc._emit_run_cancelled(root, cfg, "publish", task=(task or "")[:200])
                    raise CancelledError("Stopped by user; result not published.")
                workspace.log_event(root, f"attempt fence skipped stale publication for '{task[:60]}'", "WARN")
                continue

            if gate_unverified:
                # WP-8104: [?] in the plan -- terminal like [!], but explicitly
                # NOT done. No green checkpoint either: the ratchet target stays
                # at the last VERIFIED-green step.
                _svc.mark_unverified(
                    plan_path, task, notify=plan_changed)
                workspace.log_event(
                    root, f"task unverified ({len(red_tasks)}): edits stand, "
                          "verification did not pass", "WARN")
                notify(task)
                continue

            abort_reason = _aborted_result_reason(tr)
            if abort_reason:
                print(f"  [task aborted/incomplete ({abort_reason[:160]}) -- "
                      "marking it failed, not done]", file=sys.stderr)
                workspace.log_event(
                    root, f"task '{task[:60]}' ended aborted/incomplete "
                          f"({abort_reason[:200]}); marking failed, not done",
                    "ERROR")
                failed += 1
                if stop_on_fail:
                    break
                _svc.mark_failed(plan_path, task, notify=plan_changed)
                continue

            mark_green(attempted, task)
            _svc.mark_done(plan_path, task, notify=plan_changed)
            done += 1
            workspace.log_event(root, f"task done ({done})")
            notify(task)

        _restore_task_caps()

        if verify and verify_final and not final_state["ran"] and attempted:
            # The run stopped before the last unchecked task (a cap, a time
            # limit, an early failure): the whole-goal check never came due
            # inside the loop, so pay for it once now, for the record. Repair
            # and exit-code responsibility after the loop stays with the
            # caller (auto's post-run verification pass).
            _refresh_step_budget()
            ok, out = _svc.run_verify(root, verify, cfg=cfg)
            cfg._verify_final_ran = True
            cfg._verify_final_ok = ok
            print(f"  [final-only check was not reached inside the loop; running "
                  f"`{verify}` once for the record: "
                  f"{'passed' if ok else 'FAILED'}]", file=sys.stderr)
            workspace.log_event(
                root, f"final-only verification for the record (the run stopped "
                      f"before the last task): "
                      f"{'passed' if ok else 'FAILED'}",
                "INFO" if ok else "ERROR")

        if ratchet_on:
            try:
                ratchet_mod.prune(
                    root, int(getattr(cfg, "auto_keep_checkpoints",
                                      ratchet_mod.DEFAULT_KEEP)))
            except Exception:
                pass
        # BUG-008: a run whose tasks ticked done while the verification gate was
        # RED is NOT a clean finish, yet the old tally said "0 failed" and exited
        # 0 with only a separate note. Surface the unverified count in the tally
        # itself so a CI wrapper reading the summary line can tell clean from
        # unverified at a glance.
        print("\n" + _auto_finish_tally(done, len(red_tasks), failed,
                                        rolled_back, strict_bad), file=sys.stderr)
        remaining = sum(1 for ln in _svc.read_plan(plan_path) if _is_unchecked(ln))
        if remaining:
            # Stopped with work outstanding (a cap, a time limit, or a failed
            # task): say how to resume.
            print(f"  [{remaining} task(s) are still unchecked in "
                  f"{plan_path.name}; rerun the same command to resume them"
                  + (", or add --keep-going to run through failures"
                     if failed and stop_on_fail else "")
                  + ".]", file=sys.stderr)
        workspace.log_event(root, f"auto loop finished: {done} done, "
                                  + (f"{len(red_tasks)} unverified (gate RED), "
                                     if red_tasks else "")
                                  + f"{failed} failed, {remaining} left"
                                  + (f", {rolled_back} rolled back"
                                     if rolled_back else "")
                                  + (", strict: unclean task(s)" if strict_bad
                                     else ""),
                            "ERROR" if failed or strict_bad else "INFO")
        if partial_tasks:
            # The reported defect was silence: say it plainly at the end too.
            print(f"  [{len(partial_tasks)} task(s) left edit blocks that did not "
                  f"apply -- see the 'partial edit' lines above and in "
                  f"{workspace.run_log_path(root).name} (run log)]",
                  file=sys.stderr)
            workspace.log_event(root, f"auto loop finished with "
                                      f"{len(partial_tasks)} partially applied "
                                      f"task(s)", "WARN")
        if red_tasks:
            # BUG-808: the finish line must be as loud about a red gate as it
            # is about a partial application. WP-8104: those tasks are marked
            # UNVERIFIED ([?]) now -- never ticked done over a red/unrun gate.
            print(f"  [{len(red_tasks)} task(s) marked UNVERIFIED ([?]) while "
                  f"the last verification gate was RED or tests did not run -- "
                  f"the checks did not pass; rerun the same command to keep "
                  f"repairing]", file=sys.stderr)
            workspace.log_event(root, f"auto loop finished with "
                                      f"{len(red_tasks)} verification-red "
                                      f"task(s)", "WARN")
        _svc._fire(cfg, root, "notification", message=f"pedacito auto finished: "
              f"{done} done"
              + (f", {len(red_tasks)} unverified (gate RED)" if red_tasks else "")
              + f", {failed} failed, {remaining} left"
              + (f", {rolled_back} step(s) rolled back to the last green "
                 f"checkpoint" if rolled_back else ""))
        # Exit-code contract is unchanged (BUG-008 surfaces the unverified count in
        # the summary, not a new default failure): --strict already exits 1 via
        # strict_bad; without it a red gate stays exit 0 but is labelled UNVERIFIED.
        # TUI-01/P3-01: a run that leaves tasks UNCHECKED (a cap, a time limit, or
        # a hard stop) is not a clean finish either -- exit non-zero so a caller
        # that watched for a "success" verdict cannot mistake stubs for done.
        return 0 if failed == 0 and not strict_bad and remaining == 0 else 1


def run_loop(root: Path, cfg, client, idx, plan_path: Path, *,
             apply: bool = True, verify: str = "", repair_rounds: int = 2,
             max_tasks: int = 0, max_minutes: int = 0,
             stop_on_fail: bool = True,
             answer_system: str | None = None, auto_install: bool = False,
             goal: str = "", on_task=None, strict: bool = False,
             verify_final: bool = False, validate_plan: bool = True,
             pinned: list | None = None) -> int:
    """Run the Ralph loop until the plan is empty (or a cap/stop is hit).

    Backwards-compatible entry point that delegates to :class:`RunCoordinator`.
    """
    return RunCoordinator(
        root, cfg, client, idx, plan_path,
        apply=apply, verify=verify, repair_rounds=repair_rounds,
        max_tasks=max_tasks, max_minutes=max_minutes,
        stop_on_fail=stop_on_fail, answer_system=answer_system,
        auto_install=auto_install, goal=goal, on_task=on_task,
        strict=strict, verify_final=verify_final, validate_plan=validate_plan,
        pinned=pinned).run()


__all__ = [
    "PhaseState",
    "RunCoordinator",
    "run_loop",
]


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("_build_procedural_retry_note", _build_procedural_retry_note)
_svc.register("_cancel_requested", _cancel_requested)
_svc.register("_capture_contract_baseline", _capture_contract_baseline)
_svc.register("_capture_frontend_baseline", _capture_frontend_baseline)
_svc.register("_capture_lang_baseline", _capture_lang_baseline)
_svc.register("_capture_static_baseline", _capture_static_baseline)
_svc.register("_clip_report", _clip_report)
_svc.register("_conditional_repair_miss", _conditional_repair_miss)
_svc.register("_conditional_repair_satisfied", _conditional_repair_satisfied)
_svc.register("_declares_incomplete", _declares_incomplete)
_svc.register("_emit_run_cancelled", _emit_run_cancelled)
_svc.register("_environment_blocker_reason", _environment_blocker_reason)
_svc.register("_evidence_failure", _evidence_failure)
_svc.register("_evidence_hint", _evidence_hint)
_svc.register("_evidence_miss_is_procedural", _evidence_miss_is_procedural)
_svc.register("_failure_score", _failure_score)
_svc.register("_fire", _fire)
_svc.register("_frontend_enabled", _frontend_enabled)
_svc.register("_injected_lessons", _injected_lessons)
_svc.register("_is_conditional_repair_task", _is_conditional_repair_task)
_svc.register("_is_investigation_task", _is_investigation_task)
_svc.register("_is_noop", _is_noop)
_svc.register("_is_noop_verify_item", _is_noop_verify_item)
_svc.register("_is_unchecked", _is_unchecked)
_svc.register("_is_verification_task", _is_verification_task)
_svc.register("_lint_plan_titles", _lint_plan_titles)
_svc.register("_new_contract_errors", _new_contract_errors)
_svc.register("_new_frontend_errors", _new_frontend_errors)
_svc.register("_new_static_errors", _new_static_errors)
_svc.register("_noop_verify_already_green", _noop_verify_already_green)
_svc.register("_note_lesson_run", _note_lesson_run)
_svc.register("_policy_denied", _policy_denied)
_svc.register("_prune_notes", _prune_notes)
_svc.register("_record_repair_lesson", _record_repair_lesson)
_svc.register("_settled_for_plan", _settled_for_plan)
_svc.register("_specialist_route", _specialist_route)
_svc.register("_used_live_evidence", _used_live_evidence)
_svc.register("_verify_unlaunchable", _verify_unlaunchable)
_svc.register("distill_repair_lesson", distill_repair_lesson)
_svc.register("emit_plan_updated", emit_plan_updated)
_svc.register("ensure_run_budget", ensure_run_budget)
_svc.register("refresh_task_run_budget", refresh_task_run_budget)
_svc.register("insert_task_before", insert_task_before)
_svc.register("install_modules", install_modules)
_svc.register("mark_done", mark_done)
_svc.register("mark_failed", mark_failed)
_svc.register("mark_unverified", mark_unverified)
_svc.register("missing_modules", missing_modules)
_svc.register("next_task", next_task)
_svc.register("pip_name", pip_name)
_svc.register("read_plan", read_plan)
_svc.register("reopen_failed", reopen_failed)
_svc.register("run_investigation_task", run_investigation_task)
_svc.register("run_task", run_task)
_svc.register("run_verify", run_verify)
