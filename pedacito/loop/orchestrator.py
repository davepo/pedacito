"""Backwards-compatible facade for the decomposed outer loop (WP-8202a).

This module used to hold the whole outer-loop monolith (~4,300 lines). It now
re-exports the same public and private symbols -- preserved byte-for-byte --
from the :mod:`pedacito.loop.coordinator` and the five phase modules under
:mod:`pedacito.loop.phases`. ``run_loop`` delegates to ``RunCoordinator`` and
``_run_task_once`` / ``run_task`` live in the ``execute_step`` phase.

Every name below keeps its original spelling (redundant ``as`` aliases) so that
``pedacito.loop`` and any test that monkeypatches
``pedacito.loop.orchestrator.<name>`` resolve the exact same object.
"""

from __future__ import annotations

from .coordinator import (
    PhaseState as PhaseState,
    RunCoordinator as RunCoordinator,
    run_loop as run_loop,
)

from .phases.prepare import (
    _bind_task_checkpoints as _bind_task_checkpoints,
    _restore_backups as _restore_backups,
    _rollback_attempt as _rollback_attempt,
    ensure_run_budget as ensure_run_budget,
    resolve_wall_clock_deadline as resolve_wall_clock_deadline,
)

from .phases.finalize import (
    _auto_finish_tally as _auto_finish_tally,
    _settled_for_plan as _settled_for_plan,
    maybe_run_critic as maybe_run_critic,
)

from .phases.repair import (
    _EMPTY_REPORT_RETRY_NOTE as _EMPTY_REPORT_RETRY_NOTE,
    _INCOMPLETE_RETRY_NOTE as _INCOMPLETE_RETRY_NOTE,
    _MAX_TASK_RETRIES as _MAX_TASK_RETRIES,
    _NOOP_EDIT_RETRY_NOTE as _NOOP_EDIT_RETRY_NOTE,
    _NOOP_EDIT_RETRY_NOTE_MOVE as _NOOP_EDIT_RETRY_NOTE_MOVE,
    _NOOP_EVIDENCE_RETRY_NOTE as _NOOP_EVIDENCE_RETRY_NOTE,
)

from .phases.verify import (
    INVESTIGATE_SYSTEM as INVESTIGATE_SYSTEM,
    _DISABLED_TOOL_BLOCKER_RES as _DISABLED_TOOL_BLOCKER_RES,
    _EDIT_BLOCK_MARK_RE as _EDIT_BLOCK_MARK_RE,
    _EDIT_REFUSAL_HEAD_RE as _EDIT_REFUSAL_HEAD_RE,
    _EVIDENCE_WORDS as _EVIDENCE_WORDS,
    _FILE_NOT_FOUND_RE as _FILE_NOT_FOUND_RE,
    _INCOMPLETE_RES as _INCOMPLETE_RES,
    _INCOMPLETE_VERBS as _INCOMPLETE_VERBS,
    _LAUNCH_CONTEXT_RE as _LAUNCH_CONTEXT_RE,
    _LIVE_STEP as _LIVE_STEP,
    _LIVE_TITLE as _LIVE_TITLE,
    _MISSING_BINARY_BLOCKER_RES as _MISSING_BINARY_BLOCKER_RES,
    _NOOP_PHRASES as _NOOP_PHRASES,
    _NOOP_VERIFY_PREFIXES as _NOOP_VERIFY_PREFIXES,
    _PRIOR_ATTEMPT_RE as _PRIOR_ATTEMPT_RE,
    _PROMISE_HEAD_RE as _PROMISE_HEAD_RE,
    _PRONOUN_START_RE as _PRONOUN_START_RE,
    _REPORT_BUDGET as _REPORT_BUDGET,
    _REPORT_EVIDENCE_RE as _REPORT_EVIDENCE_RE,
    _TOOL_SYNTAX as _TOOL_SYNTAX,
    _UNVERIFIED_PHRASES as _UNVERIFIED_PHRASES,
    _UNVERIFIED_RES as _UNVERIFIED_RES,
    _VERDICT_BRIEF as _VERDICT_BRIEF,
    _VERDICT_RE as _VERDICT_RE,
    _VERIFY_RETRY_NOTE as _VERIFY_RETRY_NOTE,
    _VERIFY_WORDS as _VERIFY_WORDS,
    _VISUAL_ACTIONS as _VISUAL_ACTIONS,
    _VISUAL_RETRY_NOTE as _VISUAL_RETRY_NOTE,
    _VISUAL_STEP as _VISUAL_STEP,
    _VISUAL_TITLE as _VISUAL_TITLE,
    _build_procedural_retry_note as _build_procedural_retry_note,
    _clip_report as _clip_report,
    _declares_incomplete as _declares_incomplete,
    _edit_refusal_head as _edit_refusal_head,
    _environment_blocker_reason as _environment_blocker_reason,
    _enabled_live_tools as _enabled_live_tools,
    _evidence_failure as _evidence_failure,
    _evidence_hint as _evidence_hint,
    _evidence_miss_is_procedural as _evidence_miss_is_procedural,
    _is_noop as _is_noop,
    _is_noop_verify_item as _is_noop_verify_item,
    _is_verification_task as _is_verification_task,
    _live_kinds_of as _live_kinds_of,
    _looks_like_tool_calls_only as _looks_like_tool_calls_only,
    _looks_like_unexecuted_promise as _looks_like_unexecuted_promise,
    _needs_live_evidence as _needs_live_evidence,
    _needs_visual_evidence as _needs_visual_evidence,
    _noop_verify_already_green as _noop_verify_already_green,
    _normalized_reply as _normalized_reply,
    _observed_the_app as _observed_the_app,
    _prose_collapse as _prose_collapse,
    _reply_says_unverified as _reply_says_unverified,
    _report_prose as _report_prose,
    _strip_prior_attempt_prose as _strip_prior_attempt_prose,
    _structured_files as _structured_files,
    _unusable_report as _unusable_report,
    _used_live_evidence as _used_live_evidence,
    _used_visual_evidence as _used_visual_evidence,
    _verdict_of as _verdict_of,
    install_modules as install_modules,
)

