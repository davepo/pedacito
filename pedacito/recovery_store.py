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

import copy
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

_SHA256_RE_LEN = 64
_UNSET = object()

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


class RecoveryConflictError(ValueError):
    """A selective reversal conflicts with outside/overlapping edits.

    Subclasses :class:`ValueError` for backward compatibility, while carrying
    a structured, recoverable explanation (affected paths, expected/actual
    digests and an actionable hint) that CLI/GUI surfaces can show without
    guessing. Nothing has been modified when this is raised.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "overlap_conflict",
        path: str = "",
        paths=None,
        expected: str | None = "",
        actual: str | None = "",
        hint: str = "",
        details: dict | None = None,
    ):
        super().__init__(message)
        self.code = str(code or "overlap_conflict")
        self.path = str(path or "")
        self.paths = list(paths) if paths is not None else (
            [self.path] if self.path else [])
        self.expected = expected
        self.actual = actual
        self.hint = str(hint or (
            "Preserve the outside edit and retry after reconciling the "
            "conflicting path(s); nothing was modified."))
        self.details = dict(details or {})
        self.recoverable = True

    def to_dict(self) -> dict:
        out = {
            "ok": False,
            "code": self.code,
            "detail": str(self),
            "recoverable": True,
            "hint": self.hint,
            "path": self.path,
            "paths": list(self.paths),
            "expected": self.expected,
            "actual": self.actual,
        }
        out.update(copy.deepcopy(self.details))
        return out


class EffectAmbiguousError(RuntimeError):
    """An effect receipt is ambiguous; replaying it before reconciliation is
    refused. The effect may or may not have already landed."""

    def __init__(self, message: str, *, effect_id: str = "",
                 effect: dict | None = None, hint: str = ""):
        super().__init__(message)
        self.code = "ambiguous_effect"
        self.effect_id = str(effect_id or "")
        self.effect = copy.deepcopy(effect or {})
        self.hint = str(hint or (
            "Reconcile the ambiguous effect before retrying; do not replay "
            "acknowledged writes, inference charges or worker dispatches."))
        self.recoverable = True

    def to_dict(self) -> dict:
        return {
            "ok": False,
            "code": self.code,
            "detail": str(self),
            "recoverable": True,
            "hint": self.hint,
            "effect_id": self.effect_id,
            "effect": copy.deepcopy(self.effect),
        }


def _norm_effect_kind(kind) -> str:
    text = str(kind or "write").strip().lower().replace("-", "_")
    text = re.sub(r"\s+", "_", text)
    if text in ("write", "file_write", "acknowledged_write", "edit",
                "file_edit", "delete", "file_delete", "move", "rename"):
        return "write"
    if text in ("inference", "inference_charge", "charge", "spend",
                "billing", "model_call", "model_charge", "inference_billing"):
        return "inference_charge"
    if text in ("worker", "worker_dispatch", "dispatch", "subagent",
                "subagent_dispatch", "worker_call", "worker_effect"):
        return "worker_dispatch"
    return text or "write"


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

    # -- durable effect receipts & reconciliation --------------------------
    @property
    def effects_dir(self) -> Path:
        """Directory holding one durable JSON record per effect receipt."""
        return self.root / "effects"

    def _effect_path(self, effect_id: str) -> Path:
        key = str(effect_id or "").strip()
        if not key:
            raise ValueError("effect_id is required")
        return self.effects_dir / (sha256_bytes(key.encode("utf-8")) + ".json")

    def _read_effect_path(self, path: Path) -> dict | None:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("effect receipt record is corrupt") from exc
        return rec if isinstance(rec, dict) else None

    def _load_effect_locked(self, effect_id: str) -> dict | None:
        return self._read_effect_path(self._effect_path(effect_id))

    def _write_effect_locked(self, rec: dict) -> None:
        path = self._effect_path(str(rec.get("effect_id") or ""))
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(rec, sort_keys=True, ensure_ascii=False,
                              indent=1, default=str) + "\n").encode("utf-8")
        fd, tmp = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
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

    def begin_effect(
        self,
        effect_id: str,
        kind: str = "write",
        intent: dict | None = None,
        *,
        root_task_id: str = "",
        metadata: dict | None = None,
        reset: bool = True,
        **extra_intent,
    ) -> dict:
        """Durably record an effect INTENT before performing it.

        Idempotent: an existing pending/ambiguous/acknowledged record is
        returned unchanged (never overwritten), so a retried process cannot
        lose an acknowledged receipt. An ``aborted``/``not_applied`` record
        may be re-armed as a fresh pending attempt when ``reset`` is true.
        """
        eid = str(effect_id or "").strip()
        if not eid:
            raise ValueError("effect_id is required")
        kind_norm = _norm_effect_kind(kind)
        merged_intent = copy.deepcopy(dict(intent or {}))
        merged_intent.update(copy.deepcopy(extra_intent))
        now = time.time()
        with self.lock:
            existing = self._load_effect_locked(eid)
            if existing is not None:
                if reset and str(existing.get("status") or "") in (
                        "aborted", "not_applied"):
                    existing["status"] = "pending"
                    existing["attempt"] = int(existing.get("attempt") or 1) + 1
                    existing["intent"] = copy.deepcopy(
                        merged_intent if (intent is not None or extra_intent)
                        else existing.get("intent") or {})
                    existing["receipt"] = None
                    existing["result"] = None
                    existing["updated_at"] = now
                    existing.pop("ambiguous_reason", None)
                    self._write_effect_locked(existing)
                return copy.deepcopy(existing)
            rec = {
                "schema_version": 1,
                "effect_id": eid,
                "kind": kind_norm,
                "status": "pending",
                "intent": merged_intent,
                "receipt": None,
                "result": None,
                "root_task_id": str(root_task_id or ""),
                "metadata": copy.deepcopy(dict(metadata or {})),
                "attempt": 1,
                "created_at": now,
                "updated_at": now,
            }
            self._write_effect_locked(rec)
            return copy.deepcopy(rec)

    def acknowledge_effect(
        self,
        effect_id: str,
        receipt=None,
        *,
        status: str = "acknowledged",
        **fields,
    ) -> dict:
        """Durably record an effect RECEIPT. Idempotent: an already
        acknowledged effect keeps its first receipt and is never overwritten."""
        eid = str(effect_id or "").strip()
        if not eid:
            raise ValueError("effect_id is required")
        now = time.time()
        with self.lock:
            rec = self._load_effect_locked(eid)
            if rec is None:
                rec = {
                    "schema_version": 1,
                    "effect_id": eid,
                    "kind": _norm_effect_kind(fields.pop("kind", "unknown")),
                    "intent": {},
                    "root_task_id": str(fields.pop("root_task_id", "") or ""),
                    "metadata": {},
                    "attempt": 1,
                    "created_at": now,
                }
            if str(rec.get("status") or "") == "acknowledged":
                return copy.deepcopy(rec)
            if receipt is None:
                receipt_obj: dict = {}
            elif isinstance(receipt, dict):
                receipt_obj = copy.deepcopy(receipt)
            else:
                receipt_obj = {"value": copy.deepcopy(receipt)}
            rec["status"] = "acknowledged"
            rec["receipt"] = receipt_obj
            rec["result"] = copy.deepcopy(receipt_obj)
            rec["acknowledged_at"] = now
            rec["updated_at"] = now
            rec.pop("ambiguous_reason", None)
            for key, value in fields.items():
                rec[key] = copy.deepcopy(value)
            self._write_effect_locked(rec)
            return copy.deepcopy(rec)

    def record_effect_receipt(
        self,
        effect_id: str,
        kind: str = "write",
        receipt=None,
        *,
        intent: dict | None = None,
        root_task_id: str = "",
        metadata: dict | None = None,
        status: str = "acknowledged",
        **fields,
    ) -> dict:
        """Record an already-acknowledged effect in one durable atomic write."""
        eid = str(effect_id or "").strip()
        if not eid:
            raise ValueError("effect_id is required")
        now = time.time()
        with self.lock:
            rec = self._load_effect_locked(eid)
            if rec is not None and str(rec.get("status") or "") == "acknowledged":
                return copy.deepcopy(rec)
            if rec is None:
                rec = {
                    "schema_version": 1,
                    "effect_id": eid,
                    "attempt": 1,
                    "created_at": now,
                }
            rec["kind"] = _norm_effect_kind(kind or rec.get("kind"))
            rec["intent"] = copy.deepcopy(dict(
                intent if intent is not None else rec.get("intent") or {}))
            rec["root_task_id"] = str(
                root_task_id or rec.get("root_task_id") or "")
            if metadata is not None:
                rec["metadata"] = copy.deepcopy(dict(metadata))
            rec.setdefault("metadata", {})
            if receipt is None:
                receipt_obj: dict = {}
            elif isinstance(receipt, dict):
                receipt_obj = copy.deepcopy(receipt)
            else:
                receipt_obj = {"value": copy.deepcopy(receipt)}
            rec["status"] = str(status or "acknowledged")
            rec["receipt"] = receipt_obj
            rec["result"] = copy.deepcopy(receipt_obj)
            rec["acknowledged_at"] = now
            rec["updated_at"] = now
            rec.pop("ambiguous_reason", None)
            for key, value in fields.items():
                rec[key] = copy.deepcopy(value)
            self._write_effect_locked(rec)
            return copy.deepcopy(rec)

    record_effect = record_effect_receipt
    mark_effect_acknowledged = acknowledge_effect
    ack_effect = acknowledge_effect

    def get_effect(self, effect_id: str) -> dict | None:
        eid = str(effect_id or "").strip()
        if not eid:
            return None
        try:
            rec = self._read_effect_path(self._effect_path(eid))
        except ValueError:
            rec = None
        return copy.deepcopy(rec) if rec is not None else None

    load_effect = get_effect
    effect_record = get_effect

    def get_effect_receipt(self, effect_id: str):
        rec = self.get_effect(effect_id)
        if not rec or str(rec.get("status") or "") != "acknowledged":
            return None
        receipt = rec.get("receipt")
        return copy.deepcopy(receipt) if receipt is not None else {}

    effect_receipt = get_effect_receipt
    load_effect_receipt = get_effect_receipt
    acknowledged_receipt = get_effect_receipt

    def has_effect(self, effect_id: str, *, acknowledged: bool = False) -> bool:
        rec = self.get_effect(effect_id)
        if rec is None:
            return False
        if acknowledged:
            return str(rec.get("status") or "") == "acknowledged"
        return True

    def is_effect_acknowledged(self, effect_id: str) -> bool:
        return self.has_effect(effect_id, acknowledged=True)

    effect_applied = is_effect_acknowledged

    def list_effects(self, *, kind: str | None = None,
                     status: str | None = None,
                     root_task_id: str = "") -> list[dict]:
        out: list[dict] = []
        if not self.effects_dir.is_dir():
            return out
        kind_norm = _norm_effect_kind(kind) if kind else None
        for path in sorted(self.effects_dir.glob("*.json")):
            try:
                rec = self._read_effect_path(path)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if kind_norm and _norm_effect_kind(rec.get("kind")) != kind_norm:
                continue
            if status and str(rec.get("status") or "") != str(status):
                continue
            if root_task_id and str(rec.get("root_task_id") or "") != str(root_task_id):
                continue
            out.append(copy.deepcopy(rec))
        out.sort(key=lambda r: (float(r.get("created_at") or 0.0),
                                str(r.get("effect_id") or "")))
        return out

    def pending_effects(self, *, kind: str | None = None) -> list[dict]:
        return [r for r in self.list_effects(kind=kind)
                if str(r.get("status") or "") in ("pending", "ambiguous")]

    def acknowledged_effects(self, *, kind: str | None = None) -> list[dict]:
        return self.list_effects(kind=kind, status="acknowledged")

    def ambiguous_effects(self, *, kind: str | None = None) -> list[dict]:
        return self.list_effects(kind=kind, status="ambiguous")

    @staticmethod
    def _effect_intent_hash(intent: dict, names: tuple[str, ...]) -> tuple[bool, str | None]:
        for name in names:
            if name in intent:
                val = intent.get(name)
                return True, (str(val) if val is not None else None)
        return False, None

    def _reconcile_effect_default(self, rec: dict, *, root=None) -> tuple[str, dict, str]:
        kind = _norm_effect_kind(rec.get("kind"))
        intent = rec.get("intent") if isinstance(rec.get("intent"), dict) else {}
        if kind == "write":
            rel = str(intent.get("path") or intent.get("file")
                      or intent.get("rel") or "").strip()
            root_dir = (root or intent.get("root")
                        or intent.get("workspace_root")
                        or intent.get("workspace") or "")
            if not root_dir and self.root.name == "recovery" \
                    and self.root.parent.name == ".pedacito":
                root_dir = self.root.parent.parent
            if not rel or not str(root_dir or "").strip():
                return ("ambiguous", {}, "write effect has no recoverable root/path")
            try:
                dest = Path(str(root_dir)).resolve() / rel
                dest.resolve().relative_to(Path(str(root_dir)).resolve())
            except (OSError, ValueError):
                return ("ambiguous", {}, "write effect path is unsafe")
            try:
                if dest.is_symlink():
                    live_exists, live_sha = True, None
                elif dest.is_file():
                    live_exists = True
                    live_sha = sha256_bytes(dest.read_bytes())
                elif dest.exists():
                    live_exists, live_sha = True, None
                else:
                    live_exists, live_sha = False, None
            except OSError as exc:
                return ("ambiguous", {}, f"write effect target unreadable: {exc}")
            has_after, after_sha = self._effect_intent_hash(
                intent, ("after_sha", "post_sha", "target_sha",
                         "content_sha", "write_sha", "after_hash",
                         "new_sha", "sha256_after", "post_sha256",
                         "expected_after_sha"))
            after_exists = intent.get("after_exists")
            if "delete" in intent and intent.get("delete"):
                after_exists = False
                after_sha = None
                has_after = True
            if after_exists is False:
                after_sha = None
                has_after = True
            elif after_exists is True and after_sha is None:
                after_sha = ""
            has_before, before_sha = self._effect_intent_hash(
                intent, ("before_sha", "pre_sha", "expected_sha",
                         "original_sha", "prior_sha", "before_hash",
                         "old_sha", "sha256_before", "pre_sha256",
                         "expected_before_sha"))
            before_exists = intent.get("before_exists")
            if before_exists is False:
                before_sha = None
                has_before = True
            if has_after:
                target_exists = not (after_sha is None or after_exists is False)
                applied = ((target_exists and live_exists
                            and live_sha == after_sha)
                           or (not target_exists and not live_exists))
                if applied:
                    return ("acknowledged",
                            {"reconciled": True, "applied": True,
                             "path": rel, "sha": live_sha,
                             "exists": live_exists},
                            "")
                if has_before:
                    before_present = before_exists is not False and before_sha is not None
                    applied_before = ((before_present and live_exists
                                       and live_sha == before_sha)
                                      or (not before_present and not live_exists))
                    if applied_before:
                        return ("aborted",
                                {"reconciled": True, "applied": False,
                                 "retryable": True, "path": rel,
                                 "sha": live_sha, "exists": live_exists},
                                "effect did not land; safe to retry")
                return ("ambiguous", {},
                        f"write effect target for {rel!r} matches neither the "
                        "post-effect nor pre-effect state; reconcile before retry")
            return ("ambiguous", {},
                    "write effect intent has no post-effect digest to reconcile against")
        if kind == "inference_charge":
            if intent.get("acknowledged") is True or intent.get("confirmed") is True:
                return ("acknowledged", {"reconciled": True, "applied": True,
                                         "charge_acknowledged": True}, "")
            if intent.get("applied") is False:
                return ("aborted", {"reconciled": True, "applied": False,
                                    "retryable": True}, "")
            return ("ambiguous", {},
                    "inference charge outcome is unknown; never replay a "
                    "charge without confirming its receipt")
        if kind == "worker_dispatch":
            if intent.get("dispatched_receipt") is not None:
                return ("acknowledged", {"reconciled": True, "applied": True,
                                         "dispatch_receipt":
                                             intent.get("dispatched_receipt")}, "")
            if intent.get("acknowledged") is True or intent.get("confirmed") is True:
                return ("acknowledged", {"reconciled": True, "applied": True,
                                         "dispatch_acknowledged": True}, "")
            if intent.get("dispatched") is False or intent.get("applied") is False:
                return ("aborted", {"reconciled": True, "applied": False,
                                    "retryable": True}, "")
            return ("ambiguous", {},
                    "worker dispatch outcome is unknown; never re-dispatch "
                    "without reconciling its receipt")
        if intent.get("acknowledged") is True or intent.get("confirmed") is True:
            return ("acknowledged", {"reconciled": True, "applied": True}, "")
        return ("ambiguous", {}, f"effect kind {kind!r} needs explicit reconciliation")

    def _resolve_effect(
        self, rec: dict, *, reconciler=None, root=None
    ) -> tuple[str, dict, str]:
        if callable(reconciler):
            try:
                outcome = reconciler(copy.deepcopy(rec))
            except Exception as exc:  # noqa: BLE001 - reconcile reports ambiguity
                return ("ambiguous", {}, f"reconciler failed: {exc}")
            if outcome is None:
                return ("ambiguous", {}, "reconciler returned no verdict")
            if isinstance(outcome, str):
                text = outcome.strip().lower()
                if text in ("applied", "acknowledged", "ack", "done",
                            "completed", "success", "ok"):
                    return ("acknowledged", {"reconciled": True, "applied": True}, "")
                if text in ("not_applied", "aborted", "retry", "retryable",
                            "safe", "notapplied"):
                    return ("aborted", {"reconciled": True, "applied": False,
                                        "retryable": True}, "")
                return ("ambiguous", {}, f"reconciler verdict {outcome!r} is ambiguous")
            if isinstance(outcome, dict):
                status_txt = str(outcome.get("status") or "").lower()
                if outcome.get("ambiguous") is True or status_txt in (
                        "ambiguous", "unknown"):
                    return ("ambiguous", {},
                            str(outcome.get("reason") or "reconciler marked ambiguous"))
                if status_txt in ("applied", "acknowledged", "ack", "done",
                                  "completed", "success", "ok") or outcome.get("applied") is True or outcome.get("acknowledged") is True:
                    receipt = outcome.get("receipt")
                    if isinstance(receipt, dict):
                        payload = copy.deepcopy(receipt)
                    else:
                        payload = copy.deepcopy(outcome)
                    payload.setdefault("reconciled", True)
                    payload.setdefault("applied", True)
                    return ("acknowledged", payload, "")
                if status_txt in ("not_applied", "aborted", "retry", "retryable",
                                  "safe") or outcome.get("applied") is False or outcome.get("retryable") is True:
                    return ("aborted", {"reconciled": True, "applied": False,
                                        "retryable": True}, str(outcome.get("reason") or ""))
                return ("ambiguous", {},
                        str(outcome.get("reason") or "reconciler returned no usable verdict"))
            return ("ambiguous", {}, "reconciler returned an unsupported verdict")
        return self._reconcile_effect_default(rec, root=root)

    def reconcile_effects(
        self,
        effect_ids=None,
        *,
        reconciler=None,
        kinds=None,
        root=None,
        workspace_root=None,
        dry_run: bool = False,
    ) -> dict:
        """Reconcile pending/ambiguous effect records before any retry.

        Acknowledged effects are never re-executed; an effect whose intent is
        pending is checked against durable/reconciler evidence and becomes
        either acknowledged (already landed), aborted/not_applied (safe to
        retry), or ambiguous (retry refused until resolved).
        """
        if effect_ids is None:
            targets = self.pending_effects()
        else:
            if isinstance(effect_ids, str):
                effect_ids = [effect_ids]
            targets = []
            for eid in effect_ids:
                rec = self.get_effect(str(eid))
                if rec is not None:
                    targets.append(rec)
        if kinds is not None:
            if isinstance(kinds, str):
                kinds = [kinds]
            wanted = {_norm_effect_kind(k) for k in kinds}
            targets = [r for r in targets
                       if _norm_effect_kind(r.get("kind")) in wanted]
        acknowledged: list[str] = []
        aborted: list[str] = []
        ambiguous: list[str] = []
        effects: list[dict] = []
        now = time.time()
        for rec in targets:
            eid = str(rec.get("effect_id") or "")
            if not eid:
                continue
            if str(rec.get("status") or "") == "acknowledged":
                acknowledged.append(eid)
                effects.append(copy.deepcopy(rec))
                continue
            status, receipt, reason = self._resolve_effect(
                rec, reconciler=reconciler, root=root or workspace_root)
            updated = copy.deepcopy(rec)
            updated["updated_at"] = now
            if status == "acknowledged":
                updated["status"] = "acknowledged"
                updated["receipt"] = copy.deepcopy(receipt)
                updated["result"] = copy.deepcopy(receipt)
                updated["acknowledged_at"] = now
                updated["reconciled_at"] = now
                updated.pop("ambiguous_reason", None)
                acknowledged.append(eid)
            elif status == "aborted":
                updated["status"] = "aborted"
                updated["receipt"] = copy.deepcopy(receipt)
                updated["result"] = copy.deepcopy(receipt)
                updated["reconciled_at"] = now
                updated["reconcile_reason"] = reason
                updated.pop("ambiguous_reason", None)
                aborted.append(eid)
            else:
                updated["status"] = "ambiguous"
                updated["ambiguous_reason"] = reason
                updated["reconciled_at"] = now
                ambiguous.append(eid)
            if not dry_run:
                with self.lock:
                    # Re-read: never overwrite an acknowledgement written by a
                    # concurrent finisher while this reconciler was running.
                    current = self._load_effect_locked(eid)
                    if current is not None and str(current.get("status") or "") == "acknowledged"                             and updated.get("status") != "acknowledged":
                        updated = current
                    else:
                        self._write_effect_locked(updated)
            effects.append(copy.deepcopy(updated))
        return {
            "ok": not ambiguous,
            "reconciled": list(acknowledged) + list(aborted),
            "acknowledged": acknowledged,
            "aborted": aborted,
            "not_applied": list(aborted),
            "ambiguous": ambiguous,
            "effects": effects,
            "all_resolved": not ambiguous,
        }

    def reconcile_effect(self, effect_id: str, **kwargs) -> dict:
        return self.reconcile_effects([effect_id], **kwargs)

    def reconcile_before_retry(self, effect_ids=None, **kwargs) -> dict:
        result = self.reconcile_effects(effect_ids, **kwargs)
        if result.get("ambiguous"):
            ids = ", ".join(str(i) for i in result["ambiguous"][:5])
            rec = None
            for item in result.get("effects") or []:
                if str(item.get("effect_id")) in result["ambiguous"]:
                    rec = item
                    break
            raise EffectAmbiguousError(
                f"ambiguous effect(s) require reconciliation before retry: {ids}",
                effect_id=str(result["ambiguous"][0]),
                effect=rec)
        return result

    def run_effect_once(
        self,
        effect_id: str,
        kind: str,
        action,
        *,
        intent: dict | None = None,
        reconciler=None,
        root=None,
        workspace_root=None,
        root_task_id: str = "",
        metadata: dict | None = None,
    ) -> dict:
        """Execute ``action`` at most once for ``effect_id``.

        - An acknowledged effect returns its stored receipt and NEVER calls
          ``action`` again (acknowledged writes/charges/dispatches are never
          replayed).
        - A pending/ambiguous effect is reconciled first; if still ambiguous
          :class:`EffectAmbiguousError` is raised before retry.
        - A not-applied/aborted effect is safely attempted once, with a
          durable pending intent written before the action and a durable
          receipt written after it.
        """
        eid = str(effect_id or "").strip()
        if not eid:
            raise ValueError("effect_id is required")
        kind_norm = _norm_effect_kind(kind)
        existing = self.get_effect(eid)
        if existing is not None:
            status = str(existing.get("status") or "")
            if status == "acknowledged":
                receipt = copy.deepcopy(existing.get("receipt") or {})
                out = dict(receipt) if isinstance(receipt, dict) else {}
                out.update({
                    "ok": True,
                    "effect_id": eid,
                    "kind": existing.get("kind") or kind_norm,
                    "status": "acknowledged",
                    "replayed": False,
                    "reused": True,
                    "already_applied": True,
                    "receipt": receipt,
                })
                return out
            if status in ("pending", "ambiguous"):
                result = self.reconcile_effects(
                    [eid], reconciler=reconciler,
                    root=root or workspace_root, kinds=[kind_norm])
                if eid in result.get("ambiguous", []):
                    rec = self.get_effect(eid)
                    raise EffectAmbiguousError(
                        f"ambiguous {kind_norm} effect {eid!r}; refusing to "
                        "retry before reconciliation",
                        effect_id=eid, effect=rec)
                existing = self.get_effect(eid)
                if existing is not None and str(existing.get("status")) == "acknowledged":
                    receipt = copy.deepcopy(existing.get("receipt") or {})
                    out = dict(receipt) if isinstance(receipt, dict) else {}
                    out.update({
                        "ok": True,
                        "effect_id": eid,
                        "kind": existing.get("kind") or kind_norm,
                        "status": "acknowledged",
                        "replayed": False,
                        "reused": True,
                        "already_applied": True,
                        "receipt": receipt,
                    })
                    return out
        if existing is None:
            rec = self.begin_effect(eid, kind_norm, intent,
                                    root_task_id=root_task_id,
                                    metadata=metadata)
        else:
            rec = self.begin_effect(eid, kind_norm, intent,
                                    root_task_id=root_task_id,
                                    metadata=metadata, reset=True)
        if str(rec.get("status") or "") == "acknowledged":
            receipt = copy.deepcopy(rec.get("receipt") or {})
            out = dict(receipt) if isinstance(receipt, dict) else {}
            out.update({"ok": True, "effect_id": eid,
                        "kind": rec.get("kind") or kind_norm,
                        "status": "acknowledged", "replayed": False,
                        "reused": True, "already_applied": True,
                        "receipt": receipt})
            return out
        outcome = action()
        if isinstance(outcome, dict):
            receipt = copy.deepcopy(outcome)
        elif outcome is None:
            receipt = {}
        else:
            receipt = {"value": copy.deepcopy(outcome)}
        updated = self.acknowledge_effect(eid, receipt)
        out = dict(receipt)
        out.update({
            "ok": True,
            "effect_id": eid,
            "kind": updated.get("kind") or kind_norm,
            "status": "acknowledged",
            "replayed": False,
            "reused": False,
            "already_applied": False,
            "receipt": copy.deepcopy(updated.get("receipt") or receipt),
        })
        return out

    apply_effect_once = run_effect_once
    execute_effect_once = run_effect_once
    execute_effect = run_effect_once
    run_effect = run_effect_once
    run_once = run_effect_once
    apply_once = run_effect_once
    effect_once = run_effect_once
    reconcile_pending = reconcile_effects
    list_effect_receipts = list_effects
    ack_effect_receipt = acknowledge_effect

    def record_write_receipt(self, effect_id: str, receipt=None, **kwargs) -> dict:
        return self.record_effect_receipt(
            effect_id, "write", receipt, **kwargs)

    def record_inference_charge(self, effect_id: str, receipt=None,
                                **kwargs) -> dict:
        return self.record_effect_receipt(
            effect_id, "inference_charge", receipt, **kwargs)

    def record_worker_dispatch(self, effect_id: str, receipt=None,
                               **kwargs) -> dict:
        return self.record_effect_receipt(
            effect_id, "worker_dispatch", receipt, **kwargs)

    def undo_root_task(self, root, root_task_id: str, **kwargs) -> dict:
        """Convenience bridge to the checkpoint multi-run root-task undo."""
        from . import checkpoints
        return checkpoints.undo_root_task(root, root_task_id, **kwargs)

    # -- accepted workspace effects (WP00) --------------------------------
    @property
    def accepted_effects_dir(self) -> Path:
        """Durable directory of accepted workspace-effect records.

        Each record binds one accepted file operation (create/modify/delete)
        to a task/run/checkpoint acceptance identity, the exact pre/post
        image digests, and content-addressed blobs in this store.  Reversal
        plans use these records as the sole ownership authority: a file that
        is not named by an accepted-effect record is never overwritten by a
        selective undo.
        """
        return self.root / "accepted_effects"

    def _accepted_effect_path(self, effect_id: str) -> Path:
        key = str(effect_id or "").strip()
        if not key:
            raise ValueError("effect_id is required")
        return self.accepted_effects_dir / (
            sha256_bytes(key.encode("utf-8")) + ".json")

    def _read_accepted_effect_path(self, path: Path) -> dict | None:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("accepted effect record is corrupt") from exc
        return rec if isinstance(rec, dict) else None

    def _write_accepted_effect_locked(self, rec: dict) -> None:
        path = self._accepted_effect_path(str(rec.get("effect_id") or ""))
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(rec, sort_keys=True, ensure_ascii=False,
                              indent=1, default=str) + "\n").encode("utf-8")
        fd, tmp = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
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

    def _effect_norm_path(self, rel, workspace_root=None) -> str:
        root = workspace_root
        if root is None and self.root.name == "recovery" \
                and self.root.parent.name == ".pedacito":
            root = self.root.parent.parent
        if root is not None:
            try:
                return self._norm_target_rel(Path(root).resolve(), rel)
            except ValueError:
                raise
        raw = str(rel or "").replace("\\", "/").strip()
        while raw.startswith("./"):
            raw = raw[2:]
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if (not raw or raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":")
                or not parts or ".." in parts):
            raise ValueError(f"unsafe accepted effect path: {rel!r}")
        return "/".join(parts)

    def _effect_image(self, data, *, exists=None, sha=None,
                      workspace_root=None, path="") -> dict:
        if isinstance(data, dict):
            if data.get("exists") is False:
                return {"exists": False, "sha256": None, "size": 0,
                        "blob": None}
            for key in ("bytes", "data", "content", "text", "value"):
                if key in data and data.get(key) is not None:
                    return self._effect_image(
                        data.get(key), exists=True, sha=None,
                        workspace_root=workspace_root, path=path)
            d_sha = (data.get("sha256") or data.get("sha")
                     or data.get("blob"))
            if d_sha:
                return self._effect_image(
                    _UNSET, exists=True, sha=d_sha,
                    workspace_root=workspace_root, path=path)
            if data.get("exists") is True:
                return {"exists": True, "sha256": None, "size": 0,
                        "blob": None}
            return {"exists": False, "sha256": None, "size": 0, "blob": None}
        if data is _UNSET:
            if exists is False:
                return {"exists": False, "sha256": None, "size": 0,
                        "blob": None}
            if sha:
                digest = str(sha)
                if not is_sha256(digest):
                    raise ValueError(f"invalid accepted effect digest {sha!r}")
                try:
                    size = self.object_path(digest).stat().st_size
                except OSError:
                    size = 0
                return {"exists": True, "sha256": digest, "size": size,
                        "blob": digest}
            if exists is None and sha is None:
                return {"exists": False, "sha256": None, "size": 0,
                        "blob": None}
            return {"exists": bool(exists), "sha256": None, "size": 0,
                    "blob": None}
        if data is None:
            return {"exists": False, "sha256": None, "size": 0, "blob": None}
        if isinstance(data, str):
            data = data.encode("utf-8")
        elif isinstance(data, (bytearray, memoryview)):
            data = bytes(data)
        if not isinstance(data, (bytes,)):
            raise TypeError("effect image must be bytes, str or None")
        digest = self.put(data)
        return {"exists": True, "sha256": digest, "size": len(data),
                "blob": digest}

    def record_accepted_effect(
        self,
        path: str,
        *,
        before=_UNSET,
        after=_UNSET,
        before_bytes=_UNSET,
        after_bytes=_UNSET,
        before_exists=None,
        before_sha=None,
        after_exists=None,
        after_sha=None,
        operation: str = "",
        task_id: str = "",
        run_id: str = "",
        root_task_id: str = "",
        acceptance_id: str = "",
        acceptance_type: str = "checkpoint",
        checkpoint_id: str = "",
        effect_id: str = "",
        sequence: int = 0,
        hunk=None,
        metadata: dict | None = None,
        workspace_root=None,
        status: str = "accepted",
    ) -> dict:
        """Durably record one accepted workspace effect and return it.

        The record carries task/run identity (``task_id``, ``run_id``,
        ``root_task_id``), acceptance identity (``acceptance_id``,
        ``acceptance_type``, ``checkpoint_id``), the normalised ``path`` and
        ``operation``, and exact pre/post images.  Image bytes live in the
        content-addressed blob store and the record stores their SHA-256,
        size, existence and blob key, so playback can verify exact bytes.
        """
        rel = self._effect_norm_path(path, workspace_root=workspace_root)
        b_data = before_bytes if before_bytes is not _UNSET else before
        a_data = after_bytes if after_bytes is not _UNSET else after
        if (b_data is _UNSET and a_data is _UNSET
                and isinstance(hunk, dict)):
            for key in ("before", "before_bytes", "before_text",
                        "before_content", "preimage", "pre_image", "pre",
                        "old_text", "old", "original"):
                if key in hunk:
                    b_data = hunk.get(key)
                    break
            for key in ("after", "after_bytes", "after_text",
                        "after_content", "postimage", "post_image", "post",
                        "new_text", "new", "revised"):
                if key in hunk:
                    a_data = hunk.get(key)
                    break
            if b_data is _UNSET and hunk.get("before_exists") is False:
                b_data = None
            if a_data is _UNSET and hunk.get("after_exists") is False:
                a_data = None
            if b_data is _UNSET and hunk.get("before_sha"):
                before_sha = hunk.get("before_sha")
            if a_data is _UNSET and hunk.get("after_sha"):
                after_sha = hunk.get("after_sha")
        before_img = self._effect_image(
            b_data, exists=before_exists, sha=before_sha,
            workspace_root=workspace_root, path=rel)
        after_img = self._effect_image(
            a_data, exists=after_exists, sha=after_sha,
            workspace_root=workspace_root, path=rel)
        op = str(operation or "").strip().lower().replace("-", "_")
        if not op:
            if before_img.get("exists") and after_img.get("exists"):
                op = "modify"
            elif after_img.get("exists"):
                op = "create"
            elif before_img.get("exists"):
                op = "delete"
            else:
                op = "noop"
        eid = str(effect_id or "").strip()
        now = time.time()
        if not eid:
            seed = (f"{acceptance_id or checkpoint_id or run_id}:{run_id}:"
                    f"{rel}:{sequence}:{time.time_ns()}:{os.getpid()}")
            eid = "ae_" + sha256_bytes(seed.encode("utf-8"))[:24]
        rec = {
            "schema_version": 1,
            "effect_id": eid,
            "kind": "accepted_effect",
            "status": str(status or "accepted"),
            "path": rel,
            "operation": op,
            "op": op,
            "task_id": str(task_id or ""),
            "run_id": str(run_id or ""),
            "root_task_id": str(root_task_id or ""),
            "acceptance_id": str(acceptance_id or checkpoint_id or ""),
            "acceptance_type": str(acceptance_type or "checkpoint"),
            "checkpoint_id": str(checkpoint_id or ""),
            "sequence": int(sequence or 0),
            "before": before_img,
            "after": after_img,
            "before_exists": bool(before_img.get("exists")),
            "before_sha": before_img.get("sha256"),
            "after_exists": bool(after_img.get("exists")),
            "after_sha": after_img.get("sha256"),
            "pre_sha": before_img.get("sha256"),
            "post_sha": after_img.get("sha256"),
            "pre_image": dict(before_img),
            "post_image": dict(after_img),
            "hunk": copy.deepcopy(hunk) if hunk is not None else None,
            "metadata": copy.deepcopy(dict(metadata or {})),
            "created_at": now,
            "updated_at": now,
        }
        with self.lock:
            existing = self._read_accepted_effect_path(
                self._accepted_effect_path(eid))
            if isinstance(existing, dict):
                rec["created_at"] = existing.get("created_at", now)
            self._write_accepted_effect_locked(rec)
        return copy.deepcopy(rec)

    def get_accepted_effect(self, effect_id: str) -> dict | None:
        eid = str(effect_id or "").strip()
        if not eid:
            return None
        try:
            rec = self._read_accepted_effect_path(
                self._accepted_effect_path(eid))
        except ValueError:
            rec = None
        return copy.deepcopy(rec) if isinstance(rec, dict) else None

    def list_accepted_effects(
        self,
        *,
        task_id: str = "",
        run_id: str = "",
        root_task_id: str = "",
        acceptance_id: str = "",
        checkpoint_id: str = "",
        path: str = "",
        status: str = "",
        strict: bool = False,
    ) -> list[dict]:
        out: list[dict] = []
        if not self.accepted_effects_dir.is_dir():
            return out
        want_path = ""
        if path:
            try:
                want_path = self._effect_norm_path(path)
            except ValueError:
                want_path = str(path).replace("\\", "/")
        for p in sorted(self.accepted_effects_dir.glob("*.json")):
            try:
                rec = self._read_accepted_effect_path(p)
            except ValueError:
                if strict:
                    raise
                continue
            if not isinstance(rec, dict):
                continue
            if task_id and str(rec.get("task_id") or "") != str(task_id):
                continue
            if run_id and str(rec.get("run_id") or "") != str(run_id):
                continue
            if root_task_id and str(rec.get("root_task_id") or "") != str(root_task_id):
                continue
            if checkpoint_id and str(rec.get("checkpoint_id") or "") != str(checkpoint_id):
                continue
            if acceptance_id and str(rec.get("acceptance_id") or "") != str(acceptance_id):
                continue
            if path and str(rec.get("path") or "") != want_path:
                continue
            if status and str(rec.get("status") or "") != str(status):
                continue
            out.append(copy.deepcopy(rec))
        out.sort(key=lambda r: (int(r.get("sequence") or 0),
                                float(r.get("created_at") or 0.0),
                                str(r.get("effect_id") or "")))
        return out

    def accepted_effects(self, **kwargs) -> list[dict]:
        return self.list_accepted_effects(**kwargs)

    load_accepted_effect = get_accepted_effect
    accepted_effect_record = get_accepted_effect
    accepted_effect_records = accepted_effects

    def accepted_effects_for_checkpoint(self, checkpoint_id: str,
                                        **kwargs) -> list[dict]:
        return self.list_accepted_effects(
            checkpoint_id=str(checkpoint_id or ""), **kwargs)

    def accepted_effects_for_run(self, run_id: str,
                                 **kwargs) -> list[dict]:
        return self.list_accepted_effects(
            run_id=str(run_id or ""), **kwargs)

    def accepted_effects_for_task(self, task_id: str,
                                  **kwargs) -> list[dict]:
        return self.list_accepted_effects(
            task_id=str(task_id or ""), **kwargs)

    def verify_accepted_effect(self, rec: dict) -> tuple[bool, str]:
        """Verify both image blobs of one accepted-effect record."""
        if not isinstance(rec, dict):
            return False, "accepted effect record is not an object"
        for side in ("before", "after"):
            img = rec.get(side)
            exists = rec.get(f"{side}_exists")
            sha = rec.get(f"{side}_sha")
            if isinstance(img, dict):
                if "exists" in img:
                    exists = img.get("exists")
                if img.get("sha256") is not None:
                    sha = img.get("sha256")
            if exists:
                if not is_sha256(sha):
                    return False, f"accepted effect has no valid {side} digest"
                if not self.verify(sha):
                    return False, (f"accepted effect {side} image is missing "
                                   "or failed its integrity check")
        return True, ""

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

    def _git_staged_index_state(self, ws_root: Path, rel: str):
        """`(is_repo, staged_differs, index_sha_or_None, error)` for `rel`.

        Read-only: never invokes a mutating git command, so staged/unstaged
        outside edits remain byte-for-byte untouched."""
        env = dict(os.environ)
        env["GIT_OPTIONAL_LOCKS"] = "0"
        try:
            probe = subprocess.run(
                ["git", "-C", str(ws_root), "rev-parse",
                 "--is-inside-work-tree"],
                shell=False, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=2, stdin=subprocess.DEVNULL,
                env=env)
        except (OSError, subprocess.SubprocessError):
            return (False, False, None, "")
        if probe.returncode != 0 or (probe.stdout or "").strip() != "true":
            return (False, False, None, "")
        try:
            staged = subprocess.run(
                ["git", "-C", str(ws_root), "diff", "--cached",
                 "--name-only", "-z", "--", rel],
                shell=False, capture_output=True, timeout=2,
                stdin=subprocess.DEVNULL, env=env)
            if staged.returncode != 0:
                return (True, False, None, "")
            rels = {p for p in staged.stdout.decode("utf-8", "replace").split("\0")
                    if p}
            if rel not in rels:
                return (True, False, None, "")
            proc = subprocess.run(
                ["git", "-C", str(ws_root), "cat-file", "-p", ":" + rel],
                shell=False, capture_output=True, timeout=2,
                stdin=subprocess.DEVNULL, env=env)
            if proc.returncode != 0:
                return (True, True, None, "")
            return (True, True, sha256_bytes(proc.stdout or b""), "")
        except (OSError, subprocess.SubprocessError) as exc:
            return (True, False, None, str(exc))

    def selective_rollback(
        self,
        workspace_root: str | Path,
        manifest: dict[str, str | None],
        targets=None,
        *,
        expected_hashes: dict[str, str] | None = None,
        dry_run: bool = False,
        operation_id: str = "",
        root_task_id: str = "",
        record_receipts: bool = False,
        check_git_index: bool = True,
        before_hashes: dict[str, str] | None = None,
        expected_before_hashes: dict[str, str] | None = None,
        effect_intent: dict | None = None,
    ) -> dict:
        """Selectively roll back ``targets`` from ``manifest`` while preserving
        all external edits on non-target files byte-for-byte (including staged
        and unstaged git changes).

        Validates the SHA-256 integrity of every target blob BEFORE modifying
        any file on disk: a missing, malformed, or tampered blob aborts cleanly
        with ``ValueError`` and leaves the workspace untouched. An overlapping
        edit on a target path (working-tree preimage mismatch or staged index
        change whose content differs from the target) raises
        :class:`RecoveryConflictError` -- a recoverable ``ValueError`` that
        never mutates any file.

        With ``operation_id`` every write/delete is wrapped in a durable effect
        intent/receipt pair. A process death before the receipt leaves a pending
        intent that is reconciled against the file state on retry: an effect
        that already landed is acknowledged without rewriting the file, an
        effect that did not land is safely applied once, and any other state is
        refused as ambiguous.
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
        for raw_rel, sha in {
                **(before_hashes or {}),
                **(expected_before_hashes or {})}.items():
            norm_expected.setdefault(
                self._norm_target_rel(ws_root, raw_rel), str(sha or ""))

        use_effects = bool(str(operation_id or "").strip())
        op_id = str(operation_id or "").strip()
        extra_intent = dict(effect_intent or {})

        # Phase 1: Validate every selected entry's SHA-256 integrity (and any
        # expected pre-rollback disk hashes/effect receipts) BEFORE mutating
        # anything on disk.
        verified_bytes: dict[str, bytes] = {}
        skipped: list[str] = []
        already_applied: list[str] = []
        live_states: dict[str, tuple[bool, str | None]] = {}
        effect_ids: list[str] = []
        for rel in selected:
            if rel not in norm_manifest:
                skipped.append(rel)
                continue
            sha = norm_manifest[rel]
            if sha is not None:
                if not is_sha256(sha):
                    raise ValueError(
                        f"selective rollback failed SHA-256 validation for "
                        f"{rel!r}: invalid digest {sha!r}"
                    )
                try:
                    data = self.get(sha)
                except (KeyError, FileNotFoundError) as exc:
                    raise ValueError(
                        f"selective rollback missing recovery blob {sha} "
                        f"for {rel!r}"
                    ) from exc
                verified_bytes[rel] = data

            dest = ws_root / rel
            try:
                if dest.is_symlink():
                    live_exists, live_sha = True, None
                elif dest.is_file():
                    live_exists = True
                    live_sha = sha256_bytes(dest.read_bytes())
                elif dest.exists():
                    live_exists, live_sha = True, None
                else:
                    live_exists, live_sha = False, None
            except OSError:
                live_exists, live_sha = True, None
            live_states[rel] = (live_exists, live_sha)
            target_exists = sha is not None
            at_target = ((target_exists and live_exists and live_sha == sha)
                         or (not target_exists and not live_exists))

            eid = ""
            if use_effects:
                eid = f"{op_id}:write:{rel}"
                effect_ids.append(eid)
                rec = self.get_effect(eid)
                if rec is not None:
                    status = str(rec.get("status") or "")
                    if status == "acknowledged":
                        if not at_target:
                            raise RecoveryConflictError(
                                f"overlap conflict on {rel!r}: an acknowledged "
                                "write effect already landed here but the "
                                "working tree changed afterwards",
                                code="overlap_conflict", path=rel,
                                expected=("" if sha is None else sha),
                                actual=("" if live_sha is None else live_sha),
                                hint=("Preserve the newer edit or reconcile "
                                      "the path, then retry the undo; no "
                                      "files were modified."))
                        already_applied.append(rel)
                        continue
                    if status in ("pending", "ambiguous"):
                        reconciled = self.reconcile_effects(
                            [eid], root=ws_root, dry_run=dry_run)
                        rec = self.get_effect(eid)
                        status = str((rec or {}).get("status") or "")
                        if status == "acknowledged":
                            if not at_target:
                                raise RecoveryConflictError(
                                    f"overlap conflict on {rel!r}: reconciled "
                                    "effect landed but the working tree "
                                    "changed afterwards",
                                    code="overlap_conflict", path=rel,
                                    expected=("" if sha is None else sha),
                                    actual=("" if live_sha is None else live_sha),
                                    hint=("Preserve the newer edit or "
                                          "reconcile the path, then retry; no "
                                          "files were modified."))
                            already_applied.append(rel)
                            continue
                        if status == "ambiguous" or (
                                eid in (reconciled.get("ambiguous") or [])):
                            rec = self.get_effect(eid)
                            raise EffectAmbiguousError(
                                f"ambiguous write effect for {rel!r}; "
                                "reconcile it before retrying the undo",
                                effect_id=eid, effect=rec)
                        # aborted/not_applied -> safe to apply once below

            if (not at_target and rel in norm_expected
                    and rel not in already_applied):
                cur_sha_str = (live_sha if live_exists and live_sha is not None
                               else "")
                if cur_sha_str != norm_expected[rel]:
                    raise RecoveryConflictError(
                        f"selective rollback preimage mismatch for {rel!r}: "
                        f"expected {norm_expected[rel]!r}, got {cur_sha_str!r}",
                        code="overlap_conflict", path=rel,
                        expected=norm_expected[rel], actual=cur_sha_str,
                        hint=("The file changed outside the run (working-tree "
                              "or staged overlap). Preserve the outside edit, "
                              "or pass --force / reconcile the path before "
                              "retrying; no files were modified."))

            if at_target:
                # Nothing to write; still avoid touching unrelated staged
                # index state.
                continue

            if check_git_index and not dry_run:
                is_repo, staged, index_sha, _err = \
                    self._git_staged_index_state(ws_root, rel)
                if is_repo and staged:
                    target_sha_cmp = sha if sha is not None else None
                    if index_sha != target_sha_cmp:
                        raise RecoveryConflictError(
                            f"staged changes overlap reversal of {rel!r}: the "
                            "git index content differs from the undo target",
                            code="staged_overlap", path=rel,
                            expected=("" if target_sha_cmp is None
                                      else target_sha_cmp),
                            actual=("" if index_sha is None else index_sha),
                            hint=("Commit, stash or unstage the staged change "
                                  "for this path (keeping the working copy) "
                                  "and retry; staged/unstaged changes are "
                                  "preserved and no files were modified."))

        # Phase 2: Apply only to `selected` files (never touch non-targets).
        restored: list[str] = []
        deleted: list[str] = []
        identical: list[str] = []
        verified_shas: dict[str, str] = {}
        applied_effects: list[str] = []
        for rel in selected:
            if rel not in norm_manifest:
                continue
            dest = ws_root / rel
            sha = norm_manifest[rel]
            if rel in already_applied:
                if sha is not None:
                    identical.append(rel)
                    verified_shas[rel] = sha
                continue
            live_exists, live_sha = live_states.get(
                rel, (dest.exists(), None))
            eid = f"{op_id}:write:{rel}" if use_effects else ""

            if sha is None:
                if dest.is_file() or dest.is_symlink():
                    if not dry_run:
                        if use_effects:
                            intent = {
                                "root": str(ws_root),
                                "path": rel,
                                "before_exists": bool(live_exists),
                                "before_sha": live_sha,
                                "after_exists": False,
                                "after_sha": None,
                                "delete": True,
                                "operation_id": op_id,
                                "root_task_id": str(root_task_id or ""),
                                **extra_intent,
                            }
                            self.begin_effect(eid, "write", intent,
                                              root_task_id=root_task_id)
                        dest.unlink()
                        if use_effects:
                            self.acknowledge_effect(eid, {
                                "applied": True, "path": rel,
                                "deleted": True, "operation_id": op_id})
                            applied_effects.append(eid)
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
                if use_effects:
                    intent = {
                        "root": str(ws_root),
                        "path": rel,
                        "before_exists": bool(live_exists),
                        "before_sha": live_sha,
                        "after_exists": True,
                        "after_sha": sha,
                        "operation_id": op_id,
                        "root_task_id": str(root_task_id or ""),
                        **extra_intent,
                    }
                    self.begin_effect(eid, "write", intent,
                                      root_task_id=root_task_id)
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
                    if use_effects:
                        self.acknowledge_effect(eid, {
                            "applied": True, "path": rel, "sha": sha,
                            "operation_id": op_id})
                        applied_effects.append(eid)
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
            "already_applied": sorted(already_applied),
            "effect_ids": effect_ids,
            "applied_effects": applied_effects,
            "operation_id": op_id,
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
