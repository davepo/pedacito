"""WP-9101 (task 1C): incremental refresh, lock release, and watcher batching.

Covers the observable behaviour of the incremental-save work:

* ``cli._refresh`` reconciles an already-indexed project against disk using
  ``Index.save_files`` (never a full ``Index.save`` rewrite) and reaches exact
  parity with a clean full rebuild after adds, edits, renames, deletes,
  stat-only touches and ``.gitignore`` rule changes;
* ``Index.save`` releases ``Index._lock`` before SQLite I/O, so a concurrent
  reader (``/api/state``, ``find_symbol``) never blocks on disk writes;
* ``multi_repo.find_symbol`` answers from the already-loaded indexes and does
  not re-run ``index_all`` when nothing is dirty;
* ``IndexWatcher`` caches ``Matcher.from_files`` by ignore-file stat and
  flushes deletes + upserts in a single ``BEGIN IMMEDIATE`` transaction.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import index as index_mod
from pedacito import index_store
from pedacito import index_watcher
from pedacito.cli import common as cli_common
from pedacito.config import Config
from pedacito.gui.core import State
from pedacito.index_store import IndexStore
from pedacito.multi_repo import MultiRepoWorkspace
from pedacito.select import Matcher


def _project(root: Path, files: dict[str, str]):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    return index_mod.build([str(root)], cfg, client=None, root=root,
                           summarise=False, verbose=False), cfg


def _args(root: Path) -> SimpleNamespace:
    return SimpleNamespace(paths=[str(root)], no_gitignore=False,
                           exclude=[], include=[])


def _signature(idx):
    """Everything a clean rebuild must reproduce for an equal in-memory index."""
    return (
        sorted(idx.files),
        {rel: idx.file_hashes.get(rel) for rel in idx.files},
        {rel: tuple(idx.file_stats.get(rel) or [0, 0]) for rel in idx.files},
        sorted((c.file, c.qualname, c.kind) for c in idx.chunks),
    )


# ---------------------------------------------------------------------------
# 1. _refresh parity + incremental save_files (no full rewrite)
# ---------------------------------------------------------------------------

def test_refresh_parity_with_clean_rebuild_and_incremental_save(tmp_path):
    (tmp_path / ".gitignore").write_text("gen/\n", encoding="utf-8")
    idx, cfg = _project(tmp_path, {
        "a.py": "def a():\n    return 1\n",
        "b.py": "def b():\n    return 2\n",
        "c.py": "def c():\n    return 3\n",
        "keep.py": "def keep():\n    return 4\n",
        "ignored_me.py": "def gone():\n    return 5\n",
        "untouched.py": "def untouched():\n    return 6\n",
    })

    # Mutate the tree: modify, rename, delete, add, stat-touch, ignore.
    (tmp_path / "a.py").write_text("def a():\n    return 11\n\ndef a2():\n    return 12\n",
                                   encoding="utf-8")            # modify
    (tmp_path / "b.py").unlink()                                # rename away ...
    (tmp_path / "renamed.py").write_text("def b():\n    return 22\n",
                                         encoding="utf-8")      # ... and in
    (tmp_path / "c.py").unlink()                                # delete
    (tmp_path / "new.py").write_text("def new():\n    return 6\n",
                                     encoding="utf-8")          # add
    future = os.path.getmtime(tmp_path / "keep.py") + 10
    os.utime(tmp_path / "keep.py", (future, future))            # stat-only touch
    (tmp_path / ".gitignore").write_text("gen/\nignored_me.py\n",
                                         encoding="utf-8")      # ignore change

    # Track which persistence call _refresh makes.
    save_calls: list = []
    save_files_calls: list = []
    orig_save = idx.save
    orig_save_files = idx.save_files
    idx.save = lambda: save_calls.append(1) or orig_save()
    idx.save_files = lambda rels: (save_files_calls.append(sorted(rels)),
                                   orig_save_files(rels))[1]

    refreshed = cli_common._refresh(idx, _args(tmp_path), cfg, tmp_path,
                                    verbose=False)

    # ZERO full rewrite: save_files() called exactly once, save() never.
    assert save_calls == []
    assert len(save_files_calls) == 1
    written = save_files_calls[0]
    assert "renamed.py" in written and "new.py" in written
    assert "b.py" in written and "c.py" in written           # removals
    assert "keep.py" in written                              # stat-only refresh
    assert "ignored_me.py" in written                        # now-ignored
    assert "untouched.py" not in written                     # untouched skipped

    # Exact parity with a clean full rebuild of the same disk state.
    clean = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                            summarise=False, verbose=False)
    assert _signature(refreshed) == _signature(clean)

    # And the persisted store agrees after a reload.
    reloaded = index_mod.Index.load(tmp_path)
    assert reloaded is not None
    assert sorted(reloaded.files) == sorted(clean.files)
    assert {c.qualname for c in reloaded.chunks} == \
        {c.qualname for c in clean.chunks}


def test_refresh_noop_never_calls_save(tmp_path):
    idx, cfg = _project(tmp_path, {"a.py": "def f():\n    return 1\n"})
    save_calls: list = []
    save_files_calls: list = []
    idx.save = lambda: save_calls.append(1)
    idx.save_files = lambda rels: save_files_calls.append(sorted(rels))
    cli_common._refresh(idx, _args(tmp_path), cfg, tmp_path, verbose=False)
    assert save_calls == []
    assert save_files_calls == []          # nothing changed -> no I/O at all


# ---------------------------------------------------------------------------
# 2. Index.save releases Index._lock during SQLite I/O
# ---------------------------------------------------------------------------

def test_save_releases_lock_during_sqlite_io(tmp_path, monkeypatch):
    idx, _cfg = _project(tmp_path, {
        f"f{i}.py": f"def fn{i}():\n    return {i}\n" for i in range(5)
    })
    entered = threading.Event()
    release = threading.Event()
    orig = IndexStore.upsert_files_batch

    def slow_upsert(self, records, cancel_event=None):
        entered.set()                       # we are now in the store write
        assert release.wait(timeout=10)
        return orig(self, records, cancel_event=cancel_event)

    monkeypatch.setattr(IndexStore, "upsert_files_batch", slow_upsert)

    result: dict = {}
    t = threading.Thread(target=lambda: result.setdefault("path", idx.save()))
    t.start()
    assert entered.wait(timeout=10)         # save() is inside the SQLite write

    # A concurrent reader must acquire Index._lock immediately: save() released
    # it before the store I/O, so this only succeeds if the lock is free.
    acquired = threading.Event()

    def reader():
        with idx._lock:
            acquired.set()

    rt = threading.Thread(target=reader)
    rt.start()
    assert acquired.wait(timeout=2)
    rt.join(timeout=5)

    release.set()
    t.join(timeout=10)
    assert result.get("path")


# ---------------------------------------------------------------------------
# 3. multi_repo.find_symbol does not re-run index_all when clean
# ---------------------------------------------------------------------------

def test_find_symbol_uses_cached_indexes(tmp_path, monkeypatch):
    root = tmp_path / "app"
    (root / "app").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname="app"\n',
                                         encoding="utf-8")
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "main.py").write_text("def compute():\n    return 1\n",
                                          encoding="utf-8")
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    ws = MultiRepoWorkspace.discover(root, Config())
    try:
        ws.index_all()                      # load + reconcile once
        monkeypatch.setattr(
            ws, "index_all",
            lambda **k: (_ for _ in ()).throw(
                AssertionError("find_symbol must not call index_all()")))
        hits = ws.find_symbol("compute")
        assert any(key.endswith("main.py") for key, _chunk in hits)
    finally:
        ws.close()


# ---------------------------------------------------------------------------
# 4. IndexWatcher caches Matcher by ignore-file stat
# ---------------------------------------------------------------------------

def test_index_watcher_caches_matcher_by_ignore_stat(tmp_path, monkeypatch):
    (tmp_path / ".gitignore").write_text("gen/\n", encoding="utf-8")
    idx, cfg = _project(tmp_path, {"a.py": "def f():\n    return 1\n"})

    calls = {"n": 0}
    orig = Matcher.from_files

    def counting(cls, root, names=(".pedacitoignore", ".gitignore")):
        calls["n"] += 1
        return orig(root, names=names)

    monkeypatch.setattr(Matcher, "from_files", classmethod(counting))

    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=0)
    w.poll_once(_sleep=lambda _s: None)     # baseline: builds the matcher
    assert calls["n"] == 1
    w.poll_once(_sleep=lambda _s: None)     # unchanged tree -> cached
    assert calls["n"] == 1
    # Changing the ignore file invalidates the cache.
    p = tmp_path / ".gitignore"
    p.write_text(p.read_text(encoding="utf-8") + "extra/\n", encoding="utf-8")
    w.poll_once(_sleep=lambda _s: None)
    assert calls["n"] == 2


# ---------------------------------------------------------------------------
# 5. IndexWatcher flushes deletes + upserts in one transaction
# ---------------------------------------------------------------------------

def test_index_watcher_batches_deletes_and_upserts_in_one_transaction(tmp_path):
    idx, cfg = _project(tmp_path, {
        "a.py": "def f():\n    return 1\n",
        "b.py": "def g():\n    return 2\n",
    })
    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=0)
    w.poll_once(_sleep=lambda _s: None)     # baseline

    (tmp_path / "a.py").write_text("def new_thing():\n    return 9\n",
                                   encoding="utf-8")
    (tmp_path / "c.py").write_text("def added_fn():\n    return 3\n",
                                   encoding="utf-8")
    (tmp_path / "b.py").unlink()

    txn_calls = {"n": 0}
    real = IndexStore

    class CountingStore(real):
        def write_transaction(self):
            txn_calls["n"] += 1
            return super().write_transaction()

    r = w.poll_once(_sleep=lambda _s: None, _store_factory=CountingStore)
    assert r.added == ("c.py",)
    assert r.modified == ("a.py",)
    assert r.removed == ("b.py",)

    # Deletes + upserts were written in a single BEGIN IMMEDIATE transaction.
    assert txn_calls["n"] == 1

    # And the store reflects the exact outcome.
    with real(tmp_path) as store:
        assert store.list_files() == ["a.py", "c.py"]
        assert {c.qualname for c in store.get_chunks_for_file("a.py")} == \
            {"new_thing"}
        assert {c.qualname for c in store.get_chunks_for_file("c.py")} == \
            {"added_fn"}


# ---------------------------------------------------------------------------
# 6. Gate G repair regressions (1C): reindex_written, extensionless
#    extra_extensions, and auto-migration on open.
# ---------------------------------------------------------------------------

def test_reindex_written_accepts_review_without_active_job(tmp_path):
    idx, cfg = _project(tmp_path, {"keep.py": "def keep():\n    return 1\n"})
    (tmp_path / "keep.py").write_text("def keep():\n    return 42\n",
                                      encoding="utf-8")

    state = State(load_global_threads=False)
    state.root = tmp_path
    state.idx = idx
    state.cfg = cfg
    state.job = None

    # Before the fix this raised AttributeError: module 'pedacito.index'
    # has no attribute 'save_files'.
    state.reindex_written(["keep.py"])

    assert state.index_gen == 1
    # The edited file was actually re-chunked in place ...
    assert idx.file_hashes["keep.py"] == index_mod.file_hash(tmp_path / "keep.py")
    # ... and persisted, so a reload sees the new content.
    reloaded = index_mod.Index.load(tmp_path)
    assert reloaded is not None
    assert reloaded.file_hashes["keep.py"] == index_mod.file_hash(
        tmp_path / "keep.py")


def test_refresh_preserves_extensionless_extra_extensions(tmp_path):
    (tmp_path / "Justfile").write_text("default:\n\techo hi\n",
                                       encoding="utf-8")
    (tmp_path / "a.py").write_text("def f():\n    return 1\n",
                                    encoding="utf-8")
    cfg = Config()
    cfg.extra_extensions = ("Justfile",)
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    assert "Justfile" in idx.files
    assert "a.py" in idx.files

    cli_common._refresh(idx, _args(tmp_path), cfg, tmp_path, verbose=False)

    # An incremental refresh must NOT drop the extensionless extra extension.
    assert "Justfile" in idx.files
    assert "a.py" in idx.files
    reloaded = index_mod.Index.load(tmp_path)
    assert reloaded is not None and "Justfile" in reloaded.files


def _legacy_json_workspace(root: Path) -> Path:
    """A v0.2.0-v0.5.4 style workspace holding only a legacy ``index.json``."""
    py = root / "src" / "calc.py"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text("def add_numbers(a, b):\n    return a + b\n",
                  encoding="utf-8")
    payload = {
        "version": 1,
        "root": str(root),
        "file_summaries": {"src/calc.py": "Legacy summary."},
        "file_hashes": {"src/calc.py": index_mod.file_hash(py)},
        "file_stats": {},
        "file_imports": {"src/calc.py": []},
        "chunks": [],
    }
    p = root / ".pedacito" / "index.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload), encoding="utf-8")
    return root


def test_open_legacy_json_workspace_auto_migrates_and_is_idempotent(
    tmp_path, monkeypatch
):
    # Keep migration's user-level reads (config, calibration cards) inside tmp.
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "home" / "config.toml")
    root = _legacy_json_workspace(tmp_path / "proj")
    args = _args(root)
    cfg = Config()

    idx = cli_common._get_index(args, cfg, None, rebuild=False,
                                summarise=False)

    # Opening the legacy JSON-only project migrated it automatically.
    assert (root / ".pedacito" / "index.db").is_file()
    assert not (root / ".pedacito" / "index.json").exists()
    assert idx is not None and "src/calc.py" in idx.files

    # Second open is a clean, idempotent no-op.
    idx2 = cli_common._get_index(args, cfg, None, rebuild=False,
                                 summarise=False)
    assert idx2 is not None and "src/calc.py" in idx2.files
    assert not (root / ".pedacito" / "index.json").exists()
    assert (root / ".pedacito" / "index.db").is_file()
