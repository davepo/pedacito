"""WP-9201.3 (9201-C1 + 9201-C2): real-boundary regression tests for:
(a) Lazy SQLite-backed Index.load() (no eager get_all_chunks()),
(b) IndexWatcher.poll_once() retry safety & bounded backoff,
(c) pdc files symlink / deleted-file phantom inventory (R6-NEW-04),
(d) FTS5 embedded NUL / control-char query sanitization (R6-NEW-05).
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli
from pedacito import index as index_mod
from pedacito import index_watcher
from pedacito.config import Config
from pedacito.index_store import IndexStore


def _build_populated_repo(root: Path, n_files: int = 12) -> index_mod.Index:
    for i in range(n_files):
        p = root / "pkg" / f"mod_{i}.py"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            f"def func_{i}(x):\n"
            f"    \"\"\"Helper {i} for lazy index.\"\"\"\n"
            f"    return x + {i}\n",
            encoding="utf-8",
        )
    (root / "README.md").write_text("# Notes\n\nOverview text.\n",
                                   encoding="utf-8")
    cfg = Config()
    return index_mod.build([str(root)], cfg, client=None, root=root,
                           summarise=False, verbose=False)


# --------------------------------------------------------------------------- #
# (a) Lazy SQLite-backed Index.load() parity & zero eager get_all_chunks()
# --------------------------------------------------------------------------- #
def test_lazy_index_load_skips_get_all_chunks_and_preserves_parity(
    tmp_path, monkeypatch
):
    fresh = _build_populated_repo(tmp_path, n_files=12)
    expected_files = list(fresh.files)
    expected_chunks = sorted(
        (c.file, c.qualname, c.start, c.end) for c in fresh.chunks
    )

    get_all_calls = 0
    orig_get_all = IndexStore.get_all_chunks

    def counting_get_all(self):
        nonlocal get_all_calls
        get_all_calls += 1
        return orig_get_all(self)

    monkeypatch.setattr(IndexStore, "get_all_chunks", counting_get_all)

    loaded = index_mod.Index.load(tmp_path)
    assert loaded is not None
    assert get_all_calls == 0, "Index.load() must not call get_all_chunks()"
    assert loaded.files == expected_files
    assert "README.md" in loaded.reference_files
    assert "pkg/mod_0.py" in loaded.code_files

    # FTS search & single-file chunks_for work without hydrating all chunks
    hits = loaded.search("func_3", limit=5)
    assert any(c.qualname == "func_3" and c.file == "pkg/mod_3.py"
               for _, c in hits)
    assert get_all_calls == 0

    per_file = loaded.chunks_for("pkg/mod_4.py")
    assert any(c.qualname == "func_4" for c in per_file)
    assert get_all_calls == 0

    # Incremental reindex works while lazy
    (tmp_path / "pkg" / "mod_5.py").write_text(
        "def func_5_updated(x):\n    return x * 5\n", encoding="utf-8"
    )
    index_mod.reindex_file(loaded, "pkg/mod_5.py", Config(), save=True)
    assert get_all_calls == 0
    assert any(c.qualname == "func_5_updated"
               for c in loaded.chunks_for("pkg/mod_5.py"))

    # Accessing .chunks lazily hydrates and matches a fresh rebuild
    rebuilt = index_mod.build([str(tmp_path)], Config(), client=None,
                              root=tmp_path, summarise=False, verbose=False)
    lazy_chunks = sorted(
        (c.file, c.qualname, c.start, c.end) for c in loaded.chunks
    )
    rebuilt_chunks = sorted(
        (c.file, c.qualname, c.start, c.end) for c in rebuilt.chunks
    )
    assert get_all_calls == 1
    assert lazy_chunks == rebuilt_chunks
    assert len(expected_chunks) > 0


# --------------------------------------------------------------------------- #
# (b) IndexWatcher retry safety on transient _reindex_file_into & _flush_batch
# --------------------------------------------------------------------------- #
def test_watcher_retries_after_transient_reindex_oserror(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("def old_sym():\n    return 1\n",
                                   encoding="utf-8")
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=0)
    w.poll_once(_sleep=lambda _s: None)  # baseline
    baseline_stat = w._before["a.py"]

    (tmp_path / "a.py").write_text("def new_sym():\n    return 2\n",
                                   encoding="utf-8")
    orig_reindex = index_mod._reindex_file_into
    fail_once = {"fail": True}

    def flaky_reindex(index, rel, c):
        if rel == "a.py" and fail_once["fail"]:
            fail_once["fail"] = False
            raise OSError("transient read lock")
        return orig_reindex(index, rel, c)

    monkeypatch.setattr(index_mod, "_reindex_file_into", flaky_reindex)

    r1 = w.poll_once(_sleep=lambda _s: None)
    assert r1.modified == ("a.py",)
    # Baseline must NOT advance on failed reindex
    assert w._before["a.py"] == baseline_stat
    assert "a.py" in w._retry_queue

    # Next poll without touching a.py retries and persists to SQLite
    r2 = w.poll_once(_sleep=lambda _s: None)
    assert r2.modified == ("a.py",)
    assert w._before["a.py"] != baseline_stat
    assert "a.py" not in w._retry_queue
    with IndexStore(tmp_path, read_only=True) as store:
        names = {c.qualname for c in store.get_chunks_for_file("a.py")}
        assert "new_sym" in names


def test_watcher_retries_after_transient_flush_batch_failure(
    tmp_path, monkeypatch
):
    (tmp_path / "d.py").write_text("def d_old():\n    return 1\n",
                                   encoding="utf-8")
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=0)
    w.poll_once(_sleep=lambda _s: None)  # baseline
    baseline_stat = w._before["d.py"]

    (tmp_path / "d.py").write_text("def d_new():\n    return 2\n",
                                   encoding="utf-8")
    orig_flush = index_watcher._flush_batch
    fail_once = {"fail": True}

    def flaky_flush(store, removed, records):
        if fail_once["fail"]:
            fail_once["fail"] = False
            raise sqlite3.OperationalError("attempt to write a readonly database")
        return orig_flush(store, removed, records)

    monkeypatch.setattr(index_watcher, "_flush_batch", flaky_flush)

    r1 = w.poll_once(_sleep=lambda _s: None)
    assert r1.modified == ("d.py",)
    # Baseline must NOT advance when SQLite persistence fails
    assert w._before["d.py"] == baseline_stat
    assert "d.py" in w._retry_queue
    with IndexStore(tmp_path, read_only=True) as store:
        names = {c.qualname for c in store.get_chunks_for_file("d.py")}
        assert "d_old" in names and "d_new" not in names

    # Next poll retries and persists d_new cleanly to SQLite
    r2 = w.poll_once(_sleep=lambda _s: None)
    assert r2.modified == ("d.py",)
    assert w._before["d.py"] != baseline_stat
    assert "d.py" not in w._retry_queue
    with IndexStore(tmp_path, read_only=True) as store:
        names = {c.qualname for c in store.get_chunks_for_file("d.py")}
        assert "d_new" in names


def test_watcher_retry_bounded_backoff_skips_until_due(tmp_path, monkeypatch):
    (tmp_path / "b.py").write_text("def b0():\n    return 0\n",
                                   encoding="utf-8")
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    now = {"t": 100.0}
    w = index_watcher.IndexWatcher(
        idx, cfg, debounce_ms=0, retry_backoff_s=1.0, max_retry_backoff_s=4.0
    )
    w.poll_once(_sleep=lambda _s: None, _clock=lambda: now["t"])  # baseline

    (tmp_path / "b.py").write_text("def b1():\n    return 1\n",
                                   encoding="utf-8")
    attempts = {"count": 0}

    def always_fail(index, rel, c):
        attempts["count"] += 1
        raise OSError("locked")

    monkeypatch.setattr(index_mod, "_reindex_file_into", always_fail)

    # Attempt 1 fails -> immediate retry allowed on next poll (delay 0)
    w.poll_once(_sleep=lambda _s: None, _clock=lambda: now["t"])
    assert attempts["count"] == 1
    # Attempt 2 fails -> backoff 1.0s
    w.poll_once(_sleep=lambda _s: None, _clock=lambda: now["t"])
    assert attempts["count"] == 2
    # Poll at +0.2s -> skipped due to backoff
    now["t"] += 0.2
    w.poll_once(_sleep=lambda _s: None, _clock=lambda: now["t"])
    assert attempts["count"] == 2
    # Poll at +1.0s -> due again
    now["t"] += 1.0
    w.poll_once(_sleep=lambda _s: None, _clock=lambda: now["t"])
    assert attempts["count"] == 3


# --------------------------------------------------------------------------- #
# (c) pdc files symlink & deleted-file phantom inventory (R6-NEW-04)
# --------------------------------------------------------------------------- #
def test_pdc_files_no_symlink_duplicates_or_deleted_phantoms(
    tmp_path, monkeypatch, capsys
):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("outside\n", encoding="utf-8")

    (repo / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (repo / "gone.py").write_text("def gone():\n    return 2\n", encoding="utf-8")
    (repo / "notes.md").write_text("# Notes\n", encoding="utf-8")
    (repo / "link_to_app.py").symlink_to(repo / "app.py")
    (repo / "escape_link.txt").symlink_to(outside)

    monkeypatch.chdir(repo)
    assert cli.main(["index", str(repo), "--no-summaries"]) == 0
    capsys.readouterr()

    # Delete gone.py after indexing so index.db has a stale deleted entry
    (repo / "gone.py").unlink()

    rc = cli.main(["files", str(repo)])
    cap = capsys.readouterr()
    assert rc == 0
    out_lines = [ln.strip() for ln in cap.out.splitlines() if ln.strip()]
    # app.py must appear exactly once, never duplicated by link_to_app.py
    assert out_lines.count("code  app.py") == 1
    assert "gone.py" not in cap.out
    assert "1 code + 1 reference indexed" in cap.err
    assert "symlink -> app.py" in cap.err
    assert "symlink outside root" in cap.err


# --------------------------------------------------------------------------- #
# (d) FTS5 query with embedded NUL / control chars never crashes (R6-NEW-05)
# --------------------------------------------------------------------------- #
def test_fts5_search_sanitizes_embedded_nul_and_control_chars(tmp_path):
    (tmp_path / "sample.py").write_text(
        "def foo_bar():\n    return 'hello'\n", encoding="utf-8"
    )
    index_mod.build([str(tmp_path)], Config(), client=None, root=tmp_path,
                    summarise=False, verbose=False)

    with IndexStore(tmp_path, read_only=True) as store:
        assert store.search_fts("\x00") == []
        assert store.search_fts("\x00\n\t\x7f") == []
        res = store.search_fts("foo\x00bar")
        assert isinstance(res, list)
        # Normal query still works after hostile queries
        hits = store.search_fts("foo_bar")
        assert any(c.qualname == "foo_bar" for _, c in hits)
