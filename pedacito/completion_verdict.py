"""WP-9627: independent, revision-bound completion verification.

This module is the authoritative record and verdict contract for whether a
task is actually complete.  It deliberately verifies *observed* evidence:
model claims (``"done"``, ``"tests pass"``, ``source="model"``) are rejected
and can never turn a task into ``Verified``.

Persisted state (per task and revision)
---------------------------------------
* original requirements and their mandatory flag,
* acceptance checks (command, linked requirements, covered files, protected),
* changed files with content hashes,
* command results (observed exit code, output digest, covered requirements,
  file hashes bound at observation time),
* independent evidence records and unresolved risks,
* stop reasons and lifecycle events (delegation, retry, compaction,
  interruption, provider switch) so obligations survive handoff.

A check result is bound to the revision SHA *and* to the content hashes of
its observed files.  When a file changes after a pass (either explicitly via
:meth:`CompletionVerdictStore.record_file_change` or on disk when the current
directory is compared), affected passing checks are invalidated automatically.

Six-state verdict contract
--------------------------
=====================  ====  =============================================
State                  Exit  Meaning
=====================  ====  =============================================
``Verified``               0  all mandatory evidence current and passing
``Partially verified``     2  some mandatory evidence current/passing,
                             remainder missing/non-blocking
``Implemented``            3  verification pending (or stubbed)
``Blocked``                4  external prerequisite missing
``Budget exhausted``       5  safe checkpoint, zero paid headroom left
``Failed``                 1  failed check or unmet requirement
=====================  ====  =============================================

Only ``Verified`` has exit code ``0``.  The same state, exit code and reason
payload is used in JSON, CLI/TUI/GUI client views and campaign reports.

Precedence preserves underlying failures and stop reasons: a failed check or
unmet requirement always yields ``Failed`` even if a blocker or exhausted
budget is also present; stop reasons remain in the payload.  ``Blocked``
outranks an exhausted budget.  ``Budget exhausted`` is used while mandatory
proof is incomplete; if every mandatory requirement and check is already
verified on the current revision, the verdict is ``Verified`` and the budget
stop reason is still preserved in the payload.

Persistence is atomic, symlink-safe, ``0o600`` and fsynced (file + parent
directory).  Corrupt or malformed store files fail closed with
:class:`StoreCorruptError`; they are never silently reset or overwritten.
"""
from __future__ import annotations

import contextlib
import copy
import errno
import hashlib
import json
import os
import stat
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

try:  # POSIX advisory locking
    import fcntl  # type: ignore
except Exception:  # pragma: no cover - Windows
    fcntl = None  # type: ignore

try:  # Windows cross-process locking
    import msvcrt  # type: ignore
except Exception:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore

_WINDOWS = os.name == "nt"
_WIN_LOCK_RETRY_S = 0.01
_WIN_LOCK_TIMEOUT_S = 30.0
_WIN_LOCK_MAX_ATTEMPTS = 3000
_WIN_LOCK_RETRY_ERRNOS = frozenset(
    e for e in (
        errno.EACCES,
        errno.EAGAIN,
        errno.EDEADLK,
        getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
    )
)
_WIN_REPLACE_ATTEMPTS = 10

SCHEMA = "pedacito/completion-verdict-v1"
SCHEMA_VERSION = 1

VERIFIED = "Verified"
PARTIALLY_VERIFIED = "Partially verified"
IMPLEMENTED = "Implemented"
BLOCKED = "Blocked"
BUDGET_EXHAUSTED = "Budget exhausted"
FAILED = "Failed"

STATES = (
    VERIFIED,
    PARTIALLY_VERIFIED,
    IMPLEMENTED,
    BLOCKED,
    BUDGET_EXHAUSTED,
    FAILED,
)

#: Canonical state -> process exit code.  Only Verified is success (0).
EXIT_CODES: dict[str, int] = {
    VERIFIED: 0,
    PARTIALLY_VERIFIED: 2,
    IMPLEMENTED: 3,
    BLOCKED: 4,
    BUDGET_EXHAUSTED: 5,
    FAILED: 1,
}

CLIENTS = ("json", "cli", "tui", "gui", "campaign")

MODEL_SOURCES = frozenset(
    {
        "model",
        "assistant",
        "llm",
        "agent",
        "chat",
        "claim",
        "self_report",
        "self-report",
        "model_assertion",
        "assertion",
    }
)

LIFECYCLE_EVENTS = (
    "delegation",
    "retry",
    "compaction",
    "interruption",
    "provider_switch",
)

#: Backward-compatible mapping from legacy task/campaign status strings.
#: Model-style completion claims (``done``, ``ok``, ``passed``) never map to
#: Verified; a legacy ``applied`` is Implemented until checks are observed.
LEGACY_STATUS_MAP: dict[str, str] = {
    "verified": VERIFIED,
    "partially_verified": PARTIALLY_VERIFIED,
    "partially verified": PARTIALLY_VERIFIED,
    "partial": PARTIALLY_VERIFIED,
    "implemented": IMPLEMENTED,
    "applied": IMPLEMENTED,
    "done": IMPLEMENTED,
    "complete": IMPLEMENTED,
    "completed": IMPLEMENTED,
    "pending": IMPLEMENTED,
    "queued": IMPLEMENTED,
    "in_progress": IMPLEMENTED,
    "running": IMPLEMENTED,
    "interrupted": IMPLEMENTED,
    "skipped": IMPLEMENTED,
    "gated": IMPLEMENTED,
    "paused": IMPLEMENTED,
    "ok": PARTIALLY_VERIFIED,
    "passed": PARTIALLY_VERIFIED,
    "pass": PARTIALLY_VERIFIED,
    "green": PARTIALLY_VERIFIED,
    "success": PARTIALLY_VERIFIED,
    "blocked": BLOCKED,
    "missing_hardware": BLOCKED,
    "missing hardware": BLOCKED,
    "missing_runner": BLOCKED,
    "missing runner": BLOCKED,
    "missing_approval": BLOCKED,
    "unavailable": BLOCKED,
    "external_prerequisite": BLOCKED,
    "budget_exhausted": BUDGET_EXHAUSTED,
    "budget-exhausted": BUDGET_EXHAUSTED,
    "budget exhausted": BUDGET_EXHAUSTED,
    "exhausted": BUDGET_EXHAUSTED,
    "out_of_budget": BUDGET_EXHAUSTED,
    "failed": FAILED,
    "fail": FAILED,
    "error": FAILED,
    "unmet": FAILED,
}

#: Backward-compatible mapping for legacy per-check status strings.
LEGACY_CHECK_STATUS_MAP: dict[str, str] = {
    "ok": "passed",
    "pass": "passed",
    "passed": "passed",
    "passing": "passed",
    "green": "passed",
    "success": "passed",
    "done": "passed",
    "failed": "failed",
    "fail": "failed",
    "error": "failed",
    "failure": "failed",
    "red": "failed",
    "skipped": "skipped",
    "skip": "skipped",
    "not_run": "skipped",
    "blocked": "blocked",
    "pending": "pending",
    "queued": "pending",
    "interrupted": "interrupted",
    "cancelled": "interrupted",
    "canceled": "interrupted",
}

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


class CompletionVerdictError(RuntimeError):
    """Base error for completion verdict storage and verification."""


class StoreCorruptError(CompletionVerdictError):
    """Persisted store is corrupt or malformed; fail closed."""


class UnsafeStorePathError(CompletionVerdictError):
    """Store path or lock path is a symlink or otherwise unsafe."""


class ModelAssertionRejected(CompletionVerdictError):
    """A model assertion/claim was supplied as verification evidence."""


class UnknownTaskError(CompletionVerdictError):
    pass


class UnknownCheckError(CompletionVerdictError):
    pass


class UnknownRequirementError(CompletionVerdictError):
    pass


class DuplicateRequirementError(CompletionVerdictError):
    pass


class DuplicateCheckError(CompletionVerdictError):
    pass


