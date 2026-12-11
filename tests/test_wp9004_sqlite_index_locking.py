"""WP-9004: shared SQLite hygiene, FTS5 bm25 fix, incremental indexing,
cross-process locking and thread-safe events (ARCH-11, ARCH-20, E-04, B-01).

Covers:
* ``sqlite_store`` pragma order (busy_timeout BEFORE WAL), foreign_keys,
  secure_delete, read-only opens that never dirty the database, and
  BEGIN IMMEDIATE write transactions with rollback;
* the bm25() score mapping (monotonic, never ZeroDivisionError at -1.0)
  and find_by_call content-identity dedupe;
* SessionStore append_turn/clone_session atomicity, delete_session cascade
  incl. compaction archives, COUNT(*) archive counting, and gc orphan-archive
  purge that is byte-identical under dry_run;
* Index.save_files incremental persistence, read-only Index.load, stale()
  without lock-held hashing, and tree-sitter lex/lineage parity;
* IndexWatcher ignore-rule filtering and batched persistence;
* Graph reverse caller map and locked PageRank caches;
* workspace cross-process advisory locks, zero-inode lock-key fallback,
  bounded lockfile takeover retries and normalized TLS keys;
* EventLog concurrent-append integrity, nested begin/end_run restoration,
  exporter close on registry eviction / close(root);
* GUI build_index stream detachment + llm_stream suppression (B-01) and the
  structural-only quick path (E-04).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events as events_mod
from pedacito import index as index_mod
from pedacito import index_watcher, session_store, workspace
from pedacito.chunker import Chunk
from pedacito.config import Config
from pedacito.graph import Graph, symbol_pagerank
from pedacito.index_store import IndexStore
from pedacito.session_store import SessionStore

ROOT = Path(__file__).resolve().parents[1]


def _chunk(file, qualname, kind="function", *, calls=(), start=1, end=2,
           source="def f():\n    return 1\n", summary="", lex=()):
    return Chunk(
        file=file, qualname=qualname, kind=kind, start=start, end=end,
        signature=f"def {qualname}()", calls=list(calls), members=[],
        lex=list(lex), summary=summary, docline="", imports=[],
        sha="abc123", source=source,
    )


def _project(root: Path, files: dict[str, str]):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    return index_mod.build([str(root)], cfg, client=None, root=root,
                           summarise=False, verbose=False), cfg


# --------------------------------------------------------------- sqlite_store

def test_writable_pragma_hygiene(tmp_path):
    with IndexStore(tmp_path) as store:
        conn = store._conn
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    with SessionStore(tmp_path) as store:
        conn = store._conn
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1


def test_read_only_open_never_writes(tmp_path):
    with IndexStore(tmp_path) as store:
        store.upsert_file("a.py", [_chunk("a.py", "alpha")], file_hash="h",
                          mtime_ns=1, size=1, imports=[])
    db = tmp_path / ".pedacito" / "index.db"
    before = db.read_bytes()
    with IndexStore(tmp_path, read_only=True) as ro:
        assert ro.read_only is True
        assert [c.qualname for c in ro.get_all_chunks()] == ["alpha"]
        assert ro.fts5_enabled is True
        with pytest.raises(Exception):
            ro.remove_file("a.py")
        with pytest.raises(Exception):
            with ro.write_transaction():
                pass
    assert db.read_bytes() == before
    # A mode=ro reader may leave EMPTY -wal/-shm sidecars (WAL locking
    # infrastructure, no data); the next writable close checkpoints them
    # away. The database bytes themselves never change.
    wal = tmp_path / ".pedacito" / "index.db-wal"
    if wal.exists():
        assert wal.stat().st_size == 0
    with IndexStore(tmp_path) as store:
        assert store.get_file_meta("a.py")["hash"] == "h"
    assert not wal.exists()
    assert not (tmp_path / ".pedacito" / "index.db-shm").exists()


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
                    reason="POSIX permission semantics required (non-root)")
def test_read_only_media_falls_back_to_immutable(tmp_path):
    import stat as stat_mod
    with IndexStore(tmp_path) as store:
        store.upsert_file("a.py", [_chunk("a.py", "alpha")], file_hash="h",
                          mtime_ns=1, size=1, imports=[])
    ped = tmp_path / ".pedacito"
    db = ped / "index.db"
    before = db.read_bytes()
    os.chmod(db, stat_mod.S_IRUSR)
    os.chmod(ped, stat_mod.S_IRUSR | stat_mod.S_IXUSR)
    try:
        with IndexStore(tmp_path, read_only=True) as ro:
            assert [c.qualname for c in ro.get_all_chunks()] == ["alpha"]
        assert db.read_bytes() == before
        assert not (ped / "index.db-wal").exists()
    finally:
        os.chmod(ped, stat_mod.S_IRUSR | stat_mod.S_IWUSR | stat_mod.S_IXUSR)
        os.chmod(db, stat_mod.S_IRUSR | stat_mod.S_IWUSR)


def test_write_transaction_is_begin_immediate_and_rolls_back(tmp_path):
    statements: list[str] = []
    with SessionStore(tmp_path) as store:
        store._conn.set_trace_callback(statements.append)
        with pytest.raises(RuntimeError):
            with store.write_transaction() as conn:
                conn.execute(
                    "INSERT INTO sessions(session_id, project_root, title,"
                    " mode, active_branch, created_at, updated_at)"
                    " VALUES ('s1', '', 't', 'chat', 'main', 0, 0)")
                raise RuntimeError("boom")
        assert store.get_session("s1") is None
    assert any("BEGIN IMMEDIATE" in s for s in statements)


def test_index_load_is_read_only(tmp_path):
    idx, _cfg = _project(tmp_path, {"a.py": "def f():\n    return 1\n"})
    db = tmp_path / ".pedacito" / "index.db"
    before = db.read_bytes()
    loaded = index_mod.Index.load(tmp_path)
    assert loaded is not None
    assert loaded.find_symbol("f")[0].file == "a.py"
    assert db.read_bytes() == before


# ------------------------------------------------------------------ bm25 fix

def test_bm25_score_mapping_monotonic():
    score = IndexStore._bm25_score
    assert score(-5.0) == pytest.approx(5.0 / 6.0)
    assert score(-1.0) == pytest.approx(0.5)          # never ZeroDivisionError
    assert score(-0.5) == pytest.approx(1.0 / 3.0)
    assert score(0.0) == 0.0
    assert score(-5.0) > score(-1.0) > score(-0.5) > score(0.0)
    assert 0.0 <= score(2.0) < 1.0


def test_search_fts_scores_are_positive_and_ordered(tmp_path):
    with IndexStore(tmp_path) as store:
        store.upsert_file("a.py", [
            _chunk("a.py", "config_loader",
                   source="def config_loader():\n    return config\n"),
            _chunk("a.py", "other", source="def other():\n    return 2\n",
                   start=3, end=4),
        ], file_hash="h", mtime_ns=1, size=1, imports=[])
        hits = store.search_fts("config", limit=10)
        assert hits
        scores = [s for s, _c in hits]
        assert all(0.0 <= s < 1.0 for s in scores)
        assert scores == sorted(scores, reverse=True)
        assert hits[0][1].qualname == "config_loader"


def test_find_by_call_dedupes_by_content_identity(tmp_path):
    c = _chunk("a.py", "Worker.run", calls=["mod.load_config", "load_config"])
    with IndexStore(tmp_path) as store:
        store.upsert_file("a.py", [c], file_hash="h", mtime_ns=1, size=1,
                          imports=[])
        hits = store.find_by_call("load_config")
        assert len(hits) == 1
        assert hits[0].qualname == "Worker.run"


# -------------------------------------------------------------- SessionStore

def test_append_turn_concurrent_seqs_unique(tmp_path):
    with SessionStore(tmp_path) as store:
        sid = store.create_session(title="race").session_id
        errors: list[BaseException] = []

        def writer(n):
            try:
                for i in range(10):
                    store.append_turn(sid, role="user", content=f"t{n}-{i}")
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(n,))
                   for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not errors
        chain = store.lineage(sid)
        seqs = sorted(t.seq for t in chain)
        assert seqs == list(range(1, 81))
        sess = store.get_session(sid)
        assert sess.head_turn_id == chain[-1].turn_id


def test_clone_session_atomic_rollback(tmp_path, monkeypatch):
    with SessionStore(tmp_path) as store:
        sid = store.create_session(title="src").session_id
        for i in range(3):
            store.append_turn(sid, role="user", content=f"m{i}")
        clone = store.clone_session(sid)
        assert len(store.lineage(clone.session_id)) == 3

        # A failure mid-clone must roll back the WHOLE clone (session row,
        # branch and every remapped turn), not leave a half-cloned session.
        calls = {"n": 0}
        orig = session_store.new_turn_id

        def flaky():
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("mid-clone failure")
            return orig()

        monkeypatch.setattr(session_store, "new_turn_id", flaky)
        before = {s.session_id for s in store.list_sessions()}
        with pytest.raises(RuntimeError):
            store.clone_session(sid)
        assert {s.session_id for s in store.list_sessions()} == before


def test_delete_session_cascades_turns_and_archives(tmp_path):
    with SessionStore(tmp_path) as store:
        sid = store.create_session(title="gone").session_id
        t = store.append_turn(sid, role="user", content="hello")
        store.archive_compaction_segment(
            sid, pre_turn_id=t.turn_id,
            archived_messages=[{"role": "user", "content": "old"}])
        assert store.count_compaction_archives(sid) == 1
        assert store.delete_session(sid) is True
        assert store.get_session(sid) is None
        assert store.lineage(sid) == []
        assert store.count_compaction_archives(sid) == 0
        assert store.delete_session(sid) is False
        assert store.delete_session("") is False


def test_count_compaction_archives_counts_rows(tmp_path):
    with SessionStore(tmp_path) as store:
        sid = store.create_session(title="arch").session_id
        for i in range(2):
            store.archive_compaction_segment(
                sid, archived_messages=[{"role": "user", "content": f"a{i}"}])
        assert store.count_compaction_archives(sid) == 2
        assert store.count_compaction_archives(sid, "main") == 2
        assert store.count_compaction_archives(sid, "nope") == 0
        assert store.count_compaction_archives("") == 0


def test_gc_purges_orphan_archives_dry_run_byte_identical(tmp_path):
    with SessionStore(tmp_path) as store:
        sid = store.create_session(title="live").session_id
        store.append_turn(sid, role="user", content="keep")
        # An archive whose session no longer exists (legacy residue).
        store.archive_compaction_segment(
            "ghost-session", archived_messages=[{"role": "user", "content": "x"}])
    db = tmp_path / ".pedacito" / "sessions.db"
    before = db.read_bytes()
    with SessionStore(tmp_path) as store:
        report = store.gc(dry_run=True)
        assert report.orphan_archives_purged == 1
        assert store.count_compaction_archives("ghost-session") == 1
    assert db.read_bytes() == before
    with SessionStore(tmp_path) as store:
        report = store.gc(dry_run=False)
        assert report.orphan_archives_purged == 1
        assert store.count_compaction_archives("ghost-session") == 0
        assert store.get_session(sid) is not None


# ----------------------------------------------------------- Index lifecycle

def test_save_files_incremental_and_delete(tmp_path):
    idx, _cfg = _project(tmp_path, {
        "a.py": "def alpha():\n    return 1\n",
        "b.py": "def beta():\n    return 2\n",
    })
    idx.replace_file("a.py", [_chunk("a.py", "alpha2")])
    idx.file_hashes["a.py"] = "newhash"
    idx.save_files(["a.py"])
    with IndexStore(tmp_path) as store:
        assert store.get_file_meta("a.py")["hash"] == "newhash"
        assert {c.qualname for c in store.get_chunks_for_file("a.py")} == {"alpha2"}
        # b.py untouched
        assert {c.qualname for c in store.get_chunks_for_file("b.py")} == {"beta"}
    idx.forget("b.py")
    idx.save_files(["b.py"])
    with IndexStore(tmp_path) as store:
        assert store.list_files() == ["a.py"]


def test_reindex_file_persists_without_full_save(tmp_path, monkeypatch):
    idx, cfg = _project(tmp_path, {
        "a.py": "def f():\n    return 1\n",
        "b.py": "def g():\n    return 2\n",
    })
    full_saves: list[int] = []
    monkeypatch.setattr(idx, "save",
                        lambda: full_saves.append(1) or idx.save_files(idx.files))
    (tmp_path / "a.py").write_text("def f2():\n    return 9\n",
                                   encoding="utf-8")
    index_mod.reindex_file(idx, "a.py", cfg)
    assert full_saves == []                     # partial save, not a rewrite
    assert idx.find_symbol("f2")[0].file == "a.py"
    with IndexStore(tmp_path) as store:
        assert {c.qualname for c in store.get_chunks_for_file("a.py")} == {"f2"}
        assert {c.qualname for c in store.get_chunks_for_file("b.py")} == {"g"}


def test_stale_detects_changes_and_refreshes_stats(tmp_path):
    idx, _cfg = _project(tmp_path, {"a.py": "def f():\n    return 1\n"})
    changed, missing = idx.stale()
    assert changed == [] and missing == []
    # touch: stat differs, content identical -> stat refresh, no change
    p = tmp_path / "a.py"
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    changed, missing = idx.stale()
    assert changed == [] and missing == []
    assert idx.stats_refreshed is True
    # real edit
    p.write_text("def f():\n    return 2\n", encoding="utf-8")
    changed, missing = idx.stale()
    assert changed == ["a.py"] and missing == []
    # deletion
    p.unlink()
    changed, missing = idx.stale()
    assert missing == ["a.py"]


def test_stale_does_not_hold_lock_during_hashing(tmp_path):
    idx, _cfg = _project(tmp_path, {
        f"f{i}.py": f"def fn{i}():\n    return {i}\n" for i in range(20)
    })
    done = threading.Event()

    def churn():
        for i in range(20):
            idx.replace_file(f"f{i}.py",
                             [_chunk(f"f{i}.py", f"fn{i}", start=1, end=2)])
        done.set()

    t = threading.Thread(target=churn)
    t.start()
    for _ in range(10):
        idx.stale()          # must not deadlock against the mutating thread
    assert done.wait(timeout=10)
    t.join(timeout=10)


# --------------------------------------------------------- tree-sitter parity

def test_ts_chunks_get_lex_and_lineage():
    chunker_ts = pytest.importorskip("pedacito.chunker_ts")
    if not chunker_ts.is_available():
        pytest.skip("tree-sitter not installed")
    methods = "\n".join(
        f"  m{i}() {{\n    return helper();\n  }}" for i in range(30))
    src = f"class Big {{\n{methods}\n}}\nfunction helper() {{ return 1; }}\n"
    chunks = chunker_ts.chunk_file_ts("big.js", src, ".js")
    assert chunks
    assert all(c.lex for c in chunks if c.source)
    methods_chunks = [c for c in chunks if c.kind == "method"]
    assert methods_chunks
    assert all(c.parent == "Big" for c in methods_chunks)
    # continuation parts keep their lineage too
    long_body = "\n".join(f"  const v{i} = {i};" for i in range(260))
    src2 = f"function longFn() {{\n{long_body}\n}}\n"
    chunks2 = chunker_ts.chunk_file_ts("long.js", src2, ".js")
    parts = [c for c in chunks2 if c.part_of]
    assert parts
    assert all(c.part_of == "longFn" and c.part >= 2 for c in parts)


# ------------------------------------------------------------------- watcher

def test_watcher_honors_ignore_rules(tmp_path):
    (tmp_path / ".gitignore").write_text("gen/\n", encoding="utf-8")
    idx, cfg = _project(tmp_path, {"a.py": "def f():\n    return 1\n"})
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / "ignored.py").write_text("def x():\n    return 0\n",
                                                 encoding="utf-8")
    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=0)
    w.poll_once(_sleep=lambda _s: None)          # baseline
    (tmp_path / "gen" / "new.py").write_text("def y():\n    return 0\n",
                                             encoding="utf-8")
    (tmp_path / "a.py").write_text("def f2():\n    return 2\n",
                                   encoding="utf-8")
    r = w.poll_once(_sleep=lambda _s: None)
    assert r.modified == ("a.py",)
    assert r.added == ()                          # gen/ stays ignored
    assert "gen/new.py" not in idx.files
    with IndexStore(tmp_path) as store:
        assert store.list_files() == ["a.py"]
        assert {c.qualname for c in store.get_chunks_for_file("a.py")} == {"f2"}


# --------------------------------------------------------------------- graph

def test_reverse_caller_map_matches_edges(tmp_path):
    idx, _cfg = _project(tmp_path, {
        "a.py": "def target():\n    return 1\n",
        "b.py": "from a import target\n\ndef caller():\n    return target()\n",
    })
    g = Graph(idx)
    brute = sorted(src for src, tgts in g.call_edges.items()
                   if "a.py" in tgts)
    assert g.callers_files("a.py") == brute
    assert "b.py" in g.dependents("a.py")
    assert g.impact("a.py", depth=2).get("b.py") == 1
    assert "b.py" in g.neighbors("a.py")


def test_pagerank_caches_thread_safe(tmp_path):
    idx, _cfg = _project(tmp_path, {
        "a.py": "def target():\n    return 1\n",
        "b.py": "from a import target\n\ndef caller():\n    return target()\n",
    })
    g = Graph(idx)
    results: list[dict] = []
    sym_results: list[dict] = []
    barrier = threading.Barrier(6)

    def worker():
        barrier.wait(timeout=10)
        results.append(g.pagerank())
        sym_results.append(symbol_pagerank(idx))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(results) == 6
    assert all(r is results[0] for r in results)
    assert all(r is sym_results[0] for r in sym_results)


# ----------------------------------------------------------------- workspace

def test_atomic_update_json_threads_no_lost_updates(tmp_path):
    p = tmp_path / "state.json"

    def bump():
        for _ in range(25):
            workspace.atomic_update_json(
                p, lambda d: {**d, "n": int(d.get("n", 0)) + 1})

    threads = [threading.Thread(target=bump) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert json.loads(p.read_text(encoding="utf-8"))["n"] == 200


def test_atomic_update_json_cross_process_lock(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    code = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from pathlib import Path\n"
        "from pedacito import workspace\n"
        f"with workspace._advisory_file_lock(Path({str(p)!r})):\n"
        "    print('locked', flush=True)\n"
        "    time.sleep(2.5)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code],
                            stdout=subprocess.PIPE, text=True,
                            encoding="utf-8")
    try:
        assert proc.stdout.readline().strip() == "locked"
        monkeypatch.setattr(workspace, "_ADVISORY_LOCK_TIMEOUT", 0.3)
        monkeypatch.setattr(workspace, "_ADVISORY_LOCK_POLL", 0.02)
        with pytest.raises(TimeoutError):
            workspace.atomic_update_json(p, lambda d: {**d, "parent": True})
        proc.wait(timeout=15)
        # Once the other process releases, the update lands.
        workspace.atomic_update_json(p, lambda d: {**d, "parent": True})
        assert json.loads(p.read_text(encoding="utf-8"))["parent"] is True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def test_lock_key_zero_inode_fallback(tmp_path):
    class _FakeStat:
        st_dev = 7
        st_ino = 0

    class _FakeParent:
        def stat(self):
            return _FakeStat()

    class _FakePath:
        parent = _FakeParent()

        def resolve(self):
            return tmp_path / "run.lock"

    fake = _FakePath()
    assert workspace._lock_key(fake) == workspace._norm_path_key(fake)
    # a real directory still uses the dev:ino identity
    real = tmp_path / "run.lock"
    st = tmp_path.stat()
    if st.st_ino:
        assert workspace._lock_key(real) == f"{st.st_dev}:{st.st_ino}"


def test_write_lockfile_retry_cap(tmp_path, monkeypatch):
    path = tmp_path / ".pedacito" / "run.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    reads = {"n": 0}

    def changing_holder(_p):
        reads["n"] += 1
        return {"version": 2, "pid": os.getpid(), "start_time": 0.0,
                "owner_token": f"t{reads['n']}", "session_id": "",
                "mode": "exclusive", "created_at": time.time()}

    monkeypatch.setattr(workspace, "_read_lockfile", changing_holder)
    monkeypatch.setattr(workspace, "_is_stale", lambda *a, **k: False)
    mgr = workspace.ProjectLockManager()
    with pytest.raises(workspace.ProjectBusy):
        mgr._write_lockfile(path, os.getpid(), 0.0, "tok", "", "exclusive",
                            "key")
    # bounded: each round reads twice, plus the cap check stops the loop
    assert reads["n"] <= 2 * workspace._LOCKFILE_WRITE_ATTEMPTS + 2


def test_tls_lock_release_with_equivalent_paths(tmp_path):
    workspace.acquire_lock(tmp_path)
    try:
        # release through an equivalent-but-differently-spelled path
        workspace.release_lock(tmp_path / "." )
        assert not workspace._DEFAULT_LOCK_MANAGER.active_owners(tmp_path)
    finally:
        workspace.release_lock(tmp_path)


# -------------------------------------------------------------------- events

def test_concurrent_emits_intact_jsonl(tmp_path):
    log = events_mod.EventLog(tmp_path)

    def writer(n):
        for i in range(40):
            log.emit("tick", n=n, i=i, text="x" * 200)

    threads = [threading.Thread(target=writer, args=(n,))
               for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    lines = log.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 320
    for line in lines:
        rec = json.loads(line)          # no torn/interleaved lines
        assert rec["kind"] == "tick"


def test_nested_runs_restore_outer():
    assert events_mod.current_run() is None
    outer = events_mod.begin_run()
    events_mod.note_call({"prompt_tokens": 10, "completion_tokens": 5,
                          "seconds": 0.1})
    inner = events_mod.begin_run()
    assert events_mod.current_run() is inner
    events_mod.note_call({"prompt_tokens": 1, "completion_tokens": 1,
                          "seconds": 0.01})
    inner_summary = events_mod.end_run()
    assert inner_summary["calls"] == 1
    assert events_mod.current_run() is outer      # outer restored, not cleared
    outer_summary = events_mod.end_run()
    assert outer_summary["calls"] == 1
    assert outer_summary["prompt_tokens"] == 10
    assert events_mod.current_run() is None
    assert events_mod.end_run() == {}


def test_close_and_eviction_close_exporter(tmp_path, monkeypatch):
    class FakeExporter:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    try:
        log_a = events_mod.get(root_a, Config())
        fake = FakeExporter()
        log_a._otel_exporter = fake
        events_mod.close(root_a)
        assert fake.closed is True

        monkeypatch.setattr(events_mod, "_REGISTRY_MAX", 1)
        log_a2 = events_mod.get(root_a, Config())
        fake2 = FakeExporter()
        log_a2._otel_exporter = fake2
        events_mod.get(root_b, Config())          # evicts root_a's log
        assert fake2.closed is True
    finally:
        events_mod.close(root_a)
        events_mod.close(root_b)


# ----------------------------------------------------------------- GUI (B-01)

class _GuiFakeClient:
    def __init__(self):
        self.stream_callback = None
        self.echo_stream = True
        self.cancel_event = None


def _gui_build_harness(tmp_path, monkeypatch, summarise):
    from pedacito.gui import jobs as gui_jobs

    (tmp_path / "a.py").write_text("def f():\n    return 1\n",
                                   encoding="utf-8")
    cfg = Config()
    client = _GuiFakeClient()
    sentinel_cb = object()
    client.stream_callback = sentinel_cb
    tokens: list[str] = []
    feed_events: list[str] = []
    messages: list[tuple] = []

    class FakeFeed:
        def token(self, delta):
            tokens.append(delta)

        def event(self, kind, f):
            feed_events.append(kind)

    feed = FakeFeed()
    elog = events_mod.get(tmp_path, cfg)

    @contextmanager
    def fake_session(p, job, *, interactive, lock):
        p.client.stream_callback = feed.token
        elog.listeners.append(feed.event)
        try:
            yield feed
        finally:
            p.client.stream_callback = sentinel_cb
            try:
                elog.listeners.remove(feed.event)
            except ValueError:
                pass

    orig_build = index_mod.build
    seen: dict = {}

    def fake_build(paths, cfg_, client=None, root=None, summarise=True,
                   verbose=True, matcher=None, resummarise=False):
        seen["client"] = client
        seen["summarise"] = summarise
        if client is not None:
            # what a real summarisation stream would do: tokens + llm_stream
            if client.stream_callback is not None:
                client.stream_callback("spam token")
            events_mod.get(root, cfg_).emit(
                "llm_stream", _full=True, delta_content="y" * 5000)
            events_mod.get(root, cfg_).emit("call", prompt_tokens=1)
        return orig_build(paths, cfg_, client=None, root=root,
                          summarise=False, verbose=False, matcher=matcher)

    monkeypatch.setattr(gui_jobs, "_project",
                        lambda need_index=True: SimpleNamespace(
                            root=tmp_path,
                            args=SimpleNamespace(paths=[str(tmp_path)]),
                            cfg=cfg, client=client, idx=None, agent=None))
    monkeypatch.setattr(gui_jobs, "session", fake_session)
    monkeypatch.setattr(gui_jobs.index_mod, "build", fake_build)
    monkeypatch.setattr(gui_jobs, "Agent", lambda *a, **k: object())
    monkeypatch.setattr(gui_jobs.STATE, "apply_index", lambda idx: None)
    monkeypatch.setattr(gui_jobs.STATE, "add_message",
                        lambda role, text, **kw: messages.append((role, text))
                        or {"id": 1})
    monkeypatch.setattr(gui_jobs.STATE, "index_gen", 0)
    job = gui_jobs.Job(1, "index", "test index")
    gui_jobs.build_index(job, summarise)
    return SimpleNamespace(client=client, tokens=tokens, feed_events=feed_events,
                           messages=messages, seen=seen, elog=elog,
                           sentinel=sentinel_cb)


def test_build_index_summarise_suppresses_stream_spam(tmp_path, monkeypatch):
    h = _gui_build_harness(tmp_path, monkeypatch, summarise=True)
    assert h.seen["summarise"] is True
    assert h.seen["client"] is not None
    assert h.tokens == []                        # chat stream detached (B-01)
    assert "llm_stream" not in h.feed_events     # drawer/SSE spam suppressed
    assert "call" in h.feed_events               # useful telemetry survives
    # the JSONL trace carries no llm_stream deltas either
    lines = h.elog.path.read_text(encoding="utf-8").splitlines()
    kinds = [json.loads(line)["kind"] for line in lines]
    assert "llm_stream" not in kinds
    assert "call" in kinds
    # everything restored after the job
    assert h.client.stream_callback is h.sentinel
    assert "emit" not in h.elog.__dict__
    assert "_emit_direct" not in h.elog.__dict__
    events_mod.close(tmp_path)


def test_build_index_quick_never_touches_model(tmp_path, monkeypatch):
    h = _gui_build_harness(tmp_path, monkeypatch, summarise=False)
    assert h.seen["summarise"] is False
    assert h.seen["client"] is None              # structural build only
    assert h.tokens == []
    assert h.client.stream_callback is h.sentinel
    events_mod.close(tmp_path)