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
status **deterministically**: with an injectable clock, content-hash event
fingerprinting and an explicit actionability policy, repeated identical polls
never reach the model. A model decision wake is raised exactly once per new
actionable evidence, and duplicate event deliveries (same ``event_id`` or same
canonical fingerprint) are deduplicated against persisted state.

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
from dataclasses import asdict, dataclass, field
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
    ``history_ref`` points at the retrievable append-only log."""

    wake_id: str
    generated_at: float
    task: str
    obligations: list[dict[str, Any]]
    changed_evidence: list[dict[str, Any]]
    relevant_failures: list[dict[str, Any]]
    history_ref: dict[str, Any]

    def to_compact_dict(self) -> dict[str, Any]:
        return {
            "wake_id": self.wake_id,
            "generated_at": self.generated_at,
            "task": self.task,
            "obligations": self.obligations,
            "changed_evidence": self.changed_evidence,
            "relevant_failures": self.relevant_failures,
            "history_ref": self.history_ref,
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


def _compact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Bounded view of a payload for the compact wake state."""
    out: dict[str, Any] = {}
    for idx, (key, value) in enumerate(payload.items()):
        if idx >= _MAX_PAYLOAD_ITEMS:
            out["..."] = f"{len(payload) - _MAX_PAYLOAD_ITEMS} more field(s)"
            break
        if isinstance(value, str) and len(value) > _MAX_SUMMARY_STR:
            out[key] = value[:_MAX_SUMMARY_STR] + "…"
        elif isinstance(value, list):
            out[key] = value[:_MAX_PAYLOAD_ITEMS]
        else:
            out[key] = value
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
    ) -> None:
        self._clock = clock
        self._decide = decide
        self._token_estimator = token_estimator
        self._cost_per_token = float(cost_per_token)
        self.task = task
        self._state_dir = Path(state_dir) if state_dir else None

        self._seen: dict[str, dict[str, Any]] = {}
        self._last_status: dict[str, dict[str, Any]] = {}
        self._obligations: dict[str, Obligation] = {}
        self._events: list[dict[str, Any]] = []
        self._timers: dict[str, TimerSpec] = {}
        self._timer_windows: dict[str, int] = {}
        self._wakes: list[dict[str, Any]] = []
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

    def ingest(self, events: Event | Iterable[Event]) -> IngestResult:
        """Process events deterministically.  Returns an ``IngestResult``; a
        model wake is raised at most once per call and only when at least one
        event is new *and* actionable."""
        if isinstance(events, Event):
            events = [events]
        result = IngestResult()
        actionable_items: list[dict[str, Any]] = []
        now = self._clock()

        for event in events:
            result.ingested += 1
            self._counters["ingested"] += 1
            dedup_key = self._dedup_key(event, now)
            fingerprint = self._fingerprint(event)
            fingerprint_key = f"fp:{fingerprint}"

            if dedup_key in self._seen or fingerprint_key in self._seen:
                entry = self._seen.get(dedup_key) or self._seen[fingerprint_key]
                entry["count"] += 1
                entry["last_seen"] = now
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
            # Record the content fingerprint too, so a redelivery without the
            # explicit event_id (or with a jittered one) still deduplicates.
            self._seen.setdefault(fingerprint_key, dict(record))
            assessment = self._assess(event, now)
            # Baseline tracking happens for every fresh event (even when it is
            # not actionable) so later transitions are detected correctly.
            self._track_status(assessment)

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
            decision = self._invoke_model(wake, actionable_items, now)
            result.decisions.append(decision)
            self._apply_decision(decision, wake, now)

        self._save()
        return result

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
        return self.ingest(fired)

    def recover(self) -> RecoveryReport:
        """Re-arm every pending obligation after an interruption/restart.

        A pending obligation counts as lost only when its evidence fingerprint
        is no longer present in the seen ledger; with intact state that is
        never the case, so ``lost_obligations`` stays 0."""
        pending = [o for o in self._obligations.values() if o.status == "pending"]
        resolved = [o for o in self._obligations.values() if o.status != "pending"]
        lost = [
            o for o in pending
            if o.last_fingerprint not in self._seen
            and f"fp:{o.last_fingerprint}" not in self._seen
        ]
        return RecoveryReport(
            state_dir=str(self._state_dir) if self._state_dir else "",
            status="ok" if not lost else "degraded",
            events_loaded=len(self._events),
            obligations_total=len(self._obligations),
            pending=[o.obligation_id for o in pending],
            resolved=[o.obligation_id for o in resolved],
            rearmed=len(pending),
            lost_obligations=len(lost),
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

    def _assess(self, event: Event, now: float) -> dict[str, Any]:
        """Actionability policy.  Returns a dict with ``actionable``, ``scope``,
        ``obligation_id``, ``summary``, ``changed`` and ``status``."""
        kind = event.kind
        payload = event.payload or {}

        if kind == "ci_status":
            check = str(payload.get("check") or payload.get("name") or "ci")
            status = str(payload.get("status") or "").lower()
            scope = ("ci", check)
            last = self._last_status.get(self._scope_key(scope))
            if last is None:
                # First observation is only evidence when it is already a
                # failure; a plain pending poll is just the baseline.
                actionable = status in FAILING_STATUSES
            else:
                prev = last.get("status")
                actionable = status != prev and (
                    status in FAILING_STATUSES
                    or prev in FAILING_STATUSES
                    or status in SUCCESS_STATUSES
                )
            changed = None if last is None else {"status": [last.get("status"), status]}
            summary = f"CI {check}: {status}"
            return {"actionable": actionable, "scope": scope, "summary": summary,
                    "changed": changed, "status": status, "tracked": "ci"}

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
                    "changed": changed, "status": version, "tracked": "dep"}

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
        entry["status"] = assessment["status"]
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
        for item in items:
            event = item["event"]
            assessment = item["assessment"]
            evidence = {
                "kind": event.kind,
                "summary": assessment["summary"],
                "fingerprint": item["fingerprint"][:12],
                "changed": assessment["changed"],
                "payload": _compact_payload(event.payload or {}),
            }
            changed_evidence.append(evidence)
            status = str((event.payload or {}).get("status") or "").lower()
            if status in FAILING_STATUSES or assessment["status"] in FAILING_STATUSES:
                relevant_failures.append(
                    {"kind": event.kind, "summary": assessment["summary"],
                     "fingerprint": item["fingerprint"][:12]}
                )
            obligation_ids.append(item["obligation_id"])

        obligations = []
        for oid in obligation_ids:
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
            "obligation_ids": list(dict.fromkeys(obligation_ids)),
            "history_events_total": len(self._events),
            "retrievable_on_demand": True,
        }
        return WakeState(
            wake_id=wake_id,
            generated_at=now,
            task=self.task,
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

        compact = json.dumps(wake.to_compact_dict(), sort_keys=True, default=str)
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

    def _save(self) -> None:
        if self._state_dir is None:
            return
        self._state_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.STATE_VERSION,
            "task": self.task,
            "seen": self._seen,
            "last_status": self._last_status,
            "obligations": [asdict(o) for o in self._obligations.values()],
            "events": self._events,
            "timers": [asdict(t) for t in self._timers.values()],
            "timer_windows": self._timer_windows,
            "wakes": self._wakes,
            "counters": self._counters,
        }
        tmp = self._state_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True, default=str), encoding="utf-8")
        os.replace(tmp, self._state_path())

    def _load(self) -> None:
        path = self._state_path()
        if not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != self.STATE_VERSION:
            raise ValueError(f"unsupported supervision state version: {data.get('version')!r}")
        self.task = data.get("task", self.task)
        self._seen = data.get("seen", {})
        self._last_status = data.get("last_status", {})
        self._obligations = {
            o["obligation_id"]: Obligation(**o) for o in data.get("obligations", [])
        }
        self._events = data.get("events", [])
        self._timers = {
            t["timer_id"]: TimerSpec(**t) for t in data.get("timers", [])
        }
        self._timer_windows = data.get("timer_windows", {})
        self._wakes = data.get("wakes", [])
        self._counters = data.get("counters", self._counters)