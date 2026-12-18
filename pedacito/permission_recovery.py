"""Durable parked-permission recovery for the loopback daemon (SH-2 F4).

When a daemon session parks on a permission prompt, the pending request and
the minimal identity needed to rebuild its session are written atomically to
the daemon state directory *before* any notification or relay alert is sent.
An ordinary shutdown/cancel still resolves and removes that record; a daemon
restart (or crash) leaves it in place so the next daemon process can recover
the same session id, request id and absolute deadline without replaying the
parked operation or emitting a second alert.

The on-disk document is deliberately data-only JSON:

    {
      "version": 1,
      "sessions": {
        "<session_id>": {
          "session": { ...minimal identity... },
          "pending": {
            "<request_id>": {
              "request": { ...PermissionRequest.to_dict()... },
              "deadline": 1700000000.0,
              "saved_at": 1700000000.0,
              "pid": 1234
            }
          }
        }
      },
      "decisions": {
        "<session_id>:<request_id>": {
          "decision": "allow_once",
          "reason": "user",
          "resolved_at": 1700000001.0,
          "pid": 1234
        }
      }
    }

Every mutation is a single atomic replace through `fileio.write_bytes`, so a
crash mid-write can never leave a half-written permission record that a later
daemon would trust.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from . import fileio

__all__ = [
    "PERMISSION_RECOVERY_VERSION",
    "PERMISSION_RECOVERY_FILENAME",
    "PermissionRecoveryStore",
    "pending_path",
]

PERMISSION_RECOVERY_VERSION = 1
PERMISSION_RECOVERY_FILENAME = "pending_permissions.json"
_MAX_DECISION_TOMBSTONES = 512

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def pending_path(state_dir: Path | str) -> Path:
    """The durable parked-permission file inside a daemon state directory."""
    return Path(state_dir).expanduser() / PERMISSION_RECOVERY_FILENAME


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.expanduser().resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _json_copy(value: Any) -> Any:
    """Data-only copy safe to persist (tuples become lists, never objects)."""
    return json.loads(json.dumps(value, default=str))


def _decision_key(session_id: str, request_id: str) -> str:
    return f"{session_id}:{request_id}"


class PermissionRecoveryStore:
    """Read-modify-write durable store for pending daemon permissions."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir).expanduser()
        self.path = pending_path(self.state_dir)
        self._lock = _lock_for(self.path)

    # ------------------------------------------------------------------ #
    # raw document helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _empty_doc() -> dict[str, Any]:
        return {
            "version": PERMISSION_RECOVERY_VERSION,
            "sessions": {},
            "decisions": {},
        }

    def _read_doc(self) -> dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:
            return self._empty_doc()
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            return self._empty_doc()
        if not isinstance(data, dict):
            return self._empty_doc()
        sessions = data.get("sessions")
        decisions = data.get("decisions")
        return {
            "version": PERMISSION_RECOVERY_VERSION,
            "sessions": dict(sessions) if isinstance(sessions, dict) else {},
            "decisions": dict(decisions) if isinstance(decisions, dict) else {},
        }

    def _write_doc(self, doc: dict[str, Any]) -> None:
        doc["version"] = PERMISSION_RECOVERY_VERSION
        doc["updated_at"] = time.time()
        payload = json.dumps(
            doc, indent=1, sort_keys=True, ensure_ascii=False).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic temp-file + replace: a crash never leaves a partial record.
        fileio.write_bytes(self.path, payload, mode=0o600)

    def _update(self, updater):
        with self._lock:
            doc = self._read_doc()
            result = updater(doc)
            self._write_doc(doc)
            return result

    @staticmethod
    def _record_decision(doc: dict[str, Any], session_id: str,
                         request_id: str, decision: str, reason: str) -> None:
        decisions = doc.setdefault("decisions", {})
        if not isinstance(decisions, dict):
            decisions = {}
            doc["decisions"] = decisions
        key = _decision_key(session_id, request_id)
        if key in decisions:
            return
        decisions[key] = {
            "session_id": str(session_id),
            "request_id": str(request_id),
            "decision": str(decision or ""),
            "reason": str(reason or ""),
            "resolved_at": time.time(),
            "pid": os.getpid(),
        }
        if len(decisions) > _MAX_DECISION_TOMBSTONES:
            ordered = sorted(
                decisions.items(),
                key=lambda item: float(
                    (item[1] or {}).get("resolved_at") or 0.0)
                if isinstance(item[1], dict) else 0.0)
            for old_key, _value in ordered[
                    : len(decisions) - _MAX_DECISION_TOMBSTONES]:
                decisions.pop(old_key, None)

    # ------------------------------------------------------------------ #
    # public API
    # ------------------------------------------------------------------ #
    def save_pending(self, session: dict[str, Any], request: dict[str, Any],
                     *, deadline: float | None = None) -> float:
        """Atomically persist one pending request + minimal session identity.

        Called synchronously by the broker before it emits the
        ``permission_request`` event, so no notification can outrun the
        durable record.
        """
        session_doc = _json_copy(session or {})
        request_doc = _json_copy(request or {})
        session_id = str(
            session_doc.get("session_id") or request_doc.get("session_id")
            or "")
        request_id = str(
            request_doc.get("request_id") or request_doc.get("id") or "")
        if not session_id or not request_id:
            raise ValueError(
                "pending permission requires session_id and request_id")
        try:
            deadline_value = float(
                deadline if deadline is not None
                else request_doc.get("deadline")
                or request_doc.get("expires_at")
                or request_doc.get("created_at")
                or time.time())
        except (TypeError, ValueError):
            deadline_value = time.time()
        request_doc["session_id"] = session_id
        request_doc["request_id"] = request_id
        request_doc["id"] = request_id
        request_doc["deadline"] = deadline_value
        request_doc["expires_at"] = deadline_value
        session_doc["session_id"] = session_id
        now = time.time()
        record = {
            "request": request_doc,
            "deadline": deadline_value,
            "created_at": float(request_doc.get("created_at") or now),
            "saved_at": now,
            "pid": os.getpid(),
        }

        def _apply(doc: dict[str, Any]) -> None:
            sessions = doc.setdefault("sessions", {})
            entry = sessions.get(session_id)
            if not isinstance(entry, dict):
                entry = {"session": {}, "pending": {}}
            entry["session"] = session_doc
            pending = entry.get("pending")
            if not isinstance(pending, dict):
                pending = {}
            pending[request_id] = record
            entry["pending"] = pending
            sessions[session_id] = entry
            # A fresh pending request supersedes any old tombstone for the
            # same id (request ids are unique per session in practice).
            doc.get("decisions", {}).pop(
                _decision_key(session_id, request_id), None)

        self._update(_apply)
        return deadline_value

    def update_session(self, session_id: str,
                       session: dict[str, Any]) -> None:
        """Refresh the stored minimal identity for a session with pending rows."""
        sid = str(session_id or "")
        if not sid:
            return
        session_doc = _json_copy(session or {})
        session_doc["session_id"] = sid

        def _apply(doc: dict[str, Any]) -> None:
            sessions = doc.setdefault("sessions", {})
            entry = sessions.get(sid)
            if isinstance(entry, dict) and entry.get("pending"):
                entry["session"] = session_doc
                sessions[sid] = entry

        self._update(_apply)

    def resolve_pending(self, session_id: str, request_id: str,
                        decision: str = "", reason: str = "",
                        ) -> bool:
        """Remove one pending record and write a terminal decision tombstone.

        Returns True only for the call that actually removed a live pending
        record; a duplicate/stale call changes nothing and returns False.
        """
        sid = str(session_id or "")
        rid = str(request_id or "")
        if not sid or not rid:
            return False

        def _apply(doc: dict[str, Any]) -> bool:
            sessions = doc.setdefault("sessions", {})
            entry = sessions.get(sid)
            removed = False
            if isinstance(entry, dict):
                pending = entry.get("pending")
                if isinstance(pending, dict) and rid in pending:
                    pending.pop(rid, None)
                    removed = True
                if isinstance(pending, dict) and not pending:
                    sessions.pop(sid, None)
                else:
                    sessions[sid] = entry
            if removed:
                self._record_decision(
                    doc, sid, rid, decision or "deny",
                    reason or "resolved")
            return removed

        return bool(self._update(_apply))

    def decide_pending(self, session_id: str, request_id: str,
                       decision: str, *, reason: str = "user",
                       now: float | None = None) -> tuple[bool, str]:
        """Atomically validate and resolve a pending request.

        Rejects an unknown/duplicate decision (no pending row or a recorded
        tombstone) and a stale request whose original deadline has passed.
        """
        sid = str(session_id or "")
        rid = str(request_id or "")
        current = time.time() if now is None else float(now)

        def _apply(doc: dict[str, Any]) -> tuple[bool, str]:
            sessions = doc.setdefault("sessions", {})
            entry = sessions.get(sid)
            pending = entry.get("pending") if isinstance(entry, dict) else None
            record = pending.get(rid) if isinstance(pending, dict) else None
            if not isinstance(record, dict):
                if _decision_key(sid, rid) in doc.get("decisions", {}):
                    return False, "This permission request was already decided."
                return False, "This permission request is no longer pending."
            try:
                deadline = float(
                    record.get("deadline")
                    or (record.get("request") or {}).get("deadline")
                    or 0.0)
            except (TypeError, ValueError):
                deadline = 0.0
            if deadline > 0.0 and current >= deadline:
                pending.pop(rid, None)
                if not pending:
                    sessions.pop(sid, None)
                else:
                    entry["pending"] = pending
                    sessions[sid] = entry
                self._record_decision(doc, sid, rid, "deny", "timeout")
                return False, "This permission request has expired."
            pending.pop(rid, None)
            if not pending:
                sessions.pop(sid, None)
            else:
                entry["pending"] = pending
                sessions[sid] = entry
            self._record_decision(
                doc, sid, rid, decision or "deny", reason or "user")
            return True, ""

        return self._update(_apply)

    def clear_session(self, session_id: str, *, decision: str = "deny",
                      reason: str = "closed") -> int:
        """Resolve every pending request for a session (ordinary cancellation)."""
        sid = str(session_id or "")
        if not sid:
            return 0

        def _apply(doc: dict[str, Any]) -> int:
            sessions = doc.setdefault("sessions", {})
            entry = sessions.pop(sid, None)
            if not isinstance(entry, dict):
                return 0
            pending = entry.get("pending")
            count = 0
            if isinstance(pending, dict):
                for rid in list(pending):
                    self._record_decision(
                        doc, sid, str(rid), decision, reason)
                    count += 1
            return count

        return int(self._update(_apply))

    def load_pending(self, *, now: float | None = None,
                     include_expired: bool = True) -> list[dict[str, Any]]:
        """Return persisted session identities with their pending requests.

        Each item has ``session`` (identity dict) and ``pending`` (list of
        ``{"request": dict, "deadline": float, "expired": bool}``). Malformed
        entries are ignored rather than trusted.
        """
        current = time.time() if now is None else float(now)
        with self._lock:
            doc = self._read_doc()
        out: list[dict[str, Any]] = []
        sessions = doc.get("sessions")
        if not isinstance(sessions, dict):
            return out
        decisions = doc.get("decisions")
        if not isinstance(decisions, dict):
            decisions = {}
        for key, entry in sessions.items():
            if not isinstance(entry, dict):
                continue
            session = entry.get("session")
            if not isinstance(session, dict):
                continue
            sid = str(session.get("session_id") or key or "")
            if not sid:
                continue
            pending = entry.get("pending")
            if not isinstance(pending, dict):
                continue
            items: list[dict[str, Any]] = []
            for rid, record in pending.items():
                if not isinstance(record, dict):
                    continue
                req = record.get("request")
                if not isinstance(req, dict):
                    continue
                req_sid = str(req.get("session_id") or sid)
                req_rid = str(req.get("request_id") or req.get("id") or rid)
                if req_sid != sid or req_rid != str(rid):
                    continue
                # A terminal decision tombstone always wins: an inconsistent
                # crash-window record can never resurrect a decided request.
                if _decision_key(sid, req_rid) in decisions:
                    continue
                try:
                    deadline = float(
                        record.get("deadline")
                        or req.get("deadline") or req.get("expires_at")
                        or 0.0)
                except (TypeError, ValueError):
                    deadline = 0.0
                expired = bool(deadline > 0.0 and current >= deadline)
                if expired and not include_expired:
                    continue
                items.append({
                    "request": dict(req),
                    "deadline": deadline,
                    "expired": expired,
                })
            if not items:
                continue
            items.sort(key=lambda item: (
                float((item.get("request") or {}).get("created_at") or 0.0),
                str((item.get("request") or {}).get("request_id") or "")))
            session_copy = dict(session)
            session_copy["session_id"] = sid
            out.append({"session": session_copy, "pending": items})
        out.sort(key=lambda record: (
            float((record.get("session") or {}).get("created_at") or 0.0),
            str((record.get("session") or {}).get("session_id") or "")))
        return out

    def load_document(self) -> dict[str, Any]:
        """Read-only snapshot of the persisted document (tests/diagnostics)."""
        with self._lock:
            return self._read_doc()