class InvalidStoreError(CompletionVerdictError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8", "replace")).hexdigest()


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path)
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _norm_rel(value: Any) -> str:
    text = str(value or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    if not text:
        raise InvalidStoreError("file path must not be empty")
    if text.startswith("/") or (len(text) >= 2 and text[1] == ":"):
        raise InvalidStoreError(f"absolute file path refused: {value!r}")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise InvalidStoreError(f"path traversal refused: {value!r}")
    if not parts:
        raise InvalidStoreError(f"invalid file path: {value!r}")
    return "/".join(parts)


def _listify(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return list(value.keys())
    return list(value)


def _norm_requirements(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if raw is None:
        return out
    if isinstance(raw, (str, Mapping)):
        raw = [raw]
    for idx, item in enumerate(raw, 1):
        if isinstance(item, str):
            entry = {"id": f"R{idx}", "text": item, "mandatory": True}
        elif isinstance(item, Mapping):
            rid = str(item.get("id") or f"R{idx}")
            text = item.get("text")
            if text is None:
                text = item.get("requirement")
            if text is None:
                text = item.get("description", "")
            entry = {
                "id": rid,
                "text": str(text),
                "mandatory": bool(item.get("mandatory", True)),
            }
            if item.get("unmet"):
                entry["unmet"] = True
                entry["failed_reason"] = str(item.get("failed_reason", ""))
        else:
            raise InvalidStoreError("requirements must be strings or mappings")
        if not entry["id"] or entry["id"] in seen:
            raise DuplicateRequirementError(f"duplicate/invalid requirement id {entry['id']!r}")
        seen.add(entry["id"])
        out.append(entry)
    return out


def _norm_checks(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if raw is None:
        return out
    if isinstance(raw, Mapping):
        raw = [raw]
    for idx, item in enumerate(raw, 1):
        if isinstance(item, str):
            item = {"id": f"C{idx}", "command": item}
        if not isinstance(item, Mapping):
            raise InvalidStoreError("checks must be strings or mappings")
        cid = str(item.get("id") or f"C{idx}")
        if not cid or cid in seen:
            raise DuplicateCheckError(f"duplicate/invalid check id {cid!r}")
        seen.add(cid)
        req_ids = [
            str(x)
            for x in _listify(
                item.get("requirement_ids", item.get("requirements", item.get("covers")))
            )
        ]
        files = [_norm_rel(x) for x in _listify(item.get("files"))]
        out.append(
            {
                "id": cid,
                "command": str(item.get("command", item.get("cmd", "")) or ""),
                "kind": str(item.get("kind", item.get("type", "test")) or "test"),
                "requirement_ids": req_ids,
                "mandatory": bool(item.get("mandatory", True)),
                "protected": bool(item.get("protected", False)),
                "files": files,
                "description": str(item.get("description", "") or ""),
            }
        )
    return out


def _empty_state() -> dict[str, Any]:
    return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "tasks": {}}


_RESULT_STATUSES = frozenset(
    {
        "passed",
        "passed_unmapped",
        "failed",
        "skipped",
        "blocked",
        "interrupted",
        "stale",
        "pending",
    }
)


def validate_campaign_check(task: Mapping[str, Any], command: str, *,
                            runner: bool = True) -> None:
    """Check the store against the separately approved campaign definition."""
    check = next((c for c in task["checks"] if c["id"] == "campaign-verify"), None)
    if not command and check is None:
        # A plan without an executable acceptance command may have separate
        # independent checks. They never authorize executing a command.
        return
    if (not check or check["command"] != command or not check["protected"]
            or not check["mandatory"] or (runner and check["files"]) or check["kind"] != "test"
            or check["requirement_ids"] != ["R1"]
            or not any(r["id"] == "R1" and r["mandatory"] for r in task["requirements"])):
        raise InvalidStoreError("protected acceptance check differs from approved plan")


def _fields(row: Any, strings: str, flags: str = "") -> None:
    if (not isinstance(row, dict)
            or any(not isinstance(row.get(k), str) for k in strings.split())
            or any(type(row.get(k)) is not bool for k in flags.split())):
        raise StoreCorruptError(f"malformed verdict record ({strings} {flags})")


def _strings(values: Any) -> None:
    if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
        raise StoreCorruptError("malformed verdict string list")


def _digest(value: Any) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def _validate_path(name: Any) -> None:
    try:
        if not isinstance(name, str) or "\0" in name or _norm_rel(name) != name:
            raise InvalidStoreError("invalid path")
        name.encode("utf-8")
    except (InvalidStoreError, UnicodeError) as exc:
        raise StoreCorruptError("malformed file path") from exc


def _validate_files(files: Any, *, scope: bool = False) -> None:
    if not isinstance(files, dict):
        raise StoreCorruptError("malformed file table")
    for name, value in files.items():
        _validate_path(name)
        if scope:
            if not _digest(value):
                raise StoreCorruptError("invalid workspace digest")
        else:
            _fields(value, "sha256", "exists")
            if not (_digest(value["sha256"]) if value["exists"] else value["sha256"] == ""):
                raise StoreCorruptError("invalid file digest")


def _validate_scope(row: Mapping[str, Any], check: Mapping[str, Any]) -> None:
    _validate_files(row.get("bound_files"))
    _validate_files(row.get("scope_snapshot"), scope=True)
    scope_all = not check["files"]
    if row.get("scope_all") is not scope_all:
        raise StoreCorruptError("receipt scope differs from check")
    if check["files"] and (set(row["bound_files"]) != set(check["files"])
                           or row["scope_snapshot"]):
        raise StoreCorruptError("incomplete check file binding")


def _validate_records(owner: dict[str, Any], risk_key: str) -> None:
    for key in ("checks", "requirements", risk_key, "lifecycle_events"):
        if not isinstance(owner.get(key), list):
            raise StoreCorruptError(f"malformed {key}")
    for risk in owner[risk_key]:
        _fields(risk, "id description severity revision created_at resolution", "blocking resolved")
    for event in owner["lifecycle_events"]:
        _fields(event, "event detail provider child_task_id revision recorded_at")
        if event["event"] not in LIFECYCLE_EVENTS:
            raise StoreCorruptError("invalid lifecycle event")
    ids: set[str] = set()
    for req in owner["requirements"]:
        _fields(req, "id text", "mandatory")
        if (not req["id"] or req["id"] in ids or type(req.get("unmet", False)) is not bool
                or not isinstance(req.get("failed_reason", ""), str)):
            raise StoreCorruptError("invalid requirement")
        ids.add(req["id"])
    checks = set()
    for check in owner["checks"]:
        _fields(check, "id command kind description", "mandatory protected")
        _strings(check.get("files"))
        for name in check["files"]:
            _validate_path(name)
        _strings(check.get("requirement_ids"))
        if (not check["id"] or check["id"] in checks
                or not ids.issuperset(check["requirement_ids"])):
            raise StoreCorruptError("invalid acceptance check")
        checks.add(check["id"])


def _validate_check_result(
    path: Path,
    tid: str,
    rev: str,
    result: Any,
    checks_by_id: Mapping[str, Mapping[str, Any]],
) -> None:
    if not isinstance(result, dict):
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} has malformed command result"
        )
    check_id = result.get("check_id")
    if not isinstance(check_id, str) or not check_id:
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} result has invalid check_id"
        )
    if check_id not in checks_by_id:
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} result references unknown check {check_id!r}"
        )
    check = checks_by_id[check_id]
    result_rev = result.get("revision")
    if not isinstance(result_rev, str) or result_rev != rev:
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} result revision mismatch: {result_rev!r}"
        )
    registered_command = str(check.get("command", "") or "")
    result_command = result.get("command")
    if not isinstance(result_command, str) or result_command != registered_command:
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} result command mismatch "
            f"for check {check_id!r}"
        )
    status = result.get("status")
    if not isinstance(status, str) or status not in _RESULT_STATUSES:
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} result has invalid status {status!r}"
        )
    exit_code = result.get("exit_code")
    if exit_code is not None and (
        isinstance(exit_code, bool) or not isinstance(exit_code, int)
    ):
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} result has invalid exit_code"
        )
    if status in ("passed", "passed_unmapped") and exit_code != 0:
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} result status {status!r} "
            "requires exit_code 0"
        )
    if status == "failed" and exit_code == 0:
        raise StoreCorruptError(
            f"store {path.name} task {tid} revision {rev} failed result has exit_code 0"
        )
    _fields(result, "result_id kind output_sha256 output_excerpt source observed_at "
            "blocked_reason stale_reason invalidated_reason invalidated_at",
            "invalidated skipped scope_all")
    _strings(result.get("covered_requirement_ids"))
    _strings(result.get("stale_paths"))
    _validate_scope(result, check)
    src = result["source"].strip().casefold()
    if (not src or src in MODEL_SOURCES or not result["result_id"]
            or not result["observed_at"] or not _digest(result["output_sha256"])
            or result["kind"] != check["kind"] or "exit_code" not in result
            or result.get("model_asserted", False) is not False
            or result["invalidated"] != bool(result["invalidated_reason"])
            or result["invalidated"] != bool(result["invalidated_at"])):
        raise StoreCorruptError("invalid command receipt provenance")
    if status in ("passed", "passed_unmapped"):
        mapped = not check["requirement_ids"] or bool(
            set(check["requirement_ids"]).intersection(result["covered_requirement_ids"]))
        if (result["skipped"] or result["blocked_reason"] or result["stale_reason"]
                or result["stale_paths"] or result.get("interrupted", False) is not False
                or mapped != (status == "passed")):
            raise StoreCorruptError("contradictory passing receipt")