from .phases.execute_step import (
    _EDIT_INTENT_RE as _EDIT_INTENT_RE,
    _FILEPATH_EQ_PARAM_RE as _FILEPATH_EQ_PARAM_RE,
    _FILEPATH_PARAM_RE as _FILEPATH_PARAM_RE,
    _FILEPATH_TAG_RE as _FILEPATH_TAG_RE,
    _INFORMATIONAL_TASK_RE as _INFORMATIONAL_TASK_RE,
    _INTERLEAVED_CALL_FLOOR as _INTERLEAVED_CALL_FLOOR,
    _INTERLEAVED_LIVE_TOOLS as _INTERLEAVED_LIVE_TOOLS,
    _MAX_EXTRA_CHARS as _MAX_EXTRA_CHARS,
    _MAX_FILE_CHARS as _MAX_FILE_CHARS,
    _MAX_RECOVERY_FILES as _MAX_RECOVERY_FILES,
    _MAX_RECOVERY_ROUNDS as _MAX_RECOVERY_ROUNDS,
    _NO_EDIT_TASK_RE as _NO_EDIT_TASK_RE,
    _READ_BLOCK_RE as _READ_BLOCK_RE,
    _READ_INVOKE_RE as _READ_INVOKE_RE,
    _READ_TOOLCALL_RE as _READ_TOOLCALL_RE,
    _TOOLCALL_IS_READ_RE as _TOOLCALL_IS_READ_RE,
    _emit_model_swap as _emit_model_swap,
    _enforce_unified_escalation as _enforce_unified_escalation,
    _file_param as _file_param,
    _honour_reads as _honour_reads,
    _interleaved_steps as _interleaved_steps,
    _policy_denied as _policy_denied,
    _read_requests as _read_requests,
    _recover_no_edit_reply as _recover_no_edit_reply,
    _report as _report,
    _review as _review,
    _run_interleaved_task as _run_interleaved_task,
    _run_ladder as _run_ladder,
    _run_ladder_inner as _run_ladder_inner,
    _run_task_once as _run_task_once,
    _specialist_route as _specialist_route,
    _specialist_zero_edit_fallback as _specialist_zero_edit_fallback,
    run_investigation_task as run_investigation_task,
    run_task as run_task,
)


__all__ = [
    "PhaseState",
    "RunCoordinator",
    "run_loop",
    "run_task",
    "_run_task_once",
    "_run_ladder",
    "_run_ladder_inner",
    "_run_interleaved_task",
    "run_investigation_task",
    "ensure_run_budget",
    "resolve_wall_clock_deadline",
    "install_modules",
]
