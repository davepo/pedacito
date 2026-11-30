"""Daemon cross-session blackboard (WP-5104).

A thread-safe, in-memory message board and advisory file-lock table shared by
every session the loopback daemon owns. Parallel agents publish scoped
findings, handoff notes and status updates, and coordinate edits to the same
files through advisory locks that other sessions can see (and refuse to
trample).

    from pedacito.blackboard import BlackboardStore

    store = BlackboardStore(max_messages_per_scope=200)
    msg = store.publish("global", "finding", "ses_a", {"path": "app.py"})
    store.query("global", topic="finding")
    ok, lock = store.acquire_lock("global", "app.py", "ses_a")

Every payload is redacted with `safety.redact` and
`security.redact_secrets_in_text` before it is stored, every message carries a
TTL and is pruned lazily on read/write, and each scope holds at most
`max_messages_per_scope` messages (a bounded ring buffer). The store is guarded
by a single `threading.RLock`, so it is safe to share one instance across every
daemon session and the HTTP handler threads.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from . import safety, security

__all__ = [
    "BlackboardMessage",
    "BlackboardStore",
    "FileLockAdvisory",
    "DEFAULT_MESSAGE_TTL_S",
    "DEFAULT_LOCK_TTL_S",
]

DEFAULT_MESSAGE_TTL_S = 3600.0
DEFAULT_LOCK_TTL_S = 600.0


def _redact(value: Any) -> Any:
    """Deep redact a payload: strings pass through both redaction layers, and
    dict/list containers are walked so no nested secret survives storage."""
    if isinstance(value, str):
        return security.redact_secrets_in_text(safety.redact(value))
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            out[_redact(str(key))] = _redact(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


@dataclass(frozen=True)
class BlackboardMessage:
    """One redacted, TTL-bounded message on the cross-session blackboard."""

    msg_id: str
    scope: str                          # project_root POSIX path, or "global"
    topic: str                          # "finding" | "handoff" | "lock_advisory" | "status" | slug
    sender_session_id: str
    payload: dict[str, Any]             # redacted before storage
    created_at: float
    expires_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "msg_id": self.msg_id,
            "scope": self.scope,
            "topic": self.topic,
            "sender_session_id": self.sender_session_id,
            "payload": dict(self.payload or {}),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class FileLockAdvisory:
    """An advisory (never enforced) lock one session holds on a relative path."""

    scope: str
    rel_path: str
    holder_session_id: str
    reason: str
    acquired_at: float
    expires_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "rel_path": self.rel_path,
            "holder_session_id": self.holder_session_id,
            "reason": self.reason,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
        }


class BlackboardStore:
    """Thread-safe, TTL-pruned, bounded, secret-redacting cross-session board."""

    def __init__(self, *, max_messages_per_scope: int = 200) -> None:
        self._max_messages_per_scope = max(1, int(max_messages_per_scope))
        self._lock = threading.RLock()
        self._messages: dict[str, list[BlackboardMessage]] = {}
        self._locks: dict[tuple[str, str], FileLockAdvisory] = {}
        self._last_ts: float = 0.0

    # ------------------------------------------------------------------ #
    # messages
    # ------------------------------------------------------------------ #
    def _prune(self, scope: str, now: float) -> None:
        bucket = self._messages.get(scope)
        if not bucket:
            return
        kept = [m for m in bucket if m.expires_at > now]
        if len(kept) != len(bucket):
            if kept:
                self._messages[scope] = kept
            else:
                self._messages.pop(scope, None)

    def publish(
        self,
        scope: str,
        topic: str,
        sender_session_id: str,
        payload: dict[str, Any],
        *,
        ttl_s: float = DEFAULT_MESSAGE_TTL_S,
    ) -> BlackboardMessage:
        scope = str(scope or "global")
        ttl = float(ttl_s if ttl_s is not None else DEFAULT_MESSAGE_TTL_S)
        redacted_payload = _redact(payload if isinstance(payload, dict) else {})
        with self._lock:
            now = time.time()
            if now <= self._last_ts:
                now = self._last_ts + 1e-6
            self._last_ts = now
            msg = BlackboardMessage(
                msg_id=f"bb_{uuid.uuid4().hex[:12]}",
                scope=scope,
                topic=str(topic or "status")[:80],
                sender_session_id=str(sender_session_id or ""),
                payload=redacted_payload,
                created_at=now,
                expires_at=now + max(0.0, ttl),
            )
            self._prune(scope, now)
            bucket = self._messages.setdefault(scope, [])
            bucket.append(msg)
            if len(bucket) > self._max_messages_per_scope:
                del bucket[: len(bucket) - self._max_messages_per_scope]
        return msg

    def query(
        self,
        scope: str,
        *,
        topic: str = "",
        since: float = 0.0,
        limit: int = 50,
    ) -> list[BlackboardMessage]:
        scope = str(scope or "global")
        now = time.time()
        with self._lock:
            self._prune(scope, now)
            bucket = list(self._messages.get(scope, ()))
        if topic:
            bucket = [m for m in bucket if m.topic == str(topic)]
        try:
            since_f = float(since or 0.0)
        except (TypeError, ValueError):
            since_f = 0.0
        if since_f:
            bucket = [m for m in bucket if m.created_at >= since_f]
        bucket.sort(key=lambda m: m.created_at)
        limit_n = max(1, min(int(limit or 50), self._max_messages_per_scope))
        return bucket[-limit_n:]

    # ------------------------------------------------------------------ #
    # advisory file locks
    # ------------------------------------------------------------------ #
    def _prune_locks(self, now: float) -> None:
        stale = [k for k, a in self._locks.items() if a.expires_at <= now]
        for key in stale:
            self._locks.pop(key, None)

    def acquire_lock(
        self,
        scope: str,
        rel_path: str,
        session_id: str,
        *,
        reason: str = "",
        ttl_s: float = DEFAULT_LOCK_TTL_S,
    ) -> tuple[bool, FileLockAdvisory]:
        scope = str(scope or "global")
        rel_path = str(rel_path or "")
        session_id = str(session_id or "")
        now = time.time()
        with self._lock:
            self._prune_locks(now)
            key = (scope, rel_path)
            existing = self._locks.get(key)
            if (existing is not None and existing.expires_at > now
                    and existing.holder_session_id != session_id):
                return False, existing
            ttl = float(ttl_s if ttl_s is not None else DEFAULT_LOCK_TTL_S)
            advisory = FileLockAdvisory(
                scope=scope,
                rel_path=rel_path,
                holder_session_id=session_id,
                reason=str(reason or "")[:200],
                acquired_at=now,
                expires_at=now + max(0.0, ttl),
            )
            self._locks[key] = advisory
            return True, advisory

    def release_lock(self, scope: str, rel_path: str, session_id: str) -> bool:
        key = (str(scope or "global"), str(rel_path or ""))
        with self._lock:
            advisory = self._locks.get(key)
            if advisory is None or advisory.holder_session_id != str(session_id):
                return False
            self._locks.pop(key, None)
            return True

    def list_locks(self, scope: str) -> list[FileLockAdvisory]:
        scope = str(scope or "global")
        now = time.time()
        with self._lock:
            self._prune_locks(now)
            out = [a for a in self._locks.values() if a.scope == scope]
        out.sort(key=lambda a: a.acquired_at)
        return out

    def release_all_for_session(self, session_id: str) -> int:
        """Release every advisory lock held by `session_id`; returns the count."""
        session_id = str(session_id or "")
        with self._lock:
            keys = [
                k for k, a in self._locks.items()
                if a.holder_session_id == session_id
            ]
            for key in keys:
                self._locks.pop(key, None)
            return len(keys)
