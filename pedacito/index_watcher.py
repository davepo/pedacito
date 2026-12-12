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


class IndexWatcher:
    """Debounced incremental AST watcher updating an ``Index`` / ``IndexStore``."""

    def __init__(self, index: "index_mod.Index", cfg: Any, *,
                 debounce_ms: int = 500) -> None:
        self.index = index
        self.cfg = cfg
        self.debounce_ms = max(0, int(debounce_ms))
        self.patterns = _indexable_patterns(cfg)
        self._before: dict[str, tuple[int, int]] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- one pass ---------------------------------------------------------
    def _filter_ignored(self, root, snap: dict[str, tuple[int, int]]
                        ) -> dict[str, tuple[int, int]]:
        """Drop snapshot entries excluded by the project's ignore rules
        (``select.Matcher``: .pedacitoignore + .gitignore over the default
        build-dir exclusions, nested ignore files honoured). Best-effort:
        an unreadable ignore file must not stop the watch."""
        try:
            from .select import Matcher
            matcher = Matcher.from_files(root)
            return {rel: st for rel, st in snap.items()
                    if not matcher.excluded(rel)}
        except _WATCH_ERRORS as exc:
            logger.debug("Could not apply ignore rules to watch snapshot: %s",
                         exc)
            return snap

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
        self._before = after
        if before is None:
            return WatchBatchResult((), (), (),
                                    (_clock() - t0) * 1000.0)

        added, modified, removed = _classify(before, after)
        for rel in removed:
            if rel in self.index.files:
                self.index.forget(rel)
        # WP-8102: track per-file reindex success so a file that failed to
        # re-chunk (locked, unreadable, undecodable) is never upserted into the
        # SQLite store with fresh stat bytes -- its stale chunks would then look
        # current until the next full build.
        reindexed: set[str] = set()
        for rel in added + modified:
            try:
                if index_mod._reindex_file_into(self.index, rel, self.cfg):
                    reindexed.add(rel)
            except _WATCH_ERRORS as exc:
                # A transient read/parse failure leaves the index stale but
                # must never take down the host process.
                logger.debug("Could not reindex watched file %s: %s", rel, exc)
                continue

        # Persist the changes incrementally into the SQLite backing store.
        # WP-9004: the per-file metadata is read under the index lock (a
        # concurrent mutation must not tear a record) and written as ONE
        # batched transaction instead of N separate upserts.
        if added or modified or removed:
            try:
                with self.index._lock:
                    present = set(self.index.files)
                    records = [self.index._record_for(rel)
                               for rel in sorted(reindexed) if rel in present]
                with _store_factory(root) as store:
                    for rel in removed:
                        store.remove_file(rel)
                    if records:
                        store.upsert_files_batch(records)
            except _WATCH_ERRORS as exc:
                logger.debug("Could not persist watched index changes: %s", exc)
                pass  # persistence is best-effort; the in-memory Index is updated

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
