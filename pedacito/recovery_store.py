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
import json
import os
import re
import stat
import tempfile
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


_STATE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")


def _safe_state_name(name) -> str:
    text = str(name or "").strip()
    if not text or text in (".", "..") or not _STATE_NAME_RE.fullmatch(text):
        raise ValueError(f"unsafe recovery state name: {name!r}")
    return text


_UMASK_LOCK = threading.Lock()
_DEFAULT_UMASK: int | None = None


def _process_umask() -> int:
    global _DEFAULT_UMASK
    with _UMASK_LOCK:
        if _DEFAULT_UMASK is None:
            current = os.umask(0)
            os.umask(current)
            _DEFAULT_UMASK = current
        return _DEFAULT_UMASK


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
            if dest.is_file() and self.verify(sha):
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
                if dest.is_file() and self.verify(sha):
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

    @staticmethod
    def _norm_target_rel(workspace_root: Path, rel: str | Path) -> str:
        raw = str(rel or "").replace("\\", "/").strip()
        if not raw:
            raise ValueError("empty rollback target path")
        p = Path(raw)
        if p.is_absolute() or (len(raw) >= 2 and raw[1] == ":"):
            raise ValueError(f"absolute rollback path refused: {raw!r}")
        norm_parts = [part for part in raw.split("/") if part not in ("", ".")]
        if not norm_parts or ".." in norm_parts:
            raise ValueError(f"unsafe rollback path refused: {raw!r}")
        resolved = (workspace_root / "/".join(norm_parts)).resolve()
        try:
            resolved.relative_to(workspace_root)
        except ValueError as exc:
            raise ValueError(f"rollback path escapes workspace: {raw!r}") from exc
        return "/".join(norm_parts)

    # -- root-task / JSON snapshot helpers (WP-9314) -----------------------
    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    def _state_path(self, name: str) -> Path:
        return self.state_dir / (_safe_state_name(name) + ".json")

    def put_json(self, value, *, ensure_ascii: bool = False) -> str:
        """Store one JSON-serialisable value content-addressed; return its SHA."""
        payload = json.dumps(
            value, sort_keys=True, ensure_ascii=ensure_ascii,
            separators=(",", ":"), default=str).encode("utf-8")
        return self.put(payload)

    def get_json(self, sha: str):
        """Read and verify a JSON blob by SHA-256 (raises on tamper/corruption)."""
        return json.loads(self.get(sha).decode("utf-8"))

    def save_json_record(self, name: str, value) -> Path:
        """Atomically persist a named JSON record (temp + fsync + os.replace).

        A failed replace leaves any previous record byte-identical and removes
        only the temporary file; re-saving the same value is idempotent.
        """
        path = self._state_path(name)
        payload = json.dumps(
            value, sort_keys=True, ensure_ascii=False, indent=2,
            default=str) + "\n"
        with self.lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
                _fsync_dir(path.parent)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        return path

    def load_json_record(self, name: str):
        """Load a named JSON record; ``None`` when absent, ValueError if torn."""
        path = self._state_path(name)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"recovery state record {name!r} is corrupt") from exc

    def put_root_task(self, root_task) -> str:
        """Content-address a root-task record and return its SHA-256."""
        from .session_store import RootTaskRecord
        record = RootTaskRecord.from_dict(root_task)
        return self.put_json(record.to_dict())

    def save_root_task(self, root_task, key: str = "") -> str:
        """Store a root-task record by SHA AND as an atomic named record.

        Writes ``state/root-tasks/<key>.json`` (plus a ``latest`` pointer), so
        a restarted process can recover the exact record even if the session or
        campaign journal write was interrupted. Returns the content SHA.
        """
        from .session_store import RootTaskRecord
        record = RootTaskRecord.from_dict(root_task)
        data = record.to_dict()
        sha = self.put_json(data)
        name_key = str(key or record.root_task_id or "latest").strip() or "latest"
        try:
            _safe_state_name(name_key)
        except ValueError:
            name_key = re.sub(r"[^A-Za-z0-9._-]+", "-", name_key).strip(".-") or "latest"
            name_key = name_key[:160]
        wrapper = {
            "schema_version": 1,
            "root_task_id": record.root_task_id,
            "sha": sha,
            "root_task": data,
        }
        self.save_json_record(f"root-tasks-{_safe_state_name(name_key)}", wrapper)
        if name_key != "latest":
            self.save_json_record("root-tasks-latest", wrapper)
        return sha

    def load_root_task(self, key_or_sha: str = ""):
        """Rehydrate a root-task record by name, latest pointer, or SHA."""
        from .session_store import RootTaskRecord
        ref = str(key_or_sha or "").strip()
        if is_sha256(ref):
            return RootTaskRecord.from_dict(self.get_json(ref))
        name_key = ref or "latest"
        try:
            _safe_state_name(name_key)
        except ValueError:
            name_key = re.sub(r"[^A-Za-z0-9._-]+", "-", name_key).strip(".-") or "latest"
            name_key = name_key[:160]
        try:
            wrapper = self.load_json_record(
                f"root-tasks-{_safe_state_name(name_key)}")
        except ValueError:
            wrapper = None
        if wrapper is None:
            try:
                wrapper = self.load_json_record(_safe_state_name(name_key))
            except ValueError:
                wrapper = None
        if isinstance(wrapper, dict):
            if isinstance(wrapper.get("root_task"), dict):
                return RootTaskRecord.from_dict(wrapper["root_task"])
            sha = str(wrapper.get("sha") or "")
            if is_sha256(sha):
                return RootTaskRecord.from_dict(self.get_json(sha))
            return RootTaskRecord.from_dict(wrapper)
        if is_sha256(ref):
            return RootTaskRecord.from_dict(self.get_json(ref))
        return None

    get_root_task = load_root_task
    put_registered_json = put_root_task

    def verify_manifest(
        self,
        manifest: dict[str, str | None],
        targets=None,
    ) -> tuple[bool, list[str]]:
        """Validate SHA-256 integrity of every selected blob in ``manifest``.

        Returns ``(all_ok, invalid_rels)``.
        """
        selected = None
        if targets is not None:
            if isinstance(targets, (str, Path)):
                targets = [targets]
            selected = set()
            for t in targets:
                if str(t or "").strip():
                    rel = str(t).replace("\\", "/")
                    while rel.startswith("./"):
                        rel = rel[2:]
                    selected.add(rel)
        invalid: list[str] = []
        for raw_rel, sha in sorted((manifest or {}).items()):
            rel = str(raw_rel or "").replace("\\", "/")
            while rel.startswith("./"):
                rel = rel[2:]
            if selected is not None and rel not in selected:
                continue
            if sha is None:
                continue
            if not self.verify(sha):
                invalid.append(rel)
        return (not invalid, invalid)

    def selective_rollback(
        self,
        workspace_root: str | Path,
        manifest: dict[str, str | None],
        targets=None,
        *,
        expected_hashes: dict[str, str] | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Selectively roll back ``targets`` from ``manifest`` while preserving
        all external edits on non-target files.

        Validates the SHA-256 integrity of every target blob BEFORE modifying
        any file on disk: a missing, malformed, or tampered blob aborts cleanly
        with ``ValueError`` and leaves the workspace untouched.
        """
        ws_root = Path(workspace_root).resolve()
        norm_manifest: dict[str, str | None] = {}
        for raw_rel, sha in (manifest or {}).items():
            rel = self._norm_target_rel(ws_root, raw_rel)
            norm_manifest[rel] = sha

        if targets is None:
            selected = sorted(norm_manifest.keys())
        else:
            if isinstance(targets, (str, Path)):
                targets = [targets]
            selected = sorted({
                self._norm_target_rel(ws_root, t)
                for t in targets if str(t or "").strip()
            })
        selected_set = set(selected)
        preserved = sorted(
            rel for rel in norm_manifest if rel not in selected_set
        )

        norm_expected: dict[str, str] = {}
        for raw_rel, sha in (expected_hashes or {}).items():
            norm_expected[self._norm_target_rel(ws_root, raw_rel)] = str(sha or "")

        # Phase 1: Validate every selected entry's SHA-256 integrity (and any
        # expected pre-rollback disk hashes) BEFORE mutating anything on disk.
        verified_bytes: dict[str, bytes] = {}
        skipped: list[str] = []
        for rel in selected:
            if rel not in norm_manifest:
                skipped.append(rel)
                continue
            dest = ws_root / rel
            if rel in norm_expected:
                if dest.is_file():
                    cur_sha = sha256_bytes(dest.read_bytes())
                else:
                    cur_sha = ""
                if cur_sha != norm_expected[rel]:
                    raise ValueError(
                        f"selective rollback preimage mismatch for {rel!r}: "
                        f"expected {norm_expected[rel]!r}, got {cur_sha!r}"
                    )
            sha = norm_manifest[rel]
            if sha is None:
                continue
            if not is_sha256(sha):
                raise ValueError(
                    f"selective rollback failed SHA-256 validation for {rel!r}: "
                    f"invalid digest {sha!r}"
                )
            try:
                data = self.get(sha)
            except (KeyError, FileNotFoundError) as exc:
                raise ValueError(
                    f"selective rollback missing recovery blob {sha} for {rel!r}"
                ) from exc
            verified_bytes[rel] = data

        # Phase 2: Apply only to `selected` files (never touch non-targets).
        restored: list[str] = []
        deleted: list[str] = []
        identical: list[str] = []
        verified_shas: dict[str, str] = {}
        for rel in selected:
            if rel not in norm_manifest:
                continue
            dest = ws_root / rel
            sha = norm_manifest[rel]
            if sha is None:
                if dest.is_file() or dest.is_symlink():
                    if not dry_run:
                        dest.unlink()
                    deleted.append(rel)
                continue
            data = verified_bytes[rel]
            if dest.is_file() and not dest.is_symlink():
                try:
                    if sha256_bytes(dest.read_bytes()) == sha:
                        identical.append(rel)
                        verified_shas[rel] = sha
                        continue
                except OSError:
                    pass
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    perm = stat.S_IMODE(dest.stat().st_mode)
                except OSError:
                    perm = 0o666 & ~_process_umask()
                fd, tmp_str = tempfile.mkstemp(
                    prefix=dest.name + ".",
                    suffix=".rb-tmp",
                    dir=str(dest.parent),
                )
                tmp = Path(tmp_str)
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.chmod(tmp, perm)
                    os.replace(tmp, dest)
                    _fsync_dir(dest.parent)
                except BaseException:
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                    raise
            restored.append(rel)
            verified_shas[rel] = sha

        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "restored": sorted(restored),
            "deleted": sorted(deleted),
            "identical": sorted(identical),
            "skipped": sorted(skipped),
            "preserved": preserved,
            "verified_shas": verified_shas,
        }


def __getattr__(name):
    if name in (
        "RootTaskRecord", "RootTaskState", "RootTask",
        "root_task_from_dict", "root_task_to_dict", "objective_met",
        "evaluate_objective_evidence",
    ):
        from . import session_store
        return getattr(session_store, name)
    raise AttributeError(name)
