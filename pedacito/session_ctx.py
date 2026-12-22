"""Per-session execution context, budget ledger, and contextvars propagation.

Every concurrent session (GUI tab, daemon run, RPC/ACP connection, subagent, or
headless task) carries its own `SessionContext` bound via `contextvars`. Worker
threads and thread pools MUST propagate context explicitly through
`spawn_thread_with_context` and `ContextThreadPoolExecutor`, copying a fresh
`contextvars.Context` per task so two threads never enter the same Context
concurrently.
"""

from __future__ import annotations

import contextvars
import copy
import math
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, TypeVar

T = TypeVar("T")

__all__ = [
    "BudgetLedger",
    "EconomyReceipt",
    "ContextThreadPoolExecutor",
    "RunBudget",
    "RunBudgetError",
    "SessionContext",
    "clone_config",
    "current_run_budget",
    "current_session",
    "require_session",
    "run_in_context",
    "set_run_budget",
    "spawn_thread_with_context",
    "use_session",
    "usage_lineage_identity",
    "apply_usage_lineage",
    "bind_usage_ledger",
    "usage_ledger_scope",
    "read_only_ledger",
    "resolve_read_only_ledger",
    "authorized_billing_dir",
    "usage_ledger_authorization_info",
    "usage_entry_owned",
    "scrub_usage_payload",
]


