"""WP-8102: concurrency isolation & index reliability.

Covers the eight work packages of WP-8102:

  1. Worktree subagent `child.idx` re-rooting (parallel `general` workers never
     touch the parent project's Index).
  2. `Index` thread-safety under an internal `threading.RLock`.
  3. GUI per-job `LLMClient` isolation (`cancel_event` / `cfg` /
     `stream_callback`).
  4. Cross-process checkpoint lock around `create_checkpoint` / `_set_head` /
     `restore_checkpoint`.
  5. Atomic `semantic` `embeddings.json` writes.
  6. `IndexWatcher` skips SQLite stat upserts on failed reindexes.
  7. `index.build()` skips `OSError` / `UnicodeError`.
  8. SQLite `PRAGMA user_version` + FTS5 backfill on a non-empty DB.
  9. Batched `reindex_files` saving once.
 10. Bounded / evicted global caches.
 11. `EventLog` retry/backoff + single stderr warning.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events as events_mod  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import index_watcher  # noqa: E402
from pedacito import semantic  # noqa: E402
from pedacito import session_ctx, subagent  # noqa: E402
from pedacito.chunker import Chunk  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.index_store import INDEX_DB_USER_VERSION, IndexStore  # noqa: E402


def _chunk(file, qualname, kind="function", *, calls=(), members=(),
           start=1, end=1, sha="s"):
    return Chunk(file=file, qualname=qualname, kind=kind, start=start,
                 end=end, calls=list(calls), members=list(members), sha=sha)


# --------------------------------------------------------------------------- #
# 1. worktree subagent index re-rooting
# --------------------------------------------------------------------------- #
def test_re_root_index_clones_and_reroots(tmp_path):
    src = tmp_path / "src"
    wt = tmp_path / "wt"
    src.mkdir()
    wt.mkdir()
    parent = index_mod.Index(
        src,
        [_chunk("a.py", "f"), _chunk("b.py", "g", kind="class")],
        {"a.py": "sum"},
        {"a.py": "h1"},
        {"a.py": [1, 2]},
        {"a.py": ["os"]},
    )
    clone = subagent._re_root_index(parent, wt)
    assert clone is not parent
    assert clone.root == wt
    assert {c.file for c in clone.chunks} == {"a.py", "b.py"}
    assert clone.file_summaries == {"a.py": "sum"}
    assert clone.file_hashes == {"a.py": "h1"}
    assert clone.file_stats == {"a.py": [1, 2]}
    assert clone.file_imports == {"a.py": ["os"]}
    # isolation: mutating the clone never touches the parent
    clone.forget("a.py")
    assert "a.py" in parent.files
    assert "a.py" not in clone.files


def test_re_root_index_none_index_yields_empty(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    clone = subagent._re_root_index(None, wt)
    assert clone is not None
    assert clone.root == wt
    assert clone.chunks == []
    assert clone.files == []


def _git_repo(root: Path) -> bool:
    if not shutil.which("git"):
        return False
    (root / "README.md").write_text("init\n", encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    for cmd in (["git", "init"],
                ["git", "config", "user.email", "t@example.com"],
                ["git", "config", "user.name", "t"],
                ["git", "add", "."],
                ["git", "commit", "-m", "init"]):
        result = subprocess.run(cmd, cwd=str(root), shell=False,
                                capture_output=True, text=True,
                                encoding="utf-8", env=env)
        if result.returncode != 0:
            return False
    return True


def test_general_worker_reroots_index_onto_worktree(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    if not _git_repo(root):
        pytest.skip("git is not available")
    cfg = Config()
    parent = session_ctx.SessionContext(root=root, cfg=cfg, mode="interactive")
    parent.idx = index_mod.Index(root, [_chunk("a.py", "f")])
    seen: dict = {}

    def runner(ctx, spec):
        seen["ctx_root"] = ctx.root
        seen["idx_root"] = ctx.idx.root
        seen["same"] = ctx.idx is parent.idx
        return subagent.SubagentOutcome(spec.role, ctx.session_id, True, "ok", [])

    subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "write", ("src/",))],
        runner=runner)
    assert seen["same"] is False
    assert seen["idx_root"] == seen["ctx_root"]


# --------------------------------------------------------------------------- #
# 2. Index thread-safety under RLock
# --------------------------------------------------------------------------- #
def test_index_concurrent_reads_and_mutations(tmp_path):
    root = tmp_path
    (root / "stable.py").write_text("def stable_fn():\n    return 1\n",
                                    encoding="utf-8")
    idx = index_mod.build([str(root)], Config(), client=None, root=root,
                          summarise=False, verbose=False)
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def mutate(i):
        try:
            barrier.wait()
            rel = f"f{i}.py"
            for _ in range(40):
                idx.replace_file(rel, [_chunk(rel, f"fn{i}", sha=f"s{i}")])
                idx.forget(rel)
        except BaseException as e:  # noqa: BLE001 - collect any corruption
            errors.append(e)

    def read():
        try:
            barrier.wait()
            for _ in range(120):
                idx.find_symbol("stable_fn")
                idx.callers_of("stable_fn")
                idx.files
                idx.in_file("stable.py")
                idx.code_files
                idx.is_reference("stable.py")
                idx.resolve_file("stable.py")
                idx.bm25
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=mutate, args=(i,)) for i in range(5)]
    threads += [threading.Thread(target=read) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    # the stable file survived the concurrent churn intact
    hits = idx.find_symbol("stable_fn")
    assert hits and hits[0].file == "stable.py"


# --------------------------------------------------------------------------- #
# 3. GUI per-job LLMClient isolation
# --------------------------------------------------------------------------- #
class _FakeClient:
    def __init__(self, cfg=None):
        self.cfg = cfg
        self.stats = {"calls": 0}
        self.cache_metrics = {}
        self.stream_callback = None
        self.echo_stream = True
        self.site = ""
        self._cancel = threading.Event()
        self._active_response = None
        self._active_reservation = None
        self.cancel_event = None
        self.on_call = None
        self.on_start = None
        self.on_stream = None
        self.on_stream_event = None


def test_isolated_client_does_not_clobber_shared_fields():
    from pedacito.gui.jobs import _isolated_client

    shared = _FakeClient(cfg=object())
    c1 = _isolated_client(shared)
    c2 = _isolated_client(shared)
    assert c1 is not shared and c2 is not shared and c1 is not c2

    # cancel_event isolated
    ev1, ev2 = threading.Event(), threading.Event()
    c1.cancel_event = ev1
    c2.cancel_event = ev2
    assert shared.cancel_event is None
    assert c1.cancel_event is ev1 and c2.cancel_event is ev2

    # cfg isolated
    cfg1, cfg2 = object(), object()
    c1.cfg = cfg1
    c2.cfg = cfg2
    assert shared.cfg is not cfg1 and shared.cfg is not cfg2

    # stream_callback isolated
    cb1, cb2 = (lambda _d: None), (lambda _d: None)
    c1.stream_callback = cb1
    c2.stream_callback = cb2
    assert shared.stream_callback is None

    # own cancellation token and usage stats (a Stop on one tab cannot leak)
    assert c1._cancel is not shared._cancel and c2._cancel is not shared._cancel
    c1._cancel.set()
    assert not shared._cancel.is_set() and not c2._cancel.is_set()
    assert c1.stats is not shared.stats
    c1.stats["calls"] = 99
    assert shared.stats["calls"] == 0


# --------------------------------------------------------------------------- #
# 4. cross-process checkpoint lock (F2: never contends with run.lock)
# --------------------------------------------------------------------------- #
def test_checkpoint_ops_succeed_while_exclusive_run_lock_held(tmp_path):
    from pedacito import checkpoints, workspace

    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    # An active GUI job holds the project run.lock EXCLUSIVELY for its whole
    # run; a checkpoint created mid-job must not raise ProjectBusy.
    workspace.acquire_lock(tmp_path)
    try:
        cp = checkpoints.create_checkpoint(tmp_path, "base")
        assert cp["id"]
        checkpoints._set_head(tmp_path, cp["id"])
        (tmp_path / "a.py").write_text("def g():\n    return 2\n", encoding="utf-8")
        result = checkpoints.restore_checkpoint(tmp_path, cp["id"])
        assert result.get("ok") is True
    finally:
        workspace.release_lock(tmp_path)
    # The dedicated lock file lives inside .pedacito/checkpoints/ (never the
    # snapshot tree) and is what serialised the index read-modify-write.
    assert (tmp_path / ".pedacito" / "checkpoints" / "index.lock").exists()


def test_checkpoint_ops_do_not_touch_run_lock(tmp_path, monkeypatch):
    from pedacito import checkpoints, workspace

    called: list[str] = []
    monkeypatch.setattr(
        workspace, "acquire_lock",
        lambda *a, **k: called.append("acquire"))
    monkeypatch.setattr(
        workspace, "release_lock",
        lambda *a, **k: called.append("release"))
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    checkpoints.create_checkpoint(tmp_path, "base")
    assert called == []          # checkpointing no longer contends on run.lock


# --------------------------------------------------------------------------- #
# 5. atomic semantic embeddings.json
# --------------------------------------------------------------------------- #
def test_semantic_embeddings_atomic_write_round_trip(tmp_path):
    semantic._save_cache(tmp_path, "m1", {"s1": [0.1, 0.2]})
    p = tmp_path / ".pedacito" / "embeddings.json"
    assert p.exists()
    raw = json.loads(p.read_text(encoding="utf-8"))
    assert raw["model"] == "m1"
    assert raw["vectors"]["s1"] == [0.1, 0.2]
    assert semantic._load_cache(tmp_path, "m1") == {"s1": [0.1, 0.2]}
    assert semantic._load_cache(tmp_path, "m2") == {}


def test_semantic_embeddings_concurrent_writes_never_torn(tmp_path):
    def writer(i):
        for _ in range(25):
            semantic._save_cache(tmp_path, f"m{i}", {f"v{i}": [float(i)]})

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    p = tmp_path / ".pedacito" / "embeddings.json"
    data = json.loads(p.read_text(encoding="utf-8"))  # never torn JSON
    assert "model" in data and "vectors" in data


# --------------------------------------------------------------------------- #
# 6. IndexWatcher skips stat upsert on failed reindex
# --------------------------------------------------------------------------- #
def test_watcher_skips_stat_upsert_on_failed_reindex(tmp_path):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    old_hash = idx.file_hashes["a.py"]
    w = index_watcher.IndexWatcher(idx, cfg, debounce_ms=0)
    w.poll_once(_sleep=lambda _s: None)  # baseline

    # A modified file that now fails to parse must NOT be upserted as fresh.
    (tmp_path / "a.py").write_text("def f(:\n    return 1\n", encoding="utf-8")
    r = w.poll_once(_sleep=lambda _s: None)
    assert r.modified == ("a.py",)
    # in-memory index left stale
    assert idx.find_symbol("f")[0].file == "a.py"
    with IndexStore(tmp_path) as store:
        meta = store.get_file_meta("a.py")
        assert meta is not None
        # stale chunks were never persisted as fresh
        assert meta["hash"] == old_hash


# --------------------------------------------------------------------------- #
# 7. index.build() skips OSError / UnicodeError
# --------------------------------------------------------------------------- #
def test_build_skips_oserror_and_unicodeerror(tmp_path, monkeypatch):
    (tmp_path / "good.py").write_text("def good():\n    return 1\n",
                                      encoding="utf-8")
    (tmp_path / "locked.py").write_text("def locked():\n    return 2\n",
                                        encoding="utf-8")
    (tmp_path / "badenc.py").write_text("def badenc():\n    return 3\n",
                                        encoding="utf-8")
    orig = index_mod._chunk_with_imports

    def fake(rel, path, cfg, raw=None):
        if rel == "locked.py":
            raise OSError("sharing violation")
        if rel == "badenc.py":
            raise UnicodeError("undecodable bytes")
        return orig(rel, path, cfg, raw=raw)

    monkeypatch.setattr(index_mod, "_chunk_with_imports", fake)
    idx = index_mod.build([str(tmp_path)], Config(), client=None,
                          root=tmp_path, summarise=False, verbose=False)
    files = set(idx.files)
    assert "good.py" in files
    assert "locked.py" not in files
    assert "badenc.py" not in files


# --------------------------------------------------------------------------- #
# 8. SQLite PRAGMA user_version + FTS5 backfill on non-empty DB
# --------------------------------------------------------------------------- #
def test_fts5_backfill_and_user_version_on_reopen(tmp_path):
    # Simulate a pre-FTS5 build: chunks written with FTS5 disabled.
    s = IndexStore(tmp_path)
    s._fts5_enabled = False
    s._drop_fts()
    s.upsert_file("a.py", [_chunk("a.py", "alpha_fn")], file_hash="h",
                  mtime_ns=1, size=1, imports=[])
    s.close()

    with IndexStore(tmp_path) as store:
        assert store.fts5_enabled is True
        # the pre-existing row became searchable immediately
        assert {c.qualname for _s, c in store.search_fts("alpha")} == {"alpha_fn"}
        uv = store._conn.execute("PRAGMA user_version").fetchone()[0]
        assert uv == INDEX_DB_USER_VERSION


# --------------------------------------------------------------------------- #
# 9. batched reindex_files saves once
# --------------------------------------------------------------------------- #
def test_reindex_files_saves_once(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def g():\n    return 2\n", encoding="utf-8")
    cfg = Config()
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)
    saves: list[int] = []
    orig_save = idx.save
    monkeypatch.setattr(idx, "save", lambda: saves.append(1) or orig_save())

    (tmp_path / "a.py").write_text("def f2():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def g2():\n    return 2\n", encoding="utf-8")
    idx = index_mod.reindex_files(idx, ["a.py", "b.py"], cfg)

    assert len(saves) == 1
    assert idx.find_symbol("f2")[0].file == "a.py"
    assert idx.find_symbol("g2")[0].file == "b.py"


# --------------------------------------------------------------------------- #
# 10. bounded / evicted global caches
# --------------------------------------------------------------------------- #
def test_index_cache_memo_eviction(tmp_path):
    (tmp_path / ".pedacito").mkdir()
    (tmp_path / ".pedacito" / "summaries.json").write_text(
        '{"a": {"text": "x", "model": "m"}}', encoding="utf-8")
    index_mod._load_cache(tmp_path)
    key = str(index_mod._cache_path(tmp_path))
    assert key in index_mod._cache_memo
    index_mod.close_cache(tmp_path)
    assert key not in index_mod._cache_memo


def test_events_registry_close_evicts(tmp_path):
    log = events_mod.get(tmp_path, Config())
    key = str(Path(tmp_path).resolve())
    assert key in events_mod._registry
    events_mod.close(tmp_path)
    assert key not in events_mod._registry
    assert log is not None


def test_semantic_disabled_bounded_and_reset():
    semantic._DISABLED.clear()
    semantic._DISABLED[("http://x", "m")] = "disabled"
    semantic.reset_disabled(("http://x", "m"))
    assert ("http://x", "m") not in semantic._DISABLED
    semantic._DISABLED[("http://x", "m")] = "disabled"
    semantic.reset_disabled()
    assert semantic._DISABLED == {}


# --------------------------------------------------------------------------- #
# 11. EventLog retry/backoff + single stderr warning
# --------------------------------------------------------------------------- #
def test_eventlog_retry_backoff_single_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(events_mod, "_WRITE_RETRY_BASE", 0.0)
    monkeypatch.setattr(events_mod, "_WRITE_BACKOFF_MAX", 0.0)
    monkeypatch.setattr(events_mod, "_WRITE_RETRIES", 3)

    class _FailPath:
        def __init__(self):
            self.opens = 0

        def open(self, *a, **k):
            self.opens += 1
            raise OSError("sharing violation")

    log = events_mod.EventLog(tmp_path, enabled=True)
    fp = _FailPath()
    log.path = fp
    for _ in range(5):
        log._emit_direct("step", action="read")

    err = capsys.readouterr().err
    assert log.enabled is True            # never permanently silenced
    assert fp.opens > 0                   # retries actually attempted
    assert err.count("[events] could not write") == 1


# --------------------------------------------------------------------------- #
# 12. Tier-1 gate regression tests (F1/F10/F11/SessionStore backfill)
# --------------------------------------------------------------------------- #
class _FakeSession:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_close_client_releases_transport_session():
    from pedacito.gui.jobs import _close_client

    class WithClose:
        def __init__(self):
            self._session = _FakeSession()
            self.closed = False

        def close(self):
            self.closed = True
            self._session.close()

    c = WithClose()
    _close_client(c)
    assert c.closed and c._session.closed

    class SessionOnly:
        def __init__(self):
            self._session = _FakeSession()

    c2 = SessionOnly()
    _close_client(c2)          # no close() -> closes _session directly
    assert c2._session.closed


def test_stop_job_does_not_mutate_shared_client(monkeypatch):
    from pedacito.gui import jobs
    from pedacito.gui.core import Job

    job = Job(1, "task", "title")
    job.cancel_event = threading.Event()
    shared = _FakeClient(cfg=object())

    class _Bus:
        def __init__(self):
            self.published = []

        def publish(self, *a, **k):
            self.published.append((a, k))

    class _FakeControl:
        """The WP-9316 control-plane surface stop_job touches."""
        fenced = False

        def __init__(self):
            self.submitted = []

        def submit(self, command):
            self.submitted.append(command)

    control = _FakeControl()
    fake_state = SimpleNamespace(lock=threading.RLock(), job=job,
                                 client=shared, bus=_Bus(),
                                 prompt_queue=[], control=control,
                                 ensure_control=lambda: control)
    monkeypatch.setattr(jobs, "STATE", fake_state)

    assert jobs.stop_job() is True
    # the job's cancel event was set, but the shared client was NOT touched
    assert job.cancel_event.is_set()
    assert shared.cancel_event is None


def test_semantic_disabled_concurrent_churn(tmp_path):
    from pedacito.llm import LLMError

    semantic._DISABLED.clear()
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "m"
    (tmp_path / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    idx = index_mod.build([str(tmp_path)], cfg, client=None, root=tmp_path,
                          summarise=False, verbose=False)

    class _FailEmbed:
        def embed(self, texts):
            raise LLMError("embeddings request failed (501)")

    client = _FailEmbed()
    errors: list[BaseException] = []

    def worker():
        try:
            for _ in range(50):
                try:
                    semantic.search(idx, cfg, client, "query")
                except LLMError:
                    pass
                semantic.reset_disabled()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors          # no "dictionary changed size during iteration"


def test_session_store_fts5_count_backfill(tmp_path):
    from pedacito.session_store import USER_VERSION, SessionStore

    # Simulate a schema_version==3 DB whose turns were written with FTS5
    # unavailable (turns_fts dropped out from under the store).
    s = SessionStore(tmp_path)
    sid = s.create_session(title="t", session_id="ses_test").session_id
    s._fts5_enabled = False
    s._drop_fts()
    s.append_turn(sid, "user", "hello backfilltest content")
    s.close()

    with SessionStore(tmp_path) as store:
        assert store._fts5_enabled is True
        uv = store._conn.execute("PRAGMA user_version").fetchone()[0]
        assert uv == USER_VERSION
        # the pre-existing turn became searchable immediately
        hits = store.search("backfilltest", limit=10)
        assert hits and hits[0].turn_id
