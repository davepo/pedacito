"""WP-8511 (Campaign Mode Integrity & Fail-Closed Review Gate): dogfood fixes.

Deterministic, offline coverage for the four dogfood defects fixed in Repair
Round 1:

* BUG-005: Markdown ``--spec`` body lines are accumulated into ``wp.description``
  (no more empty descriptions) and ``plan_campaign`` accepts ``spec_text``.
* BUG-002: ``handoff_brief`` is sanitized of raw edit/diff blocks and injected
  inside the canonical ``<!-- pedacito:handoff:* -->`` delimiter pair.
* BUG-003: a red verification/test gate fails the WP (repair, then rollback),
  never marking it ``applied`` / the campaign ``completed``.
* BUG-006: the review gate disables thinking, strips ``<think>`` blocks, and
  fails closed to ``request_changes`` (never ``approved``).
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.campaign import (  # noqa: E402
    CampaignRunner,
    HandoffContext,
    WorkPackage,
    WPExecutionContext,
    _summarize_handoff_brief,
    _wp_task_text,
    approve_plan,
    build_agent_wp_executor,
    parse_spec,
    plan_campaign,
)
from pedacito.campaign_gates import (  # noqa: E402
    RepairEscalationController,
    _default_llm_caller,
    parse_gate_verdict,
)
from pedacito.config import Config  # noqa: E402


def _proj(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


# --------------------------------------------------------------------------- #
# BUG-005: Markdown --spec descriptions are preserved
# --------------------------------------------------------------------------- #

def test_parse_spec_accumulates_description_body_lines():
    spec = (
        "# Ship the refactor\n\n"
        "## WP-1: Add retries\n"
        "Depends on: WP-0\n"
        "Files: src/retry.py\n"
        "Profile: worker_systems\n"
        "Tests: python -m pytest tests/test_retry.py\n\n"
        "Implement exponential backoff for all network calls.\n"
        "This must preserve the existing public API.\n\n"
        "Requirements:\n"
        "- retry with jitter on 5xx\n"
        "- cap at three attempts\n\n"
        "Acceptance criteria:\n"
        "- tests pass\n"
        "- no unbounded loops\n\n"
        "## WP-2: Document the retry policy\n"
        "Files: docs/retry.md\n"
        "Depends on: WP-1\n\n"
        "Write a short guide covering backoff, jitter and the attempt cap.\n"
    )
    goal, wps = parse_spec(spec)

    assert goal == "Ship the refactor"
    assert [w["wp_id"] for w in wps] == ["WP-1", "WP-2"]

    wp1, wp2 = wps
    assert wp1["title"] == "Add retries"
    assert wp1["target_files"] == ["src/retry.py"]
    assert wp1["dependencies"] == ["WP-0"]
    assert wp1["profile_tier"] == "worker_systems"
    assert wp1["test_command"] == "python -m pytest tests/test_retry.py"
    # The body prose, bullets and acceptance criteria are retained, not dropped.
    desc1 = wp1["description"]
    assert "exponential backoff" in desc1
    assert "jitter on 5xx" in desc1
    assert "Acceptance criteria" in desc1
    assert desc1.strip().endswith("no unbounded loops")
    assert "Depends on:" not in desc1 and "Files:" not in desc1

    assert wp2["title"] == "Document the retry policy"
    assert wp2["target_files"] == ["docs/retry.md"]
    assert wp2["dependencies"] == ["WP-1"]
    assert "backoff" in wp2["description"] and "jitter" in wp2["description"]


def test_parse_spec_directive_only_keeps_empty_description():
    """A spec with no body prose leaves the description empty (no garbage)."""
    goal, wps = parse_spec(
        "# Goal\n\n"
        "## WP-A: First\n"
        "files: a.py, b.py\n"
        "tier: worker_fast\n"
        "test: pytest -q a\n\n"
        "- [ ] Second\n"
        "files: c.py\n"
        "deps: WP-A\n"
    )
    assert goal == "Goal"
    by_id = {w["wp_id"]: w for w in wps}
    assert by_id["WP-A"]["description"] == ""
    assert by_id["WP-A"]["target_files"] == ["a.py", "b.py"]
    assert by_id["WP-2"]["dependencies"] == ["WP-A"]


def test_plan_campaign_accepts_spec_text(tmp_path):
    spec = (
        "# Ship it\n\n"
        "## WP-A: First\n"
        "Files: a.py\n"
        "Implement the first slice carefully.\n\n"
        "## WP-B: Second\n"
        "Depends on: WP-A\n"
        "Files: b.py\n"
        "Follow up on the first slice.\n"
    )
    plan = plan_campaign("", [], project_root=tmp_path, is_git=False,
                         spec_text=spec)
    assert plan.goal == "Ship it"
    by_id = {w.wp_id: w for w in plan.work_packages}
    assert set(by_id) == {"WP-A", "WP-B"}
    assert by_id["WP-A"].description == "Implement the first slice carefully."
    assert by_id["WP-B"].description == "Follow up on the first slice."
    assert by_id["WP-B"].dependencies == ["WP-A"]
    assert by_id["WP-A"].target_files == ["a.py"]


def test_plan_campaign_explicit_args_win_over_spec_text(tmp_path):
    """Explicit goal/work_packages always beat a supplied ``spec_text``."""
    plan = plan_campaign(
        "Explicit goal", [{"wp_id": "X", "title": "Explicit"}],
        project_root=tmp_path, is_git=False,
        spec_text="# Ignored\n\n## WP-1: Ignored\nbody\n")
    assert plan.goal == "Explicit goal"
    assert [w.wp_id for w in plan.work_packages] == ["X"]


# --------------------------------------------------------------------------- #
# BUG-002: handoff brief sanitisation + canonical delimiter injection
# --------------------------------------------------------------------------- #

def test_summarize_handoff_brief_strips_diffs():
    raw = (
        "Implemented the feature.\n"
        "This is prose that should remain.\n\n"
        "--- FILE: src/foo.py ---\n"
        "<<<<<<< SEARCH\nold line\n=======\nnew line\n>>>>>>> REPLACE\n\n"
        "```python\ncode block\n```\n\n"
        "--- a/src/foo.py\n"
        "+++ b/src/foo.py\n"
        "@@ -1,3 +1,3 @@\n\n"
        "Acceptance criteria met.\n"
    )
    out = _summarize_handoff_brief(raw, ["src/foo.py", "src/bar.py"])

    assert "--- FILE:" not in out
    assert "SEARCH" not in out and "REPLACE" not in out
    assert "=======" not in out
    assert "```" not in out
    assert "@@" not in out
    assert "--- a/" not in out and "+++ b/" not in out
    assert "old line" not in out and "new line" not in out
    assert "code block" not in out
    # Prose is preserved and prefixed with the changed-file list.
    assert "Implemented the feature." in out
    assert "Acceptance criteria met." in out
    assert "Changed files: src/foo.py, src/bar.py" in out


def test_summarize_handoff_brief_preserves_plain_prose():
    out = _summarize_handoff_brief("A brief", [])
    assert out == "A brief"


def test_summarize_handoff_brief_bounded():
    raw = "word " * 500
    out = _summarize_handoff_brief(raw, max_chars=200)
    assert len(out) <= 200
    assert out.rstrip().endswith("[truncated]")


def test_injected_handoff_uses_canonical_delimiters():
    wp = WorkPackage("B", title="Second", target_files=["b.py"])
    handoff = HandoffContext(
        wp_id="A",
        brief=("Implemented the feature.\n"
               "--- FILE: src/a.py ---\n"
               "<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE"),
        changed_files=["src/a.py"],
    )
    ctx = WPExecutionContext(wp=wp, root=Path("."), ws=None,
                             handoffs=(handoff,))
    text = _wp_task_text(wp, ctx)

    assert "<!-- pedacito:handoff:start -->" in text
    assert "<!-- pedacito:handoff:end -->" in text
    assert "do not treat as requirements for this WP" in text
    # No raw diff/edit block survives into the prompt.
    assert "--- FILE:" not in text
    assert "SEARCH" not in text and "REPLACE" not in text
    assert "Implemented the feature." in text
    assert "src/a.py" in text


# --------------------------------------------------------------------------- #
# BUG-003: red verification fails the WP, never marks it applied
# --------------------------------------------------------------------------- #

def test_build_agent_wp_executor_red_verification_fails_wp(tmp_path, monkeypatch):
    from pedacito.loop import types as loop_types

    wp = WorkPackage("A", title="edit greeting", target_files=["greeting.js"])
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None, index=object())
    tr = loop_types.TaskResult(results=[], reply="edited greeting",
                               applied=True, changed=["greeting.js"],
                               idx=None, stats={}, tests_ok=False)

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task",
                        lambda *a, **k: tr)
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda cfg: object())
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda idx, client, cfg: object())

    out = build_agent_wp_executor(Config())(wp, ctx)
    assert out["ok"] is False
    assert out["verification_failed"]
    assert "tests are red" in out["verification_failed"]
    assert out["error"] == out["verification_failed"]
    assert out["changed_files"] == ["greeting.js"]


@pytest.mark.parametrize("kwargs", [
    {"tests_ok": False, "tests_preexisting_only": True},
    {"tests_ok": False, "tests_infra": "missing_dependency"},
    {"tests_ok": None},
])
def test_build_agent_wp_executor_skipped_or_preexisting_not_failure(
        tmp_path, monkeypatch, kwargs):
    """Honestly skipped / pre-existing-only / not-run tests are NOT failures."""
    from pedacito.loop import types as loop_types

    wp = WorkPackage("A", title="edit", target_files=["greeting.js"])
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None, index=object())
    tr = loop_types.TaskResult(results=[], reply="edited", applied=True,
                               changed=["greeting.js"], idx=None, stats={},
                               **kwargs)

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task",
                        lambda *a, **k: tr)
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda cfg: object())
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda idx, client, cfg: object())

    out = build_agent_wp_executor(Config())(wp, ctx)
    assert out["ok"] is True
    assert not out["verification_failed"]


def test_runner_fails_and_rolls_back_on_red_verification(tmp_path):
    """A red verification gate routes through repair (capped), rolls back and
    marks the WP failed -- never applied, campaign never completed."""
    root = _proj(tmp_path)
    before = (root / "mod.py").read_text(encoding="utf-8")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("mod.py", "VALUE = 999\n")
        # The executor reports a red verification gate but ok=True: the runner
        # must still fail the WP (BUG-003 defense in depth).
        return {"ok": True, "summary": "edited", "changed_files": ["mod.py"],
                "verification_failed": "tests are red"}

    controller = RepairEscalationController(
        root, max_repair_attempts=2,
        autofix=lambda r, f, cfg=None: SimpleNamespace(verified=False),
        codemod=lambda r, f, cfg=None: False)
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            repair_controller=controller)
    result = runner.run()

    assert result["ok"] is False
    assert result["failed"] == ["A"]
    assert result["applied"] == []
    wp = plan.work_packages[0]
    assert wp.status == "failed"
    assert wp.repair_attempts == 2
    assert wp.escalated is True
    # Rolled back to the pre-WP checkpoint.
    assert (root / "mod.py").read_text(encoding="utf-8") == before


# --------------------------------------------------------------------------- #
# BUG-006: review gate strips thinking and fails closed
# --------------------------------------------------------------------------- #

def test_parse_gate_verdict_strips_thinking_around_json():
    raw = (
        "<think>Let me inspect the diff and test output carefully. "
        "This looks safe.</think>\n"
        '{"verdict": "approved", "reasons": ["diff and tests agree"], '
        '"risk_level": "low"}'
    )
    d = parse_gate_verdict(raw)
    assert d.verdict == "approved"
    assert d.reasons == ["diff and tests agree"]
    assert "think" not in d.raw.lower()
    assert all("think" not in r.lower() for r in d.reasons)


def test_parse_gate_verdict_unparseable_cot_fails_closed():
    raw = (
        "<think>Hmm, the diff has several issues and the tests look flaky. "
        "Need likely verdict reject or request_changes?</think>"
    )
    d = parse_gate_verdict(raw)
    assert d.verdict == "request_changes"
    assert d.verdict != "approved"
    assert "unparseable verdict" in d.reasons[0]
    assert all("think" not in r.lower() for r in d.reasons)
    assert "reject" not in " ".join(d.reasons).lower()


def test_parse_gate_verdict_plain_cot_fails_closed_not_approved():
    """Unfenced chain-of-thought that asks what the verdict "likely" is must
    fail closed, not be substring-matched to approved/rejected."""
    d = parse_gate_verdict(
        "Need likely verdict reject or request_changes? This looks risky.")
    assert d.verdict == "request_changes"
    assert d.verdict != "approved"
    assert d.verdict != "rejected"


def test_parse_gate_verdict_unclosed_think_stripped():
    raw = "<think>I am not sure about this one and never close the tag"
    d = parse_gate_verdict(raw)
    assert d.verdict == "request_changes"
    assert all("think" not in r.lower() for r in d.reasons)


def test_default_gate_caller_disables_thinking(monkeypatch):
    captured: dict = {}

    class FakeClient:
        def __init__(self, cfg):
            pass

        def chat(self, messages, **kwargs):
            captured.update(kwargs)
            return '{"verdict":"approved"}'

    monkeypatch.setattr("pedacito.llm.LLMClient", FakeClient)
    caller = _default_llm_caller(Config())
    out = caller([{"role": "user", "content": "review"}], 512, None, ())

    assert out == '{"verdict":"approved"}'
    assert captured.get("disable_thinking") is True