@dataclass
class BudgetLedger:
    """Thread-safe cost, token, and step budget tracker for one session."""

    max_cost_usd: float = 0.0
    max_tokens: int = 0
    max_steps: int = 0
    spent_cost_usd: float = 0.0
    spent_tokens: int = 0
    spent_steps: int = 0
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    def record(
        self,
        *,
        cost_usd: float = 0.0,
        tokens: int = 0,
        steps: int = 0,
    ) -> None:
        """Accumulate spent cost, tokens, and steps safely from any thread."""
        with self._lock:
            if cost_usd:
                self.spent_cost_usd += float(cost_usd)
            if tokens:
                self.spent_tokens += int(tokens)
            if steps:
                self.spent_steps += int(steps)

    def _check_locked(self) -> tuple[bool, str]:
        if self.max_cost_usd > 0.0 and self.spent_cost_usd >= self.max_cost_usd:
            return (
                False,
                f"cost budget exceeded (${self.spent_cost_usd:.4f} / ${self.max_cost_usd:.4f})",
            )
        if self.max_tokens > 0 and self.spent_tokens >= self.max_tokens:
            return (
                False,
                f"token budget exceeded ({self.spent_tokens} / {self.max_tokens})",
            )
        if self.max_steps > 0 and self.spent_steps >= self.max_steps:
            return (
                False,
                f"step budget exceeded ({self.spent_steps} / {self.max_steps})",
            )
        return True, ""

    def check(self) -> tuple[bool, str]:
        """Return `(ok, reason_if_exceeded)`."""
        with self._lock:
            return self._check_locked()

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of limits, usage, and status."""
        with self._lock:
            ok, reason = self._check_locked()
            return {
                "max_cost_usd": float(self.max_cost_usd),
                "max_tokens": int(self.max_tokens),
                "max_steps": int(self.max_steps),
                "spent_cost_usd": round(float(self.spent_cost_usd), 6),
                "spent_tokens": int(self.spent_tokens),
                "spent_steps": int(self.spent_steps),
                "ok": ok,
                "reason": reason,
            }


class RunBudgetError(RuntimeError):
    """A run budget refused a call or was exhausted (deadline or strict cost).

    Raised by :class:`RunBudget` when a deadline has passed, a strict cost cap
    can no longer be guaranteed (unknown pricing/usage, unbounded output, an
    unknown reservation), or a reservation would exceed the cap. Callers that
    already understand ``llm.BudgetExceeded`` catch this type through a small
    adapter (``llm.py`` re-raises it as ``BudgetExceeded`` at the call site).
    """

    kind = "budget"


def _known_price(value: Any) -> float | None:
    """A *known* USD-per-million-token price, or None when unknown.

    A non-negative finite number is a known price -- including ``0.0``, which
    marks a local or explicitly free model (reserve $0). Missing/None, negative,
    NaN and infinite values are *unknown* and return None (they poison a strict
    budget; a strict cap is never run on an estimate).
    """
    if value is None:
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n) or n < 0.0:
        return None
    return n


@dataclass
class RunBudget:
    """One run's deadline and strict cost reservation state.

    Session-scoped and synchronized: every method takes an internal lock, so a
    worker thread, the GUI stop thread, and the teardown path can all consult
    the same budget without corrupting its counters. The dataclass is mutable
    *by design* -- ``reserved_usd`` and ``spent_usd`` are live counters,
    ``deadline_monotonic`` may be refreshed at per-task boundaries when no
    whole-run cap is set, and the reservation table and poison flag are
    runtime state -- and every mutation goes through the locked methods below.

    ``deadline_monotonic`` is a ``time.monotonic()`` timestamp that starts
    *before* model load; ``remaining_seconds()`` and ``check()`` read it so a
    deadline governs leases, backoff, streaming, gates, tests, teardown and
    child launches without any wall-clock drift. ``is_whole_run_deadline`` and
    ``whole_run_deadline_monotonic`` distinguish an explicit whole-run cap
    (``--max-minutes > 0``) from a per-task fallback derived from
    ``cfg.max_task_seconds`` so multi-task Auto loops refresh per-task
    deadlines without ever extending a whole-run cap.

    A strict cost cap is ``max_cost_usd > 0``. In strict mode every potentially
    billable call must be reserved first with known pricing and a bounded
    output, released only once usage is known, and any unknown pricing, unknown
    usage, unbounded output or over-budget reservation fails closed. With
    ``max_cost_usd <= 0`` (uncapped) ``reserve_call``/``settle_call`` are
    permissive and the run retains legacy (estimate-only) behavior.
    """

    deadline_monotonic: float | None = None
    max_cost_usd: float = 0.0
    reserved_usd: float = 0.0
    spent_usd: float = 0.0
    # Short grace after the deadline so an in-flight apply/verify (or a
    # request already on the wire) can finish and record its result. New
    # billable calls still fail in check(); only timeout clamping uses this.
    grace_seconds: float = 0.0
    # True when the deadline came from an explicit whole-run cap
    # (--max-minutes > 0); False when derived from per-task max_task_seconds.
    is_whole_run_deadline: bool = False
    whole_run_deadline_monotonic: float | None = None
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False)
    _reservations: dict[str, float] = field(
        default_factory=dict, repr=False, compare=False)
    _poisoned: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.whole_run_deadline_monotonic is not None:
            self.whole_run_deadline_monotonic = float(
                self.whole_run_deadline_monotonic)
            self.is_whole_run_deadline = True
            if self.deadline_monotonic is None:
                self.deadline_monotonic = self.whole_run_deadline_monotonic
        elif self.is_whole_run_deadline and self.deadline_monotonic is not None:
            self.whole_run_deadline_monotonic = float(self.deadline_monotonic)

    @property
    def strict(self) -> bool:
        """True when this run enforces a hard (reservation-based) cost cap."""
        return float(self.max_cost_usd or 0.0) > 0.0

    def remaining_seconds(self) -> float | None:
        """Seconds until the deadline (floor 0), or None when uncapped."""
        if self.deadline_monotonic is None:
            return None
        return max(0.0, float(self.deadline_monotonic) - time.monotonic())

    def remaining_with_grace(self) -> float | None:
        """Seconds until deadline + grace (floor 0), or None when uncapped."""
        if self.deadline_monotonic is None:
            return None
        return max(0.0, float(self.deadline_monotonic)
                   + max(0.0, float(self.grace_seconds or 0.0))
                   - time.monotonic())

    def _check_locked(self) -> None:
        if self._poisoned:
            raise RunBudgetError(
                "The strict cost cap can no longer be guaranteed (a call ended "
                "with unknown pricing or usage); refusing to keep running a "
                "strict cap on estimates.")
        if self.deadline_monotonic is not None \
                and time.monotonic() >= float(self.deadline_monotonic):
            raise RunBudgetError(
                "The run deadline has passed; no further billable work is "
                "allowed.")
        if self.strict and self.spent_usd + self.reserved_usd \
                >= float(self.max_cost_usd):
            raise RunBudgetError(
                f"Cost budget exhausted (${self.spent_usd + self.reserved_usd:.4f}"
                f" spent+reserved of ${float(self.max_cost_usd):.4f}).")

    def check(self) -> None:
        """Raise :class:`RunBudgetError` when the deadline passed or (strict)
        the cost cap is exhausted."""
        with self._lock:
            self._check_locked()

    def reserve_call(self, input_tokens: int, max_output_tokens: int,
                     prices: dict) -> str:
        """Reserve a conservative maximum cost for one billable call.

        ``prices`` maps ``"input"`` / ``"output"`` (and optional ``"cached"``
        / ``"cache_write"``) to USD per million tokens. In strict mode the
        conservative maximum assumes every input token bills at the most
        expensive input price and every output token bills at the output price;
        unknown pricing, an unbounded (non-positive) output cap, or a
        reservation that would exceed the cap raise :class:`RunBudgetError`
        (and poison a strict budget) instead of estimating. Returns an opaque
        reservation token for :meth:`settle_call`.
        """
        with self._lock:
            self._check_locked()
            token = f"res_{uuid.uuid4().hex}"
            if not self.strict:
                self._reservations[token] = 0.0
                return token
            pin = _known_price((prices or {}).get("input"))
            pout = _known_price((prices or {}).get("output"))
            if pin is None or pout is None:
                self._poisoned = True
                raise RunBudgetError(
                    "Strict cost cap: input/output pricing is unknown, so a "
                    "conservative maximum cannot be reserved. Set the price_* "
                    "fields (USD per million tokens) or drop the strict cap.")
            mot = int(max_output_tokens or 0)
            if mot <= 0:
                self._poisoned = True
                raise RunBudgetError(
                    "Strict cost cap: the call has an unbounded (or unknown) "
                    "output limit, so its maximum cost cannot be reserved.")
            most = max(
                pin,
                _known_price((prices or {}).get("cache_write")) or pin,
                _known_price((prices or {}).get("cached")) or pin,
            )
            cost = (max(0, int(input_tokens or 0)) * most
                    + mot * pout) / 1_000_000
            if self.spent_usd + self.reserved_usd + cost \
                    > float(self.max_cost_usd):
                raise RunBudgetError(
                    f"Strict cost cap: reserving this call "
                    f"(~${cost:.6f}) would exceed the ${float(self.max_cost_usd):.4f}"
                    f" budget (${self.spent_usd + self.reserved_usd:.4f} already "
                    f"spent or reserved).")
            self._reservations[token] = cost
            self.reserved_usd += cost
            return token

    def settle_call(self, reservation: str, actual_usd: float | None) -> None:
        """Release a reservation, charging ``actual_usd`` when known.

        Strict mode refuses ``actual_usd=None`` (unknown usage after a call)
        and an unknown reservation token: either poisons the budget so no
        further call proceeds on an estimate. Uncapped runs only record known
        usage for observability and never refuse.
        """
        with self._lock:
            cost = self._reservations.pop(str(reservation), None)
            if cost is None:
                if self.strict:
                    self._poisoned = True
                    raise RunBudgetError(
                        "Strict cost cap: cannot settle an unknown reservation "
                        "token; refusing to keep running a strict cap.")
                return
            self.reserved_usd = max(0.0, self.reserved_usd - float(cost))
            if actual_usd is None:
                if self.strict:
                    self._poisoned = True
                    raise RunBudgetError(
                        "Strict cost cap: the call reported no usage, so its "
                        "actual cost is unknown; refusing to keep running a "
                        "strict cap on estimates.")
                return
            self.spent_usd += max(0.0, float(actual_usd))

    def whole_run_expired(self, *, now: float | None = None) -> bool:
        """True when this budget carries a whole-run deadline that has passed."""
        with self._lock:
            if not self.is_whole_run_deadline:
                return False
            cap = self.whole_run_deadline_monotonic
            if cap is None:
                cap = self.deadline_monotonic
            if cap is None:
                return False
            anchor = time.monotonic() if now is None else float(now)
            return anchor >= float(cap)

    def set_whole_run_deadline(self, deadline_monotonic: float) -> float:
        """Bind or tighten the whole-run monotonic deadline under the lock.

        Never loosens an already-bound earlier whole-run deadline.
        """
        target = float(deadline_monotonic)
        with self._lock:
            was_whole = self.is_whole_run_deadline
            if was_whole and self.whole_run_deadline_monotonic is not None:
                target = min(float(self.whole_run_deadline_monotonic), target)
            self.is_whole_run_deadline = True
            self.whole_run_deadline_monotonic = target
            if (not was_whole
                    or self.deadline_monotonic is None
                    or float(self.deadline_monotonic) > target):
                self.deadline_monotonic = target
            return target

    def refresh_task_deadline(
        self,
        task_seconds: float | None,
        *,
        now: float | None = None,
    ) -> float | None:
        """Refresh the active per-task ``deadline_monotonic`` at a task boundary.

        - When ``is_whole_run_deadline`` is False (unbounded multi-task run
          capped only per-task by ``max_task_seconds``): sets
          ``deadline_monotonic`` to ``now + task_seconds`` (or ``None`` when
          ``task_seconds <= 0``), preserving all cost/spend/reservation state.
        - When ``is_whole_run_deadline`` is True: never extends past
          ``whole_run_deadline_monotonic``; clamps ``deadline_monotonic`` to
          ``min(whole_run_deadline_monotonic, now + task_seconds)`` when
          ``task_seconds > 0`` (or keeps ``whole_run_deadline_monotonic`` when
          ``task_seconds <= 0``).
        """
        anchor = time.monotonic() if now is None else float(now)
        secs = max(0.0, float(task_seconds or 0.0))
        task_deadline = (anchor + secs) if secs > 0.0 else None
        with self._lock:
            if self.is_whole_run_deadline:
                whole_cap = self.whole_run_deadline_monotonic
                if whole_cap is None:
                    whole_cap = self.deadline_monotonic
                if whole_cap is None:
                    self.deadline_monotonic = task_deadline
                elif task_deadline is None:
                    self.deadline_monotonic = float(whole_cap)
                else:
                    self.deadline_monotonic = min(
                        float(whole_cap), task_deadline)
            else:
                self.deadline_monotonic = task_deadline
            return self.deadline_monotonic

    def snapshot(self) -> dict[str, Any]:
        """JSON-safe summary of the budget's limits and live state."""
        with self._lock:
            return {
                "deadline_monotonic": (
                    float(self.deadline_monotonic)
                    if self.deadline_monotonic is not None else None),
                "remaining_seconds": self.remaining_seconds(),
                "is_whole_run_deadline": bool(self.is_whole_run_deadline),
                "whole_run_deadline_monotonic": (
                    float(self.whole_run_deadline_monotonic)
                    if self.whole_run_deadline_monotonic is not None else None),
                "max_cost_usd": float(self.max_cost_usd),
                "reserved_usd": round(float(self.reserved_usd), 6),
                "spent_usd": round(float(self.spent_usd), 6),
                "strict": self.strict,
                "ok": not self._poisoned,
                "poisoned": self._poisoned,
            }


