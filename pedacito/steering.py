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
                 on_apply: Callable[[ControlCommand], None] | None = None):
        self._lock = threading.RLock()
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

    # -- identity ------------------------------------------------------------
    def set_identity(self, *, root_task_id: str | None = None,
                     attempt_id: int | None = None, revision: Any = None
                     ) -> None:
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

    # -- boundary signals ----------------------------------------------------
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

    def end_atomic(self) -> None:
        """The atomic operation / turn settled: flush pending boundary cmds."""
        with self._lock:
            self._in_flight = False
            self._safe_step = True
            self._flush_locked()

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
    def submit(self, command: ControlCommand | dict[str, Any]) -> ControlResult:
        """Submit one executable command; returns its stable outcome.

        A command marked ``draft`` is routed to the draft store and never
        executed (see :meth:`save_draft` / :meth:`promote`).
        """
        cmd = command if isinstance(command, ControlCommand) \
            else ControlCommand.from_dict(command)
        with self._lock:
            if cmd.draft:
                return self._store_draft_locked(cmd)
            return self._submit_executable_locked(cmd)

    def _submit_executable_locked(self, cmd: ControlCommand) -> ControlResult:
        # 1. unknown kind is refused.
        if cmd.kind not in CONTROL_COMMAND_KINDS:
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
        # 6. supersede older pending commands for the same target.
        self._supersede_pending_locked(cmd)
        # 7. apply.
        res = self._apply_locked(cmd)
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
            return self._result_locked(
                "rejected", cmd, detail=f"unknown command kind {cmd.kind!r}")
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

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "root_task_id": self.root_task_id,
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
        if cmd.kind == "resume":
            # a resume replaces a pending pause
            for pid in list(self._pending):
                pcmd = self._commands.get(pid)
                if pcmd is not None and pcmd.kind == "pause":
                    self._mark_superseded_locked(pid, cmd.command_id)
                    self._pending.remove(pid)
            return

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

    def _apply_locked(self, cmd: ControlCommand) -> ControlResult:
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

    def _flush_locked(self) -> None:
        """Deliver pending commands whose boundary has been reached."""
        still: list[str] = []
        for cid in self._pending:
            cmd = self._commands.get(cid)
            if cmd is None:
                continue
            if cmd.kind == "steer":
                if (self._safe_step and not self._paused
                        and not self._cancelled and not self._fenced):
                    note = str(cmd.payload.get("note")
                               or cmd.payload.get("text") or "").strip()
                    if note:
                        self._steer_outbox.append(note)
                    self._results[cid] = self._result_locked(
                        cmd, "applied", applied_at=self._clock(),
                        detail="delivered at a safe step")
                    if self._on_apply is not None:
                        try:
                            self._on_apply(cmd)
                        except Exception:  # noqa: BLE001
                            pass
                    continue
            elif cmd.kind == "pause":
                if not self._in_flight:
                    self._paused = True
                    self._results[cid] = self._result_locked(
                        cmd, "applied", applied_at=self._clock(),
                        detail="paused when the atomic operation settled")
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


def control_command(data: Any) -> ControlCommand:
    """Coerce a dict/mapping into a :class:`ControlCommand`."""
    return data if isinstance(data, ControlCommand) \
        else ControlCommand.from_dict(data)


__all__ = [
    "MAX_QUESTIONS", "Steering", "drain", "terminal_question",
    "CONTROL_COMMAND_KINDS", "CONTROL_RESULTS",
    "ControlCommand", "ControlResult", "ControlPlane", "control_command",
]
