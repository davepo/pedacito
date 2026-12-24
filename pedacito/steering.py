"""Interactive steering and clarifying questions.

    with steering.Steering() as steer:          # while a task runs in `chat`
        cfg._steer = steer.queue                # gather delivers between steps

The user can type a line while the model is looking things up ("stop reading
tests, the bug is in sync.py"). Lines are queued and delivered at the next step
boundary, appended to the turn that has not been sent yet -- so the server's
cached prefix is untouched and the redirection costs a few tokens. Reading uses
`select` on POSIX and `msvcrt` on Windows with a short poll, so it never
swallows the NEXT prompt: the reader is stopped before `input()` is called
again.

`ask_user` is the other direction: the model's `question` action. It exists
only in interactive sessions (never in `auto`, where the model must state the
ambiguity and take the safest reading) and is bounded per task.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

MAX_QUESTIONS = 2


class Steering:
    """Background reader that turns typed lines into queued steering notes."""

    def __init__(self, fd: int | None = None, poll: float = 0.15):
        self.queue: "queue.Queue[str]" = queue.Queue()
        self._fd = sys.stdin.fileno() if fd is None else fd
        self._poll = poll
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._buf = ""

    @staticmethod
    def available() -> bool:
        """Steering needs an interactive terminal."""
        try:
            return sys.stdin.isatty() and sys.stdout.isatty()
        except (AttributeError, ValueError):
            return False

    def _ready(self) -> bool:
        if os.name == "nt":                      # pragma: no cover - Windows
            import msvcrt
            return msvcrt.kbhit()
        import select
        try:
            r, _w, _x = select.select([self._fd], [], [], self._poll)
        except (OSError, ValueError):
            return False
        return bool(r)

    def _read(self) -> str:
        if os.name == "nt":                      # pragma: no cover - Windows
            import msvcrt
            out = ""
            while msvcrt.kbhit():
                out += msvcrt.getwche()
                if out.endswith("\r"):
                    out = out[:-1] + "\n"
                    break
            return out
        try:
            return os.read(self._fd, 4096).decode("utf-8", "replace")
        except OSError:
            return ""

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._ready():
                if os.name == "nt":              # pragma: no cover
                    time.sleep(self._poll)
                continue
            chunk = self._read()
            if not chunk:
                time.sleep(self._poll)
                continue
            self._buf += chunk
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if line.strip():
                    self.queue.put(line.strip()[:500])

    def start(self) -> "Steering":
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> list[str]:
        """Stop reading; returns any notes never delivered."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        left = []
        while True:
            try:
                left.append(self.queue.get_nowait())
            except queue.Empty:
                return left

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


def drain(q) -> list[str]:
    """Pending steering notes (oldest first); [] when there is no queue."""
    out: list[str] = []
    if q is None:
        return out
    if isinstance(q, ControlInbox):
        return q.plane.worker_boundary(q.cancel) + drain(q.inbox)
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def terminal_question(text: str) -> str:
    """Ask the user on the terminal; '' when they give no answer."""
    print(f"\n  ? {text}", file=sys.stderr)
    try:
        return input("  your answer (Enter to let the model choose): ").strip()
    except (EOFError, KeyboardInterrupt):
        return ""


# ---------------------------------------------------------------------------
# WP-9316 (Slice 16A): serialized, idempotent control & steering commands.
#
# The terminal reader above only *collects* typed lines. The `ControlPlane`
# below is the command bus every control surface (campaign cockpit, daemon
# sessions, GUI jobs API) submits through, so a steer/pause/resume/cancel from
# two clients at once is serialised, deduplicated and answered with one stable
# outcome instead of racing the running turn.
#
# Every command is keyed by an idempotency `command_id` and scoped to a root
# task's `(root_task_id, attempt_id, workspace_revision)` identity:
#
#   * the same `command_id` with the same payload is a **duplicate ack** -- the
#     stored result is returned and the command is never applied twice;
#   * the same `command_id` with a different payload is **rejected** (a client
#     reused its key for a different command);
#   * a command that names an older attempt/revision than the plane has moved to
#     is **superseded** (an out-of-order client chasing a stale identity), except
#     `cancel`, which is a safety action and always lands;
#   * `resume` revalidates authority, revision, deadline and budget before it
#     may land, and is **rejected** when any of them is stale.
#
# The five outcomes a command can return:
#
#   applied           the command took effect at the moment it was submitted;
#   pending_boundary  accepted, but it waits for the current atomic operation /
#                     turn to settle at a safe step before it takes effect;
#   accepted          accepted and queued to fire on its own trigger (a queued
#                     next prompt after the current turn) without touching the
#                     in-flight turn;
#   rejected          refused (unknown kind, stale resume, no authority, ...);
#   superseded        replaced by a newer command for the same target.
#
# Command semantics map one-to-one onto the slice contract:
#
#   steer       takes effect at the next safe step (never mutates the in-flight
#               turn's cached prefix);
#   queue_next  never mutates an in-flight turn -- it queues for the next one;
#   pause       finishes or safely aborts the current atomic operation first;
#   resume      revalidates authority, revision, deadline and budget;
#   cancel      fences late workers and prevents queued work from starting.
#
# Drafts are preserved separately from executable requests: `save_draft` stores
# a command that is never executed until it is explicitly `promote`d.
# ---------------------------------------------------------------------------

CONTROL_COMMAND_KINDS = ("steer", "queue_next", "pause", "resume", "cancel")
CONTROL_RESULTS = ("accepted", "pending_boundary", "applied", "rejected",
                   "superseded")

# WP-9316 (Slice 16B): additional explicit control operations.  They ride the
# same ControlPlane/ControlCommand/ControlResult state contract (identity,
# idempotency key, append-only command log, stable outcome vocabulary) without
# changing the closed 16A vocabulary above.
CONTROL_EXTENDED_KINDS = CONTROL_COMMAND_KINDS + (
    "retry", "approve", "revise_hunk", "branch", "compare",
    "update_criteria", "update_plan",
)

# Model/strategy routes must be available and authorized before an explicit
# retry (or branch switch) may land.
UNAVAILABLE_ROUTE_REASON = "route unavailable"
UNAUTHORIZED_ROUTE_REASON = "route unauthorized"


def _route_field(route: Any, name: str, default: Any = "") -> Any:
    if isinstance(route, dict):
        for key in (name, f"route_{name}"):
            if key in route and route.get(key) not in (None, ""):
                return route.get(key)
        return default
    if hasattr(route, name):
        value = getattr(route, name)
        return default if value in (None, "") else value
    return default


def _route_key(route: Any, model: str = "", strategy: str = "") -> str:
    if isinstance(route, dict):
        raw = (route.get("id") or route.get("route_id")
               or route.get("name") or route.get("route"))
    elif isinstance(route, str):
        raw = route
    else:
        raw = (getattr(route, "id", "") if route is not None else "") or ""
    if raw:
        return str(raw)
    model = str(model or (route.get("model") if isinstance(route, dict)
                          else getattr(route, "model", "")) or "")
    strategy = str(strategy or (route.get("strategy") if isinstance(route, dict)
                                else getattr(route, "strategy", "")) or "")
    if model and strategy:
        return f"{model}:{strategy}"
    return model or strategy or ""