# --------------------------------------------------------------------------
# WP-9306 economy execution state + receipt interface (FROZEN for B)
# --------------------------------------------------------------------------
#
# Workstream A freezes the root-scoped execution-state contract and the
# receipt interface below; workstream B wires the tool/loop engine
# reductions (interleaved/tools/navigation/execution/loop/subagent/
# scheduler/campaign) onto this interface. The counters are OBJECTIVE
# observations for deterministic fixtures -- they are never translated into
# claimed financial savings. Limits are enforced BEFORE spawning work or
# sending requests; descendants inherit the root allowance through the
# usage lineage and can never acquire fresh root allowances accidentally.

WP9306_RECEIPT_SCHEMA = "wp9306.receipt.v1"
WP9306_EXECUTION_STATE_SCHEMA = "wp9306.execution-state.v1"

# Admission kinds for economy execution bounds (frozen vocabulary).
ECONOMY_ADMISSION_REQUEST = "provider_request"
ECONOMY_ADMISSION_TOOL_CALL = "tool_call"
ECONOMY_ADMISSION_PLANNER = "planner_call"
ECONOMY_ADMISSION_ESCALATION = "escalation"
ECONOMY_ADMISSION_CHILD = "child"
ECONOMY_ADMISSION_FAN_OUT = "fan_out"


