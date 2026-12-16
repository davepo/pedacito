"""Bounded repair / continuation / already-applied phase (WP-8202a / WP-9312).

This phase owns the one-shot corrective-retry notes, the retry ceiling used by
the outer loop's repair ladder, and the v0.9.3 7-class failure taxonomy &
bounded recovery specifications. The heavy repair machinery itself stays in the
existing :mod:`pedacito.loop.repair` module, which these notes and
classification primitives complement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Corrective re-runs are one-shot: a second identical failure is a verdict,
# not a transient. Each keeps the task unchecked so the next iteration picks
# it up again, with a one-shot note appended to its prompt.
_MAX_TASK_RETRIES = 1

# ---------------------------------------------------------------------------
# WP-9312: 7-Class Failure Taxonomy & Bounded Recovery
# ---------------------------------------------------------------------------
FAILURE_CLASSES: tuple[str, ...] = (
    "invalid_edit_format",
    "missing_evidence",
    "wrong_assumption",
    "implementation_failure",
    "pre_existing_failure",
    "environment_fault",
    "model_limitation",
)

BOUNDED_ACTIONS: tuple[str, ...] = (
    "re_read",
    "narrow",
    "reproduce",
    "change_strategy",
    "preserve",
    "ask",
    "restore",
)

ALLOWED_ACTIONS_BY_CLASS: dict[str, tuple[str, ...]] = {
    "invalid_edit_format": ("re_read", "narrow"),
    "missing_evidence": ("re_read",),
    "wrong_assumption": ("reproduce", "change_strategy"),
    "implementation_failure": ("narrow",),
    "pre_existing_failure": ("reproduce", "preserve"),
    "environment_fault": ("ask", "restore"),
    "model_limitation": ("change_strategy", "ask"),
}


@dataclass(frozen=True)
class FailureClassification:
    """Structured failure taxonomy verdict for bounded recovery (WP-9312)."""

    failure_class: str
    bounded_action: str
    reason: str
    preserve_partial: bool
    external_edits_safe: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_class": self.failure_class,
            "bounded_action": self.bounded_action,
            "reason": self.reason,
            "preserve_partial": self.preserve_partial,
            "external_edits_safe": self.external_edits_safe,
        }


_BOUNDED_GUIDANCE_BY_CLASS: dict[str, dict[str, str]] = {
    "invalid_edit_format": {
        "re_read": (
            "BOUNDED RECOVERY (invalid_edit_format -> re_read): Re-read the exact "
            "target span from disk before emitting any SEARCH/REPLACE block. "
            "Never blindly retry the same block; preserve all valid partial edits."
        ),
        "narrow": (
            "BOUNDED RECOVERY (invalid_edit_format -> narrow): Narrow the edit to "
            "the exact failing hunk with unique surrounding context lines. "
            "Preserve all already-applied valid edits."
        ),
    },
    "missing_evidence": {
        "re_read": (
            "BOUNDED RECOVERY (missing_evidence -> re_read): Gather the missing "
            "file or symbol evidence by reading the referenced target lines before "
            "proposing or confirming changes."
        ),
    },
    "wrong_assumption": {
        "reproduce": (
            "BOUNDED RECOVERY (wrong_assumption -> reproduce): Reproduce the "
            "failing behavior or contract mismatch concretely before editing "
            "again; do not repeat the disproven assumption."
        ),
        "change_strategy": (
            "BOUNDED RECOVERY (wrong_assumption -> change_strategy): The prior "
            "interface or design assumption failed. Change strategy to align with "
            "the real contract/callers; do not patch around the mismatch."
        ),
    },
    "implementation_failure": {
        "narrow": (
            "BOUNDED RECOVERY (implementation_failure -> narrow): Perform a "
            "targeted, minimal repair on the failing code path only, preserving "
            "existing valid partial work and leaving unrelated or external edits untouched."
        ),
    },
    "pre_existing_failure": {
        "reproduce": (
            "BOUNDED RECOVERY (pre_existing_failure -> reproduce): Isolate the "
            "pre-existing baseline failures and verify they predate this task; "
            "never misattribute baseline red tests to the current edits."
        ),
        "preserve": (
            "BOUNDED RECOVERY (pre_existing_failure -> preserve): All observed "
            "failures match the pre-edit baseline. Preserve valid task edits and "
            "isolate baseline red tests without rewriting unrelated code."
        ),
    },
    "environment_fault": {
        "ask": (
            "BOUNDED RECOVERY (environment_fault -> ask): Fail closed on an "
            "environment, permission, missing-tool, or server fault. Surface the "
            "exact blocker for operator resolution; do not edit source code to work around it."
        ),
        "restore": (
            "BOUNDED RECOVERY (environment_fault -> restore): Fail closed after "
            "an environment/I/O fault and restore the workspace to a clean state "
            "without clobbering external edits."
        ),
    },
    "model_limitation": {
        "change_strategy": (
            "BOUNDED RECOVERY (model_limitation -> change_strategy): A context or "
            "output limit was reached. Switch to a smaller, decomposed strategy "
            "preserving valid partial work."
        ),
        "ask": (
            "BOUNDED RECOVERY (model_limitation -> ask): Capability or budget "
            "limit reached. Stop blind retries, preserve valid partial work, and "
            "escalate or ask for guidance."
        ),
    },
}


def should_attempt_repair(classification: FailureClassification) -> bool:
    """True when bounded model code repair is appropriate for `classification`.

    Environment faults and pre-existing baseline failures never enter blind
    code repair; model limitations routed to ``ask`` escalate instead of
    looping locally.
    """
    if classification.failure_class in ("environment_fault", "pre_existing_failure"):
        return False
    if (classification.failure_class == "model_limitation"
            and classification.bounded_action == "ask"):
        return False
    return True


def bounded_recovery_note(classification: FailureClassification) -> str:
    """Return bounded, class-specific recovery instructions for repair prompts."""
    by_action = _BOUNDED_GUIDANCE_BY_CLASS.get(classification.failure_class, {})
    note = by_action.get(classification.bounded_action)
    if note:
        return f"\n\n{note}\nReason: {classification.reason}"
    return (
        f"\n\nBOUNDED RECOVERY ({classification.failure_class} -> "
        f"{classification.bounded_action}): {classification.reason}"
    )


def classify_failure_v2(
    findings=None,
    test_output: str = "",
    baseline_failures=None,
    env_error: Any = "",
    edit_errors=None,
    cfg=None,
) -> FailureClassification:
    """Classify a repair/verification failure into the 7 canonical classes."""
    from ..repair import classify_failure_v2 as _classify_impl

    return _classify_impl(
        findings=findings,
        test_output=test_output,
        baseline_failures=baseline_failures,
        env_error=env_error,
        edit_errors=edit_errors,
        cfg=cfg,
    )

# An empty report over gathered evidence is a report-writer flake (e.g. a
# thinking runaway), not a product verdict.
_EMPTY_REPORT_RETRY_NOTE = (
    "### RETRY -- THE PREVIOUS ATTEMPT'S REPORT CAME BACK EMPTY\n"
    "This exact verification already ran once: its lookup phase completed "
    "(the app WAS driven and evidence WAS gathered), but the final answer "
    "phase returned no prose at all -- a model hiccup, not a verdict and "
    "not your fault. Gather the evidence again the same way, then WRITE "
    "THE REPORT: the observations with their exact numbers, any caveats, "
    "and the final VERDICT: PASSED/FAILED line.")

_INCOMPLETE_RETRY_NOTE = (
    "### RETRY -- THE PREVIOUS ATTEMPT DID NOT DO THE WORK\n"
    "This exact task was already attempted and ended with ZERO changes "
    "applied; its reply described what a future attempt would need instead "
    "of doing it. There is no future attempt after this one. The lookup "
    "phase has the full toolset: `read` opens any file in the project, "
    "`grep` finds references, and `run` executes a command directly (a test "
    "runner, `python`, or an app launcher). When allow_write is on, "
    "`move`/`write`/`delete` change files too. Spend this attempt's lookups "
    "on the task's actual work and finish it. If -- and only if -- the work "
    "is genuinely already complete, or genuinely impossible, say exactly "
    "that as your first line, with the evidence or the exact blocker.")

_NOOP_EDIT_RETRY_NOTE = (
    "### RETRY -- THE PREVIOUS ATTEMPT'S EDIT BLOCKS WERE NO-OPS\n"
    "This exact task was already attempted and every edit block it emitted "
    "had identical SEARCH and REPLACE text (a null edit), so nothing was "
    "written. That is not a way to finish the task. Do the work now. To move "
    "a file, emit a rename pair: one empty-SEARCH creation block for the NEW "
    "path, plus one block for the OLD path whose SEARCH quotes a few real "
    "lines and whose REPLACE is empty. Never retype the file's contents. If "
    "the task is genuinely already complete, write exactly "
    "`No changes: <reason>` as your first line and emit no blocks.")

_NOOP_EDIT_RETRY_NOTE_MOVE = (
    "### RETRY -- THE PREVIOUS ATTEMPT'S EDIT BLOCKS WERE NO-OPS\n"
    "This exact task was already attempted and every edit block it emitted "
    "had identical SEARCH and REPLACE text (a null edit), so nothing was "
    "written. That is not a way to finish the task. Do the work now. A file "
    "move has two supported forms: the gather `move` action (`file` = old "
    "path, `to` = new path), or a rename pair of edit blocks -- one "
    "empty-SEARCH creation block for the NEW path, plus one block for the OLD "
    "path whose SEARCH quotes a few real lines and whose REPLACE is empty. "
    "Never retype the file's contents. If the task is genuinely already "
    "complete, write exactly `No changes: <reason>` as your first line and "
    "emit no blocks.")

_NOOP_EVIDENCE_RETRY_NOTE = (
    "### RETRY -- THE PREVIOUS ATTEMPT CLAIMED 'ALREADY COMPLETE' WITH NO "
    "EVIDENCE\n"
    "This exact task was already attempted and answered that the work was "
    "already done -- without editing anything AND without reading the code "
    "the task names. A completion claim is only as good as the evidence "
    "behind it. Look up the task's actual targets now (read the file or "
    "function it names), then either do the work or -- only if the code you "
    "READ proves it -- write exactly `No changes: <reason>` as your first "
    "line, citing what you read.")

_CREATE_FILE_RETRY_NOTE = (
    "### RETRY -- THE FILE YOU TRIED TO EDIT DOES NOT EXIST YET\n"
    "This task asks to CREATE a new file, but your previous attempt emitted "
    "a normal SEARCH/REPLACE block against a path that does not exist yet, "
    "so nothing was written. A brand-new file is created with an EMPTY "
    "SEARCH section (nothing between `<<<<<<< SEARCH` and `=======`), with "
    "the full file contents in REPLACE -- or with the `write` tool. Never "
    "fabricate SEARCH text for a path that does not exist yet. Emit the "
    "empty-SEARCH creation block (or `write`) now.")

__all__ = [
    "_MAX_TASK_RETRIES",
    "_EMPTY_REPORT_RETRY_NOTE",
    "_INCOMPLETE_RETRY_NOTE",
    "_NOOP_EDIT_RETRY_NOTE",
    "_NOOP_EDIT_RETRY_NOTE_MOVE",
    "_NOOP_EVIDENCE_RETRY_NOTE",
    "_CREATE_FILE_RETRY_NOTE",
    "FAILURE_CLASSES",
    "BOUNDED_ACTIONS",
    "ALLOWED_ACTIONS_BY_CLASS",
    "FailureClassification",
    "should_attempt_repair",
    "bounded_recovery_note",
    "classify_failure_v2",
]
