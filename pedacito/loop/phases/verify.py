"""Verification gate invocation and verdict evaluation phase (WP-8202a).

Owns the evidence / verdict / "already complete" matchers and the procedural
retry-note builder the outer loop uses to evaluate a task's verification
outcome. It delegates the actual test/verify execution to the existing
:mod:`pedacito.loop.verify` module (``run_verify``, ``pip_name``) and only
adds the phrase-matching layer on top.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ... import safety
from ... import test_classify
from ... import tools as tools_mod
from ..types import LoopServices
from ..verify import pip_name, run_verify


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
    if tests_ok is False and not getattr(tr, "tests_preexisting_only", False):
        return "independent test runner failed (tests_ok=False)"
    self_cert = detect_self_certification(tr.reply or "", tr=tr)
    if self_cert:
        return self_cert
    live_ok = getattr(tr, "live_ok", None)
    if live_ok is None:                 # callers/tests predating the flag
        live_ok = _svc._used_live_evidence(getattr(tr, "steps", ()))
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
]


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("_enabled_live_tools", _enabled_live_tools)
_svc.register("_is_verification_task", _is_verification_task)
_svc.register("_needs_live_evidence", _needs_live_evidence)
_svc.register("_needs_visual_evidence", _needs_visual_evidence)
_svc.register("_used_live_evidence", _used_live_evidence)
_svc.register("pip_name", pip_name)
_svc.register("run_verify", run_verify)