@dataclass(frozen=True)
class EconomyExecutionLimits:
    """Root-scoped bounds for one economy root task (WP-9306 §3)."""

    max_provider_attempts: int = 24
    max_tool_calls: int = 200
    max_repeated_identical_calls: int = 3
    max_reasoning_tokens: int = 32000
    max_escalations: int = 2
    max_children: int = 4
    max_concurrent_fan_out: int = 2

    def __post_init__(self) -> None:
        for name in ("max_provider_attempts", "max_tool_calls",
                     "max_repeated_identical_calls",
                     "max_reasoning_tokens", "max_escalations",
                     "max_children", "max_concurrent_fan_out"):
            val = int(getattr(self, name) or 0)
            object.__setattr__(self, name, max(0, val))

    def to_dict(self) -> dict:
        return {
            "max_provider_attempts": self.max_provider_attempts,
            "max_tool_calls": self.max_tool_calls,
            "max_repeated_identical_calls":
                self.max_repeated_identical_calls,
            "max_reasoning_tokens": self.max_reasoning_tokens,
            "max_escalations": self.max_escalations,
            "max_children": self.max_children,
            "max_concurrent_fan_out": self.max_concurrent_fan_out,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EconomyExecutionLimits:
        body = dict(data or {})
        return cls(**{k: body[k] for k in cls.__dataclass_fields__
                      if k in body})


class EconomyExecutionState:
    """Root-scoped, thread-synchronized economy execution state (WP-9306 §3).

    One instance per ROOT task; descendants share it through the usage
    lineage (``derive_child`` never grants fresh allowances). Counters are
    objective observations (provider requests, duplicated read bytes,
    tool-output bytes, planner calls, retries, reasoning usage, fan-out)
    plus observed reduction counters. ``admit`` is the synchronized
    admission gate callers must pass BEFORE spawning work or sending a
    request. Durable root identity survives reconnect/restart via
    ``to_dict``/``from_dict``.
    """

    def __init__(self, *, root_id: str = "", parent_root_id: str = "",
                 lineage_id: str = "",
                 limits: EconomyExecutionLimits | None = None,
                 state_id: str = "") -> None:
        self.schema = WP9306_EXECUTION_STATE_SCHEMA
        self.state_id = state_id or f"eco_{uuid.uuid4().hex[:12]}"
        self.root_id = root_id or self.state_id
        self.parent_root_id = str(parent_root_id or "")
        self.lineage_id = str(lineage_id or self.root_id)
        self.limits = limits or EconomyExecutionLimits()
        self._lock = threading.RLock()
        # Objective counters (observed, never savings claims).
        self.provider_requests = 0
        self.tool_calls = 0
        self.repeated_identical_calls = 0
        self.planner_calls = 0
        self.retries = 0
        self.reasoning_tokens_used = 0
        self.escalations_used = 0
        self.children_spawned = 0
        self.fan_out_active = 0
        self.attempts_used = 0
        self.duplicated_read_bytes = 0
        self.tool_output_bytes = 0
        # Observed reduction counters (workstream B wires the engines).
        self.dedup_read_bytes = 0
        self.suppressed_duplicate_tool_calls = 0
        self.compacted_output_bytes = 0
        self.avoided_planner_calls = 0
        self.created_at = time.time()

    # -- admission ----------------------------------------------------------

    def admit(self, kind: str) -> bool:
        """Synchronized admission gate; False when a bound is exhausted.

        Callers MUST check before spawning work or sending requests; a
        refused admission never consumes budget.
        """
        with self._lock:
            limits = self.limits
            if kind == ECONOMY_ADMISSION_REQUEST:
                if self.attempts_used >= limits.max_provider_attempts:
                    return False
                self.attempts_used += 1
                return True
            if kind == ECONOMY_ADMISSION_TOOL_CALL:
                if self.tool_calls >= limits.max_tool_calls:
                    return False
                self.tool_calls += 1
                return True
            if kind == ECONOMY_ADMISSION_PLANNER:
                # Planners share the provider-attempt bound (WP-9306 §3):
                # WP9306-F06 -- admission must check the root attempt budget
                # and consume it atomically together with the planner
                # counter, so combined provider requests + planner calls can
                # never exceed max_provider_attempts (no 2x budget) and the
                # remaining-limit reports stay accurate.
                if self.attempts_used >= limits.max_provider_attempts:
                    return False
                self.attempts_used += 1
                self.planner_calls += 1
                return True
            if kind == ECONOMY_ADMISSION_ESCALATION:
                if self.escalations_used >= limits.max_escalations:
                    return False
                self.escalations_used += 1
                return True
            if kind == ECONOMY_ADMISSION_CHILD:
                if self.children_spawned >= limits.max_children:
                    return False
                self.children_spawned += 1
                return True
            if kind == ECONOMY_ADMISSION_FAN_OUT:
                if self.fan_out_active >= limits.max_concurrent_fan_out:
                    return False
                self.fan_out_active += 1
                return True
            return False

    def release_fan_out(self) -> None:
        with self._lock:
            if self.fan_out_active > 0:
                self.fan_out_active -= 1

    # -- objective observations ---------------------------------------------

    def record_provider_request(self) -> None:
        with self._lock:
            self.provider_requests += 1

    def record_retry(self) -> None:
        with self._lock:
            self.retries += 1

    def record_tool_output(self, byte_count: int) -> None:
        with self._lock:
            self.tool_output_bytes += max(0, int(byte_count))

    def record_dedup_read(self, byte_count: int) -> None:
        """A read served from the shared bounded cache (reduction counter)."""
        with self._lock:
            count = max(0, int(byte_count))
            self.duplicated_read_bytes += count
            self.dedup_read_bytes += count

    def record_suppressed_tool_call(self) -> None:
        with self._lock:
            self.suppressed_duplicate_tool_calls += 1

    def record_compacted_output(self, byte_count: int) -> None:
        with self._lock:
            self.compacted_output_bytes += max(0, int(byte_count))

    def record_repeated_identical_call(self) -> bool:
        """Track a repeated identical call; False past the limit."""
        with self._lock:
            self.repeated_identical_calls += 1
            return (self.repeated_identical_calls
                    <= self.limits.max_repeated_identical_calls)

    def use_reasoning(self, tokens: int) -> bool:
        """Charge reasoning output against the bound; False when exceeded."""
        with self._lock:
            self.reasoning_tokens_used += max(0, int(tokens))
            return self.reasoning_tokens_used \
                <= self.limits.max_reasoning_tokens

    # -- inheritance through the usage lineage --------------------------------

    def derive_child(self) -> EconomyExecutionState:
        """A descendant view sharing THIS root's allowances (WP-9306 §3).

        Children never acquire fresh root allowances: the child keeps the
        same root identity and the same counters object semantics by
        delegating to the root. Scheduled retries and campaign phases must
        use the root state, not a re-derived allowance.
        """
        return self

    # -- durable identity ------------------------------------------------------

    def snapshot_counters(self) -> dict[str, int]:
        with self._lock:
            return {
                "provider_requests": self.provider_requests,
                "tool_calls": self.tool_calls,
                "repeated_identical_calls": self.repeated_identical_calls,
                "planner_calls": self.planner_calls,
                "retries": self.retries,
                "reasoning_tokens_used": self.reasoning_tokens_used,
                "escalations_used": self.escalations_used,
                "children_spawned": self.children_spawned,
                "fan_out_active": self.fan_out_active,
                "attempts_used": self.attempts_used,
                "duplicated_read_bytes": self.duplicated_read_bytes,
                "tool_output_bytes": self.tool_output_bytes,
                "dedup_read_bytes": self.dedup_read_bytes,
                "suppressed_duplicate_tool_calls":
                    self.suppressed_duplicate_tool_calls,
                "compacted_output_bytes": self.compacted_output_bytes,
                "avoided_planner_calls": self.avoided_planner_calls,
            }

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "schema": self.schema,
                "state_id": self.state_id,
                "root_id": self.root_id,
                "parent_root_id": self.parent_root_id,
                "lineage_id": self.lineage_id,
                "limits": self.limits.to_dict(),
                "counters": self.snapshot_counters(),
                "created_at": self.created_at,
            }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EconomyExecutionState:
        body = dict(data or {})
        state = cls(
            root_id=str(body.get("root_id") or ""),
            parent_root_id=str(body.get("parent_root_id") or ""),
            lineage_id=str(body.get("lineage_id") or ""),
            limits=EconomyExecutionLimits.from_dict(
                body.get("limits") or {}),
            state_id=str(body.get("state_id") or ""),
        )
        counters = body.get("counters") or {}
        for name, value in counters.items():
            if hasattr(state, name):
                setattr(state, name, int(value))
        if body.get("created_at") is not None:
            state.created_at = float(body["created_at"])
        return state


