"""Outer loop orchestration: run_task, _run_task_once, _run_ladder, _run_interleaved_task, run_investigation_task, run_loop."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from .. import checkpoint_gc
from .. import checkpoints as checkpoints_mod
from .. import diagnostics, events as events_mod
from .. import index as index_mod
from .. import ratchet as ratchet_mod
from .. import review as review_mod
from .. import security as security_mod
from .. import safety
from .. import todo as todo_mod
from .. import tools as tools_mod
from .. import fileio, trajectories, workspace
from ..edits import Result, parse_edits
from ..llm import CancelledError, CircuitOpenError, LLMError
from .planner import (
    _REMEDIATION_TITLE,
    _hybrid_evict,
    _hybrid_finish,
    _hybrid_stage1,
    _is_investigation_task,
    _is_unchecked,
    _lint_plan_titles,
    _prune_notes,
    emit_plan_updated,
    hybrid_active,
    insert_task_before,
    mark_done,
    mark_failed,
    mark_unverified,
    next_task,
    read_plan,
)
from .repair import (
    _post_edit_tests,
    _record_repair_lesson,
    _injected_lessons,
    _note_baseline_lesson_run,
    _note_lesson_run,
    distill_repair_lesson,
)
from .types import (
    TaskResult,
    _cancel_requested,
    _checkpoint_task,
    _emit_run_cancelled,
    _fire,
    _journal_append,
    _journal_close,
    _journal_open,
    _loop_attr,
    _recover_atomic,
    _snapshot_stats,
    _suggest_escalation,
    _task_stats,
    _task_title,
    _transport_outage,
    fileio_norm,
    safe_text,
)
from .verify import (
    _capture_contract_baseline,
    _capture_dom_baseline,
    _capture_frontend_baseline,
    _capture_lang_baseline,
    _capture_static_baseline,
    _failure_score,
    _frontend_enabled,
    _infer_task_checks,
    _lang_gates_enabled,
    _lsp_gate_begin,
    _lsp_gate_settle,
    _new_contract_errors,
    _new_frontend_errors,
    _new_static_errors,
    _post_edit_lint_incremental,
    _run_tests,
    _restore_task_checks,
    _strip_carried_context,  # noqa: F401 -- kept available to loop callers
    _static_enabled,
    _test_run_consent,
    _verify_unlaunchable,
    missing_modules,
    pip_name,
    run_verify,
)


_NOOP_PHRASES = (
    "no change", "nothing to", "nothing needs", "already ", "no edit",
    "no code change", "no code edit", "leave as", "as-is",
)

def _is_noop(reply: str) -> bool:
    """True when a zero-edit reply says there is nothing to do (the work is
    already complete). Only consulted when NO edit applied."""
    low = (reply or "").lower()
    return any(p in low for p in _NOOP_PHRASES)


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


def _structured_files(reply: str) -> list[str]:
    """The normalised file paths a structured-mode reply touches (from its
    intents and edits); [] when it is not a strict structured object. Used for
    the pre_edit hook and test baselines without a legacy `parse_edits` pass."""
    try:
        from ..edits import parse_structured_reply
        intents, edits = parse_structured_reply(reply or "")
    except Exception:
        return []
    return sorted({e.file for e in edits if e.file}
                  | {i.file for i in intents if i.file})


def _normalized_reply(reply: str) -> str:
    """Lowercase with apostrophe styles folded to ASCII, so refusal/incomplete
    phrasing matches whatever quoting came back. Local servers sometimes
    double-encode UTF-8, turning U+2019 into "â" plus stray characters."""
    return ((reply or "").lower()
            .replace("\u2019", "'")
            .replace("â\u20ac\u2122", "'")
            .replace("â\x80\x99", "'")
            .replace("â", "'"))


# A reply that OPENS by declaring it made no edit ("No edit.", "No edits were
# made:", "I did not edit any file"). Narrow on purpose: the caller DISCARDS
# the edit blocks of such a reply. A qualified sentence ("No changes were
# needed in main.js; I fixed index.html instead.") is not a refusal.
_EDIT_REFUSAL_HEAD_RE = re.compile(
    r"^(?:[#*\-\s]*)"
    r"(?:no\s+(?:edits?|changes?|code\s+changes?)"
    r"(?:\s+were\s+(?:made|applied|needed|necessary|required))?[\s]*[.:!\r\n]"
    r"|i\s+(?:did\s+not|didn't|won't|will\s+not)\s+"
    r"(?:\w+\s+){0,2}?(?:edit|apply|make|emit|write)\b)")


def _edit_refusal_head(reply: str) -> str:
    """The matched refusal phrase when a reply opens by declaring it made no
    edit; "" otherwise. Checked against the normalized first 200 chars."""
    m = _EDIT_REFUSAL_HEAD_RE.match(
        _normalized_reply(reply or "").strip()[:200])
    return m.group(0).strip() if m else ""


# Zero-edit replies that DECLARE THE WORK NOT DONE ("I can't safely emit the
# move blocks yet ... to continue, the files must be read"), as opposed to
# _is_noop's "nothing to do". Matched on _normalized_reply.
_INCOMPLETE_VERBS = (r"(?:emit|apply|make|produce|write|complete|finish|move|"
                     r"create|edit|proceed|continue|do)\b")
_INCOMPLETE_RES = (
    re.compile(r"\bcan(?:not|'t)\s+(?:\w+\s+){0,3}?" + _INCOMPLETE_VERBS),
    re.compile(r"\bunable to\s+(?:\w+\s+){0,3}?" + _INCOMPLETE_VERBS),
    re.compile(r"\bto continue\b"),
    re.compile(r"\bremaining work\b"),
    re.compile(r"\bmust(?:\s+first)?\s+be\s+(?:read|done|made)\b"),
    re.compile(r"\bhave(?:n't| not)\s+(?:yet\s+)?"
               r"(?:read|made|applied|done|finished|emitted)\b"),
    re.compile(r"\bwon't guess\b"),
    re.compile(r"\bnot yet been\s+"
               r"(?:done|made|applied|performed|completed|moved)\b"),
    re.compile(r"\bwill need to be\b"),
)


def _declares_incomplete(reply: str) -> bool:
    """True when a zero-edit reply says the task is NOT done and could not be
    completed now. Such a reply is an incomplete task, never a no-op: the loop
    retries it once and fails it on a second deferral. Repair tasks are exempt
    at the call site (refusing to edit is a sanctioned repair outcome)."""
    low = _normalized_reply(reply)
    return any(r.search(low) for r in _INCOMPLETE_RES)


# Outcome-negative patterns for verification reports. Deliberately NOT
# matched: a bare "not ... confirmed" or a be-verb form ("is not yet
# confirmed"): honest reports list what they could not confirm as diligence
# while still confirming the asked-about symptoms. Inability verbs and the
# verify family are the unambiguous signals.
_UNVERIFIED_RES = (
    # Inability, tolerating up to 4 intervening words and a hyphenated verb:
    # "could not visually verify", "can't produce a live visual verification".
    # Both ' and \u2019 are accepted.
    re.compile(r"\b(?:can(?:not|['\u2019]t)|could(?: not|n['\u2019]t)|"
               r"unable to|failed to|impossible to)\s+"
               r"(?:[\w-]+\s+){0,4}?[\w-]*(?:verif|confirm)"),
    # The verdict itself: "verification failed", "the verify step fails".
    re.compile(r"\bverif\w*\s+(?:failed|fails)\b"),
    # "verification did not pass/succeed".
    re.compile(r"\bverif\w*\s+(?:did|does)\s*(?:not|n['\u2019]t)\s+"
               r"(?:pass|succeed|verify|confirm|hold)"),
    # "not visually verified", "not directly verified" -- the verify family
    # only; a bare "not confirmed" is too common in honest caveat prose.
    re.compile(r"\bnot\s+(?:\w+\s+){0,2}?verif(?:y|ied|ies|ying)\b"),
    # "no live run/verification/visual evidence".
    re.compile(r"\bno\s+live\s+(?:run|verification|visual|evidence)"),
    # "Still unknown: whether the sprites render": the report names the
    # task's own claim as unknown. The `whether` window with a 40-char leash
    # separates that from a passing caveat ("Still unknown: direct
    # confirmation from index.html ..."). Pessimistic on purpose.
    re.compile(r"\bstill unknown\b[^.\n]{0,40}?\bwhether\b"),
)


# A PASSED verdict is phrase-matched against the report with prior-attempt
# sentences stripped: retry flows narrate earlier failures ("the previous
# failure ... could not confirm X"), which must not read as a present
# confession. A sentence is historical when it attributes something to a
# prior attempt or continues a dropped sentence as a pronoun ("It did not
# count ... so it could not confirm ..."). Present-tense first-person
# confessions carry no attribution and survive.
_PRIOR_ATTEMPT_RE = re.compile(
    r"\b(?:"
    r"(?:earlier|previous|prior|first|initial|last|original)\s+"
    r"(?:\w+\s+){0,2}?"
    r"(?:attempt|attempts|try|eval|evals|run|runs|session|sessions|"
    r"check|checks|verification|failure|failures|report|reports|"
    r"response|round|measurement|measurements|scan|scans|profile|profiles)"
    r"|previously|initially|originally|before this|in the past|at first"
    r"|attempt(?:s)? (?:1|one)"
    r")\b",
    re.IGNORECASE)
_PRONOUN_START_RE = re.compile(
    r"^[\s\-*\u2022\d.)]*\b(it|its|it['\u2019]s|this|that|these|those|"
    r"they|them|their|there|the same|said|which|both)\b", re.IGNORECASE)


def _strip_prior_attempt_prose(reply: str) -> str:
    """The report minus sentences describing PRIOR attempts.

    Deliberately over-eager on pronoun continuations: dropping a harmless
    sentence costs nothing (the matcher only looks for negatives). Sentences
    are rejoined with newlines so pruning cannot glue two kept fragments into
    an accidental confession phrase."""
    sentences = re.split(r"(?<=[.!?\n])\s+", reply or "")
    kept, prev_dropped = [], False
    for s in sentences:
        if not s.strip():
            continue
        historical = bool(_PRIOR_ATTEMPT_RE.search(s))
        if not historical and prev_dropped and _PRONOUN_START_RE.match(s):
            historical = True          # "It did not count ... could not ..."
        if historical:
            prev_dropped = True
            continue
        prev_dropped = False
        kept.append(s)
    return "\n".join(kept)


# Substrings not covered by _UNVERIFIED_RES.
_UNVERIFIED_PHRASES = (
    "can't launch the browser", "cannot launch the browser",
    "could not launch the browser", "unable to launch the browser",
    "can't run the game", "cannot run the game", "could not run the game",
    "without running the", "without a live run",
    "did not run the", "didn't run the", "never ran the",
)


def _reply_says_unverified(reply: str) -> bool:
    """True when the report says the verification did NOT succeed: it confesses
    it could not perform the check ("I can't launch the browser", "could not
    visually verify") or reports a negative outcome ("Verification failed").
    Only consulted for tasks whose TITLE asks to verify/confirm/observe;
    `_evidence_failure` pairs it with the objective tool-use signal."""
    low = (reply or "").lower()
    if any(p in low for p in _UNVERIFIED_PHRASES):
        return True
    return any(r.search(low) for r in _UNVERIFIED_RES)


# Verification reports must END with a machine-readable verdict line (the
# brief is appended in run_investigation_task) and _evidence_failure reads it
# first. Last match wins: a report may quote the brief's format before
# stating its own verdict. The prefix class tolerates markdown bold/bullets
# ("**VERDICT: FAILED**", "- VERDICT: PASSED").
_VERDICT_RE = re.compile(
    r"(?im)^[*\s-]{0,4}VERDICT:\s*(PASSED|FAILED)\b:?\s*(.*?)\s*$")


def _verdict_of(reply: str) -> tuple[str, str]:
    """The report's last verdict line as (state, reason): ("FAILED", "the
    frog never rendered"), ("PASSED", ""), or ("", "") when absent."""
    found = _VERDICT_RE.findall(reply or "")
    if not found:
        return "", ""
    state, reason = found[-1]
    return state.upper(), reason.strip().strip("*").strip()


# Words that make a task title a verification checkpoint: its deliverable is
# evidence that the expected behavior was observed, not a code change.
# `check` is matched as a whole word so "checksum" does not qualify.
_VERIFY_WORDS = re.compile(
    r"\b(?:verif|confirm|observ|validat)\w*|\bcheck(?:s|ed|ing)?\b")


def _is_verification_task(task: str) -> bool:
    """True for a task whose title asks to verify/confirm/observe behavior."""
    return bool(_VERIFY_WORDS.search((task or "").lower()))


# Plan items that only re-run checks the loop already performs after every
# edit task. Live runs on static sites kept ending the plan with "Run the
# page and verify ..." / "Verify the page renders": the worker finds nothing
# to edit, and the zero-edit/evidence gates then fail the item ([!]) even
# though the workspace is already green. When the disk evidence below
# confirms it, such an item is ticked done without a worker session or a
# diff. Narrow leading phrases on purpose: "Run the GAME and verify ..."
# stays a live checkpoint with its full evidence gate.
_NOOP_VERIFY_PREFIXES = (
    "verify ",
    "run the page and verify",
    "check that ",
    "test that ",
)


def _is_noop_verify_item(task: str) -> bool:
    """True for a checklist item that only re-checks what the loop's
    per-task verification already covers."""
    return (task or "").strip().lower().startswith(_NOOP_VERIFY_PREFIXES)


def _noop_verify_already_green(root: Path, task: str, verify: str,
                               cfg=None) -> bool:
    """Objective disk evidence that a no-op verification item is already
    satisfied: webcheck finds nothing, the configured verify command (the
    tests) passes, and no requirement of the title is still owed on disk.
    At least one real gate must have run and passed: a tree with no web
    files and no verify command proves nothing, so the item keeps its
    normal evidence gate there."""
    from .. import verify as verify_mod, webcheck
    try:
        if webcheck.run(root):
            return False
        htmls, jss, _csss = webcheck._collect(root)
    except Exception:
        return False
    gate_ran = bool(htmls or jss)
    if verify:
        ok, _out = _loop_attr("run_verify", run_verify)(root, verify, cfg=cfg)
        if not ok:
            return False
        gate_ran = True
    if not gate_ran:
        return False
    try:
        return not verify_mod.unmet_requirements(root, task, [])
    except Exception:
        return False

_REPORT_BUDGET = 8000


def _clip_report(reply: str, budget: int = _REPORT_BUDGET) -> str:
    """Clip a carried-over investigation report, keeping head and tail."""
    text = (reply or "").strip()
    if len(text) <= budget:
        return text
    head = int(budget * 0.6)
    tail = budget - head
    return (text[:head]
            + "\n[...report clipped to fit; full text in the session log...]\n"
            + text[-tail:])


# Tasks whose deliverable includes live evidence are told up front that the
# tools exist only in the lookup phase (models otherwise discover this in the
# answer phase, too late).
_EVIDENCE_WORDS = re.compile(
    r"\b(run|runs|running|launch|launches|verify|verifies|verification|"
    r"confirm|confirms|observe|observes|observing|reproduce|reproduces|"
    r"screenshot|screenshots|browser|visually|render|renders|rendering|"
    r"game)\b")


def _enabled_live_tools(cfg) -> tuple[str, ...]:
    """Live-action tools this run can actually offer, in a stable order.

    None keeps the legacy three-tool promise, so a 1-arg caller that
    predates capability awareness never loses the hint. With a cfg, read the
    SAME narrowed schema the model sees, so the hint can never promise an
    action that is disabled for this run. A cfg too small for `schema_for`
    (a test stub) falls back to its capability flags.
    """
    if cfg is None:
        return ("run", "screenshot", "browser")
    try:
        named = set(tools_mod.schema_action_names(
            tools_mod.schema_for(cfg)))
    except Exception:
        enabled = []
        if getattr(cfg, "allow_shell", False):
            enabled.append("run")
        if getattr(cfg, "enable_run_test_in_gather", False):
            enabled.append("run_test")
        if getattr(cfg, "allow_screenshots", False):
            enabled.append("screenshot")
        if getattr(cfg, "allow_browser", False):
            enabled.append("browser")
        return tuple(enabled)
    caps = {
        "run": bool(getattr(cfg, "allow_shell", False)),
        "run_test": True,
        "screenshot": bool(getattr(cfg, "allow_screenshots", False)),
        "browser": bool(getattr(cfg, "allow_browser", False)),
    }
    return tuple(name for name in ("run", "run_test", "screenshot", "browser")
                 if name in named and caps[name])


def _evidence_hint(task: str, cfg=None) -> str:
    """A task-text addendum for live-evidence tasks; empty for code tasks.

    `cfg=None` preserves the legacy three-tool hint. With a cfg, the hint
    names ONLY the live tools this run enables: a task is never told to open
    the browser when `browser` is disabled.
    """
    low = (task or "").lower()
    if not _EVIDENCE_WORDS.search(low):
        return ""
    enabled = _loop_attr("_enabled_live_tools", _enabled_live_tools)(cfg)
    if not enabled:
        return ""
    listed = ", ".join(f"`{name}`" for name in enabled)
    hint = (f"\n\nEVIDENCE: this task is about live behavior. The {listed} "
            "tool(s) exist ONLY in the lookup phase; the final answer phase "
            "has no tools. Launch the app and capture the evidence while "
            "gathering, before you answer -- a verification postponed to the "
            "answer phase cannot happen, and reporting the task done without "
            "that evidence fails it.")
    visual = [name for name in ("browser", "screenshot") if name in enabled]
    if _VISUAL_TITLE.search(low) and visual:
        # The gate below demands an OBSERVATION for these titles, so say so
        # up front: models otherwise start the server with `run`, see it come
        # up, and report the page verified. Name only an enabled tool.
        if "browser" in visual and "screenshot" in visual:
            observe = ("open the URL with `browser` (or `screenshot` a "
                       "desktop window) ")
        elif "browser" in visual:
            observe = "open the URL with `browser` "
        else:
            observe = "`screenshot` the app window "
        started = ("a `run` that only starts the process"
                   if "run" in enabled else "starting the process")
        hint += (f" This title asks what the page/canvas SHOWED, so {started} "
                 f"is not the evidence: {observe}and quote what it returned "
                 "-- page text, canvas size, console or network errors.")
    elif _VISUAL_TITLE.search(low):
        # The title asks about rendered output, but no visual-observation
        # tool exists in this run: never promise one. Keep the task scoped
        # to the enabled tools and static/unit-test verification.
        hint += (" This title asks about rendered output, but no visual-"
                 "observation tool is enabled in this run; gather what you "
                 "can with the tools above and with static checks or unit "
                 "tests instead.")
    return hint


# A steps_log entry looks like "4. browser python main.py [wait 3]  (reason)".
# Anchor on the ACTION token: a `read` step whose reason mentions "run the
# game" is not live evidence.
_LIVE_STEP = re.compile(r"^\d+\.\s+(?:run(?:_test)?|browser|screenshot)\b")

# Title words that promise live observation. Narrower than _EVIDENCE_WORDS:
# paired with a verify word, such titles need evidence from the RUNNING app.
# "Check the render path" stays a source-reading task.
_LIVE_TITLE = re.compile(
    r"\b(run|runs|running|launch|launches|start|starts|game|app|browser|"
    r"visually|screenshot|screenshots|observe|observes|observing|"
    r"reproduce|reproduces|live)\b")


def _needs_live_evidence(task: str) -> bool:
    """True when the title promises verification by live observation."""
    low = (task or "").lower()
    return bool(_VERIFY_WORDS.search(low) and _LIVE_TITLE.search(low))


def _used_live_evidence(steps) -> bool:
    """True when some lookup step actually drove the app (run/browser/
    screenshot) -- the objective signal, immune to how the report words it."""
    return any(_LIVE_STEP.match(s or "") for s in (steps or ()))


# Steps that OBSERVED the app rather than merely executing it. Starting a
# server with `run` proves the process came up; it says nothing about what the
# page or canvas showed.
_VISUAL_STEP = re.compile(r"^\d+\.\s+(?:browser|screenshot)\b")
_VISUAL_ACTIONS = ("browser", "screenshot")

# Title words that ask about the rendered artifact itself. Only consulted for
# titles that already promise live observation (_needs_live_evidence), so
# "verify the template renders the report" -- no run/launch/browser promise --
# is unaffected. Deliberately NOT here: "render", "display", "screen", "html"
# and "css", which a terminal, a report or a source file can also satisfy.
_VISUAL_TITLE = re.compile(
    r"\b(browser|page|pages|webpage|ui|visual|visually|screenshot|"
    r"screenshots|dom|canvas|viewport|layout)\b")


def _needs_visual_evidence(task: str) -> bool:
    """True when the title asks what the running UI SHOWED, so a `run` that
    only launched the process is not evidence."""
    return _needs_live_evidence(task) and bool(
        _VISUAL_TITLE.search((task or "").lower()))


def _used_visual_evidence(steps) -> bool:
    """True when a browser/screenshot step appears in the steps log."""
    return any(_VISUAL_STEP.match(s or "") for s in (steps or ()))


def _observed_the_app(tr) -> bool:
    """True when a browser/screenshot step produced an observation. Prefers
    the action kinds the Agent recorded; falls back to the steps log for
    callers and tests predating that field."""
    kinds = getattr(tr, "live_kinds", None)
    if kinds is None:
        return _used_visual_evidence(getattr(tr, "steps", ()))
    return bool(set(_VISUAL_ACTIONS) & set(kinds))


def _live_kinds_of(agent):
    """The agent's successful live-action kinds as a tuple, or None when it
    does not track them (a test double): the gate then reads the steps log."""
    kinds = getattr(agent, "live_evidence_kinds", None)
    return None if kinds is None else tuple(sorted(kinds))


def _evidence_failure(task: str, tr) -> str:
    """A reason string when a verification checkpoint lacks evidence, else "".

    Pessimistic on ties. Checks, in order: the report is a real report (not
    the steps-log stand-in); its own VERDICT line is not FAILED; the prose
    does not say the verification did not succeed; for titles promising live
    observation, a run/browser/screenshot step actually happened; and, for
    titles asking what the UI SHOWED, that step was a browser/screenshot
    observation rather than a command that only launched the process."""
    if not _loop_attr("_is_verification_task", _is_verification_task)(task):
        return ""
    if (tr.reply or "").startswith("No prose report was produced"):
        return ("its report is empty (the answer phase produced no prose "
                "even after a retry); a steps log is not a verification")
    if _looks_like_unexecuted_promise(tr.reply):
        return ("its report only promises to run the check; the answer phase "
                "has no tools, so no observation was reported")
    state, reason = _verdict_of(tr.reply)
    if state == "FAILED":
        return ("its own verdict line says VERDICT: FAILED"
                + (f": {reason[:200]}" if reason else ""))
    # A clean PASSED verdict is phrase-matched with prior-attempt narration
    # stripped; verdict-less reports keep the full-text match.
    if _reply_says_unverified(tr.reply if state != "PASSED"
                              else _strip_prior_attempt_prose(tr.reply)):
        return ("its report says the verification did not succeed "
                "(could not be performed, or was performed and failed)")
    live_ok = getattr(tr, "live_ok", None)
    if live_ok is None:                 # callers/tests predating the flag
        live_ok = _loop_attr("_used_live_evidence", _used_live_evidence)(getattr(tr, "steps", ()))
    if _needs_live_evidence(task) and not live_ok:
        return ("it never successfully drove the app (no run/browser/"
                "screenshot step produced an observation); reading source "
                "or a failed launch attempt is not live evidence")
    if live_ok and _needs_visual_evidence(task) and not _observed_the_app(tr):
        return ("it never OBSERVED the app: the title asks what the page/"
                "canvas showed, and only a `browser` or `screenshot` step "
                "does that -- a `run` that started the process (a server, a "
                "build, a test) proves it came up, not what it displayed")
    return ""


def _evidence_miss_is_procedural(task: str, tr) -> bool:
    """True when the missing evidence says HOW the check was run (nobody drove
    the app, or nobody opened it) rather than what the product did. Such a
    miss re-runs the check with the toolset spelled out; it must never send a
    repair task after a product nobody measured."""
    return (not _loop_attr("_used_live_evidence", _used_live_evidence)(getattr(tr, "steps", ()))
            or (_needs_visual_evidence(task) and not _observed_the_app(tr)))


_DISABLED_TOOL_BLOCKER_RES = (
    re.compile(r"\ballow_browser is off\b", re.IGNORECASE),
    re.compile(r"\ballow_screenshots is off\b", re.IGNORECASE),
    re.compile(r"\ballow_shell is off\b", re.IGNORECASE),
    re.compile(r"\bbrowser tool is disabled\b", re.IGNORECASE),
    re.compile(r"\bscreenshot tool is disabled\b", re.IGNORECASE),
)
_MISSING_BINARY_BLOCKER_RES = (
    re.compile(r"\bCreateProcessAsUserW failed\s*\(winerror\s*2\)", re.IGNORECASE),
    # Bare Python OSError text: `[WinError 2] The system cannot find the file
    # specified` (no CreateProcessAsUserW prefix).
    re.compile(r"\bwinerror\s*2\b", re.IGNORECASE),
    re.compile(r"\bexecutable\s+not\s+found\b", re.IGNORECASE),
    re.compile(r"\bcommand\s+not\s+found\b", re.IGNORECASE),
    re.compile(
        r"\bis not recognized as an internal or external command\b",
        re.IGNORECASE),
    re.compile(r"\bExecutable doesn['’]t exist\b", re.IGNORECASE),
)
_FILE_NOT_FOUND_RE = re.compile(r"\bFileNotFoundError\b", re.IGNORECASE)
_LAUNCH_CONTEXT_RE = re.compile(
    r"\b(?:subprocess|Popen|CreateProcess|spawn|executable|command|"
    r"launch(?:er|ing)?|browser binary|playwright)\b",
    re.IGNORECASE)


def _environment_blocker_reason(task: str, tr, cfg=None) -> str:
    """Return a short, redacted explanation for an environmental evidence gap.

    A genuine FAILED verdict with live evidence is deliberately not treated as
    a blocker. Capability checks run first, followed by deterministic tool or
    executable launch errors from the result's report, steps, or blockers.
    """
    if cfg is not None:
        needs_visual = _loop_attr(
            "_needs_visual_evidence", _needs_visual_evidence)(task)
        needs_live = _loop_attr(
            "_needs_live_evidence", _needs_live_evidence)(task)
        if (needs_visual
                and not (getattr(cfg, "allow_browser", False)
                         or getattr(cfg, "allow_screenshots", False))):
            return safety.redact(
                "disabled visual tools (allow_browser and allow_screenshots are off)")
        if (needs_live
                and not (getattr(cfg, "allow_shell", False)
                         or getattr(cfg, "allow_browser", False)
                         or getattr(cfg, "allow_screenshots", False))):
            return safety.redact(
                "disabled live execution tools (allow_shell, allow_browser, "
                "and allow_screenshots are off)")

    pieces = [str(getattr(tr, "reply", "") or "")]
    steps = getattr(tr, "steps", ()) or ()
    if isinstance(steps, str):
        pieces.append(steps)
    else:
        pieces.extend(str(step) for step in steps if step is not None)
    blockers = getattr(tr, "blockers", ()) or ()
    if isinstance(blockers, str):
        pieces.append(blockers)
    elif isinstance(blockers, dict):
        pieces.extend(str(item) for item in (*blockers.keys(),
                                             *blockers.values())
                      if item is not None)
    else:
        try:
            pieces.extend(str(blocker) for blocker in blockers
                          if blocker is not None)
        except TypeError:
            pieces.append(str(blockers))

    text = "\n".join(pieces)
    if any(pattern.search(text) for pattern in _DISABLED_TOOL_BLOCKER_RES):
        return safety.redact("a required live tool is disabled")
    if any(pattern.search(text) for pattern in _MISSING_BINARY_BLOCKER_RES):
        if re.search(r"\bExecutable doesn['’]t exist\b", text, re.IGNORECASE):
            return safety.redact("the Playwright browser executable is missing")
        return safety.redact("a required runtime or tool executable is missing")

    # FileNotFoundError is common in product tests too. Only retire it when
    # the same local passage identifies an external command/process launch;
    # a test's missing fixture or application data remains a real failure.
    for match in _FILE_NOT_FOUND_RE.finditer(text):
        context = text[max(0, match.start() - 180):match.end() + 260]
        if _LAUNCH_CONTEXT_RE.search(context):
            return safety.redact(
                "a required runtime or tool executable is missing")
    return ""


def _build_procedural_retry_note(drove: bool, cfg=None) -> str:
    """Build a procedural retry note that only promises enabled live tools."""
    if cfg is None:
        return _VISUAL_RETRY_NOTE if drove else _VERIFY_RETRY_NOTE

    enabled = _loop_attr("_enabled_live_tools", _enabled_live_tools)(cfg)
    tools = set(enabled)
    listed = ", ".join(f"`{name}`" for name in enabled)
    if drove:
        visual = [name for name in ("browser", "screenshot")
                  if name in tools]
        if visual:
            if len(visual) == 2:
                observe = ("Open the URL with `browser` or capture the "
                           "desktop window with `screenshot`.")
            elif visual[0] == "browser":
                observe = "Open the URL with `browser`."
            else:
                observe = "Capture the desktop window with `screenshot`."
        else:
            observe = ("No visual-observation tool is enabled; use the "
                       "available evidence sources without claiming a visual "
                       "observation.")
        return (
            "### RETRY -- THE PREVIOUS ATTEMPT RAN THE APP BUT NEVER LOOKED "
            "AT IT\n"
            "The previous attempt drove the app but did not observe the "
            "requested result. "
            + observe
            + (" Use only enabled lookup tools: " + listed + "."
               if listed else " No live lookup tools are enabled.")
            + " Report the observed evidence and its VERDICT line; if an "
              "enabled tool fails, quote its exact error.")

    return (
        "### RETRY -- THE PREVIOUS ATTEMPT NEVER RAN THE CHECK\n"
        "The previous attempt did not drive the app, so it gathered no live "
        "evidence. Use only enabled lookup tools: "
        + (listed if listed else "none are enabled")
        + ". Run the check during lookup and report its evidence with a "
          "VERDICT line. If an enabled tool fails, quote its exact error.")


def install_modules(packages: list[str], root: Path) -> tuple[bool, str]:
    """pip-install the distributions for `packages` into THIS interpreter's
    environment, returning (ok, output).

    Only called when the user opted in (``--auto-install``): the module names
    come from model-generated code."""
    dists = sorted({_loop_attr("pip_name", pip_name)(p) for p in packages
                    if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", p or "")})
    if not dists:
        return False, "no valid package names to install"
    cmd = [sys.executable, "-m", "pip", "install", "--quiet", *dists]
    try:
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=600)
    except Exception as e:                       # pragma: no cover - env specific
        return False, f"could not run pip: {e}"
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0, out

_NO_EDIT_TASK_RE = re.compile(
    r"(?im)\bdo not\s+(?:write|edit|modify|change)"
    r"(?:\s+or\s+(?:write|edit|modify|change))?\s+any\s+(?:file|files|"
    r"anything)(?=\s*(?:$|[.,;:!?\n]))"
    r"|\bwithout\s+(?:editing|writing|changing)\s+(?:any\s+)?"
    r"(?:files?|anything)\b"
    r"|\bno\s+edits?\s+to\s+(?:any\s+)?(?:files?|anything)\b"
    r"|(?:^|[.,;:\n])\s*(?:no\s+edits?|read[- ]only|report\s+only)"
    r"(?=\s*(?:$|[.,;:!?\n]))"
    r"|\band\s+report\s+only(?=\s*(?:$|[.,;:!?\n]))")

_INFORMATIONAL_TASK_RE = re.compile(
    r"(?i)^\s*(?:what|why|how|when|where|who|which|explain|describe|"
    r"summarize|summarise|tell\s+me|show\s+me|can\s+you\s+explain|"
    r"could\s+you\s+explain)\b")
_EDIT_INTENT_RE = re.compile(
    r"(?i)\b(?:add|change|edit|fix|implement|modify|remove|refactor|"
    r"rewrite|update|create|delete|rename|write|replace|move|convert|"
    r"migrate|optimize|optimise|build)\b")


def _report(results, dry_run: bool):
    """Print one reconciled edit-result line per file to stderr, with the
    unified diff(s) in dry-run mode.

    BUG-006: a batch can carry several Results for the SAME path -- two blocks
    on one file, or a failed draft followed by its repair -- and printing each
    verbatim showed contradictory ``[FAIL] foo.py`` and ``[ok ] foo.py`` lines
    for one file. Group by path and report the final reconciled status (with
    block counts when a file's blocks mixed). A single-result file keeps its
    exact original line."""
    if not results:
        print("\n[no edit blocks in the reply]", file=sys.stderr)
        return
    print("", file=sys.stderr)
    groups: dict[str, list] = {}
    order: list[str] = []
    for r in results:
        key = fileio.normalise_rel(r.file or "") or str(r.file or "")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)
    for key in order:
        rs = groups[key]
        if len(rs) == 1:
            r = rs[0]
            mark = "ok " if r.ok else "FAIL"
            print(f"[{mark}] {r.file}: {r.message}", file=sys.stderr)
            if r.ok and dry_run and r.diff:
                print(r.diff)
            continue
        ok_rs = [r for r in rs if r.ok]
        bad_rs = [r for r in rs if not r.ok]
        mark = "ok " if ok_rs else "FAIL"
        if ok_rs and bad_rs:
            msg = (f"applied {len(ok_rs)} block(s), {len(bad_rs)} failed "
                   "(reconciled)")
        elif ok_rs:
            msg = f"applied {len(ok_rs)} block(s)"
        else:
            msg = bad_rs[-1].message
        print(f"[{mark}] {rs[-1].file}: {msg}", file=sys.stderr)
        if dry_run:
            for r in ok_rs:
                if r.diff:
                    print(r.diff)


# Answer-phase recovery. Small models sometimes emit another agent framework's
# tool-call syntax (Anthropic `<invoke name="read">`, `<tool_call>` /
# `<function=read>`) instead of search/replace blocks, usually because the
# task needs source the gather phase never read. The recovery parses those
# read requests, honours them from disk, and re-asks for the edit blocks.
_READ_INVOKE_RE = re.compile(
    r"<invoke\b[^>]*name\s*=\s*['\"]?read['\"]?[^>]*>(.*?)</invoke>",
    re.DOTALL | re.IGNORECASE)
# A reply can be cut off before the closing tag, so match up to the next
# opening tag or end-of-reply rather than requiring closure.
_READ_TOOLCALL_RE = re.compile(
    r"<tool_call>(.*?)(?=</tool_call>|<tool_call>|\Z)",
    re.DOTALL | re.IGNORECASE)
_TOOLCALL_IS_READ_RE = re.compile(
    r"function\s*=\s*read\b|<read\b|['\"]name['\"]\s*:\s*['\"]read['\"]",
    re.IGNORECASE)
# Qwen-style native tool calls often use a bare <read> wrapper and a
# <file_path> tag rather than Anthropic's <invoke>/<parameter> pair.
_READ_BLOCK_RE = re.compile(
    r"<read\b[^>]*>(.*?)(?=</read>|<read\b|\Z)",
    re.DOTALL | re.IGNORECASE)
_FILEPATH_PARAM_RE = re.compile(
    r"<parameter\b[^>]*name\s*=\s*['\"]file_path['\"][^>]*>\s*(.*?)\s*</parameter>",
    re.DOTALL | re.IGNORECASE)
_FILEPATH_EQ_PARAM_RE = re.compile(
    r"<parameter\s*=\s*file_path>\s*(.*?)\s*</parameter>",
    re.DOTALL | re.IGNORECASE)
_FILEPATH_TAG_RE = re.compile(
    r"<file_path\b[^>]*>\s*(.*?)\s*(?:</file_path>|(?=<)|\Z)",
    re.DOTALL | re.IGNORECASE)


def _file_param(body: str) -> str:
    """First file path in a tool-call body, across the common dialects."""
    for rx in (_FILEPATH_PARAM_RE, _FILEPATH_EQ_PARAM_RE, _FILEPATH_TAG_RE):
        m = rx.search(body or "")
        if m:
            path = m.group(1).strip().strip("`'\" \t\r\n")
            # A degenerate reply can repeat one path for thousands of
            # characters; that is not a real request.
            return path if len(path) <= 1000 else ""
    return ""


_MAX_RECOVERY_ROUNDS = 2
_MAX_RECOVERY_FILES = 4
_MAX_FILE_CHARS = 20000
_MAX_EXTRA_CHARS = 30000


def _read_requests(reply: str) -> list[str]:
    """Extract the file paths a reply asked to `read` via tool-call syntax,
    in reply order and de-duplicated. Empty when the reply has none."""
    found: list[tuple[int, str]] = []
    for m in _READ_INVOKE_RE.finditer(reply):
        path = _file_param(m.group(1))
        if path:
            found.append((m.start(), path))
    for m in _READ_TOOLCALL_RE.finditer(reply):
        body = m.group(1)
        # A body that names another tool is skipped so a requested write is
        # not mistaken for a read.
        if not _TOOLCALL_IS_READ_RE.search(body):
            continue
        path = _file_param(body)
        if path:
            found.append((m.start(), path))
    # A bare <read> block without a <tool_call> wrapper (Qwen's native shape).
    for m in _READ_BLOCK_RE.finditer(reply):
        path = _file_param(m.group(1))
        if path:
            found.append((m.start(), path))
    seen: set[str] = set()
    uniq = []
    for _, path in sorted(found):
        if path not in seen:
            seen.add(path)
            uniq.append(path)
    return uniq


def _honour_reads(root: Path, requests: list[str]) -> str:
    """Read the requested files from disk and return them as one SOURCE block.

    Paths are constrained to the project root: anything outside it (or
    unreadable) is reported as unavailable instead. Per-file and total
    character caps keep the re-ask inside the model's window."""
    try:
        base = root.resolve()
    except OSError:
        base = root.absolute()
    blocks: list[str] = []
    total = 0
    for rel in requests[:_MAX_RECOVERY_FILES]:
        name = str(rel).strip().strip("`'\"")
        if not name:
            continue
        try:
            p = (root / name).resolve()
            inside = p.is_relative_to(base)
        except (OSError, ValueError):
            inside = False
        if not inside or not p.is_file():
            blocks.append(f"### {name}\n[not readable]\n")
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            blocks.append(f"### {name}\n[not readable]\n")
            continue
        if len(text) > _MAX_FILE_CHARS:
            text = text[:_MAX_FILE_CHARS] + "\n[file truncated]\n"
        room = _MAX_EXTRA_CHARS - total
        if room <= 0:
            break
        text = text[:room]
        total += len(text)
        blocks.append(f"### {name}\n{text}\n")
    return "\n\n".join(blocks)


def _recover_no_edit_reply(root: Path, agent, task: str, gathered: str,
                           reply: str, *, dry_run: bool, backup_dir,
                           answer_system: str | None = None):
    """Recover an answer reply that parsed to zero edit blocks (at most two
    rounds): if the model asked to READ files via tool-call syntax, honour
    the reads from disk and re-ask with that source; otherwise re-ask with an
    explicit 'no tools here, emit edit blocks' instruction. Returns
    (results, reply) from the first re-ask that produces blocks or declares
    "No changes", or None when every round came back empty.

    A task that asks for no edits at all ("report only", "do not edit") is
    already answered: one more model call cannot produce blocks it forbade,
    so the recovery is skipped and the prose answer stands."""
    if (_NO_EDIT_TASK_RE.search(task or "")
            or (dry_run and _INFORMATIONAL_TASK_RE.search(task or "")
                and not _EDIT_INTENT_RE.search(task or ""))):
        return None
    asked = _read_requests(reply)
    for _round in range(_MAX_RECOVERY_ROUNDS):
        extra = _honour_reads(root, asked) if asked else ""
        asked = []
        if extra:
            print("\n[reply asked to read more files; read them and "
                  "re-asking]", file=sys.stderr)
        else:
            print("\n[reply had no edit blocks; re-asking with the edit "
                  "protocol]", file=sys.stderr)
        base = answer_system or "You are a Python code assistant."
        system = (base.rstrip()
                  + ("\n\n" if answer_system else " ")
                  + "In this FINAL answer phase no tools are available: you "
                  + "cannot read or write files directly. Complete the task "
                  + "with search/replace edit blocks for the source provided "
                  + "below.")
        task2 = (task + "\n\n"
                 "Your previous reply contained no edit blocks"
                 + (" (it only asked to read more files, which cannot be "
                    "fetched in this phase)" if extra else "")
                 + ". Produce the edit blocks now. If -- and only if -- no "
                   "edit is the correct outcome (the work is already done, "
                   "or editing would violate the goal), reply with ONE line "
                   "starting 'No changes:' and the reason; never emit a "
                   "block whose SEARCH and REPLACE are identical.")
        src = (gathered or "").strip()
        if extra:
            src = src + ("\n\n" if src else "") + \
                "EXTRA SOURCE READ FOR YOU\n\n" + extra
        raw = agent.answer(task2, src, system=system)
        results2, reply2 = agent.apply(raw, dry_run=dry_run, task=task,
                                       gathered=src, backup_dir=backup_dir)
        if results2:
            return results2, reply2
        if _loop_attr("_is_noop", _is_noop)(reply2):
            # The re-ask took the "No changes: <reason>" escape hatch; hand
            # the declaration back so run_task/run_loop treat it as a
            # decision rather than pressing the model again.
            return [], reply2
        asked = _read_requests(raw)
    return None


def _review(root: Path, results, task: str, cfg, backup_dir, stamp: str,
            clauses=None, clause_texts=None) -> list:
    """Serve the side-by-side review page and return the results as they
    finally stand (the page writes on Apply, so this re-stamps each result).
    `clauses` (file -> clause ids) and `clause_texts` come from the requirement
    tracker so each file shows the task clause it serves (R8)."""
    diffs = review_mod.diffs_from_results(results, root, clauses=clauses,
                                          clause_texts=clause_texts)
    if not diffs:
        print("\n  No review page: no edit block applied cleanly.", file=sys.stderr)
        _loop_attr("_report", _report)(results, dry_run=True)
        return results
    nonce = review_mod.new_nonce()
    page = review_mod.build_page(diffs, task, cfg.model, cfg.active_profile,
                                 nonce, interactive=True, stamp=stamp,
                                 clause_texts=clause_texts)
    saved = review_mod.save(root, page, stamp)

    def writer():
        return review_mod.write_files(root, diffs, backup_dir)

    print(f"  review page: {saved}", file=sys.stderr)
    outcome, detail = review_mod.run(
        page, nonce, writer, port=cfg.review_port,
        open_browser=cfg.open_browser, timeout=cfg.review_timeout,
        on_url=lambda u: print(f"  waiting for sign-off at {u}", file=sys.stderr),
        diffs=diffs, task=task, clause_texts=clause_texts)

    if outcome == "applied":
        print(f"  {detail}", file=sys.stderr)
        # The sign-off is the Task's write: record its checkpoint now, so the
        # next run branches from exactly what the user accepted.
        try:
            checkpoints_mod.create_checkpoint(
                root, f"review: {task[:180]}", mode="task")
        except Exception as e:
            workspace.log_event(root, f"review checkpoint skipped: {e}", "WARN")
        # A reviewer may sign off on only some files (the GUI can), dropping
        # the rest from `diffs`; only those were written.
        written = {d.rel for d in diffs}
        return [replace(r, message="applied via review")
                if r.ok and r.file in written
                else replace(r, message="not written (left out of the review)")
                if r.ok else r
                for r in results]
    print(f"  {detail}", file=sys.stderr)
    return [replace(r, message=f"not written ({outcome})") if r.ok else r
            for r in results]


INVESTIGATE_SYSTEM = """\
You are investigating a software problem, not editing code. You have a map of
the project and whatever source and command output the gather phase collected.
Report what you observed: what reproduces the problem, the exact evidence
(command output, file and line ranges), the likely cause, and the smallest next
fix someone should make. Before naming a file as the cause, confirm the running
program actually loads that code -- who imports it, who instantiates it;
projects often contain dead or duplicated definitions that look authoritative
but never execute. The reverse also holds: a file the entry point loads (a
script tag, an import) but whose exports nothing ever calls is dead code --
being loaded is not being used, and the load reference is itself part of what
dead-code removal cleans up, never proof of life. When runtime evidence is
unavailable, reading the bootstrap module for calls into that file IS valid
usage evidence: classify from it instead of deferring the question to a live
check. Prefer evidence from the running program over source
reading, and if the live path is unconfirmed, lead "still unknown" with that.
Do not call tools -- none are available in this phase.
Do not emit search/replace blocks. Be concrete and concise; if the evidence is
inconclusive, say what is still unknown and what to check next.
For a layout or styling diagnosis, confirm the selector actually matches the
live element (id/class in the markup) and that no script sets the value
directly -- a rule whose selector matches nothing explains nothing. Also
confirm which document the route actually serves: a template that is never
rendered, or a stylesheet the served HTML never links, cannot be the cause.
"""

# Appended to INVESTIGATE_SYSTEM for verification-titled investigations (see
# run_investigation_task).
_VERDICT_BRIEF = """

Your report must END with a verdict as its very last line, exactly one of
these two forms:
VERDICT: PASSED -- only when EVERY part of the task's claim was confirmed by
live evidence you gathered in this session.
VERDICT: FAILED: <one-sentence reason> -- in every other case. A partially
confirmed claim is FAILED. Reading source code is never live evidence. Do not
hedge: the loop reads this line mechanically and acts on it.
For a visual or layout claim, quote a concrete before/after measurement from
the running page (element size, computed style, or scrollHeight vs
innerHeight). "No scroll bars appeared" is not evidence that the play area
changed; a number that is identical before and after means the fix did
nothing."""

_TOOL_SYNTAX = ("<tool_call", "<invoke", "<function=", "<read", '"name":')


def _looks_like_tool_calls_only(reply: str) -> bool:
    """True when a prose answer is really just agent-framework tool syntax
    (`<tool_call>` / `<invoke>` blocks emitted despite "no tools here")."""
    low = (reply or "").lower()
    if not low.strip() or not any(t in low for t in _TOOL_SYNTAX):
        return False
    # Strip tags, paths, and JSON punctuation (a runaway reply can be mostly
    # one repeated path); then a few repeated tool-call opens are enough.
    opens = len(re.findall(r"<tool_call\b|<invoke\b|<function\s*=", reply,
                           re.IGNORECASE))
    plain = re.sub(r"<[^>]+>", " ", reply)
    plain = re.sub(r"\S*[/\\]\S*", " ", plain)      # paths
    plain = re.sub(r"[{}\[\]\"]", " ", plain)
    words = re.findall(r"[A-Za-z]{3,}", plain)
    if opens and len(words) < 40 and not _VERDICT_RE.search(reply):
        # One tool call wrapped in a sentence of intent ("I'll run the game
        # ...") is not a report. Real prose quoting tool syntax usually has
        # enough surrounding report or a verdict line; a lone call does not.
        return True
    return opens >= 3 or len(words) < 8


# A verification report still to be performed: it opens with a promise
# ("I'll run the game..."), names no observed result, and -- in the answer
# phase there are no tools -- can never happen. The harness used to accept
# exactly that shape as a PASSED check.
_PROMISE_HEAD_RE = re.compile(
    r"^[\s#*\-\u2022\d.)]*(?:i['\u2019]ll|i will|i['\u2019]m going to|"
    r"i am going to|let me|first,? i['\u2019]ll|next,? i['\u2019]ll)\b")
_EDIT_BLOCK_MARK_RE = re.compile(r"(?m)^<{5,}\s*SEARCH\b")
_REPORT_EVIDENCE_RE = re.compile(
    r"\b(?:observed|observes|measured|measures|captured|shows?|showed|"
    r"found|confirmed|verified|reported|rendered|loaded|screenshot|"
    r"canvas|pixels?|dimensions?)\b|\d", re.IGNORECASE)


def _report_prose(reply: str) -> str:
    """The reply minus tool-call payloads and fenced code, for checks that
    must not mistake JSON numbers or `<tool_call>` text for observations."""
    text = re.sub(r"<tool_call\b[^>]*>.*?(?:</tool_call>|\Z)", " ", reply or "",
                  flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<invoke\b[^>]*>.*?(?:</invoke>|\Z)", " ", text,
                  flags=re.IGNORECASE | re.DOTALL)
    return re.sub(r"```.*?```", " ", text, flags=re.DOTALL)


def _looks_like_unexecuted_promise(reply: str) -> bool:
    """True for a report that only promises to run the check. The answer
    phase has no tools, so no observation can follow the promise; a verdict
    line or a concrete result marker makes it a real report."""
    text = _report_prose(reply).strip()
    if not text:
        return False
    if _EDIT_BLOCK_MARK_RE.search(text):
        return False        # a plan line ("I'll rename X ...") before blocks
    norm = _normalized_reply(text)
    if not _PROMISE_HEAD_RE.match(norm):
        return False
    if _VERDICT_RE.search(text):
        return False
    return not _REPORT_EVIDENCE_RE.search(norm)


def _unusable_report(reply: str) -> bool:
    """True when an investigation reply is not a report at all (empty,
    tool-call syntax, or a bare promise to run the check later)."""
    return (not (reply or "").strip()
            or _looks_like_tool_calls_only(reply)
            or _looks_like_unexecuted_promise(reply))


def _prose_collapse(reply: str) -> bool:
    """True when a prose reply's tail degenerated into a phrase loop.

    Signal: low vocabulary novelty (unique/total words) in the last 1500
    chars. Paths and code are deliberately NOT stripped: their uniqueness is
    what separates a parallel file table (~0.28) from a loop (~0.10). A hit
    only triggers a regeneration. Not applied to build replies, whose edit
    content (sprite grids...) is legitimately repetitive."""
    words = re.findall(r"\w+", (reply or "")[-1500:].lower())
    if len(words) < 60:
        return False
    return len(set(words)) / len(words) < 0.22


def _enforce_unified_escalation(root: Path, cfg, task: str, *, idx=None,
                                pinned_mode: str = "task",
                                previous_route: str = "") -> TaskResult | None:
    """Block a silent ask -> task/auto escalation before any mutating turn.

    Unified chat records the last resolved route on the config. When the new
    turn would move from read-only Q&A into edits/shell execution, ask
    :meth:`PolicyEngine.evaluate_escalation` for the verdict: `plan` denies
    hard, `ask` goes through the existing permission broker, and the looser
    modes allow it subject to managed policy/taint/sandbox ceilings.
    """
    previous = str(previous_route or "").strip().lower()
    if previous != "ask":
        return None
    try:
        from .. import intent_router
        decision = intent_router.route_intent(
            task, root, cfg, pinned_mode=pinned_mode,
            previous_route=previous)
    except Exception:
        return TaskResult(
            [], "Unified-chat intent router unavailable; refusing the "
            "mutating turn after read-only Q&A.", False, [], idx)
    if not decision.escalation_required:
        try:
            cfg._last_intent_route = decision.resolved_route
            cfg._last_intent_badge = decision.badge_label
        except Exception:
            pass
        return None
    try:
        from .. import policy as policy_mod
        verdict = policy_mod.PolicyEngine(
            cfg, root=root).evaluate_escalation(
                from_route=previous, to_route=decision.resolved_route,
                prompt_preview=task[:240])
    except Exception:
        return TaskResult(
            [], "Unified-chat escalation guard unavailable; refusing the "
            "mutating turn after read-only Q&A.", False, [], idx)
    if verdict.decision == "deny":
        return TaskResult(
            [], "Permission mode blocked the switch from read-only Q&A to "
            f"edits: {verdict.reason}", False, [], idx)
    if verdict.decision == "ask":
        allowed, message = security_mod.request_permission(
            security_mod.CAT_MODE_ESCALATION,
            "Unified chat: switch from read-only Q&A to edits",
            detail=task[:240], risk_level="medium",
            reason=verdict.reason, key="unified_chat_escalation",
            project_root=str(root or ""))
        if not allowed:
            return TaskResult(
                [], message or "Permission denied for the switch from "
                "read-only Q&A to edits.", False, [], idx)
    try:
        cfg._last_intent_route = decision.resolved_route
        cfg._last_intent_badge = decision.badge_label
    except Exception:
        pass
    return None


def run_investigation_task(root: Path, cfg, agent, idx, task: str, *,
                           answer_system: str | None = None) -> TaskResult:
    """Run a reproduction/diagnosis task whose deliverable is a report.

    No edits are expected or applied: the gather phase uses the normal tools
    (including `run`), then the answer phase reports findings in prose. If the
    model answers with tool-call syntax or nothing, the answer is retried once
    and then replaced by a stand-in built from the steps log and gathered
    evidence."""
    when = workspace.stamp()
    workspace.log_event(root, f"investigate: {_loop_attr('safe_text', safe_text)(task, cfg)}")
    todo_mod.clear(root)
    print("\n--- looking things up ---", file=sys.stderr)
    gathered = agent.gather(task)
    print("--- reporting ---\n", file=sys.stderr)
    system = answer_system or INVESTIGATE_SYSTEM
    if answer_system is None and _loop_attr("_is_verification_task", _is_verification_task)(_loop_attr("_task_title", _task_title)(task)):
        # Keyed off the clean title: the goal block quotes the spec, whose
        # verify words would otherwise put the brief on every investigation.
        system += _VERDICT_BRIEF
    reply = agent.answer(task, gathered,
                         system=system,
                         include_edit_format=False, stream=True)
    collapsed = _prose_collapse(reply)
    if collapsed:
        print("  [the answer collapsed into repeating phrases; "
              "regenerating it once]", file=sys.stderr)
        workspace.log_event(root, "answer collapsed into phrase repetition; "
                            "regenerating once", "WARN")
    if _unusable_report(reply) or collapsed:
        # One retry absorbs transient empty completions and regenerates a
        # phrase-loop collapse before it reaches the context notes every
        # later task reads.
        if not collapsed:
            print("  [the answer phase returned no usable prose; "
                  "retrying once]", file=sys.stderr)
            workspace.log_event(root, "answer phase produced no prose "
                                "(empty, tool-calls-only, or a promise to "
                                "run the check later); retrying once", "WARN")
        retry = agent.answer(task, gathered,
                             system=system,
                             include_edit_format=False, stream=True)
        if (retry or "").strip() and not _unusable_report(retry):
            reply = retry
    steps_log = list(getattr(agent, "steps_log", []) or [])
    if _unusable_report(reply):
        steps = "\n".join(steps_log or ["(no steps)"])
        reply = ("No prose report was produced; the lookup phase recorded:\n\n"
                 + steps)
        evidence = (gathered or "").strip()
        if evidence:
            reply += "\n\nEVIDENCE\n" + evidence[:8000]
        workspace.log_event(root, "answer phase produced no prose even "
                            "after the retry; synthesized a steps-log "
                            "stand-in", "ERROR")
    session = None
    if cfg.log_sessions:
        session = workspace.write_session(root, _loop_attr("safe_text", safe_text)(task, cfg),
                                          steps_log, _loop_attr("safe_text", safe_text)(reply, cfg),
                                          [], None, when)
        print(f"[session: {session.relative_to(root)}]", file=sys.stderr)
    return TaskResult([], reply, True, [], idx, session, steps_log,
                      live_ok=getattr(agent, "live_evidence_ok", None),
                      live_kinds=_live_kinds_of(agent))

def _emit_model_swap(root, cfg, swap: dict) -> None:
    try:
        events_mod.get(root, cfg).emit("model_swap", **swap)
    except Exception:
        pass


def _specialist_route(root, cfg, client, agent, idx, task, is_repair=False):
    """Task-boundary specialist routing (TECHNIQUES.md #50): pick the
    profile whose specialty tags fit the task, hand the VRAM over cleanly,
    and return the (possibly new) client and agent. Never raises: routing
    is an optimization, and any failure keeps the worker. `agent` may be
    None (run_loop builds it after routing); a replaced agent keeps its
    forced-read targets."""
    from .. import roles as roles_mod
    try:
        if is_repair or not getattr(cfg, "auto_route_specialties", False):
            return client, agent
        resident = set()
        try:
            state = client.loaded_models() or {}
            resident = {m for m, st in state.items() if st == "loaded"}
        except Exception:
            pass
        resident.add(str(getattr(cfg, "model", "") or ""))
        name, tag = roles_mod.select_specialist_profile(
            task, idx, cfg, resident=resident)
        if not name:
            # No specialist for this task: give the card back to the worker
            # when a previous specialist still holds it.
            swap = roles_mod.restore_worker_client(cfg, client)
            if swap:
                _loop_attr("_emit_model_swap", _emit_model_swap)(root, cfg, swap)
            return client, agent
        new_client = roles_mod.switch_specialist_client(cfg, client, name)
        if new_client is client:
            return client, agent
        model = str(getattr(new_client.cfg, "model", "") or "")
        role = getattr(new_client, "active_model_role", None)
        if isinstance(role, dict):
            role["specialty"] = str(tag or "")
        print(f"\n[specialist router: switching worker to profile '{name}' "
              f"({model}) for specialty '{tag}']", file=sys.stderr)
        workspace.log_event(root, f"specialist router: profile '{name}' "
                                  f"({model}) for specialty '{tag}'")
        try:
            events_mod.get(root, cfg).emit(
                "specialist_routed", profile=name, model=model, specialty=tag)
        except Exception:
            pass
        swap = getattr(new_client, "_swap_info", None)
        if swap:
            new_client._swap_info = None
            _loop_attr("_emit_model_swap", _emit_model_swap)(root, cfg, swap)
        if agent is not None:
            import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
            fresh = Agent(idx, new_client, cfg)
            fresh.task_targets = getattr(agent, "task_targets", None)
            agent = fresh
        return new_client, agent
    except Exception as e:
        print(f"  [specialist routing skipped: {str(e)[:100]}]",
              file=sys.stderr)
        return client, agent


def _specialist_zero_edit_fallback(root, cfg, client, idx, task, tr, kw):
    """Retry a routed specialist's zero-edit task on the top coding specialist.

    BUG_HUNT #14 Finding #5: a specialist card (LFM2.5-24B-A2B for
    ``math_algorithms``) streamed unbounded hidden reasoning on a local server
    and finished Task 2 with 0 applied edits / 0 files written. The task then
    failed even though a strong coding specialist (Devstral-Small-2-24B,
    Qwen3-Coder-30B) was configured and idle. When the run was routed to a
    specialist profile and produced no edit at all, hand the task ONCE to the
    top-scoring local coding specialist that clears the ``edit_format``
    competence gate, then let the caller's normal failure path decide.

    Returns the original ``tr`` when routing did not happen, the task is not
    an edit task, the specialist did land edits, no coding fallback exists, or
    the fallback also produced nothing. Never raises."""
    from .. import roles as roles_mod
    try:
        role = getattr(client, "active_model_role", None)
        if not isinstance(role, dict) or role.get("role") != "specialist":
            return tr
        if not (kw.get("apply") and not kw.get("review")
                and not kw.get("is_repair")
                and kw.get("answer_system") is None):
            return tr
        if _loop_attr("_policy_denied", _policy_denied)(tr):
            return tr
        if any(r.ok for r in tr.results) or tr.changed:
            return tr
        if _loop_attr("_is_noop", _is_noop)(tr.reply) or task.strip() == _REMEDIATION_TITLE:
            # A coherent "nothing to change" and a repair's sanctioned
            # conflict report are not stalls: the loop's own no-op paths judge
            # their evidence, and overriding a deliberate refusal would be
            # worse than the fallback.
            return tr
        failed = str(role.get("profile") or "")
        fallback = roles_mod.select_coding_fallback(
            cfg, exclude=(failed,) if failed else ())
        if not fallback or fallback == failed:
            return tr
        fb = roles_mod.switch_specialist_client(cfg, client, fallback)
        if fb is client:
            return tr
        model = str(getattr(fb.cfg, "model", "") or "")
        print(f"\n[specialist router: profile '{failed}' finished with 0 "
              f"applied edits / 0 files written; retrying the task once on "
              f"the top-scoring coding specialist '{fallback}' ({model})]",
              file=sys.stderr)
        workspace.log_event(
            root, f"specialist zero-edit fallback: '{failed}' -> "
                  f"'{fallback}' ({model})", "WARN")
        try:
            events_mod.get(root, cfg).emit(
                "specialist_fallback", failed_profile=failed,
                profile=fallback, model=model)
        except Exception:
            pass
        swap = getattr(fb, "_swap_info", None)
        if swap:
            fb._swap_info = None
            _loop_attr("_emit_model_swap", _emit_model_swap)(root, cfg, swap)
        import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
        tr2 = _loop_attr("_run_ladder", _run_ladder)(root, cfg, fb, Agent(idx, fb, cfg), idx, task, **kw)
        if any(r.ok for r in tr2.results) or tr2.changed:
            return tr2
        print(f"  [coding-specialist fallback '{fallback}' produced no "
              f"applied edits either]", file=sys.stderr)
    except Exception as e:
        print(f"  [specialist zero-edit fallback skipped: {str(e)[:100]}]",
              file=sys.stderr)
    return tr

_INTERLEAVED_CALL_FLOOR = 120

_INTERLEAVED_LIVE_TOOLS = ("run", "run_test", "browser", "screenshot")


def _interleaved_steps(res) -> list[str]:
    """A lookup-style action log synthesized from the interleaved transcript,
    so session files, the failure-memory tail and the GUI keep their familiar
    numbered step lines ("1. read pedacito/loop.py"). Handles both the native
    tool-call channel and the JSON text protocol."""
    steps: list[str] = []
    for m in getattr(res, "transcript", None) or []:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        calls: list[tuple[str, dict]] = []
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") if isinstance(tc, dict) else None
            fn = fn if isinstance(fn, dict) else {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            calls.append((str(fn.get("name") or ""),
                          args if isinstance(args, dict) else {}))
        if not calls and isinstance(m.get("content"), str):
            try:
                body = json.loads(m["content"])
            except Exception:
                body = None
            if isinstance(body, dict):
                if isinstance(body.get("tool"), str):
                    args = body.get("arguments")
                    calls.append((body["tool"],
                                  args if isinstance(args, dict) else {}))
                for tc in body.get("tool_calls") or []:
                    if isinstance(tc, dict) and isinstance(tc.get("tool"), str):
                        args = tc.get("arguments")
                        calls.append((tc["tool"],
                                      args if isinstance(args, dict) else {}))
        for name, args in calls:
            if not name:
                continue
            target = str(args.get("file") or args.get("path")
                         or args.get("pattern") or args.get("command")
                         or args.get("query") or "")
            steps.append(f"{len(steps) + 1}. {name}"
                         + (f" {target[:120]}" if target else ""))
    return steps


def _run_interleaved_task(root: Path, cfg, client, agent, idx, task: str, *,
                          apply: bool = True, review: bool = False,
                          capture=None) -> TaskResult:
    """Run ONE task through the interleaved engine and adapt its result to
    the TaskResult contract run_loop, the CLI and the GUI already consume.

    run_task took the pre-run checkpoint already (checkpoint=None here);
    review/dry-run hand the staged edits to the SAME `_review` page the
    two_phase ladder uses, so sign-off, the GUI Review pane and the undo
    baseline behave identically. Events flow through `agent.events` (the
    JSONL log and the GUI feed both listen there); `on_event` stays None so
    nothing is emitted twice."""
    from .. import config as config_mod
    from .. import interleaved as interleaved_mod
    when = workspace.stamp()
    wants_write = apply or review
    backup_dir = (workspace.new_backup_dir(root, when, unique=True)
                  if wants_write and cfg.backup else None)
    t_started = time.time()
    usage0 = _snapshot_stats(client)
    workspace.log_event(root, f"task (interleaved): {_loop_attr('safe_text', safe_text)(task, cfg)}")
    todo_mod.clear(root)          # a fresh checklist per task, like two_phase
    _loop_attr("_fire", _fire)(cfg, root, "pre_task", task=task[:500])
    try:
        if getattr(agent, "events", None) is None:
            agent.events = events_mod.get(root, cfg)
    except Exception:
        pass
    # Live evidence (run/run_test/browser/screenshot observations) comes from
    # the tool_result events; a temporary listener keeps the verdict without
    # parsing result text.
    live_kinds: list[str] = []

    def _live_note(kind, fields):
        if (kind == "tool_result" and fields.get("ok")
                and fields.get("name") in _INTERLEAVED_LIVE_TOOLS
                and fields["name"] not in live_kinds):
            live_kinds.append(fields["name"])

    elog = getattr(agent, "events", None)
    if elog is not None:
        elog.listeners.append(_live_note)
    # A generous call floor for fallback-valued caps; explicit caps stand.
    saved_calls = int(getattr(cfg, "max_total_model_calls", 0) or 0)
    sources = getattr(cfg, "sources", None)
    source = str(sources.get("max_total_model_calls", "default")) \
        if isinstance(sources, dict) else "default"
    raised = (not config_mod._is_explicit_limit(source)
              and saved_calls < _INTERLEAVED_CALL_FLOOR)
    if raised:
        cfg.max_total_model_calls = _INTERLEAVED_CALL_FLOOR
        if isinstance(sources, dict):
            sources["max_total_model_calls"] = "interleaved default"
    cancel_event = (getattr(cfg, "_cancel_event", None)
                    or getattr(client, "cancel_event", None))
    print("\n--- interleaved run ---", file=sys.stderr)
    try:
        res = interleaved_mod.run_interleaved(
            agent, task, apply=apply, review=review, checkpoint=None,
            cancel_event=cancel_event, on_event=None, backup_dir=backup_dir)
    finally:
        if elog is not None:
            try:
                elog.listeners.remove(_live_note)
            except ValueError:
                pass
        if raised:
            cfg.max_total_model_calls = saved_calls
            if isinstance(sources, dict):
                sources["max_total_model_calls"] = source
    if capture is not None:
        # _ClientProxy intercepts chat/chat_stream, not chat_tools: record the
        # whole conversation as one trajectory entry instead.
        try:
            capture.note("interleaved", res.transcript, res.summary)
        except Exception:
            pass
    results = list(res.edit_results or [])
    reply = (res.summary or "").strip()
    if res.error:
        reply = (reply + "\n\n" if reply else "") + f"[{res.error}]"
    applied = False
    if review:
        results = _loop_attr("_review", _review)(root, results, task, cfg, backup_dir, when)
        applied = any(r.ok and "applied" in r.message for r in results)
    else:
        _loop_attr("_report", _report)(results, dry_run=not apply)
        applied = bool(apply and any(r.ok for r in results))
        if apply and results and not applied:
            print(f"\n[NOTHING APPLIED: all {len(results)} edit target(s) "
                  "failed; zero files were changed]", file=sys.stderr)
            workspace.log_event(
                root, f"NOTHING APPLIED: all {len(results)} edit target(s) "
                      "failed", "ERROR")
    changed: list[str] = []
    if applied:
        reindex: list[str] = []
        for r in results:
            if not r.ok or str(r.message).startswith("not written"):
                continue
            if getattr(r, "deleted", False):
                try:
                    idx.forget(r.file)
                except Exception:
                    pass
                continue
            reindex.append(r.file)
            changed.append(r.file)
        # WP-8102: batch the reindex and save once (O(total files), not O(N)
        # full-index rewrites per edited file).
        try:
            idx = index_mod.reindex_files(idx, reindex, cfg)
        except Exception:
            pass               # a moved file re-indexes on next refresh
        agent.index = idx
    steps_log = _interleaved_steps(res)
    session = None
    if cfg.log_sessions:
        session = workspace.write_session(root, _loop_attr("safe_text", safe_text)(task, cfg),
                                          steps_log, _loop_attr("safe_text", safe_text)(reply, cfg),
                                          results, backup_dir, when)
        print(f"[session: {session.relative_to(root)}]", file=sys.stderr)
    stats = _task_stats(client, usage0, t_started)
    ok_n = sum(1 for r in results if r.ok)
    events_mod.get(root, cfg).emit(
        "task", task=task[:200], steps=len(steps_log), applied=applied,
        edits_ok=ok_n, edits_failed=len(results) - ok_n, changed=changed,
        findings=[], answer_mode="interleaved", folds=res.folds, **stats)
    events_mod.get(root, cfg).emit(
        "result", _full=True, task=task[:200], reply=reply, applied=applied,
        edits=[{"file": r.file, "ok": r.ok, "message": r.message,
                "diff": r.diff, "clauses": []} for r in results],
        clause_texts={}, unaccepted=[])
    try:
        security_mod.emit_post_run_notice(root, cfg, files=changed)
    except Exception:
        pass
    if stats.get("calls"):
        print(f"[task: {stats['calls']} calls, {stats['prompt_tokens']:,} "
              f"in / {stats['completion_tokens']:,} out tokens, cache hit "
              f"{stats['cache_hit']:.0%}"
              + (f", {stats['cache_write_tokens']:,} written to cache"
                 if stats.get("cache_write_tokens") else "")
              + (f", ${stats['cost']:.4f}" if stats.get("cost") else "")
              + f", {stats['seconds']:.0f}s]", file=sys.stderr)
    _loop_attr("_fire", _fire)(cfg, root, "post_task", task=task[:300], applied=applied,
          files=changed, ok=ok_n, failed=len(results) - ok_n)
    return TaskResult(results, reply, applied, changed, idx, session,
                      steps_log, backup_dir=backup_dir,
                      live_ok=bool(live_kinds) if live_kinds else None,
                      live_kinds=tuple(live_kinds) if live_kinds else None,
                      stats=stats, tests_ok=res.tests_green,
                      budget_hit=bool(getattr(res, "stop_reason", "") in (
                          "max_task_seconds", "max_task_completion_tokens",
                          "max_total_model_calls")),
                      budget_reason=str(getattr(res, "stop_reason", "") or ""),
                      schema_rejections=list(
                          getattr(agent, "schema_rejections", None) or []))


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


def run_task(root: Path, cfg, client, agent, idx, task: str, *,
             apply: bool = True, review: bool = False,
             answer_system: str | None = None,
             is_repair: bool = False,
             pinned: list | None = None,
             images: list[dict] | None = None) -> TaskResult:
    """`_run_ladder`, plus failure memory: a task that ends without a usable
    edit is remembered (files looked at, why) so a similar later task is warned
    off the same dead end; a success clears the warning. Zero-edit runs are
    also counted per profile: once `escalation_zero_edit_runs` accumulate, the
    next task carries an escalation suggestion into its ladder.

    `pinned` is an optional explicit context list (`@file`, `Class.method`);
    the prompt's own @mentions are always parsed by Agent.gather.
    `images` is an optional list of normalized image attachment dicts.
    """
    if getattr(cfg, "safe_mode", False):
        # Re-apply at the task boundary: a caller that flipped a capability
        # on after config load still cannot escape --safe-mode.
        from .. import config as config_mod
        config_mod.apply_safe_mode(cfg)
        apply = False
        review = False
    blocked = _enforce_unified_escalation(
        root, cfg, task, idx=idx, pinned_mode="task",
        previous_route=str(getattr(cfg, "_last_intent_route", "") or ""))
    if blocked is not None:
        return blocked
    from .. import memory as memory_mod
    has_saved_pinned = hasattr(cfg, "_pinned_refs")
    saved_pinned = getattr(cfg, "_pinned_refs", None)
    if pinned is not None:
        cfg._pinned_refs = [str(p).lstrip("@").strip()
                            for p in pinned if str(p).strip()]
    has_saved_images = hasattr(cfg, "_task_images")
    saved_images = getattr(cfg, "_task_images", None)
    if images is not None:
        cfg._task_images = list(images)
    try:
        journal = None
        if bool(apply) and not review:
            # A dry run / review leaves the tree byte-identical, so it must not
            # create `.pedacito/journal/...` either.
            journal = _loop_attr("_journal_open", _journal_open)(root, cfg, task)
            if journal is not None:
                try:
                    cfg._task_journal = journal
                except Exception:
                    pass
        if _loop_attr("_cancel_requested", _cancel_requested)(cfg, client):
            _loop_attr("_emit_run_cancelled", _emit_run_cancelled)(root, cfg, "task", task=(task or "")[:200])
            raise CancelledError("Stopped by user; no further work was done.")
        writes = bool(apply) and not review
        pre_entry = None
        if apply or review:
            # A review task writes only after a human sign-off, but the state
            # before the proposal is exactly what an undo must restore, so the
            # baseline is recorded here and the accepted review adds its child.
            if writes:
                _loop_attr("_recover_atomic", _recover_atomic)(root, cfg)
            pre_entry = _loop_attr("_checkpoint_task", _checkpoint_task)(
                root, cfg, task, "pre")
        if not getattr(cfg, "_auto_step", 0):
            # Standalone task (ask/chat/eval): no outer loop owns the static or
            # contract baseline, so drop any leftover one and let _run_task_once
            # record a fresh snapshot for this task.
            cfg._static_baseline = None
            cfg._contract_baseline = None
            cfg._dom_baseline = None
            cfg._frontend_baseline = None
            # Standalone tasks route here; run_loop routes before it builds the
            # agent (its _auto_step marker is set), so there is no double switch.
            client, agent = _loop_attr("_specialist_route", _specialist_route)(root, cfg, client, agent, idx,
                                              task, is_repair)
        # Opt-in trajectory export: wrap the client the task will actually use
        # (and the agent that owns it) so every gather/answer/repair call is the
        # real transcript. Capture is diagnostics: any failure here is ignored.
        capture = None
        try:
            capture = trajectories.begin(root, cfg, task, client)
            if capture is not None:
                client, agent = capture.install(client, agent)
        except Exception:
            capture = None

        def _finish_capture(result):
            """Write the trajectory; every failure is the capture's, not the
            task's. Kept here so a broken hook can never skip the task's return."""
            try:
                trajectories.finish(capture, root, cfg, result)
            except Exception:
                pass
        # Split-stage hybrid: the architect plans before the editor runs. Repair
        # rounds and scaffold/answer_system tasks keep their single-model path.
        # The interleaved engine plans and edits in one conversation, so it
        # skips the hybrid handoff entirely.
        from .. import config as config_mod
        interleaved = (answer_system is None
                       and config_mod.resolve_execution_mode(cfg) == "interleaved")
        hybrid = None
        if ((apply or review) and not is_repair and answer_system is None
                and not interleaved and _loop_attr("hybrid_active", hybrid_active)(cfg)):
            hybrid = _loop_attr("_hybrid_stage1", _hybrid_stage1)(root, cfg, client, agent, idx, task)
        saved_mode = getattr(cfg, "answer_mode", "")
        if hybrid is not None:
            # Stage 1 -> 2 handoff: give the editor's server the VRAM, then
            # inject the blueprint. Continue mode reuses only the gather
            # conversation, so Stage 2 must rebuild its context to see the plan.
            _loop_attr("_hybrid_evict", _hybrid_evict)(cfg, str(getattr(hybrid["client"].cfg, "base_url", "") or ""),
                          str(getattr(cfg, "base_url", "") or ""))
            label = f"Hybrid Stage 2 (Editor): {cfg.model}"
            print(f"\n[{label}]", file=sys.stderr)
            workspace.log_event(root, label)
            try:
                events_mod.get(root, cfg).emit(
                    "hybrid_stage", stage=2, role="editor",
                    model=str(getattr(cfg, "model", "") or ""),
                    provider=str(getattr(cfg, "active_profile", "") or ""),
                    label=label)
            except Exception:
                pass
            cfg._hybrid_blueprint = hybrid["blueprint"]
            cfg.answer_mode = "rebuild"
        try:
            if interleaved:
                tr = _loop_attr("_run_interleaved_task", _run_interleaved_task)(root, cfg, client, agent, idx, task,
                                           apply=apply, review=review,
                                           capture=capture)
            else:
                tr = _loop_attr("_run_ladder", _run_ladder)(root, cfg, client, agent, idx, task, apply=apply,
                                 review=review, answer_system=answer_system,
                                 is_repair=is_repair)
        except BaseException:
            # A cancelled or failed run still leaves the exchanged messages that
            # did happen; write them before propagating the original exception.
            _finish_capture(None)
            raise
        finally:
            if hybrid is not None:
                cfg.answer_mode = saved_mode
                cfg._hybrid_blueprint = ""
        if hybrid is not None:
            _loop_attr("_hybrid_finish", _hybrid_finish)(root, cfg, client, hybrid, tr)
        if not interleaved:
            # The zero-edit fallback re-runs _run_ladder on another model; the
            # interleaved engine already owns its own retries and escalation.
            tr = _loop_attr("_specialist_zero_edit_fallback", _specialist_zero_edit_fallback)(
                root, cfg, client, idx, task, tr,
                dict(apply=apply, review=review, answer_system=answer_system,
                     is_repair=is_repair))
        if answer_system is not None or review or not getattr(cfg, "use_memory", True):
            if writes:
                post_entry = _loop_attr("_checkpoint_task", _checkpoint_task)(
                    root, cfg, task, "post")
                _bind_task_checkpoints(tr, pre_entry, post_entry)
            _finish_capture(tr)
            return tr
        try:
            if any(r.ok for r in tr.results) or tr.changed or _loop_attr("_is_noop", _is_noop)(tr.reply):
                memory_mod.clear_attempts(root, task)
                memory_mod.clear_zero_edit(root, cfg)
                # The profile un-stuck itself: drop this task's lease strikes and
                # any escalation suggestion its earlier failures queued up.
                strikes = getattr(cfg, "_lease_strikes", None)
                if strikes:
                    strikes.pop(" ".join((task or "").split())[:200], None)
                if getattr(cfg, "_pending_escalation_reason", ""):
                    cfg._pending_escalation_reason = ""
            else:
                looked = [ln.split(None, 2)[-1][:60] for ln in tr.steps
                          if " read " in f" {ln} "][:4]
                why = ("fabricated edits" if tr.fabricated
                       else "no valid edit was produced")
                memory_mod.note_attempt(root, task, why, looked)
                threshold = int(getattr(cfg, "escalation_zero_edit_runs", 3) or 0)
                if threshold > 0:
                    n = memory_mod.note_zero_edit(root, cfg)
                    if n >= threshold:
                        profile = getattr(cfg, "active_profile", "") or "(default)"
                        _loop_attr("_suggest_escalation", _suggest_escalation)(
                            root, cfg,
                            f"{n} consecutive zero-edit runs on profile "
                            f"'{profile}'; a stronger model may succeed where "
                            "this one keeps producing no usable edit",
                            pending=True)
        except Exception:
            pass
        if writes:
            post_entry = _loop_attr("_checkpoint_task", _checkpoint_task)(
                root, cfg, task, "post")
            _bind_task_checkpoints(tr, pre_entry, post_entry)
        _finish_capture(tr)
        return tr
    finally:
        # Record the terminal journal entry before the deadline is cleared, so
        # a task that ends (or crashes into this finally) is never left as an
        # incomplete task for crash recovery. The outcome reflects HOW the task
        # ended: a propagating cancellation is "cancelled", any other exception
        # "failed", and a clean return "completed".
        exc_type = sys.exc_info()[0]
        if exc_type is None:
            status = "completed"
        elif issubclass(exc_type, CancelledError):
            status = "cancelled"
        else:
            status = "failed"
        _loop_attr("_journal_close", _journal_close)(cfg, status=status)
        # The task's wall-clock budget is over: clear the deadline so the next
        # task's (or a post-task summary refresh's) requests are not clamped
        # by a stale deadline.
        try:
            cfg._task_deadline = 0.0
        except Exception:
            pass
        if pinned is not None:
            if has_saved_pinned:
                cfg._pinned_refs = saved_pinned
            elif hasattr(cfg, "_pinned_refs"):
                delattr(cfg, "_pinned_refs")
        if images is not None:
            if has_saved_images:
                cfg._task_images = saved_images
            elif hasattr(cfg, "_task_images"):
                delattr(cfg, "_task_images")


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


def _rollback_attempt(root: Path, cfg, attempt_tr: TaskResult | None,
                      idx=None):
    bdir = getattr(attempt_tr, "backup_dir", None) if attempt_tr else None
    cur_idx = idx if idx is not None else getattr(attempt_tr, "idx", None)
    if not bdir:
        return cur_idx
    return _loop_attr("_restore_backups", _restore_backups)(root, cfg, bdir, cur_idx)


def _policy_denied(tr) -> bool:
    """True when a result explicitly says the requested action was policy-blocked."""
    return any("denied by policy" in str(getattr(result, "message", "")).lower()
               for result in (getattr(tr, "results", None) or ()))


def _run_ladder(root: Path, cfg, client, agent, idx, task: str, *,
                apply: bool = True, review: bool = False,
                answer_system: str | None = None,
                is_repair: bool = False) -> TaskResult:
    """Run a task ladder while keeping inferred verification flags task-local."""
    saved_checks: dict[str, bool] | None = None
    try:
        if apply and not review and not is_repair:
            saved_checks = _loop_attr(
                "_infer_task_checks", _infer_task_checks)(root, cfg, task)
        return _run_ladder_inner(
            root, cfg, client, agent, idx, task, apply=apply, review=review,
            answer_system=answer_system, is_repair=is_repair)
    finally:
        _loop_attr(
            "_restore_task_checks", _restore_task_checks)(cfg, saved_checks)


def _run_ladder_inner(root: Path, cfg, client, agent, idx, task: str, *,
                apply: bool = True, review: bool = False,
                answer_system: str | None = None,
                is_repair: bool = False) -> TaskResult:
    """`_run_task_once`, plus the bounded recovery ladder: an unreachable or
    failing worker falls over to the `fallback` role's model, and a task that
    ends with NO edit applied gets one more attempt on the `escalate` role's
    (stronger) model. A recorded escalation reason (two no-progress leases, a
    semantic test failure that outlived the repair rounds, or the per-profile
    zero-edit statistic) earns the same retry even when edits DID land -- a
    patch that applies but does not work is still a failed task. Each rung is
    used at most once per task, and only when that role is configured, so a
    local model's bad day cannot silently burn a hosted budget. When no
    distinct `escalate` role exists, a fired reason earns ONE same-model
    retry with the edit style flipped (#49) instead of nothing."""
    from .. import roles as roles_mod
    from ..llm import BudgetExceeded, CancelledError
    cfg._task_mutations = []      # a fresh gather-mutation ledger per task
    # Files that exist BEFORE this task's gather: the repair test-lock (#46)
    # protects exactly these test files, never ones the task itself creates.
    _files = getattr(idx, "files", None)
    cfg._task_preexisting = ({fileio.path_key(f) for f in _files}
                             if _files is not None else None)
    # A reason queued by the previous task's failure memory (the zero-edit
    # statistic) carries into this task; reasons recorded DURING this task
    # (lease strikes, semantic failures) join it, first reason wins.
    cfg._task_escalation_reason = getattr(cfg, "_pending_escalation_reason", "")
    cfg._pending_escalation_reason = ""
    kw = dict(apply=apply, review=review, answer_system=answer_system,
              is_repair=is_repair)
    # Proactive two-path escalation (arXiv:2611.16414): a structurally complex
    # task goes straight to the `escalate` role, skipping the worker attempt.
    # Off by default (cfg.proactive_escalation), so reactive-only escalation
    # is byte-for-byte unchanged.
    if getattr(cfg, "proactive_escalation", False):
        esc = roles_mod.client_for(cfg, "escalate", client)
        reason = roles_mod.proactive_escalation_reason(cfg, task, idx)
        if reason and esc is not client and apply and not review:
            print(f"\n[proactive escalation: {reason}; running on the "
                  "`escalate` role's model]", file=sys.stderr)
            workspace.log_event(root, f"proactive escalation to the escalate "
                                      f"role: {reason}", "WARN")
            import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
            cfg._task_mutations = []
            try:
                return _loop_attr("_run_task_once", _run_task_once)(root, cfg, esc, Agent(idx, esc, cfg), idx,
                                      task, **kw)
            except LLMError as e:
                # The escalate model is unreachable mid-run: fall back to the
                # ordinary worker ladder rather than dropping the task.
                print(f"[proactive escalation failed ({str(e).splitlines()[0][:100]})"
                      f"; running on the worker]", file=sys.stderr)
        if reason and esc is not client:
            # A dry run / review still records the suggestion for telemetry.
            cfg._task_escalation_reason = reason
    try:
        tr = _loop_attr("_run_task_once", _run_task_once)(root, cfg, client, agent, idx, task, **kw)
    except (BudgetExceeded, CancelledError):
        raise
    except LLMError as e:
        fb = roles_mod.client_for(cfg, "fallback", client)
        if fb is client:
            raise
        print(f"\n[worker failed ({str(e).splitlines()[0][:100]}); falling "
              f"back to the `fallback` role's model]", file=sys.stderr)
        workspace.log_event(root, f"fallback to role model after: {e}", "WARN")
        import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
        return _loop_attr("_run_task_once", _run_task_once)(root, cfg, fb, Agent(idx, fb, cfg), idx, task,
                              **kw)
    if _loop_attr("_policy_denied", _policy_denied)(tr):
        # Policy refusals are terminal; another model or edit style cannot
        # legitimately turn a denied operation into an allowed one.
        return tr
    if answer_system is not None or review:
        return tr
    if not getattr(cfg, "auto_escalate", True):
        return tr
    esc = roles_mod.client_for(cfg, "escalate", client)
    reason = getattr(cfg, "_task_escalation_reason", "")
    if reason and apply and esc is not client:
        print(f"\n[escalation suggested ({reason}); one more attempt on the "
              "`escalate` role's model]", file=sys.stderr)
        workspace.log_event(root, f"escalating task to the escalate role: "
                                  f"{reason}", "WARN")
        import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
        wrote1 = (tr.applied or bool(getattr(tr, "changed", None))
                  or any(r.ok for r in tr.results)
                  or bool(getattr(cfg, "_task_mutations", None)))
        base_idx = tr.idx
        if apply and wrote1 and getattr(tr, "tests_ok", None) is not True:
            base_idx = _loop_attr("_rollback_attempt", _rollback_attempt)(root, cfg, tr, base_idx)
        cfg._task_mutations = []
        tr2 = _loop_attr("_run_task_once", _run_task_once)(root, cfg, esc, Agent(base_idx, esc, cfg),
                             base_idx, task, **kw)
        landed2 = any(r.ok for r in tr2.results) or bool(getattr(tr2, "changed", None))
        if not landed2:
            _loop_attr("_rollback_attempt", _rollback_attempt)(root, cfg, tr2)
            return tr
        landed1 = getattr(tr, "settled", tr.applied) and (any(r.ok for r in tr.results) or bool(getattr(tr, "changed", None)))
        # Keep the first attempt only when it landed a GREEN result and the
        # escalated one came back red; otherwise the stronger model's work
        # wins (it was asked precisely because the first verdict was broken).
        if landed1 and getattr(tr, "tests_ok", None) is True \
                and getattr(tr2, "tests_ok", None) is False:
            _loop_attr("_rollback_attempt", _rollback_attempt)(root, cfg, tr2)
            return tr
        return tr2
    if reason and apply and esc is client:
        # #49: a reason fired but there is no distinct escalate profile.
        # Instead of dropping the reason, give the task ONE more attempt on
        # the SAME client and budgets with the edit style flipped: a model
        # stuck on exact-quote SEARCH blocks often lands SYMBOL splices, and
        # vice versa. Green runs never reach this branch.
        landed1 = getattr(tr, "settled", tr.applied) and (any(r.ok for r in tr.results) or bool(getattr(tr, "changed", None)))
        if getattr(tr, "tests_ok", None) is True:
            return tr                     # green: nothing to recover
        if landed1 and getattr(tr, "tests_ok", None) is not False:
            return tr                     # landed, no red verdict: leave it
        if not landed1 and _loop_attr("_is_noop", _is_noop)(tr.reply):
            return tr                     # a coherent "nothing to change"
        style = getattr(cfg, "edit_style", None)
        flipped = "quote" if style == "anchor" else "anchor"
        print(f"\n[escalation suggested ({reason}); no `escalate` role -- one "
              f"retry with the {flipped} edit style on the same model]",
              file=sys.stderr)
        workspace.log_event(root, f"strategy_shift: edit_style {style} -> "
                                  f"{flipped}: {reason}", "WARN")
        import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
        wrote1 = (tr.applied or bool(getattr(tr, "changed", None))
                  or any(r.ok for r in tr.results)
                  or bool(getattr(cfg, "_task_mutations", None)))
        base_idx = tr.idx
        if apply and wrote1:
            base_idx = _loop_attr("_rollback_attempt", _rollback_attempt)(root, cfg, tr, base_idx)
        cfg._task_mutations = []
        cfg.edit_style = flipped
        try:
            tr2 = _loop_attr("_run_task_once", _run_task_once)(root, cfg, client, Agent(base_idx, client, cfg),
                                 base_idx, task, **kw)
        finally:
            cfg.edit_style = style
        landed2 = getattr(tr2, "settled", tr2.applied) and (any(r.ok for r in tr2.results) or bool(getattr(tr2, "changed", None)))
        if not landed2:
            _loop_attr("_rollback_attempt", _rollback_attempt)(root, cfg, tr2)
            return tr                     # the retry landed nothing: keep first
        if getattr(tr, "tests_ok", None) is False \
                and getattr(tr2, "tests_ok", None) is False:
            _loop_attr("_rollback_attempt", _rollback_attempt)(root, cfg, tr2)
            return tr                     # both proven red: keep the first
        return tr2
    if esc is client or bool(getattr(tr, "settled", False)
                             or (getattr(tr, "applied", False)
                                 and (any(r.ok for r in tr.results)
                                      or bool(getattr(tr, "changed", None))))):
        return tr
    if any(r.ok for r in tr.results) and not apply:
        return tr                      # a dry run that produced a valid diff
    if _loop_attr("_is_noop", _is_noop)(tr.reply):
        return tr                      # a coherent "nothing to change"
    print("\n[no edit landed; one more attempt on the `escalate` role's "
          "model]", file=sys.stderr)
    workspace.log_event(root, "escalating a failed task to the escalate role",
                        "WARN")
    import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent
    wrote1 = (tr.applied or bool(getattr(tr, "changed", None))
              or any(r.ok for r in tr.results)
              or bool(getattr(cfg, "_task_mutations", None)))
    base_idx = tr.idx
    if apply and wrote1:
        base_idx = _loop_attr("_rollback_attempt", _rollback_attempt)(root, cfg, tr, base_idx)
    cfg._task_mutations = []
    tr2 = _loop_attr("_run_task_once", _run_task_once)(root, cfg, esc, Agent(base_idx, esc, cfg), base_idx,
                         task, **kw)
    landed2 = any(r.ok for r in tr2.results) or (
        not tr2.results and bool(getattr(tr2, "changed", None)))
    if not landed2:
        _loop_attr("_rollback_attempt", _rollback_attempt)(root, cfg, tr2)
        return tr
    return tr2


def _run_task_once(root: Path, cfg, client, agent, idx, task: str, *,
                   apply: bool = True, review: bool = False,
                   answer_system: str | None = None,
                   is_repair: bool = False) -> TaskResult:
    """Run ONE task through the inner loop: gather source, answer (or edit),
    apply or review, re-index the touched files, and write a session log.

    `agent` and `idx` are passed in so the caller controls freshness (`auto`
    hands each task a brand-new Agent; `ask`/`chat` reuse one). `answer_system`,
    when given, replaces the default edit brief (used to implement scaffold
    stubs rather than edit existing code)."""
    when = workspace.stamp()
    # Keep the hidden-reasoning fallback through retries/rebuilds within this
    # task, but don't carry it into the user's next independent task.
    if hasattr(client, "_disable_thinking_after_empty"):
        client._disable_thinking_after_empty = False
    wants_write = apply or review
    if (_loop_attr("_static_enabled", _static_enabled)(cfg) and not getattr(cfg, "_auto_step", 0)
            and getattr(cfg, "_static_baseline", None) is None):
        # Standalone ask/chat/eval run: diff the gate against the project as
        # it stands, so pre-existing undefined names are not blamed on this
        # task (the `auto` loop records this per step instead).
        _loop_attr("_capture_static_baseline", _capture_static_baseline)(root, cfg)
    if (_loop_attr("_frontend_enabled", _frontend_enabled)(cfg) and not getattr(cfg, "_auto_step", 0)
            and getattr(cfg, "_frontend_baseline", None) is None):
        _loop_attr("_capture_frontend_baseline", _capture_frontend_baseline)(root, cfg)
    if (getattr(cfg, "interface_lock", True)
            and not getattr(cfg, "_auto_step", 0)
            and getattr(cfg, "_contract_baseline", None) is None):
        _loop_attr("_capture_contract_baseline", _capture_contract_baseline)(root, cfg)
    if (_loop_attr("_lang_gates_enabled", _lang_gates_enabled)(cfg)
            and not getattr(cfg, "_auto_step", 0)
            and getattr(cfg, "_lang_baseline", None) is None):
        _loop_attr("_capture_lang_baseline", _capture_lang_baseline)(root, cfg)
    backup_dir = (workspace.new_backup_dir(root, when, unique=True)
                  if wants_write and cfg.backup else None)
    t_started = time.time()
    usage0 = _snapshot_stats(client)
    workspace.log_event(root, f"task: {_loop_attr('safe_text', safe_text)(task, cfg)}")
    todo_mod.clear(root)          # a fresh checklist per task; auto has PLAN.md
    _loop_attr("_fire", _fire)(cfg, root, "pre_task", task=task[:500])
    print("\n--- looking things up ---", file=sys.stderr)
    cfg._task_refusals = []       # guard refusals of THIS attempt (BUG-03)
    gathered = agent.gather(task, backup_dir=backup_dir, is_repair=is_repair)
    blueprint = str(getattr(cfg, "_hybrid_blueprint", "") or "")
    if blueprint:
        # Hybrid Stage 2: the architect's plan rides ahead of everything the
        # editor gathered, so the cheap model implements instead of guessing.
        gathered = ("HYBRID_BLUEPRINT (from the architect model -- implement "
                    "this plan; it already names the root cause, target "
                    "files, exact signatures and edge cases):\n"
                    + blueprint + "\n\n" + (gathered or ""))
    # Files a gather-phase action wrote/moved/deleted (write/append/move/
    # delete/rename). A worker that finishes the job with gather actions --
    # the deepclitest pattern -- produces no answer-phase edit blocks, and
    # its mutations used to bypass post-edit verification entirely.
    gather_mut = list(getattr(cfg, "_task_mutations", None) or ())
    gather_refused = list(getattr(cfg, "_task_refusals", None) or ())
    gather_gate = (_loop_attr("_lsp_gate_begin", _lsp_gate_begin)(root, cfg, gather_mut, written=True)
                   if gather_mut else None)
    tests_ok = None
    tests_preexisting_only = False
    try:
        cfg._tests_infra_kind = ""   # WP-8104: infra not_run vs failed
    except Exception:
        pass
    print("--- answering ---\n", file=sys.stderr)
    from .. import verify as verify_mod
    findings: list = []
    truncated = False
    refusal = ""
    contradicted = False
    fabricated = False       # reply's only blocks were no-ops
    fabricated_only = False  # ...and the reply did not declare "no changes"
    intents: list = []
    structured = (answer_system is None
                  and getattr(cfg, "edit_mode", "legacy") == "structured")
    if (answer_system is None and apply and not review
            and not structured
            and hasattr(agent, "incremental_eligible")
            and agent.incremental_eligible(task)):
        intents = agent.plan_edit_intents(task, gathered)
        if len(intents) < 2:
            intents = []          # single target: the ordinary reply is cheaper
    incremental = bool(intents) and not structured

    def _mark_fabricated(text: str) -> str:
        """Record null-only blocks; add the "No changes" marker only when the
        reply itself was not already an honest "no changes" declaration."""
        nonlocal fabricated, fabricated_only
        fabricated = True
        if _loop_attr("_is_noop", _is_noop)(text):
            return text
        fabricated_only = True
        return (text.rstrip() + "\n\n[No changes: every edit block in the "
                "reply was a no-op (SEARCH == REPLACE) and was discarded; "
                "nothing was written.]")

    if structured:
        # Structured mode (WP-4101B): one strict JSON reply, generated and
        # re-asked (bounded) inside agent.answer, then parsed, locally guarded
        # and applied atomically inside agent.apply. No legacy block parsing
        # and no salvage; a rejected reply lands as failed results, never a
        # half-written batch.
        raw_reply = agent.answer(task, gathered, system=answer_system)
        edit_files = _structured_files(raw_reply)
        pre = _loop_attr("_fire", _fire)(cfg, root, "pre_edit", files=edit_files, task=task[:300])
        baseline_tests = None
        if apply and not review and edit_files and getattr(
                cfg, "verify_tests", False) \
                and (getattr(cfg, "allow_shell", False)
                     or _loop_attr("_test_run_consent", _test_run_consent)(cfg)):
            baseline_tests = _loop_attr("_run_tests", _run_tests)(idx, cfg, edit_files)
            _loop_attr("_note_baseline_lesson_run", _note_baseline_lesson_run)(root, cfg, baseline_tests)
        if apply and not review:
            _loop_attr("_capture_dom_baseline", _capture_dom_baseline)(root, cfg, edit_files)
        if pre.denied:
            print(f"  [edits blocked by a pre_edit hook: {pre.message}]",
                  file=sys.stderr)
            results = [Result(False, f, f"blocked by a pre_edit hook: "
                                        f"{pre.message}") for f in edit_files]
            reply = raw_reply
        else:
            lsp_gate = (_loop_attr("_lsp_gate_begin", _lsp_gate_begin)(root, cfg, edit_files)
                        if apply and not review and edit_files else None)
            results, reply = agent.apply(
                raw_reply, dry_run=review or not apply, task=task,
                gathered=gathered, backup_dir=None if review else backup_dir)
            if apply and not review and (
                    any(r.ok for r in results) or gather_mut):
                _loop_attr("_fire", _fire)(cfg, root, "post_edit",
                      files=sorted({r.file for r in results if r.ok}
                                   | set(gather_mut)))
                results, reply, tests_ok, tests_preexisting_only = \
                    _loop_attr("_post_edit_tests", _post_edit_tests)(
                        root, cfg, agent, idx, task, results, reply,
                        backup_dir, baseline_tests,
                        sorted(set(edit_files) | set(gather_mut)),
                        collect=findings,
                        lsp=_loop_attr("_lsp_gate_settle", _lsp_gate_settle)(
                            root, cfg,
                            lsp_gate if any(r.ok for r in results) else None,
                            gather_gate))
    elif incremental:
        # One symbol hunk at a time, each dry-applied and verified
        # before it is written. The full impacted-test/lint pass runs once,
        # after the last hunk, exactly like the ordinary apply path.
        edit_files = sorted({
            fileio_norm(i.get("file", "")) for i in intents if i.get("file")})
        pre = _loop_attr("_fire", _fire)(cfg, root, "pre_edit", files=edit_files, task=task[:300])
        baseline_tests = None
        if edit_files and getattr(cfg, "verify_tests", False) \
                and (getattr(cfg, "allow_shell", False)
                     or _loop_attr("_test_run_consent", _test_run_consent)(cfg)):
            baseline_tests = _loop_attr("_run_tests", _run_tests)(idx, cfg, edit_files)
            _loop_attr("_note_baseline_lesson_run", _note_baseline_lesson_run)(root, cfg, baseline_tests)
        _loop_attr("_capture_dom_baseline", _capture_dom_baseline)(root, cfg, edit_files)
        lint_baseline: dict = {}
        if getattr(cfg, "post_edit_check", True):
            try:
                lint_baseline = diagnostics.quick_findings(root, edit_files)
            except Exception:
                lint_baseline = {}
        lsp_gate = None
        if pre.denied:
            print(f"  [edits blocked by a pre_edit hook: {pre.message}]",
                  file=sys.stderr)
            results = [Result(False, f, f"blocked by a pre_edit hook: "
                                        f"{pre.message}") for f in edit_files]
            reply = raw_reply = ""
        else:
            lsp_gate = _loop_attr("_lsp_gate_begin", _lsp_gate_begin)(root, cfg, edit_files)
            results, reply, findings = agent.apply_edit_intents(
                task, gathered, intents, backup_dir=backup_dir,
                verbose=True)
            raw_reply = reply
            landed = sum(1 for r in results if r.ok)
            if results and landed and landed < len(results):
                # The same mixed state the model was told about, in the
                # session log: a later reader of this run must not take
                # "11 of 12 applied" for a finished feature.
                missing = ", ".join(sorted({r.file for r in results
                                            if not r.ok})[:8])
                workspace.log_event(
                    root, f"incremental batch PARTIALLY applied: {landed} of "
                          f"{len(results)} block(s) landed; not applied: "
                          f"{missing}", "WARN")
            lsp_items = _loop_attr("_lsp_gate_settle", _lsp_gate_settle)(
                root, cfg, lsp_gate if any(r.ok for r in results) else None,
                gather_gate)
            findings = verify_mod.dedupe_findings(list(findings))
            for f in findings:
                workspace.log_event(root, f"verify: {f.render()}",
                                    "WARN" if f.severity == "warn" else "ERROR")
            if any(r.ok for r in results) or gather_mut:
                _loop_attr("_fire", _fire)(cfg, root, "post_edit",
                      files=sorted({r.file for r in results if r.ok}
                                   | set(gather_mut)))
                results, reply, tests_ok, tests_preexisting_only = _loop_attr("_post_edit_tests", _post_edit_tests)(
                    root, cfg, agent, idx, task, results, reply,
                    backup_dir, baseline_tests,
                    sorted(set(edit_files) | set(gather_mut)),
                    collect=findings, lsp=lsp_items)
                results, reply = _loop_attr("_post_edit_lint_incremental", _post_edit_lint_incremental)(
                    root, cfg, agent, task, results, reply, backup_dir,
                    lint_baseline)
    else:
        raw_reply = agent.answer(task, gathered, system=answer_system)
        if answer_system is None and parse_edits(raw_reply) \
                and not _edit_refusal_head(raw_reply):
            # Several candidates, scored by the free deterministic checks (opt-in).
            if int(getattr(cfg, "best_of", 1) or 1) > 1 \
                    and hasattr(agent, "best_of"):
                raw_reply = agent.best_of(task, raw_reply, gathered)
            # Check the proposed edits BEFORE anything is written: unread code,
            # placeholders, stale references, unaddressed requirements.
            if hasattr(agent, "preflight"):
                raw_reply, findings = agent.preflight(task, raw_reply, gathered)
                findings = verify_mod.dedupe_findings(findings)
                for f in findings:
                    workspace.log_event(root, f"verify: {f.render()}",
                                        "WARN" if f.severity == "warn"
                                        else "ERROR")
        elif answer_system is None and not parse_edits(raw_reply):
            # P1a shadow mode: a no-edit reply gets the grounded-prose checks
            # logged (citations, ungrounded identifiers, unaddressed
            # requirements), never acted on. A repair prompt is harness
            # diagnostic text, not user requirements: mining it produced
            # coverage clauses like 'Fix these first:' (BUG-314).
            if not is_repair:
                try:
                    from .. import verify as verify_mod
                    for f in verify_mod.prose_shadow(agent, task, raw_reply):
                        workspace.log_event(root, f"prose: {f.render()}", "WARN")
                except Exception:
                    pass
        truncated = bool(getattr(client, "stream_truncated", False))
        if truncated:
            workspace.log_event(root, "answer reply truncated at the output "
                                      "limit", "WARN")
        refusal = _edit_refusal_head(raw_reply)
        contradicted = bool(refusal) and bool(parse_edits(raw_reply))

        if contradicted:
            # A reply that OPENS by refusing yet contains blocks is a small-
            # model coherence failure, not intent: honor the refusal, discard
            # the blocks.
            print(f"  [reply opens by refusing edits (\"{refusal}\") but "
                  f"contains edit blocks; honoring the refusal and discarding "
                  f"them]", file=sys.stderr)
            workspace.log_event(root, f"reply refused edits ('{refusal}') but "
                                      f"contained edit blocks; blocks "
                                      f"discarded", "WARN")
            results, reply = [], raw_reply
        else:
            edit_files = sorted({e.file for e in parse_edits(raw_reply)})
            pre = _loop_attr("_fire", _fire)(cfg, root, "pre_edit", files=edit_files, task=task[:300])
            baseline_tests = None
            if apply and not review and edit_files and getattr(
                    cfg, "verify_tests", False) \
                    and (getattr(cfg, "allow_shell", False)
                         or _loop_attr("_test_run_consent", _test_run_consent)(cfg)):
                baseline_tests = _loop_attr("_run_tests", _run_tests)(idx, cfg, edit_files)
                _loop_attr("_note_baseline_lesson_run", _note_baseline_lesson_run)(root, cfg, baseline_tests)
            if apply and not review:
                _loop_attr("_capture_dom_baseline", _capture_dom_baseline)(root, cfg, edit_files)
            if pre.denied:
                print(f"  [edits blocked by a pre_edit hook: {pre.message}]",
                      file=sys.stderr)
                results = [Result(False, f, f"blocked by a pre_edit hook: "
                                            f"{pre.message}")
                           for f in edit_files]
                reply = raw_reply
            else:
                lsp_gate = (_loop_attr("_lsp_gate_begin", _lsp_gate_begin)(root, cfg, edit_files)
                            if apply and not review and edit_files else None)
                results, reply = agent.apply(
                    raw_reply, dry_run=review or not apply, task=task,
                    gathered=gathered,
                    backup_dir=None if review else backup_dir)
                if apply and not review and answer_system is None \
                        and not is_repair and hasattr(agent, "_coverage_pass"):
                    # BUG-213: the ordinary answer path owes the same
                    # batch-level coverage verdict and ONE bounded follow-up
                    # the incremental microloop runs; a zero-intent answer
                    # run used to skip both because it never entered
                    # apply_edit_intents. The guard must NOT require results:
                    # a zero-edit answer is exactly the case that owes the
                    # coverage verdict. Preflight findings were already
                    # logged above: only the new ones reach the log here.
                    logged = {(f.kind, f.file, f.message) for f in findings}
                    results, reply, findings = agent._coverage_pass(
                        task, gathered, results, reply, findings,
                        backup_dir=backup_dir, verbose=True)
                    findings = verify_mod.dedupe_findings(findings)
                    for f in findings:
                        key = (f.kind, f.file, f.message)
                        if key in logged:
                            continue
                        logged.add(key)
                        workspace.log_event(
                            root, f"verify: {f.render()}",
                            "WARN" if f.severity == "warn" else "ERROR")
                    edit_files = sorted(
                        set(edit_files) | {r.file for r in results if r.file})
                if apply and not review and (
                        any(r.ok for r in results) or gather_mut):
                    _loop_attr("_fire", _fire)(cfg, root, "post_edit",
                          files=sorted({r.file for r in results if r.ok}
                                       | set(gather_mut)))
                    results, reply, tests_ok, tests_preexisting_only = _loop_attr("_post_edit_tests", _post_edit_tests)(
                        root, cfg, agent, idx, task, results, reply,
                        backup_dir, baseline_tests,
                        sorted(set(edit_files) | set(gather_mut)),
                        collect=findings,
                        lsp=_loop_attr("_lsp_gate_settle", _lsp_gate_settle)(
                            root, cfg,
                            lsp_gate if any(r.ok for r in results) else None,
                            gather_gate))
            if not results and getattr(agent, "noop_discards", None):
                # The reply's only blocks were null edits (SEARCH == REPLACE)
                # dropped by parse_edits: the model had concluded no edit was
                # needed. Honor that instead of re-asking for "real" blocks
                # (the marker matches _is_noop, so the re-ask below is skipped).
                files = ", ".join(dict.fromkeys(agent.noop_discards))
                workspace.log_event(root, f"reply emitted only no-op edit "
                                          f"block(s) ({files}); treated as a "
                                          f"refusal to edit", "WARN")
                reply = _mark_fabricated(reply)
    if not incremental and not structured and not results \
            and not _loop_attr("_is_noop", _is_noop)(reply) \
            and not contradicted and not gather_mut:
        # Zero edit blocks: one bounded recovery (honour read tool-calls or
        # re-ask with the edit protocol). Skipped for no-op replies ("already
        # complete") and refusals, which are coherent about doing nothing,
        # and for gather-only runs: the mutation ledger proves the work
        # landed during the lookup phase, so pressing the reply for "real"
        # blocks would only invite fabricated no-ops.
        rec = _loop_attr("_recover_no_edit_reply", _recover_no_edit_reply)(
            root, agent, task, gathered, reply,
            dry_run=review or not apply,
            backup_dir=None if review else backup_dir,
            answer_system=answer_system)
        if rec is not None:
            results, reply = rec
            if results:
                workspace.log_event(
                    root, "answer re-asked; recovered edit blocks", "INFO")
                if apply and not review:
                    # The recovered reply applied edits on its own path; run
                    # the same post-edit test evidence the main apply gets.
                    _loop_attr("_fire", _fire)(cfg, root, "post_edit",
                          files=sorted({r.file for r in results if r.ok}))
                    results, reply, tests_ok, tests_preexisting_only = _loop_attr("_post_edit_tests", _post_edit_tests)(
                        root, cfg, agent, idx, task, results, reply,
                        backup_dir, None,
                        sorted({e.file for e in parse_edits(reply)}),
                        collect=findings)
            else:
                # The "No changes:" declaration is now the reply (run_loop
                # keys its refusal path off _is_noop(tr.reply)).
                workspace.log_event(root, "re-ask declared no changes; "
                                          "honored as a refusal to edit",
                                    "WARN")
        elif not contradicted and getattr(agent, "noop_discards", None):
            # The re-ask itself produced only null edits: same treatment.
            files = ", ".join(dict.fromkeys(agent.noop_discards))
            workspace.log_event(root, f"re-ask produced only no-op edit "
                                      f"block(s) ({files}); treated as a "
                                      f"refusal to edit", "WARN")
            reply = _mark_fabricated(reply)
    if (not incremental and not structured and not results
            and not contradicted and not fabricated
            and not _loop_attr("_is_noop", _is_noop)(reply) and not gather_mut):
        # A "no changes" declaration is a decision, not a parse failure, and
        # a gather-only run wrote its changes with tool actions instead of
        # blocks -- neither belongs in the log as an ERROR.
        workspace.log_event(root, "no edit blocks parsed from the reply", "ERROR")
    elif results:
        for r in results:
            workspace.log_event(
                root, f"{'applied' if r.ok else 'FAILED'} {r.file}: {r.message}",
                "ERROR" if not r.ok else "INFO")
    # R8 provenance for the result frame (BUG-215): the tracker's clause map
    # used to reach only the review page; JSONL/RPC clients got bare edits.
    tracker = getattr(agent, "requirements", None)
    clauses: dict = {}
    clause_texts: dict = {}
    unaccepted: list = []
    if tracker is not None and getattr(tracker, "task", "") == task:
        clauses = tracker.clause_map()
        clause_texts = tracker.clause_texts()
        unaccepted = [req.req_id or req.text for req in tracker
                      if req.is_edit and req.state in (
                          verify_mod.REQ_UNLOCATED, verify_mod.REQ_LOCATED,
                          verify_mod.REQ_READ)]
    # One finding per clause, not per gate that re-checked it (BUG-207).
    findings = verify_mod.dedupe_findings(findings)
    task_ok = False if gather_refused else None
    if gather_refused and apply and not review:
        from ..config import atomic_edits_enabled
        print(f"  [refused by a protected/sensitive/policy guard: "
              f"{', '.join(gather_refused[:8])}]", file=sys.stderr)
        workspace.log_event(
            root, "gather-phase write refused by a protected/sensitive/policy "
                  f"guard: {', '.join(gather_refused[:8])}", "ERROR")
        if atomic_edits_enabled(cfg):
            if backup_dir is not None:
                idx = _loop_attr("_restore_backups", _restore_backups)(root, cfg, backup_dir, idx)
                results = [Result(False, r.file, "rolled back: a write in this "
                                  "task was refused (atomic_edits)")
                           for r in results]
                gather_mut = []
                print("  [atomic_edits: a refused write rolled back every "
                      "change this task made]", file=sys.stderr)
                workspace.log_event(root, "atomic_edits: rolled back the "
                                          "task's changes after a refused write",
                                    "ERROR")
            else:
                print("  [atomic_edits: backups are off, so the partial "
                      "changes could not be rolled back]", file=sys.stderr)
    applied = False
    settled = False
    no_change_needed = False
    if review:
        if not parse_edits(reply):
            print("\n  The model proposed no edits.", file=sys.stderr)
        results = _loop_attr("_review", _review)(root, results, task, cfg, backup_dir, when,
                          clauses=clauses, clause_texts=clause_texts)
        applied = any(r.ok and "applied" in r.message for r in results)
        settled = applied
    else:
        _loop_attr("_report", _report)(results, dry_run=not apply)
        # WP-8103: `applied` is strictly "at least one edit Result.ok" --
        # NOT "apply mode was on" and NOT "a gather-phase write landed". A
        # run whose every block failed wrote nothing (BUG-212); a run whose
        # work all landed through gather write/append/move/delete tools is
        # `settled` but not `applied`. Gather-phase mutations are counted
        # into `settled` (and `changed`, below) so they are not lost from
        # task accounting.
        applied = bool(apply and any(r.ok for r in results))
        settled = bool(apply and (any(r.ok for r in results) or gather_mut))
        no_change_needed = bool(
            apply and not settled
            and _loop_attr("_is_noop", _is_noop)(reply))
        if apply and results and not settled:
            print(f"\n[NOTHING APPLIED: all {len(results)} edit target(s) "
                  "failed; zero files were changed]", file=sys.stderr)
            workspace.log_event(
                root, f"NOTHING APPLIED: all {len(results)} edit target(s) "
                      "failed", "ERROR")

    changed: list[str] = []
    if settled:
        reindex: list[str] = []
        for r in results:
            if not r.ok:
                continue
            if getattr(r, "deleted", False):
                # A deleted file leaves the index for good; it must not join
                # `changed` either, or lint/diagnostics receive a dead path.
                try:
                    idx.forget(r.file)
                except Exception:
                    pass
                continue
            reindex.append(r.file)
            changed.append(r.file)
        # WP-8102: batched reindex, single save.
        try:
            idx = index_mod.reindex_files(idx, reindex, cfg)
        except Exception:
            pass               # a moved file re-indexes on next refresh
        for rel in gather_mut:
            # Gather-phase writes are re-indexed by the tools themselves;
            # only files that still exist join `changed` so lint and the
            # diagnostics check never receive a deleted path.
            if rel not in changed and (root / rel).exists():
                changed.append(rel)
        agent.index = idx

    if settled and changed and int(getattr(cfg, "refresh_summaries", 0) or 0):
        try:
            from .. import roles as roles_mod
            index_mod.refresh_summaries(
                idx, roles_mod.client_for(cfg, "summarizer", client), cfg,
                limit=int(cfg.refresh_summaries), verbose=True)
        except Exception as e:                 # never fail a task over a summary
            print(f"  [summary refresh skipped: {e}]", file=sys.stderr)

    steps_log = list(getattr(agent, "steps_log", []) or [])
    session = None
    if cfg.log_sessions:
        session = workspace.write_session(root, _loop_attr("safe_text", safe_text)(task, cfg),
                                          steps_log,
                                          _loop_attr("safe_text", safe_text)(reply, cfg), results,
                                          backup_dir, when,
                                          raw_reply=_loop_attr("safe_text", safe_text)(raw_reply, cfg)
                                          if truncated else None)
        print(f"[session: {session.relative_to(root)}]", file=sys.stderr)
    stats = _task_stats(client, usage0, t_started)
    ok_n = sum(1 for r in results if r.ok)
    events_mod.get(root, cfg).emit(
        "task", task=task[:200], steps=len(steps_log), applied=applied,
        edits_ok=ok_n, edits_failed=len(results) - ok_n, changed=changed,
        findings=[f.kind for f in findings],
        answer_mode=getattr(agent, "answer_mode_used", ""),
        folds=getattr(agent, "fold_count", 0), **stats)
    events_mod.get(root, cfg).emit(
        "result", _full=True, task=task[:200], reply=reply, applied=applied,
        edits=[{"file": r.file, "ok": r.ok, "message": r.message,
                "diff": r.diff,
                "clauses": list(clauses.get(fileio_norm(r.file), ()))}
               for r in results],
        clause_texts=clause_texts, unaccepted=unaccepted)
    # Post-run hygiene, non-blocking: scan the files this task touched plus
    # the workspace's sensitive-file ignore state, then emit a masked notice
    # for the GUI banner / TUI transcript. A scan failure never fails a run.
    try:
        security_mod.emit_post_run_notice(root, cfg, files=changed)
    except Exception:
        pass
    if stats.get("calls"):
        print(f"[task: {stats['calls']} calls, {stats['prompt_tokens']:,} "
              f"in / {stats['completion_tokens']:,} out tokens, cache hit "
              f"{stats['cache_hit']:.0%}"
              + (f", {stats['cache_write_tokens']:,} written to cache"
                 if stats.get("cache_write_tokens") else "")
              + (f", ${stats['cost']:.4f}" if stats.get("cost") else "")
              + f", {stats['seconds']:.0f}s]", file=sys.stderr)
    _loop_attr("_fire", _fire)(cfg, root, "post_task", task=task[:300], applied=applied,
          files=changed, ok=ok_n, failed=len(results) - ok_n)
    _loop_attr("_journal_append", _journal_append)(cfg, "step", steps=len(steps_log),
                    title=_loop_attr("_task_title", _task_title)(task)[:200])
    if changed:
        _loop_attr("_journal_append", _journal_append)(cfg, "edit", files=changed[:200])
    _loop_attr("_journal_append", _journal_append)(cfg, "model_call", calls=int(stats.get("calls") or 0))
    return TaskResult(results, reply, applied, changed, idx, session,
                      steps_log, fabricated=fabricated_only,
                      backup_dir=backup_dir,
                      live_ok=getattr(agent, "live_evidence_ok", None),
                      live_kinds=_live_kinds_of(agent),
                      findings=findings, stats=stats, tests_ok=tests_ok,
                      tests_preexisting_only=tests_preexisting_only,
                      tests_infra=str(getattr(cfg, "_tests_infra_kind", "")
                                      or ""),
                      budget_hit=bool(getattr(agent, "_task_budget_hit", False)),
                      budget_reason=str(getattr(agent, "_task_budget_hit", "")
                                        or ""),
                      clauses=clauses, clause_texts=clause_texts,
                      unaccepted=unaccepted, ok=task_ok,
                      settled=settled, no_change_needed=no_change_needed,
                      schema_rejections=list(
                          getattr(agent, "schema_rejections", None) or []))


# Corrective re-runs are one-shot: a second identical failure is a verdict,
# not a transient. Each keeps the task unchecked so the next iteration picks
# it up again, with a one-shot note appended to its prompt.
_MAX_TASK_RETRIES = 1

_VERIFY_RETRY_NOTE = (
    "### RETRY -- THE PREVIOUS ATTEMPT NEVER RAN THE CHECK\n"
    "This exact verification was already attempted and ended without a "
    "single `run`, `screenshot`, or `browser` step: it declared live "
    "verification impossible and answered from source alone. That "
    "declaration was false -- those tools ARE available in this attempt's "
    "lookup phase. Launch the app with `run`, drive the page with "
    "`browser`, capture the evidence, and only then write the report with "
    "its VERDICT line. If a tool itself fails, quote the exact error "
    "output in the report.")

_VISUAL_RETRY_NOTE = (
    "### RETRY -- THE PREVIOUS ATTEMPT RAN THE APP BUT NEVER LOOKED AT IT\n"
    "This exact verification was already attempted: a `run` step executed, "
    "but no `browser` or `screenshot` step ever observed the result. "
    "Starting a server, a build or a test proves the process came up -- it "
    "says nothing about what the page or canvas displayed, which is what this "
    "task asks about. Open it: point the `browser` tool at the served URL "
    "(or take a `screenshot` for a desktop window), with actions that reach "
    "the state in question, and read the page text / canvas / console / "
    "network evidence it returns. Only then write the report with its VERDICT "
    "line. If the observation tool itself fails, quote its exact error.")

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
    from .. import session_ctx
    existing = session_ctx.current_run_budget(cfg)
    if existing is not None:
        return existing
    deadline, _seconds = resolve_wall_clock_deadline(
        cfg, max_minutes, now=now)
    strict = bool(getattr(cfg, "strict_cost_budget", False))
    max_cost = float(getattr(cfg, "max_cost", 0) or 0)
    if not strict:
        max_cost = 0.0
    budget = session_ctx.RunBudget(
        deadline_monotonic=deadline, max_cost_usd=max_cost,
        grace_seconds=max(0.0, float(getattr(
            cfg, "budget_grace_seconds", 8.0) or 0.0)))
    # The grace value is intentionally not a declared Config field (no docs/
    # settings parity churn); profiles may still provide it.
    session_ctx.set_run_budget(budget, cfg)
    return budget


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


def run_loop(root: Path, cfg, client, idx, plan_path: Path, *,
             apply: bool = True, verify: str = "", repair_rounds: int = 2,
             max_tasks: int = 0, max_minutes: int = 0,
             stop_on_fail: bool = True,
             answer_system: str | None = None, auto_install: bool = False,
             goal: str = "", on_task=None, strict: bool = False,
             verify_final: bool = False, validate_plan: bool = True,
             pinned: list | None = None) -> int:
    """Run the Ralph loop until the plan is empty (or a cap/stop is hit).

    Each iteration: read the plan, take the first unchecked task, run it in a
    fresh ``Agent`` (fresh context), optionally verify, then tick the task off
    and continue. Returns a process exit code (0 = no failed tasks).

    - ``apply``         write edits (callers pass True; the flag mirrors run_task).
    - ``verify``        shell command run after each task; failure triggers a
                        repair round-trip (up to repair_rounds) before the task
                        is given up on.
    - ``max_tasks``     0 = no cap; N = stop after N attempted tasks.
    - ``max_minutes``   0 = no cap; N = stop before starting a task once N
                        minutes have elapsed. The current task is not killed.
    - ``stop_on_fail``  True = halt on the first task that produces no applied
                        edit or still fails verification (the safe default);
                        False = log it and carry on to the next task.
    - ``answer_system`` replacement answer brief (used when the tasks implement
                        scaffold stubs rather than edit existing code).
    - ``auto_install``  when a verification fails on a missing third-party
                        module, pip-install it and retry (opt-in: the module
                        name comes from generated code). When off, the failure
                        is reported as a dependency problem and the code-repair
                        loop is skipped, since editing source cannot add a dep.
    - ``goal``          the user's original spec text, carried by every task
                        prompt as background so constraints the planner dropped
                        from a title still bind the worker. Forced file-reads
                        are mined from the task TITLE only (agent.task_targets).
    - ``on_task``       optional callback invoked with each completed task.
    - ``validate_plan`` check the checklist against the index before the first
                        task (WP-4104C). Warnings never block; a definite
                        containment/security/dependency error stops with 1 and
                        an invalid plan stops with 2. Scaffold's Complex path
                        validates once itself and passes False here.

    Task handling:
    - Investigation-only tasks ("Reproduce...", "Locate the cause...") are
      answered in prose and marked done without requiring edits.
    - No-op re-check items ("Verify ...", "Run the page and verify ...",
      "Check that ...", "Test that ...") are ticked done WITHOUT a worker
      session when the workspace is already green on disk: webcheck clean,
      the verify command passing, and no requirement of the title still
      owed. The loop verifies after every edit task, so a trailing re-check
      needs no diff; failing it for zero edits was the defect.
    - Verification checkpoints (titles asking to verify/confirm/observe) are
      FAILED, not ticked done, when their report says the verification did
      not succeed, when (for titles promising live observation) the session
      never drove the app (no run/browser/screenshot step), or when the answer
      phase produced no prose even after one retry. An applied edit is not
      evidence.
    - A failed checkpoint gets a FAILED LIVE TEST context note and a repair
      task inserted immediately before it; the check retries after the repair.
      Bounded per check by ``repair_rounds`` (an empty report gets no repair).
    - A verification that failed WITHOUT ever driving the app failed as a
      check RUN, not as a product test: it is re-run once with the toolset
      spelled out, then retired as unverified. Never remediated.
    - A task whose reply declares the work incomplete with zero edits applied
      is retried once, then failed -- never ticked done as a no-op.
    - ``strict`` exits 1 when a task landed edits but left a failed edit
      block (a partial application) or impacted tests still failing after
      the repair rounds; without it both are reported but the run exits 0.
    - ``verify_final`` runs the shell ``verify`` command ONCE, after the
      plan's last unchecked task, instead of after every task. A whole-goal
      check cannot pass mid-plan by definition, and the per-task gate then
      rolls back perfectly valid partial fixes; the cheap gates (syntax,
      static, frontend, contract) still veto every single step. If the run
      stops before the last task (cap, time limit, early failure) the check
      is still paid for once, for the record, after the loop.
    """
    import pedacito.agent as _agent_mod; Agent = _agent_mod.Agent

    if getattr(cfg, "safe_mode", False):
        from .. import config as config_mod
        config_mod.apply_safe_mode(cfg)
        apply = False
        verify = ""
        auto_install = False

    if pinned is not None:
        cfg._pinned_refs = [str(p).lstrip("@").strip()
                            for p in pinned if str(p).strip()]
    elif goal:
        # An Auto goal's @file/@symbol mentions apply to every generated task,
        # even when the planner shortens a task title and drops them.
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

    # WP-4104C: validate the checklist at the actual execution boundary, before
    # any task can write. Warnings are logged only; a definite plan error stops
    # the run, and an unreadable/escaping plan is invalid (exit 2).
    if validate_plan:
        try:
            from .. import plan as plan_mod
            gate_code = plan_mod.gate_plan(root, Path(plan_path), idx, cfg=cfg)
        except Exception as exc:      # validation must not become a new failure
            gate_code = None
            try:
                workspace.log_event(root, f"plan check skipped: "
                                          f"{type(exc).__name__}", "WARN")
            except Exception:
                pass
        if gate_code is not None:
            return gate_code

    attempted = 0
    done = 0
    failed = 0
    strict_bad = False
    # Tasks that ticked done with SOME of their blocks not applied: each is
    # reported at the moment it happens and in the finish line -- a partial
    # edit is by design, silence about it was the defect.
    partial_tasks: list[tuple[str, int, int]] = []
    red_tasks: list[str] = []   # WP-8104: marked [?] unverified (gate RED / tests not run)
    started_at = time.monotonic()
    # Establish the run's deadline + strict cost budget from the same anchor
    # the loop already uses, before any model load or lease, so gates, tests,
    # backoff and child launches are all clamped to it.
    _loop_attr("ensure_run_budget", ensure_run_budget)(cfg, max_minutes, now=started_at)
    # Reports/edit summaries carried into later task prompts so a fresh
    # context still benefits from earlier findings.
    context_notes: list[str] = []
    workspace.log_event(root, f"auto loop: plan={plan_path.name}"
                              f" verify={verify or '(none)'}")
    _loop_attr("_lint_plan_titles", _lint_plan_titles)(root, plan_path)

    def plan_changed(path: Path, reason: str = "updated") -> None:
        """A box just changed on disk: push it to the page immediately."""
        _loop_attr("emit_plan_updated", emit_plan_updated)(path, root=Path(root), cfg=cfg, reason=reason)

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
    # A check whose inserted repair applied NO edits was judged unfixable in
    # code (e.g. the repair would re-break behavior the goal froze). Track
    # each repair's outcome per check: False = no applied edits -> when the
    # check misses again, retire it as failed and CONTINUE with the plan.
    repair_outcome: dict[str, bool] = {}  # check title -> last repair edited?
    pending_check: list[str] = []     # check whose repair runs next (0 or 1)
    retried: dict[str, int] = {}      # task title -> corrective re-runs used
    retry_note: list[str] = []        # one-shot note for the next attempt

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
        _loop_attr("_prune_notes", _prune_notes)(context_notes)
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
            _loop_attr("_prune_notes", _prune_notes)(context_notes)

    def offer_remediation(task: str, tr, miss: str) -> bool:
        """Record a failed verification's report as a context note and insert
        a repair task BEFORE the still-unchecked check, so the loop self-heals
        and the check retries afterwards. Bounded per check by repair_rounds.
        Returns True when a repair was inserted (caller must then continue
        instead of failing the task)."""
        if (tr.reply or "").startswith("No prose report was produced"):
            return False        # empty answer phase: no diagnosis to act on
        used = remediated.get(task, 0)
        if used >= repair_rounds:
            return False
        remediated[task] = used + 1
        context_notes.append(
            f"### FAILED LIVE TEST: {task}\n"
            f"The check did not pass: {miss}.\n"
            f"Its report follows -- treat it as the diagnosis, and re-read "
            f"the current files before acting on any line numbers in it. "
            f"The report's suggested fix is only a hypothesis: if it would "
            f"change behavior the goal freezes (timing, movement, rules), "
            f"do NOT apply it -- explain the conflict in your reply "
            f"instead:\n{_loop_attr('_clip_report', _clip_report)(tr.reply)}")
        _loop_attr("_prune_notes", _prune_notes)(context_notes)     # run anchor + latest two
        _loop_attr("insert_task_before", insert_task_before)(plan_path, task, _REMEDIATION_TITLE,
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
        blocker = _loop_attr(
            "_environment_blocker_reason",
            _environment_blocker_reason)(task, tr, cfg)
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
        if not _loop_attr("_evidence_miss_is_procedural", _evidence_miss_is_procedural)(task, tr):
            return ""
        drove = _loop_attr("_used_live_evidence", _used_live_evidence)(tr.steps)
        gap = ("it ran the app but never observed it" if drove
               else "it never drove the app")
        tries = retried.get(task, 0)
        if tries < _MAX_TASK_RETRIES:
            retried[task] = tries + 1
            retry_note[:] = [_loop_attr(
                "_build_procedural_retry_note",
                _build_procedural_retry_note)(drove, cfg)]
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
        return sum(1 for ln in _loop_attr("read_plan", read_plan)(plan_path) if _is_unchecked(ln))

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

    def run_check(changed):
        if verify:
            if verify_final and _open_task_count() > 1:
                # More unchecked tasks follow this one: the whole-goal check
                # is not due yet. Return as passed; the cheap gates inside
                # _gated_check still vetoed this step before we got here.
                return True, ""
            # cfg rides along so the check gets the configured environment
            # (env_passthrough / scrub_env) and run_verify records the outcome
            # in project memory exactly once.
            ok, out = _loop_attr("run_verify", run_verify)(root, verify, cfg=cfg)
            final_state["ran"] = True
            if verify_final:
                # Tell `auto`'s post-run pass that the whole-goal check has
                # already run, so it does not run the same command a second
                # time after the loop.
                cfg._verify_final_ran = True
                cfg._verify_final_ok = ok
            return ok, out
        if use_diag:
            return diagnostics.run_changed(root, cfg, changed)
        return True, ""

    def notify(task: str) -> None:
        if on_task is not None:
            try:
                on_task(task)
            except Exception:
                pass

    while max_tasks == 0 or attempted < max_tasks:
        if _loop_attr("_cancel_requested", _cancel_requested)(cfg, client):
            print(f"\n[stopped by user; {plan_path.name} keeps its "
                  f"remaining unchecked tasks]", file=sys.stderr)
            workspace.log_event(root, "auto stopped by user", "WARN")
            _loop_attr("_emit_run_cancelled", _emit_run_cancelled)(root, cfg, "loop", plan=str(plan_path))
            break
        nxt = _loop_attr("next_task", next_task)(_loop_attr("read_plan", read_plan)(plan_path))
        if nxt is None:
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
        if max_minutes and \
                time.monotonic() - started_at >= max_minutes * 60:
            print(f"\n[stopping: time limit reached "
                  f"({max_minutes} min); remaining tasks are still "
                  f"unchecked in {plan_path.name}]", file=sys.stderr)
            workspace.log_event(
                root, f"auto stopped: {max_minutes}-minute limit reached",
                "WARN")
            break
        _, task = nxt
        # WP-8104: files the remaining plan tasks (and the goal) still queue
        # are PENDING siblings for the frontend contract gate: an import of
        # a file a later task creates is not a hard contract error.
        try:
            from .. import verify as _verify_mod
            cfg._plan_pending_files = _verify_mod.queued_plan_files(
                [ln for ln in _loop_attr("read_plan", read_plan)(plan_path)
                 if _loop_attr("_is_unchecked", _is_unchecked)(ln)] + [goal])
        except Exception:
            cfg._plan_pending_files = []
        if _loop_attr("_is_noop_verify_item", _is_noop_verify_item)(task) and \
                _loop_attr("_noop_verify_already_green", _noop_verify_already_green)(root, task, verify, cfg):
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
            _loop_attr("mark_done", mark_done)(plan_path, task, notify=plan_changed)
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
        _loop_attr("_capture_static_baseline", _capture_static_baseline)(root, cfg)
        _loop_attr("_capture_frontend_baseline", _capture_frontend_baseline)(root, cfg)
        _loop_attr("_capture_contract_baseline", _capture_contract_baseline)(root, cfg)
        _loop_attr("_capture_lang_baseline", _capture_lang_baseline)(root, cfg)

        investigate = _loop_attr("_is_investigation_task", _is_investigation_task)(task)
        # Pass cfg so the hint never promises a disabled live tool; a 1-arg
        # monkeypatched _evidence_hint keeps working through the fallback.
        _eh = _loop_attr("_evidence_hint", _evidence_hint)
        try:
            _hint = _eh(task, cfg)
        except TypeError:
            _hint = _eh(task)
        task_for_agent = task + _hint
        if goal:
            task_for_agent = (
                "ORIGINAL USER GOAL (background -- the CURRENT TASK below is "
                "the step to do now; every constraint in the goal still "
                "binds it):\n" + _loop_attr("_clip_report", _clip_report)(goal, budget=4000)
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
        try:
            # Specialist routing at the task boundary (#50): `client` stays
            # the worker for the next task; this task may run on a
            # specialist instead. Scored on the clean title, before the
            # goal/context blocks are layered on.
            task_client, _ = _loop_attr("_specialist_route", _specialist_route)(root, cfg, client, None, idx,
                                               task)
            agent = Agent(idx, task_client, cfg)
            # Forced reads are mined from the clean title only: prior reports
            # mention files descriptively and would bloat the must-read list.
            agent.task_targets = task
            task_lessons = _loop_attr("_injected_lessons", _injected_lessons)(root)
            if investigate:
                tr = _loop_attr("run_investigation_task", run_investigation_task)(
                    root, cfg, agent, idx,
                    task_for_agent, answer_system=answer_system)
            else:
                tr = _loop_attr("run_task", run_task)(root, cfg, task_client, agent, idx,
                              task_for_agent, apply=apply, review=False,
                              answer_system=answer_system)
        except CancelledError:
            raise
        except LLMError as e:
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
                _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
                continue
            undo_step(attempted, task, f"task failed: {e}", None)
            failed += 1
            if stop_on_fail:
                break
            _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
            continue
        idx = tr.idx

        if _loop_attr("_policy_denied", _policy_denied)(tr):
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
            _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
            continue

        if investigate:
            # The report is the deliverable; there is no code change to apply
            # or verify. A failed/empty run is still a failure.
            if (tr.reply or "").strip():
                miss = _loop_attr("_evidence_failure", _evidence_failure)(task, tr)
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
                        _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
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
                        _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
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
                        _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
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
                    _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
                    continue
                context_notes.append(f"### {task}\n{_loop_attr('_clip_report', _clip_report)(tr.reply)}")
                _loop_attr("_prune_notes", _prune_notes)(context_notes)   # run anchor + latest two
                mark_green(attempted, task)
                _loop_attr("mark_done", mark_done)(plan_path, task, notify=plan_changed)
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
            _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
            continue

        ok_edits = [r for r in tr.results if r.ok]
        if (hasattr(cfg, "_plan_landed_edits") and getattr(tr, "settled", tr.applied)
                and (ok_edits or tr.changed)):
            cfg._plan_landed_edits = True
        # WP-8103: a task is settled when any work landed (an edit Result.ok
        # OR a gather-phase mutation); `applied` alone (any edit Result.ok)
        # would drop gather-only runs from the done path.
        if not getattr(tr, "settled", tr.applied) or not (ok_edits or tr.changed):
            if task != _REMEDIATION_TITLE and _loop_attr("_declares_incomplete", _declares_incomplete)(tr.reply):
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
                _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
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
                _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
                continue
            if (_loop_attr("_is_noop", _is_noop)(tr.reply) and task != _REMEDIATION_TITLE
                    and _loop_attr("_is_verification_task", _is_verification_task)(task)):
                # "Nothing to change" is still a CLAIM about live behavior,
                # and this branch used to tick it done before any gate ran:
                # the same title with an edit applied goes through
                # _evidence_failure below. Gate the zero-edit reply the same
                # way, or a verification checkpoint can be closed by prose
                # alone. Repair tasks stay exempt -- refusing to edit is
                # their sanctioned conflict report, and the check that
                # retries after them does the observing.
                miss = _loop_attr("_evidence_failure", _evidence_failure)(task, tr)
                if miss:
                    outcome = procedural_rerun(task, tr, miss)
                    if outcome == "rerun":
                        continue
                    if outcome == "retire":
                        # The check was never performed, so it says nothing
                        # about the product: counted and marked exactly like
                        # the investigation path, and the plan carries on.
                        failed += 1
                        _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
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
                    _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
                    continue
            if _loop_attr("_is_noop", _is_noop)(tr.reply):
                # "Already complete" is a CLAIM about the code, and prose
                # alone is not evidence (BUG-202): a broken task title once
                # let "the function is already correct" tick a step whose
                # function was wrong. Demand at least one edit clause the
                # run actually READ before ticking it done. Report-only
                # tasks have no edit clauses; repairs stay exempt because
                # the check that retries after them does the observing.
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
                    _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
                    continue
                print("  [model reports the task is already complete; "
                      "marking it done]", file=sys.stderr)
                workspace.log_event(root, "task already complete (no-op)")
                if task == _REMEDIATION_TITLE and pending_check:
                    # The repair refused to edit: remember that for the check
                    # that retries next.
                    repair_outcome[pending_check.pop()] = False
                mark_green(attempted, task)
                _loop_attr("mark_done", mark_done)(plan_path, task, notify=plan_changed)
                done += 1
                continue
            print(f"  [task produced no applied edits -- {'stopping' if stop_on_fail else 'skipping'}]",
                  file=sys.stderr)
            workspace.log_event(root, "task produced no applied edits", "ERROR")
            failed += 1
            if stop_on_fail:
                break
            _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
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
                or _loop_attr("_frontend_enabled", _frontend_enabled)(cfg)):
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
                    static = _loop_attr("_new_static_errors", _new_static_errors)(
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
                    fe = _loop_attr("_new_frontend_errors", _new_frontend_errors)(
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
                        bad = _loop_attr("_new_contract_errors", _new_contract_errors)(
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
            prev_score = None if passed else _loop_attr("_failure_score", _failure_score)(output, use_diag)
            lesson_seen = "" if passed else str(output)[:6000]
            while not passed:
                # BUG-1009: a check that cannot even LAUNCH -- the verify
                # binary is not on this machine's PATH ("command not found",
                # rc=127) -- is a config/environment fact, not a product
                # defect. Run 3 proved the old reading: every task spent
                # repair rounds asking the model to "fix" a PATH problem
                # (the model even offered a correct PLAN edit: use
                # `python -m pytest`), then the green ratchet rolled the
                # valid steps back over the broken check. Retire the check
                # once, loudly; the gates and the remaining tasks continue.
                if _loop_attr("_verify_unlaunchable", _verify_unlaunchable)(output):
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
                missing = _loop_attr("missing_modules", missing_modules)(output, root=root)
                if missing:
                    dists = ", ".join(_loop_attr("pip_name", pip_name)(m) for m in missing)
                    if auto_install and not installed.issuperset(missing):
                        installed.update(missing)
                        print(f"  [verify needs missing dependencies: {dists}; "
                              f"installing]", file=sys.stderr)
                        workspace.log_event(
                            root, f"verify missing deps: {dists}; installing",
                            "WARN")
                        ok, _ = _loop_attr("install_modules", install_modules)(missing, root)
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
                    tr2 = _loop_attr("run_task", run_task)(root, cfg, client, Agent(idx, client, cfg),
                                   idx, fix_task, apply=apply, review=False,
                                   answer_system=answer_system, is_repair=True)
                except CancelledError:
                    raise
                except LLMError as e:
                    print(f"  repair failed: {e}", file=sys.stderr)
                    workspace.log_event(root, f"repair failed: {e}", "ERROR")
                    break
                idx = tr2.idx
                passed, output = _gated_check(tr2)
                if not passed:
                    verify_failures.append(str(output)[:6000])
                if not passed and prev_score is not None:
                    score = _loop_attr("_failure_score", _failure_score)(output, use_diag)
                    if score > prev_score and tr2.backup_dir \
                            and tr2.backup_dir.is_dir():
                        restored = workspace.restore(root, tr2.backup_dir)
                        try:
                            idx = index_mod.reindex_files(
                                idx, list(restored), cfg)
                        except Exception:
                            pass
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
                _loop_attr("_record_repair_lesson", _record_repair_lesson)(root, cfg, [("verify", lesson_seen)])
            lesson_seen = ""
            # One observed run against the lesson effectiveness counters
            # (R5): a clean check counts as "avoided" for every live lesson,
            # a recurring failure kind as "recurred".
            kinds = set()
            for blob in verify_failures:
                lesson = _loop_attr("distill_repair_lesson", distill_repair_lesson)(blob, "verify")
                if lesson is not None:
                    kinds.add(lesson[0])
            _loop_attr("_note_lesson_run", _note_lesson_run)(root, cfg, kinds, task_lessons)

        if not passed:
            if dep_blocked:
                dists = ", ".join(_loop_attr("pip_name", pip_name)(m) for m in dep_blocked)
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
                       f"{', '.join(_loop_attr('pip_name', pip_name)(m) for m in dep_blocked)}"
                       if dep_blocked else
                       f"verification still failing: {check_label}"), tr)
            failed += 1
            if stop_on_fail:
                break
            _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
            continue

        miss = _loop_attr("_evidence_failure", _evidence_failure)(task, tr)
        if miss:
            outcome = procedural_rerun(task, tr, miss)
            if outcome == "rerun":
                continue
            if outcome == "retire":
                failed += 1
                _loop_attr("mark_failed", mark_failed)(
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
            _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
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
            _loop_attr("_prune_notes", _prune_notes)(context_notes)   # run anchor + latest two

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
            _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
            continue

        # WP-8104: a task whose last gate round was RED, whose tests never
        # ran on an infrastructure stop, or whose check was retired
        # unlaunchable is UNVERIFIED -- never ticked done.
        tests_red = tr.tests_ok is False and not tr.tests_preexisting_only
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
        settle_ok, settle_why = _loop_attr("_settled_for_plan", _settled_for_plan)(
            tr, plan_rel)
        if not settle_ok:
            print(f"  [task not ticked done: {settle_why}]", file=sys.stderr)
            workspace.log_event(
                root, f"task '{task[:60]}' not ticked done: {settle_why}",
                "ERROR")
            failed += 1
            if stop_on_fail:
                break
            _loop_attr("mark_failed", mark_failed)(plan_path, task, notify=plan_changed)
            continue

        if gate_unverified:
            # WP-8104: [?] in the plan -- terminal like [!], but explicitly
            # NOT done. No green checkpoint either: the ratchet target stays
            # at the last VERIFIED-green step.
            _loop_attr("mark_unverified", mark_unverified)(
                plan_path, task, notify=plan_changed)
            workspace.log_event(
                root, f"task unverified ({len(red_tasks)}): edits stand, "
                      "verification did not pass", "WARN")
            notify(task)
            continue

        mark_green(attempted, task)
        _loop_attr("mark_done", mark_done)(plan_path, task, notify=plan_changed)
        done += 1
        workspace.log_event(root, f"task done ({done})")
        notify(task)

    if verify and verify_final and not final_state["ran"] and attempted:
        # The run stopped before the last unchecked task (a cap, a time
        # limit, an early failure): the whole-goal check never came due
        # inside the loop, so pay for it once now, for the record. Repair
        # and exit-code responsibility after the loop stays with the
        # caller (auto's post-run verification pass).
        ok, out = _loop_attr("run_verify", run_verify)(root, verify, cfg=cfg)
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

    cfg._auto_step = 0
    cfg._static_baseline = None
    cfg._contract_baseline = None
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
    remaining = sum(1 for ln in _loop_attr("read_plan", read_plan)(plan_path) if _is_unchecked(ln))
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
    _loop_attr("_fire", _fire)(cfg, root, "notification", message=f"pedacito auto finished: "
          f"{done} done"
          + (f", {len(red_tasks)} unverified (gate RED)" if red_tasks else "")
          + f", {failed} failed, {remaining} left"
          + (f", {rolled_back} step(s) rolled back to the last green "
             f"checkpoint" if rolled_back else ""))
    # Exit-code contract is unchanged (BUG-008 surfaces the unverified count in
    # the summary, not a new default failure): --strict already exits 1 via
    # strict_bad; without it a red gate stays exit 0 but is labelled UNVERIFIED.
    return 0 if failed == 0 and not strict_bad else 1
