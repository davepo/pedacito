"""Value types shared by the synchronous and asynchronous Pedacito SDKs.

The dataclasses mirror the wire objects in :mod:`pedacito.rpc` exactly: an
:class:`RpcEvent` is one stdout frame, :class:`AskResult` is the compact
``kind: "result"`` summary, and :class:`PermissionRequest` is one
``permission_request`` event. They are frozen so a callback cannot mutate
history a later frame depends on.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "AskResult",
    "CutoverError",
    "PedacitoError",
    "PermissionRequest",
    "ProtocolMismatchError",
    "RpcClosedError",
    "RpcEvent",
    "RpcError",
    "RpcTimeoutError",
    "UsageReport",
]


class PedacitoError(RuntimeError):
    """Base class for SDK failures."""


class RpcError(PedacitoError):
    """The server answered a request with ``ok: false``."""

    def __init__(self, message: str, frame: dict[str, Any] | None = None):
        super().__init__(message)
        self.frame = frame or {}


class CutoverError(PedacitoError):
    """A structured WP-9621 ``wp9621.error.v1`` failure.

    Carries the typed core error (``code``, ``message``, ``reasons``,
    ``details``) plus an optional resumable ``pause`` record, so machine
    callers can branch on stale revisions, authorization refusals, pauses and
    validation failures without parsing strings.
    """

    def __init__(self, message: str, *, code: str = "",
                 reasons: tuple[str, ...] | list[str] = (),
                 details: dict[str, Any] | None = None,
                 pause: dict[str, Any] | None = None,
                 frame: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = str(code or "")
        self.message = str(message or "")
        self.reasons = tuple(str(r) for r in (reasons or ()))
        self.details = dict(details or {})
        self.pause = dict(pause or {}) if isinstance(pause, dict) else None
        self.frame = dict(frame or {})

    @property
    def paused(self) -> bool:
        return bool(self.pause) and bool(self.pause.get("resumable", True))

    @property
    def stale(self) -> bool:
        return self.code == "stale_decision"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": "wp9621.error.v1",
            "code": self.code,
            "message": self.message,
            "reasons": list(self.reasons),
            "details": dict(self.details),
        }
        if self.pause:
            out["pause"] = dict(self.pause)
        return out

    @classmethod
    def from_frame(cls, frame: dict[str, Any]) -> "CutoverError | None":
        """Build from an RPC response frame carrying ``cutover_error``."""
        payload = frame.get("cutover_error")
        if not isinstance(payload, dict):
            return None
        return cls(
            str(payload.get("message") or frame.get("error") or ""),
            code=str(payload.get("code") or ""),
            reasons=payload.get("reasons") or (),
            details=payload.get("details") or {},
            pause=payload.get("pause"),
            frame=frame,
        )


class RpcTimeoutError(PedacitoError):
    """No terminal frame arrived before the client's timeout."""


class RpcClosedError(PedacitoError):
    """The child process exited or closed stdout before the terminal frame."""


class ProtocolMismatchError(PedacitoError):
    """The server speaks an incompatible protocol version."""


@dataclass(frozen=True)
class RpcEvent:
    """One parsed JSONL frame from the server.

    ``kind`` is the frame's ``kind`` (``step``, ``result``,
    ``permission_request``, ``rpc_response``, ...). ``req_id`` and ``id``
    pair the event with the request that produced it; ``t`` is the server's
    seconds-since-start clock and ``payload`` carries the full frame.
    """

    kind: str
    req_id: str
    id: int | str | None
    t: float
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_frame(cls, frame: dict[str, Any]) -> "RpcEvent":
        try:
            timestamp = float(frame.get("t") or 0.0)
        except (TypeError, ValueError):
            timestamp = 0.0
        return cls(
            kind=str(frame.get("kind") or ""),
            req_id=str(frame.get("req_id") or ""),
            id=frame.get("id"),
            t=timestamp,
            payload=dict(frame),
        )