@dataclass(frozen=True)
class EconomyReceipt:
    """One root-attempt economy receipt (WP-9306 frozen receipt interface).

    Carries the redacted route id, the decision schema version, the
    objective counter snapshot and the outcome. Receipts never contain
    credentials, prompts or private paths; ``savings_claimed`` is always
    False in production (reductions are observations, not savings claims).
    """

    root_id: str
    attempt_id: str
    route_id: str
    decision_schema: str
    outcome: str
    counters: Mapping[str, int] = field(default_factory=dict)
    state_schema: str = WP9306_EXECUTION_STATE_SCHEMA
    savings_claimed: bool = False
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "schema": WP9306_RECEIPT_SCHEMA,
            "root_id": self.root_id,
            "attempt_id": self.attempt_id,
            "route_id": self.route_id,
            "decision_schema": self.decision_schema,
            "outcome": self.outcome,
            "counters": dict(self.counters),
            "state_schema": self.state_schema,
            "savings_claimed": bool(self.savings_claimed),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EconomyReceipt:
        body = dict(data or {})
        return cls(
            root_id=str(body.get("root_id") or ""),
            attempt_id=str(body.get("attempt_id") or ""),
            route_id=str(body.get("route_id") or ""),
            decision_schema=str(body.get("decision_schema") or ""),
            outcome=str(body.get("outcome") or ""),
            counters={str(k): int(v)
                      for k, v in (body.get("counters") or {}).items()},
            state_schema=str(body.get("state_schema")
                             or WP9306_EXECUTION_STATE_SCHEMA),
            savings_claimed=bool(body.get("savings_claimed", False)),
            created_at=float(body.get("created_at") or time.time()),
        )


def economy_state_for_cfg(cfg: Any) -> EconomyExecutionState | None:
    """The root economy execution state carried by ``cfg``, if any.

    Descendants inherit it through the existing usage lineage
    (``usage_lineage_identity``/``apply_usage_lineage``): the root identity
    is preserved so a child never re-derives fresh allowances.
    """
    if cfg is None:
        return None
    state = getattr(cfg, "_economy_execution_state", None)
    if isinstance(state, EconomyExecutionState):
        return state
    if isinstance(state, Mapping) and state:
        try:
            inherited = EconomyExecutionState.from_dict(state)
        except Exception:
            return None
        try:
            lineage = usage_lineage_identity(cfg)
        except Exception:
            lineage = None
        if lineage:
            inherited.lineage_id = str(
                inherited.lineage_id or lineage.get("lineage_id")
                or lineage.get("root_id") or inherited.root_id)
        return inherited
    return None


def clone_config(cfg: Any) -> Any:
    """Create a shallow per-run copy of `cfg` so run-local attributes never
    mutate sibling sessions. Mutable top-level dict fields (`sources`,
    `shell_allowlist_by_project`) are also shallow-copied when present."""
    if cfg is None:
        return None
    try:
        cloned = copy.copy(cfg)
    except Exception:
        return cfg
    for attr in ("sources", "shell_allowlist_by_project"):
        val = getattr(cloned, attr, None)
        if isinstance(val, dict):
            try:
                setattr(cloned, attr, dict(val))
            except Exception:
                pass
    # WP-9630: a descendant shares the root's private action recorder (same
    # thread-safe ledger) and inherits its action scope tags so child actions
    # aggregate into the root log without duplicating entries.
    for attr in (
        "_action_recorder", "_action_role", "_action_child_id",
        "_action_parent_action_id", "_action_source",
        "_action_source_override", "_action_task_kind",
    ):
        if hasattr(cfg, attr):
            try:
                setattr(cloned, attr, getattr(cfg, attr))
            except Exception:
                pass
    return cloned