def _as_name_set(value: Any) -> set[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return {value} if value else set()
    if isinstance(value, dict):
        return {str(k) for k in value.keys()}
    try:
        return {str(v) for v in value}
    except TypeError:
        return {str(value)}


def validate_route(
    route: Any = None,
    *,
    model: str = "",
    strategy: str = "",
    available_routes: Any = None,
    authorized_routes: Any = None,
    unauthorized_routes: Any = None,
    route_available: Callable[..., Any] | None = None,
    route_authorized: Callable[..., Any] | None = None,
    authorize_route: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Validate an explicit model/strategy route.

    Returns ``(ok, reason)``.  Explicit metadata on the route payload wins
    first (``available=False`` / ``authorized=False``), then allow/deny sets,
    then caller callbacks.  A route is rejected when unavailable or when it is
    unauthorized; an empty route is not itself an error here (the caller may
    inherit the current route).
    """
    model = str(model or _route_field(route, "model", "") or "").strip()
    strategy = str(strategy or _route_field(route, "strategy", "") or "").strip()
    if isinstance(route, dict):
        avail = route.get("available")
        if avail is False or str(route.get("availability") or "").lower() in (
                "unavailable", "offline", "disabled", "missing"):
            return False, UNAVAILABLE_ROUTE_REASON
        auth = route.get("authorized")
        if route.get("unauthorized") or route.get("denied") or auth is False                 or route.get("allowed") is False                 or str(route.get("authorization") or "").lower() in (
                    "unauthorized", "denied", "forbidden"):
            return False, UNAUTHORIZED_ROUTE_REASON
    ident = _route_key(route, model, strategy)
    candidates = {x for x in (ident, model, strategy) if x}
    if isinstance(route, dict):
        for key in ("id", "route_id", "name", "model", "strategy"):
            val = route.get(key)
            if val:
                candidates.add(str(val))
        if model and strategy:
            candidates.add(f"{model}:{strategy}")

    def _registry_reason(registry: Any, missing_reason: str) -> str:
        """Validate against a registry of route specs (dict/list/objects)."""
        if registry is None:
            return ""
        specs: list[tuple[set[str], Any]] = []
        if isinstance(registry, dict):
            for key, val in registry.items():
                names = {str(key)}
                if isinstance(val, dict):
                    for nk in ("id", "route_id", "name", "model", "strategy"):
                        if val.get(nk) not in (None, ""):
                            names.add(str(val[nk]))
                    if val.get("model") and val.get("strategy"):
                        names.add(f"{val['model']}:{val['strategy']}")
                specs.append((names, val))
        elif isinstance(registry, (list, tuple, set, frozenset)):
            for val in registry:
                if isinstance(val, dict):
                    names = {str(val.get(k)) for k in (
                        "id", "route_id", "name", "model", "strategy")
                        if val.get(k) not in (None, "")}
                    if val.get("model") and val.get("strategy"):
                        names.add(f"{val['model']}:{val['strategy']}")
                    specs.append((names, val))
                elif isinstance(val, str):
                    specs.append(({val}, None))
                else:
                    names = {str(getattr(val, k)) for k in (
                        "id", "name", "model", "strategy")
                        if getattr(val, k, None) not in (None, "")}
                    specs.append((names, val))
        else:
            return ""
        matched = [(names, val) for names, val in specs
                   if candidates & names]
        if not matched:
            return missing_reason
        for _names, val in matched:
            if isinstance(val, dict):
                if val.get("available") is False or str(
                        val.get("availability") or "").lower() in (
                            "unavailable", "offline", "disabled", "missing"):
                    return UNAVAILABLE_ROUTE_REASON
                if val.get("authorized") is False \
                        or val.get("unauthorized") or val.get("denied") \
                        or val.get("allowed") is False or str(
                            val.get("authorization") or "").lower() in (
                                "unauthorized", "denied", "forbidden"):
                    return UNAUTHORIZED_ROUTE_REASON
            elif val is not None:
                if getattr(val, "available", True) is False:
                    return UNAVAILABLE_ROUTE_REASON
                if getattr(val, "authorized", True) is False \
                        or getattr(val, "unauthorized", False):
                    return UNAUTHORIZED_ROUTE_REASON
        return ""

    unauth = _as_name_set(unauthorized_routes)
    if unauth is not None and candidates & unauth:
        return False, UNAUTHORIZED_ROUTE_REASON
    for registry, missing_reason in (
            (authorized_routes, UNAUTHORIZED_ROUTE_REASON),
            (available_routes, UNAVAILABLE_ROUTE_REASON)):
        if isinstance(registry, (dict, list, tuple, set, frozenset)):
            reason = _registry_reason(registry, missing_reason)
            if reason:
                return False, reason
    avail_set = (_as_name_set(available_routes)
                 if not isinstance(available_routes,
                                   (dict, list, tuple, set, frozenset))
                 or isinstance(available_routes, (set, frozenset))
                 else None)
    if avail_set is not None:
        if candidates and not (candidates & avail_set):
            return False, UNAVAILABLE_ROUTE_REASON
        if not candidates and avail_set == set():
            return False, UNAVAILABLE_ROUTE_REASON
    auth_set = (_as_name_set(authorized_routes)
                if not isinstance(authorized_routes,
                                  (dict, list, tuple, set, frozenset))
                or isinstance(authorized_routes, (set, frozenset))
                else None)
    if auth_set is not None:
        if candidates and not (candidates & auth_set):
            return False, UNAUTHORIZED_ROUTE_REASON
        if not candidates and auth_set == set():
            return False, UNAUTHORIZED_ROUTE_REASON

    def _invoke(fn: Callable[..., Any]) -> Any:
        try:
            import inspect
            sig = inspect.signature(fn)
            params = [p for p in sig.parameters.values()
                      if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
            has_var = any(p.kind == p.VAR_POSITIONAL
                          for p in sig.parameters.values())
            if has_var or len(params) >= 3:
                return fn(route, model, strategy)
            if len(params) == 2:
                try:
                    return fn(model, strategy)
                except TypeError:
                    return fn(route, model)
            if len(params) == 1:
                return fn(route if route is not None else model)
            return fn()
        except (ValueError, TypeError):
            try:
                return fn(route)
            except TypeError:
                return fn(model, strategy)

    if route_available is not None:
        try:
            verdict = _invoke(route_available)
        except Exception:  # noqa: BLE001 - fail closed
            return False, UNAVAILABLE_ROUTE_REASON
        if isinstance(verdict, dict):
            if verdict.get("available") is False:
                return False, UNAVAILABLE_ROUTE_REASON
        elif not verdict:
            return False, UNAVAILABLE_ROUTE_REASON
    for fn in (route_authorized, authorize_route):
        if fn is not None:
            try:
                verdict = _invoke(fn)
            except Exception:  # noqa: BLE001 - fail closed
                return False, UNAUTHORIZED_ROUTE_REASON
            if isinstance(verdict, dict):
                if verdict.get("authorized") is False                         or verdict.get("allowed") is False:
                    return False, UNAUTHORIZED_ROUTE_REASON
            elif not verdict:
                return False, UNAUTHORIZED_ROUTE_REASON
    return True, ""

# Cancel is a safety action: it bypasses the staleness/supersession gates so it
# always lands, even against an old revision or a newer command.
_UNCONDITIONAL_KINDS = frozenset({"cancel"})
# Kinds gated by attempt/revision staleness (an out-of-order client chasing a
# stale identity is superseded rather than silently applied to a new turn).
_STALENESS_GATED_KINDS = frozenset({"steer", "queue_next", "pause"})
# Results that mean "the command is live and may still take effect".
_LIVE_RESULTS = frozenset({"accepted", "pending_boundary", "applied"})


def _norm_revision(value: Any) -> Any:
    """Normalise a workspace revision to a JSON-safe, comparable value.

    Mirrors ``session_store._rt_norm_revision`` without importing it (steering
    stays dependency-light): a ``WorkspaceRevision`` becomes its dict, ints stay
    ints, anything else becomes a stripped string or ``None``.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            value = value.to_dict()
        except Exception:  # noqa: BLE001 - fall through to str()
            value = str(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            if key in ("index_generation", "mutation_seq"):
                try:
                    out[key] = int(val or 0)
                except (TypeError, ValueError):
                    out[key] = 0
            elif key == "git_head":
                out[key] = str(val or "")
            else:
                out[key] = val
        return out
    if isinstance(value, int):
        return int(value)
    text = str(value).strip()
    return text or None


def _revision_rank(value: Any) -> int | None:
    """A comparable numeric rank for a revision, or ``None`` when it is not
    orderable -- so staleness is never guessed from unorderable revisions."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return int(value)
    if isinstance(value, dict):
        for key in ("mutation_seq", "index_generation", "seq", "revision"):
            raw = value.get(key)
            if isinstance(raw, int) and not isinstance(raw, bool):
                return int(raw)
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _revision_key(value: Any) -> str:
    """A stable string key for a revision (equality + hashing)."""
    if value is None:
        return ""
    if isinstance(value, dict):
        try:
            return json.dumps(value, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return str(value)
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return _revision_key(value.to_dict())
        except Exception:  # noqa: BLE001
            return str(value)
    return str(value)


@dataclass
class ControlCommand:
    """One idempotent operator command against a root task's attempt/revision.

    ``command_id`` is the idempotency key. ``draft`` commands are preserved
    separately and are never executable until promoted.
    """

    kind: str
    command_id: str = ""
    root_task_id: str = ""
    attempt_id: int = 1
    revision: Any = None
    payload: dict[str, Any] = field(default_factory=dict)
    draft: bool = False
    issued_at: float = 0.0

    def __post_init__(self) -> None:
        self.kind = str(self.kind or "").strip().lower()
        self.command_id = str(self.command_id or "").strip()
        self.root_task_id = str(self.root_task_id or "").strip()
        try:
            self.attempt_id = max(1, int(self.attempt_id or 1))
        except (TypeError, ValueError):
            self.attempt_id = 1
        self.revision = _norm_revision(self.revision)
        if not isinstance(self.payload, dict):
            self.payload = {"value": self.payload}
        self.payload = dict(self.payload)
        try:
            self.issued_at = float(self.issued_at or 0.0)
        except (TypeError, ValueError):
            self.issued_at = 0.0

    def fingerprint(self) -> str:
        """Stable hash of identity + payload, used to detect an idempotency-key
        collision (the same ``command_id`` reused for a different command)."""
        blob = json.dumps({
            "kind": self.kind,
            "root_task_id": self.root_task_id,
            "attempt_id": int(self.attempt_id),
            "revision": _revision_key(self.revision),
            "payload": self.payload,
        }, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "command_id": self.command_id,
            "root_task_id": self.root_task_id,
            "attempt_id": int(self.attempt_id),
            "revision": self.revision,
            "payload": dict(self.payload),
            "draft": bool(self.draft),
            "issued_at": float(self.issued_at),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ControlCommand":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            data = {}
        payload = data.get("payload")
        return cls(
            kind=str(data.get("kind") or ""),
            command_id=str(data.get("command_id") or ""),
            root_task_id=str(data.get("root_task_id") or ""),
            attempt_id=data.get("attempt_id", 1),
            revision=data.get("revision"),
            payload=payload if isinstance(payload, dict) else {},
            draft=bool(data.get("draft")),
            issued_at=data.get("issued_at", 0.0),
        )


@dataclass
class ControlResult:
    """The outcome of one control command.

    ``status`` is one of :data:`CONTROL_RESULTS`. ``superseded_by`` names the
    command that replaced this one when ``status == "superseded"``.
    """

    status: str
    command_id: str
    kind: str = ""
    detail: str = ""
    applied_at: float | None = None
    superseded_by: str = ""
    attempt_id: int = 1
    revision: Any = None
    seq: int = 0

    def __post_init__(self) -> None:
        self.status = str(self.status or "rejected")
        if self.status not in CONTROL_RESULTS:
            self.status = "rejected"
        self.command_id = str(self.command_id or "")
        self.kind = str(self.kind or "")
        self.detail = str(self.detail or "")
        self.superseded_by = str(self.superseded_by or "")
        try:
            self.attempt_id = max(1, int(self.attempt_id or 1))
        except (TypeError, ValueError):
            self.attempt_id = 1
        self.revision = _norm_revision(self.revision)
        try:
            self.applied_at = (None if self.applied_at is None
                               else float(self.applied_at))
        except (TypeError, ValueError):
            self.applied_at = None
        try:
            self.seq = int(self.seq or 0)
        except (TypeError, ValueError):
            self.seq = 0

    @property
    def ok(self) -> bool:
        """True when the command is live and may still take effect."""
        return self.status in _LIVE_RESULTS

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "command_id": self.command_id,
            "kind": self.kind,
            "detail": self.detail,
            "applied_at": self.applied_at,
            "superseded_by": self.superseded_by,
            "attempt_id": int(self.attempt_id),
            "revision": self.revision,
            "seq": int(self.seq),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ControlResult":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            data = {}
        return cls(
            status=str(data.get("status") or ""),
            command_id=str(data.get("command_id") or ""),
            kind=str(data.get("kind") or ""),
            detail=str(data.get("detail") or ""),
            applied_at=data.get("applied_at"),
            superseded_by=str(data.get("superseded_by") or ""),
            attempt_id=data.get("attempt_id", 1),
            revision=data.get("revision"),
            seq=data.get("seq", 0),
        )


class ControlPlane:
    """A serialised, idempotent bus for control & steering commands.

    One plane guards one root task's run (a daemon session, a GUI job or a
    campaign). Every ``submit`` is serialised under a lock, deduplicated by
    ``command_id``, scoped against the plane's current ``(attempt, revision)``
    identity, and answered with a single :class:`ControlResult`.

    The plane does not run the model itself: it decides *whether* and *when* a
    command may take effect, and the owning surface drains :meth:`take_steering`
    and :meth:`take_next_queued` at its own safe-step boundary. A ``cancel``
    fences the plane so late workers and queued work never silently start.
    """

    def __init__(self, *, root_task_id: str = "", attempt_id: int = 1,
                 revision: Any = None,
                 authority: Callable[[], bool] | None = None,
                 deadline: float | None = None,
                 budget_ok: Callable[[], bool] | None = None,
                 clock: Callable[[], float] = time.time,
                 persist: Callable[[ControlCommand, ControlResult], None] | None = None,
                 on_apply: Callable[[ControlCommand], None] | None = None,
                 routes: Any = None,
                 available_routes: Any = None,
                 authorized_routes: Any = None,
                 unauthorized_routes: Any = None,
                 route_available: Callable[..., Any] | None = None,
                 route_authorized: Callable[..., Any] | None = None,
                 authorize_route: Callable[..., Any] | None = None,
                 plan_version: int = 1,
                 criteria_version: int = 1,
                 allowed_routes: Any = None,
                 route_validator: Callable[..., Any] | None = None,
                 stage_hunk: Callable[[dict[str, Any]], Any] | None = None):
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._version = uuid.uuid4().hex
        self._branch = ""
        self._checkpoint = ""
        self._criteria = []
        self._criteria_diff = {}
        self._comparison = {}
        self.root_task_id = str(root_task_id or "")
        try:
            self.attempt_id = max(1, int(attempt_id or 1))
        except (TypeError, ValueError):
            self.attempt_id = 1
        self.revision = _norm_revision(revision)
        self._authority = authority
        self._deadline = deadline
        self._budget_ok = budget_ok
        self._clock = clock
        self._persist = persist
        self._on_apply = on_apply
        # route validation inputs (WP-9316 / Slice 16B)
        self._routes = routes
        self._available_routes = (available_routes if available_routes is not None
                                  else allowed_routes if allowed_routes is not None
                                  else routes)
        self._authorized_routes = authorized_routes
        self._unauthorized_routes = unauthorized_routes
        self._route_available = route_available
        self._route_authorized = route_authorized or route_validator
        self._authorize_route = authorize_route
        # WP08: when the owning surface has real staged review objects, every
        # hunk revision must validate/resolve through this callback BEFORE it
        # is recorded or acknowledged as applied.  A standalone plane keeps
        # its legacy advisory behaviour (no callback attached).
        self._stage_hunk = stage_hunk
        try:
            self._plan_version = max(1, int(plan_version or 1))
        except (TypeError, ValueError):
            self._plan_version = 1
        try:
            self._criteria_version = max(1, int(criteria_version or 1))
        except (TypeError, ValueError):
            self._criteria_version = 1
        # runtime state
        self._in_flight = False
        self._safe_step = True
        self._paused = False
        self._cancelled = False
        self._fenced = False
        # logs
        self._seq = 0
        self._commands: dict[str, ControlCommand] = {}
        self._results: dict[str, ControlResult] = {}
        self._order: list[str] = []
        self._pending: list[str] = []
        self._drafts: dict[str, ControlCommand] = {}
        self._steer_outbox: list[str] = []
        self._queued_next: list[dict[str, Any]] = []
        # WP-9316 / Slice 16B: append-only history for explicit retries, hunk
        # revisions and approvals.  Nothing here rewrites prior entries.
        self._attempts: list[dict[str, Any]] = []
        self._retry_outbox: list[dict[str, Any]] = []
        self._approvals: dict[str, dict[str, Any]] = {}
        self._hunks: dict[str, list[dict[str, Any]]] = {}
        self._hunk_outbox: list[dict[str, Any]] = []

    def set_hunk_stager(
            self, stage_hunk: Callable[[dict[str, Any]], Any] | None) -> None:
        """Install/replace the callback that stages a real hunk replacement."""
        with self._lock:
            self._stage_hunk = stage_hunk

    # -- identity ------------------------------------------------------------
    def set_identity(self, *, root_task_id: str | None = None,
                     attempt_id: int | None = None, revision: Any = None,
                     plan_version: int | None = None,
                     criteria_version: int | None = None) -> None:
        """Move the plane's current identity (a new attempt or revision)."""
        with self._lock:
            if root_task_id is not None:
                self.root_task_id = str(root_task_id or "")
            if attempt_id is not None:
                try:
                    self.attempt_id = max(1, int(attempt_id))
                except (TypeError, ValueError):
                    pass
            if revision is not None:
                self.revision = _norm_revision(revision)
            if plan_version is not None:
                try:
                    self._plan_version = max(1, int(plan_version))
                except (TypeError, ValueError):
                    pass
            if criteria_version is not None:
                try:
                    self._criteria_version = max(1, int(criteria_version))
                except (TypeError, ValueError):
                    pass

    # -- boundary signals ----------------------------------------------------
    def start_turn(self) -> None:
        """A new worker invalidates commands composed against the last turn."""
        with self._lock:
            self._version = uuid.uuid4().hex
            self.begin_atomic()

    def worker_boundary(self, cancel, *, finishing=False) -> list[str]:
        """Park the *same* worker between operations, never replay its work.

        ``finishing`` marks a non-model boundary (job start/end or an edit
        commit): it must not consume pending steering notes or mark them
        applied. They stay pending until a real safe step drains them, or
        :meth:`finish_turn` retires them as undelivered when the run ends.
        """
        with self._changed:
            self.end_atomic(steer=not finishing)
            while self._paused and not self.fenced and not cancel.is_set():
                self._changed.wait(timeout=0.25)
            if self.fenced or cancel.is_set():
                from .llm import CancelledError
                raise CancelledError("Stopped at control boundary")
            self._flush_locked(steer=not finishing)
            if finishing:
                return []
            notes = self.take_steering()
            for h in self.take_hunk_revisions():
                notes.append(f"Revise only hunk {h['hunk_id']} in {h['file']} "
                             f"(revision {h['revision']}):\n{h['revised']}")
            self.begin_atomic()
            return notes

    def begin_atomic(self) -> None:
        """Mark an atomic operation / turn as in flight (no safe step now)."""
        with self._lock:
            self._in_flight = True
            self._safe_step = False

    def notify_safe_step(self) -> None:
        """A step boundary was reached mid-turn: deliver pending steers."""
        with self._lock:
            self._safe_step = True
            self._flush_locked()

    def end_atomic(self, *, steer: bool = True) -> None:
        """The atomic operation / turn settled: flush pending boundary cmds."""
        with self._lock:
            self._in_flight = False
            self._safe_step = True
            self._flush_locked(steer=steer)

    def finish_turn(self) -> list[str]:
        """Settle a finished turn without claiming undelivered steering landed.

        Pending/outbox steering notes are returned (and retired as superseded
        with an explicit "not delivered" detail) instead of being flipped to
        ``applied`` by the job's final boundary. Non-steering boundary
        commands (e.g. a pending pause) still settle normally.
        """
        with self._changed:
            undelivered = list(self._steer_outbox)
            self._steer_outbox.clear()
            still: list[str] = []
            for cid in self._pending:
                cmd = self._commands.get(cid)
                if cmd is not None and cmd.kind == "steer":
                    note = str(cmd.payload.get("note")
                               or cmd.payload.get("text") or "").strip()
                    if note:
                        undelivered.append(note)
                    res = self._result_locked(
                        cmd, "superseded",
                        detail="run ended before a safe step; steering was "
                               "not delivered")
                    self._seq += 1
                    res.seq = self._seq
                    self._results[cid] = res
                    if self._persist is not None:
                        try:
                            self._persist(cmd, res)
                        except Exception:  # noqa: BLE001 - best-effort
                            pass
                else:
                    still.append(cid)
            self._pending = still
            self._in_flight = False
            self._safe_step = True
            self._flush_locked(steer=False)
            self._changed.notify_all()
            return undelivered

    # -- properties ----------------------------------------------------------
    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def fenced(self) -> bool:
        with self._lock:
            return self._fenced or self._cancelled

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def in_flight(self) -> bool:
        with self._lock:
            return self._in_flight

    # -- submission ----------------------------------------------------------
    def submit(self, command: ControlCommand | dict[str, Any], *,
               expected_version=None, admit=None) -> ControlResult:
        """Submit one executable command; returns its stable outcome.

        A command marked ``draft`` is routed to the draft store and never
        executed (see :meth:`save_draft` / :meth:`promote`).
        """
        cmd = command if isinstance(command, ControlCommand) \
            else ControlCommand.from_dict(command)
        with self._lock:
            if cmd.draft:
                return self._store_draft_locked(cmd)
            return self._submit_executable_locked(cmd, expected_version, admit)

    def _submit_executable_locked(self, cmd: ControlCommand,
                                  expected_version=None, admit=None) -> ControlResult:
        # 1. unknown kind is refused.
        if cmd.kind not in CONTROL_EXTENDED_KINDS:
            res = self._result_locked(
                cmd, "rejected", detail=f"unknown command kind {cmd.kind!r}")
            self._remember_locked(cmd, res)
            return res
        # 2. idempotency: the same command_id is a duplicate ack.
        if cmd.command_id and cmd.command_id in self._commands:
            prev = self._commands[cmd.command_id]
            if prev.fingerprint() == cmd.fingerprint():
                # duplicate acknowledgement: return the stored result and never
                # re-apply the command.
                return self._results[cmd.command_id]
            # the key was reused for a different command: refuse, but keep the
            # first command's stored result intact.
            return self._result_locked(
                cmd, "rejected",
                detail="command_id reused with a different payload")
        # 3. mint an id when the client did not supply one.
        if not cmd.command_id:
            cmd.command_id = self._mint_id()
        # 4. a fenced/cancelled run refuses everything but a repeated cancel.
        if (self._fenced or self._cancelled) and cmd.kind != "cancel":
            return self._remember_locked(cmd, self._result_locked(
                cmd, "rejected",
                detail="run is cancelled; command refused"))
        # 5. staleness / out-of-order gate (cancel is unconditional).
        if cmd.kind in _STALENESS_GATED_KINDS and self._is_stale_locked(cmd):
            return self._remember_locked(cmd, self._result_locked(
                cmd, "superseded",
                detail="a newer attempt/revision has already superseded this "
                       "command"))
        if cmd.kind != "cancel" and expected_version is not None and (
                expected_version != self._version
                or cmd.attempt_id != self.attempt_id
                or cmd.root_task_id != self.root_task_id
                or _revision_key(cmd.revision) != _revision_key(self.revision)):
            return self._remember_locked(cmd, self._result_locked(
                cmd, "superseded", detail="Session changed; refresh before retrying"))
        if admit is not None and cmd.kind not in ("branch", "retry"):
            reason = admit(cmd)
            if reason:
                return self._remember_locked(cmd, self._result_locked(
                    cmd, "rejected", detail=reason))
        # 6. supersede older pending commands for the same target.
        self._supersede_pending_locked(cmd)
        # 7. apply.
        res = self._apply_locked(cmd, admit)
        if res.ok:
            self._version = uuid.uuid4().hex
            self._changed.notify_all()
        return self._remember_locked(cmd, res)

    # -- drafts (preserved separately from executable requests) -------------
    def save_draft(self, command: ControlCommand | dict[str, Any]
                   ) -> ControlResult:
        """Store a draft command. Drafts are never executed until promoted."""
        cmd = command if isinstance(command, ControlCommand) \
            else ControlCommand.from_dict(command)
        cmd.draft = True
        with self._lock:
            return self._store_draft_locked(cmd)

    def _store_draft_locked(self, cmd: ControlCommand) -> ControlResult:
        if cmd.kind not in CONTROL_COMMAND_KINDS:
            # G1/F7: the argument order is (cmd, status); a draft of an
            # unknown kind is rejected, not crashed on.
            return self._result_locked(
                cmd, "rejected", detail=f"unknown command kind {cmd.kind!r}")
        if not cmd.command_id:
            cmd.command_id = self._mint_id()
        cmd.draft = True
        self._drafts[cmd.command_id] = cmd
        return self._result_locked(
            cmd, "accepted", detail="stored as a draft; not executable")

    def promote(self, command_id: str) -> ControlResult:
        """Move a draft into the executable log and run it."""
        cid = str(command_id or "").strip()
        with self._lock:
            cmd = self._drafts.pop(cid, None)
            if cmd is None:
                return ControlResult("rejected", cid,
                                     detail="no such draft")
            cmd.draft = False
            return self._submit_executable_locked(cmd)

    def discard_draft(self, command_id: str) -> bool:
        cid = str(command_id or "").strip()
        with self._lock:
            return self._drafts.pop(cid, None) is not None

    def list_drafts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [c.to_dict() for c in self._drafts.values()]

    # -- Slice 16B: explicit retry, approvals, hunk revision, branches ------
    def request_approval(self, approval: Any, *, approval_id: str = "",
                         attempt_id: int | None = None,
                         revision: Any = None, plan_version: int | None = None,
                         criteria_version: int | None = None) -> dict[str, Any]:
        """Register a pending approval bound to the current identity snapshot.

        An approval only resolves while its attempt/revision/criteria/plan
        identity is still current; anything older is stale and refused.
        """
        with self._lock:
            item = dict(approval) if isinstance(approval, dict)                 else {"action": approval}
            aid = str(approval_id or item.get("id")
                      or item.get("approval_id") or self._mint_id())
            item.setdefault("id", aid)
            item.setdefault("approval_id", aid)
            item["attempt_id"] = int(attempt_id if attempt_id is not None
                                     else self.attempt_id)
            if revision is not None:
                item["revision"] = _norm_revision(revision)
            elif self.revision is not None:
                item["revision"] = _norm_revision(self.revision)
            item["plan_version"] = int(plan_version if plan_version is not None
                                       else self._plan_version)
            item["criteria_version"] = int(
                criteria_version if criteria_version is not None
                else self._criteria_version)
            item["status"] = "pending"
            item["requested_at"] = self._clock()
            self._approvals[aid] = item
            return dict(item)

    register_approval = request_approval

    def pending_approvals(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._approvals.values()
                    if v.get("status") == "pending"]

    def approve(self, approval_id: str = "", *, decision: str = "approved",
                attempt_id: int | None = None, revision: Any = None,
                plan_version: int | None = None,
                criteria_version: int | None = None,
                command_id: str = "", payload: dict[str, Any] | None = None
                ) -> ControlResult:
        body = dict(payload or {})
        if approval_id:
            body.setdefault("approval_id", approval_id)
        body.setdefault("decision", decision)
        if revision is not None:
            body.setdefault("revision", _norm_revision(revision))
        if plan_version is not None:
            body.setdefault("plan_version", int(plan_version))
        if criteria_version is not None:
            body.setdefault("criteria_version", int(criteria_version))
        cmd = ControlCommand(
            kind="approve", command_id=command_id,
            root_task_id=self.root_task_id,
            attempt_id=(int(attempt_id) if attempt_id is not None
                        else self.attempt_id),
            revision=(_norm_revision(revision) if revision is not None
                      else self.revision),
            payload=body)
        return self.submit(cmd)

    submit_approval = approve
    resolve_approval = approve

    def retry(self, command_id: str = "", *, model: str = "",
              strategy: str = "", route: Any = None,
              attempt_id: int | None = None, revision: Any = None,
              payload: dict[str, Any] | None = None,
              **extra: Any) -> ControlResult:
        """Explicitly retry on a new attempt with an explicit route.

        The new attempt is appended; prior attempts, commands and checkpoints
        are never rewritten.  An unavailable/unauthorized route is rejected.
        """
        body = dict(payload or {})
        body.update(extra)
        if model:
            body.setdefault("model", model)
        if strategy:
            body.setdefault("strategy", strategy)
        if route is not None:
            body.setdefault("route", route)
        cmd = ControlCommand(
            kind="retry", command_id=command_id,
            root_task_id=self.root_task_id,
            attempt_id=(int(attempt_id) if attempt_id is not None
                        else self.attempt_id),
            revision=(_norm_revision(revision) if revision is not None
                      else self.revision),
            payload=body)
        return self.submit(cmd)

    def revise_hunk(self, hunk_id: str, *, revised: str = "",
                    original: str = "", file: str = "",
                    base_revision: int | None = None,
                    command_id: str = "", attempt_id: int | None = None,
                    revision: Any = None, payload: dict[str, Any] | None = None,
                    **extra: Any) -> ControlResult:
        body = dict(payload or {})
        body.update(extra)
        body.setdefault("hunk_id", hunk_id)
        if revised:
            body.setdefault("revised", revised)
            body.setdefault("after", revised)
        if original:
            body.setdefault("original", original)
            body.setdefault("before", original)
        if file:
            body.setdefault("file", file)
        if base_revision is not None:
            body.setdefault("base_revision", int(base_revision))
        cmd = ControlCommand(
            kind="revise_hunk", command_id=command_id,
            root_task_id=self.root_task_id,
            attempt_id=(int(attempt_id) if attempt_id is not None
                        else self.attempt_id),
            revision=(_norm_revision(revision) if revision is not None
                      else self.revision),
            payload=body)
        return self.submit(cmd)

    @property
    def attempts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(a) for a in self._attempts]

    def attempt(self, attempt_id: Any) -> dict[str, Any] | None:
        try:
            want = int(attempt_id)
        except (TypeError, ValueError):
            want = None
        with self._lock:
            for item in self._attempts:
                try:
                    if want is not None and int(item.get("attempt_id")) == want:
                        return dict(item)
                except (TypeError, ValueError):
                    continue
            return None

    def take_retries(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._fenced or self._cancelled:
                self._retry_outbox.clear()
                return []
            out = list(self._retry_outbox)
            self._retry_outbox.clear()
            return out

    def take_hunk_revisions(self) -> list[dict[str, Any]]:
        with self._lock:
            # G1/F8: like every other drain, a fenced/cancelled plane delivers
            # nothing -- queued hunk revisions never start after a cancel.
            if self._fenced or self._cancelled:
                self._hunk_outbox.clear()
                return []
            out = list(self._hunk_outbox)
            self._hunk_outbox.clear()
            return out

    def hunk_revisions(self, hunk_id: str = "") -> list[dict[str, Any]]:
        with self._lock:
            if hunk_id:
                return [dict(h) for h in self._hunks.get(str(hunk_id), [])]
            out = []
            for rows in self._hunks.values():
                out.extend(dict(h) for h in rows)
            return out

    def current_hunk_revision(self, hunk_id: str) -> int:
        with self._lock:
            return len(self._hunks.get(str(hunk_id), []))

    # -- delivery drains -----------------------------------------------------
    def take_steering(self) -> list[str]:
        """Steering notes delivered at a safe step; [] once fenced/cancelled."""
        with self._lock:
            if self._fenced or self._cancelled:
                self._steer_outbox.clear()
                return []
            out = list(self._steer_outbox)
            self._steer_outbox.clear()
            return out

    def take_next_queued(self) -> list[dict[str, Any]]:
        """Queued next-turn payloads; [] once fenced/cancelled so queued work
        never silently starts after a cancel."""
        with self._lock:
            if self._fenced or self._cancelled:
                self._queued_next.clear()
            out = list(self._queued_next)
            self._queued_next.clear()
            return out

    # -- retrieval -----------------------------------------------------------
    def result(self, command_id: str) -> ControlResult | None:
        """The stored result for a command_id (reconnect / duplicate-ack path)."""
        cid = str(command_id or "").strip()
        with self._lock:
            return self._results.get(cid)

    def command(self, command_id: str) -> ControlCommand | None:
        cid = str(command_id or "").strip()
        with self._lock:
            return self._commands.get(cid)

    def seed_history(self, command: ControlCommand | dict[str, Any],
                     result: ControlResult | dict[str, Any]) -> None:
        """Re-register a previously-recorded command + result (e.g. restored
        from a durable journal) WITHOUT re-applying it, so a duplicate ack
        survives a process restart."""
        cmd = command if isinstance(command, ControlCommand) \
            else ControlCommand.from_dict(command)
        res = result if isinstance(result, ControlResult) \
            else ControlResult.from_dict(result)
        with self._lock:
            if not cmd.command_id:
                return
            self._commands[cmd.command_id] = cmd
            self._results[cmd.command_id] = res
            if cmd.command_id not in self._order:
                self._order.append(cmd.command_id)
            try:
                self._seq = max(self._seq, int(res.seq))
            except (TypeError, ValueError):
                pass
            # G1/F3: re-seeding an *applied* cancel/pause/resume restores the
            # plane's runtime state, so a restart neither unfences a cancelled
            # run nor silently drops a settled pause/resume.
            if res.status == "applied":
                if cmd.kind == "cancel":
                    self._cancelled = True
                    self._fenced = True
                elif cmd.kind == "pause":
                    self._paused = True
                elif cmd.kind == "resume":
                    self._paused = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "root_task_id": self.root_task_id,
                "version": self._version,
                "active_branch": self._branch,
                "checkpoint_id": self._checkpoint,
                "criteria_diff": self._criteria_diff,
                "comparison": self._comparison,
                "attempt_id": int(self.attempt_id),
                "revision": self.revision,
                "paused": self._paused,
                "fenced": self._fenced or self._cancelled,
                "cancelled": self._cancelled,
                "in_flight": self._in_flight,
                "safe_step": self._safe_step,
                "pending": list(self._pending),
                "commands": [self._results[c].to_dict()
                             for c in self._order if c in self._results],
                "drafts": [c.to_dict() for c in self._drafts.values()],
                "plan_version": int(self._plan_version),
                "criteria_version": int(self._criteria_version),
                "attempts": [dict(a) for a in self._attempts],
                "approvals": [dict(a) for a in self._approvals.values()],
                "hunks": {k: [dict(h) for h in v]
                          for k, v in self._hunks.items()},
            }

    # -- internals -----------------------------------------------------------
    def _mint_id(self) -> str:
        return f"cmd_{uuid.uuid4().hex[:16]}"

    def _is_stale_locked(self, cmd: ControlCommand) -> bool:
        if cmd.attempt_id and cmd.attempt_id < self.attempt_id:
            return True
        if cmd.revision is not None and self.revision is not None:
            cmd_rank = _revision_rank(cmd.revision)
            cur_rank = _revision_rank(self.revision)
            if cmd_rank is not None and cur_rank is not None \
                    and cmd_rank < cur_rank:
                return True
        return False

    def _supersede_pending_locked(self, cmd: ControlCommand) -> None:
        """Mark older pending commands as superseded by ``cmd``."""
        if cmd.kind == "cancel":
            for pid in list(self._pending):
                self._mark_superseded_locked(pid, cmd.command_id)
            self._pending.clear()
            self._steer_outbox.clear()
            self._queued_next.clear()
            return
        if cmd.kind == "steer":
            # a newer steer replaces an older undelivered steer
            for pid in list(self._pending):
                pcmd = self._commands.get(pid)
                if pcmd is not None and pcmd.kind == "steer":
                    self._mark_superseded_locked(pid, cmd.command_id)
                    self._pending.remove(pid)
            return
        # G1/F5: `resume` deliberately has no branch here. Superseding a
        # pending pause happens only after the resume passes validation (in
        # `_apply_locked`), so a rejected resume never destroys a
        # pending_boundary pause.

    def _mark_superseded_locked(self, old_id: str, by_id: str) -> None:
        old = self._commands.get(old_id)
        if old is None:
            return
        res = self._result_locked(
            old, "superseded", superseded_by=by_id,
            detail=f"superseded by {by_id}")
        self._results[old_id] = res
        if self._persist is not None:
            try:
                self._persist(old, res)
            except Exception:  # noqa: BLE001 - persistence is best-effort
                pass

    def _resume_block_reason_locked(self, cmd: ControlCommand) -> str:
        """Revalidate authority, revision, deadline and budget for a resume."""
        if cmd.revision is not None and self.revision is not None \
                and _revision_key(cmd.revision) != _revision_key(self.revision):
            return "stale revision; the workspace has moved on"
        if self._authority is not None:
            try:
                if not self._authority():
                    return "no authority to resume"
            except Exception:  # noqa: BLE001
                return "authority could not be revalidated"
        if self._deadline is not None:
            try:
                if self._clock() > float(self._deadline):
                    return "resume deadline passed"
            except (TypeError, ValueError):
                pass
        if self._budget_ok is not None:
            try:
                if not self._budget_ok():
                    return "budget exhausted"
            except Exception:  # noqa: BLE001
                return "budget could not be revalidated"
        return ""

    def _route_rejection_locked(self, payload: dict[str, Any]) -> str:
        route = payload.get("route")
        if route is None:
            # allow a payload that itself carries route/model/strategy fields
            if any(k in payload for k in ("available", "authorized",
                                          "unauthorized", "model", "strategy")):
                route = {k: payload.get(k) for k in (
                    "id", "route_id", "name", "model", "strategy",
                    "available", "authorized", "unauthorized", "denied",
                    "allowed", "authorization", "availability") if k in payload}
        ok, reason = validate_route(
            route,
            model=str(payload.get("model") or ""),
            strategy=str(payload.get("strategy") or ""),
            available_routes=(self._available_routes
                              if self._available_routes is not None
                              else payload.get("available_routes")),
            authorized_routes=(self._authorized_routes
                               if self._authorized_routes is not None
                               else payload.get("authorized_routes")),
            unauthorized_routes=(self._unauthorized_routes
                                 if self._unauthorized_routes is not None
                                 else payload.get("unauthorized_routes")),
            route_available=self._route_available,
            route_authorized=self._route_authorized,
            authorize_route=self._authorize_route,
        )
        return "" if ok else reason

    def _approval_stale_reason_locked(self, cmd: ControlCommand,
                                      payload: dict[str, Any]) -> str:
        item: dict[str, Any] = {}
        aid = str(payload.get("approval_id") or payload.get("id") or "").strip()
        if aid and aid in self._approvals:
            item = self._approvals[aid]
        elif payload.get("approval") and isinstance(payload.get("approval"), dict):
            item = payload["approval"]
        # status gate for a registered approval
        status = str(item.get("status") or "pending").lower()
        if item and status not in ("pending", "requested", "open"):
            return f"stale approval: approval is {status}"
        # identity gates (command + approval item + payload)
        sources = (cmd, item, payload)
        for src in sources:
            if not isinstance(src, dict):
                get = lambda k, d=None, _s=src: getattr(_s, k, d)
            else:
                get = lambda k, d=None, _s=src: _s.get(k, d)
            raw_attempt = get("attempt_id", None)
            if raw_attempt is not None:
                try:
                    if int(raw_attempt) < int(self.attempt_id):
                        return "stale approval: attempt moved on"
                except (TypeError, ValueError):
                    return "stale approval: malformed attempt"
            pv = get("plan_version", None)
            if pv is not None:
                try:
                    if int(pv) != int(self._plan_version):
                        return "stale approval: plan changed"
                except (TypeError, ValueError):
                    return "stale approval: malformed plan version"
            cv = get("criteria_version", None)
            if cv is not None:
                try:
                    if int(cv) != int(self._criteria_version):
                        return "stale approval: criteria changed"
                except (TypeError, ValueError):
                    return "stale approval: malformed criteria version"
        # workspace revision equality (stale if it names an older/different rev)
        cur_key = _revision_key(self.revision)
        cur_rank = _revision_rank(self.revision)
        candidates = [cmd.revision, payload.get("revision"),
                      payload.get("workspace_revision")]
        if item:
            candidates.extend([item.get("revision"),
                               item.get("workspace_revision")])
        for raw_rev in candidates:
            if raw_rev is None:
                continue
            norm = _norm_revision(raw_rev)
            if self.revision is None:
                continue
            if _revision_key(norm) != cur_key:
                rank = _revision_rank(norm)
                if rank is not None and cur_rank is not None:
                    if rank != cur_rank:
                        return "stale approval: revision moved on"
                else:
                    return "stale approval: revision moved on"
        return ""

    def _apply_locked(self, cmd: ControlCommand, admit=None) -> ControlResult:
        if cmd.kind == "approve":
            reason = self._approval_stale_reason_locked(cmd, cmd.payload)
            if reason:
                return self._result_locked(cmd, "rejected", detail=reason)
            aid = str(cmd.payload.get("approval_id")
                      or cmd.payload.get("id") or "").strip()
            if aid and aid in self._approvals:
                self._approvals[aid]["status"] = "approved"
                self._approvals[aid]["decision"] = str(
                    cmd.payload.get("decision") or "approved")
                self._approvals[aid]["resolved_at"] = self._clock()
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(),
                detail="approval accepted for the current attempt/revision")

        if cmd.kind == "retry":
            raw_route = cmd.payload.get("route")
            raw_model = str(cmd.payload.get("model") or "").strip()
            raw_strategy = str(cmd.payload.get("strategy") or "").strip()
            if not raw_model and not raw_strategy \
                    and raw_route in (None, "", {}):
                return self._result_locked(
                    cmd, "rejected",
                    detail="explicit retry requires a model or strategy route")
            reason = self._route_rejection_locked(cmd.payload)
            if reason:
                return self._result_locked(cmd, "rejected", detail=reason)
            if self._authority is not None:
                try:
                    if not self._authority():
                        return self._result_locked(
                            cmd, "rejected",
                            detail="unauthorized route: no authority to retry")
                except Exception:  # noqa: BLE001
                    return self._result_locked(
                        cmd, "rejected",
                        detail="unauthorized route: authority could not be "
                               "revalidated")
            # G1/F5: a retry revalidates the run deadline and budget, exactly
            # like a resume -- an expired run must not spawn a new attempt.
            if self._deadline is not None:
                try:
                    if self._clock() > float(self._deadline):
                        return self._result_locked(
                            cmd, "rejected", detail="retry deadline passed")
                except (TypeError, ValueError):
                    pass
            if self._budget_ok is not None:
                try:
                    if not self._budget_ok():
                        return self._result_locked(
                            cmd, "rejected",
                            detail="budget exhausted; retry refused")
                except Exception:  # noqa: BLE001
                    return self._result_locked(
                        cmd, "rejected",
                        detail="budget could not be revalidated")
            if cmd.attempt_id < self.attempt_id:
                return self._result_locked(
                    cmd, "rejected",
                    detail="stale retry: attempt moved on")
            if admit is not None:
                reason = admit(cmd)
                if reason:
                    return self._result_locked(cmd, "rejected", detail=reason)
            route = cmd.payload.get("route")
            model = str(cmd.payload.get("model")
                        or _route_field(route, "model", "") or "")
            strategy = str(cmd.payload.get("strategy")
                           or _route_field(route, "strategy", "") or "")
            parent_attempt = int(self.attempt_id)
            if not any(int(a.get("attempt_id") or 0) == parent_attempt
                       for a in self._attempts):
                self._attempts.append({
                    "attempt_id": parent_attempt,
                    "parent_attempt_id": 0,
                    "root_task_id": self.root_task_id,
                    "model": "",
                    "strategy": "",
                    "route": None,
                    "revision": _norm_revision(cmd.revision),
                    "from_checkpoint": "",
                    "command_id": "",
                    "created_at": self._clock(),
                    "status": "previous",
                    "history_preserved": True,
                })
            new_attempt = parent_attempt + 1
            record = {
                "attempt_id": new_attempt,
                "parent_attempt_id": int(self.attempt_id),
                "root_task_id": self.root_task_id,
                "model": model,
                "strategy": strategy,
                "route": (dict(route) if isinstance(route, dict) else route),
                "revision": _norm_revision(cmd.revision),
                "from_checkpoint": str(
                    cmd.payload.get("from_checkpoint")
                    or cmd.payload.get("checkpoint_id") or ""),
                "command_id": cmd.command_id,
                "created_at": self._clock(),
                "status": "queued",
                "history_preserved": True,
            }
            self._attempts.append(record)
            self._retry_outbox.append(dict(record))
            self.attempt_id = new_attempt
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            res = self._result_locked(
                cmd, "applied", applied_at=self._clock(),
                detail=(f"retry queued as attempt {new_attempt} on "
                        f"{model or 'inherited'}/{strategy or 'inherited'}; "
                        "history preserved"))
            res.attempt_id = new_attempt
            return res

        if cmd.kind == "revise_hunk":
            # WP08: a revision target must be a real, existing hunk id; never
            # fall back to the command id or create an empty history bucket
            # for a hunk that does not exist.
            hunk_id = str(cmd.payload.get("hunk_id")
                          or cmd.payload.get("id") or "").strip()
            if not hunk_id:
                return self._result_locked(
                    cmd, "rejected",
                    detail="Provide an existing hunk id for a hunk revision")
            rows = self._hunks.get(hunk_id, [])
            current = len(rows)
            raw_base = cmd.payload.get("base_revision",
                                       cmd.payload.get("revision",
                                                       cmd.payload.get("expected_revision")))
            if raw_base is not None:
                try:
                    base = int(raw_base)
                except (TypeError, ValueError):
                    return self._result_locked(
                        cmd, "rejected", detail="malformed hunk revision")
                if base < current:
                    return self._result_locked(
                        cmd, "rejected",
                        detail=(f"stale hunk revision: hunk {hunk_id!r} is at "
                                f"revision {current}, not {base}"))
                if base > current:
                    return self._result_locked(
                        cmd, "rejected",
                        detail=(f"unknown hunk revision: hunk {hunk_id!r} is at "
                                f"revision {current}, not {base}"))
            staged: dict[str, Any] = {}
            if self._stage_hunk is not None:
                context = {
                    "command": cmd,
                    "payload": dict(cmd.payload),
                    "hunk_id": hunk_id,
                    "base_revision": (int(raw_base)
                                      if raw_base is not None else None),
                    "current_revision": current,
                    "revisions": [dict(r) for r in rows],
                    "history": {k: [dict(r) for r in v]
                                for k, v in self._hunks.items()},
                    "plane": self,
                }
                try:
                    outcome = self._stage_hunk(context)
                except Exception as exc:  # noqa: BLE001 - fail closed
                    return self._result_locked(
                        cmd, "rejected",
                        detail=f"could not stage hunk revision: {exc}")
                ok = True
                detail = ""
                if isinstance(outcome, tuple) and len(outcome) == 2 \
                        and isinstance(outcome[0], bool):
                    ok, value = outcome
                    if isinstance(value, dict):
                        staged = dict(value)
                        detail = str(value.get("detail") or "")
                    else:
                        detail = str(value or "")
                elif isinstance(outcome, dict):
                    ok = bool(outcome.get("ok", True))
                    staged = dict(outcome)
                    detail = str(outcome.get("detail") or "")
                elif isinstance(outcome, bool):
                    ok = outcome
                elif outcome is None:
                    ok = False
                else:
                    staged = {"value": outcome}
                if not ok:
                    return self._result_locked(
                        cmd, "rejected",
                        detail=detail or "hunk revision was not staged")
            has_revised = ("revised" in cmd.payload
                           or "after" in cmd.payload)
            has_original = ("original" in cmd.payload
                            or "before" in cmd.payload)
            revised = (cmd.payload.get("revised")
                       if "revised" in cmd.payload
                       else cmd.payload.get("after"))
            original = (cmd.payload.get("original")
                        if "original" in cmd.payload
                        else cmd.payload.get("before"))
            entry = {
                "hunk_id": hunk_id,
                "revision": current + 1,
                "base_revision": current,
                "file": str(staged.get("file")
                            or cmd.payload.get("file") or ""),
                "original": str(staged.get("original")
                                if staged.get("original") is not None
                                else (original if has_original and
                                      original is not None else "")),
                "revised": str(staged.get("revised")
                               if staged.get("revised") is not None
                               else (revised if has_revised and
                                     revised is not None else "")),
                "reason": str(cmd.payload.get("reason") or ""),
                "command_id": cmd.command_id,
                "created_at": self._clock(),
            }
            for key in ("review_id", "hunk_index", "staged_revision",
                        "review_revision", "preimage"):
                if staged.get(key) is not None:
                    entry[key] = staged[key]
            rows = self._hunks.setdefault(hunk_id, [])
            rows.append(entry)
            self._hunk_outbox.append(dict(entry))
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(),
                detail=(f"hunk {hunk_id!r} revised to revision "
                        f"{entry['revision']}; prior revisions preserved"))

        if cmd.kind == "branch":
            reason = self._route_rejection_locked(cmd.payload)
            if not reason and admit is not None:
                reason = admit(cmd)
            if reason:
                return self._result_locked(cmd, "rejected", detail=reason)
            checkpoint_id = str(cmd.payload.get("checkpoint_id")
                                or cmd.payload.get("from_checkpoint") or "")
            entry = {
                "branch": str(cmd.payload.get("branch")
                              or cmd.payload.get("branch_name")
                              or cmd.payload.get("name") or ""),
                "checkpoint_id": checkpoint_id,
                "from_turn": str(cmd.payload.get("from_turn_id")
                                 or cmd.payload.get("turn_id") or ""),
                "command_id": cmd.command_id,
                "created_at": self._clock(),
                "history_preserved": True,
            }
            self._queued_next.append({"kind": "branch", **entry})
            self._branch = entry["branch"]
            self._checkpoint = checkpoint_id
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(),
                detail="branch command recorded; history preserved")

        if cmd.kind in ("update_criteria", "update_plan"):
            if cmd.kind == "update_criteria":
                raw_v = cmd.payload.get("version",
                                        cmd.payload.get("criteria_version"))
                if raw_v is None:
                    self._criteria_version += 1
                else:
                    try:
                        new_v = int(raw_v)
                    except (TypeError, ValueError):
                        return self._result_locked(
                            cmd, "rejected", detail="malformed criteria version")
                    if new_v < self._criteria_version:
                        return self._result_locked(
                            cmd, "rejected",
                            detail="stale criteria version")
                    self._criteria_version = new_v
                from .session_store import diff_criteria_state
                criteria = cmd.payload.get("criteria", cmd.payload.get("items", []))
                self._criteria_diff = diff_criteria_state(self._criteria, criteria)
                self._criteria = criteria
                detail = f"criteria version {self._criteria_version} recorded"
            else:
                raw_v = cmd.payload.get("version",
                                        cmd.payload.get("plan_version"))
                if raw_v is None:
                    self._plan_version += 1
                else:
                    try:
                        new_v = int(raw_v)
                    except (TypeError, ValueError):
                        return self._result_locked(
                            cmd, "rejected", detail="malformed plan version")
                    if new_v < self._plan_version:
                        return self._result_locked(
                            cmd, "rejected", detail="stale plan version")
                    self._plan_version = new_v
                detail = f"plan version {self._plan_version} recorded"
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(), detail=detail)

        if cmd.kind == "compare":
            ids = cmd.payload.get("attempts") or cmd.payload.get("attempt_ids") or []
            try:
                a, b = int(ids[0]), int(ids[1])
            except (TypeError, ValueError, IndexError):
                return self._result_locked(
                    cmd, "rejected", detail="compare needs two attempt ids")
            ra = next((item for item in self._attempts
                       if int(item.get("attempt_id")) == a), None)
            rb = next((item for item in self._attempts
                       if int(item.get("attempt_id")) == b), None)
            if ra is None or rb is None:
                return self._result_locked(
                    cmd, "rejected", detail="unknown attempt id")
            diff = {k: {"a": ra.get(k), "b": rb.get(k)}
                    for k in sorted(set(ra) | set(rb))
                    if ra.get(k) != rb.get(k)}
            self._comparison = {
                "kind": "comparison", "attempt_a": a, "attempt_b": b,
                "differences": diff, "command_id": cmd.command_id}
            self._queued_next.append(self._comparison)
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(),
                detail=f"attempts {a} and {b} compared")

        if cmd.kind == "cancel":
            self._cancelled = True
            self._fenced = True
            for pid in list(self._pending):
                self._mark_superseded_locked(pid, cmd.command_id)
            self._pending.clear()
            self._steer_outbox.clear()
            self._queued_next.clear()
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(),
                detail="run fenced; queued work will not start")

        if cmd.kind == "pause":
            if self._in_flight:
                self._pending.append(cmd.command_id)
                return self._result_locked(
                    cmd, "pending_boundary",
                    detail="pauses when the current atomic operation settles")
            self._paused = True
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(), detail="paused")

        if cmd.kind == "resume":
            if not self._paused:
                return self._result_locked(
                    cmd, "rejected", detail="not paused; nothing to resume")
            reason = self._resume_block_reason_locked(cmd)
            if reason:
                return self._result_locked(cmd, "rejected", detail=reason)
            # G1/F5: the resume is accepted -- only now may it supersede a
            # pending pause. A rejected resume above leaves it intact.
            for pid in list(self._pending):
                pcmd = self._commands.get(pid)
                if pcmd is not None and pcmd.kind == "pause":
                    self._mark_superseded_locked(pid, cmd.command_id)
                    self._pending.remove(pid)
            self._paused = False
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(), detail="resumed")

        if cmd.kind == "steer":
            if self._cancelled or self._fenced:
                return self._result_locked(
                    cmd, "rejected", detail="run is cancelled; steering refused")
            note = str(cmd.payload.get("note")
                       or cmd.payload.get("text") or "").strip()
            if self._in_flight or self._paused or not self._safe_step:
                self._pending.append(cmd.command_id)
                return self._result_locked(
                    cmd, "pending_boundary",
                    detail="delivered at the next safe step")
            if note:
                self._steer_outbox.append(note)
            if self._on_apply is not None:
                try:
                    self._on_apply(cmd)
                except Exception:  # noqa: BLE001
                    pass
            return self._result_locked(
                cmd, "applied", applied_at=self._clock(),
                detail="delivered at a safe step")

        # queue_next: never mutates the in-flight turn.
        if self._cancelled or self._fenced:
            return self._result_locked(
                cmd, "rejected",
                detail="run is cancelled; queued work will not start")
        item = dict(cmd.payload)
        item.setdefault("command_id", cmd.command_id)
        self._queued_next.append(item)
        if self._on_apply is not None:
            try:
                self._on_apply(cmd)
            except Exception:  # noqa: BLE001
                pass
        if self._in_flight:
            return self._result_locked(
                cmd, "accepted",
                detail="queued after the current turn; the in-flight turn is "
                       "untouched")
        return self._result_locked(
            cmd, "applied", applied_at=self._clock(),
            detail="queued as the next turn")

    def _flush_locked(self, *, steer: bool = True) -> None:
        """Deliver pending commands whose boundary has been reached."""
        still: list[str] = []
        for cid in self._pending:
            cmd = self._commands.get(cid)
            if cmd is None:
                continue
            if cmd.kind == "steer":
                if not steer:
                    still.append(cid)
                    continue
                if (self._safe_step and not self._paused
                        and not self._cancelled and not self._fenced):
                    note = str(cmd.payload.get("note")
                               or cmd.payload.get("text") or "").strip()
                    if note:
                        self._steer_outbox.append(note)
                    res = self._result_locked(
                        cmd, "applied", applied_at=self._clock(),
                        detail="delivered at a safe step")
                    self._seq += 1
                    res.seq = self._seq
                    self._results[cid] = res
                    # G1/F6: persist the pending -> applied transition so the
                    # durable log never keeps a stale pending_boundary for a
                    # command that has already taken effect.
                    if self._persist is not None:
                        try:
                            self._persist(cmd, res)
                        except Exception:  # noqa: BLE001 - best-effort
                            pass
                    if self._on_apply is not None:
                        try:
                            self._on_apply(cmd)
                        except Exception:  # noqa: BLE001
                            pass
                    continue
            elif cmd.kind == "pause":
                if not self._in_flight:
                    self._paused = True
                    res = self._result_locked(
                        cmd, "applied", applied_at=self._clock(),
                        detail="paused when the atomic operation settled")
                    self._seq += 1
                    res.seq = self._seq
                    self._results[cid] = res
                    # G1/F6: persist the pending -> applied transition (see
                    # the steer branch above).
                    if self._persist is not None:
                        try:
                            self._persist(cmd, res)
                        except Exception:  # noqa: BLE001 - best-effort
                            pass
                    if self._on_apply is not None:
                        try:
                            self._on_apply(cmd)
                        except Exception:  # noqa: BLE001
                            pass
                    continue
            still.append(cid)
        self._pending = still

    def _result_locked(self, cmd: ControlCommand, status: str, *,
                       detail: str = "", applied_at: float | None = None,
                       superseded_by: str = "") -> ControlResult:
        return ControlResult(
            status, cmd.command_id, kind=cmd.kind, detail=detail,
            applied_at=applied_at, superseded_by=superseded_by,
            attempt_id=cmd.attempt_id, revision=cmd.revision, seq=self._seq + 1)

    def _remember_locked(self, cmd: ControlCommand,
                         res: ControlResult) -> ControlResult:
        self._seq += 1
        if not cmd.issued_at:
            cmd.issued_at = self._clock()
        res.seq = self._seq
        if cmd.command_id:
            self._commands[cmd.command_id] = cmd
            self._results[cmd.command_id] = res
            if cmd.command_id not in self._order:
                self._order.append(cmd.command_id)
        if self._persist is not None:
            try:
                self._persist(cmd, res)
            except Exception:  # noqa: BLE001 - persistence is best-effort
                pass
        return res


