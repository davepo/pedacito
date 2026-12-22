"""Durable write-ahead task journal for crash / SIGKILL recovery (D7).

Every autonomous task writes a single-line JSONL journal under
``<root>/.pedacito/journal/<wal_id>.jsonl``. Each ``append`` is one
newline-terminated JSON object, flushed and (by default) ``fsync``-ed so a
``SIGKILL`` / ``TerminateProcess`` / power loss can only lose the trailing,
partial line -- never a committed record.

The journal is a *write-ahead* record of what a task did, so a crashed run can
be detected (``find_incomplete_tasks`` / ``list_recovery``) and rolled back
(``rollback_incomplete_task`` / ``recover``) by restoring its last recorded
checkpoint.

Identity, redaction and durability (WP-4105A):

* The WAL file is named by a fresh **UUID** (``<wal_id>.jsonl``), never by the
  task title. Two same-title / simultaneous / crashed runs therefore never
  share a file, and a new run's identity is always independent. Reopening an
  interrupted run requires the explicit ``wal_id``; constructing a journal
  without one always mints a new run.
* The human title, session id and every error are **redacted** before they are
  serialised, so no secret or task prose ever reaches the journal bytes (and
  none reaches a filename).
* An ``fsync``/write failure is **surfaced**, not swallowed: ``TaskJournal``
  exposes ``durable`` and ``error``, and a best-effort ``fsync_error`` marker
  is appended so a later reader knows the durability guarantee was lost and
  refuses to claim recoverability.
* ``recover`` never marks a task terminal unless every requested operation
  succeeded, and it re-reads / revalidates the journal under the cross-process
  project lock to avoid a TOCTOU race.

Legacy (pre-v0.4.1) journals were named by a sanitised title and carry no
``version``/``wal_id``; they remain **read-only compatible**: the scanner and
``read_journal`` parse them, and recovery can still address them by title.

This module is deliberately import-light: it only touches ``safety`` (for
redaction) and, lazily, ``checkpoints`` / ``worktree`` during recovery.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

JOURNAL_DIR = "journal"

# Record schema version written by the current code. Legacy (pre-v0.4.1)
# journals carry no ``version``/``wal_id``; ``read_journal`` still parses them.
WAL_VERSION = 2

# A durable, bounded cap on the stored (redacted) title so a huge task prompt
# is never persisted verbatim into the journal metadata.
TITLE_BOUND = 400

JOURNAL_EVENT_TYPES = (
    "task_start", "step", "model_call", "edit", "checkpoint",
    "subprocess", "permission", "review", "task_end",
    "rate_limit_pause", "rate_limit_resume", "cost_pause",
)

# Kinds written by the journal itself (not task events) that the recovery
# scanner must understand.
FSYNC_ERROR_KIND = "fsync_error"

# Resume requires a validated durable completed-step boundary recorded after
# the pre-run checkpoint (a post checkpoint, step edit, review, or subprocess
# record). Arbitrary mid-tool crash replay is deliberately outside this
# contract; resume reconciles ambiguous in-flight effects by restoring the
# latest bound checkpoint before marking the run resumable.
_RESUMABLE_EVENT_KINDS = frozenset({
    "step", "edit", "subprocess", "review", "model_call",
})


def _safe_task_id(task_id: str) -> str:
    """A filesystem-safe stem for a *legacy* title-named journal file.

    Only used to locate pre-v0.4.1 title-named WALs (read-only compatibility).
    New journals are always named by UUID, never by this stem.
    """
    text = "".join(
        c if c.isalnum() or c in "-_." else "-"
        for c in str(task_id or "task").strip()
    )
    text = re.sub(r"-{2,}", "-", text).strip("-._")[:120]
    return text or "task"


def _valid_uuid(value: Any) -> bool:
    """True when `value` is a valid UUID string (a WAL identity)."""
    try:
        uuid.UUID(str(value or ""))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _redact(value: Any) -> Any:
    """Recursively redact string keys AND values so no secret-shaped text is
    ever persisted -- including arbitrary dictionary keys.

    Persisted WAL entries store local recovery metadata (worktree paths,
    project roots) that must survive read-back on restart/cleanup, so pass
    ``redact_paths=False`` per ``safety.scrub`` while still redacting secrets.
    """
    from . import safety
    if isinstance(value, str):
        return safety.scrub(value, redact_paths=False)
    if isinstance(value, dict):
        return {safety.scrub(str(k), redact_paths=False): _redact(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


@dataclass(frozen=True)
class JournalRecord:
    """One committed journal entry."""

    seq: int
    ts: float
    task_id: str
    session_id: str
    kind: str
    data: dict[str, Any]
    wal_id: str = ""
    durable: bool = True


def _fsync(fh) -> None:
    """``os.fsync`` indirection: the single seam for disk-error tests."""
    os.fsync(fh.fileno())


class TaskJournal:
    """Append-only JSONL journal for one task, thread-safe and crash-durable."""

    def __init__(
        self,
        root: Path | str,
        task_id: str,
        session_id: str = "",
        *,
        fsync: bool = True,
        redact: bool = True,
        wal_id: str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.task_id = str(task_id or "task")
        self.session_id = str(session_id or "")
        self.fsync = bool(fsync)
        # Serialization always redacts metadata and data (see ``_append_locked``
        # / ``_write_line``); the ``redact`` flag is retained only for call-site
        # compatibility and no longer changes what is written.
        self.redact = bool(redact)
        # Durable identity: a UUID separate from the title. An explicit
        # ``wal_id`` reopens an existing run; without one this is a NEW run.
        self.wal_id = str(wal_id) if wal_id and _valid_uuid(wal_id) \
            else uuid.uuid4().hex
        self.durable = True
        self.error = ""
        self._seq = 0
        self._closed = False
        self._enabled = False
        try:
            root_path = Path(root)
        except (TypeError, ValueError):
            root_path = None
        self._path: Path | None = None
        if root_path is not None and str(root_path):
            from . import instance_paths
            self._path = (instance_paths.project_state_dir(root_path)
                          / JOURNAL_DIR / f"{self.wal_id}.jsonl")
            self._enabled = True
            if wal_id and _valid_uuid(wal_id):
                self._resume_from_disk()
        # A journal is durable only when it fsyncs AND writes to a real file:
        # ``fsync=False`` or a disabled journal (no root) can never claim
        # durable/terminal success.
        self.durable = self.fsync and self._enabled

    def _resume_from_disk(self) -> None:
        """Resume ``seq`` (and title) from an existing journal file.

        Only reached on an *explicit* reopen (``wal_id`` was provided): the
        filename is the WAL id, so the records belong to this exact run. A
        fresh construction (new UUID) never has an existing file to read.
        """
        path = self._path
        if path is None or not path.is_file():
            return
        records, _, _, _ = _read_journal_with_status(path)
        if not records:
            return
        self._seq = max(r.seq for r in records)
        last = records[-1]
        if last.task_id:
            self.task_id = last.task_id

    @property
    def path(self) -> Path:
        """The journal file path (exists conceptually even if not yet written)."""
        if self._path is None:
            return Path(f"{self.wal_id}.jsonl")
        return self._path

    def append(self, kind: str, **data: Any) -> JournalRecord:
        """Write one journal line and return its ``JournalRecord``.

        A missing/read-only ``root`` makes the journal a no-op that still
        returns an in-memory record, so callers never have to guard. An
        ``fsync``/write failure does not raise either: it sets ``durable`` to
        False and records ``error``, so the failure is surfaced, never hidden.
        """
        with self._lock:
            if self._closed:
                self._seq += 1
                return JournalRecord(
                    seq=self._seq, ts=time.time(), task_id=self.task_id,
                    session_id=self.session_id, kind=str(kind),
                    data=_redact(dict(data)),
                    wal_id=self.wal_id)
            return self._append_locked(kind, data)

    def _append_locked(self, kind: str, data: dict[str, Any]) -> JournalRecord:
        self._seq += 1
        rec = JournalRecord(
            seq=self._seq, ts=time.time(), task_id=self.task_id,
            session_id=self.session_id, kind=str(kind),
            data=_redact(dict(data)),
            wal_id=self.wal_id)
        if self._enabled and self._path is not None:
            try:
                self._write_line(rec)
            except OSError as exc:
                self.durable = False
                self.error = str(exc)
                self._write_fsync_error(str(exc))
        return rec

    def _write_line(self, rec: JournalRecord) -> None:
        path = self._path
        assert path is not None
        path.parent.mkdir(parents=True, exist_ok=True)
        # Metadata is redacted unconditionally: the title, session id and kind
        # may carry secrets and must never be serialised raw.
        title = str(_redact(rec.task_id))[:TITLE_BOUND]
        payload = json.dumps({
            "version": WAL_VERSION,
            "wal_id": rec.wal_id,
            "seq": rec.seq,
            "ts": rec.ts,
            "task_id": title,
            "session_id": _redact(rec.session_id),
            "kind": _redact(rec.kind),
            "durable": bool(self.durable),
            "data": rec.data,
        }, ensure_ascii=True, separators=(",", ":"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(payload + "\n")
            fh.flush()
            if self.fsync:
                _fsync(fh)

    def _write_fsync_error(self, message: str) -> None:
        """Best-effort marker that durability was lost (no fsync: it is already
        failing). The error text is redacted before it is persisted.

        This marker is itself best-effort and may be lost in the very crash it
        records: there is no absolute guarantee it survives. The live caller
        (``durable=False`` in memory) must refuse further mutation, and the
        per-record ``durable`` flag below is the durable signal.
        """
        path = self._path
        if path is None:
            return
        try:
            self._seq += 1
            payload = json.dumps({
                "version": WAL_VERSION,
                "wal_id": self.wal_id,
                "seq": self._seq,
                "ts": time.time(),
                "task_id": str(_redact(self.task_id))[:TITLE_BOUND],
                "session_id": _redact(self.session_id),
                "kind": _redact(FSYNC_ERROR_KIND),
                "durable": False,
                "data": {"error": str(_redact(str(message)))},
            }, ensure_ascii=True, separators=(",", ":"))
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(payload + "\n")
                fh.flush()
        except OSError:
            pass

    def close(self, status: str = "completed", **summary: Any) -> None:
        """Append a terminal ``task_end`` record (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._append_locked("task_end",
                                {"status": str(status), **summary})

    def record_pause(self, reason: str, *, provider: str = "",
                     retry_after_s: float = 0.0, reset_at: float = 0.0,
                     checkpoint_id: str = "",
                     resume_payload: dict | None = None,
                     spent_usd: float = 0.0,
                     max_cost_usd: float = 0.0,
                     subagent_cost_usd: float = 0.0) -> JournalRecord:
        """Durably describe a rate-limit or budget pause.

        A ``cost_pause`` carries the live dollar telemetry (``spent_usd``,
        ``max_cost_usd``, ``subagent_cost_usd``) so the resumed run can report
        exactly what the ``--max-cost`` breaker stopped.
        """
        kind = "rate_limit_pause" if provider or retry_after_s or reset_at \
            else "cost_pause"
        return self.append(
            kind, reason=str(reason or ""), provider=str(provider or ""),
            retry_after_s=max(0.0, float(retry_after_s or 0.0)),
            reset_at=max(0.0, float(reset_at or 0.0)),
            checkpoint_id=str(checkpoint_id or ""),
            resume_payload=dict(resume_payload or {}),
            spent_usd=max(0.0, float(spent_usd or 0.0)),
            max_cost_usd=max(0.0, float(max_cost_usd or 0.0)),
            subagent_cost_usd=max(0.0, float(subagent_cost_usd or 0.0)))


def read_journal(path: Path) -> list[JournalRecord]:
    """Parse every committed line of a journal file.

    Tolerates a truncated/corrupt trailing line left by ``SIGKILL`` /
    ``TerminateProcess`` / power loss: the partial JSON line is ignored and
    every earlier committed record is returned cleanly. Legacy (unversioned)
    records without ``wal_id`` are parsed with ``wal_id=""``.
    """
    return _read_journal_with_status(path)[0]


def _read_journal_with_status(path: Path) -> tuple[list[JournalRecord], bool, bool, bool]:
    """``(records, torn, corrupt, non_durable)`` for one journal file.

    ``torn`` is True when the *trailing* line is a crash artifact: a partial
    line, or a valid JSON object that was never newline-terminated (the WAL
    contract writes ``payload + "\\n"``; a record without its terminating
    newline was never fully committed). ``corrupt`` is True for real corruption
    that must fail closed. ``non_durable`` is True when any record carries a
    genuine ``durable: false``.

    A **UUID-named** journal is a v2 WAL and is validated strictly: every
    record must have ``version == WAL_VERSION``, an exact nonempty ``wal_id``
    matching the file, an actual *boolean* ``durable`` field, a positive
    monotonic integer ``seq`` and a finite ``ts``. A missing/wrong-typed field
    (e.g. the string ``"false"`` for ``durable``) marks the record corrupt,
    never silently accepted as legacy. A **legacy title-named** journal is
    parsed leniently for read-only compatibility but is never trusted as
    recoverable, and string flags are never coerced.
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError:
        return [], False, False, False
    if not raw:
        return [], False, False, False
    terminated = raw.endswith(b"\n")      # every committed record is newline-terminated
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    records: list[JournalRecord] = []
    torn = False
    corrupt = False
    non_durable = False
    n = len(lines)
    prev_seq = -1
    expected_wal_id = path.stem if _valid_uuid(path.stem) else ""
    strict = bool(expected_wal_id)        # UUID-named file -> enforce the v2 schema
    for i, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        is_last = i == n - 1
        if is_last and not terminated:
            torn = True                   # no newline: not a committed record
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            if is_last:
                torn = True               # truncated trailing line: crash artifact
            else:
                corrupt = True            # garbage mid-file: real corruption
            continue
        if not isinstance(obj, dict) or "kind" not in obj:
            corrupt = True
            continue

        # --- version (v2 requires the exact supported version) ---
        if strict and obj.get("version") != WAL_VERSION:
            corrupt = True
            continue

        # --- wal_id (v2 requires an exact nonempty match to the file) ---
        wal_raw = obj.get("wal_id")
        if strict:
            if not isinstance(wal_raw, str) or wal_raw != expected_wal_id:
                corrupt = True
                continue
            wal_id = wal_raw
        else:
            wal_id = str(wal_raw) if isinstance(wal_raw, str) else ""

        # --- seq (v2 requires a positive monotonic integer) ---
        seq_raw = obj.get("seq")
        if strict:
            if not isinstance(seq_raw, int) or isinstance(seq_raw, bool) \
                    or seq_raw <= 0:
                corrupt = True
                continue
            seq = seq_raw
        else:
            if isinstance(seq_raw, bool):
                corrupt = True
                continue
            try:
                seq = int(seq_raw or 0)
            except (TypeError, ValueError):
                corrupt = True
                continue
        if seq <= prev_seq:
            corrupt = True                # duplicate or non-monotonic sequence
            continue
        prev_seq = seq

        # --- ts (v2 requires a finite timestamp) ---
        ts_raw = obj.get("ts")
        if strict:
            if not isinstance(ts_raw, (int, float)) or isinstance(ts_raw, bool):
                corrupt = True
                continue
            ts = float(ts_raw)
        else:
            try:
                ts = float(ts_raw or 0.0)
            except (TypeError, ValueError):
                corrupt = True
                continue
        if not math.isfinite(ts):
            corrupt = True
            continue

        # --- durable (must be an actual boolean; never coerce a string) ---
        durable_raw = obj.get("durable")
        if isinstance(durable_raw, bool):
            durable = durable_raw
        elif durable_raw is None and not strict:
            durable = True                # legacy records were fsynced
        else:
            # Missing in a v2 file, or present but not a real boolean
            # (e.g. the string "false"): malformed, never coerced.
            corrupt = True
            continue
        if not durable:
            non_durable = True

        data = obj.get("data")
        if not isinstance(data, dict):
            data = {}
        records.append(JournalRecord(
            seq=seq,
            ts=ts,
            task_id=str(obj.get("task_id") or ""),
            session_id=str(obj.get("session_id") or ""),
            kind=str(obj.get("kind") or ""),
            data=data,
            wal_id=wal_id,
            durable=durable,
        ))
    return records, torn, corrupt, non_durable


@dataclass(frozen=True)
class RecoveryCandidate:
    """One recoverable (incomplete) task, as ``list_recovery`` reports it."""

    task_id: str
    session_id: str
    journal_path: Path
    checkpoint_id: str
    status: str                  # "incomplete" | "fsync_error" | "non_durable" | "torn" | "corrupt" | "no_checkpoint"
    resumable: bool
    reason: str
    wal_id: str = ""             # the recovery key ("" for legacy title-named WALs)


def _last_checkpoint(records: list[JournalRecord]) -> str:
    checkpoint_id = ""
    for r in records:
        if r.kind == "checkpoint" and r.data.get("checkpoint_id"):
            checkpoint_id = str(r.data["checkpoint_id"])
    return checkpoint_id


def _pre_run_checkpoints(records: list[JournalRecord]) -> list[str]:
    """Checkpoint ids recorded as the durable pre-run boundary (``phase="pre"``).

    Only an explicitly-identified pre-run boundary is a valid rollback target;
    a post-run checkpoint or a checkpoint of another task must never be
    restored. Returns all such ids (0 or >1 means "unsafe / ambiguous").
    """
    return [str(r.data["checkpoint_id"])
            for r in records
            if r.kind == "checkpoint" and r.data.get("checkpoint_id")
            and str(r.data.get("phase", "")) == "pre"]


def _has_completed_step_boundary(records: list[JournalRecord]) -> bool:
    """True when durable progress was recorded after the last pre-run baseline.

    A pre-run checkpoint alone is only a rollback baseline; resuming requires
    a completed post checkpoint or a recorded task step/edit/review/subprocess
    after it. Legacy journal kinds stay understood conservatively.
    """
    last_pre = -1
    for idx, rec in enumerate(records):
        if rec.kind == "checkpoint" and str(rec.data.get("phase", "")) == "pre":
            last_pre = idx
    for idx, rec in enumerate(records):
        if idx <= last_pre:
            continue
        if rec.kind in _RESUMABLE_EVENT_KINDS:
            return True
        if rec.kind == "checkpoint" and str(rec.data.get("phase", "")) != "pre":
            return True
    return False


def _candidate(path: Path, records: list[JournalRecord],
               torn: bool, corrupt: bool,
               non_durable: bool) -> RecoveryCandidate | None:
    """A recovery candidate for one journal file, or None when clean/terminal.

    A torn, corrupt, fsync-error or non-durable journal is NEVER hidden, even
    when its last committed record is ``task_end``: trailing uncertainty or a
    lost durability guarantee means a new run may have begun (or the records
    may not survive a crash), so it must stay visible. Only a clean, durable,
    terminated journal yields no candidate. An intact UUID journal with a
    recorded checkpoint and a completed-step boundary after its pre-run
    baseline is resumable; legacy title journals remain read-only.
    """
    if not records:
        return None
    last = records[-1]
    checkpoint_id = _last_checkpoint(records)
    wal_id = last.wal_id or records[0].wal_id
    has_fsync_error = any(r.kind == FSYNC_ERROR_KIND for r in records)
    resumable = False
    if corrupt:
        status, reason = ("corrupt",
                          "the journal contains corrupt records; refusing to "
                          "claim recoverability")
    elif has_fsync_error:
        status, reason = ("fsync_error",
                          "the journal lost its durability guarantee (fsync "
                          "failed); recoverability cannot be claimed")
    elif non_durable:
        status, reason = ("non_durable",
                          "the journal contains records that were not durably "
                          "persisted (fsync disabled); recoverability cannot "
                          "be claimed")
    elif torn:
        status, reason = ("torn",
                          "the journal ends with a torn line; the last "
                          "committed record may be lost")
    elif last.kind == "task_end":
        return None                     # clean durable terminal: nothing to recover
    elif not checkpoint_id:
        status, reason = ("no_checkpoint",
                          "no durable checkpoint was recorded; there is no "
                          "boundary to resume from")
    elif not wal_id or not _valid_uuid(wal_id):
        status, reason = ("incomplete",
                          "legacy title journals are visible for inspection "
                          "only; resume needs a UUID-bound run and checkpoint")
    elif not _has_completed_step_boundary(records):
        status, reason = ("incomplete",
                          "no completed-step boundary was recorded after the "
                          "pre-run checkpoint; only rollback to the pre-run "
                          "baseline is safe")
    else:
        status = "incomplete"
        resumable = True
        reason = (f"resume available from completed-step boundary checkpoint "
                  f"{checkpoint_id}")
    return RecoveryCandidate(
        task_id=last.task_id or records[0].task_id or path.stem,
        session_id=last.session_id or records[0].session_id,
        journal_path=path,
        checkpoint_id=checkpoint_id,
        status=status,
        resumable=resumable,
        reason=reason,
        wal_id=wal_id,
    )


def _is_link_or_reparse(path: Path) -> bool:
    """True when `path` is a symlink or a Windows reparse point (junction)."""
    try:
        if path.is_symlink():
            return True
        if os.name == "nt":
            st = os.lstat(path)
            if getattr(st, "st_file_attributes", 0) & 0x400:
                return True
    except OSError:
        return True
    return False


def _contained_journal_dir(root: Path) -> Path | None:
    """Return `.pedacito/journal` only when it is a real directory inside `root`."""
    try:
        root_res = Path(root).resolve()
    except OSError:
        return None
    from . import instance_paths
    ped_dir = instance_paths.project_state_dir(root_res)
    jdir = ped_dir / JOURNAL_DIR
    if not jdir.is_dir():
        return None
    if _is_link_or_reparse(ped_dir) or _is_link_or_reparse(jdir):
        return None
    try:
        jdir.resolve().relative_to(root_res)
    except (OSError, ValueError):
        return None
    return jdir


def _contained_journal_file(root: Path, jdir: Path, path: Path) -> Path | None:
    """Return `path` only when it is a regular non-link file inside `jdir`."""
    if not path.is_file() or _is_link_or_reparse(path):
        return None
    try:
        root_res = Path(root).resolve()
        jdir_res = jdir.resolve()
        path_res = path.resolve()
        path_res.relative_to(jdir_res)
        path_res.relative_to(root_res)
    except (OSError, ValueError):
        return None
    return path


def list_recovery(root: Path | str) -> list[RecoveryCandidate]:
    """Recovery candidates for every incomplete task under a project root."""
    root = Path(root)
    jdir = _contained_journal_dir(root)
    out: list[RecoveryCandidate] = []
    if jdir is None:
        return out
    for path in sorted(jdir.glob("*.jsonl")):
        safe_path = _contained_journal_file(root, jdir, path)
        if safe_path is None:
            continue
        records, torn, corrupt, non_durable = _read_journal_with_status(safe_path)
        cand = _candidate(safe_path, records, torn, corrupt, non_durable)
        if cand is not None:
            out.append(cand)
    return out


def _find_journal_path(root: Path, task_id: str) -> Path | None:
    """The journal path for `task_id`.

    A valid UUID addresses exactly the ``<wal_id>.jsonl`` file; anything else
    falls back to the legacy title-named lookup (read-only compatibility).
    There is deliberately no scan-by-title: a title can be shared by several
    UUID-named runs, and recovery must address exactly one run by its UUID.

    UUIDs are matched in both their literal and canonical-hex forms (a user may
    paste the hyphenated form while WAL filenames use ``uuid4().hex``). A valid
    UUID never falls through to the title lookup, so a title that merely looks
    like a UUID can never hijack an identity.
    """
    root = Path(root)
    jdir = _contained_journal_dir(root)
    if jdir is None:
        return None
    if _valid_uuid(task_id):
        stems = [str(task_id)]
        canonical = uuid.UUID(str(task_id)).hex
        if canonical not in stems:
            stems.append(canonical)
        for stem in stems:
            p = _contained_journal_file(root, jdir, jdir / f"{stem}.jsonl")
            if p is not None:
                return p
        return None
    stem = _safe_task_id(str(task_id))
    return _contained_journal_file(root, jdir, jdir / f"{stem}.jsonl")


RECOVERY_ACTIONS = ("resume", "rollback", "cleanup")


def _acquire_project_lock(root: Path) -> tuple[bool, str]:
    """Acquire the cross-process project write lock for a destructive recovery.

    Returns ``(True, "")`` on success, ``(False, reason)`` when another live
    run holds the project (or the lockfile cannot be written).
    """
    try:
        from . import workspace
        workspace.acquire_lock(root, mode="exclusive")
        return True, ""
    except Exception as exc:  # noqa: BLE001 - ProjectBusy and friends
        return False, f"could not acquire the project write lock: {exc}"


def _release_project_lock(root: Path) -> None:
    try:
        from . import workspace
        workspace.release_lock(root)
    except Exception:                        # noqa: BLE001 - best effort
        pass


def _append_terminal(path: Path, *, wal_id: str, title: str, session_id: str,
                     status: str, **summary: Any) -> tuple[bool, str]:
    """Append a durable ``task_end`` to an existing journal file.

    Resumes the sequence from the highest committed record (monotonic), and
    redacts every serialised field. Returns ``(durable, error)`` so the caller
    can refuse to report success when the terminal marker was not durable.
    """
    records, _, _, _ = _read_journal_with_status(path)
    seq = max((r.seq for r in records), default=0) + 1
    payload = json.dumps({
        "version": WAL_VERSION,
        "wal_id": str(wal_id or ""),
        "seq": seq,
        "ts": time.time(),
        "task_id": str(_redact(title))[:TITLE_BOUND],
        "session_id": _redact(session_id),
        "kind": _redact("task_end"),
        "durable": True,
        "data": {"status": str(status),
                 **{_redact(str(k)): _redact(v) for k, v in summary.items()}},
    }, ensure_ascii=True, separators=(",", ":"))
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(payload + "\n")
            fh.flush()
            _fsync(fh)
        return True, ""
    except OSError as exc:
        return False, str(exc)


def _checkpoint_wal_id(root: Path, checkpoint_id: str) -> str:
    """The WAL id bound to a checkpoint entry at creation, or "" (unbound)."""
    from . import checkpoints
    data = checkpoints._load_index(root)
    for entry in data.get("checkpoints") or []:
        if str(entry.get("id")) == str(checkpoint_id):
            return str(entry.get("wal_id") or "")
    return ""


def _verify_recovery_checkpoint(
    root: Path, checkpoint_id: str, journal_wal_id: str
) -> tuple[str, str, str, str]:
    """Read-only validation of a rollback target.

    Returns ``(resolved_id, detail, code, error)`` where an empty ``detail``
    means the checkpoint exists, is bound to this WAL and still has its
    snapshot directory. Every check runs in both the preview and the apply
    path, so a preview can never claim a rollback that apply would refuse.
    """
    from . import checkpoints

    try:
        resolved_id = checkpoints.resolve_id(root, checkpoint_id)
    except Exception as exc:  # noqa: BLE001 - a missing index entry is a refusal
        return ("", f"checkpoint {checkpoint_id!r} cannot be verified: {exc}",
                "checkpoint_unverified", str(exc))
    # Ownership: the checkpoint must be bound to THIS WAL's UUID at creation.
    # A legacy/unbound checkpoint or a foreign task's checkpoint (different
    # wal_id) is refused.
    if not journal_wal_id:
        return (resolved_id,
                f"checkpoint {resolved_id} is not bound to this WAL; "
                "refusing to restore it",
                "checkpoint_unbound", "")
    entry_wal_id = _checkpoint_wal_id(root, resolved_id)
    if not entry_wal_id or entry_wal_id != journal_wal_id:
        return (resolved_id,
                f"checkpoint {resolved_id} is not bound to this WAL; "
                "refusing to restore it",
                "checkpoint_unbound", "")
    # A missing, partial, altered or unmanifested snapshot would let restore
    # treat current files as deleted or copy damaged bytes; refuse instead.
    try:
        verified, reason = checkpoints.verify_recovery_snapshot(
            root, resolved_id, journal_wal_id)
    except Exception as exc:  # noqa: BLE001
        return (resolved_id,
                f"checkpoint {resolved_id} snapshot cannot be verified: {exc}",
                "checkpoint_unverified", str(exc))
    if not verified:
        return (resolved_id,
                f"checkpoint {resolved_id} cannot be verified: {reason}",
                "checkpoint_unverified", str(reason))
    return resolved_id, "", "", ""


def _recorded_worktrees(records: list[JournalRecord]) -> list[dict[str, str]]:
    """Every worktree path/branch recorded in a journal (deduped by path)."""
    found: dict[str, dict[str, str]] = {}

    def _add(path: Any, branch: Any = "") -> None:
        raw = str(path or "").strip()
        if not raw:
            return
        item = found.setdefault(raw, {"path": raw, "branch": ""})
        branch_text = str(branch or "").strip()
        if branch_text and not item["branch"]:
            item["branch"] = branch_text

    for rec in records:
        data = rec.data if isinstance(rec.data, dict) else {}
        branch = data.get("worktree_branch") or data.get("branch") or ""
        for key in ("worktree", "worktree_path"):
            _add(data.get(key), branch)
        entries = data.get("worktrees")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    _add(entry.get("path") or entry.get("worktree_path"),
                         entry.get("branch") or entry.get("worktree_branch")
                         or "")
                else:
                    _add(entry)
    return list(found.values())


def _safe_pedacito_branch(branch: str) -> bool:
    name = str(branch or "").strip()
    return bool(name) and name.startswith("pedacito/") \
        and name not in ("main", "master") and ".." not in name \
        and not name.startswith("/")


def cleanup_worktree(
    root: Path | str,
    worktree_path: Path | str,
    *,
    branch: str = "",
    require_dead_owner: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove one recorded Pedacito worktree (and optionally its temp branch).

    Safety is fail-closed: the path must resolve inside the repository's
    ``.pedacito/worktrees/`` base, carry a Pedacito ownership marker
    (``.pedacito/sessions_state/<sid>/``) and, when ``require_dead_owner`` is
    true, prove authoritative orphan status (every recorded owner PID is dead,
    the session is not live in a daemon/GUI registry, and the project's write
    lock is held by the caller). Branches are deleted only when they are
    Pedacito temporary branches (``pedacito/...``). Returns a structured result;
    never raises for an unsafe/foreign path.
    """
    out: dict[str, Any] = {
        "ok": False, "path": str(worktree_path or ""), "branch": str(branch or ""),
        "detail": "", "removed_worktree": False, "removed_branch": False,
        "dry_run": bool(dry_run), "session_ids": [],
    }
    if not str(worktree_path or "").strip() and not str(branch or "").strip():
        out["detail"] = ("no authoritative cross-process ownership/liveness "
                         "proof: no worktree path or branch was recorded")
        return out
    from . import worktree as wt_mod
    try:
        repo = wt_mod._root(root)
    except Exception as exc:  # noqa: BLE001 - no repo means no managed worktree
        out["detail"] = ("no authoritative cross-process ownership/liveness "
                         f"proof: repository cannot be resolved: {exc}")
        return out
    base = repo / ".pedacito" / "worktrees"
    from . import security
    if base.is_symlink() or security.is_junction_or_reparse(base):
        out["detail"] = ("no authoritative cross-process ownership/liveness "
                         "proof: .pedacito/worktrees base is a link")
        return out
    try:
        resolved_repo = repo.resolve()
        resolved_base = base.resolve()
    except OSError as exc:
        out["detail"] = ("no authoritative cross-process ownership/liveness "
                         f"proof: worktrees base cannot be resolved: {exc}")
        return out
    if not resolved_base.is_relative_to(resolved_repo):
        out["detail"] = ("no authoritative cross-process ownership/liveness "
                         "proof: .pedacito/worktrees escapes the repository")
        return out

    wt = Path(str(worktree_path or ""))
    if str(worktree_path or "").strip() and not wt.is_absolute():
        wt = repo / wt
    exists = bool(str(worktree_path or "").strip()) and wt.exists()
    if str(worktree_path or "").strip():
        if wt.is_symlink() or security.is_junction_or_reparse(wt):
            out["detail"] = ("no authoritative cross-process ownership/liveness "
                             "proof: worktree path is a link/reparse point")
            return out
        try:
            resolved = wt.resolve()
        except OSError as exc:
            out["detail"] = ("no authoritative cross-process ownership/liveness "
                             f"proof: worktree path cannot be resolved: {exc}")
            return out
        if not resolved.is_relative_to(resolved_base):
            out["detail"] = ("no authoritative cross-process ownership/liveness "
                             "proof: worktree path is outside "
                             ".pedacito/worktrees/")
            return out

    detected_branch = ""
    if exists:
        sids = wt_mod._session_ids_of(wt)
        out["session_ids"] = list(sids)
        if not sids:
            out["detail"] = ("no authoritative cross-process ownership/liveness "
                             "proof: worktree has no Pedacito ownership marker")
            return out
        live_sessions = set()
        try:
            live_sessions |= wt_mod._gui_live_session_ids()
            live_sessions |= wt_mod._daemon_live_session_ids(None)
        except Exception:
            pass
        active = [sid for sid in sids if sid in live_sessions]
        if active:
            out["detail"] = ("worktree is owned by a live session ("
                             + ", ".join(active) + "); refusing cleanup")
            return out
        if require_dead_owner:
            for sid in sids:
                owner_file = (wt / ".pedacito" / "sessions_state" / sid
                              / "owner.pid")
                try:
                    owner = json.loads(owner_file.read_text(encoding="utf-8"))
                    pid = int((owner or {}).get("pid") or 0)
                except (OSError, ValueError, TypeError, AttributeError):
                    out["detail"] = ("no authoritative cross-process "
                                     "ownership/liveness proof: owner.pid is "
                                     f"missing or unreadable for {sid}")
                    return out
                if pid <= 0 or wt_mod.is_pid_alive(pid):
                    out["detail"] = ("no authoritative cross-process "
                                     "ownership/liveness proof: owner pid "
                                     f"{pid} for {sid} is still alive")
                    return out
        try:
            detected_branch = wt_mod._worktree_branch(wt)
        except Exception:
            detected_branch = ""

    branch_name = str(branch or detected_branch or "").strip()
    if branch_name and not _safe_pedacito_branch(branch_name):
        out["detail"] = (f"refusing to delete non-Pedacito branch "
                         f"{branch_name!r}")
        return out
    if dry_run:
        out.update(ok=True, branch=branch_name,
                   detail="would remove " + (
                       f"worktree {wt}" if exists else "recorded branch")
                       + (f" and branch {branch_name}" if branch_name else ""))
        return out

    if exists:
        handle = wt_mod.WorktreeHandle(
            repo_root=repo, path=wt, branch=detected_branch,
            name=wt.name, session_id=(out["session_ids"][0]
                                      if out["session_ids"] else ""),
            state_path=(wt / ".pedacito" / "sessions_state"
                        / (out["session_ids"][0] if out["session_ids"] else "")))
        try:
            wt_mod.remove_session_worktree(handle, force=True,
                                           delete_branch=False)
            out["removed_worktree"] = not wt.exists()
        except Exception as exc:  # noqa: BLE001
            out["detail"] = f"worktree removal failed: {exc}"
            return out
        if wt.exists():
            out["detail"] = f"worktree removal left {wt} in place"
            return out

    if branch_name:
        try:
            exists_branch = bool(wt_mod._git(
                repo, ["branch", "--list", branch_name]).strip())
            if exists_branch:
                wt_mod._git(repo, ["branch", "-D", branch_name])
                out["removed_branch"] = True
        except Exception as exc:  # noqa: BLE001
            out["detail"] = f"branch cleanup failed for {branch_name}: {exc}"
            return out
    try:
        wt_mod._git(repo, ["worktree", "prune"])
    except Exception:
        pass
    out.update(ok=True, branch=branch_name,
               detail=("removed worktree and branch" if out["removed_worktree"]
                       and out["removed_branch"] else
                       "removed worktree" if out["removed_worktree"] else
                       "removed branch" if out["removed_branch"] else
                       "nothing to remove"))
    return out


def recover(root: Path | str, task_id: str, *, action: str,
            dry_run: bool = True) -> dict[str, Any]:
    """Preview or apply a recovery action for one task's journal.

    ``task_id`` is the recovery identity: a WAL UUID (addressing exactly that
    run's ``<wal_id>.jsonl``), or a legacy title (addressing a pre-v0.4.1
    title-named WAL).

    ``action`` is ``resume`` | ``rollback`` | ``cleanup``. Destructive actions
    default to a preview (``dry_run=True``). The task is **never** marked
    terminal unless every requested operation succeeded: a failed or partial
    restore leaves the journal incomplete so it stays visible to recovery.
    Torn / corrupt / fsync-error journals fail closed for mutations.

    ``result["code"]`` is a stable ASCII refusal/success code for surfaces that
    localize the message; ``result["detail"]`` stays the canonical English
    explanation.
    """
    root = Path(root)
    action = str(action or "").strip().lower()
    result: dict[str, Any] = {
        "ok": False, "action": action, "task_id": str(task_id),
        "dry_run": bool(dry_run), "detail": "", "code": "",
    }
    if action not in RECOVERY_ACTIONS:
        result["detail"] = f"unknown recovery action {action!r}"
        result["code"] = "unknown_action"
        return result

    path = _find_journal_path(root, str(task_id))
    if path is None:
        result["detail"] = "no journal found for this task"
        result["code"] = "no_journal"
        return result
    result["journal_path"] = str(path)
    records, torn, corrupt, non_durable = _read_journal_with_status(path)
    if not records:
        result["detail"] = "the journal file is empty or corrupt"
        result["code"] = "journal_empty"
        return result

    has_fsync_error = any(r.kind == FSYNC_ERROR_KIND for r in records)
    if records[-1].kind == "task_end":
        if torn or corrupt or non_durable or has_fsync_error:
            # A trailing torn line (or lost durability) means a newer run may
            # have started after this task_end; never present it as cleanly
            # terminal, because that would hide recoverable work.
            result["detail"] = ("refusing to treat this task as terminal: the "
                                "journal is not intact (corrupt/torn/"
                                "durability-lost)")
            result["code"] = "journal_not_intact"
        else:
            result["detail"] = "this task is already terminal; nothing to recover"
            result["code"] = "terminal"
        return result

    if action == "resume":
        cand = _candidate(path, records, torn, corrupt, non_durable)
        if cand is None:
            result["detail"] = "this task is already terminal"
            result["code"] = "terminal"
            return result
        result.update(resumable=cand.resumable, status=cand.status,
                      reason=cand.reason, checkpoint_id=cand.checkpoint_id)
        if not cand.resumable:
            result["ok"] = False
            result["code"] = "resume_unavailable"
            result["detail"] = f"cannot resume: {cand.reason}"
            return result
        journal_wal_id = records[-1].wal_id or records[0].wal_id
        resolved_id, detail, code, error = _verify_recovery_checkpoint(
            root, cand.checkpoint_id, journal_wal_id)
        if detail:
            result.update(detail=detail, code=code, error=error)
            if resolved_id:
                result["checkpoint_id"] = resolved_id
            return result
        if dry_run:
            result.update(ok=True, code="resume_preview",
                          restored_checkpoint=resolved_id,
                          detail=(f"would reconcile the workspace to "
                                  f"checkpoint {resolved_id} and mark the "
                                  "task resumable"))
            return result
        locked, reason = _acquire_project_lock(root)
        if not locked:
            result["detail"] = reason
            result["code"] = "project_busy"
            result["error"] = str(reason)
            return result
        try:
            recs2, torn2, corrupt2, non_durable2 = _read_journal_with_status(path)
            if not recs2:
                result["detail"] = "the journal changed and is now empty or corrupt"
                result["code"] = "journal_changed_empty"
                return result
            has_fsync_error2 = any(r.kind == FSYNC_ERROR_KIND for r in recs2)
            if recs2[-1].kind == "task_end":
                if torn2 or corrupt2 or non_durable2 or has_fsync_error2:
                    result["detail"] = ("refusing to treat this task as "
                                        "terminal: the journal changed and is "
                                        "no longer intact")
                    result["code"] = "journal_not_intact"
                else:
                    result["detail"] = ("the task became terminal since the "
                                        "preview")
                    result["code"] = "terminal"
                return result
            if corrupt2 or torn2 or non_durable2 or has_fsync_error2:
                result["detail"] = ("refusing to resume: the journal changed "
                                    "and is no longer intact")
                result["code"] = "journal_not_intact"
                return result
            cand2 = _candidate(path, recs2, torn2, corrupt2, non_durable2)
            if cand2 is None or not cand2.resumable:
                result["detail"] = ("no completed-step boundary is available "
                                    "to resume from")
                result["code"] = "resume_unavailable"
                return result
            journal_wal_id2 = recs2[-1].wal_id or recs2[0].wal_id
            resolved_id2, detail2, code2, error2 = \
                _verify_recovery_checkpoint(root, cand2.checkpoint_id,
                                            journal_wal_id2)
            if detail2:
                result.update(detail=detail2, code=code2, error=error2)
                if resolved_id2:
                    result["checkpoint_id"] = resolved_id2
                return result
            from . import checkpoints
            restore = (getattr(checkpoints, "restore_checkpoint", None)
                       or getattr(checkpoints, "restore", None))
            if not callable(restore):
                result["detail"] = "no checkpoint restore function available"
                result["code"] = "restore_unavailable"
                return result
            restored = restore(root, resolved_id2)
            if isinstance(restored, dict) and restored.get("ok") is False:
                result["detail"] = ("checkpoint restore reported failure: "
                                    f"{restored.get('detail') or restored}")
                result["code"] = "restore_failed"
                result["error"] = str(restored.get("detail") or restored)
                return result
            if isinstance(restored, dict) and restored.get("skipped"):
                result["detail"] = (f"checkpoint restore was partial "
                                    f"({len(restored['skipped'])} file(s) "
                                    "skipped); refusing to mark the task "
                                    "resumable")
                result["code"] = "restore_partial"
                result["skipped"] = len(restored["skipped"])
                return result
            if isinstance(restored, dict) and restored.get("safety_id"):
                result["safety_id"] = str(restored["safety_id"])
            durable, err = _append_terminal(
                path,
                wal_id=journal_wal_id2,
                title=recs2[-1].task_id or recs2[0].task_id or path.stem,
                session_id=recs2[-1].session_id or recs2[0].session_id,
                status="resumed",
                restored_checkpoint=resolved_id2)
            if not durable:
                result["detail"] = (f"checkpoint reconciled but the terminal "
                                    f"record was not durable: {err}")
                result["code"] = "terminal_not_durable"
                result["error"] = str(err)
                result["restored_checkpoint"] = resolved_id2
                return result
            result.update(ok=True, restored_checkpoint=resolved_id2,
                          code="resume_applied",
                          detail=(f"reconciled workspace to checkpoint "
                                  f"{resolved_id2}; task marked resumed"))
            return result
        except Exception as exc:  # noqa: BLE001 - recovery reports, never raises
            result["detail"] = f"resume failed: {exc}"
            result["code"] = "restore_failed"
            result["error"] = str(exc)
            return result
        finally:
            _release_project_lock(root)

    if action == "rollback":
        if corrupt or torn or non_durable \
                or any(r.kind == FSYNC_ERROR_KIND for r in records):
            result["detail"] = ("refusing to roll back: the journal is not "
                                "intact (corrupt/torn/durability-lost)")
            result["code"] = "journal_not_intact"
            return result
        pre_ids = _pre_run_checkpoints(records)
        if not pre_ids:
            result["detail"] = ("no durable pre-run boundary recorded "
                                "(phase='pre'); refusing to roll back")
            result["code"] = "no_pre_run_boundary"
            return result
        if len(pre_ids) > 1:
            result["detail"] = ("ambiguous: multiple pre-run boundaries "
                                "recorded; refusing to roll back")
            result["code"] = "ambiguous_pre_run_boundary"
            return result
        if dry_run:
            journal_wal_id = records[-1].wal_id or records[0].wal_id
            resolved_id, detail, code, error = _verify_recovery_checkpoint(
                root, pre_ids[0], journal_wal_id)
            if detail:
                result.update(detail=detail, code=code, error=error)
                if resolved_id:
                    result["checkpoint_id"] = resolved_id
                return result
            result["ok"] = True
            result["restored_checkpoint"] = resolved_id
            result["code"] = "rollback_preview"
            result["detail"] = f"would restore checkpoint {resolved_id}"
            return result
        locked, reason = _acquire_project_lock(root)
        if not locked:
            result["detail"] = reason
            result["code"] = "project_busy"
            result["error"] = str(reason)
            return result
        try:
            # TOCTOU guard: re-read and revalidate under the lock.
            recs2, torn2, corrupt2, non_durable2 = _read_journal_with_status(path)
            if not recs2:
                result["detail"] = "the journal changed and is now empty or corrupt"
                result["code"] = "journal_changed_empty"
                return result
            has_fsync_error2 = any(
                r.kind == FSYNC_ERROR_KIND for r in recs2)
            if recs2[-1].kind == "task_end":
                if torn2 or corrupt2 or non_durable2 or has_fsync_error2:
                    result["detail"] = ("refusing to treat this task as "
                                        "terminal: the journal changed and is "
                                        "no longer intact")
                    result["code"] = "journal_not_intact"
                else:
                    result["detail"] = ("the task became terminal since the "
                                        "preview")
                    result["code"] = "terminal"
                return result
            if corrupt2 or torn2 or non_durable2 or has_fsync_error2:
                result["detail"] = ("refusing to roll back: the journal changed "
                                    "and is no longer intact")
                result["code"] = "journal_not_intact"
                return result
            pre_ids2 = _pre_run_checkpoints(recs2)
            if not pre_ids2:
                result["detail"] = "no durable pre-run boundary recorded; refusing"
                result["code"] = "no_pre_run_boundary"
                return result
            if len(pre_ids2) > 1:
                result["detail"] = "ambiguous: multiple pre-run boundaries; refusing"
                result["code"] = "ambiguous_pre_run_boundary"
                return result
            journal_wal_id = recs2[-1].wal_id or recs2[0].wal_id
            resolved_id, detail, code, error = _verify_recovery_checkpoint(
                root, pre_ids2[0], journal_wal_id)
            if detail:
                result.update(detail=detail, code=code, error=error)
                if resolved_id:
                    result["checkpoint_id"] = resolved_id
                return result

            from . import checkpoints
            restore = (getattr(checkpoints, "restore_checkpoint", None)
                       or getattr(checkpoints, "restore", None))
            if not callable(restore):
                result["detail"] = "no checkpoint restore function available"
                result["code"] = "restore_unavailable"
                return result
            restored = restore(root, resolved_id)
            if isinstance(restored, dict) and restored.get("ok") is False:
                result["detail"] = ("checkpoint restore reported failure: "
                                    f"{restored.get('detail') or restored}")
                result["code"] = "restore_failed"
                result["error"] = str(restored.get('detail') or restored)
                return result
            if isinstance(restored, dict) and restored.get("skipped"):
                skipped = len(restored["skipped"])
                result["detail"] = (f"checkpoint restore was partial "
                                    f"({skipped} file(s) skipped); "
                                    "refusing to mark the task terminal")
                result["code"] = "restore_partial"
                result["skipped"] = skipped
                return result
            if isinstance(restored, dict) and restored.get("safety_id"):
                result["safety_id"] = str(restored["safety_id"])

            # Mark terminal durably; only report success if the marker is durable.
            durable, err = _append_terminal(
                path,
                wal_id=journal_wal_id,
                title=recs2[-1].task_id or recs2[0].task_id or path.stem,
                session_id=recs2[-1].session_id or recs2[0].session_id,
                status="rolled_back", restored_checkpoint=resolved_id)
            if not durable:
                result["detail"] = (f"checkpoint restored but the terminal "
                                    f"record was not durable: {err}")
                result["code"] = "terminal_not_durable"
                result["error"] = str(err)
                result["restored_checkpoint"] = resolved_id
                return result
            result["ok"] = True
            result["restored_checkpoint"] = resolved_id
            result["code"] = "rollback_applied"
            result["detail"] = f"restored checkpoint {resolved_id}"
            return result
        except Exception as exc:  # noqa: BLE001 - recovery reports, never raises
            result["detail"] = f"checkpoint restore failed: {exc}"
            result["code"] = "restore_failed"
            result["error"] = str(exc)
            return result
        finally:
            _release_project_lock(root)

    # action == "cleanup"
    if corrupt or torn or non_durable \
            or any(r.kind == FSYNC_ERROR_KIND for r in records):
        result["detail"] = ("refusing cleanup: the journal is not intact "
                            "(corrupt/torn/durability-lost)")
        result["code"] = "journal_not_intact"
        return result
    entries = _recorded_worktrees(records)
    if not entries:
        result["detail"] = ("no authoritative cross-process ownership/liveness "
                            "proof: no worktree was recorded for this journal")
        result["code"] = "cleanup_unavailable"
        return result
    if dry_run:
        previews = [cleanup_worktree(root, entry["path"],
                                     branch=entry.get("branch", ""),
                                     require_dead_owner=True, dry_run=True)
                    for entry in entries]
        failed = [p for p in previews if not p.get("ok")]
        result["worktrees"] = previews
        if failed:
            result["detail"] = str(failed[0].get("detail") or
                                   "worktree cleanup refused")
            result["code"] = "cleanup_unavailable"
            return result
        result.update(ok=True, code="cleanup_preview",
                      detail=("would clean up "
                              f"{len(previews)} recorded worktree(s)"))
        return result

    locked, reason = _acquire_project_lock(root)
    if not locked:
        result["detail"] = reason
        result["code"] = "project_busy"
        result["error"] = str(reason)
        return result
    try:
        recs2, torn2, corrupt2, non_durable2 = _read_journal_with_status(path)
        if not recs2:
            result["detail"] = "the journal changed and is now empty or corrupt"
            result["code"] = "journal_changed_empty"
            return result
        has_fsync_error2 = any(r.kind == FSYNC_ERROR_KIND for r in recs2)
        if recs2[-1].kind == "task_end":
            if torn2 or corrupt2 or non_durable2 or has_fsync_error2:
                result["detail"] = ("refusing to treat this task as terminal: "
                                    "the journal changed and is no longer intact")
                result["code"] = "journal_not_intact"
            else:
                result["detail"] = "the task became terminal since the preview"
                result["code"] = "terminal"
            return result
        if corrupt2 or torn2 or non_durable2 or has_fsync_error2:
            result["detail"] = ("refusing cleanup: the journal changed and is "
                                "no longer intact")
            result["code"] = "journal_not_intact"
            return result
        entries2 = _recorded_worktrees(recs2)
        if not entries2:
            result["detail"] = ("no authoritative cross-process "
                                "ownership/liveness proof: no worktree was "
                                "recorded for this journal")
            result["code"] = "cleanup_unavailable"
            return result
        cleaned: list[dict[str, Any]] = []
        for entry in entries2:
            res = cleanup_worktree(root, entry["path"],
                                   branch=entry.get("branch", ""),
                                   require_dead_owner=True, dry_run=False)
            cleaned.append(res)
            if not res.get("ok"):
                result["worktrees"] = cleaned
                result["detail"] = str(res.get("detail") or
                                       "worktree cleanup refused")
                result["code"] = "cleanup_unavailable"
                return result
        removed_paths = [str(c.get("path")) for c in cleaned
                         if c.get("removed_worktree")]
        removed_branches = [str(c.get("branch")) for c in cleaned
                            if c.get("removed_branch")]
        result["worktrees"] = cleaned
        result["removed_worktrees"] = removed_paths
        result["removed_branches"] = removed_branches
        journal_wal_id = recs2[-1].wal_id or recs2[0].wal_id
        durable, err = _append_terminal(
            path,
            wal_id=journal_wal_id,
            title=recs2[-1].task_id or recs2[0].task_id or path.stem,
            session_id=recs2[-1].session_id or recs2[0].session_id,
            status="cleaned_up",
            removed_worktrees=removed_paths,
            removed_branches=removed_branches)
        if not durable:
            result["detail"] = (f"worktrees cleaned but the terminal record "
                                f"was not durable: {err}")
            result["code"] = "terminal_not_durable"
            result["error"] = str(err)
            return result
        result.update(ok=True, code="cleanup_applied",
                      detail=(f"cleaned up {len(removed_paths)} worktree(s) "
                              f"and {len(removed_branches)} branch(es)"))
        return result
    except Exception as exc:  # noqa: BLE001 - recovery reports, never raises
        result["detail"] = f"cleanup failed: {exc}"
        result["code"] = "cleanup_unavailable"
        result["error"] = str(exc)
        return result
    finally:
        _release_project_lock(root)


def find_incomplete_tasks(root: Path | str) -> list[dict[str, Any]]:
    """Summaries for tasks that have started but never recorded ``task_end``.

    Conservative terminal detection: a journal is complete only when its LAST
    committed record is ``task_end``. A completed run followed by a crashed
    run with the same title is still incomplete (the old "any earlier
    ``task_end`` is terminal" reading was wrong)."""
    from . import instance_paths
    root = Path(root)
    jdir = instance_paths.project_state_dir(root) / JOURNAL_DIR
    out: list[dict[str, Any]] = []
    if not jdir.is_dir():
        return out
    for path in sorted(jdir.glob("*.jsonl")):
        records, torn, corrupt, non_durable = _read_journal_with_status(path)
        if not records:
            continue
        has_fsync_error = any(r.kind == FSYNC_ERROR_KIND for r in records)
        # Only a CLEAN, DURABLE terminated journal is complete; a torn/corrupt/
        # non-durable/fsync-error journal is uncertain and must stay visible
        # even if its last committed record is task_end.
        if records[-1].kind == "task_end" and not torn and not corrupt \
                and not non_durable and not has_fsync_error:
            continue
        first = records[0]
        last = records[-1]
        checkpoint_id = _last_checkpoint(records)
        cand = _candidate(path, records, torn, corrupt, non_durable)
        resumable = bool(cand.resumable) if cand is not None else False
        out.append({
            "task_id": last.task_id or first.task_id or path.stem,
            "session_id": last.session_id or first.session_id,
            "path": str(path),
            "last_seq": last.seq,
            "last_kind": last.kind,
            "checkpoint_id": checkpoint_id,
            "started_at": first.ts,
            "updated_at": last.ts,
            "wal_id": last.wal_id or first.wal_id,
            "resumable": resumable,
            "torn": torn,
            "corrupt": corrupt,
            "non_durable": non_durable,
        })
    return out


def find_paused_tasks(root: Path) -> list[dict]:
    """Return durable pause records not followed by a resume or task end."""
    root = Path(root)
    jdir = _contained_journal_dir(root)
    if jdir is None:
        return []
    paused: list[dict] = []
    for path in sorted(jdir.glob("*.jsonl")):
        safe = _contained_journal_file(root, jdir, path)
        if safe is None:
            continue
        records, torn, corrupt, non_durable = _read_journal_with_status(safe)
        if torn or corrupt or non_durable or not records:
            continue
        latest = None
        for record in records:
            if record.kind in ("rate_limit_pause", "cost_pause"):
                latest = record
            elif record.kind in ("rate_limit_resume", "task_end"):
                latest = None
        if latest is not None:
            paused.append({
                "task_id": latest.task_id, "session_id": latest.session_id,
                "path": str(safe), "wal_id": latest.wal_id,
                "kind": latest.kind, **dict(latest.data),
            })
    return paused


def rollback_incomplete_task(root: Path | str, task_id: str) -> dict[str, Any]:
    """Roll back one incomplete task's journal (legacy compatibility wrapper).

    Delegates to the safe :func:`recover` path (project lock, verified
    checkpoint, fail-closed on torn/corrupt journals, durable terminal append)
    and returns the legacy result shape. A failed or refused rollback returns
    ``ok=False`` and does **not** mark the task terminal.
    """
    result = recover(root, task_id, action="rollback", dry_run=False)
    return {
        "ok": bool(result.get("ok")),
        "task_id": str(task_id),
        "restored_checkpoint": str(result.get("restored_checkpoint") or ""),
        "detail": str(result.get("detail") or ""),
    }


# ---------------------------------------------------------------------------
# Atomic edit transactions (WP-4105C)
# ---------------------------------------------------------------------------
# A staged all-or-nothing multi-file edit writes its preimages and a durable
# "prepared" record BEFORE the first file changes, then marks the record
# "committed" once every write succeeded. A crash mid-commit leaves the record
# "prepared", and :func:`recover_atomic` restores the preimages on the next
# run. This is a write-ahead log for the edit batch, not a claim of
# instantaneous filesystem-wide atomic visibility: the guarantee is "all
# candidates validated and durably snapshotted before writes; roll back on
# in-process write failure; recover a crashed commit from the WAL on the next
# run".

ATOMIC_DIR = "atomic"
ATOMIC_VERSION = 1
ATOMIC_STATUS_PREPARED = "prepared"
ATOMIC_STATUS_COMMITTED = "committed"
ATOMIC_STATUS_ROLLED_BACK = "rolled_back"
ATOMIC_STATUS_RECOVERY_FAILED = "recovery_failed"

# In-process serialization only. An in-process lock is not a cross-process
# lock: concurrent *processes* are not protected, matching the rest of the
# single-writer edit path.
_ATOMIC_LOCK = threading.RLock()


@dataclass(frozen=True)
class AtomicFile:
    """One file in an atomic edit transaction."""

    rel: str            # project-relative POSIX path
    sha256: str         # full sha256 hex of the preimage bytes; "" for a new file
    existed: bool       # True: preimage bytes were snapshotted; False: new file


@dataclass(frozen=True)
class AtomicTxn:
    """An atomic edit transaction record (WAL)."""

    tx_id: str
    status: str
    files: tuple[AtomicFile, ...]
    pid: int = 0              # owner process id, so recovery never rolls back a
                              # live concurrent writer (0 = unknown/legacy)


def _atomic_root(root: Path | str) -> Path:
    from . import instance_paths
    return instance_paths.project_state_dir(Path(root).resolve()) / ATOMIC_DIR


def _atomic_txn_path(root: Path | str, tx_id: str) -> Path:
    return _atomic_root(root) / f"{tx_id}.json"


def _atomic_preimage_dir(root: Path | str, tx_id: str) -> Path:
    return _atomic_root(root) / tx_id


def _atomic_lock(root: Path | str):
    """The per-root cross-process FileLock guarding the atomic-edit WAL.

    Lives at ``.pedacito/atomic/.lock`` and serializes ``begin_atomic`` /
    ``finish_atomic`` / ``remove_atomic`` / ``recover_atomic`` both across
    threads of one process and across separate processes (WP-9003 / ARCH-02).
    Re-entrant, so a caller may also hold it across the whole
    begin -> commit -> finish sequence without deadlocking.
    """
    from . import recovery_store
    store = _atomic_root(root)
    store.mkdir(parents=True, exist_ok=True)
    return recovery_store.FileLock(store / ".lock")


def _pid_alive(pid: int) -> bool:
    """True when a process with `pid` is still running (best effort).

    Used by :func:`recover_atomic` to refuse to roll back a transaction owned by
    a live concurrent writer.  ``pid <= 0`` (unknown/legacy) is treated as dead
    so pre-pid WAL records still recover.  PID reuse is a theoretical limitation
    of any pid-only liveness check; the cross-process ``.lock`` narrows the
    window so a concurrent writer and a recoverer can never interleave.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - Windows-only
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION,
                                      False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_dir(path: Path) -> None:
    """Best-effort fsync of a directory (POSIX). Windows cannot fsync a
    directory handle; it is skipped there."""
    if os.name == "nt":
        return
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


def _durable_write_bytes(path: Path, data: bytes) -> None:
    """Write `data` to `path` atomically and durably (file + dir fsync)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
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


def _durable_write_text(path: Path, text: str) -> None:
    _durable_write_bytes(path, text.encode("utf-8"))


def _write_txn(root: Path, txn: AtomicTxn) -> None:
    files = [
        {"rel": str(f.rel), "sha256": str(f.sha256), "existed": bool(f.existed)}
        for f in txn.files
    ]
    payload = {
        "version": ATOMIC_VERSION,
        "tx_id": str(txn.tx_id),
        "status": str(txn.status),
        "pid": int(txn.pid or 0),
        "files": files,
    }
    _durable_write_text(
        _atomic_txn_path(root, txn.tx_id),
        json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")


def _read_txn(path: Path) -> AtomicTxn | None:
    """Parse and validate one transaction record file. Returns None when the
    record is missing, malformed, or carries a tx_id that does not match its
    filename (a tampered/foreign record is never trusted)."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    if obj.get("version") != ATOMIC_VERSION:
        return None
    tx_id = obj.get("tx_id")
    if not isinstance(tx_id, str) or not _valid_uuid(tx_id) \
            or path.stem != uuid.UUID(tx_id).hex:
        return None
    status = obj.get("status")
    if not isinstance(status, str):
        return None
    files_raw = obj.get("files")
    if not isinstance(files_raw, list):
        return None
    files: list[AtomicFile] = []
    for item in files_raw:
        if not isinstance(item, dict):
            return None
        rel = item.get("rel")
        if not isinstance(rel, str) or not _safe_atomic_rel(rel):
            return None
        sha = item.get("sha256")
        existed = item.get("existed")
        if not isinstance(sha, str) or not isinstance(existed, bool):
            return None
        if existed and not re.fullmatch(r"[0-9a-f]{64}", sha):
            return None
        if not existed and sha != "":
            return None
        files.append(AtomicFile(rel=str(rel), sha256=str(sha), existed=bool(existed)))
    pid = obj.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid < 0:
        pid = 0
    return AtomicTxn(tx_id=tx_id, status=status, files=tuple(files), pid=pid)


def _safe_atomic_rel(rel: str) -> bool:
    """True when `rel` is a plain relative project path: no traversal, no
    absolute path, no NUL, no backslash separator."""
    if not rel or "\x00" in rel:
        return False
    r = rel.replace("\\", "/")
    if r.startswith("/"):
        return False
    return all(p and p not in (".", "..") for p in r.split("/"))


def begin_atomic(root: Path | str, preimages: dict[str, bytes],
                 created: Iterable[str] = ()) -> AtomicTxn:
    """Stage an atomic edit transaction: snapshot every preimage durably and
    write the "prepared" WAL record BEFORE the caller writes anything.

    ``preimages`` maps each *existing* affected file to its raw bytes (the
    exact bytes to restore on rollback/recovery). ``created`` names files the
    transaction will create (absent before it), so recovery can remove them.

    Raises ``OSError`` when a preimage or the record cannot be written -- a
    snapshot failure must stop the batch, never proceed without its safety net.
    """
    root = Path(root)
    tx_id = uuid.uuid4().hex
    files: list[AtomicFile] = []
    with _ATOMIC_LOCK, _atomic_lock(root):
        preimage_dir = _atomic_preimage_dir(root, tx_id)
        for rel in sorted(preimages):
            data = bytes(preimages[rel])
            _durable_write_bytes(preimage_dir / rel, data)
            files.append(AtomicFile(str(rel), _sha256_bytes(data), True))
        for rel in sorted(created):
            files.append(AtomicFile(str(rel), "", False))
        txn = AtomicTxn(tx_id=tx_id, status=ATOMIC_STATUS_PREPARED,
                        files=tuple(files), pid=os.getpid())
        _write_txn(root, txn)
    return txn


def finish_atomic(root: Path | str, tx_id: str, status: str) -> None:
    """Durably mark a transaction terminal (``committed`` / ``rolled_back`` /
    ``recovery_failed``)."""
    with _ATOMIC_LOCK, _atomic_lock(root):
        txn = _read_txn(_atomic_txn_path(root, tx_id))
        if txn is None:
            return
        _write_txn(root, AtomicTxn(tx_id=str(tx_id), status=str(status),
                                   files=txn.files, pid=txn.pid))


def remove_atomic(root: Path | str, tx_id: str) -> None:
    """Delete a finished transaction's record and preimage snapshot."""
    import shutil
    with _ATOMIC_LOCK, _atomic_lock(root):
        try:
            _atomic_txn_path(root, tx_id).unlink()
        except OSError:
            pass
        shutil.rmtree(_atomic_preimage_dir(root, tx_id), ignore_errors=True)


def _atomic_store_safe(root: Path) -> Path | None:
    """``.pedacito/atomic`` only when it is a real directory inside ``root``
    (never through a symlink or junction)."""
    from . import security
    from . import instance_paths
    root_res = Path(root).resolve()
    store = instance_paths.project_state_dir(root_res) / ATOMIC_DIR
    if not store.is_dir():
        return None
    try:
        if store.is_symlink() or security.is_junction_or_reparse(store):
            return None
        store.resolve().relative_to(root_res)
    except (OSError, ValueError):
        return None
    return store


def recover_atomic(root: Path | str) -> list[str]:
    """Roll back any incomplete atomic edit transaction left by a crash.

    A "prepared" transaction whose commit never completed is restored to its
    preimages (existing files) or removed (files the transaction created). A
    preimage that is missing or fails its recorded hash leaves the transaction
    visible (``recovery_failed``) rather than being silently discarded.
    Returns the project-relative paths that were restored or removed.
    """
    from . import fileio, security
    root = Path(root)
    restored: list[str] = []
    with _atomic_lock(root):
        store = _atomic_store_safe(root)
        if store is None:
            return restored
        for path in sorted(store.glob("*.json")):
            if path.is_symlink() or security.is_junction_or_reparse(path):
                continue
            txn = _read_txn(path)
            if txn is None:
                continue
            if txn.status in (ATOMIC_STATUS_COMMITTED, ATOMIC_STATUS_ROLLED_BACK,
                              ATOMIC_STATUS_RECOVERY_FAILED):
                continue
            if txn.status != ATOMIC_STATUS_PREPARED:
                continue                       # unknown status: refuse to guess
            # WP-9003 (ARCH-02): a "prepared" transaction whose owner is a DIFFERENT
            # live process is a concurrent writer mid-commit, never a crash --
            # leave it alone. Our own process's leftover is recovered here (a
            # crashed commit in this process, or a record left by an earlier run).
            if txn.pid and txn.pid != os.getpid() and _pid_alive(txn.pid):
                continue
            failed: list[str] = []
            touched: list[str] = []
            for f in txn.files:
                rel = str(f.rel)
                try:
                    dest = security.resolve_safe_path(root, rel)
                except security.SecurityError:
                    failed.append(rel)
                    continue
                if f.existed:
                    pre = _atomic_preimage_dir(root, txn.tx_id) / rel
                    try:
                        data = pre.read_bytes()
                    except OSError:
                        failed.append(rel)
                        continue
                    if _sha256_bytes(data) != f.sha256:
                        failed.append(rel)
                        continue
                    try:
                        fileio.write_bytes(dest, data)
                        touched.append(rel)
                    except OSError:
                        failed.append(rel)
                else:
                    try:
                        if dest.is_symlink() or dest.is_file():
                            dest.unlink()
                        touched.append(rel)
                    except OSError:
                        failed.append(rel)
            if failed:
                finish_atomic(root, txn.tx_id, ATOMIC_STATUS_RECOVERY_FAILED)
            else:
                finish_atomic(root, txn.tx_id, ATOMIC_STATUS_ROLLED_BACK)
                remove_atomic(root, txn.tx_id)
            restored.extend(touched)
    return restored