@dataclass
class SessionContext:
    """All runtime state owned by a single isolated session."""

    session_id: str = field(default_factory=lambda: f"ses_{uuid.uuid4().hex[:12]}")
    root: Path | None = None
    cfg: Any = None
    idx: Any = None
    client: Any = None
    event_bus: Any = None
    permission_broker: Any = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    model_lease: Any = None
    budget_ledger: BudgetLedger = field(default_factory=BudgetLedger)
    run_budget: RunBudget | None = None
    worktree: Any = None
    policy: Any = None
    review_queue: Any = None
    resource_registry: Any = None
    run_telemetry: Any = None
    taint: Any = None
    # WP-9306: root-scoped economy execution state (frozen interface for
    # workstream B); None keeps every legacy session untouched.
    economy_state: Any = None
    tool_caches: dict[str, dict[Any, Any]] = field(default_factory=dict)
    parent_session_id: str = ""
    mode: str = "interactive"  # interactive | rpc | acp | daemon | subagent | headless
    created_at: float = field(default_factory=time.time)
    _lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if self.root is not None and not isinstance(self.root, Path):
            self.root = Path(self.root)
        if not self.created_at:
            self.created_at = time.time()
        if self.resource_registry is None:
            # Lazy import: resources imports nothing from session_ctx, so this
            # stays cycle-free even at first-import time.
            from . import resources
            self.resource_registry = resources.SessionResourceRegistry(
                self.session_id)
        if self.review_queue is None:
            # D9: every session owns its own review routing state. The import
            # is lazy (review imports security, which imports this module).
            try:
                from . import review as review_mod
                self.review_queue = review_mod.ReviewQueue(self.session_id)
            except Exception:           # pragma: no cover - import cycle guard
                self.review_queue = None
        if self.taint is None:
            # Lazy import: taint reads current_session() from this module, so
            # building the tracker here keeps first-import cycle-free.
            try:
                from . import taint
                self.taint = taint.TaintTracker()
            except Exception:           # pragma: no cover - import cycle guard
                self.taint = None

    def cache(self, namespace: str) -> dict[Any, Any]:
        """Return a session-scoped cache dict for `namespace`."""
        key = str(namespace)
        with self._lock:
            return self.tool_caches.setdefault(key, {})

    def cancel(self, reason: str = "cancelled") -> dict[str, Any]:
        """Cancel the session, denying pending permissions and releasing leases
        and registered resources. Safe to call repeatedly."""
        self.cancel_event.set()
        report: dict[str, Any] = {
            "session_id": self.session_id,
            "reason": str(reason or "cancelled"),
            "permissions_denied": 0,
            "client_cancelled": False,
            "lease_released": False,
            "resources_closed": None,
            "reviews_cancelled": 0,
        }
        with self._lock:
            broker = self.permission_broker
            client = self.client
            lease = self.model_lease
            registry = self.resource_registry
            bus = self.event_bus
            review_queue = self.review_queue

        # D9: cancelling a session unblocks any review a worker is waiting on
        # (the queue's `done` event is set by `cancel_all`). A sibling session's
        # queue is untouched.
        if review_queue is not None:
            cancel_fn = getattr(review_queue, "cancel_all", None)
            if callable(cancel_fn):
                try:
                    report["reviews_cancelled"] = int(
                        cancel_fn(report["reason"]) or 0)
                except Exception:
                    pass

        if broker is not None:
            deny_all = getattr(broker, "deny_all", None)
            if callable(deny_all):
                try:
                    report["permissions_denied"] = int(deny_all(reason) or 0)
                except Exception:
                    pass

        if client is not None:
            cancel_fn = getattr(client, "cancel", None)
            if callable(cancel_fn):
                try:
                    cancel_fn()
                    report["client_cancelled"] = True
                except Exception:
                    pass

        if lease is not None:
            release_fn = getattr(lease, "release", None)
            if callable(release_fn):
                try:
                    release_fn()
                    report["lease_released"] = True
                except Exception:
                    pass

        if registry is not None:
            # WP-4003: the deterministic cascade is `teardown_all` (priority
            # grouped LIFO). Keep the WP-4001 `close_all`/`close` names as a
            # fallback for any older or mocked registry.
            teardown_fn = getattr(registry, "teardown_all", None)
            if callable(teardown_fn):
                try:
                    report["resources_closed"] = teardown_fn(reason=report["reason"])
                except Exception:
                    pass
            else:
                close_fn = getattr(registry, "close_all", None) or getattr(
                    registry, "close", None
                )
                if callable(close_fn):
                    try:
                        report["resources_closed"] = close_fn()
                    except Exception:
                        pass

        if bus is not None and not getattr(bus, "closed", False):
            emit_fn = getattr(bus, "emit", None)
            if callable(emit_fn):
                try:
                    emit_fn("session_cancelled", reason=report["reason"])
                except Exception:
                    pass

        return report

    def close(self, reason: str = "closed") -> dict[str, Any]:
        """Cancel the session and close its event bus."""
        report = self.cancel(reason=reason)
        with self._lock:
            bus = self.event_bus
        if bus is not None:
            close_fn = getattr(bus, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        report["closed"] = True
        return report


# ---------------------------------------------------------------------------
# WP-9619 durable usage lineage + uncapped capture helpers
# ---------------------------------------------------------------------------

_USAGE_LINEAGE_FIELDS = (
    "session_id", "root_task_id", "parent_task_id", "campaign_id",
    "actor", "role", "site", "scheduled_task_id", "retry_of",
    "attempt_index", "model_version", "upstream",
)


def usage_lineage_identity(cfg: Any = None) -> dict[str, Any]:
    """The WP-9619 lineage identity bound to ``cfg``/the active session."""
    out: dict[str, Any] = {}
    sess = current_session()
    if sess is not None:
        out["session_id"] = str(getattr(sess, "session_id", "") or "")
        parent_sid = str(getattr(sess, "parent_session_id", "") or "")
        if parent_sid:
            out["parent_task_id"] = parent_sid
    if cfg is not None:
        stored = getattr(cfg, "_usage_lineage", None)
        if isinstance(stored, dict):
            for key in _USAGE_LINEAGE_FIELDS:
                val = stored.get(key)
                if val not in (None, ""):
                    out[key] = val
        legacy = {
            "root_task_id": getattr(cfg, "_root_task_id", ""),
            "session_id": getattr(cfg, "_usage_session_id",
                                  getattr(cfg, "_session_id", "")),
            "parent_task_id": getattr(cfg, "_parent_task_id", ""),
            "campaign_id": getattr(cfg, "_campaign_id", ""),
            "actor": getattr(cfg, "_usage_actor", ""),
            "role": getattr(cfg, "_usage_role", ""),
            "site": getattr(cfg, "_usage_site", ""),
            "scheduled_task_id": getattr(cfg, "_scheduled_task_id", ""),
            "retry_of": getattr(cfg, "_retry_of", ""),
            "attempt_index": getattr(cfg, "_attempt_id", ""),
            "model_version": getattr(cfg, "model_version", ""),
            "upstream": getattr(cfg, "_upstream", ""),
        }
        for key, val in legacy.items():
            if val not in (None, "") and out.get(key) in (None, ""):
                out[key] = val
        child = getattr(cfg, "_child_task_id", "")
        if child not in (None, "") and out.get("child_id") in (None, ""):
            out["child_id"] = child
    return out


def apply_usage_lineage(cfg: Any, **lineage: Any) -> dict[str, Any]:
    """Attach durable attempt lineage to ``cfg`` without clobbering existing."""
    if cfg is None:
        return {}
    stored = dict(getattr(cfg, "_usage_lineage", None) or {})
    for key in _USAGE_LINEAGE_FIELDS:
        if key not in lineage:
            continue
        val = lineage.get(key)
        if val is None:
            continue
        if key == "attempt_index":
            try:
                val = max(1, int(val))
            except (TypeError, ValueError):
                continue
        else:
            val = str(val or "")
            if not val:
                continue
        stored[key] = val
    try:
        cfg._usage_lineage = stored
    except Exception:
        pass
    # Keep the legacy roots the LLM client already reads in sync.
    if stored.get("root_task_id"):
        try:
            cfg._root_task_id = stored["root_task_id"]
        except Exception:
            pass
    return stored


def _enrich_quote_lineage(quote: Any, ledger: Any, fallback_cfg: Any = None):
    """Fill empty WP-9619 identity fields on a Quote before reserve()."""
    try:
        cfg = fallback_cfg
        sess = current_session()
        if sess is not None and getattr(sess, "cfg", None) is not None:
            cfg = sess.cfg
        elif fallback_cfg is not None:
            cfg = fallback_cfg
        ident = usage_lineage_identity(cfg)
        updates: dict[str, Any] = {}
        mapping = {
            "root_task_id": "root_task_id",
            "child_id": "child_id",
            "session_id": "session_id",
            "parent_task_id": "parent_task_id",
            "campaign_id": "campaign_id",
            "actor": "actor",
            "role": "role",
            "model_version": "model_version",
            "upstream": "upstream",
            "retry_of": "retry_of",
            "scheduled_task_id": "scheduled_task_id",
        }
        for qidx, iidx in mapping.items():
            if getattr(quote, qidx, "") not in (None, ""):
                continue
            val = ident.get(iidx) or ident.get(qidx) or ""
            if val:
                updates[qidx] = val
        if int(getattr(quote, "attempt_index", 1) or 1) <= 1:
            raw_att = ident.get("attempt_index") or 1
            try:
                att = max(1, int(raw_att))
            except (TypeError, ValueError):
                att = 1
            if att > 1:
                updates["attempt_index"] = att
        if not updates:
            return quote
        return replace(quote, **updates)
    except Exception:
        return quote


def bind_usage_ledger(cfg: Any, ledger: Any, **lineage: Any) -> Any:
    """Bind lineage to ``cfg`` and make ``ledger.reserve`` persist it.

    This is the consumer-side bridge for the frozen backend contract: the
    LLM client still calls the unchanged backend reserve(), while every quote
    reserved through a consumer-bound ledger carries the active durable
    session/root/parent/campaign/actor/role/retry identity.
    """
    if ledger is None:
        return ledger
    apply_usage_lineage(cfg, **lineage)
    try:
        setattr(ledger, "_wp9619_cfg", cfg)
    except Exception:
        pass
    if getattr(ledger, "_wp9619_lineage_wrapped", False):
        return ledger
    orig_reserve = ledger.reserve
    fallback_cfg = cfg

    def _reserve_with_lineage(quote, *, now=None, routing_check=None,
                              routing_update=None):
        enriched = _enrich_quote_lineage(quote, ledger, fallback_cfg)
        reserve_kwargs: dict[str, Any] = {"now": now}
        # Preserve the WP-9621 cutover callback contract: a consumer-bound
        # ledger must carry routing revalidation/commit through to the real
        # reserve() atomically instead of dropping it or raising TypeError
        # before the first dispatch.
        if routing_check is not None:
            reserve_kwargs["routing_check"] = routing_check
        if routing_update is not None:
            reserve_kwargs["routing_update"] = routing_update
        return orig_reserve(enriched, **reserve_kwargs)

    try:
        ledger.reserve = _reserve_with_lineage  # type: ignore[method-assign]
        setattr(ledger, "_wp9619_lineage_wrapped", True)
    except Exception:
        pass
    return ledger


@contextmanager
def usage_ledger_scope(
    cfg: Any,
    root: Any,
    *,
    task_id: str | None = None,
    strict: bool = False,
    max_cost_usd: float = 0.0,
    project_id: str = "",
    **lineage: Any,
):
    """Bind an existing ledger or open a durable uncapped capture ledger.

    Viewing/reporting never calls this; only execution paths do. A fresh
    ledger is bound to ``cfg`` for the requested scope and restored on exit.
    """
    from . import billing

    existing = billing.current_ledger(cfg) if cfg is not None else None
    if existing is not None:
        bind_usage_ledger(cfg, existing, **lineage)
        yield existing
        return
    led = billing.create_task_ledger(
        task_id or (str(lineage.get("root_task_id") or "") or None),
        strict=bool(strict),
        max_cost_usd=float(max_cost_usd or 0.0),
        workspace_root=root,
        project_id=str(project_id or ""),
    )
    with billing.use_ledger(led, cfg):
        bind_usage_ledger(cfg, led, **lineage)
        yield led


def authorized_billing_dir(root: Any) -> Path:
    """Resolve this instance's billing directory, refusing symlink escapes.

    Every consumer report path must live under the project state directory
    for the authorized root. The ``billing`` directory itself may not resolve
    outside it (WP-9619 F08).
    """
    from . import instance_paths, usage_reporting as ur
    root_path = Path(str(root)).expanduser()
    try:
        state_dir = instance_paths.project_state_dir(root_path)
    except Exception as exc:
        raise ur.UsageAuthorizationError(
            f"cannot resolve project state directory: {exc}") from exc
    billing_dir = state_dir / "billing"
    if not billing_dir.is_dir():
        raise ur.UsageAuthorizationError("no authorized billing ledger found")
    try:
        real_state = state_dir.resolve()
        real_billing = billing_dir.resolve()
    except OSError as exc:
        raise ur.UsageAuthorizationError(
            f"cannot resolve billing directory: {exc}") from exc
    if not real_billing.is_relative_to(real_state):
        raise ur.UsageAuthorizationError(
            "billing directory resolves outside the authorized project "
            "state directory")
    return real_billing


def read_only_ledger(path: Any):
    """Open an authorized ledger through the backend read-only contract.

    WP-9619 F03: every consumer must get ``read_only=True``, mutation refusal,
    corrupt-state visibility and never-overwrite semantics from
    :meth:`BillingLedger.open_read_only` instead of a bare ``object.__new__``
    workaround. The helper keeps its original path-based consumer API.
    """
    from . import billing
    return billing.BillingLedger.open_read_only(Path(path))


def _safe_ledger_id(value: Any, *, name: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if ("/" in raw or "\\" in raw or "\x00" in raw
            or raw.startswith(".") or ".." in raw):
        raise ValueError(f"unsafe {name} identifier")
    clean = "".join(ch if (ch.isalnum() or ch in "_.-") else "_"
                    for ch in raw).strip("_")
    if not clean or clean in (".", ".."):
        raise ValueError(f"unsafe {name} identifier")
    return clean


def resolve_read_only_ledger(root: Any, *, project_id: str = "",
                             root_task_id: str = ""):
    """Authorize and open an existing project ledger without mutating it."""
    from . import usage_reporting as ur
    root_path = Path(str(root)).expanduser()
    if not root_path.exists():
        raise ur.UsageAuthorizationError(f"workspace root not found: {root}")
    real_dir = authorized_billing_dir(root_path)
    if project_id:
        try:
            safe = _safe_ledger_id(project_id, name="project_id")
        except ValueError as exc:
            raise ur.UsageAuthorizationError(str(exc)) from exc
        candidate = real_dir / f"project_{safe}.json"
    elif root_task_id:
        try:
            safe = _safe_ledger_id(root_task_id, name="root_task_id")
        except ValueError as exc:
            raise ur.UsageAuthorizationError(str(exc)) from exc
        candidate = real_dir / f"{safe}.json"
    else:
        raise ur.UsageAuthorizationError(
            "a project_id or root_task_id is required")
    try:
        real = candidate.resolve()
    except OSError as exc:
        raise ur.UsageAuthorizationError(
            f"cannot resolve requested ledger: {exc}") from exc
    if not real.is_relative_to(real_dir):
        raise ur.UsageAuthorizationError(
            "ledger resolves outside the authorized project state directory")
    if not real.is_file():
        raise ur.UsageAuthorizationError(
            f"no ledger found for the requested scope: {candidate.name}")
    return read_only_ledger(real)


def usage_ledger_authorization_info(ledger: Any) -> dict[str, Any]:
    """Read durable top-level/entry identity from a read-only ledger view.

    Used by machine consumers to validate project/campaign/root scope
    ownership without trusting caller-supplied identifiers or mutating state.
    """
    info: dict[str, Any] = {
        "projects": set(), "sessions": set(), "roots": set(),
        "campaigns": set(), "top_projects": set(), "top_campaigns": set(),
        "top_root": "", "top_session": "", "entries": [],
    }
    try:
        with ledger._locked_state(mutate=False) as state:
            def _add(bucket: str, value: Any) -> None:
                text = str(value or "").strip()
                if text:
                    info[bucket].add(text)
            _add("projects", state.get("project_id"))
            _add("top_projects", state.get("project_id"))
            for pid in state.get("projects") or ():
                _add("projects", pid)
                _add("top_projects", pid)
            _add("roots", state.get("root_task_id"))
            info["top_root"] = str(state.get("root_task_id") or "").strip()
            _add("sessions", state.get("session_id"))
            info["top_session"] = str(state.get("session_id") or "").strip()
            _add("campaigns", state.get("campaign_id"))
            _add("top_campaigns", state.get("campaign_id"))
            for ent in state.get("entries") or ():
                if not isinstance(ent, dict):
                    continue
                info["entries"].append(dict(ent))
                _add("projects", ent.get("project_id"))
                _add("sessions", ent.get("session_id"))
                _add("roots", ent.get("root_task_id"))
                _add("campaigns", ent.get("campaign_id"))
    except Exception:  # noqa: BLE001 - authorization fails closed in callers
        pass
    return info


def usage_entry_owned(entry: Mapping[str, Any], *, session_id: str = "",
                      root_ids: Any = ()) -> bool:
    """True when a durable entry belongs to the authorized session/tree."""
    sid = str(session_id or "").strip()
    roots = {str(r).strip() for r in (root_ids or ()) if str(r or "").strip()}
    if sid and sid in {
        str(entry.get("session_id") or ""),
        str(entry.get("child_id") or ""),
        str(entry.get("root_task_id") or ""),
    }:
        return True
    if roots:
        for key in ("root_task_id", "child_id", "parent_task_id", "retry_of"):
            if str(entry.get(key) or "") in roots:
                return True
    return False


def scrub_usage_payload(value: Any) -> Any:
    """Recursively scrub secret/private-path content from keys and values.

    Defense in depth for machine/CLI outputs: rollup maps can carry
    provider/upstream strings as dictionary keys, which the backend
    value-only redactor cannot scrub.
    """
    from . import export as export_mod
    from . import usage_reporting as ur

    def _scrub(item: Any) -> Any:
        if isinstance(item, str):
            return ur._scrub_text(export_mod.scrub(item))
        if isinstance(item, list):
            return [_scrub(v) for v in item]
        if isinstance(item, tuple):
            return [_scrub(v) for v in item]
        if isinstance(item, dict):
            out: dict[Any, Any] = {}
            for key, val in item.items():
                new_key = _scrub(str(key)) if isinstance(key, str) else key
                out[new_key] = _scrub(val)
            return out
        return item

    return _scrub(value)


_CURRENT_SESSION: contextvars.ContextVar[SessionContext | None] = (
    contextvars.ContextVar("pedacito_current_session", default=None)
)


def current_session() -> SessionContext | None:
    """Return the active `SessionContext` for the current execution context."""
    return _CURRENT_SESSION.get()


def require_session() -> SessionContext:
    """Return the active `SessionContext`, or raise `RuntimeError` if unbound."""
    ctx = _CURRENT_SESSION.get()
    if ctx is None:
        raise RuntimeError("No active SessionContext is bound in this context.")
    return ctx


def current_run_budget(cfg: Any = None) -> RunBudget | None:
    """The active run's :class:`RunBudget`, or None when none is bound.

    Checks the bound session first (the session-scoped source of truth), then a
    ``cfg._run_budget`` fallback set by headless CLI runs that never bind a
    ``SessionContext``. Used by the LLM client, lease manager and process runner
    to clamp request timeouts, backoff and child launches to the run's
    remaining deadline, and to reserve/settle strict cost caps. Never raises.
    """
    ctx = _CURRENT_SESSION.get()
    if ctx is not None and ctx.run_budget is not None:
        return ctx.run_budget
    if cfg is not None:
        budget = getattr(cfg, "_run_budget", None)
        if budget is not None:
            return budget
    return None


def set_run_budget(budget: RunBudget, cfg: Any = None) -> None:
    """Bind ``budget`` as the active run budget: on the bound session when one
    exists (session-scoped), and on ``cfg._run_budget`` as a headless fallback.
    """
    ctx = _CURRENT_SESSION.get()
    if ctx is not None:
        ctx.run_budget = budget
    if cfg is not None:
        try:
            cfg._run_budget = budget
        except Exception:
            pass


@contextmanager
def use_session(ctx: SessionContext) -> Iterator[SessionContext]:
    """Bind `ctx` as the active `SessionContext` for the duration of the block."""
    token = _CURRENT_SESSION.set(ctx)
    try:
        yield ctx
    finally:
        _CURRENT_SESSION.reset(token)


def run_in_context(
    ctx: contextvars.Context, fn: Callable[..., T], *args: Any, **kwargs: Any
) -> T:
    """Execute `fn(*args, **kwargs)` inside `ctx`."""
    return ctx.run(fn, *args, **kwargs)


def spawn_thread_with_context(
    target: Callable[..., Any],
    *,
    args: tuple[Any, ...] = (),
    kwargs: dict[str, Any] | None = None,
    name: str | None = None,
    daemon: bool = True,
    ctx: contextvars.Context | None = None,
) -> threading.Thread:
    """Spawn and start a `threading.Thread` with an isolated copy of the
    current (or supplied) `contextvars.Context`."""
    captured = contextvars.copy_context() if ctx is None else ctx.copy()
    kw = dict(kwargs) if kwargs else {}
    thread = threading.Thread(
        target=run_in_context,
        args=(captured, target, *args),
        kwargs=kw,
        name=name,
        daemon=daemon,
    )
    thread.start()
    return thread


class ContextThreadPoolExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor that copies `contextvars.copy_context()` on every
    `submit` (and therefore every `map`) call so each task gets its own
    Context copy without concurrent-entry errors."""

    def submit(
        self, fn: Callable[..., T], /, *args: Any, **kwargs: Any
    ) -> Future[T]:
        captured = contextvars.copy_context()
        return super().submit(captured.run, fn, *args, **kwargs)
