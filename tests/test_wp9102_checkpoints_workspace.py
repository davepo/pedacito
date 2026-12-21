"""WP-9102 Task 2C: content-addressed checkpoints by default, restore/GC
correctness, and workspace rewrite/lock hygiene.

Covers the observable behaviors the task requires:

* ``create_checkpoint`` defaults to ``content_addressed=True``, and
  ``verify_recovery_snapshot`` verifies both storage formats;
* content-addressed checkpoints are garbage-collected cleanly (manifest +
  index entry removed) alongside legacy directory snapshots;
* ``restore_checkpoint`` skips copying already-identical files so a
  single-file restore never rewrites unchanged files' mtimes (W090);
* ``list_checkpoints`` is O(C): memoized depth and indexed children;
* ``iter_workspace_files`` respects ``.gitignore`` / ``.pedacitoignore``;
* omitted pre-existing large/binary/live-DB files are never misclassified as
  newly created and survive Undo (G4 / W062);
* a disk-full / OSError during checkpoint creation fails cleanly without
  corrupting existing snapshots (W059);
* ``workspace.atomic_update_text`` no-op skip leaves the file and mtime
  untouched and creates no ``.lock``;
* ``workspace.prune`` bounds the ``log.txt`` tail read.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, checkpoint_gc, recovery_store, workspace  # noqa: E402


def _w(root: Path, rel: str, text: str = "x = 1\n") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# W090: unchanged files keep their mtime on restore
# ---------------------------------------------------------------------------

def test_full_restore_preserves_unchanged_file_mtimes(tmp_path):
    _w(tmp_path, "a.txt", "one\n")
    b = _w(tmp_path, "b.txt", "two\n")
    cp = checkpoints.create_checkpoint(tmp_path, "base")

    # Only a.txt changes; force a distinctive, old mtime onto b.txt.
    _w(tmp_path, "a.txt", "changed\n")
    os.utime(b, (1_000_000, 1_000_000))
    b_mtime = b.stat().st_mtime

    res = checkpoints.restore_checkpoint(tmp_path, cp["id"])
    assert res["ok"] is True
    assert "b.txt" in res["identical"]
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "one\n"
    # b.txt was identical, so it must not have been rewritten.
    assert b.stat().st_mtime == b_mtime


def test_single_file_restore_does_not_touch_other_files(tmp_path):
    _w(tmp_path, "a.txt", "one\n")
    b = _w(tmp_path, "b.txt", "two\n")
    cp = checkpoints.create_checkpoint(tmp_path, "base")

    _w(tmp_path, "a.txt", "changed\n")
    os.utime(b, (1_000_000, 1_000_000))
    b_mtime = b.stat().st_mtime

    res = checkpoints.restore_checkpoint(tmp_path, cp["id"], files=["a.txt"])
    assert res["ok"] is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert b.stat().st_mtime == b_mtime


# ---------------------------------------------------------------------------
# content_addressed default + verify + GC
# ---------------------------------------------------------------------------

def test_content_addressed_is_the_default(tmp_path):
    _w(tmp_path, "a.txt", "hello\n")
    cp = checkpoints.create_checkpoint(tmp_path, "base", wal_id="wal-1")
    assert not checkpoints.snapshot_dir(tmp_path, cp["id"]).is_dir()
    manifest = json.loads(
        checkpoints.snapshot_manifest_path(tmp_path, cp["id"]).read_text(
            encoding="utf-8"))
    assert manifest["storage"] == "content_addressed"
    ok, reason = checkpoints.verify_recovery_snapshot(
        tmp_path, cp["id"], "wal-1")
    assert ok, reason


def test_content_addressed_verify_rejects_missing_blob(tmp_path):
    _w(tmp_path, "a.txt", "hello\n")
    cp = checkpoints.create_checkpoint(tmp_path, "base", wal_id="wal-1")
    manifest = json.loads(
        checkpoints.snapshot_manifest_path(tmp_path, cp["id"]).read_text(
            encoding="utf-8"))
    digest = manifest["files"]["a.txt"]
    store = checkpoints._recovery_store(tmp_path)
    store.object_path(digest).unlink()
    ok, reason = checkpoints.verify_recovery_snapshot(
        tmp_path, cp["id"], "wal-1")
    assert ok is False
    assert "content-addressed blob" in reason


def test_content_addressed_gc_removes_manifest_and_index_entry(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "a.txt", "v1\n")
    cp1 = checkpoints.create_checkpoint(root, "one", mode="manual")
    _w(root, "a.txt", "v2\n")
    cp2 = checkpoints.create_checkpoint(root, "two", mode="manual")
    checkpoints._set_head(root, cp1["id"])        # orphan cp2

    plan = checkpoint_gc.plan_checkpoint_gc(root, 1)
    eligible = [t for t in plan["eligible"]
                if t["kind"] == "snapshot" and t["id"] == cp2["id"]]
    assert eligible and eligible[0].get("content_addressed") is True

    result = checkpoint_gc.apply_checkpoint_gc(root, plan)
    assert result["error"] is None
    assert any(t.get("id") == cp2["id"] for t in result["deleted"])

    remaining = {c["id"] for c in checkpoints.list_checkpoints(root)}
    assert cp2["id"] not in remaining
    assert cp1["id"] in remaining
    assert not checkpoints.snapshot_manifest_path(root, cp2["id"]).exists()


def test_content_addressed_snapshot_restores_cleanly(tmp_path):
    _w(tmp_path, "a.txt", "one\n")
    cp = checkpoints.create_checkpoint(tmp_path, "base")
    _w(tmp_path, "a.txt", "two\n")
    _w(tmp_path, "new.txt", "created\n")
    res = checkpoints.restore_checkpoint(tmp_path, cp["id"])
    assert res["ok"] is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert not (tmp_path / "new.txt").exists()


# ---------------------------------------------------------------------------
# O(C) list_checkpoints
# ---------------------------------------------------------------------------

def test_list_checkpoints_depth_and_children_are_correct(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "a.txt", "x\n")
    n = 300
    for i in range(n):
        _w(root, "a.txt", f"{i}\n")
        checkpoints.create_checkpoint(root, f"step {i}")
    items = checkpoints.list_checkpoints(root)
    assert len(items) == n
    assert items[0]["depth"] == 0
    assert items[-1]["depth"] == n - 1
    # children are indexed: a linear chain has one child per entry
    for i in range(n - 1):
        assert items[i]["children"] == [items[i + 1]["id"]]
    assert items[-1]["children"] == []
    assert items[-1]["head"] is True


# ---------------------------------------------------------------------------
# .gitignore / .pedacitoignore in iter_workspace_files
# ---------------------------------------------------------------------------

def test_iter_workspace_files_respects_ignore_files(tmp_path):
    _w(tmp_path, "keep.py", "x = 1\n")
    _w(tmp_path, "skip.log", "log line\n")
    _w(tmp_path, "scratch/tmp.txt", "t\n")
    _w(tmp_path, ".gitignore", "*.log\n")
    _w(tmp_path, ".pedacitoignore", "scratch/\n")

    listing = dict(checkpoints.iter_workspace_files(tmp_path))
    assert "keep.py" in listing
    assert "skip.log" not in listing
    assert "scratch/tmp.txt" not in listing

    # A checkpoint honours the same ignore rules.
    cp = checkpoints.create_checkpoint(tmp_path, "base", content_addressed=False)
    snap = checkpoints.snapshot_dir(tmp_path, cp["id"])
    assert (snap / "keep.py").is_file()
    assert not (snap / "skip.log").exists()
    assert not (snap / "scratch" / "tmp.txt").exists()


# ---------------------------------------------------------------------------
# G4 / W062: omitted pre-existing large/binary/live-DB survive Undo
# ---------------------------------------------------------------------------

def test_undo_preserves_omitted_large_binary_and_live_db(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "app.py", "before\n")
    big = root / "asset.bin"
    big.write_bytes(b"\x00" + b"B" * (checkpoints.MAX_BINARY_BYTES + 100))
    db = root / "live.db"
    db.write_bytes(b"SQLite format 3\x00\x00\x00\x00")
    db_mtime = db.stat().st_mtime

    cp = checkpoints.create_checkpoint(root, "pre")
    manifest = json.loads(
        checkpoints.snapshot_manifest_path(root, cp["id"]).read_text(
            encoding="utf-8"))
    # Neither the large binary nor the live DB is promised as a backup.
    assert "asset.bin" not in manifest["files"]
    assert "live.db" not in manifest["files"]

    _w(root, "app.py", "after\n")
    res = checkpoints.undo_last_run(root)
    assert res["ok"] is True
    assert (root / "app.py").read_text(encoding="utf-8") == "before\n"
    assert big.exists()                          # never deleted
    assert db.exists() and db.stat().st_mtime == db_mtime   # never touched


def test_live_db_is_not_snapshotted_at_all(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "app.py", "x = 1\n")
    (root / "data.sqlite3").write_bytes(b"sqlite")
    (root / "data.db-wal").write_bytes(b"wal")
    listing = dict(checkpoints.iter_workspace_files(root))
    assert "app.py" in listing
    assert "data.sqlite3" not in listing
    assert "data.db-wal" not in listing


# ---------------------------------------------------------------------------
# W059: disk-full during checkpoint creation fails cleanly
# ---------------------------------------------------------------------------

def test_disk_full_during_checkpoint_leaves_existing_intact(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "a.txt", "one\n")
    cp1 = checkpoints.create_checkpoint(root, "first", content_addressed=False)
    snap = checkpoints.snapshot_dir(root, cp1["id"])
    assert (snap / "a.txt").read_text(encoding="utf-8") == "one\n"

    _w(root, "a.txt", "two\n")
    monkeypatch.setattr(
        recovery_store.RecoveryStore, "put",
        lambda self, data, **kw: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(checkpoints.CheckpointError):
        checkpoints.create_checkpoint(root, "second", require_complete=True)

    # The existing snapshot is intact and still restorable; no partial entry.
    assert (snap / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert checkpoints.head_id(root) == cp1["id"]
    assert {c["id"] for c in checkpoints.list_checkpoints(root)} == {cp1["id"]}


# ---------------------------------------------------------------------------
# workspace.atomic_update_text no-op skip
# ---------------------------------------------------------------------------

def test_atomic_update_text_noop_skip_preserves_mtime_and_no_lock(tmp_path):
    p = tmp_path / "exclude.txt"
    p.write_text("a\nb\n", encoding="utf-8")
    os.utime(p, (1_000_000, 1_000_000))
    before_mtime = p.stat().st_mtime

    out = workspace.atomic_update_text(p, lambda text: text)   # unchanged
    assert out == "a\nb\n"
    assert p.stat().st_mtime == before_mtime                    # not rewritten
    assert not Path(str(p) + ".lock").exists()                  # no lock file

    out = workspace.atomic_update_text(p, lambda text: text + "c\n")
    assert out == "a\nb\nc\n"
    assert p.stat().st_mtime != before_mtime                    # actually changed


# ---------------------------------------------------------------------------
# workspace.prune bounded tail read
# ---------------------------------------------------------------------------

def test_prune_bounds_log_tail_read(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    lp = workspace.run_log_path(root)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_bytes(b"x" * 10_000)

    real_read_bytes = Path.read_bytes

    def guarded(self, *args, **kwargs):
        if self == lp:
            raise AssertionError("prune must not read the whole log into memory")
        return real_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    result = workspace.prune(root, log_max_bytes=100)
    assert result["log_bytes"] == 10_000 - 100
    assert lp.stat().st_size <= 100


def test_prune_trims_log_to_a_clean_line_boundary(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    lp = workspace.run_log_path(root)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text("".join(f"line {i}\n" for i in range(200)), encoding="utf-8")
    workspace.prune(root, log_max_bytes=60)
    content = lp.read_text(encoding="utf-8")
    # The trimmed log starts at a clean line and is a tail of the original.
    assert content.startswith("line ")
    assert content.endswith("\n")
    assert int(content.splitlines()[0].split()[1]) > 0


# ---------------------------------------------------------------------------
# 2C (P0): ProjectLockManager.acquire() mutual-exclusion race
# ---------------------------------------------------------------------------

def test_concurrent_exclusive_acquire_never_double_grants(tmp_path):
    """Two+ concurrent exclusive acquires must never BOTH succeed (WP-9102.2C).

    The winner holds its lock briefly so every loser's acquire is guaranteed to
    run while the root is owned or being claimed."""
    mgr = workspace.ProjectLockManager()
    root = tmp_path / "proj"
    root.mkdir()
    n = 6
    start = threading.Barrier(n)
    results: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(i):
        try:
            start.wait()
            owner = mgr.acquire(root, mode="exclusive", session_id=f"sess-{i}",
                                wait_timeout=0.0)
            time.sleep(0.05)            # hold the lock while losers contend
            mgr.release(root, owner)
            with lock:
                results.append("ok")
        except workspace.ProjectBusy:
            with lock:
                results.append("busy")
        except BaseException as exc:    # pragma: no cover - safety net
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert results.count("ok") == 1, results
    # Nothing is left behind after the winner releases.
    assert mgr.active_owners(root) == []


def test_concurrent_exclusive_and_shared_never_both_succeed(tmp_path):
    """Concurrent exclusive + shared acquires on one root: at most one wins."""
    mgr = workspace.ProjectLockManager()
    root = tmp_path / "proj"
    root.mkdir()
    start = threading.Barrier(2)
    results: dict[str, workspace.LockOwner | None] = {}
    errors: list[BaseException] = []

    def acquire(mode, name):
        try:
            start.wait()
            owner = mgr.acquire(root, mode=mode, session_id=name,
                                wait_timeout=0.0)
            time.sleep(0.05)
            mgr.release(root, owner)
            results[name] = owner
        except workspace.ProjectBusy:
            results[name] = None
        except BaseException as exc:    # pragma: no cover - safety net
            errors.append(exc)

    t1 = threading.Thread(target=acquire, args=("exclusive", "excl"))
    t2 = threading.Thread(target=acquire, args=("shared", "shrd"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, errors
    # exclusive conflicts with shared (and vice versa): never both succeed.
    assert not (results["excl"] is not None and results["shrd"] is not None), \
        results
    assert results["excl"] is not None or results["shrd"] is not None, results


# ---------------------------------------------------------------------------
# 2C (P2): content-addressed target rel must be the snapshot's own manifest
# ---------------------------------------------------------------------------

def test_validate_target_rejects_non_checkpoint_rel_on_ca_snapshot(tmp_path):
    """A tampered content-addressed target pointing at `.pedacito/index.db`
    must be rejected, not treated as a deletable manifest (WP-9102.2C P2)."""
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "a.txt", "v1\n")
    cp = checkpoints.create_checkpoint(root, "one", mode="manual")
    tampered = {
        "kind": checkpoint_gc.KIND_SNAPSHOT,
        "id": cp["id"],
        "rel": ".pedacito/index.db",
        "content_addressed": True,
    }
    ok, reason = checkpoint_gc._validate_target(root, tampered, {}, 0)
    assert ok is False
    assert reason == "unsafe or mismatched store path"

    # A mismatched cid (another checkpoint's manifest) is also rejected.
    other = {
        "kind": checkpoint_gc.KIND_SNAPSHOT,
        "id": cp["id"],
        "rel": ".pedacito/checkpoints/manifests/other_id.json",
        "content_addressed": True,
    }
    ok, reason = checkpoint_gc._validate_target(root, other, {}, 0)
    assert ok is False
    assert reason == "unsafe or mismatched store path"

    # The real content-addressed manifest for this cid is accepted.
    manifest_rel = checkpoints.snapshot_manifest_path(
        root, cp["id"]).relative_to(root).as_posix()
    good = {
        "kind": checkpoint_gc.KIND_SNAPSHOT,
        "id": cp["id"],
        "rel": manifest_rel,
        "content_addressed": True,
    }
    ok, reason = checkpoint_gc._validate_target(root, good, {}, 0)
    assert ok is True, reason


def test_large_text_file_is_snapshotted_and_restored_exactly(tmp_path):
    """FUNC-3: large text files (e.g. 120001-line fixtures) belong to the
    baseline; a restore must restore their exact pre-run bytes."""
    root = tmp_path / "proj"
    root.mkdir()
    big = root / "a.txt"
    baseline = ("x" * 76 + "\n") * 105_000 + "PRE_EXISTING_DIRT_A\n"
    assert len(baseline) > checkpoints.MAX_TEXT_BYTES
    big.write_text(baseline, encoding="utf-8")
    (root / "README.md").write_text("keep\n", encoding="utf-8")

    cp = checkpoints.create_checkpoint(root, "baseline")
    manifest = json.loads(
        checkpoints.snapshot_manifest_path(root, cp["id"]).read_text(
            encoding="utf-8"))
    assert "a.txt" in manifest["files"]
    big.write_text(baseline + "STOP_MARKER\n", encoding="utf-8")
    (root / "README.md").write_text("changed\n", encoding="utf-8")

    result = checkpoints.restore_checkpoint(root, cp["id"])
    assert "a.txt" in result["restored"]
    assert big.read_text(encoding="utf-8") == baseline
    assert (root / "README.md").read_text(encoding="utf-8") == "keep\n"
