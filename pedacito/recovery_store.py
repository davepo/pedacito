"""Content-addressed recovery store and cross-process advisory file lock.

Pedacito operates several overlapping rollback stores (checkpoint snapshots,
pre-edit backups, green-ratchet steps, atomic-edit preimages, external-file
preimages).  They all store *bytes that must come back exactly*, so they all
want the same two primitives:

* a content-addressed blob store -- every distinct byte string is stored once,
  keyed by its full SHA-256, and read back only after its hash is verified; and
* a cross-process advisory file lock -- so a read-modify-write of a shared
  ledger (``index.json``, ``history.json``, the atomic WAL) is serialized both
  across threads of one process and across separate processes on POSIX
  (``fcntl.flock``) and Windows (``msvcrt.locking``).

Everything here is pure stdlib (no third-party dependency, no network), so it
stays importable under every supported platform.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from pathlib import Path

_SHA256_RE_LEN = 64

# Upper bound on the process-local FileLock registry. A long-lived process that
# touches many distinct lock files must not grow `_states` without bound; idle
# entries (depth == 0, no fd) are evicted least-recently-used-first once the
# cap is exceeded.
FILELOCK_MAX_STATES = 1024


def sha256_bytes(data: bytes) -> str:
    """The full lower-case hex SHA-256 of ``data``."""
    return hashlib.sha256(data).hexdigest()


def is_sha256(text) -> bool:
    """True when ``text`` is a full 64-hex SHA-256 digest string."""
    if not isinstance(text, str) or len(text) != _SHA256_RE_LEN:
        return False
    try:
        int(text, 16)
    except (TypeError, ValueError):
        return False
    return True


def _object_path(objects: Path, sha: str) -> Path:
    """``objects/<sha[:2]>/<sha>`` for a full 64-hex digest."""
    return objects / sha[:2] / sha


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync (POSIX); a no-op where unsupported."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class FileLock:
    """A cross-process advisory file lock plus in-process re-entrancy.

    ``path`` is a lock file (created on first use).  On POSIX the file is
    locked with ``fcntl.flock(LOCK_EX)``; on Windows a single-byte region of a
    one-byte file is locked with ``msvcrt.locking(LK_LOCK)``.  A process-local
    registry keyed by the resolved path holds one ``RLock`` plus the single
    shared file descriptor, so the OS lock is taken exactly once per outermost
    acquisition while nested acquisitions on the same or other threads simply
    bump a depth counter -- matching ``threading.RLock`` semantics but also
    spanning processes.

    This is the fix for the single-process-global lock the checkpoint store
    used to hold: two unrelated projects each get their own lock file, so they
    never serialize on each other.

    The registry is bounded: idle entries (released, no fd) are evicted
    least-recently-used-first once it exceeds ``FILELOCK_MAX_STATES``.
    """

    _states: "OrderedDict[str, _FileLockState]" = OrderedDict()
    _guard = threading.Lock()

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _state(self) -> "_FileLockState":
        key = str(self.path.resolve())
        with self._guard:
            state = self._states.get(key)
            if state is None:
                state = self._states[key] = _FileLockState(key, self.path)
            else:
                self._states.move_to_end(key)
            self._evict_idle()
            return state

    @classmethod
    def _evict_idle(cls) -> None:
        """Drop idle registry entries when over the cap (called under `_guard`).

        Only depth-0, fd-less entries are removed, so an in-use lock is never
        evicted out from under an active acquisition."""
        while len(cls._states) > FILELOCK_MAX_STATES:
            evicted = False
            for key in list(cls._states.keys()):
                if len(cls._states) <= FILELOCK_MAX_STATES:
                    return
                state = cls._states.get(key)
                if state is not None and state.depth == 0 and state.fd is None:
                    cls._states.pop(key, None)
                    evicted = True
            if not evicted:
                break

    def acquire(self) -> None:
        self._state().acquire()

    def release(self) -> None:
        self._state().release()

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> bool:
        self.release()
        return False


class _FileLockState:
    """One process-local lock record: an RLock + a shared fd + a depth count."""

    __slots__ = ("key", "path", "rlock", "fd", "depth")

    def __init__(self, key: str, path: Path):
        self.key = key
        self.path = path
        self.rlock = threading.RLock()
        self.fd = None
        self.depth = 0

    def _open(self) -> None:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if os.name == "nt":
                import msvcrt
                # msvcrt.locking needs the file to have at least one byte.
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd

    def _close(self) -> None:
        fd, self.fd = self.fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def acquire(self) -> None:
        self.rlock.acquire()
        try:
            if self.depth == 0:
                self._open()
            self.depth += 1
        except BaseException:
            self.rlock.release()
            raise

    def release(self) -> None:
        try:
            if self.depth <= 0:
                return
            self.depth -= 1
            if self.depth == 0:
                self._close()
        finally:
            self.rlock.release()


class RecoveryStore:
    """A content-addressed blob store under ``root``.

    Layout::

        <root>/objects/<sha[:2]>/<sha>    # immutable blobs, one per distinct
                                          # byte string, never rewritten
        <root>/store.lock                 # cross-process FileLock

    Writes go through a temp file + ``os.replace`` (atomic), and every read
    re-verifies the SHA-256 so a truncated or tampered blob is never handed
    back silently.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.objects = self.root / "objects"
        self.lock = FileLock(self.root / "store.lock")

    def object_path(self, sha: str) -> Path:
        if not is_sha256(sha):
            raise ValueError(f"not a SHA-256 digest: {sha!r}")
        return _object_path(self.objects, sha)

    def has(self, sha: str) -> bool:
        if not is_sha256(sha):
            return False
        try:
            return self.object_path(sha).is_file()
        except OSError:
            return False

    def put(self, data: bytes) -> str:
        """Store ``data`` content-addressed; return its SHA-256.

        Idempotent and deduplicating: if a blob with the same digest already
        exists (and verifies), it is reused and nothing is written.  Otherwise
        the bytes are written to a temp file, fsynced, and atomically renamed
        into place under the store's cross-process lock.
        """
        sha = sha256_bytes(data)
        dest = self.object_path(sha)
        with self.lock:
            if dest.is_file():
                return sha
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".tmp-" + str(os.getpid()))
            try:
                with open(tmp, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, dest)
            except BaseException:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
        return sha

    def put_many(self, datas) -> list[str]:
        """Store many blobs content-addressed, batched under one lock.

        Deduplicates (existing blobs are reused), writes each new blob
        atomically (temp + fsync + ``os.replace``), and fsyncs each touched
        shard directory ONCE after all its entries are in place -- the
        durability of the directory entry is what a per-file ``put`` cannot
        amortise. Returns the SHA-256 of each input in order.
        """
        blobs = [(sha256_bytes(data), data) for data in datas]
        touched_shards: set[Path] = set()
        with self.lock:
            for sha, data in blobs:
                dest = self.object_path(sha)
                if dest.is_file():
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_name(dest.name + ".tmp-" + str(os.getpid()))
                try:
                    with open(tmp, "wb") as fh:
                        fh.write(data)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp, dest)
                    touched_shards.add(dest.parent)
                except BaseException:
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                    raise
            # One directory fsync per shard, after all its entries are renamed
            # in: a single fsync amortises the durability barrier across the
            # batch.
            for shard in touched_shards:
                _fsync_dir(shard)
        return [sha for sha, _ in blobs]

    def get(self, sha: str) -> bytes:
        """Read a blob, verifying its SHA-256 before returning it.

        Raises ``KeyError`` when the blob is absent and ``OSError`` when it
        cannot be read; raises ``ValueError`` when the stored bytes no longer
        match the digest (tamper / truncation).

        Lock-free: blobs are immutable (written once via temp + ``os.replace``)
        and every read re-verifies the SHA-256, so a concurrent writer can
        never hand back a torn or partial blob.
        """
        if not is_sha256(sha):
            raise KeyError(sha)
        path = self.object_path(sha)
        data = path.read_bytes()
        if sha256_bytes(data) != sha:
            raise ValueError(
                f"recovery blob {sha} failed its integrity check "
                "(truncated or tampered)")
        return data

    def verify(self, sha: str, data: bytes | None = None) -> bool:
        """True when the stored blob for ``sha`` exists and hashes correctly.

        With ``data``, the stored blob is compared against the digest only (a
        fast existence + integrity check); without it, the blob is read back
        and its bytes are re-hashed.
        """
        if not is_sha256(sha):
            return False
        path = self.object_path(sha)
        try:
            if data is None:
                data = path.read_bytes()
            return sha256_bytes(data) == sha
        except OSError:
            return False

    def remove(self, sha: str) -> bool:
        """Delete one blob (best effort).  Returns True when it was removed."""
        if not is_sha256(sha):
            return False
        path = self.object_path(sha)
        with self.lock:
            try:
                path.unlink()
                removed = True
            except OSError:
                removed = False
        if removed:
            # Prune the now-empty two-char shard directory (best effort):
            # `rmdir` only removes an empty directory, so a shard that still
            # holds sibling blobs is left untouched.
            try:
                path.parent.rmdir()
            except OSError:
                pass
        return removed

    def blobs(self) -> list[str]:
        """Every SHA-256 digest currently stored (sorted)."""
        out: list[str] = []
        if not self.objects.is_dir():
            return out
        for shard in sorted(self.objects.iterdir()):
            if not shard.is_dir():
                continue
            try:
                names = [p.name for p in shard.iterdir()
                         if p.is_file() and is_sha256(p.name)]
            except OSError:
                continue
            out.extend(sorted(names))
        return out

    def total_bytes(self) -> int:
        """The sum of stored blob sizes (never following a symlink)."""
        total = 0
        for sha in self.blobs():
            try:
                total += self.object_path(sha).stat().st_size
            except OSError:
                pass
        return total
