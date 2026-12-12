"""WP-9101: SQLite lock hygiene, indexing speed and read-only opens.

Regression tests for the SQLite/locking work package:

* a populated pre-index DB (``schema_version == 1`` but missing
  ``idx_chunk_calls_chunk_id``) self-heals on its next writable open -- the
  index is created *without wiping data*, and ``EXPLAIN QUERY PLAN`` proves the
  cascade/lookup path uses the index (SEARCH), not a full SCAN;
* uncheckpointed WAL frames are visible to a ``connect(read_only=True)`` reader
  under a concurrent writer (it must not silently degrade to ``immutable=1``,
  which ignores the WAL tail);
* a read-only ``SessionStore`` never creates ``.pedacito/sessions.db`` (or its
  directory) and reads as empty;
* ``SessionStore.lineage()`` no longer issues an N+1 ``get_turn`` per hop;
* ``RecoveryStore.get()`` is lock-free (blobs are immutable + SHA-256 verified);
* ``FileLock._states`` stays bounded under many distinct lock paths; and
* ``RecoveryStore.remove()`` prunes the now-empty two-char shard directory.
"""
from __future__ import annotations

import sqlite3
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index_store, recovery_store  # noqa: E402
from pedacito.chunker import Chunk  # noqa: E402
from pedacito.index_store import IndexStore  # noqa: E402
from pedacito.session_store import SessionStore  # noqa: E402
from pedacito.sqlite_store import connect  # noqa: E402


def _chunk(file, qualname, kind="function", *, calls=(), summary="",
           start=1, end=2):
    return Chunk(
        file=file, qualname=qualname, kind=kind, start=start, end=end,
        signature="", calls=list(calls), members=[], lex=[],
        summary=summary, docline="", imports=[], sha="abc123",
    )


# ---------------------------------------------------------------------------
# 1. Missing FK index auto-created on an old populated DB (no data wipe)
# ---------------------------------------------------------------------------

def test_old_populated_db_auto_creates_missing_fk_index(tmp_path):
    # Build a populated store (chunks + chunk_calls), then drop the FK index to
    # simulate a v0.8.1/v0.9.0 DB that predates `idx_chunk_calls_chunk_id`.
    store = IndexStore(tmp_path)
    store.upsert_file(
        "src/app.py",
        [_chunk("src/app.py", "run", "function",
                calls=["load_config", "read_env"], summary="Run it.")],
        file_hash="hash_app", mtime_ns=1, size=10,
        imports=["os"], file_summary="App module.",
    )
    store.close()

    db = tmp_path / ".pedacito" / "index.db"
    conn = sqlite3.connect(str(db))
    conn.execute("DROP INDEX idx_chunk_calls_chunk_id")
    conn.commit()
    conn.close()

    # Reopen writable: the missing index is recreated without wiping data.
    with IndexStore(tmp_path) as store:
        assert store.list_files() == ["src/app.py"]
        chunks = store.get_chunks_for_file("src/app.py")
        assert [c.qualname for c in chunks] == ["run"]
        assert chunks[0].calls == ["load_config", "read_env"]
        # `find_by_call` still resolves through chunk_calls.
        assert {c.qualname for c in store.find_by_call("load_config")} == {"run"}

        # The required index exists again.
        indexes = {r[0] for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
        assert "idx_chunk_calls_chunk_id" in indexes

        # EXPLAIN QUERY PLAN proves the cascade/lookup path uses the index.
        chunk_id = store._conn.execute(
            "SELECT id FROM chunks WHERE qualname = 'run'").fetchone()[0]
        plan = store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT call_name FROM chunk_calls"
            " WHERE chunk_id = ?", (chunk_id,)).fetchall()
        details = [str(r["detail"]) for r in plan]
        assert any("idx_chunk_calls_chunk_id" in d for d in details), details
        assert not any("SCAN chunk_calls" in d for d in details), details


# ---------------------------------------------------------------------------
# 2. Uncheckpointed WAL readable under a concurrent writer (no immutable=1)
# ---------------------------------------------------------------------------

def test_uncheckpointed_wal_readable_without_immutable_fallback(tmp_path):
    db = tmp_path / "wal.db"
    w = sqlite3.connect(str(db), check_same_thread=False)
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("CREATE TABLE t(x INTEGER)")
    w.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
    w.commit()
    # Never checkpointed: the rows live only in the -wal file, so an
    # immutable=1 fallback would read zero rows from the empty main file.
    assert (tmp_path / "wal.db-wal").exists()
    ro = connect(db, read_only=True)
    try:
        assert ro.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 50
    finally:
        ro.close()
    w.close()


def test_uncheckpointed_wal_readable_under_concurrent_writer(tmp_path):
    db = tmp_path / "wal.db"
    w = sqlite3.connect(str(db), check_same_thread=False)
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("CREATE TABLE t(x INTEGER)")
    for i in range(50):
        w.execute("INSERT INTO t VALUES (?)", (i,))
    w.commit()

    stop = threading.Event()
    errors: list[BaseException] = []

    def writer():
        i = 1000
        while not stop.is_set():
            try:
                w.execute("INSERT INTO t VALUES (?)", (i,))
                w.commit()
                i += 1
            except BaseException as exc:  # pragma: no cover - safety net
                errors.append(exc)
                break

    th = threading.Thread(target=writer)
    th.start()
    try:
        ro = connect(db, read_only=True)
        try:
            # A live read under an active writer: mode=ro reads the
            # uncheckpointed WAL tail; immutable=1 would report 0 rows.
            assert ro.execute("SELECT COUNT(*) FROM t").fetchone()[0] >= 50
        finally:
            ro.close()
    finally:
        stop.set()
        th.join()
        w.close()
    assert not errors


