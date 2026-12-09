"""R-406 regression tests for the v0.8.6 Cycle 4 dogfood gate fix (M4).

Deterministic, offline coverage for the defect fixed in Repair Work Package
R-406:

* M4 -- the verify/coverage pass mined the campaign's gate telemetry prose as
  required source-file literals. A rejected review gate stashes its decision
  on ``wp.micro_facts['gate_decision']`` and the campaign renders it into the
  task as a ``- gate_decision: {"verdict": "request_changes", "profile_used":
  ..., "token_usage": {...}}`` micro-fact bullet (str(dict) repr or JSON,
  sometimes pretty-printed); the fail-closed reason ("Review gate returned
  unparseable verdict; ...") and bare ``profile_used`` / ``token_usage`` lines
  can ride along too. Coverage clause / required-literal mining then demanded
  impossible fragments ("profile_used", ", and in" style JSON shards) in the
  edited source file, so a campaign repair round could never go green.
  ``strip_review_packet_context`` now removes those lines (with their balanced
  JSON payloads) before any mining, while a clean user task stays
  byte-identical and clauses surrounding mid-task telemetry survive.

Every test is hermetic: no network, no model calls, no browser.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import verify  # noqa: E402
from pedacito.campaign_gates import GateDecision  # noqa: E402
from pedacito.edits import Result  # noqa: E402


# --------------------------------------------------------------------------- #
# shared fixtures: the exact decision shape the review gate produces
# --------------------------------------------------------------------------- #

_BRIEF = "Add the thrust vector to src/main.js."

# The reason carries inner double quotes: JSON-escaped, the quoted-literal
# miner shards it into impossible fragments ("The \\", "clause is unmet, and
# in src/main.js ...") -- the observed C4 symptom.
_DECISION = GateDecision(
    verdict="request_changes",
    tier="tier2",
    reasons=['The "thrust vector" clause is unmet, and in src/main.js the '
             "old stub remains."],
    required_fixes=["Add the thrust vector to src/main.js."],
    risk_level="medium",
    profile_used="gate_hosted",
    token_usage={"input": 1200, "output": 340},
)
_DICT = _DECISION.to_dict()

# Telemetry tokens that must never survive into coverage mining.
_TELEMETRY_TOKENS = (
    "gate_decision", "profile_used", "token_usage", "request_changes",
    "gate_hosted", "risk_level", "required_fixes", "verdict",
    "Review gate returned", "clause is unmet", "and in src/main.js",
)


def _micro_facts_task(payload: str) -> str:
    """The campaign ``_wp_task_text`` rendering: a Micro-facts section whose
    gate_decision bullet carries the whole decision dict."""
    return _BRIEF + "\n\nMicro-facts:\n- gate_decision: " + payload + "\n"


_TASKS = {
    # single-line JSON bullet (the observed C4 shape)
    "json": _micro_facts_task(json.dumps(_DICT)),
    # single-line str(dict) repr bullet (f"- {key}: {value}" rendering)
    "repr": _micro_facts_task(str(_DICT)),
    # pretty-printed multi-line JSON block
    "pretty": _BRIEF + "\n\ngate_decision: " + json.dumps(_DICT, indent=2)
              + "\n",
    # bare fail-closed reason prose + telemetry lines
    "prose": (_BRIEF + "\n\nReview gate returned unparseable verdict; "
              "requiring explicit re-review or operator sign-off.\n"
              "profile_used: gate_hosted\n"
              'token_usage: {"input": 1200, "output": 340}\n'),
}


def _edit_result(before: str, after: str) -> Result:
    return Result(True, "src/main.js", "applied", before=before, after=after)


# =========================================================================== #
# M4 -- gate telemetry is stripped before coverage mining
# =========================================================================== #

@pytest.mark.parametrize("kind", sorted(_TASKS))
def test_r406_strip_removes_gate_telemetry(kind):
    cleaned = verify.strip_review_packet_context(_TASKS[kind])
    assert _BRIEF in cleaned
    for token in _TELEMETRY_TOKENS:
        assert token not in cleaned, (kind, token)


@pytest.mark.parametrize("kind", sorted(_TASKS))
def test_r406_clean_task_for_coverage_keeps_only_user_brief(kind):
    cleaned = verify.clean_task_for_coverage(_TASKS[kind])
    assert _BRIEF in cleaned
    for token in _TELEMETRY_TOKENS:
        assert token not in cleaned, (kind, token)


@pytest.mark.parametrize("kind", sorted(_TASKS))
def test_r406_requirements_miner_ignores_gate_telemetry(kind):
    reqs = verify._requirements_from_task(_TASKS[kind])
    texts = " ".join(r.text for r in reqs)
    lits = [lit for r in reqs for lit in r.literals]
    for token in _TELEMETRY_TOKENS:
        assert token not in texts, (kind, token)
        assert all(token not in lit for lit in lits), (kind, token)
    # The real clause survives and is the only requirement left.
    assert [r.text for r in reqs] == ["Add the thrust vector to src/main.js"]


@pytest.mark.parametrize("kind", sorted(_TASKS))
def test_r406_coverage_no_phantom_required_literal(tmp_path, kind):
    """End-to-end: an edit addressing the real clause must not raise a
    coverage warning demanding gate-telemetry literals in the source file."""
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    before = "let x = 1;\n"
    after = "let x = 1;\nconst thrustVector = 2;\n"
    (root / "src" / "main.js").write_text(before, encoding="utf-8")
    (root / "src" / "main.js").write_text(after, encoding="utf-8")
    findings = verify.check_coverage(
        verify.clean_task_for_coverage(_TASKS[kind]),
        "added the thrust vector", [_edit_result(before, after)], root=root)
    msgs = " ".join(f.message for f in findings)
    for token in _TELEMETRY_TOKENS:
        assert token not in msgs, (kind, token)
    assert not any(f.kind == "coverage" and "required literal" in f.message
                   for f in findings), msgs
    assert findings == [], msgs


@pytest.mark.parametrize("kind", sorted(_TASKS))
def test_r406_stripping_is_idempotent(kind):
    once = verify.strip_review_packet_context(_TASKS[kind])
    assert verify.strip_review_packet_context(once) == once


# =========================================================================== #
# M4 -- line shapes: reason prose, telemetry keys, payloads
# =========================================================================== #

def test_r406_review_gate_returned_prose_variants():
    reason = ("Review gate returned unparseable verdict; requiring explicit "
              "re-review or operator sign-off.")
    for lead in ("", "- ", "* ", "  "):
        task = _BRIEF + "\n\n" + lead + reason + "\n"
        cleaned = verify.strip_review_packet_context(task)
        assert _BRIEF in cleaned
        assert "Review gate returned" not in cleaned
        assert "sign-off" not in cleaned


def test_r406_profile_used_and_token_usage_line_variants():
    variants = [
        "profile_used: gate_hosted",
        "- profile_used: gate_hosted",
        '"profile_used": "gate_hosted",',
        'token_usage: {"input": 1200, "output": 340}',
        "- token_usage: {'input': 1200, 'output': 340}",
        # multi-line payload: the balanced-brace scan consumes every line
        "token_usage: " + json.dumps({"input": 1200, "output": 340},
                                     indent=2),
    ]
    for variant in variants:
        task = _BRIEF + "\n\n" + variant + "\n"
        cleaned = verify.strip_review_packet_context(task)
        assert _BRIEF in cleaned, variant
        for token in ("profile_used", "token_usage", "gate_hosted", "1200"):
            assert token not in cleaned, (variant, token)


def test_r406_gate_decision_payload_with_nested_braces_and_quotes():
    # Braces and escaped quotes inside string values never close the block
    # early: the whole decision goes, the user clause stays.
    payload = json.dumps({
        "verdict": "request_changes",
        "reasons": ['a "quoted { brace }" reason, and in src/main.js'],
        "token_usage": {"input": 1, "output": 2},
        "profile_used": "gate",
    })
    task = _BRIEF + "\n\n- gate_decision: " + payload + "\n"
    cleaned = verify.strip_review_packet_context(task)
    assert cleaned == _BRIEF
    reqs = verify._requirements_from_task(task)
    assert [r.text for r in reqs] == ["Add the thrust vector to src/main.js"]


# =========================================================================== #
# M4 -- surgical removal: surrounding user content survives
# =========================================================================== #

def test_r406_telemetry_between_user_clauses_keeps_both():
    task = (_BRIEF + "\n\nMicro-facts:\n- gate_decision: "
            + json.dumps(_DICT) + "\n\nKeep the vector fallbacks in place.\n")
    cleaned = verify.strip_review_packet_context(task)
    assert _BRIEF in cleaned
    assert "Keep the vector fallbacks in place." in cleaned
    for token in _TELEMETRY_TOKENS:
        assert token not in cleaned, token


def test_r406_non_gate_micro_facts_survive():
    # Only gate telemetry is stripped: a sibling non-gate fact and the
    # "Verify with:" trailer keep their text (and their section header).
    task = (_BRIEF + "\n\nMicro-facts:\n- gate_decision: "
            + json.dumps(_DICT)
            + "\n- last_test: 1 passed\n\nVerify with: python -m pytest -q\n")
    cleaned = verify.strip_review_packet_context(task)
    assert _BRIEF in cleaned
    assert "Micro-facts:" in cleaned
    assert "- last_test: 1 passed" in cleaned
    assert "Verify with: python -m pytest -q" in cleaned
    for token in _TELEMETRY_TOKENS:
        assert token not in cleaned, token
    # No telemetry literal is mined from the full rendering either.
    lits = [lit for r in verify._requirements_from_task(task)
            for lit in r.literals]
    for token in _TELEMETRY_TOKENS:
        assert all(token not in lit for lit in lits), token


def test_r406_orphan_micro_facts_header_dropped():
    # gate_decision was the section's only bullet: the emptied header must
    # not linger -- a verb-less "Micro-facts:" soft clause would merge into
    # the user's clause and the colon filter would eat it.
    task = _micro_facts_task(str(_DICT))
    cleaned = verify.strip_review_packet_context(task)
    assert "Micro-facts:" not in cleaned
    assert [r.text for r in verify._requirements_from_task(task)] == [
        "Add the thrust vector to src/main.js"]


def test_r406_telemetry_before_new_task_marker_keeps_current_task():
    task = ("Add x to a.js.\n- gate_decision: " + json.dumps(_DICT)
            + "\n\nNEW TASK\nAdd the yaw damper to b.js.")
    cleaned = verify.strip_review_packet_context(task)
    assert "Add the yaw damper to b.js." in cleaned
    assert "gate_decision" not in cleaned
    reqs = verify._requirements_from_task(task)
    assert any("yaw damper" in r.text for r in reqs)
    assert all("gate_decision" not in r.text for r in reqs)


def test_r406_truncated_gate_json_never_eats_the_next_task():
    # A payload truncated by the packet budget has no closing brace: the
    # scan stops at the task marker instead of consuming the next task.
    task = ('Add x to a.js.\n\ngate_decision: {"verdict": "request_changes", '
            '"profile_used": "gate_hosted"\n\nNEW TASK\n'
            'Add the yaw damper to b.js.')
    cleaned = verify.strip_review_packet_context(task)
    assert "Add the yaw damper to b.js." in cleaned
    assert "request_changes" not in cleaned
    assert "profile_used" not in cleaned
    reqs = verify._requirements_from_task(task)
    assert any("yaw damper" in r.text for r in reqs)


def test_r406_full_wp_rendering_no_required_literal(tmp_path):
    """The full campaign task shape: brief, target files, a Micro-facts
    section carrying the gate decision beside a normal fact, the fenced
    repair context and the verify trailer. No gate literal may be demanded
    of the edited file."""
    task = (
        "Add the thrust vector to src/main.js.\n\n"
        "Target files: src/main.js\n\n"
        "Micro-facts:\n"
        "- gate_decision: " + json.dumps(_DICT) + "\n"
        "- last_test: 1 passed\n\n"
        "<!-- pedacito:handoff:start -->\n"
        "### Repair Context (fix these before anything else)\n"
        "Review gate returned unparseable verdict; requiring explicit "
        "re-review or operator sign-off.\n"
        "<!-- pedacito:handoff:end -->\n\n"
        "Verify with: python -m pytest -q\n"
    )
    clean = verify.clean_task_for_coverage(task)
    for token in _TELEMETRY_TOKENS:
        assert token not in clean, token
    lits = [lit for r in verify._requirements_from_task(task)
            for lit in r.literals]
    for token in _TELEMETRY_TOKENS:
        assert all(token not in lit for lit in lits), token
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    before = "let x = 1;\n"
    after = "let x = 1;\nconst thrustVector = 2;\n"
    (root / "src" / "main.js").write_text(after, encoding="utf-8")
    findings = verify.check_coverage(
        clean, "added the thrust vector", [_edit_result(before, after)],
        root=root)
    msgs = " ".join(f.message for f in findings)
    assert not any(f.kind == "coverage" and "required literal" in f.message
                   for f in findings), msgs
    for token in _TELEMETRY_TOKENS:
        assert token not in msgs, token


# =========================================================================== #
# M4 -- clean user tasks stay byte-identical
# =========================================================================== #

_CLEAN_TASKS = (
    "Add the thrust vector to src/main.js. Keep the vector fallbacks.",
    'Add the tagline "Consultant, builder, lifelong tinker" to index.html.',
    # user prose that merely MENTIONS the telemetry words mid-sentence
    "Document the profile_used field in README.md.",
    "Add a gate_decision summary panel to src/ui.js.",
    "Explain what token_usage means in the docs.",
    "Micro-facts: document this header in the docs.",
)


@pytest.mark.parametrize("task", _CLEAN_TASKS)
def test_r406_clean_user_task_is_byte_identical(task):
    assert verify.strip_review_packet_context(task) == task
    assert verify.clean_task_for_coverage(task) == task


def test_r406_multiline_clean_task_untouched():
    task = ("Add the thrust vector to src/main.js.\n\n"
            "Keep the vector fallbacks in place.\n"
            "Do not touch any other files.\n")
    assert verify.strip_review_packet_context(task) == task


def test_r406_clean_task_with_micro_facts_header_untouched():
    # No telemetry anywhere: even a real Micro-facts section is left alone.
    task = (_BRIEF + "\n\nMicro-facts:\n- last_test: 1 passed\n")
    assert verify.strip_review_packet_context(task) == task