def _validate_state(state: Any, path: Path) -> dict[str, Any]:
    if not isinstance(state, dict):
        raise StoreCorruptError(f"store {path.name} is not a JSON object")
    if state.get("schema") != SCHEMA:
        raise StoreCorruptError(
            f"store {path.name} has unexpected schema {state.get('schema')!r}"
        )
    if type(state.get("schema_version")) is not int or state["schema_version"] != SCHEMA_VERSION:
        raise StoreCorruptError(
            f"store {path.name} has unsupported version {state.get('schema_version')!r}"
        )
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        raise StoreCorruptError(f"store {path.name} has no task table")
    for tid, task in tasks.items():
        if not isinstance(tid, str) or not isinstance(task, dict):
            raise StoreCorruptError(f"store {path.name} has malformed task entry")
        _fields(task, "task_id objective created_at current_revision", "budget_exhausted")
        if (not tid or task["task_id"] != tid or not isinstance(task.get("revisions"), dict)
                or task["current_revision"] not in task["revisions"]
                or not isinstance(task.get("stop_reasons"), list)):
            raise StoreCorruptError(f"malformed task {tid}")
        _validate_records(task, "risks")
        if task.get("legacy_status") is not None:
            _fields(task["legacy_status"], "raw mapped")
        for stop in task["stop_reasons"]:
            _fields(stop, "code detail revision recorded_at")
            if not stop["code"]:
                raise StoreCorruptError("empty stop code")
        checks_by_id = {c["id"]: c for c in task["checks"]}
        for rev, rec in (task.get("revisions") or {}).items():
            if not isinstance(rev, str) or not isinstance(rec, dict):
                raise StoreCorruptError(f"store {path.name} task {tid} has malformed revision")
            _fields(rec, "revision created_at")
            if (not rev or rec["revision"] != rev or any(not isinstance(rec.get(k), list)
                    for k in ("command_results", "evidence", "invalidations"))):
                raise StoreCorruptError(f"malformed revision {rev}")
            _validate_records(rec, "unresolved_risks")
            _validate_files(rec.get("changed_files"))
            _validate_files(rec.get("observed_files"))
            invalidated = set()
            for item in rec["invalidations"]:
                _fields(item, "check_id result_id reason at")
                _strings(item.get("paths"))
                if not item["paths"] or not item["reason"] or not item["at"]:
                    raise StoreCorruptError("incomplete invalidation")
                invalidated.add((item["result_id"], item["check_id"], item["reason"], item["at"]))
            for item in rec["evidence"]:
                _fields(item, "id kind summary source revision artifact_path artifact_sha256 "
                        "check_id observed_at")
                if (item["revision"] != rev or item["source"].strip().casefold() in MODEL_SOURCES
                        or not item["source"].strip() or "passed" not in item
                        or (item["passed"] is not None and type(item["passed"]) is not bool)):
                    raise StoreCorruptError("invalid evidence record")
            ids = set()
            for result in rec["command_results"]:
                _validate_check_result(path, tid, rev, result, checks_by_id)
                if result["result_id"] in ids:
                    raise StoreCorruptError("duplicate command receipt")
                ids.add(result["result_id"])
                if result["invalidated"]:
                    key = (result["result_id"], result["check_id"],
                           result["invalidated_reason"], result["invalidated_at"])
                    if key not in invalidated:
                        raise StoreCorruptError("missing receipt invalidation")
                    invalidated.remove(key)
            if invalidated:
                raise StoreCorruptError("orphaned receipt invalidation")
    return state


def map_legacy_status(legacy: Any) -> str:
    """Map a legacy task/campaign status string to a canonical verdict state.

    Raises :class:`ValueError` for unknown strings (fail closed).  Mapping is
    for compatibility/display only; it never creates evidence by itself.
    """
    raw = str(legacy or "").strip().casefold()
    if raw in LEGACY_STATUS_MAP:
        return LEGACY_STATUS_MAP[raw]
    key = raw.replace("-", "_").replace(" ", "_")
    if key in LEGACY_STATUS_MAP:
        return LEGACY_STATUS_MAP[key]
    raise ValueError(f"unknown legacy status: {legacy!r}")


def map_legacy_check_status(legacy: Any) -> str:
    """Map a legacy per-check status string to the normalized check status."""
    key = str(legacy or "").strip().casefold().replace("-", "_")
    if key in LEGACY_CHECK_STATUS_MAP:
        return LEGACY_CHECK_STATUS_MAP[key]
    raise ValueError(f"unknown legacy check status: {legacy!r}")


def exit_code_for(state_or_verdict: Any) -> int:
    """Return the canonical exit code for a state string or verdict payload."""
    if isinstance(state_or_verdict, Mapping):
        if "state" not in state_or_verdict:
            raise ValueError("verdict mapping has no state")
        state = state_or_verdict["state"]
        expected = EXIT_CODES.get(str(state))
        if expected is None:
            raise ValueError(f"unknown verdict state {state!r}")
        if "exit_code" in state_or_verdict and int(state_or_verdict["exit_code"]) != expected:
            raise ValueError("verdict exit_code disagrees with canonical contract")
        return expected
    state = str(state_or_verdict)
    if state not in EXIT_CODES:
        raise ValueError(f"unknown verdict state {state!r}")
    return EXIT_CODES[state]


def to_json(payload: Any, *, indent: int | None = 2) -> str:
    """Canonical JSON serialization used by clients and reports."""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=indent)