@dataclass
class ControlInbox:
    """Per-worker binding; an abandoned worker keeps its own fence."""

    plane: ControlPlane
    inbox: queue.Queue
    cancel: threading.Event

    def checkpoint(self):
        """A non-model boundary must not consume steering notes."""
        self.plane.worker_boundary(self.cancel, finishing=True)
        self.plane.begin_atomic()

    def put(self, note):
        self.inbox.put(note)

    def qsize(self):
        with self.plane._lock:
            return (self.inbox.qsize() + len(self.plane._steer_outbox)
                    + sum(self.plane.command(cid).kind == "steer"
                          for cid in self.plane._pending))

    def empty(self):
        return not self.qsize()

    def get_nowait(self):
        if self.inbox.empty():
            for note in self.plane.worker_boundary(self.cancel):
                self.inbox.put(note)
        return self.inbox.get_nowait()


def control_command(data: Any) -> ControlCommand:
    """Coerce a dict/mapping into a :class:`ControlCommand`."""
    return data if isinstance(data, ControlCommand) \
        else ControlCommand.from_dict(data)


def route_rejection_reason(route: Any = None, **kwargs: Any) -> str:
    """Return ``""`` when a route is allowed, else the rejection reason."""
    ok, reason = validate_route(route, **kwargs)
    return "" if ok else reason


check_route = route_rejection_reason


__all__ = [
    "MAX_QUESTIONS", "Steering", "drain", "terminal_question",
    "CONTROL_COMMAND_KINDS", "CONTROL_EXTENDED_KINDS", "CONTROL_RESULTS",
    "UNAVAILABLE_ROUTE_REASON", "UNAUTHORIZED_ROUTE_REASON", "validate_route",
    "route_rejection_reason", "check_route",
    "ControlCommand", "ControlResult", "ControlPlane", "control_command",
]
