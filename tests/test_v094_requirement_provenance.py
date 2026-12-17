"""WP06 (P1): requirement provenance, continuation and two-phase result truth.

R10 -- historical transcript text ("PRIOR CONVERSATION" resume context, the
SessionStore handoff behind the same header, and the consolidated session
handoff seed) was passed into requirement extraction as current user
instructions: a stale prior task became R1 of the new task and seeded
phantom coverage clauses and follow-ups. WP06 keeps three distinct sources:
the CURRENT task (the only mined source), the PRIOR CONTEXT (carried, never
mined -- `checkpoint.render` now marks it explicitly), and explicit
OUTSTANDING OBLIGATIONS (recorded, resolved, and surfaced).

R05 -- the two-phase completion/repair status was insufficiently grounded in
accepted effects and verified obligations. WP06 derives success from what
actually landed (accepted effects) and what was actually verified (the
tracker's accepted requirements), and distinguishes a failed NECESSARY
repair from an UNNECESSARY no-op after completion.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoint, memory
from pedacito.config import Config
from pedacito.edits import Result
from pedacito.loop import repair as loop_repair
from pedacito.loop.types import WorkspaceRevision
from pedacito.verify import (Finding, RequirementTracker,
                             requirements as req_mod)

_PRIOR_BLOB = (
    "PRIOR CONVERSATION (resume/continue; verify current source before "
    "editing):\n"
    "\n"
    "Previous task: Wire the contact form to src/form.js\n"
    "\n"
    "Previous reply:\n"
    "I wired the contact form and validated the inputs.\n"
    "\n"
    "Recent turns:\n"
    "[user] wire the form\n"
    "[assistant] done, the form posts to /contact\n"
    "\n"
    + memory.TASK_PRECEDENCE_RULE
)
_CURRENT_TASK = "Remove the stale banner from src/header.js"
_RESUMED_TASK = _PRIOR_BLOB + "\n\nNEW TASK\n" + _CURRENT_TASK


# --------------------------------------------------------------------------- #
# 1. R10 -- the provenance split: current task vs prior context
# --------------------------------------------------------------------------- #

def test_split_task_sources_separates_current_and_prior():
    current, prior = req_mod.split_task_sources(_RESUMED_TASK)
    assert current == _CURRENT_TASK
    assert "PRIOR CONVERSATION" in prior
    assert "Wire the contact form" in prior
    assert _CURRENT_TASK not in prior


def test_split_task_sources_plain_task_has_no_prior():
    task = "Add the thrust vector to src/main.js."
    current, prior = req_mod.split_task_sources(task)
    assert current == task
    assert prior == ""


def test_split_task_sources_every_marker_shape_splits_stale_context():
    for marker in ("NEW TASK", "CURRENT TASK", "TASK"):
        blob = _PRIOR_BLOB + "\n\n" + marker + "\n" + _CURRENT_TASK
        current, prior = req_mod.split_task_sources(blob)
        assert current == _CURRENT_TASK, marker
        assert "Wire the contact form" in prior, marker


def test_delimited_prior_block_is_recognized():
    blob = (req_mod.PRIOR_CONTEXT_START + "\n" + _PRIOR_BLOB
            + "\n" + req_mod.PRIOR_CONTEXT_END + "\n\nNEW TASK\n"
            + _CURRENT_TASK)
    current, prior = req_mod.split_task_sources(blob)
    assert current == _CURRENT_TASK
    assert "Wire the contact form" in prior


def test_unterminated_prior_block_is_cut_at_the_task_marker():
    # A truncation ate the end marker: the region still ends at the next
    # task marker instead of swallowing the current task.
    blob = (req_mod.PRIOR_CONTEXT_START + "\n" + _PRIOR_BLOB
            + "\n\nNEW TASK\n" + _CURRENT_TASK)
    current, prior = req_mod.split_task_sources(blob)
    assert current == _CURRENT_TASK
    assert req_mod.PRIOR_CONTEXT_START in prior
    assert req_mod.PRIOR_CONTEXT_END not in prior


def test_consolidated_session_handoff_header_is_prior_context():
    handoff = ("CONSOLIDATED SESSION HANDOFF (earlier turns compacted to "
               "save context; verify current source before editing):\n"
               "added the tagline last session\n\n"
               + memory.TASK_PRECEDENCE_RULE)
    blob = handoff + "\n\nNEW TASK\n" + _CURRENT_TASK
    current, prior = req_mod.split_task_sources(blob)
    assert current == _CURRENT_TASK
    assert "added the tagline last session" in prior
    # The clean-slate archived variant counts too.
    archived = ("CONSOLIDATED SESSION HANDOFF ARCHIVED: the workspace is a "
                "clean slate.\n\nNEW TASK\n" + _CURRENT_TASK)
    current, prior = req_mod.split_task_sources(archived)
    assert current == _CURRENT_TASK
    assert "clean slate" in prior


def test_strip_prior_context_leaves_clean_task_byte_identical():
    clean = "Add the thrust vector to src/main.js. Keep the vector fallbacks."
    assert req_mod.strip_prior_conversation_context(clean) == clean
    assert req_mod.strip_prior_conversation_context("") == ""


# --------------------------------------------------------------------------- #
# 2. R10 -- mining never reads the prior transcript
# --------------------------------------------------------------------------- #

def test_prior_conversation_is_never_mined_as_requirements():
    reqs = req_mod._requirements_from_task(_RESUMED_TASK)
    assert [r.text for r in reqs] == [
        "Remove the stale banner from src/header.js"]
    texts = " ".join(r.text for r in reqs)
    assert "contact form" not in texts
    assert "Previous task" not in texts


def test_rendered_checkpoint_plus_new_task_mines_only_current_task(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(tmp_path, "ask", "Wire the contact form to src/form.js",
                    [{"role": "user", "content": "wire the form"}],
                    "done, the form posts to /contact", cfg)
    cp = checkpoint.latest(tmp_path, "ask")
    blob = checkpoint.render(cp) + "\n\nNEW TASK\n" + _CURRENT_TASK
    reqs = req_mod._requirements_from_task(blob)
    assert [r.text for r in reqs] == [
        "Remove the stale banner from src/header.js"]


def test_clean_task_for_coverage_strips_prior_context():
    cleaned = req_mod.clean_task_for_coverage(_RESUMED_TASK)
    assert _CURRENT_TASK in cleaned
    assert "PRIOR CONVERSATION" not in cleaned
    assert "Previous task" not in cleaned
    assert "Wire the contact form" not in cleaned
    # The consolidated handoff seed is stripped the same way.
    handoff_blob = ("CONSOLIDATED SESSION HANDOFF (earlier turns compacted):\n"
                    "added the tagline last session\n\n"
                    + memory.TASK_PRECEDENCE_RULE
                    + "\n\nNEW TASK\n" + _CURRENT_TASK)
    cleaned = req_mod.clean_task_for_coverage(handoff_blob)
    assert _CURRENT_TASK in cleaned
    assert "CONSOLIDATED SESSION HANDOFF" not in cleaned


def test_clean_task_for_coverage_is_idempotent_on_clean_task():
    clean = "Add the thrust vector to src/main.js. Keep the vector fallbacks."
    assert req_mod.clean_task_for_coverage(clean) == clean


def test_tracker_keeps_prior_context_separate_from_ledger():
    tracker = RequirementTracker(_RESUMED_TASK)
    assert [r.text for r in tracker.items] == [_CURRENT_TASK]
    assert tracker.current_task == _CURRENT_TASK
    assert "Wire the contact form" in tracker.prior_context
    assert "PRIOR CONVERSATION" in tracker.prior_context
    # The prior task is background, never a requirement of this run.
    assert all("contact form" not in r.text for r in tracker.items)


# --------------------------------------------------------------------------- #
# 3. checkpoint.py -- explicit prior-context provenance + obligation carry-over
# --------------------------------------------------------------------------- #

def test_render_wraps_prior_context_in_explicit_markers(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(tmp_path, "chat", "old task", [], "old reply", cfg)
    rendered = checkpoint.render(checkpoint.latest(tmp_path, "chat"))
    # The markers match the extractor's recognition constants exactly.
    assert rendered.startswith(req_mod.PRIOR_CONTEXT_START)
    assert req_mod.PRIOR_CONTEXT_END in rendered
    body = rendered.split(req_mod.PRIOR_CONTEXT_END, 1)[0]
    assert "PRIOR CONVERSATION" in body
    assert "Previous task: old task" in body
    # The precedence rule stays LAST (D3): the current task outranks the
    # prior conversation.
    assert rendered.endswith(memory.TASK_PRECEDENCE_RULE)


def test_render_truncation_keeps_both_markers_and_the_rule(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(tmp_path, "ask", "t",
                    [{"role": "user", "content": "x" * 5000}], "y" * 5000,
                    cfg)
    rendered = checkpoint.render(checkpoint.latest(tmp_path), max_chars=300)
    assert rendered.startswith(req_mod.PRIOR_CONTEXT_START)
    assert req_mod.PRIOR_CONTEXT_END in rendered
    assert rendered.endswith(memory.TASK_PRECEDENCE_RULE)
    assert "truncated" in rendered


def test_save_records_outstanding_obligations(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(
        tmp_path, "ask", "old task", [], "partial reply", cfg,
        obligations=[{"obligation_id": "R2", "text": "Wire the contact form"},
                     "Validate the inputs"])
    cp = checkpoint.latest(tmp_path, "ask")
    rows = checkpoint.outstanding_obligations(cp)
    assert [r["text"] for r in rows] == ["Wire the contact form",
                                         "Validate the inputs"]
    assert rows[0]["obligation_id"] == "R2"
    # A record without obligations normalises to [].
    checkpoint.save(tmp_path, "chat", "clean task", [], "done", cfg)
    assert checkpoint.outstanding_obligations(
        checkpoint.latest(tmp_path, "chat")) == []


def test_render_lists_outstanding_obligations(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(tmp_path, "ask", "old task", [], "partial reply", cfg,
                    obligations=[{"text": "Wire the contact form"}])
    rendered = checkpoint.render(checkpoint.latest(tmp_path, "ask"))
    assert "Outstanding obligations from the prior session" in rendered
    assert "Wire the contact form" in rendered
    # The obligations ride INSIDE the prior-context block: they are history
    # to honour, not current instructions.
    body = rendered.split(req_mod.PRIOR_CONTEXT_END, 1)[0]
    assert "Wire the contact form" in body


def test_legacy_metadata_carries_obligations_into_store(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    checkpoint.save(tmp_path, "ask", "old task", [], "partial", cfg,
                    obligations=[{"text": "Wire the contact form"}])
    meta = checkpoint._legacy_metadata(checkpoint.latest(tmp_path, "ask"))
    assert meta["outstanding_obligations"][0]["text"] == "Wire the contact form"


# --------------------------------------------------------------------------- #
# 4. explicit outstanding obligations
# --------------------------------------------------------------------------- #

def test_outstanding_obligations_list_unverified_requirements():
    tracker = RequirementTracker("Fix retry backoff in client.py. "
                                 "Update the README troubleshooting section")
    obs = tracker.outstanding_obligations()
    assert len(obs) == 2
    assert all(o["source"] == "current_task" for o in obs)
    assert {o["requirement_id"] for o in obs} == {"R1", "R2"}
    assert all(o["resolved"] is False for o in obs)


def test_verified_requirements_leave_no_obligation():
    tracker = RequirementTracker("Fix retry backoff in client.py")
    rev = WorkspaceRevision(index_generation=1, git_head="abc123def456",
                            mutation_seq=1)
    tracker.observe_edit(file="client.py", workspace_revision=rev)
    tracker.observe_verified(
        ["client.py"], workspace_revision=rev,
        check_cmd="python -m pytest tests/test_client.py -q",
        runner_output="3 passed in 0.12s")
    assert tracker.items[0].state == req_mod.REQ_VERIFIED
    assert tracker.outstanding_obligations() == []


def test_recorded_obligations_carry_over_merge_and_resolve():
    tracker = RequirementTracker("Add the score counter")
    rows = tracker.record_outstanding_obligations([
        {"obligation_id": "PO1", "text": "Finish the docs page"},
        "Wire the contact form",
    ])
    assert len(rows) == 2
    assert rows[1]["obligation_id"] == "PO2"
    obs = tracker.outstanding_obligations()
    assert {o["obligation_id"] for o in obs} >= {"PO1", "PO2"}
    recorded = [o for o in obs if o["obligation_id"] in ("PO1", "PO2")]
    assert all(o["source"] == "prior_context" for o in recorded)
    assert tracker.resolve_outstanding_obligation("PO1") is True
    assert tracker.resolve_outstanding_obligation("missing") is False
    assert all(o["obligation_id"] != "PO1"
               for o in tracker.outstanding_obligations())
    # Re-recording an id updates the row in place (resolved included).
    tracker.record_outstanding_obligations(
        [{"obligation_id": "PO2", "text": "Wire the contact form",
          "resolved": True}])
    assert all(o["obligation_id"] != "PO2"
               for o in tracker.outstanding_obligations())


def test_tracker_roundtrip_preserves_provenance_and_obligations():
    tracker = RequirementTracker(_RESUMED_TASK)
    tracker.record_outstanding_obligations(
        [{"obligation_id": "PO1", "text": "Finish the docs page"}])
    data = tracker.to_dict()
    assert data["prior_context"]
    restored = RequirementTracker.from_dict(data)
    assert [r.text for r in restored.items] == [_CURRENT_TASK]
    assert "Wire the contact form" in restored.prior_context
    assert any(o["obligation_id"] == "PO1"
               for o in restored.outstanding_obligations())


# --------------------------------------------------------------------------- #
# 5. R05 -- two-phase result truth grounded in accepted effects + obligations
# --------------------------------------------------------------------------- #

def _verified_tracker() -> RequirementTracker:
    tracker = RequirementTracker("Fix retry backoff in client.py")
    rev = WorkspaceRevision(index_generation=1, git_head="abc123def456",
                            mutation_seq=1)
    tracker.observe_edit(file="client.py", workspace_revision=rev)
    tracker.observe_verified(
        ["client.py"], workspace_revision=rev,
        check_cmd="python -m pytest tests/test_client.py -q",
        runner_output="3 passed in 0.12s")
    return tracker


def test_truth_complete_requires_accepted_and_verified():
    tracker = _verified_tracker()
    results = [Result(True, "client.py", "applied", before="x = 1\n",
                      after="x = 2\n")]
    truth = loop_repair.two_phase_result_truth(
        tracker=tracker, results=results, tests_ok=True)
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_COMPLETE
    assert truth["ok"] is True
    assert truth["necessary"] is False
    assert truth["accepted_effects"] == ["client.py"]


def test_truth_outstanding_obligations_block_success():
    tracker = RequirementTracker("Fix retry backoff in client.py")
    truth = loop_repair.two_phase_result_truth(tracker=tracker)
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_OUTSTANDING
    assert truth["ok"] is False
    assert truth["necessary"] is True
    assert truth["outstanding_count"] == 1


def test_truth_necessary_repair_failed():
    tracker = RequirementTracker("Fix retry backoff in client.py")
    truth = loop_repair.two_phase_result_truth(
        tracker=tracker, repair_attempted=True, repair_succeeded=False)
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_REPAIR_FAILED
    assert truth["ok"] is False
    assert truth["necessary"] is True
    assert "necessary repair failed" in truth["reason"]


def test_truth_noop_after_completion_is_not_a_failure():
    tracker = _verified_tracker()
    truth = loop_repair.two_phase_result_truth(
        tracker=tracker, repair_attempted=True, repair_succeeded=False)
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_NOOP_AFTER_COMPLETION
    assert truth["ok"] is True          # the run stays complete
    assert truth["necessary"] is False  # the repair was unnecessary
    assert "unnecessary no-op after completion" in truth["reason"]


def test_truth_verification_red_is_not_success():
    tracker = _verified_tracker()
    truth = loop_repair.two_phase_result_truth(tracker=tracker,
                                               tests_ok=False)
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_VERIFICATION_FAILED
    assert truth["ok"] is False
    assert truth["verification_red"] is True


def test_truth_accepted_effects_only_from_ok_results():
    results = [Result(True, "a.py", "applied", before="x = 1\n",
                      after="x = 2\n"),
               Result(False, "b.py", "SEARCH block did not match"),
               Result(True, "a.py", "second hunk")]
    truth = loop_repair.two_phase_result_truth(results=results)
    assert truth["accepted_effects"] == ["a.py"]


def test_truth_explicit_obligations_override_tracker():
    tracker = RequirementTracker("Fix retry backoff in client.py")
    truth = loop_repair.two_phase_result_truth(tracker=tracker,
                                               obligations=[])
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_COMPLETE
    assert truth["ok"] is True


def test_truth_without_tracker_defaults_to_no_known_obligations():
    truth = loop_repair.two_phase_result_truth(tests_ok=None)
    assert truth["status"] == loop_repair.TWO_PHASE_STATUS_COMPLETE
    assert truth["ok"] is True


# --------------------------------------------------------------------------- #
# 6. R05 -- the repair path reports the grounded status
# --------------------------------------------------------------------------- #

def _fake_agent(tmp_path, tracker, *, cfg=None,
                reply_text="I cannot fix this."):
    """The scripted fake-agent harness the WP-9312 recovery tests use, plus
    the WP06 requirement tracker and an event capture."""
    emitted: list[tuple[str, dict]] = []
    agent_cfg = cfg or Config()

    class FakeAgent:
        cfg = agent_cfg
        index = types.SimpleNamespace(root=tmp_path)
        requirements = tracker

        def _emit(self, name, **kw):
            emitted.append((name, kw))

        def _task_budget_exceeded(self, _label):
            return False

        def _repair_source(self, _failures, _prev=""):
            return "FILE: client.py\n    1| x = 1"

        def _failed_block_texts(self, _reply, _failures):
            return ""

        def _role_client(self, _role):
            return object()

        def _answer_sys(self, _task):
            return "SYS"

        def _record_failed_hypothesis(self, *_a):
            pass

        def _format_hypothesis_ledger(self):
            return ""

        def _auto_rehydrate(self, _findings):
            return ""

        def _rehydration_rounds_left(self):
            return 0

        def _chat_at(self, *_a, **_k):
            return ""

        def _chat_needs(self, _fn, msgs):
            return reply_text

        def _collapse_repair_turns(self, *_a, **_k):
            pass

        def _arm_repair_test_lock(self, *_a, **_k):
            pass

    return FakeAgent(), emitted


def test_repair_giveup_reports_necessary_repair_failed(tmp_path):
    tracker = RequirementTracker("Fix retry backoff in client.py")
    agent, emitted = _fake_agent(tmp_path, tracker)
    out = loop_repair.repair_from_findings(
        agent, "Fix retry backoff in client.py", "old",
        [Finding("syntax", "error", "client.py", "ast.parse error")], [])
    assert out == ""
    status = [kw for name, kw in emitted if name == "repair_status"]
    assert len(status) == 1
    assert status[0]["status"] == loop_repair.TWO_PHASE_STATUS_REPAIR_FAILED
    assert status[0]["ok"] is False
    assert status[0]["necessary"] is True
    assert status[0]["outstanding_count"] == 1


def test_repair_giveup_reports_noop_after_completion(tmp_path):
    tracker = _verified_tracker()
    agent, emitted = _fake_agent(tmp_path, tracker)
    out = loop_repair.repair_from_findings(
        agent, "Fix retry backoff in client.py", "old",
        [Finding("syntax", "error", "client.py", "ast.parse error")], [])
    assert out == ""
    status = [kw for name, kw in emitted if name == "repair_status"]
    assert len(status) == 1
    # Nothing outstanding: the failed attempt was an unnecessary no-op and
    # the completion stands -- not a task failure.
    assert status[0]["status"] == \
        loop_repair.TWO_PHASE_STATUS_NOOP_AFTER_COMPLETION
    assert status[0]["ok"] is True
    assert status[0]["necessary"] is False


def test_repair_fail_closed_grounds_the_status_before_the_classification(
        tmp_path):
    cfg = Config()
    cfg.failure_recovery_v2 = True
    tracker = RequirementTracker("Fix retry backoff in client.py")
    agent, emitted = _fake_agent(tmp_path, tracker, cfg=cfg)
    out = loop_repair.repair_from_findings(
        agent, "Fix retry backoff in client.py", "old",
        [Finding("infra", "error", "", "pytest: command not found")], [])
    assert out == ""
    names = [name for name, _ in emitted]
    assert "repair_status" in names
    # The grounded status precedes the classification, so failure_classified
    # stays the LAST event of a fail-closed verdict (existing contract).
    assert names.index("repair_status") < names.index("failure_classified")
    assert names[-1] == "failure_classified"
    status = emitted[names.index("repair_status")][1]
    assert status["status"] == loop_repair.TWO_PHASE_STATUS_OUTSTANDING
    assert status["ok"] is False


def test_repair_success_emits_grounded_status(tmp_path):
    tracker = RequirementTracker("Fix retry backoff in client.py")
    agent, emitted = _fake_agent(
        tmp_path, tracker,
        reply_text="--- FILE: client.py\n<<<<<<< SEARCH\nx = 1\n=======\n"
                   "x = 2\n>>>>>>> REPLACE\n")
    out = loop_repair.repair_from_findings(
        agent, "Fix retry backoff in client.py", "old",
        [Finding("syntax", "error", "client.py", "ast.parse error")], [])
    assert out
    status = [kw for name, kw in emitted if name == "repair_status"]
    assert len(status) == 1
    # The repair produced a fix, but the obligation is not verified yet.
    assert status[0]["status"] == loop_repair.TWO_PHASE_STATUS_OUTSTANDING
    assert status[0]["ok"] is False


def test_two_phase_close_event_is_grounded(tmp_path, monkeypatch):
    captured: dict[str, dict] = {}

    class FakeEmitter:
        def emit(self, name, **kw):
            captured[name] = kw

    monkeypatch.setattr(loop_repair.events_mod, "get",
                        lambda root, cfg: FakeEmitter())
    cfg = Config()
    results = [Result(True, "client.py", "applied", before="x = 1\n",
                      after="x = 2\n")]

    tracker = RequirementTracker("Fix retry backoff in client.py")
    agent = types.SimpleNamespace(requirements=tracker)
    loop_repair._emit_two_phase_close(tmp_path, cfg, agent, results, True, [])
    assert captured["two_phase_status"]["status"] == \
        loop_repair.TWO_PHASE_STATUS_OUTSTANDING
    assert captured["two_phase_status"]["accepted_effects"] == ["client.py"]

    # Obligations accepted, verification red -> success needs BOTH.
    tracker2 = _verified_tracker()
    agent2 = types.SimpleNamespace(requirements=tracker2)
    captured.clear()
    loop_repair._emit_two_phase_close(tmp_path, cfg, agent2, results,
                                      False, [])
    assert captured["two_phase_status"]["status"] == \
        loop_repair.TWO_PHASE_STATUS_VERIFICATION_FAILED
    assert captured["two_phase_status"]["ok"] is False

    # Green verification over accepted obligations -> complete.
    captured.clear()
    loop_repair._emit_two_phase_close(tmp_path, cfg, agent2, results,
                                      True, [])
    assert captured["two_phase_status"]["status"] == \
        loop_repair.TWO_PHASE_STATUS_COMPLETE
    assert captured["two_phase_status"]["ok"] is True

    # An agent without a tracker never crashes the telemetry.
    captured.clear()
    loop_repair._emit_two_phase_close(
        tmp_path, cfg, types.SimpleNamespace(), results, None, None)
    assert captured["two_phase_status"]["status"] == \
        loop_repair.TWO_PHASE_STATUS_COMPLETE