def client_view(verdict: Mapping[str, Any], client: str) -> dict[str, Any]:
    """Render one verdict for a client while preserving canonical fields."""
    name = str(client or "").strip().casefold()
    if name not in CLIENTS:
        raise ValueError(f"unknown client {client!r}")
    state = str(verdict.get("state"))
    code = exit_code_for(verdict)
    view: dict[str, Any] = {
        "client": name,
        "task_id": verdict.get("task_id", ""),
        "revision": verdict.get("revision", ""),
        "state": state,
        "exit_code": code,
        "verified": state == VERIFIED,
        "completed_success": state == VERIFIED,
        "reasons": list(verdict.get("reasons", [])),
        "underlying_failures": list(verdict.get("underlying_failures", [])),
        "stop_reasons": list(verdict.get("stop_reasons", [])),
    }
    if name == "json":
        view["payload"] = copy.deepcopy(dict(verdict))
    elif name == "campaign":
        view["summary"] = str(verdict.get("summary", f"{state} @ {verdict.get('revision', '')}"))
    else:
        rev = verdict.get("revision", "")
        view["label"] = f"{state} [{rev}]"
        view["summary"] = f"{state} @ {rev}"
    return view


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":  # pragma: no cover - Windows
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomic 0o600, fsynced, symlink-safe write (temp + replace + dir fsync)."""
    path = Path(path)
    try:
        if path.is_symlink():
            raise UnsafeStorePathError(f"refusing to write through symlink store path: {path}")
    except OSError as exc:
        raise CompletionVerdictError(f"cannot stat store path: {exc}") from exc
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    raw = str(text).encode("utf-8")
    fd = os.open(str(tmp), flags, 0o600)
    try:
        view = memoryview(raw)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]
        os.fsync(fd)
        if hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
    finally:
        os.close(fd)
    try:
        # Fail closed if the destination was swapped to a symlink just before
        # replacement; os.replace itself never follows the destination link.
        # On Windows transient sharing violations are retried, re-verifying
        # the symlink safety on every attempt.
        attempts = _WIN_REPLACE_ATTEMPTS if _WINDOWS else 1
        last_exc: BaseException | None = None
        for attempt in range(attempts):
            try:
                if path.is_symlink():
                    raise UnsafeStorePathError(
                        f"refusing to replace symlink store path: {path}")
            except OSError as exc:
                raise CompletionVerdictError(
                    f"cannot stat store path before replace: {exc}") from exc
            try:
                os.replace(str(tmp), str(path))
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    raise
                time.sleep(_WIN_LOCK_RETRY_S * (attempt + 1))
        if last_exc is not None:  # pragma: no cover - loop always breaks/raises
            raise last_exc
        _fsync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


def _safe_read(path: Path) -> str | None:
    """Read a store file without following symlinks; fail closed."""
    path = Path(path)
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoreCorruptError(f"cannot stat store {path.name}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise UnsafeStorePathError(f"refusing to read symlink store path: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise UnsafeStorePathError(f"store path is not a regular file: {path}")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise StoreCorruptError(f"cannot open store {path.name}: {exc}") from exc
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError as exc:
        raise StoreCorruptError(f"cannot read store {path.name}: {exc}") from exc
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StoreCorruptError(f"store {path.name} is not UTF-8") from exc


def _deep(value: Any) -> Any:
    return copy.deepcopy(value)


def _ensure_lock_byte(fd: int) -> None:
    """Windows msvcrt.locking needs an existing byte at the lock offset."""
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
    except OSError:
        pass


def _acquire_file_lock(fd: int) -> None:
    """Take the exclusive cross-process lock for an already-open lock fd."""
    if _WINDOWS:
        if msvcrt is None:  # pragma: no cover - defensive
            raise CompletionVerdictError(
                "Windows file locking unavailable (msvcrt missing)")
        _ensure_lock_byte(fd)
        deadline = time.monotonic() + _WIN_LOCK_TIMEOUT_S
        attempts = 0
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno is not None and exc.errno not in _WIN_LOCK_RETRY_ERRNOS:
                    raise CompletionVerdictError(
                        f"cannot acquire Windows store lock: {exc}") from exc
                attempts += 1
                if attempts >= _WIN_LOCK_MAX_ATTEMPTS or time.monotonic() >= deadline:
                    raise CompletionVerdictError(
                        f"timed out acquiring Windows store lock: {exc}") from exc
                time.sleep(_WIN_LOCK_RETRY_S)
    if fcntl is None:
        raise CompletionVerdictError(
            "no cross-process file locking available on this platform")
    fcntl.flock(fd, fcntl.LOCK_EX)


def _release_file_lock(fd: int) -> None:
    try:
        if _WINDOWS:
            if msvcrt is None:
                return
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


_SCOPE_EXCLUDED_DIRS = frozenset({
    ".git",
    ".pedacito",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "venv",
    "node_modules",
    ".idea",
    ".vscode",
    "dist",
    "build",
})


class CompletionVerdictStore:
    """Durable per-task, revision-bound requirements/checks/evidence store.

    All mutations take a process thread lock plus (on POSIX) an advisory file
    lock, reload the durable state, apply the change, and atomically replace
    the store.  Existing store files are read with ``O_NOFOLLOW`` and any
    corrupt/symlinked path fails closed.
    """

    def __init__(self, path: str | Path, *, root: str | Path | None = None) -> None:
        self.path = Path(path)
        self.root = Path(root) if root is not None else None
        self._thread_lock = _thread_lock_for(self.path.resolve())
        # Eagerly validate an existing store so corruption fails closed at open.
        with self._lock():
            self._load_unlocked()

    # ------------------------------------------------------------ persistence
    @contextlib.contextmanager
    def _lock(self):
        with self._thread_lock:
            lock_path = self.path.with_name(self.path.name + ".lock")
            try:
                if lock_path.is_symlink():
                    raise UnsafeStorePathError(
                        f"refusing symlink lock path: {lock_path}"
                    )
            except OSError as exc:
                raise CompletionVerdictError(f"cannot stat lock path: {exc}") from exc
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            try:
                fd = os.open(str(lock_path), flags, 0o600)
            except OSError as exc:
                raise UnsafeStorePathError(f"cannot open lock path: {exc}") from exc
            try:
                if hasattr(os, "fchmod"):
                    try:
                        os.fchmod(fd, 0o600)
                    except OSError:
                        pass
                _acquire_file_lock(fd)
                try:
                    yield
                finally:
                    _release_file_lock(fd)
            finally:
                os.close(fd)

    def _load_unlocked(self) -> dict[str, Any]:
        raw = _safe_read(self.path)
        if raw is None:
            return _empty_state()
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise StoreCorruptError(f"store {self.path.name} contains invalid JSON: {exc}") from exc
        return _validate_state(parsed, self.path)

    def _save_unlocked(self, state: dict[str, Any]) -> None:
        _validate_state(state, self.path)
        _atomic_write_text(self.path, to_json(state, indent=2) + "\n")

    @contextlib.contextmanager
    def _tx(self, *, write: bool = True):
        with self._lock():
            state = self._load_unlocked()
            yield state
            if write:
                self._save_unlocked(state)

    # -------------------------------------------------------------- validation
    @staticmethod
    def _require_task(state: Mapping[str, Any], task_id: str) -> dict[str, Any]:
        task = (state.get("tasks") or {}).get(str(task_id))
        if not isinstance(task, dict):
            raise UnknownTaskError(f"unknown task {task_id!r}")
        return task

    @staticmethod
    def _require_check(task: Mapping[str, Any], check_id: str) -> dict[str, Any]:
        for check in task.get("checks", []):
            if check.get("id") == check_id:
                return check
        raise UnknownCheckError(f"unknown check {check_id!r}")

    @staticmethod
    def _require_requirement(task: Mapping[str, Any], req_id: str) -> dict[str, Any]:
        for req in task.get("requirements", []):
            if req.get("id") == req_id:
                return req
        raise UnknownRequirementError(f"unknown requirement {req_id!r}")

    def _hash_file(self, rel: str, *, root: Path | None = None) -> dict[str, Any]:
        rel = _norm_rel(rel)
        root = root or self.root
        if root is None:
            return {"sha256": "", "exists": False}
        p = root / rel
        try:
            if not p.is_file():
                return {"sha256": "", "exists": False}
            return {
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "exists": True,
            }
        except OSError:
            return {"sha256": "", "exists": False}

    def _snapshot_requirements(self, task: Mapping[str, Any]) -> list[dict[str, Any]]:
        return _deep(task.get("requirements", []))

    def _snapshot_checks(self, task: Mapping[str, Any]) -> list[dict[str, Any]]:
        return _deep(task.get("checks", []))

    def _new_revision_record(
        self, task: Mapping[str, Any], revision: str, changed_files: Iterable[str] = ()
    ) -> dict[str, Any]:
        changed: dict[str, Any] = {}
        for rel in changed_files:
            norm = _norm_rel(rel)
            changed[norm] = self._hash_file(norm)
        risks = [
            _deep(r)
            for r in task.get("risks", [])
            if not r.get("resolved")
        ]
        return {
            "revision": revision,
            "created_at": _now(),
            "changed_files": changed,
            "observed_files": _deep(changed),
            "requirements": self._snapshot_requirements(task),
            "checks": self._snapshot_checks(task),
            "command_results": [],
            "evidence": [],
            "unresolved_risks": risks,
            "lifecycle_events": [],
            "invalidations": [],
        }

    def _ensure_revision(
        self, task: dict[str, Any], revision: str, changed_files: Iterable[str] = ()
    ) -> dict[str, Any]:
        revisions = task.setdefault("revisions", {})
        rec = revisions.get(revision)
        if not isinstance(rec, dict):
            rec = self._new_revision_record(task, revision, changed_files)
            revisions[revision] = rec
        else:
            for rel in changed_files:
                norm = _norm_rel(rel)
                h = self._hash_file(norm)
                rec.setdefault("changed_files", {})[norm] = h
                rec.setdefault("observed_files", {})[norm] = _deep(h)
        return rec

    def _scope_snapshot(self, root: Path | None = None) -> dict[str, str]:
        """Hash every tracked-looking file under root for whole-revision checks.

        Used to detect newly added (including untracked) files and changed
        files after a whole-revision check passed. Excludes VCS and tooling
        metadata directories so the snapshot stays bounded.
        """
        root = root or self.root
        if root is None:
            return {}
        out: dict[str, str] = {}
        root = root.resolve()
        store_path = self.path.expanduser().resolve()
        lock_path = store_path.with_name(store_path.name + ".lock")
        tmp_prefix = f".{store_path.name}."
        def unreadable(exc: OSError) -> None:
            raise InvalidStoreError(f"cannot snapshot workspace: {exc}") from exc

        walker = os.walk(str(root), followlinks=False, onerror=unreadable)
        for dirpath, dirnames, filenames in walker:
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _SCOPE_EXCLUDED_DIRS and not d.endswith(".egg-info")
            )
            links = [d for d in dirnames if (Path(dirpath) / d).is_symlink()]
            for name in sorted(filenames + links):
                full = Path(dirpath) / name
                if full in (store_path, lock_path) or (
                        full.parent == store_path.parent and name.startswith(tmp_prefix)):
                    continue
                rel = full.relative_to(root).as_posix()
                try:
                    st = os.lstat(str(full))
                    if stat.S_ISLNK(st.st_mode):
                        out[rel] = _sha256_text("symlink\0" + os.readlink(full))
                    elif stat.S_ISREG(st.st_mode):
                        out[rel] = hashlib.sha256(full.read_bytes()).hexdigest()
                    else:
                        out[rel] = _sha256_text(f"special\0{st.st_mode}:{st.st_rdev}")
                except OSError as exc:
                    unreadable(exc)
        return out

    def _scope_diff(
        self, before: Mapping[str, Any], after: Mapping[str, Any]
    ) -> tuple[list[str], list[str], list[str]]:
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        modified = sorted(
            k for k in (set(before) & set(after))
            if str(before.get(k)) != str(after.get(k))
        )
        return added, removed, modified

    # ------------------------------------------------------------ task lifecycle
    def create_task(
        self,
        task_id: str,
        objective: str = "",
        requirements: Any = None,
        checks: Any = None,
        *,
        revision: str = "rev-1",
        changed_files: Iterable[str] = (),
    ) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        if not tid:
            raise InvalidStoreError("task_id must not be empty")
        rev = str(revision or "").strip()
        if not rev:
            raise InvalidStoreError("revision must not be empty")
        reqs = _norm_requirements(requirements)
        chks = _norm_checks(checks)
        known_reqs = {r["id"] for r in reqs}
        for chk in chks:
            for rid in chk["requirement_ids"]:
                if rid not in known_reqs:
                    raise UnknownRequirementError(
                        f"check {chk['id']} references unknown requirement {rid!r}"
                    )
        with self._tx() as state:
            tasks = state.setdefault("tasks", {})
            if tid in tasks:
                raise InvalidStoreError(f"task {tid!r} already exists")
            task = {
                "task_id": tid,
                "objective": str(objective or ""),
                "created_at": _now(),
                "current_revision": rev,
                "requirements": reqs,
                "checks": chks,
                "revisions": {},
                "risks": [],
                "stop_reasons": [],
                "lifecycle_events": [],
                "budget_exhausted": False,
                "legacy_status": None,
            }
            tasks[tid] = task
            self._ensure_revision(task, rev, changed_files)
            return _deep(task)

    def register_requirement(
        self, task_id: str, req_id: str, text: str, *, mandatory: bool = True
    ) -> dict[str, Any]:
        rid = str(req_id or "").strip()
        if not rid:
            raise InvalidStoreError("requirement id must not be empty")
        with self._tx() as state:
            task = self._require_task(state, task_id)
            if any(r["id"] == rid for r in task["requirements"]):
                raise DuplicateRequirementError(f"requirement {rid!r} already exists")
            entry = {"id": rid, "text": str(text), "mandatory": bool(mandatory)}
            task["requirements"].append(entry)
            self._ensure_revision(task, task["current_revision"])["requirements"] = (
                self._snapshot_requirements(task)
            )
            return _deep(entry)

    def register_check(
        self,
        task_id: str,
        check_id: str,
        *,
        requirement_ids: Iterable[str] = (),
        command: str = "",
        kind: str = "test",
        mandatory: bool = True,
        protected: bool = False,
        files: Iterable[str] = (),
        description: str = "",
    ) -> dict[str, Any]:
        cid = str(check_id or "").strip()
        if not cid:
            raise InvalidStoreError("check id must not be empty")
        with self._tx() as state:
            task = self._require_task(state, task_id)
            if any(c["id"] == cid for c in task["checks"]):
                raise DuplicateCheckError(f"check {cid!r} already exists")
            known = {r["id"] for r in task["requirements"]}
            rids = [str(x) for x in requirement_ids]
            for rid in rids:
                if rid not in known:
                    raise UnknownRequirementError(f"unknown requirement {rid!r}")
            entry = {
                "id": cid,
                "command": str(command or ""),
                "kind": str(kind or "test"),
                "requirement_ids": rids,
                "mandatory": bool(mandatory),
                "protected": bool(protected),
                "files": [_norm_rel(f) for f in files],
                "description": str(description or ""),
            }
            task["checks"].append(entry)
            self._ensure_revision(task, task["current_revision"])["checks"] = (
                self._snapshot_checks(task)
            )
            return _deep(entry)

    def begin_revision(
        self, task_id: str, revision: str, *, changed_files: Iterable[str] = ()
    ) -> dict[str, Any]:
        rev = str(revision or "").strip()
        if not rev:
            raise InvalidStoreError("revision must not be empty")
        with self._tx() as state:
            task = self._require_task(state, task_id)
            if rev in task.get("revisions", {}):
                task["current_revision"] = rev
                rec = task["revisions"][rev]
                for rel in changed_files:
                    norm = _norm_rel(rel)
                    h = self._hash_file(norm)
                    rec.setdefault("changed_files", {})[norm] = h
                    rec.setdefault("observed_files", {})[norm] = _deep(h)
                # Reverting to an earlier revision must still notice files
                # added/changed on disk since that revision passed.
                self._refresh_invalidations(rec)
            else:
                task["current_revision"] = rev
                rec = self._ensure_revision(task, rev, changed_files)
            return _deep(
                {
                    "task_id": task["task_id"],
                    "revision": rev,
                    "changed_files": sorted(rec.get("changed_files", {})),
                }
            )

    def record_file_change(
        self, task_id: str, paths: Iterable[str], *, revision: str | None = None
    ) -> dict[str, Any]:
        """Record changed files and invalidate affected passing checks."""
        norms = [_norm_rel(p) for p in paths]
        if not norms:
            return {"task_id": task_id, "invalidated": []}
        with self._tx() as state:
            task = self._require_task(state, task_id)
            if revision is not None and str(revision) != task["current_revision"]:
                task["current_revision"] = str(revision)
            rec = self._ensure_revision(task, task["current_revision"], norms)
            now = _now()
            for rel in norms:
                h = self._hash_file(rel)
                rec.setdefault("changed_files", {})[rel] = h
                rec.setdefault("observed_files", {})[rel] = _deep(h)
            invalidated = self._invalidate_for_paths(rec, norms, now)
            return {
                "task_id": task["task_id"],
                "revision": task["current_revision"],
                "changed_files": sorted(rec.get("changed_files", {})),
                "invalidated": invalidated,
            }

    def _invalidate_for_paths(
        self, rec: dict[str, Any], changed_paths: Iterable[str], now: str
    ) -> list[dict[str, Any]]:
        changed = set(changed_paths)
        invalidated: list[dict[str, Any]] = []
        for result in rec.get("command_results", []):
            if result.get("invalidated"):
                continue
            if result.get("status") not in ("passed", "passed_unmapped"):
                continue
            if result.get("scope_all"):
                affected = list(sorted(changed))
            else:
                bound = set(result.get("bound_files", {}).keys())
                affected = sorted(bound & changed)
            if not affected:
                continue
            result["invalidated"] = True
            result["invalidated_reason"] = "file_changed_after_pass"
            result["invalidated_at"] = now
            inv = {
                "check_id": result.get("check_id", ""),
                "result_id": result.get("result_id", ""),
                "reason": "file_changed_after_pass",
                "paths": affected,
                "at": now,
            }
            rec.setdefault("invalidations", []).append(inv)
            invalidated.append(inv)
        return invalidated

    def _refresh_invalidations(self, rec: dict[str, Any]) -> bool:
        """Compare bound file hashes with disk; persist discovered staleness."""
        dirty = False
        now = _now()
        for result in rec.get("command_results", []):
            if result.get("invalidated"):
                continue
            if result.get("status") not in ("passed", "passed_unmapped"):
                continue
            if self.root is None:
                continue
            mismatched: list[str] = []
            for rel, snap in (result.get("bound_files") or {}).items():
                cur = self._hash_file(rel)
                if not isinstance(snap, Mapping) or cur.get("exists") != snap.get("exists") \
                        or cur.get("sha256") != snap.get("sha256"):
                    mismatched.append(rel)
            reason = "content_changed_after_pass"
            if result.get("scope_all") and isinstance(
                    result.get("scope_snapshot"), Mapping):
                current = self._scope_snapshot()
                added, removed, modified = self._scope_diff(
                    result.get("scope_snapshot") or {}, current)
                if added or removed or modified:
                    mismatched = sorted(set(mismatched) | set(added) | set(removed) | set(modified))
                    if added:
                        reason = "new_file_after_pass"
                    elif not mismatched:
                        reason = "scope_changed_after_pass"
            if mismatched:
                result["invalidated"] = True
                result["invalidated_reason"] = reason
                result["invalidated_at"] = now
                rec.setdefault("invalidations", []).append(
                    {
                        "check_id": result.get("check_id", ""),
                        "result_id": result.get("result_id", ""),
                        "reason": reason,
                        "paths": sorted(mismatched),
                        "at": now,
                    }
                )
                dirty = True
        return dirty

    # -------------------------------------------------------------- violations
    def mark_requirement_unmet(self, task_id: str, requirement_id: str, reason: str = "") -> dict[str, Any]:
        with self._tx() as state:
            task = self._require_task(state, task_id)
            req = self._require_requirement(task, requirement_id)
            req["unmet"] = True
            req["failed_reason"] = str(reason or "requirement unmet")
            rec = self._ensure_revision(task, task["current_revision"])
            for snap in rec.get("requirements", []):
                if snap.get("id") == requirement_id:
                    snap["unmet"] = True
                    snap["failed_reason"] = req["failed_reason"]
            return _deep(req)

    def add_risk(
        self,
        task_id: str,
        description: str,
        *,
        risk_id: str | None = None,
        severity: str = "medium",
        blocking: bool = False,
    ) -> dict[str, Any]:
        rid = str(risk_id or f"risk-{uuid.uuid4().hex[:8]}")
        with self._tx() as state:
            task = self._require_task(state, task_id)
            if any(r.get("id") == rid for r in task["risks"]):
                raise InvalidStoreError(f"risk {rid!r} already exists")
            entry = {
                "id": rid,
                "description": str(description),
                "severity": str(severity or "medium"),
                "blocking": bool(blocking),
                "revision": task["current_revision"],
                "created_at": _now(),
                "resolved": False,
                "resolution": "",
            }
            task["risks"].append(entry)
            rec = self._ensure_revision(task, task["current_revision"])
            rec.setdefault("unresolved_risks", []).append(_deep(entry))
            return _deep(entry)

    def resolve_risk(self, task_id: str, risk_id: str, note: str = "") -> dict[str, Any]:
        with self._tx() as state:
            task = self._require_task(state, task_id)
            target = None
            for risk in task.get("risks", []):
                if risk.get("id") == risk_id:
                    target = risk
                    break
            if target is None:
                raise InvalidStoreError(f"unknown risk {risk_id!r}")
            target["resolved"] = True
            target["resolution"] = str(note or "")
            target["resolved_at"] = _now()
            for rec in (task.get("revisions") or {}).values():
                for snap in rec.get("unresolved_risks", []):
                    if snap.get("id") == risk_id:
                        snap["resolved"] = True
                        snap["resolution"] = target["resolution"]
                        snap["resolved_at"] = target["resolved_at"]
            return _deep(target)

    def record_stop(
        self, task_id: str, code: str, detail: str = "", *, revision: str | None = None
    ) -> dict[str, Any]:
        norm_code = str(code or "").strip().casefold().replace("-", "_").replace(" ", "_")
        if not norm_code:
            raise InvalidStoreError("stop reason code must not be empty")
        with self._tx() as state:
            task = self._require_task(state, task_id)
            rev = str(revision) if revision is not None else task["current_revision"]
            entry = {
                "code": norm_code,
                "detail": str(detail or ""),
                "revision": rev,
                "recorded_at": _now(),
            }
            task["stop_reasons"].append(entry)
            if norm_code == "budget_exhausted":
                task["budget_exhausted"] = True
            return _deep(entry)

    def record_budget_exhausted(self, task_id: str, detail: str = "zero paid headroom") -> dict[str, Any]:
        return self.record_stop(task_id, "budget_exhausted", detail)

    def record_lifecycle_event(
        self,
        task_id: str,
        event: str,
        *,
        detail: str = "",
        provider: str = "",
        child_task_id: str = "",
        revision: str | None = None,
    ) -> dict[str, Any]:
        ev = str(event or "").strip().casefold()
        if ev not in LIFECYCLE_EVENTS:
            raise InvalidStoreError(f"unknown lifecycle event {event!r}")
        with self._tx() as state:
            task = self._require_task(state, task_id)
            rev = str(revision) if revision is not None else task["current_revision"]
            entry = {
                "event": ev,
                "detail": str(detail or ""),
                "provider": str(provider or ""),
                "child_task_id": str(child_task_id or ""),
                "revision": rev,
                "recorded_at": _now(),
            }
            task["lifecycle_events"].append(entry)
            rec = self._ensure_revision(task, rev)
            rec.setdefault("lifecycle_events", []).append(_deep(entry))
            return _deep(entry)

    # -------------------------------------------------------------- execution
    def capture_execution_snapshot(
        self,
        task_id: str,
        check_id: str,
        *,
        revision: str | None = None,
        extra_paths: Iterable[str] = (),
        work_root: Path | None = None,
    ) -> dict[str, Any]:
        """Capture the workspace state at check-execution time.

        Receipts bind to this snapshot rather than to the filesystem state
        observed later (after callbacks/journal hooks), so post-execution
        edits invalidate the receipt instead of being hashed into it.
        """
        with self._lock():
            state = self._load_unlocked()
            task = self._require_task(state, task_id)
            check = self._require_check(task, check_id)
            rev = str(revision) if revision is not None else task["current_revision"]
            rec = task.get("revisions", {}).get(rev)
            if not isinstance(rec, dict):
                rec = self._new_revision_record(task, rev)
            explicit_files = list(check.get("files") or [])
            if explicit_files:
                scope_all = False
                scope_paths = sorted(set(explicit_files))
            else:
                scope_all = True
                scope_paths = sorted(
                    set(rec.get("changed_files", {}).keys())
                    | set(rec.get("observed_files", {}).keys())
                    | {_norm_rel(p) for p in extra_paths}
                )
            return {
                "revision": rev,
                "check_id": str(check_id),
                "scope_all": scope_all,
                "bound_files": {p: self._hash_file(p, root=work_root) for p in scope_paths},
                "scope_snapshot": self._scope_snapshot(work_root) if scope_all else {},
                "captured_at": _now(),
            }

    def record_check_result(
        self,
        task_id: str,
        check_id: str,
        *,
        revision: str | None = None,
        exit_code: int | None = None,
        command: str | None = None,
        output: str = "",
        stdout: str = "",
        stderr: str = "",
        skipped: bool = False,
        interrupted: bool = False,
        blocked_reason: str = "",
        covered_requirement_ids: Iterable[str] | None = None,
        source: str = "runner",
        receipt_file_hashes: Mapping[str, str] | None = None,
        model_asserted: bool = False,
        execution_snapshot: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an independently observed check result.

        A model assertion is refused outright.  The receipt command is bound
        to the exact registered check command (a substituted command is
        refused).  A passing result is bound to the check's file scope (or the
        whole revision when no files are declared) at execution time and to
        the current revision SHA; stale receipts and uncovered green tests
        never verify a requirement.
        """
        src = str(source or "").strip().casefold()
        if model_asserted or src in MODEL_SOURCES:
            raise ModelAssertionRejected(
                "model assertions cannot be recorded as independent verification evidence"
            )
        with self._tx() as state:
            task = self._require_task(state, task_id)
            check = self._require_check(task, check_id)
            rev = str(revision) if revision is not None else task["current_revision"]
            rec = self._ensure_revision(task, rev)
            now = _now()
            registered_command = str(check.get("command", "") or "")
            if command is None:
                actual_command = registered_command
            else:
                actual_command = str(command)
                if actual_command != registered_command:
                    raise InvalidStoreError(
                        f"check {check_id!r} command mismatch: receipt "
                        f"{actual_command!r} does not match registered "
                        f"protected command {registered_command!r}"
                    )
            combined_output = str(output or "")
            if stdout or stderr:
                combined_output = (
                    combined_output + "\n" + str(stdout) + "\n" + str(stderr)
                ).strip()
            check_req_ids = list(check.get("requirement_ids", []))
            if covered_requirement_ids is None:
                covered = list(check_req_ids)
            else:
                covered = [str(x) for x in _listify(covered_requirement_ids)]
            rc: int | None = None
            if exit_code is not None:
                try:
                    rc = int(exit_code)
                except (TypeError, ValueError):
                    rc = 1
            status: str
            if interrupted:
                status = "interrupted"
            elif blocked_reason:
                status = "blocked"
            elif skipped:
                status = "skipped"
            elif rc is None:
                status = "failed"
            elif rc != 0:
                status = "failed"
            elif check_req_ids and not (set(covered) & set(check_req_ids)):
                status = "passed_unmapped"
            else:
                status = "passed"
            stale_reason = ""
            stale_paths: list[str] = []
            if receipt_file_hashes is not None:
                for rel, claimed in receipt_file_hashes.items():
                    norm = _norm_rel(rel)
                    cur = self._hash_file(norm)
                    claimed_text = str(claimed or "").strip().casefold()
                    if claimed_text.startswith("sha256:"):
                        claimed_text = claimed_text[7:]
                    if not cur.get("exists") or cur.get("sha256") != claimed_text:
                        stale_paths.append(norm)
                if stale_paths and status in ("passed", "passed_unmapped"):
                    status = "stale"
                    stale_reason = "stale_file_hash"
            if execution_snapshot is not None:
                if not isinstance(execution_snapshot, Mapping):
                    raise InvalidStoreError("execution_snapshot must be a mapping")
                if (execution_snapshot.get("revision") != rev
                        or execution_snapshot.get("check_id") != check_id
                        or not isinstance(execution_snapshot.get("captured_at"), str)
                        or not execution_snapshot["captured_at"]):
                    raise InvalidStoreError("execution snapshot identity mismatch")
                try:
                    _validate_scope(execution_snapshot, check)
                except StoreCorruptError as exc:
                    raise InvalidStoreError(f"invalid execution snapshot: {exc}") from exc
                bound_files = _deep(execution_snapshot["bound_files"])
                scope_snapshot = _deep(execution_snapshot["scope_snapshot"])
                scope_all = execution_snapshot["scope_all"]
                if scope_all and (not set(rec["changed_files"]).issubset(bound_files)
                                  or (not scope_snapshot and self._scope_snapshot())):
                    raise InvalidStoreError("incomplete execution snapshot")
            else:
                explicit_files = list(check.get("files") or [])
                if explicit_files:
                    scope_paths = sorted(set(explicit_files))
                    scope_all = False
                else:
                    scope_all = True
                    scope_paths = sorted(
                        set(rec.get("changed_files", {}).keys())
                        | set(rec.get("observed_files", {}).keys())
                    )
                bound_files = {p: self._hash_file(p) for p in scope_paths}
                scope_snapshot = self._scope_snapshot() if scope_all else {}
            result = {
                "result_id": f"res-{uuid.uuid4().hex[:12]}",
                "check_id": str(check_id),
                "revision": rev,
                "command": actual_command,
                "kind": str(check.get("kind", "test")),
                "exit_code": rc,
                "output_sha256": _sha256_text(combined_output),
                "output_excerpt": combined_output[:600],
                "status": status,
                "skipped": bool(skipped),
                "blocked_reason": str(blocked_reason or ""),
                "stale_reason": stale_reason,
                "stale_paths": stale_paths,
                "covered_requirement_ids": covered,
                "source": src or "runner",
                "observed_at": now,
                "scope_all": scope_all,
                "bound_files": bound_files,
                "scope_snapshot": scope_snapshot,
                "invalidated": False,
                "invalidated_reason": "",
                "invalidated_at": "",
            }
            rec.setdefault("command_results", []).append(result)
            return _deep(result)

    def record_blocker(
        self,
        task_id: str,
        check_id: str,
        reason: str,
        *,
        revision: str | None = None,
        source: str = "runner",
    ) -> dict[str, Any]:
        return self.record_check_result(
            task_id,
            check_id,
            revision=revision,
            exit_code=None,
            blocked_reason=str(reason or "external prerequisite missing"),
            source=source,
        )

    def record_evidence(
        self,
        task_id: str,
        *,
        kind: str,
        summary: str,
        evidence_id: str | None = None,
        source: str = "runner",
        revision: str | None = None,
        artifact_path: str = "",
        artifact_sha256: str = "",
        check_id: str = "",
        passed: bool | None = None,
    ) -> dict[str, Any]:
        src = str(source or "").strip().casefold()
        if src in MODEL_SOURCES:
            raise ModelAssertionRejected(
                "model assertions cannot be recorded as independent evidence"
            )
        with self._tx() as state:
            task = self._require_task(state, task_id)
            rev = str(revision) if revision is not None else task["current_revision"]
            rec = self._ensure_revision(task, rev)
            entry = {
                "id": str(evidence_id or f"ev-{uuid.uuid4().hex[:10]}"),
                "kind": str(kind or "evidence"),
                "summary": str(summary or ""),
                "source": src or "runner",
                "revision": rev,
                "artifact_path": str(artifact_path or ""),
                "artifact_sha256": str(artifact_sha256 or ""),
                "check_id": str(check_id or ""),
                "passed": None if passed is None else bool(passed),
                "observed_at": _now(),
            }
            rec.setdefault("evidence", []).append(entry)
            return _deep(entry)

    def record_legacy_status(self, task_id: str, legacy_status: str) -> dict[str, Any]:
        """Store legacy provenance without allowing it to set Verified."""
        mapped = map_legacy_status(legacy_status)
        with self._tx() as state:
            task = self._require_task(state, task_id)
            task["legacy_status"] = {"raw": str(legacy_status), "mapped": mapped}
            return _deep(task["legacy_status"])

    # ------------------------------------------------------------- delegation
    def delegate_task(
        self,
        parent_task_id: str,
        child_task_id: str,
        *,
        objective: str = "",
        revision: str = "rev-1",
    ) -> dict[str, Any]:
        """Create a child carrying the parent's obligations and risks."""
        cid = str(child_task_id or "").strip()
        if not cid:
            raise InvalidStoreError("child task id must not be empty")
        with self._tx() as state:
            parent = self._require_task(state, parent_task_id)
            if cid in state["tasks"]:
                raise InvalidStoreError(f"task {cid!r} already exists")
            child = {
                "task_id": cid,
                "objective": str(objective or parent.get("objective", "")),
                "created_at": _now(),
                "current_revision": str(revision),
                "requirements": self._snapshot_requirements(parent),
                "checks": self._snapshot_checks(parent),
                "revisions": {},
                "risks": [
                    _deep(r)
                    for r in parent.get("risks", [])
                    if not r.get("resolved")
                ],
                "stop_reasons": [],
                "lifecycle_events": [],
                "budget_exhausted": False,
                "legacy_status": None,
                "parent_task_id": parent["task_id"],
            }
            state["tasks"][cid] = child
            self._ensure_revision(child, str(revision))
            now = _now()
            event = {
                "event": "delegation",
                "detail": f"delegated to {cid}",
                "provider": "",
                "child_task_id": cid,
                "revision": parent["current_revision"],
                "recorded_at": now,
            }
            parent.setdefault("lifecycle_events", []).append(_deep(event))
            self._ensure_revision(parent, parent["current_revision"]).setdefault(
                "lifecycle_events", []
            ).append(_deep(event))
            parent_event_child = dict(event)
            parent_event_child["child_task_id"] = parent["task_id"]
            parent_event_child["detail"] = f"delegated from {parent['task_id']}"
            child["lifecycle_events"].append(parent_event_child)
            self._ensure_revision(child, str(revision)).setdefault(
                "lifecycle_events", []
            ).append(_deep(parent_event_child))
            return _deep(child)

    def export_handoff(self, task_id: str) -> dict[str, Any]:
        """Export a revision-bound portable record preserving all obligations."""
        with self._lock():
            state = self._load_unlocked()
            task = self._require_task(state, task_id)
            rec = self._ensure_revision(task, task["current_revision"])
            if self._refresh_invalidations(rec):
                self._save_unlocked(state)
            return {
                "schema": SCHEMA,
                "schema_version": SCHEMA_VERSION,
                "kind": "completion_verdict_handoff",
                "task_id": task["task_id"],
                "revision": task["current_revision"],
                "task": _deep(task),
                "requirements": self._snapshot_requirements(task),
                "checks": self._snapshot_checks(task),
                "changed_files": sorted(rec.get("changed_files", {})) if isinstance(rec, dict) else [],
                "command_results": _deep(rec.get("command_results", [])) if isinstance(rec, dict) else [],
                "evidence": _deep(rec.get("evidence", [])) if isinstance(rec, dict) else [],
                "unresolved_risks": [
                    _deep(r) for r in task.get("risks", []) if not r.get("resolved")
                ],
                "stop_reasons": _deep(task.get("stop_reasons", [])),
                "authority_granted": False,
            }

    def import_handoff(self, handoff: Mapping[str, Any]) -> dict[str, Any]:
        """Import a handoff record into this store without losing obligations."""
        if not isinstance(handoff, Mapping):
            raise StoreCorruptError("handoff must be a mapping")
        if handoff.get("schema") != SCHEMA or handoff.get("kind") != "completion_verdict_handoff":
            raise StoreCorruptError("handoff has wrong schema/kind")
        task_in = handoff.get("task")
        if not isinstance(task_in, Mapping):
            raise StoreCorruptError("handoff has no task record")
        task = _deep(dict(task_in))
        tid = str(task.get("task_id") or handoff.get("task_id") or "")
        if not tid:
            raise StoreCorruptError("handoff has no task id")
        task["task_id"] = tid
        with self._tx() as state:
            if tid in state["tasks"]:
                raise InvalidStoreError(f"task {tid!r} already exists")
            state["tasks"][tid] = task
            _validate_state(state, self.path)
            return _deep(task)

    def snapshot_task(self, task_id: str) -> dict[str, Any]:
        with self._lock():
            state = self._load_unlocked()
            return _deep(self._require_task(state, task_id))

    def list_tasks(self) -> list[str]:
        with self._lock():
            state = self._load_unlocked()
            return sorted((state.get("tasks") or {}).keys())

    # --------------------------------------------------------------- verdicts
    def _build_verdict(
        self, task: Mapping[str, Any], rec: dict[str, Any]
    ) -> dict[str, Any]:
        rev = task["current_revision"]
        checks_defs = task.get("checks", [])
        reqs_defs = task.get("requirements", [])
        results_by_check: dict[str, dict[str, Any]] = {}
        for result in rec.get("command_results", []):
            results_by_check[str(result.get("check_id", ""))] = result

        def effective_status(result: Mapping[str, Any] | None) -> str:
            if result is None:
                return "pending"
            if result.get("invalidated"):
                return "invalidated"
            return str(result.get("status", "pending"))

        checks_report: list[dict[str, Any]] = []
        for check in checks_defs:
            cid = str(check.get("id"))
            result = results_by_check.get(cid)
            status = effective_status(result)
            covered = []
            if status == "passed" and result is not None:
                covered = list(result.get("covered_requirement_ids", []))
            entry = {
                "id": cid,
                "command": str(check.get("command", "")),
                "kind": str(check.get("kind", "test")),
                "mandatory": bool(check.get("mandatory", True)),
                "protected": bool(check.get("protected", False)),
                "requirement_ids": list(check.get("requirement_ids", [])),
                "files": list(check.get("files", [])),
                "status": status,
                "covered_requirement_ids": covered,
                "exit_code": result.get("exit_code") if result else None,
                "revision": result.get("revision") if result else None,
                "result_id": result.get("result_id") if result else "",
                "invalidated": bool(result.get("invalidated")) if result else False,
                "invalidated_reason": result.get("invalidated_reason", "") if result else "",
                "blocked_reason": result.get("blocked_reason", "") if result else "",
                "stale_reason": result.get("stale_reason", "") if result else "",
                "skipped": bool(result.get("skipped")) if result else False,
            }
            checks_report.append(entry)

        requirements_report: list[dict[str, Any]] = []
        underlying_failures: list[dict[str, Any]] = []
        for req in reqs_defs:
            rid = str(req.get("id"))
            mandatory = bool(req.get("mandatory", True))
            linked = [c for c in checks_report if rid in c["requirement_ids"]]
            linked_mandatory = [c for c in linked if c["mandatory"]]
            failed_checks = [c for c in linked_mandatory if c["status"] == "failed"]
            blocked_checks = [c for c in linked_mandatory if c["status"] == "blocked"]
            passed_checks = [
                c
                for c in linked_mandatory
                if c["status"] == "passed" and rid in c["covered_requirement_ids"]
            ]
            if req.get("unmet"):
                state = "failed"
                reason = str(req.get("failed_reason") or "requirement unmet")
                underlying_failures.append(
                    {
                        "kind": "requirement",
                        "requirement_id": rid,
                        "reason": reason,
                        "mandatory": mandatory,
                    }
                )
            elif not linked_mandatory:
                state = "pending"
                reason = "no mandatory acceptance check linked"
            elif failed_checks:
                state = "failed"
                reason = "linked acceptance check failed"
            elif blocked_checks:
                state = "blocked"
                reason = "linked acceptance check blocked"
            elif len(passed_checks) == len(linked_mandatory):
                state = "verified"
                reason = "all mandatory acceptance checks current and passing"
            elif passed_checks:
                state = "partial"
                reason = "some mandatory acceptance checks current and passing"
            else:
                state = "pending"
                reason = "mandatory acceptance checks pending/stale/invalidated/skipped"
            requirements_report.append(
                {
                    "id": rid,
                    "text": str(req.get("text", "")),
                    "mandatory": mandatory,
                    "state": state,
                    "reason": reason,
                    "linked_checks": [c["id"] for c in linked],
                }
            )

        # Failed checks are always underlying failures, even if the check is
        # linked to a requirement (preserve the concrete command/exit detail).
        for check in checks_report:
            if check["mandatory"] and check["status"] == "failed":
                underlying_failures.append(
                    {
                        "kind": "check",
                        "check_id": check["id"],
                        "command": check["command"],
                        "exit_code": check["exit_code"],
                        "reason": "failed check",
                        "mandatory": True,
                    }
                )

        stop_reasons: list[dict[str, Any]] = _deep(task.get("stop_reasons", []))
        for check in checks_report:
            if check["mandatory"] and check["status"] == "blocked":
                stop_reasons.append(
                    {
                        "code": "blocked",
                        "detail": check["blocked_reason"] or "external prerequisite missing",
                        "check_id": check["id"],
                        "revision": rev,
                    }
                )
        for event in task.get("lifecycle_events", []):
            if event.get("event") == "interruption":
                stop_reasons.append(
                    {
                        "code": "interruption",
                        "detail": event.get("detail", ""),
                        "revision": event.get("revision", rev),
                    }
                )
        # Deduplicate stop reasons while preserving order.
        deduped_stops: list[dict[str, Any]] = []
        seen_stops: set[str] = set()
        for stop in stop_reasons:
            key = json.dumps(stop, sort_keys=True, ensure_ascii=False)
            if key not in seen_stops:
                seen_stops.add(key)
                deduped_stops.append(stop)
        stop_reasons = deduped_stops

        stale_receipts: list[dict[str, Any]] = []
        for rrev, rrec in (task.get("revisions") or {}).items():
            if rrev == rev or not isinstance(rrec, Mapping):
                continue
            for result in rrec.get("command_results", []):
                stale_receipts.append(
                    {
                        "result_id": result.get("result_id", ""),
                        "check_id": result.get("check_id", ""),
                        "revision": rrev,
                        "status": result.get("status", ""),
                        "reason": "wrong_revision",
                    }
                )
        for check in checks_report:
            if check["status"] == "stale":
                stale_receipts.append(
                    {
                        "check_id": check["id"],
                        "revision": rev,
                        "status": "stale",
                        "reason": check.get("stale_reason") or "stale_receipt",
                    }
                )

        mandatory_reqs = [r for r in requirements_report if r["mandatory"]]
        mandatory_checks = [c for c in checks_report if c["mandatory"]]
        failed_reqs = [r for r in mandatory_reqs if r["state"] == "failed"]
        failed_checks = [c for c in mandatory_checks if c["status"] == "failed"]
        blocked_reqs = [r for r in mandatory_reqs if r["state"] == "blocked"]
        blocked_checks = [c for c in mandatory_checks if c["status"] == "blocked"]
        all_reqs_verified = bool(mandatory_reqs) and all(
            r["state"] == "verified" for r in mandatory_reqs
        )
        all_checks_passed = all(c["status"] == "passed" for c in mandatory_checks)
        budget_exhausted = bool(task.get("budget_exhausted")) or any(
            str(s.get("code", "")) == "budget_exhausted" for s in stop_reasons
        )
        reasons: list[str] = []
        if failed_reqs or failed_checks:
            state = FAILED
            if failed_checks:
                reasons.append(
                    "failed mandatory check(s): "
                    + ", ".join(c["id"] for c in failed_checks)
                )
            if failed_reqs:
                reasons.append(
                    "unmet/failed requirement(s): "
                    + ", ".join(r["id"] for r in failed_reqs)
                )
        elif blocked_reqs or blocked_checks:
            state = BLOCKED
            reasons.append(
                "external prerequisite missing for: "
                + ", ".join(
                    sorted({r["id"] for r in blocked_reqs} | {c["id"] for c in blocked_checks})
                )
            )
        elif all_reqs_verified and all_checks_passed:
            state = VERIFIED
            reasons.append("all mandatory evidence current and passing")
        elif budget_exhausted:
            state = BUDGET_EXHAUSTED
            reasons.append("budget exhausted before mandatory verification completed")
        else:
            any_proof = any(
                r["state"] in ("verified", "partial") for r in mandatory_reqs
            ) or any(c["status"] == "passed" for c in mandatory_checks)
            if any_proof:
                state = PARTIALLY_VERIFIED
                reasons.append("partial mandatory proof on the current revision")
            else:
                state = IMPLEMENTED
                reasons.append("verification pending on the current revision")
        if budget_exhausted and state != BUDGET_EXHAUSTED:
            reasons.append("stop reason preserved: budget_exhausted")
        if (blocked_reqs or blocked_checks) and state != BLOCKED:
            reasons.append("stop reason preserved: blocked")
        if stop_reasons:
            reasons.append(
                "stop reason(s): " + ", ".join(str(s.get("code", "")) for s in stop_reasons)
            )

        observed_files: dict[str, Any] = {}
        tracked = set(rec.get("changed_files", {}).keys())
        tracked |= set(rec.get("observed_files", {}).keys())
        for check in checks_report:
            tracked |= set(check.get("files", []))
        for result in rec.get("command_results", []):
            tracked |= set((result.get("bound_files") or {}).keys())
        for rel in sorted(tracked):
            observed_files[rel] = self._hash_file(rel)

        exit_code = EXIT_CODES[state]
        verified = state == VERIFIED
        payload: dict[str, Any] = {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "task_id": task["task_id"],
            "objective": task.get("objective", ""),
            "revision": rev,
            "state": state,
            "exit_code": exit_code,
            "verified": verified,
            "completed_success": verified,
            "requirements": requirements_report,
            "checks": checks_report,
            "protected_checks": [c for c in checks_report if c["protected"]],
            "changed_files": sorted(rec.get("changed_files", {}).keys()),
            "observed_files": observed_files,
            "command_results": _deep(rec.get("command_results", [])),
            "evidence": _deep(rec.get("evidence", [])),
            "unresolved_risks": [
                _deep(r) for r in task.get("risks", []) if not r.get("resolved")
            ],
            "risks": _deep(task.get("risks", [])),
            "stale_receipts": stale_receipts,
            "underlying_failures": underlying_failures,
            "stop_reasons": stop_reasons,
            "lifecycle_events": _deep(task.get("lifecycle_events", [])),
            "budget_exhausted": budget_exhausted,
            "legacy_status": _deep(task.get("legacy_status")),
            "reasons": reasons,
        }
        if "summary" not in payload:
            payload["summary"] = f"{state} @ {rev}"
        return payload

    def evaluate(self, task_id: str) -> dict[str, Any]:
        """Evaluate the current revision, auto-invalidating changed files."""
        with self._lock():
            state = self._load_unlocked()
            task = self._require_task(state, task_id)
            rec = self._ensure_revision(task, task["current_revision"])
            dirty = self._refresh_invalidations(rec)
            payload = self._build_verdict(task, rec)
            if dirty:
                self._save_unlocked(state)
            return payload

    def verdict_json(self, task_id: str, *, indent: int | None = 2) -> str:
        return to_json(self.evaluate(task_id), indent=indent)

    def campaign_report(self, task_ids: Iterable[str] | None = None, *,
                        approved_commands: Mapping[str, str] | None = None,
                        budget_reason: str = "") -> dict[str, Any]:
        """Build a consistent campaign report across tasks with six-state aggregation."""
        with self._lock():
            state = self._load_unlocked()
            tasks = state.get("tasks") or {}
            if task_ids is None:
                ids = sorted(tasks.keys())
            else:
                ids = [str(t) for t in task_ids]
            dirty = False
            verdicts: dict[str, dict[str, Any]] = {}
            for tid in ids:
                task = self._require_task(state, tid)
                if approved_commands is not None:
                    if tid not in approved_commands:
                        raise InvalidStoreError("work package missing from approved plan")
                    validate_campaign_check(task, approved_commands[tid])
                rec = self._ensure_revision(task, task["current_revision"])
                if self._refresh_invalidations(rec):
                    dirty = True
                verdicts[tid] = self._build_verdict(task, rec)
            if dirty:
                self._save_unlocked(state)
            states = [v["state"] for v in verdicts.values()]
            if any(s == FAILED for s in states):
                campaign_state = FAILED
            elif any(s == BLOCKED for s in states):
                campaign_state = BLOCKED
            elif budget_reason or any(s == BUDGET_EXHAUSTED for s in states):
                campaign_state = BUDGET_EXHAUSTED
            elif ids and all(s == VERIFIED for s in states):
                campaign_state = VERIFIED
            elif any(s in (VERIFIED, PARTIALLY_VERIFIED) for s in states):
                campaign_state = PARTIALLY_VERIFIED
            else:
                campaign_state = IMPLEMENTED
            counts = {s: 0 for s in STATES}
            for s in states:
                counts[s] = counts.get(s, 0) + 1
            underlying_failures: list[dict[str, Any]] = []
            stop_reasons: list[dict[str, Any]] = []
            for tid in ids:
                v = verdicts[tid]
                for item in v.get("underlying_failures", []):
                    underlying_failures.append({"task_id": tid, **item})
                for item in v.get("stop_reasons", []):
                    stop_reasons.append({"task_id": tid, **item})
            if budget_reason and not any(s["code"] == "budget_exhausted" for s in stop_reasons):
                stop_reasons.append({"code": "budget_exhausted", "detail": budget_reason})
            verified = campaign_state == VERIFIED
            report: dict[str, Any] = {
                "schema": SCHEMA,
                "schema_version": SCHEMA_VERSION,
                "kind": "campaign_report",
                "tasks": ids,
                "verdicts": verdicts,
                "state": campaign_state,
                "exit_code": EXIT_CODES[campaign_state],
                "verified": verified,
                "completed_success": verified,
                "state_counts": counts,
                "underlying_failures": underlying_failures,
                "stop_reasons": stop_reasons,
                "summary": f"{campaign_state} ({len(ids)} task(s))",
            }
            return report

    def campaign_json(self, task_ids: Iterable[str] | None = None, *, indent: int | None = 2) -> str:
        return to_json(self.campaign_report(task_ids), indent=indent)

    def exit_code(self, task_id: str) -> int:
        return int(self.evaluate(task_id)["exit_code"])


__all__ = [
    "SCHEMA",
    "SCHEMA_VERSION",
    "VERIFIED",
    "PARTIALLY_VERIFIED",
    "IMPLEMENTED",
    "BLOCKED",
    "BUDGET_EXHAUSTED",
    "FAILED",
    "STATES",
    "EXIT_CODES",
    "CLIENTS",
    "MODEL_SOURCES",
    "LIFECYCLE_EVENTS",
    "LEGACY_STATUS_MAP",
    "LEGACY_CHECK_STATUS_MAP",
    "CompletionVerdictStore",
    "CompletionVerdictError",
    "StoreCorruptError",
    "UnsafeStorePathError",
    "ModelAssertionRejected",
    "UnknownTaskError",
    "UnknownCheckError",
    "UnknownRequirementError",
    "DuplicateRequirementError",
    "DuplicateCheckError",
    "InvalidStoreError",
    "map_legacy_status",
    "map_legacy_check_status",
    "exit_code_for",
    "to_json",
    "client_view",
]