# ---------------------------------------------------------------------------
# 3. Read-only SessionStore never creates the DB file
# ---------------------------------------------------------------------------

def test_read_only_session_store_does_not_create_db(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    db = root / ".pedacito" / "sessions.db"
    assert not db.exists()

    with SessionStore(root, read_only=True) as store:
        assert store.read_only is True
        assert store.missing is True
        assert store.list_sessions() == []
        assert store.search("anything") == []
        assert store.get_session("ses_x") is None
        assert store.lineage("ses_x") == []
        assert store.latest_session() is None
        assert store.gc(dry_run=True).sessions_archived == 0

    # Neither the DB file nor its directory was created.
    assert not db.exists()
    assert not (root / ".pedacito").exists()


def test_read_only_session_store_reads_existing_db(tmp_path):
    with SessionStore(tmp_path, read_only=False) as store:
        store.create_session(title="hello", mode="chat")
    with SessionStore(tmp_path, read_only=True) as store:
        assert store.missing is False
        recs = store.list_sessions(limit=10)
        assert [r.title for r in recs] == ["hello"]


# ---------------------------------------------------------------------------
# 4. lineage() is O(1) queries, not N+1
# ---------------------------------------------------------------------------

def test_lineage_eliminates_n_plus_one(tmp_path):
    with SessionStore(tmp_path) as store:
        s = store.create_session(title="chain")
        for i in range(30):
            store.append_turn(s.session_id, "user", f"msg {i}")
        sid = s.session_id

    with SessionStore(tmp_path) as store:
        calls = {"n": 0}
        orig = store.get_turn

        def spy(turn_id):
            calls["n"] += 1
            return orig(turn_id)

        store.get_turn = spy
        try:
            chain = store.lineage(sid)
        finally:
            store.get_turn = orig

        assert len(chain) == 30
        # No per-hop `get_turn`: the whole chain is walked from one load.
        assert calls["n"] == 0


# ---------------------------------------------------------------------------
# 5. RecoveryStore.get() is lock-free
# ---------------------------------------------------------------------------

def test_recovery_store_get_is_lock_free(tmp_path, monkeypatch):
    store = recovery_store.RecoveryStore(tmp_path / "store")
    sha = store.put(b"lock-free read")

    def boom(*_a, **_k):
        raise AssertionError("get() must not acquire the FileLock")

    monkeypatch.setattr(store.lock, "acquire", boom)
    monkeypatch.setattr(store.lock, "__enter__", boom)
    assert store.get(sha) == b"lock-free read"


def test_recovery_store_put_many_batches(tmp_path, monkeypatch):
    store = recovery_store.RecoveryStore(tmp_path / "store")
    datas = [b"a", b"b", b"c", b"a"]  # last is a duplicate

    fsync_calls = {"n": 0}
    real_fsync_dir = recovery_store._fsync_dir

    def counting(path):
        fsync_calls["n"] += 1
        return real_fsync_dir(path)

    monkeypatch.setattr(recovery_store, "_fsync_dir", counting)
    shas = store.put_many(datas)

    assert shas[0] == shas[3] == recovery_store.sha256_bytes(b"a")
    assert store.get(shas[1]) == b"b"
    assert store.get(shas[2]) == b"c"
    assert len(store.blobs()) == 3  # deduplicated
    # One directory fsync per shard (<= number of distinct blobs), not per call.
    assert 1 <= fsync_calls["n"] <= 3


# ---------------------------------------------------------------------------
# 6. FileLock._states is bounded
# ---------------------------------------------------------------------------

def test_filelock_states_bounded(tmp_path, monkeypatch):
    recovery_store.FileLock._states.clear()
    monkeypatch.setattr(recovery_store, "FILELOCK_MAX_STATES", 8)
    try:
        for i in range(40):
            lock = recovery_store.FileLock(tmp_path / f"lock{i}.lock")
            with lock:
                pass
        assert len(recovery_store.FileLock._states) <= 8
    finally:
        recovery_store.FileLock._states.clear()


# ---------------------------------------------------------------------------
# 7. RecoveryStore.remove() prunes the empty shard
# ---------------------------------------------------------------------------

def test_recovery_store_remove_prunes_empty_shard(tmp_path):
    store = recovery_store.RecoveryStore(tmp_path / "store")
    sha = store.put(b"blob to remove")
    shard = store.object_path(sha).parent
    assert shard.is_dir()

    assert store.remove(sha) is True
    # The now-empty two-char shard directory is pruned.
    assert not shard.exists()
    # Removing again reports False (already gone).
    assert store.remove(sha) is False


def test_recovery_store_remove_keeps_nonempty_shard(tmp_path):
    store = recovery_store.RecoveryStore(tmp_path / "store")
    sha = store.put(b"keep sibling")
    shard = store.object_path(sha).parent
    sibling = shard / ("0" * 64)
    sibling.write_bytes(b"x")

    assert store.remove(sha) is True
    # The shard still holds a sibling blob, so it must not be removed.
    assert shard.is_dir()
    assert sibling.exists()