@dataclass(frozen=True)
class AskResult:
    """The compact summary of one ``ask`` request."""

    reply: str
    applied: bool
    changed: tuple[str, ...]
    blockers: tuple[str, ...]
    steps: int
    tests_ok: bool | None
    cost: dict[str, Any]
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict[str, Any] | None,
                     raw: dict[str, Any] | None = None) -> "AskResult":
        data = payload if isinstance(payload, dict) else {}
        changed = data.get("changed") or ()
        blockers = data.get("blockers") or ()
        try:
            steps = int(data.get("steps") or 0)
        except (TypeError, ValueError):
            steps = 0
        tests_ok = data.get("tests_ok")
        if tests_ok is not None:
            tests_ok = bool(tests_ok)
        cost = data.get("cost")
        return cls(
            reply=str(data.get("reply") or ""),
            applied=bool(data.get("applied", False)),
            changed=tuple(str(item) for item in changed),
            blockers=tuple(str(item) for item in blockers),
            steps=steps,
            tests_ok=tests_ok,
            cost=dict(cost) if isinstance(cost, dict) else {},
            raw=dict(raw or data),
        )



@dataclass(frozen=True)
class UsageReport(Mapping[str, Any]):
    """Versioned read-only usage projection returned by the ``usage`` method.

    Behaves as a read-only mapping over the wire report (so ``report["summary"]``
    works like the dict returned by ``status()``) while also exposing the
    contract fields as attributes.
    """

    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict[str, Any] | None) -> "UsageReport":
        return cls(raw=dict(payload) if isinstance(payload, dict) else {})

    def to_dict(self) -> dict[str, Any]:
        return dict(self.raw)

    def __getitem__(self, key: str) -> Any:
        return self.raw[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.raw)

    def __len__(self) -> int:
        return len(self.raw)

    @property
    def contract(self) -> str:
        return str(self.raw.get("contract") or "")

    @property
    def schema_version(self) -> int:
        try:
            return int(self.raw.get("schema_version") or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def identity(self) -> dict[str, Any]:
        val = self.raw.get("identity")
        return dict(val) if isinstance(val, dict) else {}

    @property
    def coverage(self) -> dict[str, Any]:
        val = self.raw.get("coverage")
        return dict(val) if isinstance(val, dict) else {}

    @property
    def summary(self) -> dict[str, Any]:
        val = self.raw.get("summary")
        return dict(val) if isinstance(val, dict) else {}

    @property
    def detail(self) -> dict[str, Any]:
        val = self.raw.get("detail")
        return dict(val) if isinstance(val, dict) else {}

    @property
    def rule_counters(self) -> dict[str, Any]:
        val = self.raw.get("rule_counters")
        return dict(val) if isinstance(val, dict) else {}

    @property
    def headroom(self) -> dict[str, Any]:
        val = self.raw.get("headroom")
        return dict(val) if isinstance(val, dict) else {}


@dataclass(frozen=True)
class PermissionRequest:
    """One permission prompt the server is parked on.

    ``decision_vocabulary`` lists the exact strings
    :meth:`PedacitoClient.permission_reply` accepts; ``timeout_seconds`` is
    how long the server waits before denying in the safe direction.
    """

    request_id: str
    req_id: str
    category: str
    key: str
    detail: str
    decision_vocabulary: tuple[str, ...]
    timeout_seconds: float
    deadline: float = 0.0
    expires_at: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_frame(cls, frame: dict[str, Any]) -> "PermissionRequest":
        vocabulary = frame.get("decision_vocabulary") or (
            "allow_once", "allow_run", "allow_always", "always_allow", "deny")
        try:
            timeout = float(frame.get("timeout_seconds") or 120.0)
        except (TypeError, ValueError):
            timeout = 120.0
        try:
            deadline = float(frame.get("deadline")
                             or frame.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            deadline = 0.0
        try:
            expires_at = float(frame.get("expires_at") or deadline or 0.0)
        except (TypeError, ValueError):
            expires_at = deadline
        return cls(
            request_id=str(frame.get("request_id") or ""),
            req_id=str(frame.get("req_id") or ""),
            category=str(frame.get("category") or ""),
            key=str(frame.get("key") or ""),
            detail=str(frame.get("detail") or ""),
            decision_vocabulary=tuple(str(item) for item in vocabulary),
            timeout_seconds=timeout,
            deadline=deadline,
            expires_at=expires_at,
            payload=dict(frame),
        )
