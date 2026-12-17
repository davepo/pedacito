"""WP-9316 (Slice 16B): versioned criteria, checkpoint-linked branches,
attempt comparison, hunk revision, explicit retry and stale-approval/route
rejection.

The contract under test:

* criteria and plan changes are append-only, diffable versions behind the
  existing tracker/root-task/journal state contract;
* conversation branches can be linked to checkpoints, attempts are comparable,
  hunks carry append-only revisions, and an explicit model/strategy retry
  creates a new attempt without mutating history;
* stale approvals and unavailable/unauthorized routes are rejected.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign_journal as cjournal  # noqa: E402
from pedacito import checkpoints  # noqa: E402
from pedacito.campaign import WorkPackage, plan_campaign  # noqa: E402
from pedacito.session_store import RootTaskRecord, SessionStore  # noqa: E402
from pedacito.steering import ControlCommand, ControlPlane  # noqa: E402
from pedacito.verify.requirements import RequirementTracker  # noqa: E402


# --------------------------------------------------------------------------- #
# 1. versioned criteria & plan changes (diffable, same state contract)
# --------------------------------------------------------------------------- #

def test_tracker_criteria_versions_are_diffable_and_persist():
    tracker = RequirementTracker("Fix client.py and update README.md")
    assert tracker.criteria_version == 1
    assert len(tracker.list_criteria_versions()) == 1
    v2 = tracker.update_criteria(
        ["Fix client.py", "Add retry test", "update README.md"],
        note="add tests")
    assert v2["version"] == 2
    diff = tracker.diff_criteria(1, 2)
    assert diff["added"] == ["Add retry test"]
    assert diff["removed"] == []
    assert diff["changed_any"] is True
    assert "Add retry test" in diff["unified_diff"]
    # criteria update keeps unchanged requirement state
    assert len(tracker.items) == 3
    # round-trip keeps every version and diffability
    restored = RequirementTracker.from_json(tracker.to_json())
    assert restored.criteria_version == 2
    assert restored.get_criteria_version(1) == [
        "Fix client.py", "update README.md"]
    assert restored.diff_criteria(1, 2)["added"] == ["Add retry test"]


def test_root_task_holds_versioned_criteria_and_plan_behind_state_contract():
    rec = RootTaskRecord(root_task_id="rt", attempt_id=1)
    rec.record_criteria(["a", "b"], note="initial")
    rec.record_criteria(["a", "b", "c"], note="more")
    crit_diff = rec.diff_criteria_versions(1, 2)
    assert crit_diff["added"] == ["c"]
    assert rec.criteria_version == 2
    rec.record_plan_version({
        "campaign_id": "c", "goal": "g", "work_packages": []})
    rec.record_plan_version({
        "campaign_id": "c", "goal": "g2",
        "work_packages": [{"wp_id": "A"}]})
    plan_diff = rec.diff_plan_versions(1, 2)
    assert plan_diff["goal_changed"] is True
    assert plan_diff["added_wps"] == ["A"]
    loaded = RootTaskRecord.from_dict(rec.to_dict())
    assert loaded.criteria_versions( )  # callable view
    assert loaded.diff_plan_versions(1, 2)["added_wps"] == ["A"]


def test_journal_plan_and_criteria_versions_survive_reload(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    p1 = plan_campaign(
        "goal", [WorkPackage("A", target_files=["mod.py"])],
        project_root=root, is_git=False)
    journal = cjournal.CampaignJournal(root, p1.campaign_id, plan=p1)
    assert journal.plan_version == 1
    p2 = copy.deepcopy(p1)
    p2.goal = "new goal"
    p2.work_packages.append(WorkPackage("B", target_files=["mod.py"]))
    journal.update_plan(p2, note="extend plan")
    assert journal.plan_version == 2
    diff = journal.diff_plan_versions(1, 2)
    assert diff["goal_changed"] is True
    assert diff["added_wps"] == ["B"]
    journal.update_criteria(["must pass tests"], note="v1")
    journal.update_criteria(
        ["must pass tests", "cover retries"], note="v2")
    cdiff = journal.diff_criteria_versions(1, 2)
    assert cdiff["added"] == ["cover retries"]
    journal.save()

    loaded = cjournal.load_campaign_journal(root, p1.campaign_id)
    assert loaded.plan_version == 2
    assert loaded.criteria_version == 2
    assert loaded.get_criteria_version(1) == ["must pass tests"]
    assert loaded.diff_plan_versions(1, 2)["added_wps"] == ["B"]
    # revert appends a version instead of rewriting history
    loaded.revert_criteria(1)
    assert loaded.criteria_version == 3
    assert loaded.get_criteria_version(1) == ["must pass tests"]
    assert loaded.get_plan_version(1)["goal"] == "goal"


# --------------------------------------------------------------------------- #
# 2. checkpoint-linked branches, attempts, hunks, explicit retry
# --------------------------------------------------------------------------- #

def test_checkpoint_linked_branch_and_attempt_comparison(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "mod.py").write_text("x = 1\n", encoding="utf-8")
    cp = checkpoints.create_checkpoint(
        root, "base", mode="manual", session_id="s1", branch_name="main")
    with SessionStore(root) as store:
        sess = store.create_session(title="attempts")
        t1 = store.append_turn(sess.session_id, "user", "fix it", model="m1")
        store.set_turn_checkpoint(t1.turn_id, cp["id"])
        branch = store.fork_branch_from_checkpoint(
            sess.session_id, cp["id"], "attempt-1",
            model="m1", strategy="direct")
        assert branch.checkpoint_id == cp["id"]
        assert branch.model == "m1" and branch.strategy == "direct"
        assert branch.attempt_id == 2
        assert store.branch_at_checkpoint(cp["id"]).branch_name == "attempt-1"
        t2 = store.append_turn(
            sess.session_id, "assistant", "answer-1",
            branch_name="attempt-1", model="m1")
        retried = store.retry_attempt(
            sess.session_id, from_branch="attempt-1",
            model="m2", strategy="verify")
        assert retried.branch_name != "attempt-1"
        assert retried.model == "m2" and retried.strategy == "verify"
        assert retried.checkpoint_id == cp["id"]
        # old history is untouched by the retry
        old = store.get_branch(sess.session_id, "attempt-1")
        assert old.head_turn_id == t2.turn_id
        assert [t.turn_id for t in store.lineage(
            sess.session_id, branch_name="attempt-1")] == [
            t1.turn_id, t2.turn_id]
        cmp = store.compare_attempts(
            sess.session_id, "attempt-1", retried.branch_name)
        assert cmp["ok"] is True
        assert cmp["same_model"] is False
        assert cmp["same_strategy"] is False
        assert cmp["same_checkpoint"] is True
        assert "model" in cmp["differences"]
        # two-object form works too
        cmp2 = store.compare_attempts(old, retried)
        assert cmp2["attempt_a"]["branch"] == "attempt-1"

    linked = checkpoints.link_checkpoint_branch(
        root, cp["id"], session_id="s1", branch_name="attempt-1",
        turn_id=t2.turn_id)
    assert linked["branch_name"] == "attempt-1"
    listed = checkpoints.checkpoint_branches(root, session_id="s1")
    assert any(e["turn_id"] == t2.turn_id for e in listed)
    child = checkpoints.branch_from_checkpoint(
        root, cp["id"], label="branch", session_id="s1",
        branch_name="attempt-2")
    assert child["parent_id"] == cp["id"]
    cdiff = checkpoints.diff_checkpoints(root, cp["id"], child["id"])
    assert cdiff["a"] == cp["id"] and cdiff["b"] == child["id"]


def test_explicit_retry_rejects_unavailable_and_unauthorized_routes(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    with SessionStore(root) as store:
        sess = store.create_session(title="routes")
        store.append_turn(sess.session_id, "user", "start", model="m1")
        with pytest.raises(ValueError, match="unavailable"):
            store.retry_attempt(
                sess.session_id, model="m2", strategy="s",
                available_routes=["m1:direct"])
        with pytest.raises(ValueError, match="unauthorized"):
            store.retry_attempt(
                sess.session_id, model="m2", strategy="s",
                authorized_routes=["m1:direct"])
        # no branch was created by the rejected attempts
        assert [b.branch_name for b in store.list_branches(sess.session_id)] \
            == ["main"]


def test_hunk_revision_is_append_only_and_rejects_stale_base(tmp_path):
    tracker = RequirementTracker("Fix x in a.py")
    first = tracker.record_hunk("h1", file="a.py", before="x=1", after="x=2")
    assert first.ok and first["revision"] == 1
    second = tracker.revise_hunk(
        "h1", revised="x=3", base_revision=1, reason="review")
    assert second.ok and second["revision"] == 2
    stale = tracker.revise_hunk("h1", revised="x=4", base_revision=1)
    assert not stale.ok and stale["reason"] == "stale_hunk_revision"
    rows = tracker.hunk_revisions("h1")
    assert [r["after"] for r in rows] == ["x=2", "x=3"]
    assert tracker.diff_hunk_revisions("h1", 1, 2)["changed"] is True

    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x=1\n", encoding="utf-8")
    checkpoints.record_hunk(root, "h1", file="a.py", before="x=1", after="x=2")
    assert checkpoints.revise_hunk(
        root, "h1", revised="x=3", base_revision=1).ok
    assert checkpoints.revise_hunk(
        root, "h1", revised="x=4", base_revision=1)["reason"] \
        == "stale_hunk_revision"
    assert len(checkpoints.hunk_revisions(root, "h1")) == 2

    with SessionStore(root) as store:
        store.record_hunk("h1", before="a", after="b")
        store.revise_hunk("h1", revised="c", base_revision=1)
        assert store.revise_hunk(
            "h1", revised="d", base_revision=1)["reason"] \
            == "stale_hunk_revision"
        assert store.current_hunk_revision("h1") == 2


def test_control_plane_explicit_retry_preserves_history_and_compares():
    plane = ControlPlane(
        root_task_id="r", attempt_id=1, revision=3,
        available_routes=[{
            "id": "local", "model": "m1", "strategy": "direct",
            "available": True, "authorized": True}])
    r1 = plane.retry("retry-1", model="m1", strategy="direct")
    assert r1.status == "applied"
    assert r1.attempt_id == 2
    assert plane.attempt_id == 2
    history_before = copy.deepcopy(plane.attempts)
    r2 = plane.retry("retry-2", model="m1", strategy="direct")
    assert r2.status == "applied" and r2.attempt_id == 3
    # every prior attempt record is byte-for-byte unchanged
    assert plane.attempts[:len(history_before)] == history_before
    assert len(plane.command("retry-1").to_dict()["payload"]) >= 2
    cmp = plane.submit(ControlCommand(
        "compare", command_id="cmp", attempt_id=2,
        revision=3, payload={"attempts": [1, 2]}))
    assert cmp.status == "applied"
    assert any(i.get("kind") == "comparison"
               for i in plane.take_next_queued())


# --------------------------------------------------------------------------- #
# 3. stale approvals and unavailable/unauthorized routes
# --------------------------------------------------------------------------- #

def test_stale_approval_rejected_after_identity_moves():
    plane = ControlPlane(
        root_task_id="r", attempt_id=1, revision=4,
        plan_version=1, criteria_version=1)
    item = plane.request_approval({"id": "ap1", "action": "push"})
    assert item["revision"] == 4
    # moves on: stale attempt/revision
    plane.set_identity(revision=5)
    res = plane.approve("ap1", command_id="a1")
    assert res.status == "rejected"
    assert "stale approval" in res.detail
    # fresh approval at the new revision lands once
    plane.request_approval({"id": "ap2", "action": "push"})
    ok = plane.approve("ap2", command_id="a2")
    assert ok.status == "applied"
    again = plane.approve("ap2", command_id="a3")
    assert again.status == "rejected"

    rec = RootTaskRecord(root_task_id="rt", attempt_id=1,
                         workspace_revision=1)
    assert rec.request_approval({"id": "ap1"}) is True
    rec.attempt_id = 2
    assert rec.resolve_approval("ap1") is False
    assert len(rec.pending_approvals) == 1


def test_journal_rejects_approval_stale_after_plan_change(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    p1 = plan_campaign("g", [WorkPackage("A", target_files=["m.py"])],
                       project_root=root, is_git=False)
    j = cjournal.CampaignJournal(root, p1.campaign_id, plan=p1)
    j.request_approval({"id": "ap1", "action": "apply"})
    j.update_plan(p1, note="same-noop")
    assert j.resolve_approval("ap1", "approved") is False
    j.request_approval({"id": "ap2", "action": "apply"})
    assert j.resolve_approval("ap2", "approved") is True


def test_routes_rejected_for_unavailable_or_unauthorized():
    plane = ControlPlane(
        root_task_id="r", revision=1,
        unauthorized_routes=["blocked"],
        available_routes=["local"])
    unavail = plane.retry("r1", model="cloud", strategy="s")
    assert unavail.status == "rejected"
    assert "unavailable" in unavail.detail
    unauth = plane.retry("r2", model="blocked", strategy="s")
    assert unauth.status == "rejected"
    assert "unauthorized" in unauth.detail
    # no attempt history was appended by rejected retries
    assert plane.attempts == []
    assert plane.attempt_id == 1

    routes = [{"model": "m1", "strategy": "s1", "available": False},
              {"model": "m2", "strategy": "s2", "authorized": False}]
    p2 = ControlPlane(root_task_id="r", routes=routes)
    assert "unavailable" in p2.retry("a", model="m1", strategy="s1").detail
    assert "unauthorized" in p2.retry(
        "b", model="m2", strategy="s2").detail


def test_journal_route_rejection_and_retry_history(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    j = cjournal.CampaignJournal(root, "camp")
    a1 = j.record_attempt("A", model="m1", strategy="s1", outcome="old")
    with pytest.raises(cjournal.RouteRejectedError):
        j.retry_attempt("A", model="m2", strategy="s2",
                        available_routes=["m1:s1"])
    j.retry_attempt("A", model="m2", strategy="s2",
                    available_routes=["m2:s2"])
    assert len(j.attempts) == 2
    assert j.get_attempt(a1["attempt_id"])["outcome"] == "old"
    cmp = j.compare_attempts(a1, j.attempts[1])
    assert cmp["same_model"] is False
    assert cmp["same_strategy"] is False
    j.save()
    loaded = cjournal.load_campaign_journal(root, "camp")
    assert len(loaded.attempts) == 2
    assert loaded.compare_attempts(1, 2)["changed"] is True
