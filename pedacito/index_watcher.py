"""Debounced incremental AST file watcher for the project index.

    from . import index_watcher
    w = index_watcher.IndexWatcher(idx, cfg)
    result = w.poll_once()          # one snapshot + incremental reindex pass
    w.start(); ...; w.stop()        # background watch loop

Reuses ``watcher.snapshot`` (an ``os.scandir`` walk that never follows
symlinks or NTFS junctions, skips ``.git/`` / ``.pedacito/`` / ignored dirs,
and drops sensitive files via ``security.is_sensitive_path``) to detect added,
modified and removed indexable files between two snapshots.  Changed files are
re-chunked incrementally with ``index.reindex_file`` and upserted into the
SQLite backing store (``index_store.IndexStore``) in one batched transaction,
so a 100k-file project only pays AST parsing for the files that actually
changed.  Snapshot entries are additionally filtered through the project's
``.gitignore`` / ``.pedacitoignore`` rules (``select.Matcher``), which the
raw glob snapshot cannot express.

Every store interaction is short-lived (``with IndexStore(root) as store:``),
so no WAL handle is held across the debounce sleep and Windows temp-dir
cleanups never hit a locked ``index.db``.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from . import index as index_mod
from . import index_store
from . import watcher

logger = logging.getLogger(__name__)
_WATCH_ERRORS = (
    OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
    sqlite3.Error,
)


@dataclass(frozen=True)
class WatchBatchResult:
    added: tuple[str, ...]
    modified: tuple[str, ...]
    removed: tuple[str, ...]
    elapsed_ms: float


def _indexable_patterns(cfg: Any) -> tuple[str, ...]:
    """fnmatch globs for every extension ``index.build`` would select."""
    try:
        exts = index_mod.indexable_exts(cfg)
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        logger.debug("Could not determine indexable extensions: %s", exc)
        exts = ()
    return tuple("*" + (e if e.startswith(".") else "." + e) for e in exts)


def _classify(before: dict[str, tuple[int, int]],
              after: dict[str, tuple[int, int]]
              ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    added = tuple(sorted(rel for rel in after if rel not in before))
    removed = tuple(sorted(rel for rel in before if rel not in after))
    modified = tuple(sorted(rel for rel in before
                            if rel in after and before[rel] != after[rel]))
    return added, modified, removed


def _flush_batch(store, removed, records) -> None:
    """Apply watched removals and upserts in ONE ``BEGIN IMMEDIATE``
    transaction.

    ``IndexStore`` has no batch-delete method and is frozen for this WP, so the
    deletes + upserts run here against the store's connection inside a single
    ``store.write_transaction()`` (which also holds the store lock), reusing
    ``upsert_files_batch``'s exact row shapes. ``chunks`` / ``chunk_calls``
    cascade from ``files`` via the schema's ``ON DELETE CASCADE`` foreign keys,
    and the FTS5 ``chunks_fts`` stays in step through the ``trg_chunks_*``
    triggers.
    """
    with store.write_transaction() as conn:
        for rel in removed:
            conn.execute("DELETE FROM files WHERE rel = ?", (rel,))
        for rec in records:
            conn.execute("DELETE FROM files WHERE rel = ?", (rec["rel"],))
            conn.execute(
                "INSERT INTO files(rel, hash, mtime_ns, size, is_reference,"
                " summary, imports_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rec["rel"], rec.get("file_hash", ""),
                 int(rec.get("mtime_ns", 0)), int(rec.get("size", 0)),
                 1 if rec.get("is_reference") else 0,
                 store._redact(rec.get("file_summary", "")),
                 index_store._dumps(rec.get("imports", []))))
            store._insert_chunks(rec["rel"], list(rec.get("chunks", [])))
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            ("updated_at", str(time.time())))


class IndexWatcher:
    """Debounced incremental AST watcher updating an ``Index`` / ``IndexStore``."""

    def __init__(self, index: "index_mod.Index", cfg: Any, *,
                 debounce_ms: int = 500,
                 retry_backoff_s: float = 0.5,
                 max_retry_backoff_s: float = 30.0) -> None:
        self.index = index
        self.cfg = cfg
        self.debounce_ms = max(0, int(debounce_ms))
        self._retry_backoff_s = max(0.0, float(retry_backoff_s))
        self._max_retry_backoff_s = max(self._retry_backoff_s,
                                        float(max_retry_backoff_s))
        self.patterns = _indexable_patterns(cfg)
        self._before: dict[str, tuple[int, int]] | None = None
        # rel -> (attempts, next_retry_at, stat_at_failure)
        self._retry_queue: dict[
            str, tuple[int, float, tuple[int, int] | None]] = {}
        self._matcher_cache: tuple[tuple, object] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- one pass ---------------------------------------------------------
    def _matcher(self, root):
        """``Matcher.from_files(root)`` cached by ignore-file ``(mtime_ns, size)``.

        A poll of an unchanged tree must not re-read and re-parse ``.gitignore`` /
        ``.pedacitoignore`` on every pass -- the matcher is rebuilt only when
        one of those files actually changed.
        """
        names = (".pedacitoignore", ".gitignore")
        key: list[tuple[int, int] | None] = []
        for name in names:
            try:
                st = (root / name).stat()
                key.append((st.st_mtime_ns, st.st_size))
            except OSError:
                key.append(None)
        key_tuple = tuple(key)
        cached = self._matcher_cache
        if cached is not None and cached[0] == key_tuple:
            return cached[1]
        from .select import Matcher
        matcher = Matcher.from_files(root)
        self._matcher_cache = (key_tuple, matcher)
        return matcher

    def _filter_ignored(self, root, snap: dict[str, tuple[int, int]]
                        ) -> dict[str, tuple[int, int]]:
        """Drop snapshot entries excluded by the project's ignore rules
        (``select.Matcher``: .pedacitoignore + .gitignore over the default
        build-dir exclusions, nested ignore files honoured). Best-effort:
        an unreadable ignore file must not stop the watch."""
        try:
            matcher = self._matcher(root)
            return {rel: st for rel, st in snap.items()
                    if not matcher.excluded(rel)}
        except _WATCH_ERRORS as exc:
            logger.debug("Could not apply ignore rules to watch snapshot: %s",
                         exc)
            return snap

    def _is_retry_due(self, rel: str, after_stat: tuple[int, int] | None,
                      now: float) -> bool:
        entry = self._retry_queue.get(rel)
        if entry is None:
            return True
        _attempts, next_retry_at, last_stat = entry
        if after_stat != last_stat:
            return True
        return now >= next_retry_at

    def _record_retry_failure(self, rel: str,
                              after_stat: tuple[int, int] | None,
                              now: float) -> None:
        prev = self._retry_queue.get(rel)
        attempts = (prev[0] if prev is not None else 0) + 1
        if attempts <= 1 or self._retry_backoff_s <= 0.0:
            delay = 0.0
        else:
            delay = min(self._max_retry_backoff_s,
                        self._retry_backoff_s * (2 ** (attempts - 2)))
        self._retry_queue[rel] = (attempts, now + delay, after_stat)

    def poll_once(self, *, _snapshot=watcher.snapshot,
                  _sleep: Callable[[float], None] = time.sleep,
                  _clock: Callable[[], float] = time.monotonic,
                  _store_factory=index_store.IndexStore) -> WatchBatchResult:
        """Snapshot, apply the diff to the in-memory Index and the SQLite
        store, and return what changed.  The first call only records the
        baseline (an empty result) since there is nothing to diff against."""
        t0 = _clock()
        _sleep(float(self.debounce_ms) / 1000.0)
        root = self.index.root
        after = _snapshot(root, patterns=self.patterns)
        # WP-9004: watcher.snapshot only understands fnmatch globs; honour
        # the project's .gitignore/.pedacitoignore (and the default build-dir
        # exclusions) so ignored files are never re-indexed or persisted.
        after = self._filter_ignored(root, after)
        before = self._before
        if before is None:
            self._before = dict(after)
            return WatchBatchResult((), (), (),
                                    (_clock() - t0) * 1000.0)

        added, modified, removed = _classify(before, after)
        active = set(added) | set(modified) | set(removed)
        for stale_rel in list(self._retry_queue):
            if stale_rel not in active:
                self._retry_queue.pop(stale_rel, None)

        now = _clock()
        due_upserts = [
            rel for rel in (added + modified)
            if self._is_retry_due(rel, after.get(rel), now)
        ]
        due_removed = tuple(
            rel for rel in removed
            if self._is_retry_due(rel, None, now)
        )

        files_set = set(self.index.files)
        for rel in due_removed:
            if rel in files_set:
                self.index.forget(rel)

        # WP-8102: track per-file reindex success so a file that failed to
        # re-chunk (locked, unreadable, undecodable) is never upserted into the
        # SQLite store with fresh stat bytes -- its stale chunks would then look
        # current until the next full build.
        reindexed: set[str] = set()
        failed_reindex: set[str] = set()
        for rel in due_upserts:
            try:
                if index_mod._reindex_file_into(self.index, rel, self.cfg):
                    reindexed.add(rel)
                else:
                    failed_reindex.add(rel)
            except _WATCH_ERRORS as exc:
                # A transient read/parse failure leaves the index stale but
                # must never take down the host process.
                logger.debug("Could not reindex watched file %s: %s", rel, exc)
                failed_reindex.add(rel)
                continue

        # Persist the changes incrementally into the SQLite backing store.
        # Only advance _before[rel] after BOTH reindex and _flush_batch succeed.
        flush_ok = True
        if reindexed or due_removed:
            try:
                with self.index._lock:
                    present = set(self.index.files)
                    records = [self.index._record_for(rel)
                               for rel in sorted(reindexed) if rel in present]
                with _store_factory(root) as store:
                    _flush_batch(store, due_removed, records)
            except _WATCH_ERRORS as exc:
                logger.debug("Could not persist watched index changes: %s", exc)
                flush_ok = False

        if flush_ok:
            for rel in reindexed:
                self._before[rel] = after[rel]
                self._retry_queue.pop(rel, None)
            for rel in due_removed:
                self._before.pop(rel, None)
                self._retry_queue.pop(rel, None)
        else:
            for rel in reindexed:
                self._record_retry_failure(rel, after.get(rel), now)
            for rel in due_removed:
                self._record_retry_failure(rel, None, now)

        for rel in failed_reindex:
            self._record_retry_failure(rel, after.get(rel), now)

        return WatchBatchResult(added, modified, removed,
                                (_clock() - t0) * 1000.0)

    # -- background loop --------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="pedacito-index-watcher")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except _WATCH_ERRORS as exc:
                # The loop is best-effort: a single bad snapshot must not stop
                # future passes (a stop() still terminates the thread).
                logger.debug("Index watcher pass failed: %s", exc)
                pass

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None
