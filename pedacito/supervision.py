"""Deterministic unattended supervision (WP-9612).

    from . import supervision

    engine = supervision.SupervisionEngine(
        state_dir="/var/lib/pedacito/supervision",
        decide=my_decision_callback,          # only woken on new evidence
        task="campaign wp-9612",
    )
    engine.register_timer(supervision.TimerSpec("ci-poll", 3600, "poll CI"))
    result = engine.ingest(supervision.Event("ci_status", {"check": "ci", "status": "pending"}))
    report = engine.recover()                 # after a restart
    rows   = engine.history()                 # full history, retrievable on demand

The engine processes routine timers, dependency changes, worker results and CI
status **deterministically**: with an injectable clock, explicit ``event_id``
dedup plus consecutive-state comparison per scope, repeated identical polls
never reach the model, while real transitions (``failure -> success ->
failure``, dependency ``1.0 -> 1.1 -> 1.0``) wake exactly once each.  State
is written ahead of every model wake, so a crash mid-wake loses no ingested
event and no pending obligation; persistence refuses symlinks, uses unique
``O_NOFOLLOW`` temp files with ``fsync`` + ``0o600`` permissions, and
quarantines a corrupt state file instead of crashing startup.

When evidence *is* actionable the engine resumes a model with a **compact**
wake state -- task summary, changed obligations, bounded changed-evidence
digests and relevant failures -- plus a ``history_ref`` so the full append-only
event log stays retrievable on demand without inflating the wake.

State (seen fingerprints, obligation ledger, full event history, timer
windows, wake log) is persisted atomically under ``state_dir`` so an
interruption/restart preserves every pending obligation: ``recover()``
re-arms all pending obligations and reports zero lost obligations when the
persisted evidence is intact. An in-process prefix cache simulates KV-cache
reuse across wakes; ``drop_cache()`` forces cache loss (a restart always starts
cold, because the cache is deliberately not persisted).

No network call, no randomness and no wall-clock dependency: everything is
driven by the injected clock and the ingested events.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Callable, Iterable

__all__ = [
    "Event",
    "TimerSpec",
    "Obligation",
    "WakeState",
    "IngestResult",
    "RecoveryReport",
    "SupervisionEngine",
    "FAILING_STATUSES",
    "PENDING_STATUSES",
    "SUCCESS_STATUSES",
    "default_token_estimator",
    # WP-9902 Part B: attention-preserving supervision.
    "OBSERVE_MODE",
    "ACTIVE_MODE",
    "NOTIFICATION_CATEGORIES",
    "ACTIONABLE_RESULT",
    "BLOCKING_JUDGMENT",
    "HARD_STOP",
    "ROUTINE_PROGRESS",
    "notification_category",
    "classify_notification",
    "should_notify",
    "observation_state_dir",
    "observe_store_path",
    "trigger_mode",
    "set_trigger_mode",
    "promote_trigger",
    "promote",
    "observe_trigger",
    "record_observe",
    "observe_log",
    "supervision_status",
    "clear_observe_log",
    "chain_of_recall",
    "compact_summary",
    "make_pointer",
    "ObserveStore",
    "SILENCE_BY_DEFAULT",
    "classify_notification_event",
]

FAILING_STATUSES = frozenset(
    {"failure", "failed", "error", "errored", "timed_out", "timeout"}
)
PENDING_STATUSES = frozenset(
    {"pending", "queued", "in_progress", "running", "waiting", "scheduled"}
)
SUCCESS_STATUSES = frozenset({"success", "passed", "ok", "completed", "fixed"})

# Keys that vary between equivalent polls/ticks and must not defeat
# fingerprint deduplication (a repeated CI poll is the same evidence).
_VOLATILE_KEYS = frozenset(
    {
        "fired_at",
        "occurred_at",
        "received_at",
        "now",
        "timestamp",
        "ts",
        "poll",
        "poll_count",
        "tick",
        "seq",
    }
)

_MAX_SUMMARY_STR = 160
_MAX_PAYLOAD_ITEMS = 8
_MAX_COMPACT_DEPTH = 3
_MAX_WAKE_BYTES = 4096
_SAVE_RETRIES = 3
_STATE_FILE_MODE = 0o600


def default_token_estimator(text: str) -> int:
    """Deterministic ~4-char-per-token estimator used for cost simulation."""
    if not text:
        return 0
    return max(1, len(text) // 4)


@dataclass(frozen=True)
class Event:
    """One observed signal: timer fire, dependency change, worker result, CI
    status poll, or any custom kind.  ``event_id`` (when given) is an explicit
    dedup key that survives payload jitter; otherwise the canonical
    fingerprint (kind + volatile-stripped payload) is used."""

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str | None = None
    occurred_at: float | None = None


@dataclass(frozen=True)
class TimerSpec:
    """A routine timer the supervisor fires deterministically on ``tick``."""

    timer_id: str
    interval_seconds: float
    task: str = ""
    actionable: bool = False
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class Obligation:
    """A pending duty tracked across restarts.  Survives interruption until a
    model decision explicitly resolves it (or ``resolve()`` is called)."""

    obligation_id: str
    kind: str
    key: str
    status: str = "pending"  # pending | resolved
    summary: str = ""
    last_fingerprint: str = ""
    wake_count: int = 0
    last_outcome: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class WakeState:
    """Compact task state handed to the model on a decision wake.  Carries
    changed evidence digests and relevant failures -- never the full history;
    ``history_ref`` points at the retrievable append-only log.

    Field order in :meth:`to_compact_dict` puts the stable fields (``task``,
    ``constraints``, ``obligations``) **before** the volatile ones
    (``changed_evidence``) so prefix caching reuses the stable prefix across
    wakes."""

    wake_id: str
    generated_at: float
    task: str
    constraints: dict[str, Any] = field(default_factory=dict)
    obligations: list[dict[str, Any]] = field(default_factory=list)
    changed_evidence: list[dict[str, Any]] = field(default_factory=list)
    relevant_failures: list[dict[str, Any]] = field(default_factory=list)
    history_ref: dict[str, Any] = field(default_factory=dict)

    def to_compact_dict(self) -> dict[str, Any]:
        # Stable fields first, volatile fields last (prefix-cache friendly).
        return {
            "task": self.task,
            "constraints": self.constraints,
            "obligations": self.obligations,
            "history_ref": self.history_ref,
            "wake_id": self.wake_id,
            "generated_at": self.generated_at,
            "relevant_failures": self.relevant_failures,
            "changed_evidence": self.changed_evidence,
        }


@dataclass
class IngestResult:
    ingested: int = 0
    deduplicated: int = 0
    actionable: int = 0
    wakes: int = 0
    decisions: list[dict[str, Any]] = field(default_factory=list)
    obligations: list[str] = field(default_factory=list)


@dataclass
class RecoveryReport:
    state_dir: str
    status: str = "ok"
    events_loaded: int = 0
    obligations_total: int = 0
    pending: list[str] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)
    rearmed: int = 0
    lost_obligations: int = 0
    note: str = ""


def _truncate(text: str) -> str:
    if len(text) > _MAX_SUMMARY_STR:
        return text[:_MAX_SUMMARY_STR] + "…"
    return text


def _bound_value(value: Any, depth: int) -> Any:
    """Recursively bound a payload value: strings truncated, nested dicts and
    list items bounded by count/depth so a wake can never carry an unbounded
    blob."""
    if isinstance(value, str):
        return _truncate(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= _MAX_COMPACT_DEPTH:
        return _truncate(str(value))
    if isinstance(value, dict):
        return _compact_payload(value, depth=depth)
    if isinstance(value, (list, tuple, set)):
        seq = list(value)
        out = [_bound_value(item, depth + 1) for item in seq[:_MAX_PAYLOAD_ITEMS]]
        if len(seq) > _MAX_PAYLOAD_ITEMS:
            out.append(f"... {len(seq) - _MAX_PAYLOAD_ITEMS} more")
        return out
    return _truncate(str(value))


def _compact_payload(payload: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    """Bounded, insertion-order-deterministic view of a payload for the
    compact wake state: keys are sorted before slicing, nested structures are
    bounded recursively, and the field count is capped."""
    if not isinstance(payload, dict):
        return {"value": _bound_value(payload, depth)}
    items = sorted(payload.items(), key=lambda kv: str(kv[0]))
    out: dict[str, Any] = {}
    for idx, (key, value) in enumerate(items):
        if idx >= _MAX_PAYLOAD_ITEMS:
            out["..."] = f"{len(items) - _MAX_PAYLOAD_ITEMS} more field(s)"
            break
        out[_truncate(str(key))] = _bound_value(value, depth + 1)
    return out


class SupervisionEngine:
    """Deterministic unattended supervision loop (WP-9612).

    Parameters
    ----------
    state_dir:
        Directory for the atomic persisted state.  ``None`` keeps everything
        in memory (still deterministic, but nothing survives a restart).
    clock:
        Injectable time source ``() -> float``; keeps runs reproducible.
    decide:
        Model-resume callback ``decide(wake: WakeState) -> str | dict``.  It is
        invoked **only** on new actionable evidence.  A returned ``"resolved"``
        (or ``{"outcome": "resolved"}``) resolves the obligations in the wake;
        any other outcome keeps them pending so recovery re-arms them.
    token_estimator / cost_per_token:
        Deterministic simulation knobs for the acceptance metrics (input tokens
        per wake, simulated coordinator cost).
    constraints:
        Stable constraint summary carried in every wake state (prefix-cache
        friendly stable prefix).
    """

    STATE_FILENAME = "supervision_state.json"
    STATE_VERSION = 1

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        clock: Callable[[], float] = time.time,
        decide: Callable[[WakeState], Any] | None = None,
        token_estimator: Callable[[str], int] = default_token_estimator,
        cost_per_token: float = 0.0,
        task: str = "",
        constraints: dict[str, Any] | None = None,
    ) -> None:
        self._clock = clock
        self._decide = decide
        self._token_estimator = token_estimator
        self._cost_per_token = float(cost_per_token)
        self.task = task
        self.constraints: dict[str, Any] = dict(constraints or {})
        self._state_dir = Path(state_dir) if state_dir else None

        self._seen: dict[str, dict[str, Any]] = {}
        # Consecutive-state dedup ledgers (finding WP-9612 R1.5): a scope's
        # last seen state/fingerprint.  Identical consecutive evidence is a
        # duplicate; a changed state (e.g. failure -> success -> failure) is
        # new evidence even when its fingerprint was seen before.
        self._last_state: dict[str, str] = {}
        self._last_fp: dict[str, str] = {}
        self._last_status: dict[str, dict[str, Any]] = {}
        self._obligations: dict[str, Obligation] = {}
        self._events: list[dict[str, Any]] = []
        self._timers: dict[str, TimerSpec] = {}
        self._timer_windows: dict[str, int] = {}
        self._wakes: list[dict[str, Any]] = []
        self._load_error: str = ""
        self._counters = {
            "ingested": 0,
            "deduplicated": 0,
            "actionable": 0,
            "model_calls": 0,
            "input_tokens_total": 0,
            "cached_tokens_total": 0,
            "new_tokens_total": 0,
        }
        # Prefix cache (KV-cache simulation).  Deliberately NOT persisted: a
        # restart is a cold cache.
        self._last_compact: str | None = None

        if self._state_dir is not None:
            self._load()

    # ------------------------------------------------------------------ #
    # public API                                                          #
    # ------------------------------------------------------------------ #
    def register_timer(self, spec: TimerSpec) -> None:
        if spec.interval_seconds <= 0:
            raise ValueError("timer interval_seconds must be > 0")
        self._timers[spec.timer_id] = spec
        self._save()

    def ingest(
        self, events: Event | Iterable[Event], now: float | None = None
    ) -> IngestResult:
        """Process events deterministically.  Returns an ``IngestResult``; a
        model wake is raised at most once per call and only when at least one
        event is new *and* actionable.  ``now`` overrides the clock so callers
        (e.g. ``tick``) can pass an explicit timestamp through."""
        if isinstance(events, Event):
            events = [events]
        result = IngestResult()
        actionable_items: list[dict[str, Any]] = []
        now = self._clock() if now is None else float(now)

        for event in events:
            result.ingested += 1
            self._counters["ingested"] += 1
            dedup_key = self._dedup_key(event, now)
            fingerprint = self._fingerprint(event)
            assessment = self._assess(event, now)
            state_key = self._state_key(event)

            duplicate = self._is_duplicate(event, dedup_key, fingerprint,
                                           assessment, state_key)
            if duplicate:
                self._touch_seen(event, dedup_key, now)
                result.deduplicated += 1
                self._counters["deduplicated"] += 1
                self._record_event(event, now, fingerprint, dedup_key,
                                   duplicate=True, actionable=False)
                continue

            record = {
                "first_seen": now,
                "last_seen": now,
                "count": 1,
                "kind": event.kind,
            }
            self._seen[dedup_key] = record
            # Bookkeeping entry only: recover() verifies pending obligations
            # against this ledger.  It is deliberately never consulted for
            # dedup decisions (no permanent fingerprint blacklist).
            self._seen.setdefault(f"fp:{fingerprint}", dict(record))
            # `assessment` above was computed against the *previous* tracked
            # state, which is exactly what the policy needs; _remember_state
            # now advances the baseline.
            self._remember_state(event, fingerprint, assessment, state_key, now)

            if assessment["actionable"]:
                result.actionable += 1
                self._counters["actionable"] += 1
                obligation = self._upsert_obligation(event, assessment, now)
                result.obligations.append(obligation.obligation_id)
                actionable_items.append(
                    {
                        "event": event,
                        "fingerprint": fingerprint,
                        "assessment": assessment,
                        "obligation_id": obligation.obligation_id,
                    }
                )
            self._record_event(event, now, fingerprint, dedup_key,
                               duplicate=False,
                               actionable=assessment["actionable"],
                               obligation_id=(
                                   actionable_items[-1]["obligation_id"]
                                   if assessment["actionable"] and actionable_items
                                   else None
                               ))

        if actionable_items:
            wake = self._build_wake(actionable_items, now)
            result.wakes += 1
            # Write-ahead checkpoint (finding WP-9612 R1.2): every ingested
            # event and every pending obligation is safely on disk BEFORE the
            # model runs, so a crash/KeyboardInterrupt mid-wake loses nothing.
            self._save()
            decision = self._invoke_model(wake, actionable_items, now)
            result.decisions.append(decision)
            self._apply_decision(decision, wake, now)

        self._save()
        return result

    def _is_duplicate(
        self,
        event: Event,
        dedup_key: str,
        fingerprint: str,
        assessment: dict[str, Any],
        state_key: tuple[str, str, str] | None,
    ) -> bool:
        """Duplicate iff the explicit event_id / timer window was seen, or the
        event repeats the *consecutive* last state/fingerprint for its scope.
        Content fingerprints are bookkeeping only (recovery verification),
        never a permanent blacklist: failure -> success -> failure and
        1.0 -> 1.1 -> 1.0 transitions stay actionable."""
        if event.event_id or event.kind == "timer":
            if dedup_key in self._seen:
                return True
        if state_key is not None:
            scope_key, _, _ = state_key
            return self._last_state.get(scope_key) == self._dump_state(state_key)
        fp_scope = self._scope_key(assessment["scope"])
        return self._last_fp.get(fp_scope) == fingerprint

    def _touch_seen(self, event: Event, dedup_key: str, now: float) -> None:
        entry = self._seen.get(dedup_key)
        if entry is None:
            entry = {"first_seen": now, "count": 0, "kind": event.kind}
            self._seen[dedup_key] = entry
        entry["count"] += 1
        entry["last_seen"] = now

    def _remember_state(
        self,
        event: Event,
        fingerprint: str,
        assessment: dict[str, Any],
        state_key: tuple[str, str, str] | None,
        now: float,
    ) -> None:
        if state_key is not None:
            scope_key, _, _ = state_key
            self._last_state[scope_key] = self._dump_state(state_key)
        else:
            self._last_fp[self._scope_key(assessment["scope"])] = fingerprint
        # Baseline tracking happens for every fresh event (even when it is
        # not actionable) so later transitions are detected correctly.
        self._track_status(assessment)

    def tick(self, now: float | None = None) -> IngestResult:
        """Fire every due routine timer (at most once per interval window) and
        process the resulting events.  Unchanged/no-op timers never reach the
        model."""
        now = self._clock() if now is None else float(now)
        fired: list[Event] = []
        for spec in self._timers.values():
            window = int(now // spec.interval_seconds)
            last_window = self._timer_windows.get(spec.timer_id)
            if last_window is not None and window == last_window:
                continue  # same window: duplicate fire, deduplicated away
            self._timer_windows[spec.timer_id] = window
            payload = dict(spec.payload)
            payload.update(
                {
                    "timer_id": spec.timer_id,
                    "task": spec.task,
                    "actionable": spec.actionable,
                    "window": window,
                    "fired_at": now,
                }
            )
            fired.append(Event(kind="timer", payload=payload,
                               occurred_at=now))
        if not fired:
            return IngestResult()
        return self.ingest(fired, now=now)

    def recover(self) -> RecoveryReport:
        """Re-arm every pending obligation after an interruption/restart.

        A pending obligation counts as lost only when its evidence fingerprint
        is no longer present in the seen ledger; with intact state that is
        never the case, so ``lost_obligations`` stays 0.  A corrupt/quarantined
        state file is reported explicitly (``status="degraded"``) instead of
        crashing startup."""
        pending = [o for o in self._obligations.values() if o.status == "pending"]
        resolved = [o for o in self._obligations.values() if o.status != "pending"]
        lost = [
            o for o in pending
            if o.last_fingerprint not in self._seen
            and f"fp:{o.last_fingerprint}" not in self._seen
        ]
        status = "ok"
        note = ""
        if lost:
            status = "degraded"
            note = f"{len(lost)} pending obligation(s) lost their evidence"
        if self._load_error:
            status = "degraded"
            note = (note + "; " if note else "") + self._load_error
        return RecoveryReport(
            state_dir=str(self._state_dir) if self._state_dir else "",
            status=status,
            events_loaded=len(self._events),
            obligations_total=len(self._obligations),
            pending=[o.obligation_id for o in pending],
            resolved=[o.obligation_id for o in resolved],
            rearmed=max(0, len(pending) - len(lost)),
            lost_obligations=len(lost),
            note=note,
        )

    def pending_obligations(self) -> list[Obligation]:
        return [o for o in self._obligations.values() if o.status == "pending"]

    def resolve(self, obligation_id: str, outcome: str = "resolved") -> bool:
        obligation = self._obligations.get(obligation_id)
        if obligation is None:
            return False
        obligation.status = "resolved"
        obligation.last_outcome = outcome
        obligation.updated_at = self._clock()
        self._save()
        return True

    def history(
        self,
        obligation_id: str | None = None,
        kind: str | None = None,
        include_duplicates: bool = True,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Full append-only history, retrievable on demand (duplicates and
        non-actionable events included by default)."""
        rows = self._events
        if obligation_id is not None:
            rows = [r for r in rows if r.get("obligation_id") == obligation_id]
        if kind is not None:
            rows = [r for r in rows if r["kind"] == kind]
        if not include_duplicates:
            rows = [r for r in rows if not r["duplicate"]]
        if limit is not None:
            rows = rows[-limit:]
        return [dict(r) for r in rows]

    def wake_log(self) -> list[dict[str, Any]]:
        return [dict(w) for w in self._wakes]

    def drop_cache(self) -> None:
        """Force cache loss: the next wake is billed in full (no prefix reuse)."""
        self._last_compact = None

    def metrics(self) -> dict[str, Any]:
        pending = sum(1 for o in self._obligations.values() if o.status == "pending")
        resolved = len(self._obligations) - pending
        new_tokens = self._counters["new_tokens_total"]
        return {
            "events_ingested": self._counters["ingested"],
            "events_deduplicated": self._counters["deduplicated"],
            "actionable_events": self._counters["actionable"],
            "model_calls": self._counters["model_calls"],
            "wakes": len(self._wakes),
            "input_tokens_per_wake": [w["input_tokens"] for w in self._wakes],
            "input_tokens_total": self._counters["input_tokens_total"],
            "cached_tokens_total": self._counters["cached_tokens_total"],
            "new_tokens_total": new_tokens,
            "estimated_cost": new_tokens * self._cost_per_token,
            "obligations_pending": pending,
            "obligations_resolved": resolved,
        }

    # ------------------------------------------------------------------ #
    # determinism core                                                    #
    # ------------------------------------------------------------------ #
    def _fingerprint(self, event: Event) -> str:
        body = {
            k: v for k, v in (event.payload or {}).items()
            if k not in _VOLATILE_KEYS
        }
        canonical = json.dumps(body, sort_keys=True, default=str)
        return hashlib.sha256(
            f"{event.kind}\x00{canonical}".encode("utf-8")
        ).hexdigest()

    def _dedup_key(self, event: Event, now: float) -> str:
        if event.event_id:
            return f"id:{event.event_id}"
        if event.kind == "timer":
            # A timer fire is unique per (timer, interval window): repeated
            # polls inside one window collapse, the next window is new
            # evidence.  The window rides on the event itself so the key is
            # independent of when the engine happens to process it.
            timer_id = str(event.payload.get("timer_id") or "timer")
            window = event.payload.get("window")
            if window is None:
                interval = float(
                    event.payload.get("interval_seconds")
                    or self._timers.get(timer_id, TimerSpec("t", 1)).interval_seconds
                )
                window = int(now // interval) if interval > 0 else 0
            return f"timer:{timer_id}:{window}"
        return f"fp:{self._fingerprint(event)}"

    def _state_key(self, event: Event) -> tuple[str, str, str] | None:
        """Tracked-state identity for consecutive-state deduplication:
        ``(scope_key, field, value)``.  CI polls dedup on status and
        dependencies on version, so repeated identical polls collapse while
        real transitions (failure -> success -> failure, 1.0 -> 1.1 -> 1.0)
        stay new evidence."""
        kind = event.kind
        payload = event.payload or {}
        if kind == "ci_status":
            check = str(payload.get("check") or payload.get("name") or "ci")
            status = str(payload.get("status") or "").lower()
            return (self._scope_key(("ci", check)), "status", status)
        if kind == "dependency":
            name = str(payload.get("name") or payload.get("package") or "dependency")
            version = str(payload.get("version") or payload.get("status") or "")
            return (self._scope_key(("dep", name)), "version", version)
        return None

    @staticmethod
    def _dump_state(state_key: tuple[str, str, str]) -> str:
        return json.dumps(list(state_key))

    def _assess(self, event: Event, now: float) -> dict[str, Any]:
        """Actionability policy.  Returns a dict with ``actionable``, ``scope``,
        ``summary``, ``changed``, ``status`` and the ``tracked`` field name
        used by :meth:`_track_status` (``"status"`` for CI, ``"version"`` for
        dependencies -- the same key :meth:`_assess` reads back)."""
        kind = event.kind
        payload = event.payload or {}

        if kind == "ci_status":
            check = str(payload.get("check") or payload.get("name") or "ci")
            status = str(payload.get("status") or "").lower()
            scope = ("ci", check)
            last = self._last_status.get(self._scope_key(scope))
            if last is None:
                # First observation is evidence only for a real outcome
                # (failure/success); a plain pending poll is just the baseline.
                actionable = status in FAILING_STATUSES or status in SUCCESS_STATUSES
            else:
                prev = last.get("status")
                # Any transition into/out of a failure or success is evidence
                # (regression failure -> success -> failure wakes again); a
                # pending re-run is quiet bookkeeping, not a decision wake.
                actionable = status != prev and (
                    status in FAILING_STATUSES or status in SUCCESS_STATUSES
                )
            changed = None if last is None else {"status": [last.get("status"), status]}
            summary = f"CI {check}: {status}"
            return {"actionable": actionable, "scope": scope, "summary": summary,
                    "changed": changed, "status": status, "tracked": "status"}

        if kind == "dependency":
            name = str(payload.get("name") or payload.get("package") or "dependency")
            scope = ("dep", name)
            version = str(payload.get("version") or payload.get("status") or "")
            last = self._last_status.get(self._scope_key(scope))
            if last is None:
                actionable = bool(payload.get("actionable", True))
            else:
                actionable = version != last.get("version")
            changed = None if last is None else {"version": [last.get("version"), version]}
            summary = f"dependency {name}: {version}"
            return {"actionable": actionable, "scope": scope, "summary": summary,
                    "changed": changed, "status": version, "tracked": "version"}

        if kind == "worker_result":
            agent = str(payload.get("agent") or payload.get("worker") or "worker")
            scope = ("worker", agent)
            task = str(payload.get("task") or "")
            summary = f"worker {agent}" + (f" task {task}" if task else "")
            return {"actionable": True, "scope": scope, "summary": summary,
                    "changed": None, "status": str(payload.get("result") or ""),
                    "tracked": None}

        if kind == "timer":
            timer_id = str(payload.get("timer_id") or "timer")
            scope = ("timer", timer_id)
            summary = f"timer {timer_id}" + (
                f" ({payload.get('task')})" if payload.get("task") else ""
            )
            return {"actionable": bool(payload.get("actionable", False)),
                    "scope": scope, "summary": summary, "changed": None,
                    "status": "fired", "tracked": None}

        # Unknown kinds: explicit opt-in/opt-out via payload["actionable"].
        key = str(payload.get("key") or kind)
        return {"actionable": bool(payload.get("actionable", True)),
                "scope": (kind, key), "summary": f"{kind} {key}",
                "changed": None, "status": "", "tracked": None}

    def _scope_key(self, scope: tuple[str, str]) -> str:
        return "::".join(scope)

    def _track_status(self, assessment: dict[str, Any]) -> None:
        tracked = assessment.get("tracked")
        if not tracked:
            return
        scope_key = self._scope_key(assessment["scope"])
        entry = self._last_status.get(scope_key) or {}
        # Store under the same field name _assess reads back ("status" for
        # CI, "version" for dependencies) -- no key mismatch.
        entry[tracked] = assessment["status"]
        self._last_status[scope_key] = entry

    def _upsert_obligation(
        self, event: Event, assessment: dict[str, Any], now: float
    ) -> Obligation:
        scope = assessment["scope"]
        scope_key = self._scope_key(scope)
        obligation_id = hashlib.sha256(scope_key.encode("utf-8")).hexdigest()[:16]
        obligation = self._obligations.get(obligation_id)
        if obligation is None:
            obligation = Obligation(
                obligation_id=obligation_id,
                kind=event.kind,
                key=scope_key,
                created_at=now,
            )
            self._obligations[obligation_id] = obligation
        elif obligation.status == "resolved":
            # New actionable evidence reopens a resolved obligation so it
            # stays pending (and recoverable) across restarts.
            obligation.status = "pending"
            obligation.last_outcome = ""
        obligation.summary = assessment["summary"]
        obligation.last_fingerprint = self._fingerprint(event)
        obligation.updated_at = now
        return obligation

    def _build_wake(
        self, items: list[dict[str, Any]], now: float
    ) -> WakeState:
        fingerprints = sorted(item["fingerprint"] for item in items)
        wake_id = hashlib.sha256(
            ("\x00".join(fingerprints) + f"\x00{now}").encode("utf-8")
        ).hexdigest()[:12]

        changed_evidence: list[dict[str, Any]] = []
        relevant_failures: list[dict[str, Any]] = []
        obligation_ids: list[str] = []
        byte_budget = _MAX_WAKE_BYTES
        for item in items:
            event = item["event"]
            assessment = item["assessment"]
            evidence = {
                "changed": assessment["changed"],
                "fingerprint": item["fingerprint"][:12],
                "kind": event.kind,
                "payload": _compact_payload(event.payload or {}),
                "summary": _truncate(assessment["summary"]),
            }
            size = len(json.dumps(evidence, default=str))
            if size > byte_budget and evidence["payload"]:
                # Total wake byte bound: drop the payload detail (history
                # keeps the full copy) rather than exceed the budget.
                evidence["payload"] = {"...": "truncated: wake byte budget"}
                size = len(json.dumps(evidence, default=str))
            byte_budget = max(0, byte_budget - size)
            changed_evidence.append(evidence)
            status = str((event.payload or {}).get("status") or "").lower()
            if status in FAILING_STATUSES or assessment["status"] in FAILING_STATUSES:
                relevant_failures.append(
                    {"fingerprint": item["fingerprint"][:12],
                     "kind": event.kind,
                     "summary": _truncate(assessment["summary"])}
                )
            obligation_ids.append(item["obligation_id"])

        # Deduplicate obligation ids so wake.obligations never repeats one.
        unique_ids = list(dict.fromkeys(obligation_ids))
        obligations = []
        for oid in unique_ids:
            obligation = self._obligations[oid]
            obligations.append(
                {
                    "id": obligation.obligation_id,
                    "kind": obligation.kind,
                    "key": obligation.key,
                    "status": obligation.status,
                    "summary": obligation.summary,
                    "wake_count": obligation.wake_count,
                }
            )

        history_ref = {
            "history_events_total": len(self._events),
            "obligation_ids": unique_ids,
            "retrievable_on_demand": True,
        }
        return WakeState(
            wake_id=wake_id,
            generated_at=now,
            task=self.task,
            constraints=self.constraints,
            obligations=obligations,
            changed_evidence=changed_evidence,
            relevant_failures=relevant_failures,
            history_ref=history_ref,
        )

    def _invoke_model(
        self,
        wake: WakeState,
        items: list[dict[str, Any]],
        now: float,
    ) -> dict[str, Any]:
        self._counters["model_calls"] += 1

        # Serialize WITHOUT sort_keys: to_compact_dict lays out stable fields
        # first (task, constraints, obligations) and volatile fields last
        # (changed_evidence) so the prefix cache reuses the stable prefix.
        compact = json.dumps(wake.to_compact_dict(), default=str)
        input_tokens = self._token_estimator(compact)
        cached_tokens = 0
        if self._last_compact is not None:
            prefix_len = 0
            limit = min(len(self._last_compact), len(compact))
            while prefix_len < limit and self._last_compact[prefix_len] == compact[prefix_len]:
                prefix_len += 1
            if prefix_len:
                cached_tokens = self._token_estimator(self._last_compact[:prefix_len])
        new_tokens = max(0, input_tokens - cached_tokens)
        self._last_compact = compact
        self._counters["input_tokens_total"] += input_tokens
        self._counters["cached_tokens_total"] += cached_tokens
        self._counters["new_tokens_total"] += new_tokens

        if self._decide is None:
            decision: dict[str, Any] = {"outcome": "ack"}
        else:
            try:
                raw = self._decide(wake)
                decision = {"outcome": raw} if isinstance(raw, str) else dict(raw or {})
            except Exception as exc:  # keep obligations recoverable
                decision = {"outcome": "error", "error": f"{type(exc).__name__}: {exc}"}

        for item in items:
            obligation = self._obligations[item["obligation_id"]]
            obligation.wake_count += 1
            obligation.updated_at = now

        wake_record = {
            "wake_id": wake.wake_id,
            "at": now,
            "obligations": list(dict.fromkeys(item["obligation_id"] for item in items)),
            "fingerprints": [item["fingerprint"] for item in items],
            "input_tokens": input_tokens,
            "cached_tokens": cached_tokens,
            "new_tokens": new_tokens,
            "outcome": decision.get("outcome", ""),
        }
        self._wakes.append(wake_record)
        return decision

    def _apply_decision(
        self, decision: dict[str, Any], wake: WakeState, now: float
    ) -> None:
        outcome = str(decision.get("outcome") or "ack")
        per_obligation = decision.get("outcomes") or {}
        for entry in wake.obligations:
            obligation = self._obligations.get(entry["id"])
            if obligation is None:
                continue
            obligation_outcome = str(per_obligation.get(entry["id"], outcome))
            obligation.last_outcome = obligation_outcome
            if obligation_outcome == "resolved":
                obligation.status = "resolved"
            # Anything else (ack/defer/retry/error) stays pending so a restart
            # re-arms it -- zero lost obligations.

    def _record_event(
        self,
        event: Event,
        now: float,
        fingerprint: str,
        dedup_key: str,
        *,
        duplicate: bool,
        actionable: bool,
        obligation_id: str | None = None,
    ) -> None:
        self._events.append(
            {
                "seq": len(self._events),
                "at": event.occurred_at if event.occurred_at is not None else now,
                "kind": event.kind,
                "payload": dict(event.payload or {}),
                "fingerprint": fingerprint,
                "dedup_key": dedup_key,
                "duplicate": duplicate,
                "actionable": actionable,
                "obligation_id": obligation_id,
            }
        )

    # ------------------------------------------------------------------ #
    # persistence                                                         #
    # ------------------------------------------------------------------ #
    def _state_path(self) -> Path:
        assert self._state_dir is not None
        return self._state_dir / self.STATE_FILENAME

    def _refuse_symlinks(self) -> None:
        """Refuse symlinked state_dir / state file (defense in depth: never
        write through a redirected path)."""
        assert self._state_dir is not None
        if self._state_dir.is_symlink():
            raise ValueError(
                f"refusing symlinked supervision state_dir: {self._state_dir}"
            )
        path = self._state_path()
        if path.exists() and path.is_symlink():
            raise ValueError(
                f"refusing symlinked supervision state file: {path}"
            )

    def _save(self) -> None:
        if self._state_dir is None:
            return
        self._refuse_symlinks()
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._refuse_symlinks()
        path = self._state_path()
        data = json.dumps(
            {
                "version": self.STATE_VERSION,
                "task": self.task,
                "constraints": self.constraints,
                "seen": self._seen,
                "last_state": self._last_state,
                "last_fp": self._last_fp,
                "last_status": self._last_status,
                "obligations": [asdict(o) for o in self._obligations.values()],
                "events": self._events,
                "timers": [asdict(t) for t in self._timers.values()],
                "timer_windows": self._timer_windows,
                "wakes": self._wakes,
                "counters": self._counters,
            },
            sort_keys=True,
            default=str,
        ).encode("utf-8")

        # Unique temp name (PID + UUID) opened O_EXCL|O_NOFOLLOW with 0o600,
        # fsynced before the atomic replace, with bounded retry for transient
        # sharing errors (e.g. Windows file locking).
        last_error: OSError | None = None
        for _attempt in range(_SAVE_RETRIES):
            tmp = path.with_name(
                f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            try:
                fd = os.open(
                    tmp,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0),
                    _STATE_FILE_MODE,
                )
                try:
                    os.write(fd, data)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.chmod(tmp, _STATE_FILE_MODE)
                os.replace(tmp, path)
                last_error = None
                break
            except OSError as exc:
                last_error = exc
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        if last_error is not None:
            raise last_error
        # Best-effort directory fsync so the rename itself is durable.
        try:
            dir_fd = os.open(self._state_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass

    def _quarantine(self, path: Path) -> str:
        """Move a corrupt/unreadable state file aside (content-hash name) and
        return a description; startup continues with fresh in-memory state."""
        try:
            raw = path.read_bytes()
        except OSError:
            raw = b""
        digest = hashlib.sha256(raw).hexdigest()[:12]
        quarantine = path.with_name(f"{path.stem}.corrupt.{digest}.json")
        try:
            from . import fileio as _fileio
            _fileio._os_replace(path, quarantine)
        except (OSError, ImportError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return f"corrupt state file quarantined as {quarantine.name}"

    def _load(self) -> None:
        path = self._state_path()
        self._refuse_symlinks()
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self._load_error = self._quarantine(path) + f" ({type(exc).__name__})"
            return
        try:
            if not isinstance(data, dict):
                raise ValueError("state root is not an object")
            if data.get("version") != self.STATE_VERSION:
                raise ValueError(f"unsupported state version {data.get('version')!r}")
            self.task = str(data.get("task", self.task) or "")
            self.constraints = dict(data.get("constraints") or {})
            self._seen = self._as_dict(data.get("seen"))
            self._last_state = self._as_dict(data.get("last_state"))
            self._last_fp = self._as_dict(data.get("last_fp"))
            self._last_status = self._as_dict(data.get("last_status"))
            self._obligations = {}
            obligation_fields = {f.name for f in fields(Obligation)}
            for entry in self._as_list(data.get("obligations")):
                if not isinstance(entry, dict) or "obligation_id" not in entry:
                    raise ValueError("malformed obligation entry")
                clean = {k: v for k, v in entry.items() if k in obligation_fields}
                obligation = Obligation(**clean)
                self._obligations[obligation.obligation_id] = obligation
            self._events = self._as_list(data.get("events"))
            self._timers = {}
            timer_fields = {f.name for f in fields(TimerSpec)}
            for entry in self._as_list(data.get("timers")):
                if not isinstance(entry, dict) or "timer_id" not in entry:
                    raise ValueError("malformed timer entry")
                clean = {k: v for k, v in entry.items() if k in timer_fields}
                spec = TimerSpec(**clean)
                self._timers[spec.timer_id] = spec
            self._timer_windows = {
                str(k): int(v) for k, v in self._as_dict(data.get("timer_windows")).items()
            }
            self._wakes = self._as_list(data.get("wakes"))
            self._counters = {**self._counters, **self._as_dict(data.get("counters"))}
        except (TypeError, ValueError, AttributeError) as exc:
            # Bad schema: quarantine and start clean instead of crashing
            # startup with an unhandled KeyError/TypeError.
            self._load_error = self._quarantine(path) + f" ({type(exc).__name__}: {exc})"

    @staticmethod
    def _as_dict(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        raise ValueError(f"expected object, got {type(value).__name__}")

    @staticmethod
    def _as_list(value: Any) -> list[Any]:
        if isinstance(value, list):
            return value
        raise ValueError(f"expected array, got {type(value).__name__}")

# ===========================================================================
# WP-9902 Part B — attention-preserving supervision
# ===========================================================================
# Silence by default: only an actionable result, a blocking judgment call or
# a hard stop may notify the owner.  Routine progress is kept silent and can
# still be inspected from the lazy event/log pointers.
OBSERVE_MODE = "observe"
ACTIVE_MODE = "active"
TRIGGER_MODES = (OBSERVE_MODE, ACTIVE_MODE)

ACTIONABLE_RESULT = "actionable_result"
BLOCKING_JUDGMENT = "blocking_judgment"
HARD_STOP = "hard_stop"
ROUTINE_PROGRESS = "routine_progress"
NOTIFICATION_CATEGORIES = (
    ACTIONABLE_RESULT,
    BLOCKING_JUDGMENT,
    HARD_STOP,
    ROUTINE_PROGRESS,
)

_ACTIONABLE_RESULT_EVENTS = frozenset({
    "done", "complete", "completed", "success", "succeeded", "result",
    "finished", "ready", "actionable", "actionable_result", "landed",
})
_BLOCKING_JUDGMENT_EVENTS = frozenset({
    "permission", "approval", "approvals", "review", "judgment",
    "judgment_call", "blocking_judgment", "blocked", "needs_input",
    "needs_review", "question", "consent", "confirm", "confirmation",
})
_HARD_STOP_EVENTS = frozenset({
    "failed", "failure", "error", "budget", "hard_stop", "stopped",
    "cancelled", "canceled", "aborted", "crash", "panic", "timeout",
    "timed_out", "refused", "denied",
})
_ROUTINE_PROGRESS_EVENTS = frozenset({
    "progress", "step", "heartbeat", "tick", "started", "start", "running",
    "token", "tokens", "call", "tool_call", "gather", "poll", "observe",
    "observed", "updated", "status", "debug", "trace", "log", "ping",
    "queued", "pending", "waiting", "partial_step", "progress_update",
})

_OBSERVE_DIRNAME = "supervision"
_OBSERVE_FILENAME = "observe.json"
_OBSERVE_VERSION = 1


def _clean_event_name(event: Any) -> str:
    return str(event or "").strip().lower().replace("-", "_").replace(" ", "_")


def notification_category(event: Any, payload: dict[str, Any] | None = None) -> str:
    """Classify one notification/event name for silence-by-default gating.

    Returns one of :data:`NOTIFICATION_CATEGORIES`.  Only
    ``actionable_result``, ``blocking_judgment`` and ``hard_stop`` are allowed
    to emit by default; routine progress is suppressed.
    """
    body = payload if isinstance(payload, dict) else {}
    name = _clean_event_name(event)
    if body.get("routine") or body.get("progress") or body.get("suppress"):
        return ROUTINE_PROGRESS
    if body.get("hard_stop") or body.get("fatal"):
        return HARD_STOP
    if body.get("blocking") or body.get("needs_judgment"):
        return BLOCKING_JUDGMENT
    if name in _ACTIONABLE_RESULT_EVENTS:
        return ACTIONABLE_RESULT
    if name in _BLOCKING_JUDGMENT_EVENTS:
        return BLOCKING_JUDGMENT
    if name in _HARD_STOP_EVENTS:
        return HARD_STOP
    if name in _ROUTINE_PROGRESS_EVENTS:
        return ROUTINE_PROGRESS
    # Unknown events are silent unless they explicitly declare themselves
    # actionable; silence by default is the safe posture.
    if body.get("actionable") is True:
        status = str(body.get("status") or "").strip().lower()
        if status in FAILING_STATUSES:
            return HARD_STOP
        return ACTIONABLE_RESULT
    status = str(body.get("status") or "").strip().lower()
    if status in FAILING_STATUSES:
        return HARD_STOP
    return ROUTINE_PROGRESS


def classify_notification(event: Any, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Structured classification used by notify/supervision callers."""
    category = notification_category(event, payload)
    return {
        "event": str(event or ""),
        "category": category,
        "actionable": category in (ACTIONABLE_RESULT, BLOCKING_JUDGMENT, HARD_STOP),
        "notify": category in (ACTIONABLE_RESULT, BLOCKING_JUDGMENT, HARD_STOP),
        "suppressed": category == ROUTINE_PROGRESS,
        "reason": (
            "routine progress is silent by default"
            if category == ROUTINE_PROGRESS
            else "requires owner attention"
        ),
    }


def should_notify(event: Any, payload: dict[str, Any] | None = None) -> bool:
    """True only for actionable results, blocking judgment calls or hard stops."""
    return bool(classify_notification(event, payload)["notify"])


# ---------------------------------------------------------------------------
# Observe-mode durable store + owner promotion API
# ---------------------------------------------------------------------------
def observation_state_dir() -> Path:
    """Per-instance durable supervision state directory (never project files)."""
    try:
        from . import instance_paths
        base = instance_paths.user_state_dir()
    except Exception:
        from . import config as _config
        base = Path(_config.USER_STATE_DIR)
    return Path(base) / _OBSERVE_DIRNAME


def observe_store_path(state_dir: Path | str | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir) / _OBSERVE_FILENAME
    return observation_state_dir() / _OBSERVE_FILENAME


def _empty_observe_store() -> dict[str, Any]:
    return {
        "version": _OBSERVE_VERSION,
        "default_mode": OBSERVE_MODE,
        "modes": {},
        "records": [],
        "seq": 0,
    }


def _load_observe_store(path: Path) -> dict[str, Any]:
    empty = _empty_observe_store()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return empty
    if not isinstance(data, dict):
        return empty
    out = _empty_observe_store()
    out["version"] = int(data.get("version") or _OBSERVE_VERSION)
    default_mode = str(data.get("default_mode") or OBSERVE_MODE)
    out["default_mode"] = default_mode if default_mode in TRIGGER_MODES else OBSERVE_MODE
    if isinstance(data.get("modes"), dict):
        out["modes"] = {
            str(k): dict(v) for k, v in data["modes"].items()
            if isinstance(v, dict)
        }
    if isinstance(data.get("records"), list):
        out["records"] = [dict(r) for r in data["records"] if isinstance(r, dict)]
    try:
        out["seq"] = int(data.get("seq") or len(out["records"]))
    except (TypeError, ValueError):
        out["seq"] = len(out["records"])
    return out


def _save_observe_store(path: Path, data: dict[str, Any]) -> None:
    from . import fileio
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError(f"refusing symlinked supervision store: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False,
                         default=str).encode("utf-8")
    fileio.write_bytes(path, payload, mode=0o600)


def _redact_text(value: Any, limit: int = 400) -> str:
    text = str(value or "")
    try:
        from . import safety, security
        text = safety.redact(text)
        text = security.redact_secrets_in_text(text)
    except Exception:
        pass
    text = "".join(ch if ch >= " " or ch in "\t\n\r" else " " for ch in text)
    return " ".join(text.split())[:limit]


def _canonical_trigger(trigger_id: Any) -> str:
    text = str(trigger_id or "").strip()
    low = text.lower()
    for prefix in ("watcher:", "watch:", "scheduler:", "schedule:"):
        if low.startswith(prefix):
            return text[len(prefix):]
    return text


def _trigger_kind_prefix(kind: Any) -> str:
    k = str(kind or "").strip().lower()
    return {
        "watch": "watcher",
        "watcher": "watcher",
        "file_watch": "watcher",
        "schedule": "scheduler",
        "scheduled": "scheduler",
        "scheduler": "scheduler",
    }.get(k, k)


def _trigger_lookup_keys(trigger_id: Any, kind: Any = "") -> list[str]:
    text = str(trigger_id or "").strip()
    canonical = _canonical_trigger(text)
    kind_prefix = _trigger_kind_prefix(kind)
    keys: list[str] = []
    if text:
        keys.append(text)
    if kind_prefix and canonical:
        keys.append(f"{kind_prefix}:{canonical}")
    if canonical:
        keys.append(canonical)
    keys.extend(["*", "all", "default"])
    # Preserve order, drop duplicates/empties.
    out: list[str] = []
    for key in keys:
        if key and key not in out:
            out.append(key)
    return out


def trigger_mode(
    trigger_id: Any,
    *,
    kind: str = "",
    default: str | None = None,
    store_path: Path | str | None = None,
) -> str:
    """The effective mode for one trigger (default: observe)."""
    path = Path(store_path) if store_path is not None else observe_store_path()
    data = _load_observe_store(path)
    for key in _trigger_lookup_keys(trigger_id, kind):
        entry = data.get("modes", {}).get(key)
        if isinstance(entry, dict):
            mode = str(entry.get("mode") or "").strip().lower()
            if mode in TRIGGER_MODES:
                return mode
    fallback = str(default or data.get("default_mode") or OBSERVE_MODE).lower()
    return fallback if fallback in TRIGGER_MODES else OBSERVE_MODE


def set_trigger_mode(
    trigger_id: Any,
    mode: str,
    *,
    kind: str = "",
    by: str = "owner",
    root: Any = "",
    reason: str = "",
    store_path: Path | str | None = None,
) -> dict[str, Any]:
    """Persist one trigger's mode durably (owner promotion/demotion)."""
    want = str(mode or "").strip().lower()
    if want not in TRIGGER_MODES:
        return {"ok": False, "detail": f"mode must be one of {TRIGGER_MODES}"}
    text = str(trigger_id or "").strip()
    kind_prefix = _trigger_kind_prefix(kind)
    canonical = _canonical_trigger(text)
    if not text and not kind_prefix:
        return {"ok": False, "detail": "trigger_id is required"}
    path = Path(store_path) if store_path is not None else observe_store_path()
    data = _load_observe_store(path)
    now = time.time()
    keys: list[str] = []
    if text:
        keys.append(text)
    if kind_prefix and canonical:
        keys.append(f"{kind_prefix}:{canonical}")
    if not kind_prefix and canonical and text.lower().startswith(
            ("watcher:", "watch:", "scheduler:", "schedule:")):
        keys.append(canonical)
    entry = {
        "mode": want,
        "updated_at": now,
        "updated_iso": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "by": _redact_text(by, 80) or "owner",
        "root": _redact_text(root, 300),
        "reason": _redact_text(reason, 300),
        "promoted": want == ACTIVE_MODE,
    }
    for key in keys or [text]:
        data.setdefault("modes", {})[key] = dict(entry)
    if text in ("*", "all", "default") or not text:
        if text in ("*", "all", "default"):
            data["default_mode"] = want
    _save_observe_store(path, data)
    return {
        "ok": True,
        "trigger_id": text,
        "kind": kind_prefix,
        "mode": want,
        "promoted": want == ACTIVE_MODE,
        "entry": entry,
        "store": str(path),
    }


def promote_trigger(
    trigger_id: Any,
    *,
    kind: str = "",
    by: str = "owner",
    root: Any = "",
    reason: str = "",
    store_path: Path | str | None = None,
) -> dict[str, Any]:
    """Explicit owner promotion of a trigger to active execution."""
    return set_trigger_mode(
        trigger_id, ACTIVE_MODE, kind=kind, by=by, root=root, reason=reason,
        store_path=store_path,
    )


promote = promote_trigger


def record_observe(
    trigger_id: Any,
    *,
    trigger_kind: str = "",
    project: Any = "",
    task: Any = "",
    proposed_action: Any = "",
    payload: dict[str, Any] | None = None,
    mode: str = OBSERVE_MODE,
    store_path: Path | str | None = None,
) -> dict[str, Any]:
    """Log a proposed trigger/action with ZERO project/command side effects."""
    path = Path(store_path) if store_path is not None else observe_store_path()
    data = _load_observe_store(path)
    data["seq"] = int(data.get("seq") or 0) + 1
    seq = data["seq"]
    now = time.time()
    action_text = _redact_text(
        proposed_action or f"run task: {_redact_text(task, 200)}", 400)
    payload_in = payload if isinstance(payload, dict) else {}
    severity = str(payload_in.get("severity") or "actionable").strip().lower()
    if severity not in ("hard_stop", "blocking", "actionable", "info",
                        "routine"):
        severity = "actionable"
    record = {
        "observe_id": f"obs_{seq:06d}",
        "seq": seq,
        "at": now,
        "at_iso": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "trigger_id": str(trigger_id or ""),
        "trigger_kind": str(trigger_kind or ""),
        "project": _redact_text(project, 300),
        "task": _redact_text(task, 400),
        "proposed_action": action_text,
        "summary": action_text,
        "text": action_text,
        "severity": severity,
        "actionable": severity not in ("info", "routine"),
        "blocking": severity == "blocking",
        "hard_stop": severity == "hard_stop",
        "mode": OBSERVE_MODE,
        "side_effects": 0,
        "executed": False,
        "approved": False,
        "payload": _redact_payload(payload_in),
    }
    data["records"].append(record)
    _save_observe_store(path, data)
    return record


def observe_trigger(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`record_observe` (observe mode logs only)."""
    return record_observe(*args, **kwargs)


def observe_log(
    *,
    trigger_kind: str = "",
    trigger_id: str = "",
    limit: int | None = None,
    store_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Durable proposed-trigger records, oldest first, bounded by ``limit``."""
    path = Path(store_path) if store_path is not None else observe_store_path()
    rows = _load_observe_store(path).get("records", [])
    kind = str(trigger_kind or "").strip().lower()
    tid = str(trigger_id or "").strip()
    if kind:
        rows = [r for r in rows if str(r.get("trigger_kind") or "").lower() == kind]
    if tid:
        rows = [r for r in rows if str(r.get("trigger_id") or "") == tid]
    if limit is not None:
        try:
            n = max(0, int(limit))
        except (TypeError, ValueError):
            n = 0
        rows = rows[-n:] if n else []
    return [dict(r) for r in rows]


def clear_observe_log(*, store_path: Path | str | None = None) -> dict[str, Any]:
    path = Path(store_path) if store_path is not None else observe_store_path()
    data = _load_observe_store(path)
    count = len(data.get("records", []))
    data["records"] = []
    _save_observe_store(path, data)
    return {"ok": True, "cleared": count, "store": str(path)}


def supervision_status(
    *,
    root: Any = None,
    trigger_id: str = "",
    observe_limit: int = 20,
    store_path: Path | str | None = None,
) -> dict[str, Any]:
    """Compact supervision status: default mode, promoted triggers, observe log."""
    path = Path(store_path) if store_path is not None else observe_store_path()
    data = _load_observe_store(path)
    records = list(data.get("records", []))
    modes = dict(data.get("modes", {}))
    active = sorted(k for k, v in modes.items()
                    if isinstance(v, dict)
                    and str(v.get("mode") or "").lower() == ACTIVE_MODE)
    current = ""
    if trigger_id:
        current = trigger_mode(trigger_id, store_path=path)
    default_mode = str(data.get("default_mode") or OBSERVE_MODE)
    return {
        "ok": True,
        "root": str(root or ""),
        "default_mode": default_mode,
        # Active/default mode alias consumed by the GUI/Desktop inbox panel.
        "mode": default_mode,
        "observe_mode_default": default_mode == OBSERVE_MODE,
        "modes": modes,
        "active_triggers": active,
        "current_trigger": trigger_id,
        "current_mode": current,
        "observe_count": len(records),
        "observe_log": records[-max(0, int(observe_limit or 0)):]
        if int(observe_limit or 0) > 0 else [],
        "silence_by_default": True,
        "suppressed_categories": [ROUTINE_PROGRESS],
        "notify_categories": [ACTIONABLE_RESULT, BLOCKING_JUDGMENT, HARD_STOP],
        "chain_of_recall": {"compact": True, "lazy": True},
        "side_effects": 0,
        "store": str(path),
    }


def _redact_payload(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return _redact_text(value, 200)
    if isinstance(value, str):
        return _redact_text(value, 400)
    if isinstance(value, dict):
        return {str(k): _redact_payload(v, depth + 1)
                for k, v in list(value.items())[:32]}
    if isinstance(value, (list, tuple, set)):
        return [_redact_payload(v, depth + 1) for v in list(value)[:32]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _redact_text(value, 200)


# ---------------------------------------------------------------------------
# Chain of Recall — compact summary + lazy pointers
# ---------------------------------------------------------------------------
def make_pointer(
    kind: str,
    item_id: Any,
    *,
    label: str = "",
    endpoint: str = "",
    hint: str = "",
) -> dict[str, Any]:
    """A lazy pointer to a full diff/log/event trace."""
    return {
        "kind": str(kind or ""),
        "id": str(item_id or ""),
        "label": _redact_text(label, 120),
        "lazy": True,
        "loaded": False,
        "endpoint": str(endpoint or ""),
        "hint": _redact_text(hint, 160),
    }


def chain_of_recall(
    summary: Any,
    *,
    kind: str = "",
    item_id: Any = "",
    pointers: dict[str, Any] | None = None,
    max_chars: int = 200,
) -> dict[str, Any]:
    """Compact, scannable summary backed by linked lazy pointers.

    Full diffs, logs and event traces are deliberately NOT embedded here;
    callers follow the returned pointers through an explicit detail fetch.
    """
    text = _redact_text(summary, max_chars)
    ref = make_pointer(kind, item_id or f"{kind}:{text[:32]}",
                       hint="load full detail on demand")
    out = {
        "summary": text,
        "compact": True,
        "lazy": True,
        "kind": str(kind or ""),
        "item_id": str(item_id or ""),
        "detail_ref": ref,
        "pointers": {"detail": ref},
    }
    if isinstance(pointers, dict):
        for key, value in pointers.items():
            out["pointers"][str(key)] = value
    return out


def compact_summary(summary: Any, **kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`chain_of_recall`."""
    return chain_of_recall(summary, **kwargs)


# Convenience aliases / lightweight store wrapper used by callers and tests.
SILENCE_BY_DEFAULT = True
classify_notification_event = classify_notification


class ObserveStore:
    """Durable observe-mode store + owner promotion helper (per-instance state)."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self.path = observe_store_path(state_dir)

    def records(self, *, trigger_kind: str = "", trigger_id: str = "",
                limit: int | None = None) -> list[dict[str, Any]]:
        return observe_log(trigger_kind=trigger_kind, trigger_id=trigger_id,
                           limit=limit, store_path=self.path)

    def log(self, trigger_id: Any, **kwargs: Any) -> dict[str, Any]:
        return record_observe(trigger_id, store_path=self.path, **kwargs)

    record = log

    def mode(self, trigger_id: Any, *, kind: str = "") -> str:
        return trigger_mode(trigger_id, kind=kind, store_path=self.path)

    def promote(self, trigger_id: Any, *, kind: str = "",
                **kwargs: Any) -> dict[str, Any]:
        return promote_trigger(trigger_id, kind=kind, store_path=self.path,
                               **kwargs)

    def set_mode(self, trigger_id: Any, mode: str, *, kind: str = "",
                 **kwargs: Any) -> dict[str, Any]:
        return set_trigger_mode(trigger_id, mode, kind=kind,
                                store_path=self.path, **kwargs)

    def status(self, *, root: Any = None, **kwargs: Any) -> dict[str, Any]:
        return supervision_status(root=root, store_path=self.path, **kwargs)
