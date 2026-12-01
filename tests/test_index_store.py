"""WP-6001: SQLite WAL + FTS5 index store (``pedacito/index_store.py``).

Covers WAL mode, FTS5 search and its forced ``LIKE`` fallback, lazy chunk
hydration (no persisted source), the chunk_calls lookup table, file removal
cascades, redaction, and Windows-friendly handle cleanup (closing the store
before the temp dir is removed).
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito.chunker import Chunk
from pedacito.config import Config
from pedacito.index_store import IndexStore


def _chunk(file, qualname, kind="function", *, calls=(), members=(),
           summary="", lex=(), docline="", signature="", start=1, end=2,
           imports=()):
    return Chunk(
        file=file, qualname=qualname, kind=kind, start=start, end=end,
        signature=signature, calls=list(calls), members=list(members),
        lex=list(lex), summary=summary, docline=docline, imports=list(imports),
        sha="abc123",
    )


def _sample_store(root: Path, *, fts5: bool = True) -> IndexStore:
    store = IndexStore(root)
    store.upsert_file(
        "src/app.py",
        [
            _chunk("src/app.py", "module", "module", signature="", start=1, end=1,
                   docline="App entry point."),
            _chunk("src/app.py", "load_config", "function",
                   signature="def load_config()", calls=["read_env"],
                   summary="Reads the environment config.", lex=["config", "env"]),
            _chunk("src/app.py", "Worker.run", "method",
                   signature="def run(self)", calls=["load_config"],
                   members=["run"], docline="Run the worker."),
        ],
        file_hash="hash_app", mtime_ns=1, size=10,
        imports=["os", "src.config"], file_summary="The app module.",
    )
    store.upsert_file(
        "src/config.py",
        [_chunk("src/config.py", "read_env", "function",
                signature="def read_env()", summary="Read environment.")],
        file_hash="hash_cfg", mtime_ns=2, size=5,
        imports=[], file_summary="Config helpers.",
    )
    if not fts5:
        store._fts5_enabled = False
        store._drop_fts()
    return store


def test_wal_mode_and_counts(tmp_path):
    with IndexStore(tmp_path) as store:
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        _sample_store(tmp_path)
    # reopen and check stats via a fresh connection
    with IndexStore(tmp_path) as store:
        stats = store.stats()
        assert stats.file_count == 2
        assert stats.chunk_count == 4
        assert stats.schema_version == 1
        assert store.fts5_enabled is True


def test_list_and_file_meta(tmp_path):
    with _sample_store(tmp_path) as store:
        assert store.list_files() == ["src/app.py", "src/config.py"]
        meta = store.get_file_meta("src/app.py")
        assert meta is not None
        assert meta["hash"] == "hash_app"
        assert meta["mtime_ns"] == 1
        assert meta["size"] == 10
        assert meta["imports"] == ["os", "src.config"]
        assert meta["summary"] == "The app module."
        assert store.get_file_meta("nope.py") is None
        all_meta = store.get_all_file_meta()
        assert set(all_meta) == {"src/app.py", "src/config.py"}


def test_chunks_round_trip_and_lazy_source(tmp_path):
    with _sample_store(tmp_path) as store:
        chunks = store.get_chunks_for_file("src/app.py")
        assert [c.qualname for c in chunks] == ["module", "load_config",
                                                "Worker.run"]
        # source is never persisted: lazy hydration keeps it empty.
        assert all(c.source == "" for c in chunks)
        # list fields round-trip (lex is space-joined and split back).
        load_config = chunks[1]
        assert load_config.calls == ["read_env"]
        assert sorted(load_config.lex) == ["config", "env"]
        assert load_config.summary == "Reads the environment config."
        assert len(store.get_all_chunks()) == 4


def test_find_by_qualname_exact_suffix_and_members(tmp_path):
    with _sample_store(tmp_path) as store:
        exact = store.find_by_qualname("load_config")
        assert [c.qualname for c in exact] == ["load_config"]
        # case-insensitive
        assert store.find_by_qualname("LOAD_CONFIG")[0].qualname == "load_config"
        # dotted suffix (method name, indexed whole -> owning class via members)
        hits = store.find_by_qualname("run")
        assert any(c.qualname == "Worker.run" for c in hits)


def test_find_by_call_exact_qualified_first(tmp_path):
    with _sample_store(tmp_path) as store:
        bare = store.find_by_call("load_config")
        assert {c.qualname for c in bare} == {"Worker.run"}
        # unknown symbol -> empty
        assert store.find_by_call("nope") == []


def test_search_fts_returns_matching_chunks(tmp_path):
    with _sample_store(tmp_path) as store:
        hits = store.search_fts("config", limit=10)
        qualnames = {c.qualname for _s, c in hits}
        assert "load_config" in qualnames
        # file filter narrows the result set
        filtered = store.search_fts("config", limit=10, files={"src/config.py"})
        assert {c.qualname for _s, c in filtered} == {"read_env"}


def test_file_scores_fts(tmp_path):
    with _sample_store(tmp_path) as store:
        scores = store.file_scores_fts("config")
        assert "src/config.py" in scores
        assert "src/app.py" in scores


def test_forced_like_fallback(tmp_path):
    with _sample_store(tmp_path, fts5=False) as store:
        assert store.fts5_enabled is False
        hits = store.search_fts("config", limit=10)
        qualnames = {c.qualname for _s, c in hits}
        assert "load_config" in qualnames
        assert "read_env" in qualnames


def test_remove_file_cascades_to_chunks_and_calls(tmp_path):
    with _sample_store(tmp_path) as store:
        store.remove_file("src/app.py")
        assert store.stats().file_count == 1
        assert store.get_chunks_for_file("src/app.py") == []
        assert store.find_by_call("load_config") == []
        # the remaining file is untouched
        assert store.find_by_qualname("read_env")[0].file == "src/config.py"


def test_upsert_replaces_prior_chunks(tmp_path):
    with _sample_store(tmp_path) as store:
        store.upsert_file(
            "src/app.py",
            [_chunk("src/app.py", "new_fn", "function",
                    signature="def new_fn()")],
            file_hash="hash2", mtime_ns=9, size=3, imports=[],
        )
        chunks = store.get_chunks_for_file("src/app.py")
        assert [c.qualname for c in chunks] == ["new_fn"]
        assert store.stats().chunk_count == 2  # app: 1, config: 1


def test_redaction_before_persistence(tmp_path):
    store = IndexStore(tmp_path)
    try:
        store.upsert_file(
            "secrets.py",
            [_chunk("secrets.py", "key", "function",
                    summary='password = "hunter2hunter2hunter2"')],
            file_hash="h", mtime_ns=1, size=1, imports=[],
        )
        chunks = store.get_chunks_for_file("secrets.py")
        assert "hunter2" not in chunks[0].summary
        assert "[REDACTED]" in chunks[0].summary
    finally:
        store.close()


def test_close_releases_handles_before_cleanup(tmp_path):
    # A subdir keeps the fixture inside tmp_path; removing it after close
    # proves the .db / .db-wal / .db-shm handles are released (Windows-safe).
    proj = tmp_path / "proj"
    proj.mkdir()
    store = IndexStore(proj)
    store.upsert_file("a.py", [_chunk("a.py", "f", "function")],
                      file_hash="h", mtime_ns=1, size=1, imports=[])
    store.close()
    store.close()  # idempotent
    assert (proj / ".pedacito" / "index.db").exists()
    shutil.rmtree(proj)  # raises if any WAL/SHM handle is still open


def test_context_manager_closes(tmp_path):
    with IndexStore(tmp_path) as store:
        store.upsert_file("a.py", [_chunk("a.py", "f", "function")],
                          file_hash="h", mtime_ns=1, size=1, imports=[])
        assert store._closed is False
    assert store._closed is True


def test_index_save_writes_only_index_db_and_loads(tmp_path):
    cfg = Config()
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                    summarise=False, verbose=False)
    db = tmp_path / ".pedacito" / "index.db"
    assert db.exists()
    # The legacy JSON blob is retired: save() no longer writes index.json.
    assert not (tmp_path / ".pedacito" / "index.json").exists()
    loaded = index_mod.Index.load(tmp_path)
    assert loaded is not None
    assert loaded.find_symbol("f")[0].file == "a.py"
    loaded.close()


def test_legacy_index_json_triggers_upgrade_notice_and_rebuild(tmp_path, capsys):
    cfg = Config()
    # A pre-FTS5 project that only has index.json (no index.db) must not be
    # silently mis-read: load() emits the one-line upgrade notice and returns
    # None, and the caller rebuilds cleanly into index.db.
    (tmp_path / ".pedacito").mkdir(parents=True)
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / ".pedacito" / "index.json").write_text(
        '{"version": 2, "chunks": []}\n', encoding="utf-8")
    assert index_mod.Index.load(tmp_path) is None
    assert "legacy index.json detected" in capsys.readouterr().err
    # A clean rebuild persists only the SQLite store and loads back.
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    assert idx is not None
    assert (tmp_path / ".pedacito" / "index.db").exists()
    assert not (tmp_path / ".pedacito" / "index.json").exists()
    loaded = index_mod.Index.load(tmp_path)
    assert loaded is not None
    assert loaded.find_symbol("f")[0].file == "a.py"
    loaded.close()
