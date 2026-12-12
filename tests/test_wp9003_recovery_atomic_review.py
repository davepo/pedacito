"""WP-9003: unified content-addressed recovery store, atomic edit locking,
and GUI review atomicity.

Covers the deterministic, self-contained pieces of the WP-9003 changes:

* ``recovery_store``: content-addressed blob store (SHA-256 dedup, atomic
  write-and-rename, tamper detection) and the re-entrant cross-process
  ``FileLock``;
* ``checkpoints``: content-addressed snapshots read seamlessly alongside legacy
  directory snapshots, and a loud refusal when a checkpoint entry has no
  snapshot at all (ARCH-01 -- never an empty file map that deletes the tree);
* ``checkpoint_gc``: deleted snapshots are atomically pruned from
  ``index.json`` (and their manifest removed);
* ``ratchet``: rollback verifies the snapshot's SHA-256, not just its size;
* ``external_backups``: the ``history.json`` read-modify-write is lock-guarded
  and bounded;
* ``journal`` atomic WAL: a ``pid`` is recorded and ``recover_atomic`` never
  rolls back a live concurrent writer;
* ``edits.commit_batch``: CRLF/BOM ``expected_sha256`` normalization and the
  partial-rollback WAL retention;
* ``fileio``: ``backup_copy`` fails closed when the sensitivity guard raises;
* GUI ``decide_review``: a failed writer restores the staged diffs/hunks
  (DAT-01) and a mixed external+in-root review rolls external files back
  (DAT-02).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    checkpoints,
    checkpoint_gc,
    external_backups,
    fileio,
    journal,
    ratchet,
    recovery_store,
    security,
)
from pedacito import config as config_mod  # noqa: E402
from pedacito.edits import Edit, apply_edits, apply_edits_atomic  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito import review  # noqa: E402


def _sha_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Recovery store
# ---------------------------------------------------------------------------

def test_recovery_store_put_get_verify_and_dedup(tmp_path):
    store = recovery_store.RecoveryStore(tmp_path / "store")
    sha = store.put(b"hello world\n")
    assert sha == hashlib.sha256(b"hello world\n").hexdigest()
    assert store.get(sha) == b"hello world\n"
    assert store.verify(sha)
    # content-addressed: the blob lives at objects/<sha[:2]>/<sha>
    assert store.object_path(sha).is_file()
    # dedup: putting identical bytes returns the same digest, one blob only
    assert store.put(b"hello world\n") == sha
    assert len(store.blobs()) == 1


def test_recovery_store_detects_tamper(tmp_path):
    store = recovery_store.RecoveryStore(tmp_path / "store")
    sha = store.put(b"original bytes")
    path = store.object_path(sha)
    path.write_bytes(b"corrupted bytes")
    with pytest.raises(ValueError):
        store.get(sha)
    assert store.verify(sha) is False


def test_filelock_is_reentrant(tmp_path):
    lock = recovery_store.FileLock(tmp_path / "x.lock")
    with lock:
        with lock:              # nested acquisition must not deadlock
            pass
    # A different path is a different lock.
    other = recovery_store.FileLock(tmp_path / "y.lock")
    with lock, other:
        pass


# ---------------------------------------------------------------------------
# 2. Checkpoints: content-addressed snapshots + missing-snapshot refusal
# ---------------------------------------------------------------------------

def test_checkpoint_content_addressed_snapshot_restore(tmp_path):
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    cp = checkpoints.create_checkpoint(tmp_path, "content-addressed",
                                       content_addressed=True)
    # no directory tree for a content-addressed snapshot
    assert not checkpoints.snapshot_dir(tmp_path, cp["id"]).is_dir()
    manifest = json.loads(
        checkpoints.snapshot_manifest_path(tmp_path, cp["id"]).read_text(
            encoding="utf-8"))
    assert manifest["storage"] == "content_addressed"

    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    (tmp_path / "new.txt").write_text("created\n", encoding="utf-8")
    result = checkpoints.restore_checkpoint(tmp_path, cp["id"])
    assert result["ok"] is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert not (tmp_path / "new.txt").exists()


def test_restore_refuses_a_missing_snapshot(tmp_path):
    """ARCH-01: a checkpoint entry whose snapshot is gone must refuse loudly,
    never restore an empty file map that deletes every tracked file."""
    (tmp_path / "a.txt").write_text("keep\n", encoding="utf-8")
    cp = checkpoints.create_checkpoint(tmp_path, "base", mode="manual")
    shutil.rmtree(checkpoints.snapshot_dir(tmp_path, cp["id"]),
                  ignore_errors=True)
    try:
        checkpoints.snapshot_manifest_path(tmp_path, cp["id"]).unlink()
    except OSError:
        pass
    with pytest.raises(checkpoints.CheckpointError):
        checkpoints.restore_checkpoint(tmp_path, cp["id"])
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "keep\n"


def test_gc_deletes_snapshot_and_removes_index_entry(tmp_path):
    (tmp_path / "a.txt").write_text("v1\n", encoding="utf-8")
    cp1 = checkpoints.create_checkpoint(tmp_path, "one", mode="manual",
                                        content_addressed=False)
    (tmp_path / "a.txt").write_text("v2\n", encoding="utf-8")
    cp2 = checkpoints.create_checkpoint(tmp_path, "two", mode="manual",
                                        content_addressed=False)
    # Move the head back so cp2 is a non-ancestor branch -> eligible for GC.
    checkpoints._set_head(tmp_path, cp1["id"])

    plan = {"to_delete": [
        {"kind": "snapshot", "id": cp2["id"],
         "rel": checkpoints.snapshot_dir(tmp_path, cp2["id"])
         .relative_to(tmp_path).as_posix(),
         "bytes": 6},
    ]}
    result = checkpoint_gc.apply_checkpoint_gc(tmp_path, plan)
    assert result["error"] is None
    assert [t["id"] for t in result["deleted"]] == [cp2["id"]]

    remaining = {c["id"] for c in checkpoints.list_checkpoints(tmp_path)}
    assert cp2["id"] not in remaining
    assert cp1["id"] in remaining
    assert not checkpoints.snapshot_dir(tmp_path, cp2["id"]).exists()
    assert not checkpoints.snapshot_manifest_path(tmp_path, cp2["id"]).exists()


# ---------------------------------------------------------------------------
# 3. Ratchet: SHA-256 verification on rollback
# ---------------------------------------------------------------------------

def test_ratchet_rollback_verifies_sha256_not_just_size(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    ratchet.begin(root, 1)
    snap = ratchet.step_dir(root, 1) / "a.py"
    # Same byte size, different content: a size-only check would not notice.
    snap.write_bytes(b"y = 2\n")
    report = ratchet.rollback(root, 1)
    assert report["error"] is not None
    assert "a.py" in report["skipped"]
    assert (root / "a.py").read_text(encoding="utf-8") == "x = 1\n"


# ---------------------------------------------------------------------------
# 4. external_backups: lock + bounded retention
# ---------------------------------------------------------------------------

def test_external_backups_retention_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    target = tmp_path / "host.json"
    target.write_text("orig\n", encoding="utf-8")
    monkeypatch.setattr(external_backups, "_MAX_BACKUPS_PER_PROJECT", 2)
    for _ in range(3):
        external_backups.record_external_backup(tmp_path, target)
    entries = external_backups.list_external_backups(tmp_path)
    assert len(entries) == 2


def test_external_backups_undo_still_restores(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    target = tmp_path / "cfg.json"
    target.write_text('{"a": 1}\n', encoding="utf-8")
    external_backups.record_external_backup(tmp_path, target)
    fileio.write_bytes(target, b'{"a": 2}\n')
    result = external_backups.undo_last_external_write(tmp_path)
    assert result["ok"] is True
    assert target.read_text(encoding="utf-8") == '{"a": 1}\n'


# ---------------------------------------------------------------------------
# 5. journal atomic WAL: pid + never roll back a live writer
# ---------------------------------------------------------------------------

def test_atomic_txn_records_pid_and_recover_skips_live_foreign_writer(
        tmp_path, monkeypatch):
    """ARCH-02: recover_atomic never rolls back a DIFFERENT live process's
    in-flight transaction (the pid recorded in the WAL disambiguates a live
    concurrent writer from a crash)."""
    (tmp_path / "a.txt").write_text("changed\n", encoding="utf-8")
    tx_id = "11111111111111111111111111111111"
    txn = journal.AtomicTxn(
        tx_id=tx_id, status=journal.ATOMIC_STATUS_PREPARED,
        files=(journal.AtomicFile("a.txt", _sha_text("original\n"), True),),
        pid=999999)
    journal._write_txn(tmp_path, txn)
    pre = journal._atomic_preimage_dir(tmp_path, tx_id)
    pre.mkdir(parents=True, exist_ok=True)
    (pre / "a.txt").write_bytes(b"original\n")
    monkeypatch.setattr(journal, "_pid_alive", lambda pid: pid == 999999)

    restored = journal.recover_atomic(tmp_path)
    assert restored == []                      # live foreign writer: skipped
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "changed\n"
    journal.remove_atomic(tmp_path, tx_id)     # cleanup


def test_recover_atomic_rolls_back_a_dead_writer(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("original\n", encoding="utf-8")
    journal.begin_atomic(tmp_path, {"a.txt": b"original\n"})
    (tmp_path / "a.txt").write_text("changed\n", encoding="utf-8")
    monkeypatch.setattr(journal, "_pid_alive", lambda pid: False)
    restored = journal.recover_atomic(tmp_path)
    assert "a.txt" in restored
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "original\n"


# ---------------------------------------------------------------------------
# 6. edits.commit_batch: CRLF/BOM expected_sha256 + partial-rollback WAL
# ---------------------------------------------------------------------------

def test_atomic_expected_sha256_accepts_crlf_bom_text(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\n")
    dry = apply_edits(tmp_path, [Edit("f.txt", "one", "ONE")], dry_run=True)
    assert dry and dry[0].ok
    text_sha = dry[0].sha            # LF-normalized, BOM-stripped text hash
    results = apply_edits_atomic(
        tmp_path, [Edit("f.txt", "one", "ONE")],
        expected_sha256={"f.txt": text_sha})
    assert results and results[0].ok, results
    raw = p.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")       # BOM preserved
    assert b"ONE\r\n" in raw                     # CRLF preserved


def test_atomic_partial_rollback_keeps_the_wal(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    orig_write_bytes = fileio.write_bytes

    def commit_write(path, text, style=None, **kw):
        if Path(path).name == "b.txt":
            raise OSError("disk full (commit)")
        style = style or fileio.TextStyle()
        out = text
        if style.newline != "\n":
            out = out.replace("\n", style.newline)
        data = out.encode("utf-8")
        if style.bom:
            data = b"\xef\xbb\xbf" + data
        orig_write_bytes(path, data)

    monkeypatch.setattr(fileio, "write", commit_write)
    monkeypatch.setattr(
        fileio, "write_bytes",
        lambda *a, **k: (_ for _ in ()).throw(OSError("rollback failure")))

    results = apply_edits_atomic(tmp_path, [Edit("a.txt", "a", "A"),
                                            Edit("b.txt", "b", "B")])
    assert results and not results[0].ok
    # the WAL record (recovery_failed) and its preimages are preserved
    txn_files = sorted((tmp_path / ".pedacito" / "atomic").glob("*.json"))
    assert txn_files
    rec = json.loads(txn_files[0].read_text(encoding="utf-8"))
    assert rec["status"] == "recovery_failed"


# ---------------------------------------------------------------------------
# 7. fileio: backup_copy fails closed
# ---------------------------------------------------------------------------

def test_backup_copy_fails_closed_when_guard_raises(tmp_path, monkeypatch):
    src = tmp_path / "src.txt"
    src.write_text("bytes\n", encoding="utf-8")
    dest = tmp_path / "dest.txt"

    def boom(_p):
        raise RuntimeError("guard unavailable")

    monkeypatch.setattr(security, "is_sensitive_path", boom)
    assert fileio.backup_copy(src, dest) is False
    assert not dest.exists()


# ---------------------------------------------------------------------------
# 8. GUI decide_review: DAT-01 / DAT-02
# ---------------------------------------------------------------------------

PAD = "".join(f"# pad {i}\n" for i in range(10))
SAFE_BEFORE = "a = 1\n" + PAD + "b = 2\n"
SAFE_AFTER = "a = 10\n" + PAD + "b = 20\n"


def _fd(rel, before, after):
    rows, added, removed, hunks = review.build_diff(before, after)
    return review.FileDiff(rel, rows, added, removed, review._sha(before),
                           after, "edit", hunks=hunks, before_text=before)


def test_decide_review_writer_failure_restores_diffs_and_hunks():
    st = core.State()
    m = _fd("m.py", SAFE_BEFORE, SAFE_AFTER)
    s = _fd("s.py", "y = 1\n", "y = 2\n")

    def writer():
        return False, "stale on disk"

    rv = core.Review(1, "task", [m, s], writer, partial_ok=True)
    st.review = rv

    ok, detail = st.decide_review(1, "apply", ["m.py"],
                                  accepted_hunks={"m.py": [0]})
    assert not ok and detail == "stale on disk"
    # DAT-01: unchecked files and hunk selection are restored, not destroyed.
    assert [d.rel for d in rv.diffs] == ["m.py", "s.py"]
    assert m.hunk_selection is None
    assert m.after_text == SAFE_AFTER
    assert rv.outcome == ""


def test_decide_review_mixed_rolls_back_external_on_writer_failure(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    st = core.State()
    proj = tmp_path / "proj"
    proj.mkdir()
    st.root = proj
    ext = tmp_path / "outside" / "app.json"
    ext.parent.mkdir(parents=True)
    ext.write_text('{"debug": false}\n', encoding="utf-8")

    in_root = review.FileDiff("in.py", [], 1, 0, _sha_text("a = 1\n"),
                              "a = 2\n", "m")
    external = review.FileDiff(str(ext), [], 1, 0,
                               _sha_text('{"debug": false}\n'),
                               '{"debug": true}\n', "m")

    def writer():
        return False, "stale in-root"

    rv = core.Review(1, "task", [in_root, external], writer, partial_ok=True)
    st.review = rv

    # Simulate the external write: record a preimage backup, then write.
    def fake_write_external(d):
        external_backups.record_external_backup(proj, Path(d.rel))
        fileio.write_bytes(Path(d.rel), d.after_text.encode("utf-8"))
        return True, "wrote external"

    monkeypatch.setattr(st, "_write_external_review_diff", fake_write_external)

    ok, detail = st.decide_review(1, "apply", None)
    assert not ok and detail == "stale in-root"
    # DAT-02: the external file was rolled back from its preimage.
    assert ext.read_text(encoding="utf-8") == '{"debug": false}\n'
    # DAT-01: the staged diffs are intact.
    assert [d.rel for d in rv.diffs] == ["in.py", str(ext)]
    assert rv.outcome == ""


def test_filelock_serializes_concurrent_threads_and_allows_reentry(tmp_path):
    """Tier 1 Gate regression: FileLock must hold mutual exclusion across
    threads in the same process while staying re-entrant on the owning thread."""
    import threading
    import time

    lock_path = tmp_path / "shared.lock"
    entered = threading.Event()
    second_entered = threading.Event()
    overlap = []

    def worker():
        with recovery_store.FileLock(lock_path):
            if not entered.is_set():
                overlap.append("unexpected")
            second_entered.set()

    with recovery_store.FileLock(lock_path):
        # Re-entrant acquisition on same thread must not deadlock.
        with recovery_store.FileLock(lock_path):
            t = threading.Thread(target=worker)
            t.start()
            time.sleep(0.08)
            assert not second_entered.is_set(), "second thread bypassed FileLock!"
            entered.set()
    t.join(timeout=2.0)
    assert second_entered.is_set()
    assert overlap == []
