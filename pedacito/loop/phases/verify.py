"""Verification gate invocation and verdict evaluation phase (WP-8202a).

Owns the evidence / verdict / "already complete" matchers and the procedural
retry-note builder the outer loop uses to evaluate a task's verification
outcome. It delegates the actual test/verify execution to the existing
:mod:`pedacito.loop.verify` module (``run_verify``, ``pip_name``) and only
adds the phrase-matching layer on top.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ... import safety
from ... import test_classify
from ... import tools as tools_mod
from ..types import LoopServices
from ..verify import _task_named_tests, pip_name, run_verify


_NOOP_PHRASES = (
    "no change", "nothing to", "nothing needs", "already ", "no edit",
    "no code change", "no code edit", "leave as", "as-is",
)

def _is_noop(reply: str) -> bool:
    """True when a zero-edit reply says there is nothing to do (the work is
    already complete). Only consulted when NO edit applied."""
    low = (reply or "").lower()
    return any(p in low for p in _NOOP_PHRASES)


def _structured_files(reply: str) -> list[str]:
    """The normalised file paths a structured-mode reply touches (from its
    intents and edits); [] when it is not a strict structured object. Used for
    the pre_edit hook and test baselines without a legacy `parse_edits` pass."""
    try:
        from ...edits import parse_structured_reply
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
    from ... import verify as verify_mod, webcheck
    try:
        if webcheck.run(root):
            return False
        htmls, jss, _csss = webcheck._collect(root)
    except Exception:
        return False
    gate_ran = bool(htmls or jss)
    if verify:
        ok, _out = _svc.run_verify(root, verify, cfg=cfg)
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
    enabled = _svc._enabled_live_tools(cfg)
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


_RUN_STEP_RE = re.compile(r"^\d+\.\s+(?:run|run_test)\b")

_SELF_CERT_TEST_RE = re.compile(
    r"\b(?:"
    r"(?:all|every|the|unit|impacted|existing)\s+(?:tests?|checks?|specs?|suite)\s+"
    r"(?:pass(?:ed|es|ing)?|are\s+passing|succeeded)"
    r"|tests?\s+pass(?:ed|es)?\b"
    r"|(?:test\s+suite|pytest|npm\s+test|vitest|jest|cargo\s+test|go\s+test)\s+"
    r"(?:pass(?:ed|es)?|succeeded)"
    r"|(?:0|zero|no)\s+(?:tests?\s+)?(?:fail(?:ed|ures?)?|errors?)"
    r")\b",
    re.IGNORECASE,
)

_SELF_CERT_FIX_RE = re.compile(
    r"\b(?:"
    r"(?:the\s+)?(?:bug|issue|problem|error|failure|regression|fix)\s+"
    r"(?:is|has\s+been|was)\s+(?:now\s+)?(?:fixed|resolved|verified)"
    r"|(?:everything|it)\s+(?:is|now)\s+(?:fixed|working|resolved)"
    r"|(?:confirmed|verified)\s+(?:fixed|working|passing|that\s+it\s+works)"
    r"|fixed\s+and\s+(?:verified|passing|tested)"
    r"|works\s+as\s+expected"
    r")\b",
    re.IGNORECASE,
)

_SKIPPED_CHECK_RE = re.compile(
    r"collected\s+0\s+items|no\s+tests\s+ran|collected\s+no\s+tests|"
    r"nothing\s+to\s+verify|tests?\s+(?:did\s+)?not\s+run|"
    r"verify_tests/allow_shell\s+is\s+off|no\s+test\s+command\s+detected|"
    r"no\s+test\s+files|doc-only|domcheck:\s*skipped|"
    r"\bcheck\s+skipped\b|\bskipped\s+due\s+to\b",
    re.IGNORECASE,
)
_PYTEST_SKIP_COUNT_RE = re.compile(r"\b([1-9]\d*)\s+skipped\b", re.IGNORECASE)
_PASS_COUNT_RE = re.compile(
    r"\b([1-9]\d*)\s+passed\b|^#\s*pass\s+([1-9]\d*)\b|^ℹ\s*pass\s+([1-9]\d*)\b",
    re.M,
)
_FAIL_COUNT_RE = re.compile(
    r"\b([1-9]\d*)\s+(?:failed|errors?)\b|^#\s*fail\s+([1-9]\d*)|^ℹ\s*fail\s+([1-9]\d*)",
    re.M,
)
_ZERO_PASS_RE = re.compile(r"\b0\s+passed\b", re.IGNORECASE)

_RUNNER_FAILURE_RE = re.compile(
    r"command\s+not\s+found|executable\s+not\s+found|"
    r"is\s+not\s+recognized\s+as\s+an\s+internal\s+or\s+external\s+command|"
    r"Executable\s+doesn['\u2019]t\s+exist|pytest\s+is\s+not\s+installed|"
    r"could\s+not\s+run\s+verification|could\s+not\s+run\s+|"
    r"runner\s+(?:failed|error|missing|unavailable)|no\s+test\s+runner|"
    r"missing\s+runner|verification\s+timed\s+out|\bTimeoutExpired\b|"
    r"was\s+stopped\s+\((?:timeout|idle)|error(?:s)?\s+during\s+collection|"
    r"ERROR\s+collecting\b|pytest:\s*error:|usage:\s*pytest\b|"
    r"unrecognized\s+arguments|file\s+or\s+directory\s+not\s+found|"
    r"exited\s+2\s+before\s+test\s+verdicts|"
    r"safe\s+mode:\s*command\s+execution\s+is\s+disabled|"
    r"denied\s+by\s+policy|SandboxRefused|PermissionError",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VerificationVerdict:
    """Structured independent verification verdict (WP-9312)."""

    status: str
    verified: bool
    reason: str
    self_certified: bool = False
    skipped: bool = False
    runner_failed: bool = False
    baseline_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "verified": self.verified,
            "reason": self.reason,
            "self_certified": self.self_certified,
            "skipped": self.skipped,
            "runner_failed": self.runner_failed,
            "baseline_only": self.baseline_only,
        }


def _has_runner_pass_evidence(output: str, returncode: int | None = None) -> bool:
    text = output or ""
    if returncode is not None and returncode != 0:
        return False
    if _FAIL_COUNT_RE.search(text):
        return False
    return bool(_PASS_COUNT_RE.search(text))


def _is_skipped_output(output: str, returncode: int | None = None) -> bool:
    text = output or ""
    if returncode == 5:
        return True
    if _SKIPPED_CHECK_RE.search(text):
        return True
    has_pass = bool(_PASS_COUNT_RE.search(text))
    has_fail = bool(_FAIL_COUNT_RE.search(text))
    if _PYTEST_SKIP_COUNT_RE.search(text) and not has_pass and not has_fail:
        return True
    if _ZERO_PASS_RE.search(text) and not has_pass and not has_fail:
        return True
    return False


def _has_run_step(steps) -> bool:
    return any(_RUN_STEP_RE.match(s or "") for s in (steps or ()))


def detect_self_certification(
    reply: str,
    *,
    tr=None,
    tests_ok: bool | None = None,
    runner_output: str = "",
    returncode: int | None = None,
    steps=(),
    live_ok: bool | None = None,
) -> str:
    """Return a rejection reason if `reply` claims tests pass or a fix is
    verified without independent runner/check evidence; '' otherwise."""
    if tr is not None:
        if tests_ok is None:
            tests_ok = getattr(tr, "tests_ok", None)
        if not steps:
            steps = getattr(tr, "steps", ()) or ()
        if live_ok is None:
            live_ok = getattr(tr, "live_ok", None)
        if not runner_output:
            runner_output = str(getattr(tr, "runner_output", "") or "")
    tests_infra = str(getattr(tr, "tests_infra", "") or "") if tr is not None else ""
    tests_preexisting = bool(getattr(tr, "tests_preexisting_only", False)) if tr is not None else False

    prose = _report_prose(reply or "")
    state, _ = _verdict_of(reply or "")
    check_text = _strip_prior_attempt_prose(prose) if state == "PASSED" else prose

    claims_tests = bool(_SELF_CERT_TEST_RE.search(check_text))
    claims_fix = bool(_SELF_CERT_FIX_RE.search(check_text))
    claims_passed_verdict = state == "PASSED"

    if not (claims_tests or claims_fix or claims_passed_verdict):
        return ""

    if tests_infra:
        return (
            f"self-certification rejected: runner failed ({tests_infra}) "
            "despite model pass/fix claim"
        )
    if tests_ok is False:
        if tests_preexisting:
            return (
                "self-certification rejected: test suite has baseline failures "
                "despite model pass/fix claim"
            )
        return (
            "self-certification rejected: independent test runner failed "
            "(tests_ok=False) despite model pass/fix claim"
        )
    if runner_output and _is_skipped_output(runner_output, returncode):
        return (
            "self-certification rejected: checks were skipped rather than "
            "executed despite model pass/fix claim"
        )

    has_runner_pass = (
        tests_ok is True
        or _has_runner_pass_evidence(runner_output, returncode)
        or (
            _has_run_step(steps)
            and (live_ok is True or (live_ok is None and _svc._used_live_evidence(steps)))
        )
    )
    has_live_check = (
        live_ok is True
        or (live_ok is None and _svc._used_live_evidence(steps))
    )

    if claims_tests and not has_runner_pass:
        return (
            "self-certification rejected: prose claims tests passed without "
            "independent test runner evidence"
        )
    if (claims_fix or claims_passed_verdict) and not (has_runner_pass or has_live_check):
        return (
            "self-certification rejected: prose claims fix/verification passed "
            "without independent runner or live-check evidence"
        )
    return ""


def is_self_certification(
    reply: str,
    *,
    tr=None,
    tests_ok: bool | None = None,
    runner_output: str = "",
    returncode: int | None = None,
    steps=(),
    live_ok: bool | None = None,
) -> bool:
    """Boolean convenience wrapper over :func:`detect_self_certification`."""
    return bool(
        detect_self_certification(
            reply,
            tr=tr,
            tests_ok=tests_ok,
            runner_output=runner_output,
            returncode=returncode,
            steps=steps,
            live_ok=live_ok,
        )
    )


def _baseline_id_set(baseline_failures) -> set[str]:
    if not baseline_failures:
        return set()
    if isinstance(baseline_failures, str):
        try:
            from ..repair import failure_identities
            return set(failure_identities(baseline_failures).keys())
        except Exception:
            return set()
    if isinstance(baseline_failures, dict):
        return {str(k) for k in baseline_failures.keys() if k}
    out: set[str] = set()
    for item in baseline_failures:
        if hasattr(item, "test_id"):
            out.add(str(item.test_id))
        elif item:
            s = str(item).strip()
            if "::" in s:
                try:
                    from ..repair import _normalise_test_id
                    s = _normalise_test_id(s)
                except Exception:
                    pass
            out.add(s)
    return out


def classify_check_outcome(
    runner_output: str = "",
    *,
    returncode: int | None = None,
    tests_ok: bool | None = None,
    baseline_failures=None,
    tests_preexisting_only: bool = False,
    tests_infra: str = "",
    reply: str = "",
    tr=None,
    steps=(),
    live_ok: bool | None = None,
) -> VerificationVerdict:
    """Classify a verification outcome using independent runner/check evidence.

    Never trusts model self-certification; distinctly identifies skipped checks,
    runner failures (non-zero/missing runner), and baseline-only failures.
    """
    if tr is not None:
        if tests_ok is None:
            tests_ok = getattr(tr, "tests_ok", None)
        if not tests_infra:
            tests_infra = str(getattr(tr, "tests_infra", "") or "")
        if not tests_preexisting_only:
            tests_preexisting_only = bool(getattr(tr, "tests_preexisting_only", False))
        if not reply:
            reply = str(getattr(tr, "reply", "") or "")
        if not steps:
            steps = getattr(tr, "steps", ()) or ()
        if live_ok is None:
            live_ok = getattr(tr, "live_ok", None)
        if not runner_output:
            runner_output = str(getattr(tr, "runner_output", "") or "")

    out = str(runner_output or "")

    # 1. Model self-certification check (never trust ungrounded prose claims).
    self_cert_reason = detect_self_certification(
        reply,
        tests_ok=tests_ok,
        runner_output=out,
        returncode=returncode,
        steps=steps,
        live_ok=live_ok,
    )
    if self_cert_reason:
        return VerificationVerdict(
            status="self_certification_rejected",
            verified=False,
            reason=self_cert_reason,
            self_certified=True,
            skipped=_is_skipped_output(out, returncode),
            runner_failed=bool(tests_infra),
            baseline_only=bool(tests_preexisting_only),
        )

    # 2. Parse test node identities from runner output if present.
    current_ids: dict[str, Any] = {}
    if out.strip():
        try:
            from ..repair import failure_identities
            current_ids = failure_identities(out)
        except Exception:
            current_ids = {}
    has_node_failures = test_classify.has_test_node(current_ids)
    has_fail_verdict = bool(current_ids) or bool(_FAIL_COUNT_RE.search(out))
    has_pass_verdict = _has_runner_pass_evidence(out, returncode)

    # 3. Skipped checks (must precede generic infra on pytest exit 5 / 0 items).
    if _is_skipped_output(out, returncode) and not has_fail_verdict:
        return VerificationVerdict(
            status="skipped",
            verified=False,
            reason="checks were skipped or collected 0 tests; no verification pass recorded",
            skipped=True,
        )

    # 4. Runner failures (missing binary, timeout, policy block, non-zero exit
    # without test verdicts, or infrastructure stop).
    infra_kind = tests_infra or test_classify.classify_output_kind(
        out, has_node_failures=has_node_failures
    )
    if infra_kind:
        return VerificationVerdict(
            status="runner_error",
            verified=False,
            reason=f"runner failure ({infra_kind}): verification could not complete",
            runner_failed=True,
        )
    if _RUNNER_FAILURE_RE.search(out) and not has_node_failures:
        return VerificationVerdict(
            status="runner_error",
            verified=False,
            reason="runner failure: test/check runner failed to execute",
            runner_failed=True,
        )
    if returncode is not None and returncode != 0 and not has_fail_verdict:
        return VerificationVerdict(
            status="runner_error",
            verified=False,
            reason=f"runner failure: process exited {returncode} without test verdicts",
            runner_failed=True,
        )

    # 5. Baseline failures vs new failures.
    base_ids = _baseline_id_set(baseline_failures)
    if tests_preexisting_only:
        return VerificationVerdict(
            status="baseline_failure",
            verified=False,
            reason="all failing checks match pre-existing baseline failures",
            baseline_only=True,
        )
    if current_ids and base_ids:
        new_ids = [k for k in current_ids if k not in base_ids]
        if not new_ids:
            return VerificationVerdict(
                status="baseline_failure",
                verified=False,
                reason=(
                    f"all {len(current_ids)} failure(s) match pre-existing "
                    "baseline failures"
                ),
                baseline_only=True,
            )
        return VerificationVerdict(
            status="failed",
            verified=False,
            reason=(
                f"{len(new_ids)} new failure(s) detected outside baseline "
                f"({len(current_ids) - len(new_ids)} baseline)"
            ),
        )

    # 6. Explicit or parsed failure.
    if tests_ok is False or has_fail_verdict or (returncode is not None and returncode != 0):
        return VerificationVerdict(
            status="failed",
            verified=False,
            reason="independent check runner reported failures",
        )

    # 7. Independent pass confirmation.
    if tests_ok is True or has_pass_verdict or (
        live_ok is True or (live_ok is None and _svc._used_live_evidence(steps))
    ):
        return VerificationVerdict(
            status="passed",
            verified=True,
            reason="independent check runner/observation confirmed pass",
        )

    # 8. Nothing ran at all -> skipped/unverified.
    return VerificationVerdict(
        status="skipped",
        verified=False,
        reason="no independent check runner or live observation executed",
        skipped=True,
    )


def _evidence_failure(task: str, tr) -> str:
    """A reason string when a verification checkpoint lacks evidence, else "".

    Pessimistic on ties. Checks, in order: the report is a real report (not
    the steps-log stand-in); its own VERDICT line is not FAILED; the prose
    does not say the verification did not succeed; independent runner state
    did not fail/infra-stop; prose self-certification without independent
    evidence is rejected; for titles promising live observation, a
    run/browser/screenshot step actually happened; and, for titles asking
    what the UI SHOWED, that step was a browser/screenshot observation rather
    than a command that only launched the process."""
    if not _svc._is_verification_task(task):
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
    tests_infra = str(getattr(tr, "tests_infra", "") or "")
    if tests_infra:
        return (f"independent runner failure ({tests_infra}): checks did not "
                "produce a valid passing verdict")
    tests_ok = getattr(tr, "tests_ok", None)
    if tests_ok is False and (
            not getattr(tr, "tests_preexisting_only", False)
            or _task_requires_passing_tests(task)):
        return "independent test runner failed (tests_ok=False)"
    self_cert = detect_self_certification(tr.reply or "", tr=tr)
    if self_cert:
        return self_cert
    live_ok = getattr(tr, "live_ok", None)
    if live_ok is None:                 # callers/tests predating the flag
        live_ok = _svc._used_live_evidence(getattr(tr, "steps", ()))
    if _needs_live_evidence(task) and not live_ok:
        # A task that explicitly names a test command and whose independent
        # impacted-test run is GREEN already has the runner evidence it asked
        # for (e.g. "Use run_test to run test_mathops.py and confirm it
        # passes"). This does NOT count as visual/app evidence: the visual
        # gate below still requires a real browser/screenshot observation.
        if not (_task_named_tests(task) and tests_ok is True):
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
    return (not _svc._used_live_evidence(getattr(tr, "steps", ()))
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
        needs_visual = _svc._needs_visual_evidence(task)
        needs_live = _svc._needs_live_evidence(task)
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


# A verification checkpoint whose first attempt ran the app but never looked
# at it, or never ran it at all, gets one of these notes (see
# _build_procedural_retry_note).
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


def _build_procedural_retry_note(drove: bool, cfg=None) -> str:
    """Build a procedural retry note that only promises enabled live tools."""
    if cfg is None:
        return _VISUAL_RETRY_NOTE if drove else _VERIFY_RETRY_NOTE

    enabled = _svc._enabled_live_tools(cfg)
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
    dists = sorted({_svc.pip_name(p) for p in packages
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


# The investigation system prompt and the appended verdict brief live with the
# verify phase: they describe how a verification report must be structured.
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


# ---------------------------------------------------------------------------
# Evidence-backed conditional repair completion (WP-D / R05 attempt 2)
# ---------------------------------------------------------------------------

_CONDITIONAL_REPAIR_RES = (
    re.compile(
        r"\b(?:fix|repair|resolve|address|correct)\s+"
        r"(?:any|all|the\s+remaining|remaining|existing)\s+"
        r"(?:test\s+)?(?:failures?|failing\s+tests?|failed\s+tests?)\b",
        re.IGNORECASE),
    re.compile(
        r"\b(?:fix|repair|resolve|address|correct)\s+"
        r"(?:the\s+)?(?:failing|failed)\s+tests?\b",
        re.IGNORECASE),
    re.compile(
        r"\b(?:fix|repair|resolve|address|correct)\s+"
        r"(?:the\s+)?test\s+failures?\b",
        re.IGNORECASE),
    re.compile(
        r"\b(?:fix|repair|resolve|address|correct)\s+failures?\b",
        re.IGNORECASE),
    re.compile(
        r"\b(?:make|get|ensure)\b[^.\n]{0,60}\b"
        r"all\s+(?:the\s+)?tests?\s+(?:pass|passing|green)\b",
        re.IGNORECASE),
)


def _is_conditional_repair_task(task: str) -> bool:
    """True for a conditional repair checkpoint ("fix any failures", "fix
    failing tests", "fix any failures until all tests pass").

    Such a task is satisfied by evidence that the current suite is green, not
    by editing a particular file: a clean no-op is a legitimate completion
    when a fresh, relevant test run passed on the current workspace."""
    from ... import verify as verify_mod
    cleaned = verify_mod.clean_task_for_coverage(str(task or ""))
    text = " ".join(cleaned.split())
    if not text:
        return False
    if any(rx.search(text) for rx in _CONDITIONAL_REPAIR_RES):
        return True
    low = text.lower()
    if re.search(r"\b(?:fix|repair|make|get|ensure)\b", low) and re.search(
            r"\buntil\s+(?:all\s+)?(?:the\s+)?tests?\s+"
            r"(?:pass|passes|are\s+green|go\s+green)\b", low):
        return True
    return False


_PASS_TALLY_RE = re.compile(
    r"\b([1-9]\d*)\s+passed\b|^#\s*pass\s+([1-9]\d*)\b|"
    r"^ℹ\s*pass\s+([1-9]\d*)\b|\bpass\s+([1-9]\d*)\b",
    re.MULTILINE | re.IGNORECASE)
_FAIL_TALLY_RE = re.compile(
    r"\b([1-9]\d*)\s+(?:failed|errors?)\b|"
    r"^#\s*fail\s+([1-9]\d*)\b|^ℹ\s*fail\s+([1-9]\d*)\b|"
    r"\bfail\s+([1-9]\d*)\b",
    re.MULTILINE | re.IGNORECASE)
_SKIP_TALLY_RE = re.compile(
    r"\b([1-9]\d*)\s+(?:skipped|deselected|xfailed)\b",
    re.IGNORECASE)
_COLLECTION_ERROR_RE = re.compile(
    r"collection[_ ]error|error\s+collecting|errors?\s+during\s+collection|"
    r"not\s+collected|nothing\s+was\s+collected|collected\s+0\s+items|"
    r"collected\s+no\s+tests|no\s+tests\s+ran|nothing\s+to\s+verify|"
    r"exit\s+code\s+means:\s*interrupted|function\s+uses\s+no\s+argument|"
    r"interrupted:\s*\d+\s+error|pytest:\s*error:|"
    r"exited\s+2\s+before\s+test\s+verdicts|"
    r"stopped:\s*timed\s+out|no\s+working\s+pytest\s+runner|"
    r"pytest\s+is\s+not\s+installed|no\s+module\s+named\s+pytest",
    re.IGNORECASE)
_NUDGE_TAIL_RE = re.compile(
    r"\n\n(?:\[\d+ lookups left after this one\] Next action\?|"
    r"This is your LAST lookup\. Choose 'done' unless you truly need one more\.|"
    r"\[Next action\? No lookup limit[^\]]*\])\s*$")


def _parse_test_run_observation(obs: str) -> dict[str, Any]:
    """Strictly classify one `run_test` observation as fresh green evidence.

    Only a complete, non-empty, passing run qualifies. Runner errors,
    collection errors, empty suites, skipped/ filtered subsets, failed tests
    and malformed output all return ok=False with a short reason."""
    text = str(obs or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if text.startswith("RESULT:\n"):
        text = text[len("RESULT:\n"):]
    text = _NUDGE_TAIL_RE.sub("", text).strip()
    out: dict[str, Any] = {
        "ok": False, "reason": "", "command": "", "returncode": None,
        "passed": 0, "failed": 0, "output": text,
    }
    if not text:
        out["reason"] = "empty test output"
        return out
    m = re.search(r"(?m)^RUN TEST:\s*(.+?)\s*$", text)
    if m:
        out["command"] = m.group(1).strip()
    em = re.search(r"(?m)^EXIT:\s*(-?\d+)\b", text)
    if em:
        out["returncode"] = int(em.group(1))
    if text.startswith("ERROR") or re.search(r"(?m)^ERROR\b", text):
        out["reason"] = "test runner returned an error"
        return out
    if not m and "RUN TEST:" not in text:
        out["reason"] = "output is not a test-run observation"
        return out
    if out["returncode"] is None:
        out["reason"] = "test run has no exit code"
        return out
    if out["returncode"] != 0:
        out["reason"] = f"test run exited {out['returncode']}"
        return out
    if _COLLECTION_ERROR_RE.search(text):
        out["reason"] = "test run had a collection or runner error"
        return out
    if _is_skipped_output(text, out["returncode"]):
        out["reason"] = "test suite was empty or skipped"
        return out
    if _SKIP_TALLY_RE.search(text):
        out["reason"] = "test run was filtered or skipped tests"
        return out
    fm = _FAIL_TALLY_RE.search(text)
    if fm:
        out["reason"] = "test run reported failures"
        return out
    pm = _PASS_TALLY_RE.search(text)
    passed = int(next(g for g in pm.groups() if g)) if pm else 0
    out["passed"] = passed
    if passed <= 0:
        out["reason"] = "test run recorded no passing tests"
        return out
    if re.search(r"\bSTOPPED\s*:", text):
        out["reason"] = "test run was stopped before a verdict"
        return out
    out["ok"] = True
    return out


def _workspace_test_files(root: Path) -> list[str]:
    """Current workspace test files, bounded and skipping state/cache dirs."""
    from ... import ratchet as ratchet_mod
    root = Path(root)
    skip = set(ratchet_mod.SKIP_DIRS)
    js_suffixes = (
        ".test.js", ".test.jsx", ".test.mjs", ".test.cjs",
        ".test.ts", ".test.tsx", ".test.mts", ".test.cts",
        ".spec.js", ".spec.jsx", ".spec.mjs", ".spec.cjs",
        ".spec.ts", ".spec.tsx", ".spec.mts", ".spec.cts",
    )
    found: list[str] = []
    seen = 0
    stack = [root]
    while stack and seen < 2000:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if seen >= 2000:
                break
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    name = entry.name
                    if name in skip or name.startswith(".") \
                            or name.startswith("pytest-of-"):
                        continue
                    stack.append(entry)
                    continue
                if not entry.is_file():
                    continue
            except OSError:
                continue
            seen += 1
            try:
                rel = entry.relative_to(root).as_posix()
            except ValueError:
                rel = entry.name
            low = entry.name.lower()
            if ratchet_mod.is_test_file(rel) or low.endswith(js_suffixes):
                found.append(rel)
    return sorted(set(found))


def _workspace_fingerprint(root: Path | str | None) -> str:
    """Content fingerprint of the current workspace files bound to tests.

    Excludes state/cache/SCM directories so a test run's own caches do not
    make its evidence look stale, while any source/test/config change does."""
    if root is None:
        return ""
    from ... import ratchet as ratchet_mod
    base = Path(root)
    try:
        base = base.resolve()
    except OSError:
        pass
    skip = set(ratchet_mod.SKIP_DIRS)
    digest = hashlib.sha256()
    count = 0
    stack = [base]
    paths: list[Path] = []
    while stack and count < 1500:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if count >= 1500:
                break
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    name = entry.name
                    if name in skip or name.startswith(".") \
                            or name.startswith("pytest-of-"):
                        continue
                    stack.append(entry)
                    continue
                if not entry.is_file():
                    continue
            except OSError:
                continue
            count += 1
            paths.append(entry)
    for path in sorted(paths, key=lambda p: p.relative_to(base).as_posix()):
        try:
            rel = path.relative_to(base).as_posix()
            data = path.read_bytes()
        except (OSError, ValueError):
            continue
        digest.update(rel.encode("utf-8", errors="replace"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def _task_named_test_files(task: str, tests: list[str]) -> set[str]:
    """Workspace test files explicitly named by the task text."""
    text = str(task or "").replace("\\", "/")
    if not text:
        return set()
    named: set[str] = set()
    for rel in tests:
        base = rel.rsplit("/", 1)[-1]
        if rel in text or re.search(
                r"(?<![\w/.-])" + re.escape(base) + r"(?![\w.-])", text):
            named.add(rel)
    return named


def _command_test_coverage(root: Path, command: str, target: str,
                           tests: list[str]) -> tuple[set[str], bool]:
    """(covered test files, whole-suite) for a run_test command."""
    covered: set[str] = set()
    whole = False
    raw = str(command or "").strip()
    tokens: list[str] = []
    if raw:
        try:
            tokens = shlex.split(raw, posix=True)
        except ValueError:
            tokens = raw.split()
    if target:
        tokens.extend(str(target).split())
    by_base: dict[str, list[str]] = {}
    for rel in tests:
        by_base.setdefault(rel.rsplit("/", 1)[-1], []).append(rel)
    runner_words = {"python", "python3", "pytest", "py.test", "node",
                    "npm", "pnpm", "yarn", "go", "cargo", "unittest",
                    "vitest", "jest", "mocha", "npx"}
    skip_next = False
    saw_target = False
    for tok in tokens:
        tok = str(tok).strip().strip("`'\"")
        if not tok:
            continue
        if skip_next:
            skip_next = False
            continue
        if tok in ("-k", "--test-name-pattern", "-o", "-m", "--tb",
                   "--maxfail", "-p", "-c", "--rootdir", "--confcutdir"):
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        if "::" in tok:
            tok = tok.split("::", 1)[0]
        norm = tok.replace("\\", "/")
        if norm in (".", "./") or norm == root.as_posix():
            whole = True
            saw_target = True
            continue
        if norm.lower() in runner_words:
            continue
        # An absolute path inside the root.
        p = Path(norm)
        rel = ""
        if p.is_absolute():
            try:
                rel = p.resolve().relative_to(root.resolve()).as_posix()
            except Exception:
                rel = ""
        else:
            rel = norm.removeprefix("./")
        if not rel:
            continue
        candidate = root / rel
        try:
            exists = candidate.exists()
        except OSError:
            exists = False
        if exists and candidate.is_dir():
            saw_target = True
            prefix = rel.rstrip("/") + "/"
            matched = [t for t in tests if t.startswith(prefix)]
            if matched:
                covered.update(matched)
            elif rel in ("", "."):
                whole = True
            continue
        if rel in tests:
            saw_target = True
            covered.add(rel)
            continue
        base = rel.rsplit("/", 1)[-1]
        if base in by_base and (not exists or candidate.is_file()):
            saw_target = True
            covered.update(by_base[base])
            continue
        if exists and candidate.is_file():
            saw_target = True
            continue
        if "/" in norm or re.search(
                r"\.(?:py|js|jsx|mjs|cjs|ts|tsx|mts|cts|go|rs|rb|java)$",
                norm, re.IGNORECASE):
            # An explicit path-like target that is not a workspace test file
            # is an unrelated/missing check, not an omitted whole-suite run.
            saw_target = True
    if not saw_target:
        whole = True
    return covered, whole


_VERIFY_CLAUSE_WORD_RE = re.compile(
    r"\b(?:test|tests|pytest|unittest|suite|specs?|verify|verification|"
    r"check|checks|checking|green)\b", re.IGNORECASE)
_VERIFY_CLAUSE_ACTION_RE = re.compile(
    r"\b(?:run|runs|running|execute|pass|passes|passing|green|verify|"
    r"confirm|ensure|check|make\s+sure)\b", re.IGNORECASE)
_REQUIRED_TESTS_RE = re.compile(
    r"\buse\s+run_test\b"
    r"|\brun_test\b[^.\n]{0,80}\btests?\b"
    r"|\b(?:make|get|ensure|confirm|verify|check)\b[^.\n]{0,80}"
    r"\b(?:tests?|test\s+suite|suite|pytest|specs?)\b"
    r"[^.\n]{0,80}\b(?:pass|passes|passing|green)\b"
    r"|\buntil\s+(?:all\s+)?(?:the\s+)?tests?\s+"
    r"(?:pass|passes|are\s+green|go\s+green)\b"
    r"|\brun\s+(?:the\s+)?(?:tests?|pytest|test\s+suite|suite)\b",
    re.IGNORECASE)


def _task_requires_passing_tests(task, tracker=None) -> bool:
    """True when the task/plan clause itself requires tests to pass.

    Such a task cannot treat a red final suite as an unrelated pre-existing
    failure: its own declared verification is still unsatisfied. Tasks that
    never ask for passing tests keep the existing BUG-220 pre-existing
    exemption."""
    from ... import verify as verify_mod
    try:
        cleaned = verify_mod.clean_task_for_coverage(str(task or ""))
    except Exception:
        cleaned = str(task or "")
    if _is_conditional_repair_task(cleaned) \
            or _REQUIRED_TESTS_RE.search(cleaned or ""):
        return True
    if tracker is not None:
        try:
            if verify_mod.tracker_matches_task(tracker, task):
                for req in tracker.items:
                    if _is_test_verification_clause(req, verify_mod):
                        return True
        except Exception:
            pass
    return False


def _is_test_verification_clause(req, verify_mod=None) -> bool:
    """True for a task clause that asks to run/confirm tests rather than edit
    a source file. A clause naming only test files (e.g. "Use run_test to run
    test_mathops.py and confirm it passes") IS a verification clause; a clause
    naming a source file or asking to author tests is not."""
    if verify_mod is None:
        from ... import verify as verify_mod
    from ... import fileio, testlinks
    if getattr(req, "kind", "") != "edit" or getattr(req, "final", False):
        return False
    text = str(getattr(req, "text", "") or "")
    if not text or verify_mod._is_test_author_clause(text):
        return False
    saw_test_file = False
    for m in verify_mod._FILE_TOKEN_RE.finditer(text):
        tok = fileio.normalise_rel(m.group(0))
        try:
            is_test = bool(tok) and bool(testlinks.classify(tok)[0])
        except Exception:
            is_test = False
        if not is_test:
            return False
        saw_test_file = True
    low = text.lower()
    # `run_test` and `test_mathops.py` have no word boundary around "test"
    # (underscore/dot are word chars), so the standalone-word regex misses
    # the canonical R05 verification clause. A named test file or the
    # run_test tool is itself the test reference.
    if not (saw_test_file or "run_test" in low
            or _VERIFY_CLAUSE_WORD_RE.search(low)):
        return False
    return bool(_VERIFY_CLAUSE_ACTION_RE.search(low))


def _clause_named_test_files(req, verify_mod, workspace_tests) -> set[str]:
    """Workspace test files named by a verification clause (unmatched tokens
    are kept so a missing/non-workspace test target can never be covered)."""
    from ... import fileio
    out: set[str] = set()
    for m in verify_mod._FILE_TOKEN_RE.finditer(
            str(getattr(req, "text", "") or "")):
        tok = fileio.normalise_rel(m.group(0))
        if not tok:
            continue
        matches = [
            t for t in workspace_tests
            if t == tok or t.rsplit("/", 1)[-1] == tok.rsplit("/", 1)[-1]
        ]
        if matches:
            out.update(matches)
        else:
            out.add(tok)
    return out


def _credit_verification_clauses(root, task, tracker, *, tests_ok,
                                 check_cmd: str = "",
                                 runner_output: str = "") -> list:
    """Promote verification-only task clauses to VERIFIED after a green test
    run that actually covers their named test file(s).

    This never credits an edit clause, a test-authoring clause, or a clause
    whose named test file was not covered by the run; tests_ok must be True
    (red/infra/skipped runs leave the clause outstanding)."""
    if tests_ok is not True or tracker is None:
        return []
    from ... import verify as verify_mod
    from ...verify.requirements import REQ_VERIFIED, _compute_evidence_sha
    if not verify_mod.tracker_matches_task(tracker, task):
        return []
    command = str(check_cmd or "").strip()
    m = re.search(r"`([^`]+)`", command)
    if m:
        command = m.group(1).strip()
    rootp = Path(root) if root is not None else None
    workspace_tests = _workspace_test_files(rootp) if rootp is not None else []
    covered: set[str] = set()
    whole = False
    if rootp is not None and command:
        covered, whole = _command_test_coverage(
            rootp, command, "", workspace_tests)
    changed: list = []
    for req in tracker.items:
        if not _is_test_verification_clause(req, verify_mod):
            continue
        targets = _clause_named_test_files(req, verify_mod, workspace_tests)
        if targets:
            if not (whole or targets.issubset(covered)):
                continue
        elif not (whole or covered):
            continue
        req.tested = True
        req.blocked_reason = ""
        if command:
            req.check_cmd = command
        if req.workspace_revision is None \
                and tracker.workspace_revision is not None:
            req.workspace_revision = copy.deepcopy(tracker.workspace_revision)
        req.evidence_sha = _compute_evidence_sha(
            req, runner_output=runner_output, verified_files=[], root=rootp)
        if tracker._advance(req, REQ_VERIFIED):
            changed.append(req)
    return changed


def _conditional_repair_run_relevant(
        root: Path | str | None, task: str, run: dict,
        outcome: dict) -> tuple[bool, str]:
    """Whether a passing run covers the workspace/task test scope."""
    command = str(outcome.get("command") or run.get("command") or "")
    target = str(run.get("target") or "")
    filt = str(run.get("filter") or "").strip()
    if filt:
        return False, "filtered test run is not full-suite evidence"
    if re.search(r"(?:^|\s)(?:-k|--test-name-pattern)(?:\s|=)", command):
        return False, "filtered test run is not full-suite evidence"
    if "::" in target or re.search(r"[\w./-]+\.(?:py|js|ts|mjs|cjs)::",
                                  command):
        return False, "single test node is not full-suite evidence"
    if root is None:
        return (True, "") if run.get("relevant") else (
            False, "test relevance could not be verified")
    base = Path(root)
    tests = _workspace_test_files(base)
    if not tests:
        return False, "no test files exist in the current workspace"
    covered, whole = _command_test_coverage(base, command, target, tests)
    if whole:
        covered = set(tests)
    if not covered:
        return False, "test run did not target a workspace test file"
    named = _task_named_test_files(task, tests)
    required = named if named else set(tests)
    missing = sorted(required - covered)
    if missing:
        return (False,
                "test run does not cover the relevant test file(s): "
                + ", ".join(missing[:6]))
    return True, ""


def _message_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(str(item or ""))
        return "".join(parts)
    return str(content or "")


def _extract_gather_test_runs(agent, results=()) -> list[dict]:
    """Ordered `run_test` observations from the gather conversation.

    Freshness is tracked by action order: a successful mutation after a test
    makes that earlier run stale. Accepted answer edits after gather also
    invalidate gather test evidence."""
    messages = list(getattr(agent, "_messages", None) or ())
    actions: list[tuple[int, dict, str]] = []
    seq = 0
    for pos, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        raw = _message_text(msg)
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        action = str(obj.get("action") or obj.get("tool") or "").strip().lower()
        if not action:
            continue
        obs = ""
        for nxt in messages[pos + 1:]:
            if isinstance(nxt, dict) and nxt.get("role") == "user":
                obs = _message_text(nxt)
                break
        actions.append((seq, obj, obs))
        seq += 1

    mutating = {
        "write", "append", "move", "delete", "rename", "rename_symbol",
        "edit_file", "write_file", "edit_files", "create", "create_file",
        "run",
    }
    mutation_seqs: list[int] = []
    for idx, obj, obs in actions:
        action = str(obj.get("action") or obj.get("tool") or "").strip().lower()
        if action not in mutating:
            continue
        head = obs.lstrip()
        if head.startswith(("ERROR", "NOT WRITTEN", "STAGED for Diff Review",
                            "[PERMISSION DENIED", "refused")):
            continue
        if action == "run" and head.startswith("RUN ") and "BLOCKED" in head:
            continue
        mutation_seqs.append(idx)

    runs: list[dict] = []
    for idx, obj, obs in actions:
        action = str(obj.get("action") or obj.get("tool") or "").strip().lower()
        if action != "run_test":
            continue
        target = str(obj.get("target") or obj.get("file") or "").strip()
        filt = str(obj.get("filter") or "").strip()
        parsed = _parse_test_run_observation(obs)
        runs.append({
            "action": "run_test",
            "seq": idx,
            "target": target,
            "filter": filt,
            "task": str(getattr(agent, "_gather_task", "") or ""),
            "output": parsed["output"],
            "command": parsed["command"],
            "ok": bool(parsed["ok"]),
            "reason": parsed["reason"],
            "returncode": parsed["returncode"],
            "passed": parsed["passed"],
            "stale_after": any(m > idx for m in mutation_seqs),
        })

    if not runs:
        # Fallback for agents/mocks without a full message log: the gathered
        # source keeps each action's observation in order.
        gathered = str(getattr(agent, "gathered_source", "") or "")
        if not gathered:
            gathered = str(getattr(agent, "gathered", "") or "")
        if gathered:
            chunks = re.split(r"\n\n(?=--- )", gathered)
            muts: list[int] = []
            parsed_runs: list[tuple[int, str]] = []
            for idx, chunk in enumerate(chunks):
                if not chunk.startswith("--- "):
                    continue
                first, _, rest = chunk[4:].partition("\n")
                action = first.strip().split(" ", 1)[0].lower()
                if action == "run_test":
                    parsed_runs.append((idx, rest))
                elif action in mutating and not rest.lstrip().startswith(
                        ("ERROR", "NOT WRITTEN", "STAGED")):
                    muts.append(idx)
            for idx, obs in parsed_runs:
                parsed = _parse_test_run_observation(obs)
                runs.append({
                    "action": "run_test", "seq": idx, "target": "",
                    "filter": "", "output": parsed["output"],
                    "command": parsed["command"], "ok": bool(parsed["ok"]),
                    "reason": parsed["reason"],
                    "returncode": parsed["returncode"],
                    "passed": parsed["passed"],
                    "stale_after": any(m > idx for m in muts),
                })
    if any(getattr(r, "ok", False) and getattr(r, "file", "")
           for r in (results or ())):
        for run in runs:
            run["stale_after"] = True
    return runs


def _collect_task_test_runs(root: Path | str | None, agent, task: str = "",
                            results=(), *,
                            gather_fingerprint: str | None = None) -> list[dict]:
    """Attach workspace freshness and relevance metadata to gather test runs."""
    runs = _extract_gather_test_runs(agent, results=results)
    if not runs:
        return runs
    current_fp = _workspace_fingerprint(root)
    fp = gather_fingerprint if gather_fingerprint else current_fp
    if gather_fingerprint and current_fp != gather_fingerprint:
        for run in runs:
            run["stale_after"] = True
    for run in runs:
        parsed = _parse_test_run_observation(run.get("output", ""))
        run.update({
            "ok": bool(parsed["ok"]),
            "reason": parsed["reason"],
            "command": parsed["command"] or run.get("command", ""),
            "returncode": parsed["returncode"],
            "passed": parsed["passed"],
            "workspace_fingerprint": fp,
        })
        relevant, why = _conditional_repair_run_relevant(
            root, task, run, parsed)
        run["relevant"] = bool(relevant)
        run["relevance_reason"] = why
    return runs


def _conditional_repair_miss(root: Path | str | None, task: str, tr) -> str:
    """Reason a conditional repair task is not yet evidenced as complete, or
    '' when a fresh, relevant, genuinely passing test run covers it."""
    if not _is_conditional_repair_task(task):
        return "not a conditional repair task"
    tests_infra = str(getattr(tr, "tests_infra", "") or "")
    if tests_infra:
        return f"independent tests stopped on infrastructure ({tests_infra})"
    if getattr(tr, "tests_ok", None) is False:
        # A conditional repair task's own contract is "tests pass": a red
        # suite is not excused merely because it was red at baseline.
        return "independent test runner reported failures"
    runs = getattr(tr, "test_runs", None)
    if not isinstance(runs, list) or not runs:
        return "no fresh test-run evidence on the current workspace"
    run = runs[-1]
    if not isinstance(run, dict):
        return "malformed test-run evidence"
    if run.get("stale_after"):
        return "test evidence predates a later workspace mutation"
    recorded_fp = str(run.get("workspace_fingerprint") or "")
    if root is not None and recorded_fp:
        current_fp = _workspace_fingerprint(root)
        if current_fp != recorded_fp:
            return "test evidence is stale for the current workspace"
    parsed = _parse_test_run_observation(run.get("output", ""))
    if not parsed["ok"]:
        return parsed["reason"] or "test run did not pass"
    relevant, why = _conditional_repair_run_relevant(root, task, run, parsed)
    if not relevant:
        return why or "test run is not relevant to this task"
    return ""


def _conditional_repair_satisfied(root: Path | str | None, task: str,
                                  tr) -> bool:
    """True when a conditional repair task has fresh, green, relevant test
    evidence on the current workspace."""
    return (bool(_is_conditional_repair_task(task))
            and not _conditional_repair_miss(root, task, tr))


@dataclass
class _PendingTestCheck:
    """A landed edit whose only open obligation is a shared test file."""

    agent: Any
    results: list
    blocks: list
    target: str
    protected: dict[str, str]
    retry_truth: dict

    @staticmethod
    def _hashes(root, paths) -> dict[str, str]:
        from ... import security
        hashes = {}
        try:
            for rel in paths:
                path = security.resolve_safe_path(root, rel)
                if not path.is_file():
                    return {}
                hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        except (OSError, security.SecurityError):
            return {}
        return hashes

    @classmethod
    def from_retry(cls, root, task, agent, original, retry,
                   following) -> _PendingTestCheck | None:
        from ... import fileio, verify as verify_mod
        from ...edits import parse_edits
        from ..answer import _replacements_on_disk

        tracker = getattr(agent, "requirements", None)
        truth = getattr(retry, "terminal_result", {})
        runs = getattr(retry, "test_runs", None)
        if (not runs or retry.results or retry.settled
                or retry.fabricated or retry.budget_hit or retry.tests_infra
                or truth.get("resolved_by_recheck") is not False
                or _needs_visual_evidence(task) or _is_conditional_repair_task(task)
                or not verify_mod.tracker_matches_task(tracker, task)
                or original.tests_ok is not False or original.tests_infra
                or original.ok is False or original.budget_hit or original.rolled_back
                or not original.applied or not all(r.ok for r in original.results)
                or any(f.severity == "error" and f.kind != "tests"
                       for f in original.findings + retry.findings)):
            return None
        # Never carry missing edits/reports or prior-context obligations into
        # the test-only close. Preserve the actual edit tracker, not the
        # empty tracker built for the no-op retry.
        checks = [r for r in tracker.items if _is_test_verification_clause(r)]
        if len(checks) != 1 or len(tracker.outstanding_obligations()) != 1:
            return None
        tests = _workspace_test_files(root)
        targets = _clause_named_test_files(checks[0], verify_mod, tests)
        run = runs[-1]
        if (len(targets) != 1 or run.get("target") not in targets
                or not targets <= _task_named_test_files(following, tests)
                or run.get("returncode") != 1 or not run.get("relevant")
                or run.get("stale_after")
                or run.get("workspace_fingerprint") != _workspace_fingerprint(root)):
            return None
        denied = set(verify_mod.deny_paths_from_task(task))
        blocks = parse_edits(original.reply)
        files = {b.file for b in blocks}
        named = {fileio.normalise_rel(m.group(0))
                 for r in tracker.items if r.is_edit and r.final
                 for m in verify_mod._FILE_TOKEN_RE.finditer(r.text)}
        if (not blocks or files != set(original.changed) or named - denied != files
                or files & (denied | set(tests))
                or not _replacements_on_disk(root, blocks)):
            return None
        protected = cls._hashes(root, targets | denied)
        if not protected:
            return None
        return cls(agent, original.results, blocks, run["target"], protected, truth)

    def recheck(self, root, cfg, idx, task) -> bool:
        from ..answer import _replacements_on_disk
        from ..repair import _emit_two_phase_close

        tracker = self.agent.requirements
        green = False
        if (_replacements_on_disk(root, self.blocks)
                and self._hashes(root, self.protected) == self.protected):
            before = _workspace_fingerprint(root)
            run = _parse_test_run_observation(
                tools_mod.tool_run_test(idx, cfg, target=self.target))
            green = (run["ok"] and before == _workspace_fingerprint(root)
                     and _conditional_repair_run_relevant(root, task, {}, run)[0])
            if green:
                _credit_verification_clauses(
                    root, task, tracker, tests_ok=True,
                    check_cmd=run["command"], runner_output=run["output"])
        _emit_two_phase_close(root, cfg, self.agent, self.results, green, [])
        return green and not tracker.outstanding_obligations()


# ---------------------------------------------------------------------------
# Bounded recovery helpers for malformed generated tests / escaped newlines
# ---------------------------------------------------------------------------

def _decode_literal_escaped_newlines(text: str) -> str:
    """Decode a one-line source blob whose newlines arrived as literal `\\n`.

    Only a file that DOES NOT already parse and becomes parseable after the
    decode is changed; a valid file containing a literal `\\n` inside a
    string literal is left byte-identical."""
    src = str(text or "")
    if "\\n" not in src:
        return src
    nonempty = [ln for ln in src.splitlines() if ln.strip()]
    if len(nonempty) > 1:
        return src
    try:
        ast.parse(src)
        return src
    except (SyntaxError, ValueError):
        pass
    candidate = (src.replace("\\r\\n", "\n").replace("\\n", "\n")
                 .replace("\\t", "\t"))
    try:
        ast.parse(candidate)
        return candidate
    except (SyntaxError, ValueError):
        alt = candidate.replace('\\"', '"').replace("\\'", "'")
        try:
            ast.parse(alt)
        except (SyntaxError, ValueError):
            # An indented fragment (e.g. a replacement body) cannot parse
            # standalone; `\n` followed by indentation/newline is still
            # unmistakably escaped code rather than a string literal.
            if re.search(r"\\n(?:[ \t]{2,}|\\n)", src):
                return alt if alt != candidate else candidate
            return src
        return alt


def _strip_prefixed_lines(body: str) -> tuple[str, bool]:
    """Strip read-style ``NNN | `` prefixes from whichever lines carry one."""
    lines = body.split("\n")
    out: list[str] = []
    changed = False
    for ln in lines:
        m = re.match(r"^[ \t]*\d+[ \t]*\|[ \t]?(.*)$", ln)
        if m:
            changed = True
            out.append(m.group(1))
        else:
            out.append(ln)
    return "\n".join(out), changed


def _strip_numbered_body(body: str) -> tuple[str, bool]:
    lines = body.split("\n")
    nonempty = [ln for ln in lines if ln.strip()]
    if not nonempty:
        return body, False
    new_body, changed = _strip_prefixed_lines(body)
    matched = sum(1 for ln in lines
                  if re.match(r"^[ \t]*\d+[ \t]*\|", ln))
    if matched != len(nonempty):
        return body, False
    return new_body, changed


def _normalize_numbered_edit_reply(reply: str) -> str:
    """Normalize small-model edit-reply slips before parsing/applying:

    * strip read-style line-number prefixes (`22 | text`) from SEARCH/REPLACE
      bodies (models copy the numbered SOURCE view; applying it verbatim
      writes the number as code and breaks the file);
    * decode a one-line `.py` body whose newlines arrived as literal `\\n`
      when doing so turns invalid code into parseable code."""
    text = str(reply or "")
    if not text:
        return text
    if not re.search(r"(?m)^[ \t]*\d+[ \t]*\|", text) \
            and "\\n" not in text:
        return text
    try:
        from ...edits._common import BLOCK_RE
    except Exception:
        return text
    matches = list(BLOCK_RE.finditer(text))
    if not matches:
        return text
    new_text = text
    for m in reversed(matches):
        whole = m.group(0)
        lines = whole.split("\n")
        header = lines[0] if lines else ""
        target = header.split("FILE:", 1)[-1].strip().split()[0] \
            if "FILE:" in header else ""
        sep_idx = None
        close_idx = None
        for i, ln in enumerate(lines):
            if sep_idx is None and i >= 2 \
                    and re.match(r"^[ \t]*={5,}[ \t]*$", ln):
                sep_idx = i
            elif sep_idx is not None and i > sep_idx \
                    and re.match(r"^[ \t]*>{5,}\s*REPLACE", ln):
                close_idx = i
                break
        if sep_idx is None or close_idx is None:
            continue
        search = "\n".join(lines[2:sep_idx])
        replace = "\n".join(lines[sep_idx + 1:close_idx])
        new_search, c1 = _strip_numbered_body(search)
        new_replace, c2 = _strip_numbered_body(replace)
        if c1 or c2:
            # A mixed body (a quoted numbered line plus a newly added
            # unprefixed line, e.g. an appended marker) must be stripped too;
            # leaving the prefix on only one side writes "NNN | " into the
            # file and mutates the quoted existing line.
            if not c1:
                new_search, p1 = _strip_prefixed_lines(search)
                c1 = c1 or p1
            if not c2:
                new_replace, p2 = _strip_prefixed_lines(replace)
                c2 = c2 or p2
        c3 = c4 = False
        if target.lower().endswith(".py"):
            dec_search = _decode_literal_escaped_newlines(new_search)
            if dec_search != new_search:
                new_search, c3 = dec_search, True
            dec_replace = _decode_literal_escaped_newlines(new_replace)
            if dec_replace != new_replace:
                new_replace, c4 = dec_replace, True
        if not (c1 or c2 or c3 or c4):
            continue
        rebuilt = lines[:2] + new_search.split("\n") \
            + lines[sep_idx:sep_idx + 1] + new_replace.split("\n") \
            + lines[close_idx:]
        new_text = new_text[:m.start()] + "\n".join(rebuilt) \
            + new_text[m.end():]
    return new_text


def _has_test_assertion(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, (ast.Assert, ast.Raise)):
            return True
        if isinstance(sub, ast.Call):
            fn = sub.func
            name = (fn.attr if isinstance(fn, ast.Attribute)
                    else fn.id if isinstance(fn, ast.Name) else "")
            if name and (name.startswith("assert") or name in ("fail", "raises")
                         or name.startswith("assert_")):
                return True
    return False


def _placeholder_test_functions(node: ast.AST) -> list[str]:
    out: list[str] = []

    def _visit_func(fn):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return
        if not str(fn.name).startswith("test_"):
            return
        if _has_test_assertion(fn):
            return
        body = list(fn.body)
        if body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            body = body[1:]
        if not body:
            out.append(fn.name)
            return
        if any(isinstance(st, ast.Pass) for st in body) \
                or all(isinstance(st, (ast.Pass, ast.Expr)) for st in body):
            out.append(fn.name)

    if isinstance(node, (ast.Module, ast.ClassDef)):
        for st in getattr(node, "body", ()):
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit_func(st)
            elif isinstance(st, ast.ClassDef):
                for m in st.body:
                    _visit_func(m)
    return out


def _generated_test_issue(root: Path | str, rel: str) -> str:
    """A short diagnostic when a generated test file is malformed/incomplete."""
    if not str(rel).lower().endswith(".py"):
        return ""
    path = Path(root) / rel
    try:
        text, _style = _read_text(path)
    except OSError:
        return ""
    if not text.strip():
        return "test file is empty"
    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        return (f"test file has a syntax error at line {e.lineno}: "
                f"{e.msg}")
    except ValueError as e:
        return f"test file does not parse: {e}"
    funcs: list[ast.AST] = []
    for st in tree.body:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and str(st.name).startswith("test_"):
            funcs.append(st)
        elif isinstance(st, ast.ClassDef):
            funcs.extend(m for m in st.body
                         if isinstance(m, (ast.FunctionDef,
                                           ast.AsyncFunctionDef))
                         and str(m.name).startswith("test_"))
    if not funcs:
        return "test file contains no executable test functions"
    if not any(_has_test_assertion(fn) for fn in funcs):
        return "test file contains no real assertions"
    placeholders = _placeholder_test_functions(tree)
    if placeholders:
        return ("incomplete placeholder test(s) without assertions: "
                + ", ".join(placeholders[:5]))
    return ""


def _read_text(path: Path) -> tuple[str, Any]:
    from ... import fileio
    return fileio.read(path, errors="strict")


__all__ = [
    "_NOOP_PHRASES", "_is_noop", "_structured_files",
    "_normalized_reply", "_EDIT_REFUSAL_HEAD_RE", "_edit_refusal_head",
    "_INCOMPLETE_VERBS", "_INCOMPLETE_RES", "_declares_incomplete",
    "_UNVERIFIED_RES", "_PRIOR_ATTEMPT_RE", "_PRONOUN_START_RE",
    "_strip_prior_attempt_prose", "_UNVERIFIED_PHRASES", "_reply_says_unverified",
    "_VERDICT_RE", "_verdict_of", "_VERIFY_WORDS", "_is_verification_task",
    "_NOOP_VERIFY_PREFIXES", "_is_noop_verify_item", "_noop_verify_already_green",
    "_REPORT_BUDGET", "_clip_report", "_EVIDENCE_WORDS", "_enabled_live_tools",
    "_evidence_hint", "_LIVE_STEP", "_LIVE_TITLE", "_needs_live_evidence",
    "_used_live_evidence", "_VISUAL_STEP", "_VISUAL_ACTIONS", "_VISUAL_TITLE",
    "_needs_visual_evidence", "_used_visual_evidence", "_observed_the_app",
    "_live_kinds_of", "_evidence_failure", "_evidence_miss_is_procedural",
    "_DISABLED_TOOL_BLOCKER_RES", "_MISSING_BINARY_BLOCKER_RES",
    "_FILE_NOT_FOUND_RE", "_LAUNCH_CONTEXT_RE", "_environment_blocker_reason",
    "_VERIFY_RETRY_NOTE", "_VISUAL_RETRY_NOTE", "_build_procedural_retry_note",
    "install_modules", "INVESTIGATE_SYSTEM", "_VERDICT_BRIEF", "_TOOL_SYNTAX",
    "_looks_like_tool_calls_only", "_PROMISE_HEAD_RE", "_EDIT_BLOCK_MARK_RE",
    "_REPORT_EVIDENCE_RE", "_report_prose", "_looks_like_unexecuted_promise",
    "_unusable_report", "_prose_collapse",
    "VerificationVerdict", "detect_self_certification", "is_self_certification",
    "classify_check_outcome",
    "_is_conditional_repair_task", "_parse_test_run_observation",
    "_workspace_test_files", "_workspace_fingerprint",
    "_task_named_test_files", "_command_test_coverage",
    "_conditional_repair_run_relevant", "_extract_gather_test_runs",
    "_collect_task_test_runs", "_conditional_repair_miss",
    "_conditional_repair_satisfied", "_decode_literal_escaped_newlines",
    "_strip_numbered_body", "_normalize_numbered_edit_reply",
    "_has_test_assertion", "_placeholder_test_functions",
    "_generated_test_issue",
]


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("_enabled_live_tools", _enabled_live_tools)
_svc.register("_is_verification_task", _is_verification_task)
_svc.register("_needs_live_evidence", _needs_live_evidence)
_svc.register("_needs_visual_evidence", _needs_visual_evidence)
_svc.register("_used_live_evidence", _used_live_evidence)
_svc.register("_is_conditional_repair_task", _is_conditional_repair_task)
_svc.register("_conditional_repair_satisfied", _conditional_repair_satisfied)
_svc.register("_conditional_repair_miss", _conditional_repair_miss)
_svc.register("pip_name", pip_name)
_svc.register("run_verify", run_verify)
