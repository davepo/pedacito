"""Bounded repair / continuation / already-applied phase (WP-8202a).

This phase owns the one-shot corrective-retry notes and the retry ceiling used
by the outer loop's repair ladder. The heavy repair machinery itself stays in
the existing :mod:`pedacito.loop.repair` module, which these notes only
complement with prompt text for the ``run_loop`` driver.
"""

from __future__ import annotations

# Corrective re-runs are one-shot: a second identical failure is a verdict,
# not a transient. Each keeps the task unchecked so the next iteration picks
# it up again, with a one-shot note appended to its prompt.
_MAX_TASK_RETRIES = 1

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
]
