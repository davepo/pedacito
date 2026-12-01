"""WP-6001: debounced incremental AST watcher (``pedacito/index_watcher.py``).

Verifies the snapshot diff classification, the first-poll baseline behaviour,
and that added / modified / removed files are re-chunked and upserted into the
SQLite store without a full rebuild.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito import index_watcher
from pedacito.config import Config
from pedacito.index_store import IndexStore


def _project(root: Path, files: dict[str, str]):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    return index_mod.build(["."], cfg, client=None, root=root,
                           summarise=False, verbose=False), cfg


def test_indexable_patterns_cover_python():
    cfg = Config()
    patterns = index_watcher._indexable_patterns(cfg)
    assert "*.py" in patterns


def test_classify_added_modified_removed():
    before = {"a.py": (1, 10), "b.py": (2, 20), "c.py": (3, 30)}
    after = {"a.py": (1, 10), "b.py": (22, 20), "d.py": (4, 40)}
    added, modified, removed = index_watcher._classify(before, after)
    assert added == ("d.py",)
    assert modified == ("b.py",)
    assert removed == ("c.py",)


def test_first_poll_only_records_baseline(tmp_path):
    idx, cfg = _project(tmp_path, {"a.py": "def f():\n    return 1\n"})
    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=0)
    r = w.poll_once(_sleep=lambda _s: None)
    assert r.added == () and r.modified == () and r.removed == ()
    assert r.elapsed_ms >= 0.0


def test_poll_once_applies_incremental_changes(tmp_path):
    idx, cfg = _project(tmp_path, {
        "a.py": "def f():\n    return 1\n",
        "b.py": "def g():\n    return 2\n",
    })
    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=0)
    w.poll_once(_sleep=lambda _s: None)  # baseline

    # modify a.py, add c.py, remove b.py
    (tmp_path / "a.py").write_text("def new_thing():\n    return 9\n",
                                   encoding="utf-8")
    (tmp_path / "c.py").write_text("def added_fn():\n    return 3\n",
                                   encoding="utf-8")
    (tmp_path / "b.py").unlink()

    r = w.poll_once(_sleep=lambda _s: None)
    assert r.added == ("c.py",)
    assert r.modified == ("a.py",)
    assert r.removed == ("b.py",)

    # in-memory Index reflects the change
    assert idx.find_symbol("new_thing")[0].file == "a.py"
    assert idx.find_symbol("added_fn")[0].file == "c.py"
    assert "b.py" not in idx.files

    # the SQLite store was updated incrementally too
    with IndexStore(tmp_path) as store:
        assert store.list_files() == ["a.py", "c.py"]
        assert {c.qualname for _s, c in store.search_fts("added")} == {"added_fn"}


def test_start_and_stop_lifecycle(tmp_path):
    idx, cfg = _project(tmp_path, {"a.py": "def f():\n    return 1\n"})
    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=10)
    w.start()
    assert w._thread is not None and w._thread.is_alive()
    w.stop(timeout=2.0)
    assert w._thread is None
