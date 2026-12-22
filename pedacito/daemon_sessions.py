"""Durable daemon-session registry across stop/restart (R15 F1).

The daemon owns live :class:`WorkspaceSession` objects in memory.  A normal
stop/restart must not lose those session identities or their accumulated
metadata, so every lifecycle change writes a small data-only snapshot to the
daemon state directory before returning.  The snapshot never carries live
authorization: permission grants, review writers and worker callbacks are
runtime-only and are re-established (or revalidated) by recovery.

The on-disk document is deliberately data-only JSON:

    {
      "version": 1,
      "sessions": {
        "<session_id>": { ...session snapshot... }
      }
    }

Every mutation is a single atomic replace through ``fileio.write_bytes`` with
0o600 permissions, so a crash mid-write can never leave a half-written record
that a later daemon would trust.  Explicit session deletion removes the entry;
session cancellation leaves the record for history but recovery never
resurrects a terminal ``cancelled``/``closed`` session as live state.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from . import fileio

__all__ = [
    "DAEMON_SESSIONS_VERSION",
    "DAEMON_SESSIONS_FILENAME",
    "DaemonSessionStore",
    "sessions_path",
]

DAEMON_SESSIONS_VERSION = 1
DAEMON_SESSIONS_FILENAME = "daemon_sessions.json"

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def sessions_path(state_dir: Path | str) -> Path:
    """The durable daemon-session file inside a daemon state directory."""
    return Path(state_dir).expanduser() / DAEMON_SESSIONS_FILENAME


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


class DaemonSessionStore:
    """Read-modify-write durable store for daemon session snapshots."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir).expanduser()
        self.path = sessions_path(self.state_dir)
        self._lock = _lock_for(self.path)

    @staticmethod
    def _empty_doc() -> dict[str, Any]:
        return {"version": DAEMON_SESSIONS_VERSION, "sessions": {}}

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
        return {
            "version": DAEMON_SESSIONS_VERSION,
            "sessions": dict(sessions) if isinstance(sessions, dict) else {},
        }

    def _write_doc(self, doc: dict[str, Any]) -> None:
        doc["version"] = DAEMON_SESSIONS_VERSION
        doc["updated_at"] = time.time()
        payload = json.dumps(
            doc, indent=1, sort_keys=True, ensure_ascii=False).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(self.path, payload, mode=0o600)

    def _update(self, updater):
        with self._lock:
            doc = self._read_doc()
            result = updater(doc)
            self._write_doc(doc)
            return result

    def save_session(self, session: dict[str, Any]) -> str:
        """Atomically upsert one session snapshot; returns its session id."""
        session_doc = _json_copy(session or {})
        session_id = str(session_doc.get("session_id") or "")
        if not session_id:
            raise ValueError("durable session requires a session_id")
        session_doc["session_id"] = session_id

        def _apply(doc: dict[str, Any]) -> None:
            sessions = doc.setdefault("sessions", {})
            sessions[session_id] = session_doc

        self._update(_apply)
        return session_id

    def update_session(self, session_id: str, **patch: Any) -> bool:
        """Merge ``patch`` into an existing session snapshot."""
        sid = str(session_id or "")
        if not sid:
            return False

        def _apply(doc: dict[str, Any]) -> bool:
            sessions = doc.setdefault("sessions", {})
            entry = sessions.get(sid)
            if not isinstance(entry, dict):
                return False
            entry = dict(entry)
            entry.update(_json_copy(patch or {}))
            entry["session_id"] = sid
            sessions[sid] = entry
            return True

        return bool(self._update(_apply))

    def remove_session(self, session_id: str) -> bool:
        """Remove one session snapshot (explicit delete/close)."""
        sid = str(session_id or "")
        if not sid:
            return False

        def _apply(doc: dict[str, Any]) -> bool:
            sessions = doc.setdefault("sessions", {})
            return sessions.pop(sid, None) is not None

        return bool(self._update(_apply))

    def load_sessions(self) -> list[dict[str, Any]]:
        """Return valid session snapshots, oldest first.

        Malformed entries and entries whose identity does not match their key
        are ignored rather than trusted.
        """
        with self._lock:
            doc = self._read_doc()
        out: list[dict[str, Any]] = []
        sessions = doc.get("sessions")
        if not isinstance(sessions, dict):
            return out
        for key, entry in sessions.items():
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("session_id") or "")
            if not sid or sid != str(key):
                continue
            out.append(dict(entry))
        out.sort(key=lambda rec: (
            float(rec.get("created_at") or 0.0),
            str(rec.get("session_id") or "")))
        return out

    def load_document(self) -> dict[str, Any]:
        """Read-only snapshot of the persisted document (diagnostics/tests)."""
        with self._lock:
            return self._read_doc()
