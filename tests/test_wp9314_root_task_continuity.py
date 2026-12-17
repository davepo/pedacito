"""WP-9314 (Slice 14A): durable root-task continuity across compaction/restart.

Covers the backward-compatible root-task round-trip, preservation of decisions,
objectives, constraints, remaining work, failing checks, ownership, pending
approvals, receipts and spend through SessionStore, CampaignJournal,
ContextManager and RequirementTracker, stale-attempt / wrong-worktree negative
controls, old records, interrupted persistence and duplicate replay.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign_journal, recovery_store  # noqa: E402
from pedacito.campaign_journal import (  # noqa: E402
    CampaignJournal,
    load_campaign_journal,
    prepare_resume,
)
from pedacito.config import Config  # noqa: E402
from pedacito.context_manager import ContextManager  # noqa: E402
from pedacito.loop.types import WorkspaceRevision  # noqa: E402
from pedacito.recovery_store import RecoveryStore  # noqa: E402
from pedacito.session_store import (  # noqa: E402
    RootTaskRecord,
    SessionStore,
    evaluate_objective_evidence,
    objective_met,
)
from pedacito.verify.requirements import RequirementTracker  # noqa: E402


def _record(tmp_path: Path) -> RootTaskRecord:
    return RootTaskRecord(
        root_task_id="task_root_9314",
        objective="Fix login retry across compaction",
        objectives=[
            {"id": "O1", "text": "retry works"},
            {"id": "O2", "text": "docs updated"},
        ],
        decisions=[
            {"id": "D1", "text": "Use Option B"},
            "Keep deterministic fallback",
        ],
        constraints=["MUST keep LFU-42 eviction", "Do not weaken tests"],
        remaining_work=[{"id": "W1", "text": "run full suite"}],
        failing_checks=[{"id": "C1", "check": "pytest tests/test_login.py"}],
        ownership={
            "owner": "agent-1",
            "worktree_path": str(tmp_path / "wt-login"),
            "worktree_branch": "feat/login",
        },
        pending_approvals=[{"id": "A1", "action": "git push"}],
        receipts=[
            {"receipt_id": "rcpt-1", "cost_usd": 0.25, "tokens_in": 100},
        ],
        spend={"cost_usd": 0.25, "tokens_in": 100},
        attempt_id=3,
        workspace_revision=WorkspaceRevision(
            index_generation=4, git_head="abc123def456", mutation_seq=7
        ),
        worktree_path=str(tmp_path / "wt-login"),
        worktree_branch="feat/login",
    )


def _messages(turns: int = 8) -> list[dict]:
    out = [
        {"role": "system", "content": "stable system prompt"},
        {"role": "user", "content": "stable map and task"},
    ]
    for i in range(turns):
        out.extend([
            {"role": "assistant",
             "content": json.dumps({"action": "read", "file": f"f{i}.py"})},
            {"role": "user", "content": f"RESULT:\n{i} " + ("padding " * 50)},
        ])
    return out


def _assert_preserved(record: RootTaskRecord) -> None:
    assert record.root_task_id == "task_root_9314"
    assert record.objective == "Fix login retry across compaction"
    assert [o["id"] for o in record.objectives] == ["O1", "O2"]
    assert record.decisions == [
        {"id": "D1", "text": "Use Option B"},
        "Keep deterministic fallback",
    ]
    assert record.constraints == [
        "MUST keep LFU-42 eviction", "Do not weaken tests",
    ]
    assert record.remaining_work == [{"id": "W1", "text": "run full suite"}]
    assert record.failing_checks == [
        {"id": "C1", "check": "pytest tests/test_login.py"},
    ]
    assert record.ownership["owner"] == "agent-1"
    assert record.ownership["worktree_branch"] == "feat/login"
    assert record.pending_approvals == [{"id": "A1", "action": "git push"}]
    assert record.receipts[0]["receipt_id"] == "rcpt-1"
    assert record.spend["cost_usd"] == 0.25
    assert record.spend["tokens_in"] == 100
    assert record.attempt_id == 3
    assert record.workspace_revision == {
        "index_generation": 4, "git_head": "abc123def456", "mutation_seq": 7,
    }
    assert record.worktree_path.endswith("wt-login")
    assert record.worktree_branch == "feat/login"


def test_session_store_root_task_round_trip_and_compaction_archive(tmp_path):
    rec = _record(tmp_path)
    with SessionStore(tmp_path) as store:
        sess = store.create_session(title="continuity")
        saved = store.save_root_task(sess.session_id, rec)
        assert saved.root_task_id == rec.root_task_id
        archive = store.archive_compaction_segment(
            sess.session_id,
            regime="eocc",
            archived_messages=[{"role": "assistant", "content": "old"}],
            handoff_brief="ROOT TASK retained",
            root_task=rec,
        )
        sid, aid = sess.session_id, archive.archive_id

    # Fresh process / reopened DB reads the same durable record.
    with SessionStore(tmp_path) as store:
        loaded = store.get_root_task(sid)
        assert loaded is not None
        _assert_preserved(loaded)
        assert store.load_root_task(sid)["decisions"][0]["text"] == "Use Option B"
        archived = store.get_compaction_archive(aid)
        assert archived is not None
        _assert_preserved(RootTaskRecord.from_dict(archived.root_task))
        restored = store.restore_root_task_from_archive(aid, session_id=sid)
        assert restored is not None and restored.root_task_id == rec.root_task_id


def test_old_records_load_cleanly_without_new_fields(tmp_path):
    # Old session metadata_json with no root_task key.
    with SessionStore(tmp_path) as store:
        sess = store.create_session(title="legacy")
        sid = sess.session_id
    with SessionStore(tmp_path) as store:
        assert store.get_root_task(sid) is None
        assert store.load_root_task(sid) == {}

    # Old campaign journal JSON (v1, no root_task) still loads.
    root = tmp_path / "proj"
    root.mkdir()
    camp_dir = root / ".pedacito" / "campaigns"
    camp_dir.mkdir(parents=True)
    (camp_dir / "legacy.json").write_text(json.dumps({
        "schema_version": 1,
        "campaign_id": "legacy",
        "status": "paused",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "plan": {},
        "wp_records": {},
        "ledger": {"tokens_in": 5, "cost_usd": 0.1},
        "takeover_wp_id": "",
    }), encoding="utf-8")
    loaded = load_campaign_journal(root, "legacy")
    assert loaded.root_task.decisions == []
    assert loaded.root_task.spend == {}
    assert loaded.ledger.tokens_in == 5

    # Old RequirementTracker record missing new/newer fields.
    old_tracker = RequirementTracker.from_dict({
        "task": "Fix login in app.py",
        "items": [{
            "text": "Fix login in app.py",
            "terms": ["login", "app.py"],
            "kind": "edit",
            "state": "VERIFIED",
        }],
    })
    assert len(old_tracker.items) == 1
    assert old_tracker.items[0].state == "VERIFIED"
    assert old_tracker.items[0].anchors == []
    assert old_tracker.root_task is None
    assert old_tracker.from_dict({"task": "fresh"}).task == "fresh"


def test_old_compaction_archive_schema_gains_additive_root_task_column(tmp_path):
    with SessionStore(tmp_path) as store:
        sess = store.create_session(title="old archive")
        archive = store.archive_compaction_segment(
            sess.session_id, handoff_brief="legacy archive")
        sid, aid = sess.session_id, archive.archive_id
    db_path = tmp_path / ".pedacito" / "sessions.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("ALTER TABLE compaction_archives DROP COLUMN root_task_json")
        conn.commit()
    finally:
        conn.close()
    with SessionStore(tmp_path) as store:
        old = store.get_compaction_archive(aid)
        assert old is not None and old.root_task == {}
        assert store.get_session(sid) is not None
        # New writes work after the additive migration.
        updated = store.archive_compaction_segment(
            sid, handoff_brief="new", root_task=_record(tmp_path))
        assert updated.root_task["root_task_id"] == "task_root_9314"


@pytest.mark.parametrize("mode", ["eocc", "sac", "fold_middle"])
def test_context_manager_compaction_and_restart_preserve_root_task(tmp_path, mode):
    rec = _record(tmp_path)
    cfg = Config()
    cfg.log_events = False
    manager = ContextManager(cfg)
    msgs = _messages(turns=6)
    prefix_before = manager.prefix_hash(msgs)
    result = manager.compact(msgs, mode=mode, root_task=rec,
                             max_chars=1600)
    assert result.compacted is True
    assert result.prefix_preserved is True
    assert manager.prefix_hash(msgs) == prefix_before
    text = "\n".join(str(m.get("content") or "") for m in msgs[2:])
    for token in (
        "Fix login retry across compaction", "Use Option B", "LFU-42",
        "run full suite", "pytest tests/test_login.py", "agent-1",
        "git push", "rcpt-1", "0.25",
    ):
        assert token in text, (mode, token)

    # Restart: serialize manager state, load it into a fresh manager and compact
    # another transcript without passing root_task explicitly.
    raw = manager.to_json()
    restarted = ContextManager.from_json(raw, cfg)
    _assert_preserved(restarted.get_root_task())
    msgs2 = _messages(turns=6)
    res2 = restarted.compact(msgs2, mode=mode, max_chars=1600)
    assert res2.compacted is True
    text2 = "\n".join(str(m.get("content") or "") for m in msgs2[2:])
    assert "Use Option B" in text2 and "rcpt-1" in text2


def test_campaign_journal_round_trip_resume_and_duplicate_replay(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    rec = _record(tmp_path)
    journal = CampaignJournal(root, "camp9314", root_task=rec)
    journal.save()
    loaded = load_campaign_journal(root, "camp9314")
    _assert_preserved(loaded.root_task)

    # Duplicate event/receipt replay is idempotent across restart.
    event = {
        "event_id": "evt-receipt-1", "kind": "spend", "receipt_id": "r-replay",
        "cost_usd": 0.5, "tokens_in": 20, "tokens_out": 5,
    }
    assert loaded.root_task.apply_event(event) is True
    assert loaded.root_task.apply_event(event) is False
    loaded.save()
    reloaded = load_campaign_journal(root, "camp9314")
    reloaded.root_task.apply_event(event)
    assert len(reloaded.root_task.receipts) == 2
    assert reloaded.root_task.spend["cost_usd"] == 0.75
    assert reloaded.root_task.spend["tokens_in"] == 120

    prepare_resume(reloaded)
    after_resume = load_campaign_journal(root, "camp9314")
    assert after_resume.root_task.decisions == rec.decisions
    assert after_resume.root_task.constraints == rec.constraints
    assert after_resume.root_task.receipts[0]["receipt_id"] == "rcpt-1"
    assert after_resume.root_task.spend["cost_usd"] == 0.75
    assert after_resume.root_task.spend["tokens_in"] == 120


def test_campaign_journal_interrupted_persistence_preserves_previous_record(
    tmp_path, monkeypatch
):
    root = tmp_path / "proj"
    root.mkdir()
    first = RootTaskRecord(root_task_id="camp-int", decisions=["old decision"])
    journal = CampaignJournal(root, "camp-int", root_task=first)
    journal.save()
    path = journal.path
    before = path.read_bytes()

    journal.root_task.record_decision("new decision")
    monkeypatch.setattr(
        campaign_journal, "_os_replace",
        lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("locked")),
    )
    with pytest.raises(PermissionError):
        journal.save()
    assert path.read_bytes() == before
    assert list(path.parent.glob("*.tmp")) == []
    assert load_campaign_journal(root, "camp-int").root_task.decisions == [
        "old decision",
    ]


def test_session_store_interrupted_root_task_write_rolls_back(tmp_path):
    with SessionStore(tmp_path) as store:
        sess = store.create_session(title="rollback")
        store.save_root_task(sess.session_id, RootTaskRecord(
            root_task_id="r", decisions=["v1"]))
        # Simulate a persistence interruption during the SQLite write.
        store._conn.execute(
            "CREATE TRIGGER fail_root_task_update BEFORE UPDATE ON sessions"
            " BEGIN SELECT RAISE(ABORT, 'simulated crash'); END")
        store._conn.commit()
        with pytest.raises(sqlite3.DatabaseError):
            store.save_root_task(sess.session_id, RootTaskRecord(
                root_task_id="r", decisions=["v2"]))
        # Old persisted record remains intact and readable after rollback.
        assert store.get_root_task(sess.session_id).decisions == ["v1"]
        store._conn.execute("DROP TRIGGER fail_root_task_update")
        store._conn.commit()
        store.update_root_task(sess.session_id, {"decisions": ["v2"]})
        decisions = store.get_root_task(sess.session_id).decisions
        assert "v1" in decisions and "v2" in decisions


def test_recovery_store_json_and_root_task_round_trip_interruption_replay(
    tmp_path, monkeypatch
):
    store = RecoveryStore(tmp_path / "rec")
    rec = _record(tmp_path)
    sha1 = store.save_root_task(rec, "slot-a")
    sha2 = store.save_root_task(rec, "slot-a")
    assert sha1 == sha2
    assert store.load_root_task("slot-a").to_dict() == rec.to_dict()
    assert store.load_root_task(sha1).receipts[0]["receipt_id"] == "rcpt-1"
    assert store.load_root_task().root_task_id == rec.root_task_id

    # Old named record without newer fields still loads.
    store.save_json_record("legacy-slot", {"root_task": {"objective": "legacy"}})
    assert store.load_root_task("legacy-slot").objective == "legacy"

    # Interrupted atomic replace leaves previous named record intact, no temp.
    store.save_json_record("slot-b", {"v": 1})
    before = store.load_json_record("slot-b")
    monkeypatch.setattr(
        recovery_store.os, "replace",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("rename failed")),
    )
    with pytest.raises(OSError):
        store.save_json_record("slot-b", {"v": 2})
    assert store.load_json_record("slot-b") == before
    assert not [p for p in (store.state_dir).iterdir() if ".tmp" in p.name]
    monkeypatch.undo()

    # Content-addressed put/get dedupes replay and verifies integrity.
    payload = {"objective": "x", "receipts": [{"id": "1"}]}
    assert store.put_json(payload) == store.put_json(payload)
    assert store.get_json(store.put_json(payload)) == payload


def test_objective_gate_rejects_stale_attempt_and_wrong_worktree(tmp_path):
    rec = _record(tmp_path)
    good_evidence = {
        "objective_id": "O1",
        "attempt_id": 3,
        "worktree_path": str(tmp_path / "wt-login"),
        "worktree_branch": "feat/login",
        "workspace_revision": rec.workspace_revision,
        "verified": True,
        "status": "passed",
    }
    stale = dict(good_evidence, attempt_id=2)
    wrong_wt = dict(good_evidence, worktree_path=str(tmp_path / "wt-other"))
    stale_rev = dict(good_evidence, workspace_revision={
        "index_generation": 4, "git_head": "abc123def456", "mutation_seq": 6,
    })
    failing = dict(good_evidence, verified=False, status="failed")

    assert rec.evidence_identity_reason(stale, objective_id="O1") == "stale_attempt"
    assert rec.evidence_identity_reason(wrong_wt, objective_id="O1") == "wrong_worktree"
    assert rec.evidence_identity_reason(stale_rev, objective_id="O1") == (
        "stale_workspace_revision")
    assert rec.evidence_identity_reason(failing, objective_id="O1") == (
        "evidence_not_passing")
    assert rec.mark_objective_met("O1", stale) is False
    assert rec.mark_objective_met("O1", wrong_wt) is False
    assert rec.mark_objective_met("O1", stale_rev) is False
    assert rec.mark_objective_met("O1", failing) is False
    assert rec.is_objective_met("O1") is False
    assert evaluate_objective_evidence(rec, "O1", stale)["met"] is False
    assert rec.mark_objective_met("O1", good_evidence) is True
    assert rec.is_objective_met("O1") is True
    assert objective_met(rec, "O1", good_evidence) is True
    assert rec.to_dict()["objective_evidence"]["O1"]["attempt_id"] == 3


def test_requirement_tracker_round_trip_and_identity_gate(tmp_path):
    rec = _record(tmp_path)
    tracker = RequirementTracker(
        "Fix login in app.py", root_task=rec)
    tracker.observe_read("app.py", 1, 2,
                         "app.py lines 1-2:\n 1 | Fix login")
    tracker.observe_edit(file="app.py", replace="Fix login",
                         workspace_revision=rec.workspace_revision)
    # Stale attempt and wrong worktree evidence cannot verify the requirement.
    assert tracker.observe_verified(
        ["app.py"], attempt_id=1,
        workspace_revision=rec.workspace_revision) == []
    assert tracker.items[0].state != "VERIFIED"
    assert tracker.items[0].blocked_reason == "stale_attempt"
    assert tracker.observe_verified(
        ["app.py"], attempt_id=3,
        worktree_path=str(tmp_path / "wt-other"),
        workspace_revision=rec.workspace_revision) == []
    assert tracker.items[0].state != "VERIFIED"
    assert tracker.items[0].blocked_reason == "wrong_worktree"

    # Matching identity evidence verifies the requirement and the objective.
    promoted = tracker.observe_verified(
        ["app.py"], attempt_id=3,
        worktree_path=str(tmp_path / "wt-login"),
        worktree_branch="feat/login",
        workspace_revision=rec.workspace_revision,
        check_cmd="python -m pytest tests/test_login.py -q",
        runner_output="2 passed in 0.1s",
        evidence_sha="deadbeef",
    )
    assert promoted and tracker.items[0].state == "VERIFIED"
    tracker.sync_root_task()
    assert tracker.root_task.failing_checks == []
    assert tracker.root_task.remaining_work == []
    assert tracker.objective_met("O1") is True
    assert tracker.root_task.decisions == rec.decisions

    # Full tracker state survives restart, including root-task record.
    restarted = RequirementTracker.from_json(tracker.to_json())
    assert restarted.items[0].state == "VERIFIED"
    assert restarted.items[0].evidence_sha == "deadbeef"
    assert restarted.attempt_id == 3
    assert restarted.root_task.decisions == rec.decisions
    assert restarted.objective_met("O1") is True


def test_duplicate_replay_of_events_is_idempotent(tmp_path):
    rec = RootTaskRecord(root_task_id="dup", attempt_id=2)
    events = [
        {"event_id": "d1", "kind": "decision", "value": "Option B"},
        {"event_id": "c1", "kind": "constraint", "value": "keep LFU-42"},
        {"event_id": "f1", "kind": "failing_check",
         "value": {"id": "chk", "check": "pytest"}},
        {"event_id": "a1", "kind": "approval", "value": {"id": "ap1"}},
        {"event_id": "r1", "kind": "spend", "receipt_id": "rc1",
         "cost_usd": 0.5, "tokens_in": 10},
    ]
    for ev in events:
        assert rec.apply_event(ev) is True
    snapshot = rec.to_dict()
    for ev in events * 3:
        assert rec.apply_event(ev) is False
    assert rec.to_dict() == snapshot
    assert len(rec.decisions) == 1
    assert len(rec.constraints) == 1
    assert len(rec.failing_checks) == 1
    assert len(rec.pending_approvals) == 1
    assert len(rec.receipts) == 1
    assert rec.spend["cost_usd"] == 0.5
    assert rec.spend["tokens_in"] == 10


def test_add_spend_receipt_id_deduplicates_replay():
    rec = RootTaskRecord(root_task_id="spend-dedupe")
    assert rec.add_spend(
        cost_usd=0.25, tokens_in=10, receipt_id="rcpt-dedupe") is True
    assert rec.add_spend(
        cost_usd=0.25, tokens_in=10, receipt_id="rcpt-dedupe") is False
    assert len(rec.receipts) == 1
    assert rec.receipts[0]["receipt_id"] == "rcpt-dedupe"
    assert rec.spend["cost_usd"] == 0.25
    assert rec.spend["tokens_in"] == 10
