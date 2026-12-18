"""WP02 (P1): durable review objects and accepted-hunk serialization.

The per-session review queue keeps a versioned, data-only record of every
staged review -- identity, base hashes, hunk ids, selection state,
replacement data and lifecycle -- in the project's SessionStore. Accepted
effects are recorded at the actual successful write boundary with
deterministic ids, accept/reject/revision are effect-idempotent, and
recovery revalidates the base hashes before a review is ever re-armed.
Executable callbacks (writer/on_discard) are never serialized: a recovered
review re-arms its writer from the host, or stays undecidable.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from pedacito import checkpoints, review, session_store  # noqa: E402

PAD = "".join(f"# pad {i}\n" for i in range(10))


def _fd(rel: str, before: str, after: str, **kw) -> review.FileDiff:
    rows, added, removed, hunks = review.build_diff(before, after)
    return review.FileDiff(rel, rows, added, removed, review._sha(before),
                           after, "edit", hunks=hunks, before_text=before,
                           **kw)


def _sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_record(root: Path, session_id: str, review_id: str) -> dict:
    with session_store.SessionStore(root, read_only=True) as store:
        row = store.get_staged_review(session_id, review_id)
    assert row is not None, "no durable record"
    return row


# ---------------------------------------------------------------------------
# 1. The durable record is versioned, identity-bearing, data-only.
# ---------------------------------------------------------------------------

def test_staged_review_record_is_durable_versioned_data(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    before, after = "x = 1\ny = 2\n", "x = 10\ny = 2\n"

    q = review.ReviewQueue("ses_wp02", root=root, durable=True)
    staged = q.stage(task="fix x", diffs=[_fd("a.py", before, after)],
                     writer=lambda: (True, "ok"))
    try:
        row = _read_record(root, "ses_wp02", staged.review_id)
        rec = row["record"]
        # identity + lifecycle
        assert row["status"] == "pending"
        assert row["version"] == review.STAGED_REVIEW_VERSION == 1
        assert row["revision"] == 1
        assert rec["review_id"] == staged.review_id
        assert rec["session_id"] == "ses_wp02"
        assert rec["task"] == "fix x"
        assert rec["status"] == "pending" and rec["outcome"] == ""
        assert rec["created_at"] <= rec["expires_at"]
        assert rec["root"] == str(root.resolve())
        # base hash + replacement data
        (file,) = rec["files"]
        assert file["rel"] == "a.py"
        assert file["sha"] == review._sha(before)          # base hash
        assert file["before_text"] == before               # replacement data
        assert file["after_text"] == after
        assert file["hunk_selection"] is None              # selection state
        assert rec["accepted_hunks"] == {}
        assert file["hunk_ids"] and all(
            len(h) == 32 for h in file["hunk_ids"])
        # data only: valid JSON, no executable anywhere
        blob = json.dumps(rec)
        assert "writer" not in blob and "on_discard" not in blob
        assert "done" not in blob
    finally:
        q.close()


def test_hunk_ids_are_stable_content_derived_and_scoped(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    before = "a = 1\n" + PAD + "b = 2\n"
    after = "a = 10\n" + PAD + "b = 20\n"
    fd1 = _fd("f.py", before, after)
    fd2 = _fd("f.py", before, after)
    fd3 = _fd("f.py", before, "a = 10\n" + PAD + "b = 21\n")
    fd4 = _fd("g.py", before, after)
    ids1 = [review.hunk_id("f.py", h, before, after) for h in fd1.hunks]
    ids2 = [review.hunk_id("f.py", h, before, after) for h in fd2.hunks]
    ids3 = [review.hunk_id("f.py", h, before,
                           "a = 10\n" + PAD + "b = 21\n") for h in fd3.hunks]
    ids4 = [review.hunk_id("g.py", h, before, after) for h in fd4.hunks]
    assert ids1 == ids2                       # deterministic for one diff
    assert ids1 != ids3                       # a different change differs
    assert ids1 != ids4                       # scoped to the file
    assert len(ids1) == 2                     # two change groups, two ids

    # A recovered record re-derives the same hunk ids from its own data.
    q = review.ReviewQueue("ses_h", root=root, durable=True)
    staged = q.stage(task="t", diffs=[_fd("f.py", before, after)],
                     writer=lambda: (True, "ok"))
    try:
        row = _read_record(root, "ses_h", staged.review_id)
        rebuilt = review.staged_review_from_record(row["record"])
        fd = rebuilt.diffs[0]
        again = [review.hunk_id(fd.rel, h, fd.before_text, fd.after_text)
                 for h in fd.hunks]
        assert again == row["record"]["files"][0]["hunk_ids"]
    finally:
        q.close()


# ---------------------------------------------------------------------------
# 2. Recovery: re-attach with a host writer, revalidate, never replay.
# ---------------------------------------------------------------------------

def test_recovery_reattaches_pending_review_with_host_writer(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    before, after = "x = 1\n", "x = 2\n"

    q = review.ReviewQueue("ses_rec", root=root, durable=True)
    staged = q.stage(task="t", diffs=[_fd("a.py", before, after)],
                     writer=lambda: (True, "fake"))
    rid = staged.review_id
    q.close()

    # A restart: a fresh queue re-arms the writer from the record's data.
    q2 = review.ReviewQueue("ses_rec", root=root, durable=True)

    def factory(record):
        diffs = [_fd(f["rel"], f["before_text"], f["after_text"])
                 for f in record["files"]]

        def writer():
            return review.write_files(root, diffs, None)
        return writer

    got = q2.recover_staged_reviews(writer_factory=factory)
    try:
        assert [r.review_id for r in got] == [rid]
        ok, detail = q2.decide(rid, "apply")
        assert ok, detail
        assert (root / "a.py").read_text(encoding="utf-8") == after
        effects = checkpoints.list_accepted_effects(root, acceptance_id=rid)
        assert len(effects) == 1
        assert effects[0]["acceptance_type"] == "review"
        row = _read_record(root, "ses_rec", rid)
        assert row["status"] == "applied"
        # The applied record is terminal: recovery never re-arms it.
        assert q2.recover_staged_reviews(writer_factory=factory) == []
    finally:
        q2.close()


def test_recovered_review_without_writer_is_not_decidable(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_nw", root=root, durable=True)
    staged = q.stage(task="t", diffs=[_fd("a.py", "x = 1\n", "x = 2\n")],
                     writer=lambda: (True, "fake"))
    rid = staged.review_id
    q.close()

    q2 = review.ReviewQueue("ses_nw", root=root, durable=True)
    try:
        got = q2.recover_staged_reviews()          # no factory: no writer
        assert [r.review_id for r in got] == [rid]
        ok, detail = q2.decide(rid, "apply")
        assert not ok and "without a writer" in detail
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert checkpoints.list_accepted_effects(root, acceptance_id=rid) == []
        assert _read_record(root, "ses_nw", rid)["status"] == "pending"
    finally:
        q2.close()


def test_recovery_revalidates_base_hashes_and_marks_stale(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("z = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_st", root=root, durable=True)
    staged = q.stage(task="t", diffs=[_fd("a.py", "z = 1\n", "z = 2\n")],
                     writer=lambda: (True, "fake"))
    rid = staged.review_id
    (root / "a.py").write_text("z = 100\n", encoding="utf-8")   # external edit
    q.close()

    q2 = review.ReviewQueue("ses_st", root=root, durable=True)
    try:
        assert q2.recover_staged_reviews() == []    # stale: not re-attached
        assert q2.list_pending() == []
        row = _read_record(root, "ses_st", rid)
        assert row["status"] == "stale"
        assert "changed on disk" in row["record"]["detail"]
        assert (root / "a.py").read_text(encoding="utf-8") == "z = 100\n"
    finally:
        q2.close()


def test_record_staged_for_another_root_is_never_reattached(tmp_path):
    root = tmp_path / "proj"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_xr", root=root, durable=True)
    staged = q.stage(task="t", diffs=[_fd("a.py", "x = 1\n", "x = 2\n")],
                     writer=lambda: (True, "fake"))
    rid = staged.review_id
    q.close()

    # A second record naming a DIFFERENT project root (e.g. a record copied
    # out of another checkout into this store): recovery must skip it.
    with session_store.SessionStore(root) as store:
        row = store.get_staged_review("ses_xr", rid)
        foreign = json.loads(json.dumps(row["record"]))
        foreign["review_id"] = "rev_xr_2"
        foreign["root"] = str(other.resolve())
        out = store.stage_staged_review("ses_xr", "rev_xr_2", foreign)
        assert out["ok"] and out["status"] == "recorded"

    q2 = review.ReviewQueue("ses_xr", root=root, durable=True)
    try:
        got = q2.recover_staged_reviews()
        assert [r.review_id for r in got] == [rid]   # foreign root skipped
        assert q2.get("rev_xr_2") is None
        assert q2.list_pending()[0]["review_id"] == rid
    finally:
        q2.close()


# ---------------------------------------------------------------------------
# 3. Effects at the actual successful write boundary, recorded once.
# ---------------------------------------------------------------------------

def test_accept_records_effects_once_at_write_boundary(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    original = b"x = 1\ny = 2\n"
    (root / "a.py").write_bytes(original)
    before = "x = 1\ny = 2\n"
    after = "x = 10\ny = 2\n"

    q = review.ReviewQueue("ses_ef", root=root, durable=True)
    diffs = [_fd("a.py", before, after)]
    staged = q.stage(task="t", diffs=diffs,
                     writer=lambda: review.write_files(root, diffs, None))
    rid = staged.review_id
    try:
        ok, detail = q.decide(rid, "apply")
        assert ok, detail
        assert (root / "a.py").read_bytes() == after.encode("utf-8")
        effects = checkpoints.list_accepted_effects(root, acceptance_id=rid)
        assert len(effects) == 1
        eff = effects[0]
        assert eff["path"] == "a.py" and eff["operation"] == "modify"
        assert eff["acceptance_type"] == "review"
        assert eff["before_sha"] == _sha_bytes(original)
        assert eff["after_sha"] == _sha_bytes(after.encode("utf-8"))
        assert eff["effect_id"] == review.review_effect_id(rid, "a.py")
        assert eff["metadata"]["review_id"] == rid
        assert eff["metadata"]["session_id"] == "ses_ef"
        assert eff["metadata"]["edited"] is False

        row = _read_record(root, "ses_ef", rid)
        assert row["status"] == "applied"
        slot = row["record"]["effect"]
        assert slot["count"] == 1
        assert slot["effect_ids"] == [eff["effect_id"]]

        # Replay: refused as already applied, and nothing happens again.
        ok2, detail2 = q.decide(rid, "apply")
        assert not ok2 and "already applied" in detail2
        assert (root / "a.py").read_bytes() == after.encode("utf-8")
        assert len(checkpoints.list_accepted_effects(
            root, acceptance_id=rid)) == 1
        row2 = _read_record(root, "ses_ef", rid)
        assert row2["status"] == "applied"
        assert row2["revision"] == row["revision"]
    finally:
        q.close()


def test_failed_writer_records_no_effect_and_stays_retryable(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    state = {"fail": True}

    def writer():
        if state["fail"]:
            return False, "refused by policy"
        return review.write_files(root, [d for d in staged.diffs], None)

    q = review.ReviewQueue("ses_fw", root=root, durable=True)
    diffs = [_fd("a.py", "x = 1\n", "x = 2\n")]
    staged = q.stage(task="t", diffs=diffs, writer=writer)
    rid = staged.review_id
    try:
        ok, detail = q.decide(rid, "apply")
        assert not ok and "refused" in detail
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        # No effect at a boundary that never succeeded; record stays pending.
        assert checkpoints.list_accepted_effects(root, acceptance_id=rid) == []
        assert _read_record(root, "ses_fw", rid)["status"] == "pending"

        state["fail"] = False
        ok, detail = q.decide(rid, "apply")
        assert ok, detail
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 2\n"
        effects = checkpoints.list_accepted_effects(root, acceptance_id=rid)
        assert len(effects) == 1
        assert _read_record(root, "ses_fw", rid)["status"] == "applied"
    finally:
        q.close()


def test_partial_hunk_accept_serializes_selection_and_replacement(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    before = "a = 1\n" + PAD + "b = 2\n"
    after = "a = 10\n" + PAD + "b = 20\n"
    (root / "f.py").write_text(before, encoding="utf-8")

    q = review.ReviewQueue("ses_hk", root=root, durable=True)
    diffs = [_fd("f.py", before, after)]
    staged = q.stage(task="t", diffs=diffs,
                     writer=lambda: review.write_files(root, diffs, None))
    rid = staged.review_id
    try:
        ok, detail = q.decide(rid, "apply", accepted_hunks={"f.py": [0]})
        assert ok, detail
        text = (root / "f.py").read_text(encoding="utf-8")
        assert "a = 10" in text and "b = 2" in text and "b = 20" not in text
        row = _read_record(root, "ses_hk", rid)
        (file,) = row["record"]["files"]
        # accepted-hunk serialization: selection state + replacement data
        assert file["hunk_selection"] == [0]
        assert file["after_text"] == text
        assert row["record"]["accepted_hunks"] == {"f.py": [0]}
        eff = checkpoints.list_accepted_effects(root, acceptance_id=rid)
        assert len(eff) == 1
        assert eff[0]["metadata"]["accepted_hunks"] == [0]
    finally:
        q.close()


def test_hand_edit_serializes_replacement_data(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_he", root=root, durable=True)
    diffs = [_fd("a.py", "x = 1\n", "x = 2\n")]
    staged = q.stage(task="t", diffs=diffs,
                     writer=lambda: review.write_files(root, diffs, None))
    rid = staged.review_id
    staged.edits["a.py"] = "x = 99  # hand\n"
    try:
        ok, detail = q.decide(rid, "apply")
        assert ok, detail
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 99  # hand\n"
        row = _read_record(root, "ses_he", rid)
        (file,) = row["record"]["files"]
        assert file["edited"] is True
        assert file["hand_edit"] == "x = 99  # hand\n"
        assert file["after_text"] == "x = 99  # hand\n"
        eff = checkpoints.list_accepted_effects(root, acceptance_id=rid)
        assert eff[0]["metadata"]["edited"] is True
    finally:
        q.close()


def test_crash_between_write_and_record_is_reconciled_once(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "b.py").write_text("y = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_cr", root=root, durable=True)
    staged = q.stage(task="t", diffs=[_fd("b.py", "y = 1\n", "y = 99\n")],
                     writer=lambda: (True, "fake"))
    rid = staged.review_id
    # The process died after the writer landed the bytes but before the
    # lifecycle/effect update was recorded.
    (root / "b.py").write_text("y = 99\n", encoding="utf-8")
    q.close()

    q2 = review.ReviewQueue("ses_cr", root=root, durable=True)
    try:
        assert q2.recover_staged_reviews() == []     # terminal after reconcile
        row = _read_record(root, "ses_cr", rid)
        assert row["status"] == "applied"
        assert "Reconciled on recovery" in row["record"]["detail"]
        effects = checkpoints.list_accepted_effects(root, acceptance_id=rid)
        assert len(effects) == 1
        assert effects[0]["before_sha"] == review._sha("y = 1\n")
        assert effects[0]["after_sha"] == _sha_bytes(b"y = 99\n")
        # Repeating recovery is idempotent: still one receipt, still terminal.
        assert q2.recover_staged_reviews() == []
        assert len(checkpoints.list_accepted_effects(
            root, acceptance_id=rid)) == 1
        assert _read_record(root, "ses_cr", rid)["status"] == "applied"
    finally:
        q2.close()


def test_reject_is_idempotent_and_writes_nothing(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_rj", root=root, durable=True)
    staged = q.stage(task="t", diffs=[_fd("a.py", "x = 1\n", "x = 2\n")],
                     writer=lambda: (True, "fake"))
    rid = staged.review_id
    try:
        ok, detail = q.decide(rid, "reject")
        assert ok and "No files were changed" in detail
        row1 = _read_record(root, "ses_rj", rid)
        assert row1["status"] == "cancelled"
        # Replay: refused again, still one lifecycle state, nothing written.
        ok2, detail2 = q.decide(rid, "reject")
        assert not ok2 and "already cancelled" in detail2
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert checkpoints.list_accepted_effects(root, acceptance_id=rid) == []
        row2 = _read_record(root, "ses_rj", rid)
        assert row2["status"] == "cancelled"
        assert row2["decided_at"] == row1["decided_at"]
    finally:
        q.close()


# ---------------------------------------------------------------------------
# 4. Revision: idempotent, history-preserving, never after a decision.
# ---------------------------------------------------------------------------

def test_revision_is_idempotent_and_preserves_history(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_rv", root=root, durable=True)
    staged = q.stage(task="t1", diffs=[_fd("a.py", "x = 1\n", "x = 2\n")],
                     writer=lambda: (True, "fake"))
    rid = staged.review_id
    try:
        proposal = [_fd("a.py", "x = 1\n", "x = 42\n")]
        ok, detail = q.revise(rid, task="t2", diffs=proposal)
        assert ok and detail == "revised"
        # Replaying the same revision adds nothing (TTL refresh is not a
        # content change).
        ok, detail = q.revise(rid, task="t2", diffs=proposal)
        assert ok and detail == "revision unchanged"
        ok, detail = q.revise(rid, task="t3",
                              diffs=[_fd("a.py", "x = 1\n", "x = 7\n")])
        assert ok and detail == "revised"

        with session_store.SessionStore(root, read_only=True) as store:
            rows = store.list_staged_reviews("ses_rv",
                                             include_superseded=True)
        # History preserved: old revisions stay, superseded, never mutated.
        assert [(r["revision"], r["status"]) for r in rows] == [
            (1, "superseded"), (2, "superseded"), (3, "pending")]
        assert [r["record"]["task"] for r in rows] == ["t1", "t2", "t3"]
        assert rows[0]["record"]["files"][0]["after_text"] == "x = 2\n"

        # A decided review is never revised.
        ok, detail = q.decide(rid, "reject")
        assert ok
        ok, detail = q.revise(rid, task="t4", diffs=proposal)
        assert not ok and "already cancelled" in detail
        with session_store.SessionStore(root, read_only=True) as store:
            rows = store.list_staged_reviews("ses_rv",
                                             include_superseded=True)
        assert len(rows) == 3          # no revision 4 was created
        assert rows[-1]["status"] == "cancelled"
    finally:
        q.close()


# ---------------------------------------------------------------------------
# 5. The store's lifecycle guards (direct API).
# ---------------------------------------------------------------------------

def test_store_lifecycle_guards(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    rec = {"version": 1, "review_id": "rev_g_1", "session_id": "ses_g",
           "task": "t", "files": []}
    with session_store.SessionStore(root) as store:
        out = store.stage_staged_review("ses_g", "rev_g_1", rec)
        assert out["ok"] and out["status"] == "recorded"
        out = store.stage_staged_review("ses_g", "rev_g_1", rec)
        assert out["ok"] and out["status"] == "unchanged"
        other = dict(rec, task="different")
        out = store.stage_staged_review("ses_g", "rev_g_1", other)
        assert not out["ok"] and out["reason"] == "review_already_staged"

        # While pending: an explicit stale/unknown base revision is refused.
        out = store.revise_staged_review(
            "ses_g", "rev_g_1", dict(rec, task="stale-base"),
            base_revision=99)
        assert not out["ok"] and out["reason"] == "unknown_review_revision"
        out = store.revise_staged_review(
            "ses_g", "rev_g_1", dict(rec, task="stale-base"),
            base_revision=0)
        assert not out["ok"] and out["reason"] == "stale_review_revision"
        # The current base revises cleanly ... and the same content again is
        # idempotent (no duplicate revision).
        out = store.revise_staged_review(
            "ses_g", "rev_g_1", dict(rec, task="revised"), base_revision=1)
        assert out["ok"] and out["status"] == "revised"
        out = store.revise_staged_review(
            "ses_g", "rev_g_1", dict(rec, task="revised"))
        assert out["ok"] and out["status"] == "unchanged"
        rows = store.list_staged_reviews("ses_g")
        assert [(r["revision"], r["status"]) for r in rows] == [
            (2, "pending")]

        bad = dict(rec, version=99)
        out = store.stage_staged_review("ses_g", "rev_g_2", bad)
        assert not out["ok"] and out["reason"] == "unsupported_record_version"
        mismatch = {"version": 1, "review_id": "elsewhere",
                    "session_id": "ses_g"}
        out = store.stage_staged_review("ses_g", "rev_g_3", mismatch)
        assert not out["ok"] and out["reason"] == "review_identity_mismatch"

        out = store.decide_staged_review("ses_g", "rev_g_1", "bogus")
        assert not out["ok"] and out["reason"] == "unknown_staged_review_status"
        out = store.decide_staged_review("ses_g", "rev_g_1", "applied",
                                         detail="done")
        assert out["ok"] and out["status"] == "decided"
        out = store.decide_staged_review("ses_g", "rev_g_1", "applied")
        assert out["ok"] and out["status"] == "unchanged"
        out = store.decide_staged_review("ses_g", "rev_g_1", "cancelled")
        assert not out["ok"] and out["reason"] == "review_already_decided"
        out = store.revise_staged_review(
            "ses_g", "rev_g_1", dict(rec, task="late"))
        assert not out["ok"] and out["reason"] == "review_already_decided"
        out = store.revise_staged_review(
            "ses_g", "rev_missing", rec)
        assert not out["ok"] and out["reason"] == "review_identity_mismatch"
        out = store.revise_staged_review(
            "ses_g", "rev_never", dict(rec, review_id="rev_never"))
        assert not out["ok"] and out["reason"] == "unknown_review"

        # List filters: pending only, superseded excluded by default.
        pending = store.list_staged_reviews("ses_g", status="pending")
        assert pending == []
        everything = store.list_staged_reviews("ses_g",
                                               include_superseded=True)
        assert [(r["revision"], r["status"]) for r in everything] == [
            (1, "superseded"), (2, "applied")]


def test_revise_refused_by_durable_history_leaves_memory_untouched(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_rr", root=root, durable=True)
    staged = q.stage(task="t1", diffs=[_fd("a.py", "x = 1\n", "x = 2\n")],
                     writer=lambda: (True, "fake"))
    rid = staged.review_id
    try:
        # Another process decided the record while this queue was idle.
        with session_store.SessionStore(root) as store:
            out = store.decide_staged_review("ses_rr", rid, "cancelled",
                                             detail="gone")
        assert out["ok"]
        ok, detail = q.revise(rid, task="t2",
                              diffs=[_fd("a.py", "x = 1\n", "x = 42\n")])
        assert not ok and "revision refused" in detail
        # The in-memory proposal was restored exactly, still pending.
        assert staged.task == "t1"
        assert staged.diffs[0].after_text == "x = 2\n"
        assert staged.revision == 1
        assert not staged.outcome
        # The durable history decided elsewhere is never overwritten.
        row = _read_record(root, "ses_rr", rid)
        assert row["status"] == "cancelled"
        assert row["record"]["detail"] == "gone"
    finally:
        q.close()


def test_expire_and_cancel_follow_the_durable_lifecycle(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    q = review.ReviewQueue("ses_lc", root=root, durable=True)
    r1 = q.stage(task="a", diffs=[_fd("a.py", "x = 1\n", "x = 2\n")],
                 writer=lambda: (True, "ok"), ttl_s=1)
    r2 = q.stage(task="b", diffs=[_fd("b.py", "y = 1\n", "y = 2\n")],
                 writer=lambda: (True, "ok"))
    try:
        assert q.expire_stale(now=r1.created_at + 2) == 1
        assert _read_record(root, "ses_lc", r1.review_id)["status"] == "expired"
        assert q.cancel_all("session gone") == 1
        assert _read_record(root, "ses_lc", r2.review_id)["status"] == "cancelled"
        assert _read_record(root, "ses_lc", r2.review_id)["record"]["detail"] \
            == "session gone"
        # Terminal records are never re-armed by recovery.
        assert q.recover_staged_reviews() == []
    finally:
        q.close()


# ---------------------------------------------------------------------------
# 6. Durability is opt-in: the default queue behaves exactly as before.
# ---------------------------------------------------------------------------

def test_default_queue_stays_in_memory(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_mem")
    try:
        assert q.durable is False
        diffs = [_fd("a.py", "x = 1\n", "x = 2\n")]
        staged = q.stage(task="t", diffs=diffs,
                         writer=lambda: review.write_files(root, diffs, None))
        ok, detail = q.decide(staged.review_id, "apply")
        assert ok, detail
        assert (root / "a.py").read_text(encoding="utf-8") == "x = 2\n"
        # Nothing durable was created: no sessions.db, no recovery records.
        assert not (root / ".pedacito" / "sessions.db").exists()
        assert checkpoints.list_accepted_effects(root) == []
        assert q.recover_staged_reviews() == []
    finally:
        q.close()


def test_durable_queue_without_root_degrades_to_memory(tmp_path):
    # A durable queue with no project root (and no current session) logs once
    # and keeps working in memory -- durability never breaks the review flow.
    q = review.ReviewQueue("ses_orphan", durable=True)
    try:
        diffs = [_fd("a.py", "x = 1\n", "x = 2\n")]
        staged = q.stage(task="t", diffs=diffs,
                         writer=lambda: (True, "ok"))
        ok, detail = q.decide(staged.review_id, "apply")
        assert ok and detail == "ok"
        assert q.recover_staged_reviews() == []
    finally:
        q.close()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))

# ---------------------------------------------------------------------------
# 7. WP-E: durable pending reviews are canonical pending review state.
# ---------------------------------------------------------------------------

def test_unrecovered_durable_pending_review_is_derived_and_not_duplicated(tmp_path):
    from pedacito import control_ui
    from pedacito.steering import ControlPlane

    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    before, after = "x = 1\n", "x = 2\n"

    q = review.ReviewQueue("ses_durable_pending", root=root, durable=True)
    staged = q.stage(task="fix x", diffs=[_fd("a.py", before, after)],
                     writer=lambda: (True, "ok"))
    rid = staged.review_id
    q.close()

    # A fresh queue has no in-memory proposal: only the durable record exists.
    q2 = review.ReviewQueue("ses_durable_pending", root=root, durable=True)
    try:
        assert q2.pending_reviews() == []
        state = control_ui.snapshot(
            ControlPlane(root_task_id="root"),
            review_queue=q2, root=root)
        assert state["pending_review_count"] == 1
        assert state["pending_review_ids"] == [rid]
        assert state["pending_reviews"][0]["review_id"] == rid
        assert state["pending_approvals"]
        assert state["staged_diff"]["reviews"][0]["review_id"] == rid
        assert state["staged_diff"]["hunks"]
        assert state["revision_targets"][0]["review_id"] == rid

        # Recovery re-attaches the same identity without doubling pending state.
        got = q2.recover_staged_reviews(
            writer_factory=lambda rec: (
                lambda: review.write_files(
                    root,
                    [f for f in review.staged_review_from_record(rec).diffs],
                    None)))
        assert [r.review_id for r in got] == [rid]
        state2 = control_ui.snapshot(
            ControlPlane(root_task_id="root"),
            review_queue=q2, root=root)
        assert state2["pending_review_count"] == 1
        assert state2["pending_review_ids"] == [rid]
    finally:
        q2.close()


def test_durable_pending_review_record_is_root_scoped_in_pending_state(tmp_path):
    from pedacito import control_ui
    from pedacito.steering import ControlPlane

    root = tmp_path / "proj"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    q = review.ReviewQueue("ses_root_pending", root=root, durable=True)
    staged = q.stage(task="t", diffs=[_fd("a.py", "x = 1\n", "x = 2\n")],
                     writer=lambda: (True, "ok"))
    rid = staged.review_id
    q.close()

    with session_store.SessionStore(root) as store:
        row = store.get_staged_review("ses_root_pending", rid)
        foreign = json.loads(json.dumps(row["record"]))
        foreign["review_id"] = "rev_foreign_2"
        foreign["root"] = str(other.resolve())
        out = store.stage_staged_review(
            "ses_root_pending", "rev_foreign_2", foreign)
        assert out["ok"] and out["status"] == "recorded"

    q2 = review.ReviewQueue("ses_root_pending", root=root, durable=True)
    try:
        state = control_ui.snapshot(
            ControlPlane(root_task_id="root"), review_queue=q2, root=root)
        assert state["pending_review_ids"] == [rid]
        assert "rev_foreign_2" not in state["pending_review_ids"]
    finally:
        q2.close()
    # Another project's durable store has none of this root's pending review.
    q_other = review.ReviewQueue("ses_root_pending", root=other, durable=True)
    try:
        state_other = control_ui.snapshot(
            ControlPlane(root_task_id="root"),
            review_queue=q_other, root=other)
        assert state_other["pending_review_ids"] == []
    finally:
        q_other.close()
