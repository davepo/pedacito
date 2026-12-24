"""Shared SQLite connection hygiene for the local stores (WP-9004).

    from .sqlite_store import SQLiteStore, connect, write_transaction

``IndexStore`` and ``SessionStore`` both keep one WAL connection guarded by
an ``RLock``. This module centralises the three things they used to do
slightly differently (and sometimes unsafely):

* **Pragma order.** ``busy_timeout`` is set BEFORE the ``journal_mode=WAL``
  switch: flipping the journal mode needs a brief exclusive lock, and a
  concurrent opener must wait it out instead of failing with SQLITE_BUSY.
  ``foreign_keys`` and ``secure_delete`` are on for every writable store, so
  cascades work and freed pages never keep deleted source readable in the
  raw ``.db`` bytes.
* **Read-only opens.** ``connect(path, read_only=True)`` uses a ``mode=ro``
  URI plus ``query_only``: no DDL, no meta writes, no WAL-mode switch -- a
  dry inspection (``Index.load``, a GUI peek) never dirties the database.
* **Write transactions.** ``write_transaction(conn)`` issues
  ``BEGIN IMMEDIATE`` so a read-modify-write sequence takes the write lock
  up front: two writers can never interleave their reads, and a deferred
  transaction never has to upgrade a read lock mid-flight (the classic
  SQLITE_BUSY deadlock). Lock acquisition is retried a bounded number of
  times with a short backoff before surfacing :class:`StoreBusyError`.

Pure stdlib; cross-platform (no POSIX-only calls here).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

BUSY_TIMEOUT_MS = 5000
# Bounded outer retries on top of SQLite's per-statement busy_timeout. Each
# BEGIN IMMEDIATE attempt already waits up to BUSY_TIMEOUT_MS inside SQLite;
# these attempts cover a lock held marginally longer than that without
# hanging a CLI invocation forever on a stuck writer.
BUSY_RETRY_ATTEMPTS = 2
BUSY_RETRY_BACKOFF_S = 0.1
BUSY_RETRY_BACKOFF_MAX_S = 1.0

_SQLITE_BUSY = 5
_SQLITE_LOCKED = 6


class StoreBusyError(sqlite3.OperationalError):
    """A local SQLite store stayed locked by another writer after retries."""


def is_busy_error(exc: BaseException) -> bool:
    """True for SQLite lock-contention errors (BUSY/LOCKED, incl. extended).

    The message fallback keeps this working on Python/SQLite builds without
    ``sqlite_errorcode``.
    """
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (_SQLITE_BUSY,
                                                    _SQLITE_LOCKED):
        return True
    msg = str(exc).lower()
    return ("database is locked" in msg
            or "database table is locked" in msg
            or "database is busy" in msg)


def _busy_backoff_sleep(delay: float) -> None:
    if delay > 0:
        time.sleep(delay)


def connect(db_path: Path | str, *, read_only: bool = False) -> sqlite3.Connection:
    """One connection with the shared pragma hygiene.

    Writable: ``busy_timeout`` first, then WAL, ``foreign_keys=ON``,
    ``secure_delete=ON``, ``synchronous=NORMAL`` (WAL's safe default).
    Read-only: a ``mode=ro`` URI (the file must exist), connection-local
    pragmas only, and ``query_only`` so an accidental write fails loudly
    instead of dirtying the database. A ``mode=ro`` reader may create empty
    ``-wal``/``-shm`` sidecars (WAL locking infrastructure; the next writable
    close checkpoints them away) -- the database bytes never change. When
    even that is impossible (read-only directory/media), fall back to
    ``immutable=1``, which skips locking entirely; a concurrent writer's
    uncheckpointed WAL tail is then invisible, an acceptable trade for a
    dry inspection that must not fail on read-only media.
    """
    path = Path(db_path)
    if read_only:
        uri = path.resolve().as_uri()
        conn = None
        try:
            conn = sqlite3.connect(uri + "?mode=ro", uri=True,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            # busy_timeout BEFORE the schema_version probe: a concurrent
            # writer holds the write lock only briefly, and a reader that
            # waits it out keeps the WAL's uncheckpointed tail visible.
            # Probing first and degrading straight to immutable=1 on a
            # transient SQLITE_BUSY silently ignores those frames.
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            # Force the open now: connect() is lazy, and a WAL database on
            # read-only media only fails when the -shm file is first needed.
            conn.execute("PRAGMA schema_version").fetchone()
        except sqlite3.OperationalError:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            conn = sqlite3.connect(uri + "?immutable=1", uri=True,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # busy_timeout BEFORE journal_mode: the WAL switch takes a short
    # exclusive lock that a concurrent opener must wait out, not fail on.
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Zero freed pages: pruned/deleted rows must not stay readable in the
    # raw database bytes.
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` ... ``COMMIT`` (``ROLLBACK`` on any exception).

    Use around a whole read-modify-write critical section. The caller must
    hold the store's lock (``SQLiteStore.write_transaction`` does both) and
    must NOT nest this around code that uses ``with conn:`` -- the inner
    context manager would commit this transaction early.

    Lock acquisition is retried ``BUSY_RETRY_ATTEMPTS`` times with a short
    bounded exponential backoff. The transaction body is never re-run: only
    the ``BEGIN IMMEDIATE`` lock acquisition is retried, so a persistent
    lock fails closed with :class:`StoreBusyError`.
    """
    attempts = max(1, int(BUSY_RETRY_ATTEMPTS))
    backoff = max(0.0, float(BUSY_RETRY_BACKOFF_S))
    max_backoff = max(backoff, float(BUSY_RETRY_BACKOFF_MAX_S))
    for attempt in range(1, attempts + 1):
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:
            if not is_busy_error(exc):
                raise
            if attempt >= attempts:
                raise StoreBusyError(
                    "database is locked by another process; retry after it "
                    "finishes"
                ) from exc
            _busy_backoff_sleep(
                min(max_backoff, backoff * (2 ** (attempt - 1))))
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        try:
            conn.commit()
        except sqlite3.OperationalError as exc:
            if not is_busy_error(exc):
                raise
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise StoreBusyError(
                "database is locked by another process; retry after it "
                "finishes"
            ) from exc


class SQLiteStore:
    """Base for the local SQLite stores: one ``RLock``-guarded connection.

    Subclasses compute their database path, call ``super().__init__(path,
    read_only=...)`` and then run their own schema setup (writable opens
    only). Lifecycle (``close`` / context manager) is shared.
    """

    def __init__(self, db_path: Path | str, *, read_only: bool = False) -> None:
        self._db_path = Path(db_path)
        self._lock = threading.RLock()
        self._read_only = bool(read_only)
        # A read-only open of a store whose database does not exist yet must
        # not create the file (or its directory) and must read as empty.
        # Subclasses key their read paths off `self.missing` and leave
        # `self._conn` as None in that case.
        self._missing = self._read_only and not self._db_path.exists()
        if not self._read_only:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        # One connection guarded by `self._lock`; `check_same_thread=False`
        # lets it serve every thread without tripping sqlite's owner check.
        self._conn = (connect(self._db_path, read_only=self._read_only)
                      if not self._missing else None)
        self._closed = False

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def missing(self) -> bool:
        """True when a read-only open found no database file to read."""
        return self._missing

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        with self._lock:
            if not self._closed:
                try:
                    if self._conn is not None:
                        self._conn.close()
                finally:
                    self._closed = True

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- writes ------------------------------------------------------------
    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """The store lock plus a ``BEGIN IMMEDIATE`` transaction, together:
        the whole read-modify-write section is atomic against both sibling
        threads and other processes."""
        if self._read_only:
            raise sqlite3.OperationalError("store is open read-only")
        with self._lock:
            try:
                with write_transaction(self._conn):
                    yield self._conn
            except StoreBusyError as exc:
                raise StoreBusyError(f"{self._db_path}: {exc}") from exc
            except sqlite3.OperationalError as exc:
                if is_busy_error(exc):
                    raise StoreBusyError(
                        f"{self._db_path}: database is locked by another "
                        "process; retry after it finishes"
                    ) from exc
                raise
