"""Budget-aware completion controls (WP-9626).

This module composes with :class:`pedacito.billing.BillingLedger` (WP-9611)
without weakening or modifying its durable strict hard ceiling.  Inside that
ceiling it manages configurable, protected allowances for:

* ``implementation`` work,
* independent ``verification`` work, and
* bounded ``recovery`` work after a failed verification.

Trust model
-----------
Funds are classified by a *trusted* caller/operation identity held in this
controller's durable state, never by untrusted quote labels such as ``role``,
``provider``, ``model``, ``child_id`` or ``retry_of``.  Verification and
recovery spending additionally requires an unguessable, single-use capability
grant issued by the controller's trusted control plane and bound to the
caller, operation, root task and (optionally) attempt/child/retry.  A worker,
child, retry or routed request cannot relabel itself into a protected
allowance.

Accounting & durability
-----------------------
All amounts are validated and compared as integer micro-USD derived from
:class:`decimal.Decimal` (never binary float arithmetic).  Reservations,
grants, refusals, verification outcomes and late-receipt reconciliation are
serialized with a process-thread lock plus an OS file lock and persisted with
atomic writes next to the billing ledger.  Settlement and receipt merge are
idempotent and exactly-once across restarts.
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import billing

CATEGORY_IMPLEMENTATION = "implementation"
CATEGORY_VERIFICATION = "verification"
CATEGORY_RECOVERY = "recovery"
CATEGORIES = (CATEGORY_IMPLEMENTATION, CATEGORY_VERIFICATION, CATEGORY_RECOVERY)
PROTECTED_CATEGORIES = (CATEGORY_VERIFICATION, CATEGORY_RECOVERY)

SCHEMA_VERSION = 1
MICRO = Decimal("1000000")

DEFAULT_TRUSTED_CALLERS: dict[str, tuple[str, ...]] = {
    "owner": CATEGORIES,
    "worker": (CATEGORY_IMPLEMENTATION,),
    "verifier": (CATEGORY_VERIFICATION,),
    "recovery": (CATEGORY_RECOVERY,),
}

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


class BudgetCompletionError(RuntimeError):
    """Base error for protected budget completion controls."""

    kind = "budget_completion"


class AllocationError(BudgetCompletionError, ValueError):
    """Invalid, drifting, or silently-enlarged allocation/configuration."""


class InvalidAmountError(AllocationError):
    """Invalid, non-finite, negative, or unparseable monetary amount."""


class BudgetCompletionRefusal(billing.StrictBudgetRefusal):
    """Refused dispatch/reservation under protected completion controls."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "budget_completion",
        category: str = "",
    ) -> None:
        super().__init__(message, reason_code=reason_code)
        self.category = str(category or "")


class UntrustedOperationRefusal(BudgetCompletionRefusal):
    """A caller/operation is not trusted for the requested protected category."""


class LocalContinuationRefusal(BudgetCompletionRefusal):
    """Local continuation was not explicitly authorized."""


def _strict_micro(value: Any, name: str) -> int:
    if value is None or isinstance(value, bool):
        raise AllocationError(f"{name} must be a non-negative Decimal amount")
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            d = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise AllocationError(f"{name} is not a valid Decimal amount") from exc
    if not d.is_finite():
        raise AllocationError(f"{name} must be finite")
    if d < 0:
        raise AllocationError(f"{name} must be non-negative (got {d})")
    scaled = d * MICRO
    integral = scaled.to_integral_value()
    if scaled != integral:
        raise AllocationError(
            f"{name}={d} has sub-micro-USD precision; refusing inexact allocation"
        )
    try:
        return int(integral)
    except (OverflowError, ValueError) as exc:
        raise AllocationError(f"{name} is out of range") from exc


def _validated_nonnegative_decimal(value: Any, name: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise InvalidAmountError(f"{name} must be a finite non-negative Decimal amount")
    d = billing.to_decimal(value)
    if d is None:
        raise InvalidAmountError(
            f"{name} must be a finite, parseable Decimal amount (got {value!r})"
        )
    if d < 0:
        raise InvalidAmountError(f"{name} must be non-negative (got {d})")
    return d


def _micro_to_decimal(micro: int) -> Decimal:
    return Decimal(int(micro)) / MICRO


def _micro_to_float(micro: int) -> float:
    return float(_micro_to_decimal(micro))


@dataclass(frozen=True)
class BudgetAllocation:
    """Validated micro-USD allocation protected inside a hard ceiling."""

    total_micro_usd: int
    implementation_micro_usd: int
    verification_micro_usd: int
    recovery_micro_usd: int

    def __post_init__(self) -> None:
        for name in (
            "total_micro_usd",
            "implementation_micro_usd",
            "verification_micro_usd",
            "recovery_micro_usd",
        ):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int):
                raise AllocationError(f"{name} must be an integer micro-USD amount")
            if val < 0:
                raise AllocationError(f"{name} must be non-negative")
        total = self.total_micro_usd
        parts = (
            self.implementation_micro_usd
            + self.verification_micro_usd
            + self.recovery_micro_usd
        )
        if parts > total:
            raise AllocationError(
                "allocations exceed total ceiling: "
                f"implementation+verification+recovery={_micro_to_decimal(parts)} "
                f"> total={_micro_to_decimal(total)}"
            )

    @classmethod
    def from_usd(
        cls,
        *,
        total_usd: Any,
        implementation_usd: Any = None,
        verification_usd: Any = 0,
        recovery_usd: Any = 0,
    ) -> "BudgetAllocation":
        total = _strict_micro(total_usd, "total_usd")
        ver = _strict_micro(verification_usd, "verification_usd")
        rec = _strict_micro(recovery_usd, "recovery_usd")
        if implementation_usd is None:
            impl = total - ver - rec
            if impl < 0:
                raise AllocationError(
                    f"verification_usd+recovery_usd={_micro_to_decimal(ver + rec)} "
                    f"exceeds total_usd={_micro_to_decimal(total)}"
                )
        else:
            impl = _strict_micro(implementation_usd, "implementation_usd")
        return cls(
            total_micro_usd=total,
            implementation_micro_usd=impl,
            verification_micro_usd=ver,
            recovery_micro_usd=rec,
        )

    @classmethod
    def from_micro(
        cls,
        *,
        total_micro_usd: int,
        implementation_micro_usd: int,
        verification_micro_usd: int,
        recovery_micro_usd: int,
    ) -> "BudgetAllocation":
        return cls(
            total_micro_usd=total_micro_usd,
            implementation_micro_usd=implementation_micro_usd,
            verification_micro_usd=verification_micro_usd,
            recovery_micro_usd=recovery_micro_usd,
        )

    @property
    def total_usd(self) -> Decimal:
        return _micro_to_decimal(self.total_micro_usd)

    @property
    def implementation_usd(self) -> Decimal:
        return _micro_to_decimal(self.implementation_micro_usd)

    @property
    def verification_usd(self) -> Decimal:
        return _micro_to_decimal(self.verification_micro_usd)

    @property
    def recovery_usd(self) -> Decimal:
        return _micro_to_decimal(self.recovery_micro_usd)

    @property
    def allocated_micro_usd(self) -> int:
        return (
            self.implementation_micro_usd
            + self.verification_micro_usd
            + self.recovery_micro_usd
        )

    @property
    def unallocated_micro_usd(self) -> int:
        return self.total_micro_usd - self.allocated_micro_usd

    @property
    def unallocated_usd(self) -> Decimal:
        return _micro_to_decimal(self.unallocated_micro_usd)

    def micro_for(self, category: str) -> int:
        if category == CATEGORY_IMPLEMENTATION:
            return self.implementation_micro_usd
        if category == CATEGORY_VERIFICATION:
            return self.verification_micro_usd
        if category == CATEGORY_RECOVERY:
            return self.recovery_micro_usd
        raise AllocationError(f"unknown budget category: {category!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_micro_usd": self.total_micro_usd,
            "implementation_micro_usd": self.implementation_micro_usd,
            "verification_micro_usd": self.verification_micro_usd,
            "recovery_micro_usd": self.recovery_micro_usd,
            "total_usd": _micro_to_float(self.total_micro_usd),
            "implementation_usd": _micro_to_float(self.implementation_micro_usd),
            "verification_usd": _micro_to_float(self.verification_micro_usd),
            "recovery_usd": _micro_to_float(self.recovery_micro_usd),
            "unallocated_micro_usd": self.unallocated_micro_usd,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BudgetAllocation":
        return cls.from_micro(
            total_micro_usd=int(data["total_micro_usd"]),
            implementation_micro_usd=int(data["implementation_micro_usd"]),
            verification_micro_usd=int(data["verification_micro_usd"]),
            recovery_micro_usd=int(data["recovery_micro_usd"]),
        )


@dataclass(frozen=True)
class OperationGrant:
    """Controller-issued capability for protected verification/recovery work."""

    grant_id: str
    token: str
    category: str
    caller_id: str
    root_task_id: str = ""
    attempt_id: str = ""
    child_id: str = ""
    retry_of: str = ""
    recovery_of_failed_verification: str = ""
    reason: str = ""
    authorized_by: str = "owner"
    max_uses: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "category": self.category,
            "caller_id": self.caller_id,
            "root_task_id": self.root_task_id,
            "attempt_id": self.attempt_id,
            "child_id": self.child_id,
            "retry_of": self.retry_of,
            "recovery_of_failed_verification": self.recovery_of_failed_verification,
            "reason": self.reason,
            "authorized_by": self.authorized_by,
            "max_uses": self.max_uses,
        }


@dataclass(frozen=True)
class LocalContinuationGrant:
    """Explicit user/owner authorization to continue on a local model only."""

    grant_id: str
    token: str
    authorized_by: str
    reason: str = ""
    max_uses: int = 1


def _normalize_caller_ops(ops: Any) -> tuple[str, ...]:
    if isinstance(ops, str):
        raw = [ops]
    else:
        try:
            raw = [str(x) for x in ops]
        except TypeError as exc:
            raise AllocationError("trusted caller operations must be a string or iterable") from exc
    out = []
    for op in raw:
        cat = str(op or "").strip().lower()
        if cat not in CATEGORIES:
            raise AllocationError(f"unknown trusted operation/category: {op!r}")
        if cat not in out:
            out.append(cat)
    if not out:
        raise AllocationError("trusted caller must allow at least one operation")
    return tuple(out)


def _normalize_trusted_callers(
    trusted_callers: Mapping[str, Any] | None,
    *,
    trusted_workers: Iterable[str] | None = None,
    trusted_verifiers: Iterable[str] | None = None,
    trusted_recoverers: Iterable[str] | None = None,
) -> dict[str, tuple[str, ...]]:
    result: dict[str, list[str]] = {}
    if trusted_callers is not None:
        if not isinstance(trusted_callers, Mapping):
            raise AllocationError("trusted_callers must be a mapping of caller_id -> operations")
        for caller_id, ops in trusted_callers.items():
            cid = str(caller_id or "").strip()
            if not cid:
                raise AllocationError("trusted caller_id must be non-empty")
            result[cid] = list(_normalize_caller_ops(ops))
    for ids, cat in (
        (trusted_workers, CATEGORY_IMPLEMENTATION),
        (trusted_verifiers, CATEGORY_VERIFICATION),
        (trusted_recoverers, CATEGORY_RECOVERY),
    ):
        for caller_id in ids or ():
            cid = str(caller_id or "").strip()
            if not cid:
                raise AllocationError("trusted caller_id must be non-empty")
            bucket = result.setdefault(cid, [])
            if cat not in bucket:
                bucket.append(cat)
    return {k: tuple(v) for k, v in sorted(result.items())}


def _trusted_to_state(value: Mapping[str, Iterable[str]]) -> dict[str, list[str]]:
    return {str(k): list(v) for k, v in sorted(value.items())}


def _trusted_from_state(value: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    return {str(k): tuple(str(x) for x in v) for k, v in (value or {}).items()}


def _quote_bound_micro(quote: Any) -> int:
    mode = str(getattr(quote, "billing_mode", billing.BILLING_METERED_API) or "")
    if mode != billing.BILLING_METERED_API:
        return 0
    defensible = billing.to_decimal(getattr(quote, "defensible_upper_bound_usd", None))
    upper = billing.to_decimal(getattr(quote, "upper_bound_usd", None))
    positive = [d for d in (defensible, upper) if d is not None and d > 0]
    if not positive:
        return 0
    # Conservative: match strict-ledger fallback to upper_bound_usd when
    # defensible is absent/non-positive, and never under-count when both are
    # positive.
    return int(billing.usd_to_micro(max(positive), rounding="ceil") or 0)


def _entry_charge_micro(ent: Mapping[str, Any]) -> int:
    status = str(ent.get("status") or "")
    if status in ("released_unbilled", "refused"):
        return 0
    if status == "ambiguous_retained":
        micro = ent.get("retained_liability_micro_usd")
        if micro is not None:
            return max(0, int(micro))
        d = billing.to_decimal(ent.get("retained_liability_usd"))
        return int(billing.usd_to_micro(d, rounding="ceil") or 0) if d and d > 0 else 0
    if status == "settled":
        micro = ent.get("actual_micro_usd")
        if micro is not None:
            return max(0, int(micro))
        d = billing.to_decimal(ent.get("actual_usd"))
        if d is not None:
            return int(billing.usd_to_micro(d, rounding="half_up") or 0)
        micro = ent.get("retained_liability_micro_usd")
        if micro is not None:
            return max(0, int(micro))
        d = billing.to_decimal(ent.get("retained_liability_usd"))
        return int(billing.usd_to_micro(d, rounding="ceil") or 0) if d and d > 0 else 0
    return 0


def _active_bound_micro(res: Mapping[str, Any]) -> int:
    micro = res.get("upper_bound_micro_usd")
    if micro is not None:
        return max(0, int(micro))
    d = billing.to_decimal(res.get("upper_bound_usd"))
    if d is None or d <= 0:
        return 0
    return int(billing.usd_to_micro(d, rounding="ceil") or 0)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    raw = str(text).encode("utf-8")
    fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        if os.name == "nt":
            for attempt in range(5):
                try:
                    os.replace(str(tmp), str(path))
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        else:
            os.replace(str(tmp), str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class BudgetCompletionController:
    """Protected allowances, trusted classification, forecasting and handoff.

    Typical workflow::

        ledger = billing.BillingLedger(path, max_cost_usd=10, strict=True)
        ctrl = BudgetCompletionController(
            ledger,
            total_usd=Decimal("10"),
            implementation_usd=Decimal("7"),
            verification_usd=Decimal("2"),
            recovery_usd=Decimal("1"),
        )
        rid = ctrl.reserve(quote, category="implementation", caller_id="worker")
        grant = ctrl.authorize_verification(caller_id="verifier", root_task_id="root")
        vrid = ctrl.reserve(quote, category="verification", caller_id="verifier", grant=grant)
        ctrl.settle(vrid, cost, accepted=True, verification_passed=False)
        rgrant = ctrl.authorize_recovery(caller_id="recovery")
        rrid = ctrl.reserve(quote, category="recovery", caller_id="recovery", grant=rgrant)
    """

    def __init__(
        self,
        ledger: billing.BillingLedger,
        allocation: BudgetAllocation | Mapping[str, Any] | None = None,
        *,
        total_usd: Any = None,
        implementation_usd: Any = None,
        verification_usd: Any = 0,
        recovery_usd: Any = 0,
        state_path: str | Path | None = None,
        trusted_callers: Mapping[str, Any] | None = None,
        trusted_workers: Iterable[str] | None = None,
        trusted_verifiers: Iterable[str] | None = None,
        trusted_recoverers: Iterable[str] | None = None,
        warn_fraction: Any = Decimal("0.8"),
        local_model_authorized: bool = False,
        local_authorized_by: str = "owner",
        clock=None,
    ) -> None:
        if not isinstance(ledger, billing.BillingLedger):
            raise AllocationError("BudgetCompletionController requires a BillingLedger")
        self.ledger = ledger
        self._clock = clock
        self.state_path = (
            Path(state_path)
            if state_path is not None
            else ledger.ledger_path.with_suffix(ledger.ledger_path.suffix + ".completion.json")
        )
        self._lock_path = self.state_path.with_suffix(self.state_path.suffix + ".lock")
        self._thread_lock = _thread_lock_for(self._lock_path)
        self.checkpoint_path = self.state_path.with_suffix(self.state_path.suffix + ".checkpoint.json")
        self.handoff_path = self.state_path.with_suffix(self.state_path.suffix + ".handoff.md")
        self.handoff_json_path = self.state_path.with_suffix(self.state_path.suffix + ".handoff.json")

        requested_alloc: BudgetAllocation | None = None
        if allocation is not None:
            if isinstance(allocation, BudgetAllocation):
                requested_alloc = allocation
            elif isinstance(allocation, Mapping):
                requested_alloc = BudgetAllocation.from_dict(allocation)
            else:
                raise AllocationError("allocation must be BudgetAllocation or mapping")
            if any(x is not None for x in (total_usd, implementation_usd)) or (
                billing.to_decimal(verification_usd) not in (None, Decimal("0"))
            ) or (billing.to_decimal(recovery_usd) not in (None, Decimal("0"))):
                raise AllocationError("pass either allocation or USD allocation fields, not both")
        elif total_usd is not None:
            requested_alloc = BudgetAllocation.from_usd(
                total_usd=total_usd,
                implementation_usd=implementation_usd,
                verification_usd=verification_usd,
                recovery_usd=recovery_usd,
            )

        trusted_explicit = any(
            x is not None
            for x in (trusted_callers, trusted_workers, trusted_verifiers, trusted_recoverers)
        )
        requested_trusted = (
            _normalize_trusted_callers(
                trusted_callers,
                trusted_workers=trusted_workers,
                trusted_verifiers=trusted_verifiers,
                trusted_recoverers=trusted_recoverers,
            )
            if trusted_explicit
            else None
        )
        warn_dec = billing.to_decimal(warn_fraction)
        if warn_dec is None or warn_dec <= 0 or warn_dec > 1:
            raise AllocationError("warn_fraction must be in (0, 1]")
        self._warn_fraction = warn_dec

        with self._locked(save_on_error=False) as state:
            if not state.get("allocation"):
                if requested_alloc is None:
                    cap = billing.to_decimal(ledger.max_cost_usd)
                    total_micro = int(billing.usd_to_micro(cap, rounding="ceil") or 0) if cap and cap > 0 else 0
                    if total_micro <= 0:
                        raise AllocationError(
                            "total_usd is required (ledger has no positive hard ceiling)"
                        )
                    requested_alloc = BudgetAllocation.from_micro(
                        total_micro_usd=total_micro,
                        implementation_micro_usd=total_micro,
                        verification_micro_usd=0,
                        recovery_micro_usd=0,
                    )
                state["allocation"] = requested_alloc.to_dict()
            else:
                persisted = BudgetAllocation.from_dict(state["allocation"])
                if requested_alloc is not None and requested_alloc != persisted:
                    raise AllocationError(
                        "refusing to silently change persisted budget allocations "
                        f"(persisted={persisted.to_dict()}, requested={requested_alloc.to_dict()})"
                    )
                requested_alloc = persisted

            if not state.get("trusted_callers"):
                state["trusted_callers"] = _trusted_to_state(
                    requested_trusted if requested_trusted is not None else DEFAULT_TRUSTED_CALLERS
                )
            elif requested_trusted is not None:
                persisted_trusted = _trusted_from_state(state.get("trusted_callers"))
                if {k: tuple(v) for k, v in requested_trusted.items()} != persisted_trusted:
                    raise AllocationError(
                        "refusing to silently change persisted trusted caller identities"
                    )

            self._validate_hard_ceiling(state, requested_alloc)
            if local_model_authorized:
                state["local_default_authorized"] = True
                state["local_default_authorized_by"] = str(local_authorized_by or "owner")
            self._reconcile_locked(state, self._read_ledger_state())
            self._record_warnings_locked(state, self._read_ledger_state())

        self._allocation = requested_alloc
        self._trusted_callers = _trusted_from_state(state.get("trusted_callers"))

    # ------------------------------------------------------------ plumbing

    def _now(self, now: float | None = None) -> float:
        if now is not None:
            return float(now)
        if self._clock is not None:
            try:
                return float(self._clock())
            except Exception:
                pass
        return time.time()

    def _empty_state(self) -> dict[str, Any]:
        ts = self._now(None)
        return {
            "schema_version": SCHEMA_VERSION,
            "created_at": ts,
            "updated_at": ts,
            "allocation": None,
            "trusted_callers": {},
            "reservations": {},
            "pending_reservations": {},
            "pending_settlements": {},
            "grants": {},
            "verification_failures": {},
            "recovery_entitlements": {},
            "refusals": [],
            "warning_log": [],
            "warnings_recorded": {},
            "work": {},
            "local_authorizations": {},
            "local_default_authorized": False,
            "local_default_authorized_by": "",
            "checkpoint": None,
        }

    def _read_state_unlocked(self) -> dict[str, Any] | None:
        if not self.state_path.exists():
            return None
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _save_state_unlocked(self, state: dict[str, Any]) -> None:
        state["updated_at"] = self._now(None)
        billing._atomic_write_json(self.state_path, state)

    @contextlib.contextmanager
    def _locked(self, *, save: bool = True, save_on_error: bool = True):
        with self._thread_lock:
            with billing._exclusive_file_lock(self._lock_path):
                state = self._read_state_unlocked()
                if state is None:
                    state = self._empty_state()
                for key, value in self._empty_state().items():
                    state.setdefault(key, value)
                try:
                    yield state
                except BaseException:
                    if save and save_on_error:
                        self._save_state_unlocked(state)
                    raise
                else:
                    if save:
                        self._save_state_unlocked(state)

    def _read_ledger_state(self) -> dict[str, Any]:
        with self.ledger._locked_state(mutate=False) as lstate:
            return lstate

    def _validate_hard_ceiling(self, state: Mapping[str, Any], alloc: BudgetAllocation) -> None:
        cap = billing.to_decimal(self.ledger.max_cost_usd)
        if cap is not None and cap > 0:
            cap_scaled = cap * MICRO
            if Decimal(alloc.total_micro_usd) > cap_scaled:
                raise AllocationError(
                    f"allocation total {_micro_to_decimal(alloc.total_micro_usd)} exceeds "
                    f"existing BillingLedger hard ceiling {cap}; refusing to enlarge limits"
                )
        if alloc.total_micro_usd <= 0:
            raise AllocationError("total_usd must be positive")

    # -------------------------------------------------- ledger reconciliation

    @staticmethod
    def _entries_by_reservation(lstate: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        seen_eids: set[str] = set()
        for raw in lstate.get("entries") or ():
            if not isinstance(raw, dict):
                continue
            eid = str(raw.get("entry_id") or "")
            if eid:
                if eid in seen_eids:
                    continue
                seen_eids.add(eid)
            rid = str(raw.get("reservation_id") or "")
            if not rid:
                continue
            ent = dict(raw)
            existing = out.get(rid)
            if existing is None:
                out[rid] = ent
                continue
            # Prefer settled over ambiguous/refused/released and real usage
            # over missing receipts.  Merging a duplicate entry cannot inflate.
            new_settled = ent.get("status") == "settled"
            old_settled = existing.get("status") == "settled"
            if new_settled and not old_settled:
                out[rid] = ent
            elif new_settled and old_settled:
                if existing.get("actual_usd") is None and ent.get("actual_usd") is not None:
                    out[rid] = ent
        return out

    def _reconcile_locked(
        self,
        state: dict[str, Any],
        lstate: Mapping[str, Any],
    ) -> None:
        active = {
            str(rid): res
            for rid, res in (lstate.get("active_reservations") or {}).items()
            if isinstance(res, dict)
        }
        entries = self._entries_by_reservation(lstate)
        reservations = state.setdefault("reservations", {})

        # 1. Adopt or discard crash-window pending reservations.
        for nonce, pending in list((state.get("pending_reservations") or {}).items()):
            if not isinstance(pending, dict):
                state["pending_reservations"].pop(nonce, None)
                continue
            adopted_rid = ""
            for rid, res in active.items():
                if rid in reservations:
                    continue
                q = res.get("quote") if isinstance(res.get("quote"), dict) else {}
                if pending.get("attempt_id") and str(res.get("attempt_id") or "") != str(pending.get("attempt_id")):
                    continue
                if pending.get("request_id") and str(res.get("request_id") or "") != str(pending.get("request_id")):
                    continue
                if pending.get("root_task_id") and str(res.get("root_task_id") or "") != str(pending.get("root_task_id")):
                    continue
                if pending.get("model") and str(q.get("model") or "") != str(pending.get("model")):
                    continue
                if pending.get("endpoint") and str(q.get("endpoint") or "") != str(pending.get("endpoint")):
                    continue
                adopted_rid = rid
                break
            if adopted_rid:
                res = active[adopted_rid]
                reservations[adopted_rid] = {
                    "reservation_id": adopted_rid,
                    "category": pending["category"],
                    "caller_id": pending.get("caller_id", ""),
                    "grant_id": pending.get("grant_id", ""),
                    "root_task_id": str(res.get("root_task_id") or pending.get("root_task_id") or ""),
                    "child_id": str(res.get("child_id") or pending.get("child_id") or ""),
                    "attempt_id": str(res.get("attempt_id") or pending.get("attempt_id") or ""),
                    "request_id": str(res.get("request_id") or pending.get("request_id") or ""),
                    "retry_of": str(res.get("retry_of") or pending.get("retry_of") or ""),
                    "bound_micro_usd": _active_bound_micro(res),
                    "created_at": float(pending.get("created_at") or self._now(None)),
                    "status": "active",
                    "outcome_recorded": False,
                    "recovered_from_pending": True,
                }
                grant_id = str(pending.get("grant_id") or "")
                grant = (state.get("grants") or {}).get(grant_id)
                if isinstance(grant, dict) and grant_id not in state.get("_recovered_grant_ids", []):
                    grant["uses_used"] = int(grant.get("uses_used") or 0) + 1
                    grant["last_used_at"] = self._now(None)
                    if grant.get("category") == CATEGORY_RECOVERY and pending.get("failure_id"):
                        ent = (state.get("recovery_entitlements") or {}).get(str(pending["failure_id"]))
                        if isinstance(ent, dict):
                            ent["consumed"] = True
                            ent["reservation_id"] = adopted_rid
            state["pending_reservations"].pop(nonce, None)

        # 2. Refresh each mapped reservation from authoritative ledger state.
        for rid, meta in list(reservations.items()):
            if not isinstance(meta, dict):
                continue
            if rid in active:
                res = active[rid]
                meta["bound_micro_usd"] = _active_bound_micro(res)
                if meta.get("status") not in ("settled", "released", "ambiguous", "stale_hold"):
                    meta["status"] = "active"
                continue
            ent = entries.get(rid)
            if ent is not None:
                status = str(ent.get("status") or "")
                charge = _entry_charge_micro(ent)
                meta["charge_micro_usd"] = charge
                meta["entry_id"] = str(ent.get("entry_id") or "")
                if status == "settled":
                    meta["status"] = "settled"
                elif status == "ambiguous_retained":
                    meta["status"] = "ambiguous"
                elif status == "released_unbilled":
                    meta["status"] = "released"
                elif status == "refused":
                    meta["status"] = "refused"
                else:
                    meta["status"] = status or "settled"
                # Apply verification outcome from pending settlement or from
                # the durable entry itself (e.g. imported late receipt).
                pending_settle = (state.get("pending_settlements") or {}).get(rid)
                if not meta.get("outcome_recorded") and meta.get("category") == CATEGORY_VERIFICATION:
                    if isinstance(pending_settle, dict):
                        vp = pending_settle.get("verification_passed")
                        accepted = pending_settle.get("accepted", True)
                        work_id = str(pending_settle.get("work_id") or "")
                        reason = str(pending_settle.get("reason") or "")
                    else:
                        vp = None
                        accepted = bool(ent.get("accepted_outcome", True))
                        work_id = ""
                        reason = ""
                    if status in ("settled", "ambiguous_retained"):
                        self._apply_verification_outcome_locked(
                            state, meta, ent, verification_passed=vp, accepted=accepted,
                            work_id=work_id, reason=reason,
                        )
            else:
                if meta.get("status") == "active":
                    # A hold vanished from the ledger without a receipt: keep
                    # its bound conservatively reserved rather than silently
                    # releasing protected funds.
                    meta["status"] = "stale_hold"
                if not meta.get("outcome_recorded") and meta.get("category") == CATEGORY_VERIFICATION:
                    pass
            state.get("pending_settlements", {}).pop(rid, None)

        # Clear any pending settlement whose ledger write did not land.
        for rid in list((state.get("pending_settlements") or {}).keys()):
            if rid not in entries:
                state["pending_settlements"].pop(rid, None)

    def _apply_verification_outcome_locked(
        self,
        state: dict[str, Any],
        meta: dict[str, Any],
        ent: Mapping[str, Any],
        *,
        verification_passed: bool | None,
        accepted: bool,
        work_id: str,
        reason: str,
    ) -> None:
        if meta.get("category") != CATEGORY_VERIFICATION or meta.get("outcome_recorded"):
            return
        if verification_passed is None:
            if ent.get("accepted_outcome") is False or accepted is False:
                passed = False
            else:
                passed = True
        else:
            passed = bool(verification_passed)
        meta["verification_passed"] = passed
        meta["outcome_recorded"] = True
        rid = str(meta.get("reservation_id") or "")
        if passed:
            if work_id:
                self._mark_work_verified_locked(
                    state, work_id, evidence=[f"verification:{rid}"]
                )
            return
        failure_id = f"vf_{rid}"
        failures = state.setdefault("verification_failures", {})
        failure = failures.get(failure_id)
        if not isinstance(failure, dict):
            failure = {
                "failure_id": failure_id,
                "verification_reservation_id": rid,
                "root_task_id": str(meta.get("root_task_id") or ""),
                "caller_id": str(meta.get("caller_id") or ""),
                "reason": str(reason or ent.get("finish_reason") or "verification_failed"),
                "status": "failed",
                "recorded_at": self._now(None),
            }
            failures[failure_id] = failure
        meta["failure_id"] = failure_id
        entitlements = state.setdefault("recovery_entitlements", {})
        if failure_id not in entitlements:
            entitlements[failure_id] = {
                "failure_id": failure_id,
                "available": True,
                "grant_id": "",
                "consumed": False,
                "reservation_id": "",
                "created_at": self._now(None),
            }

    def _committed_by_category_locked(
        self,
        state: Mapping[str, Any],
        lstate: Mapping[str, Any],
    ) -> dict[str, int]:
        active = lstate.get("active_reservations") or {}
        entries = self._entries_by_reservation(lstate)
        committed = {cat: 0 for cat in CATEGORIES}
        for rid, meta in (state.get("reservations") or {}).items():
            if not isinstance(meta, dict):
                continue
            cat = str(meta.get("category") or "")
            if cat not in committed:
                continue
            if rid in active and isinstance(active[rid], dict):
                committed[cat] += _active_bound_micro(active[rid])
                continue
            ent = entries.get(rid)
            if ent is not None:
                committed[cat] += _entry_charge_micro(ent)
                continue
            if meta.get("status") in ("active", "stale_hold"):
                committed[cat] += max(0, int(meta.get("bound_micro_usd") or 0))
        return committed

    def _remaining_locked(
        self,
        state: Mapping[str, Any],
        lstate: Mapping[str, Any],
        category: str,
    ) -> int:
        alloc = BudgetAllocation.from_dict(state["allocation"])
        committed = self._committed_by_category_locked(state, lstate)
        return max(0, alloc.micro_for(category) - committed.get(category, 0))

    # ------------------------------------------------------------- warnings

    def _record_warnings_locked(
        self,
        state: dict[str, Any],
        lstate: Mapping[str, Any],
    ) -> None:
        alloc = BudgetAllocation.from_dict(state["allocation"])
        committed = self._committed_by_category_locked(state, lstate)
        recorded = state.setdefault("warnings_recorded", {})
        log = state.setdefault("warning_log", [])
        now = self._now(None)
        for cat in CATEGORIES:
            limit = alloc.micro_for(cat)
            spent = committed.get(cat, 0)
            if limit <= 0:
                level = "exhausted" if spent >= 0 else ""
                if level and recorded.get(cat) not in ("exhausted",):
                    recorded[cat] = "exhausted"
                    log.append({
                        "category": cat, "level": "exhausted",
                        "allocated_micro_usd": limit, "committed_micro_usd": spent,
                        "remaining_micro_usd": 0, "timestamp": now,
                        "message": f"{cat} allowance is $0.00 (no protected funds).",
                    })
                continue
            if spent >= limit:
                level = "exhausted"
            elif Decimal(spent) >= Decimal(limit) * self._warn_fraction:
                level = "approaching"
            else:
                level = ""
            if not level:
                recorded.pop(cat, None)
                continue
            if recorded.get(cat) != level:
                recorded[cat] = level
                remaining = max(0, limit - spent)
                msg = (
                    f"{cat} allowance exhausted (${_micro_to_decimal(spent)} of "
                    f"${_micro_to_decimal(limit)} committed)."
                    if level == "exhausted"
                    else f"{cat} allowance approaching exhaustion "
                    f"(${_micro_to_decimal(spent)} of ${_micro_to_decimal(limit)} committed; "
                    f"${_micro_to_decimal(remaining)} remaining)."
                )
                log.append({
                    "category": cat,
                    "level": level,
                    "allocated_micro_usd": limit,
                    "committed_micro_usd": spent,
                    "remaining_micro_usd": remaining,
                    "timestamp": now,
                    "message": msg,
                })

    # ------------------------------------------------------------- identity

    def _record_refusal_locked(
        self,
        state: dict[str, Any],
        *,
        reason_code: str,
        message: str,
        category: str = "",
        caller_id: str = "",
        quote: Any = None,
    ) -> None:
        state.setdefault("refusals", []).append({
            "refusal_id": f"ref_{uuid.uuid4().hex[:12]}",
            "reason_code": str(reason_code),
            "message": str(message),
            "category": str(category),
            "caller_id": str(caller_id),
            "root_task_id": str(getattr(quote, "root_task_id", "") or ""),
            "child_id": str(getattr(quote, "child_id", "") or ""),
            "retry_of": str(getattr(quote, "retry_of", "") or ""),
            "role": str(getattr(quote, "role", "") or ""),
            "model": str(getattr(quote, "model", "") or ""),
            "provider": str(getattr(quote, "provider", "") or ""),
            "timestamp": self._now(None),
        })

    def _refuse_locked(
        self,
        state: dict[str, Any],
        *,
        reason_code: str,
        message: str,
        category: str = "",
        caller_id: str = "",
        quote: Any = None,
        exc_cls: type[BudgetCompletionRefusal] = BudgetCompletionRefusal,
    ) -> None:
        self._record_refusal_locked(
            state,
            reason_code=reason_code,
            message=message,
            category=category,
            caller_id=caller_id,
            quote=quote,
        )
        self._save_state_unlocked(state)
        raise exc_cls(
            message, reason_code=reason_code, category=category
        )

    @staticmethod
    def _extract_token(grant: Any) -> str:
        if grant is None:
            return ""
        if isinstance(grant, OperationGrant):
            return str(grant.token or "")
        if isinstance(grant, Mapping):
            return str(grant.get("token") or "")
        return str(grant or "")

    def _find_grant_locked(
        self,
        state: Mapping[str, Any],
        grant: Any,
    ) -> tuple[str, dict[str, Any] | None]:
        token = self._extract_token(grant)
        if not token:
            return "", None
        for gid, rec in (state.get("grants") or {}).items():
            if not isinstance(rec, dict):
                continue
            stored = str(rec.get("token") or "")
            if stored and secrets.compare_digest(stored, token):
                return str(gid), rec
        return "", None

    def _validate_and_classify_locked(
        self,
        state: dict[str, Any],
        quote: Any,
        category: str,
        caller_id: str,
        grant: Any,
    ) -> tuple[str, dict[str, Any] | None]:
        cat = str(category or "").strip().lower()
        if cat not in CATEGORIES:
            self._refuse_locked(
                state,
                reason_code="unknown_category",
                message=f"Unknown budget category: {category!r}",
                category=str(category or ""),
                caller_id=caller_id,
                quote=quote,
            )
        trusted = _trusted_from_state(state.get("trusted_callers") or {})
        cid = str(caller_id or "").strip()
        ops = trusted.get(cid)
        if not cid or ops is None:
            self._refuse_locked(
                state,
                reason_code="untrusted_caller",
                message=(
                    f"Caller {caller_id!r} is not a trusted identity; refusing "
                    f"{cat} reservation."
                ),
                category=cat,
                caller_id=caller_id,
                quote=quote,
                exc_cls=UntrustedOperationRefusal,
            )
        if cat not in ops:
            self._refuse_locked(
                state,
                reason_code="untrusted_operation",
                message=(
                    f"Caller {cid!r} is trusted only for {list(ops)}; refusing "
                    f"protected {cat} reservation (quote labels cannot reclassify work)."
                ),
                category=cat,
                caller_id=cid,
                quote=quote,
                exc_cls=UntrustedOperationRefusal,
            )

        if cat == CATEGORY_IMPLEMENTATION:
            return cat, None

        gid, grec = self._find_grant_locked(state, grant)
        if not grec:
            self._refuse_locked(
                state,
                reason_code="grant_required",
                message=f"{cat} reservation requires a controller-issued authorization grant.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        assert grec is not None
        if str(grec.get("revoked") or ""):
            self._refuse_locked(
                state,
                reason_code="grant_revoked",
                message=f"Authorization grant for {cat} has been revoked.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        if str(grec.get("category") or "") != cat:
            self._refuse_locked(
                state,
                reason_code="grant_category_mismatch",
                message=(
                    f"Authorization grant is for {grec.get('category')!r}, not {cat!r}."
                ),
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        if str(grec.get("caller_id") or "") != cid:
            self._refuse_locked(
                state,
                reason_code="grant_caller_mismatch",
                message=(
                    f"Authorization grant is bound to caller {grec.get('caller_id')!r}, "
                    f"not {cid!r}."
                ),
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        used = int(grec.get("uses_used") or 0)
        max_uses = int(grec.get("max_uses") or 1)
        if used >= max_uses:
            self._refuse_locked(
                state,
                reason_code="grant_exhausted",
                message=f"Authorization grant for {cat} has already been used.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        expires_at = grec.get("expires_at")
        if expires_at is not None and self._now(None) > float(expires_at):
            self._refuse_locked(
                state,
                reason_code="grant_expired",
                message=f"Authorization grant for {cat} has expired.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )

        qroot = str(getattr(quote, "root_task_id", "") or "")
        qchild = str(getattr(quote, "child_id", "") or "")
        qretry = str(getattr(quote, "retry_of", "") or "")
        qattempt = str(getattr(quote, "attempt_id", "") or "")
        qrequest = str(getattr(quote, "request_id", "") or "")
        bound_root = str(grec.get("root_task_id") or "")
        if bound_root and bound_root != qroot:
            self._refuse_locked(
                state,
                reason_code="grant_scope_mismatch",
                message=f"Authorization grant root {bound_root!r} does not match quote root {qroot!r}.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        bound_child = str(grec.get("child_id") or "")
        if (bound_child or qchild) and bound_child != qchild:
            self._refuse_locked(
                state,
                reason_code="grant_scope_mismatch",
                message=(
                    f"Authorization grant child scope {bound_child!r} does not match "
                    f"quote child {qchild!r}."
                ),
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        if qretry and str(grec.get("retry_of") or "") != qretry:
            self._refuse_locked(
                state,
                reason_code="grant_scope_mismatch",
                message="Retry quote is not covered by this authorization grant.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        if grec.get("retry_of") and qretry != str(grec["retry_of"]):
            self._refuse_locked(
                state,
                reason_code="grant_scope_mismatch",
                message="Authorization grant is bound to a different retry chain.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        if grec.get("attempt_id") and qattempt != str(grec["attempt_id"]):
            self._refuse_locked(
                state,
                reason_code="grant_scope_mismatch",
                message="Authorization grant is bound to a different attempt.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        if grec.get("request_id") and qrequest != str(grec["request_id"]):
            self._refuse_locked(
                state,
                reason_code="grant_scope_mismatch",
                message="Authorization grant is bound to a different request.",
                category=cat,
                caller_id=cid,
                quote=quote,
            )
        for field_name in ("provider", "model", "endpoint"):
            bound = str(grec.get(field_name) or "")
            if bound and str(getattr(quote, field_name, "") or "") != bound:
                self._refuse_locked(
                    state,
                    reason_code="grant_scope_mismatch",
                    message=f"Authorization grant is bound to a different {field_name}.",
                    category=cat,
                    caller_id=cid,
                    quote=quote,
                )

        if cat == CATEGORY_RECOVERY:
            failure_id = str(grec.get("recovery_of_failed_verification") or "")
            failure = (state.get("verification_failures") or {}).get(failure_id)
            if not isinstance(failure, dict) or failure.get("status") != "failed":
                self._refuse_locked(
                    state,
                    reason_code="recovery_not_eligible",
                    message="Recovery allowance requires a recorded failed verification.",
                    category=cat,
                    caller_id=cid,
                    quote=quote,
                )
            entitlement = (state.get("recovery_entitlements") or {}).get(failure_id)
            if not isinstance(entitlement, dict) or entitlement.get("consumed"):
                self._refuse_locked(
                    state,
                    reason_code="recovery_already_used",
                    message="Recovery entitlement for this failed verification is already consumed.",
                    category=cat,
                    caller_id=cid,
                    quote=quote,
                )
            if str(entitlement.get("grant_id") or "") != gid:
                self._refuse_locked(
                    state,
                    reason_code="recovery_grant_mismatch",
                    message="Recovery grant does not match the active recovery entitlement.",
                    category=cat,
                    caller_id=cid,
                    quote=quote,
                )
        return cat, grec

    # ------------------------------------------------------------ grants

    def authorize_verification(
        self,
        caller_id: str = "verifier",
        *,
        root_task_id: str = "",
        attempt_id: str = "",
        child_id: str = "",
        retry_of: str = "",
        provider: str = "",
        model: str = "",
        endpoint: str = "",
        reason: str = "",
        authorized_by: str = "owner",
        max_uses: int = 1,
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> OperationGrant:
        return self._issue_grant(
            CATEGORY_VERIFICATION,
            caller_id,
            root_task_id=root_task_id,
            attempt_id=attempt_id,
            child_id=child_id,
            retry_of=retry_of,
            provider=provider,
            model=model,
            endpoint=endpoint,
            reason=reason,
            authorized_by=authorized_by,
            max_uses=max_uses,
            ttl_seconds=ttl_seconds,
            now=now,
        )

    def authorize_recovery(
        self,
        caller_id: str = "recovery",
        *,
        failed_verification_id: str = "",
        root_task_id: str = "",
        reason: str = "",
        authorized_by: str = "owner",
        max_uses: int = 1,
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> OperationGrant:
        ts = self._now(now)
        with self._locked() as state:
            self._reconcile_locked(state, self._read_ledger_state())
            trusted = _trusted_from_state(state.get("trusted_callers") or {})
            cid = str(caller_id or "").strip()
            if cid not in trusted or CATEGORY_RECOVERY not in trusted[cid]:
                self._refuse_locked(
                    state,
                    reason_code="untrusted_operation",
                    message=f"Caller {caller_id!r} is not trusted for recovery operations.",
                    category=CATEGORY_RECOVERY,
                    caller_id=cid,
                )
            failures = state.get("verification_failures") or {}
            fid = str(failed_verification_id or "")
            failure: dict[str, Any] | None = None
            if fid:
                cand = failures.get(fid)
                if isinstance(cand, dict):
                    failure = cand
            else:
                candidates = [
                    f for f in failures.values()
                    if isinstance(f, dict)
                    and f.get("status") == "failed"
                    and (not root_task_id or str(f.get("root_task_id") or "") == str(root_task_id))
                ]
                candidates.sort(key=lambda f: float(f.get("recorded_at") or 0.0))
                if candidates:
                    failure = candidates[-1]
                    fid = str(failure.get("failure_id") or "")
            if not isinstance(failure, dict) or failure.get("status") != "failed":
                self._refuse_locked(
                    state,
                    reason_code="recovery_not_eligible",
                    message=(
                        "Recovery allowance can only be authorized after a recorded "
                        "failed verification."
                    ),
                    category=CATEGORY_RECOVERY,
                    caller_id=cid,
                )
            if root_task_id and failure.get("root_task_id") and str(failure.get("root_task_id")) != str(root_task_id):
                self._refuse_locked(
                    state,
                    reason_code="recovery_not_eligible",
                    message="Failed verification belongs to a different root task.",
                    category=CATEGORY_RECOVERY,
                    caller_id=cid,
                )
            entitlement = (state.get("recovery_entitlements") or {}).get(fid)
            if not isinstance(entitlement, dict):
                entitlement = {
                    "failure_id": fid,
                    "available": True,
                    "grant_id": "",
                    "consumed": False,
                    "reservation_id": "",
                    "created_at": ts,
                }
                state.setdefault("recovery_entitlements", {})[fid] = entitlement
            if entitlement.get("consumed") or entitlement.get("grant_id"):
                self._refuse_locked(
                    state,
                    reason_code="recovery_already_used",
                    message="Recovery entitlement for this failed verification already has a grant.",
                    category=CATEGORY_RECOVERY,
                    caller_id=cid,
                )
            gid, token = self._new_grant_locked(
                state,
                category=CATEGORY_RECOVERY,
                caller_id=cid,
                root_task_id=str(failure.get("root_task_id") or root_task_id or ""),
                reason=reason,
                authorized_by=authorized_by,
                max_uses=max_uses,
                ttl_seconds=ttl_seconds,
                ts=ts,
                recovery_of_failed_verification=fid,
            )
            entitlement["grant_id"] = gid
            rec = state["grants"][gid]
            return OperationGrant(
                grant_id=gid,
                token=token,
                category=CATEGORY_RECOVERY,
                caller_id=cid,
                root_task_id=str(rec["root_task_id"]),
                recovery_of_failed_verification=fid,
                reason=reason,
                authorized_by=str(authorized_by or "owner"),
                max_uses=int(max_uses),
            )

    def _new_grant_locked(
        self,
        state: dict[str, Any],
        *,
        category: str,
        caller_id: str,
        root_task_id: str = "",
        attempt_id: str = "",
        child_id: str = "",
        retry_of: str = "",
        provider: str = "",
        model: str = "",
        endpoint: str = "",
        reason: str = "",
        authorized_by: str = "owner",
        max_uses: int = 1,
        ttl_seconds: float | None = None,
        ts: float = 0.0,
        recovery_of_failed_verification: str = "",
    ) -> tuple[str, str]:
        gid = f"grant_{uuid.uuid4().hex[:16]}"
        token = f"bcg_{secrets.token_urlsafe(32)}"
        if int(max_uses) < 1:
            raise AllocationError("max_uses must be >= 1")
        state.setdefault("grants", {})[gid] = {
            "grant_id": gid,
            "token": token,
            "category": category,
            "caller_id": caller_id,
            "root_task_id": root_task_id,
            "attempt_id": attempt_id,
            "child_id": child_id,
            "retry_of": retry_of,
            "provider": provider,
            "model": model,
            "endpoint": endpoint,
            "reason": reason,
            "authorized_by": str(authorized_by or "owner"),
            "recovery_of_failed_verification": recovery_of_failed_verification,
            "max_uses": int(max_uses),
            "uses_used": 0,
            "created_at": ts,
            "expires_at": (ts + float(ttl_seconds)) if ttl_seconds is not None else None,
            "revoked": False,
        }
        return gid, token

    def _issue_grant(
        self,
        category: str,
        caller_id: str,
        *,
        root_task_id: str = "",
        attempt_id: str = "",
        child_id: str = "",
        retry_of: str = "",
        provider: str = "",
        model: str = "",
        endpoint: str = "",
        reason: str = "",
        authorized_by: str = "owner",
        max_uses: int = 1,
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> OperationGrant:
        ts = self._now(now)
        with self._locked() as state:
            trusted = _trusted_from_state(state.get("trusted_callers") or {})
            cid = str(caller_id or "").strip()
            if cid not in trusted or category not in trusted[cid]:
                self._refuse_locked(
                    state,
                    reason_code="untrusted_operation",
                    message=f"Caller {caller_id!r} is not trusted for {category} operations.",
                    category=category,
                    caller_id=cid,
                )
            gid, token = self._new_grant_locked(
                state,
                category=category,
                caller_id=cid,
                root_task_id=root_task_id,
                attempt_id=attempt_id,
                child_id=child_id,
                retry_of=retry_of,
                provider=provider,
                model=model,
                endpoint=endpoint,
                reason=reason,
                authorized_by=authorized_by,
                max_uses=max_uses,
                ttl_seconds=ttl_seconds,
                ts=ts,
            )
            return OperationGrant(
                grant_id=gid,
                token=token,
                category=category,
                caller_id=cid,
                root_task_id=root_task_id,
                attempt_id=attempt_id,
                child_id=child_id,
                retry_of=retry_of,
                reason=reason,
                authorized_by=str(authorized_by or "owner"),
                max_uses=int(max_uses),
            )

    # Compatibility alias: explicit authorized operation grant.
    def authorize(self, category: str, caller_id: str = "", **kwargs: Any) -> OperationGrant:
        cat = str(category or "").strip().lower()
        if cat == CATEGORY_VERIFICATION:
            return self.authorize_verification(caller_id or "verifier", **kwargs)
        if cat == CATEGORY_RECOVERY:
            return self.authorize_recovery(caller_id or "recovery", **kwargs)
        raise AllocationError("authorize() supports verification or recovery grants")

    def grant_verification(self, *args: Any, **kwargs: Any) -> OperationGrant:
        return self.authorize_verification(*args, **kwargs)

    def grant_recovery(self, *args: Any, **kwargs: Any) -> OperationGrant:
        return self.authorize_recovery(*args, **kwargs)

    def revoke_grant(self, grant: Any) -> bool:
        with self._locked() as state:
            gid, rec = self._find_grant_locked(state, grant)
            if not rec:
                return False
            rec["revoked"] = True
            return True

    # ----------------------------------------------------------- reservation

    def reserve(
        self,
        quote: Any,
        category: str = CATEGORY_IMPLEMENTATION,
        caller_id: str = "",
        grant: Any = None,
        *,
        now: float | None = None,
        routing_check: Any = None,
        routing_update: Any = None,
    ) -> str:
        """Reserve under the protected controller, journal-first.

        WP-9306: optional ``routing_check``/``routing_update`` carry the
        WP-9621 cutover callbacks through the controller so the routing
        decision is revalidated/committed in the SAME durable ledger write
        as the protected reservation (controller-first lock ordering is
        preserved). A ledger that cannot carry the callbacks is refused
        BEFORE any reservation exists; a controller journal failure after
        the ledger write rolls the reservation back (exactly one
        reservation or none).
        """
        ts = self._now(now)
        with self._locked() as state:
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            cat, grec = self._validate_and_classify_locked(
                state, quote, category, caller_id, grant
            )
            alloc = BudgetAllocation.from_dict(state["allocation"])
            bound_micro = _quote_bound_micro(quote)
            quote_mode = str(
                getattr(quote, "billing_mode", billing.BILLING_METERED_API) or ""
            )
            if quote_mode == billing.BILLING_METERED_API and bound_micro <= 0:
                self._refuse_locked(
                    state,
                    reason_code="non_positive_bound",
                    message=(
                        "Metered quote has no positive defensible/upper cost bound; "
                        "refusing to reserve against protected allowances."
                    ),
                    category=cat,
                    caller_id=caller_id,
                    quote=quote,
                )
            committed = self._committed_by_category_locked(state, lstate)
            total_committed = sum(int(v) for v in committed.values())
            if total_committed + bound_micro > alloc.total_micro_usd:
                self._refuse_locked(
                    state,
                    reason_code="total_ceiling_exceeded",
                    message=(
                        f"Total allocation ceiling would be exceeded: reserving "
                        f"${_micro_to_decimal(bound_micro)} with "
                        f"${_micro_to_decimal(total_committed)} committed of "
                        f"${_micro_to_decimal(alloc.total_micro_usd)} total allocation."
                    ),
                    category=cat,
                    caller_id=caller_id,
                    quote=quote,
                )
            remaining = alloc.micro_for(cat) - committed.get(cat, 0)
            if bound_micro > remaining:
                msg = (
                    f"Protected {cat} allowance would be exceeded: reserving "
                    f"${_micro_to_decimal(bound_micro)} with only "
                    f"${_micro_to_decimal(max(0, remaining))} remaining "
                    f"(${_micro_to_decimal(alloc.micro_for(cat))} allocated, "
                    f"${_micro_to_decimal(committed.get(cat, 0))} committed)."
                )
                self._refuse_locked(
                    state,
                    reason_code="category_cap_exceeded",
                    message=msg,
                    category=cat,
                    caller_id=caller_id,
                    quote=quote,
                )

            carry_routing = routing_check is not None \
                or routing_update is not None
            if carry_routing:
                # Fail closed BEFORE any reservation intent is journaled:
                # the composed operation must never silently drop a cutover
                # callback, and a refusal must never persist a stale pending
                # intent on disk (WP9306-F07).
                try:
                    import inspect as _inspect
                    ledger_params = _inspect.signature(
                        self.ledger.reserve).parameters
                except (TypeError, ValueError):
                    ledger_params = {}
                missing = [name for name, cb in
                           (("routing_check", routing_check),
                            ("routing_update", routing_update))
                           if cb is not None and name not in ledger_params]
                if missing:
                    self._refuse_locked(
                        state,
                        reason_code="routing_callback_unsupported",
                        message=(
                            "Protected-budget reservation cannot carry the "
                            f"WP-9621 routing callback(s) {missing}; refusing "
                            "before egress rather than dropping cutover "
                            "authority."
                        ),
                        category=cat,
                        caller_id=caller_id,
                        quote=quote,
                    )
            # Journal an intent before calling the billing ledger so a crash
            # between the two durable writes cannot lose category ownership.
            nonce = uuid.uuid4().hex
            grant_id = str(grec.get("grant_id") if grec else "") or ""
            failure_id = ""
            if cat == CATEGORY_RECOVERY and grec:
                failure_id = str(grec.get("recovery_of_failed_verification") or "")
            state.setdefault("pending_reservations", {})[nonce] = {
                "category": cat,
                "caller_id": str(caller_id or ""),
                "grant_id": grant_id,
                "failure_id": failure_id,
                "attempt_id": str(getattr(quote, "attempt_id", "") or ""),
                "request_id": str(getattr(quote, "request_id", "") or ""),
                "root_task_id": str(getattr(quote, "root_task_id", "") or ""),
                "child_id": str(getattr(quote, "child_id", "") or ""),
                "retry_of": str(getattr(quote, "retry_of", "") or ""),
                "model": str(getattr(quote, "model", "") or ""),
                "endpoint": str(getattr(quote, "endpoint", "") or ""),
                "bound_micro_usd": bound_micro,
                "created_at": ts,
            }
            self._save_state_unlocked(state)
            try:
                if carry_routing:
                    rid = self.ledger.reserve(
                        quote, now=ts,
                        routing_check=routing_check,
                        routing_update=routing_update)
                else:
                    rid = self.ledger.reserve(quote, now=ts)
            except Exception:
                state["pending_reservations"].pop(nonce, None)
                raise
            active = (self._read_ledger_state().get("active_reservations") or {}).get(rid)
            actual_bound = _active_bound_micro(active) if isinstance(active, dict) else bound_micro
            grant_charged = False
            try:
                state.setdefault("reservations", {})[rid] = {
                    "reservation_id": rid,
                    "category": cat,
                    "caller_id": str(caller_id or ""),
                    "grant_id": grant_id,
                    "root_task_id": str(getattr(quote, "root_task_id", "") or ""),
                    "child_id": str(getattr(quote, "child_id", "") or ""),
                    "attempt_id": str(getattr(quote, "attempt_id", "") or ""),
                    "request_id": str(getattr(quote, "request_id", "") or ""),
                    "retry_of": str(getattr(quote, "retry_of", "") or ""),
                    "provider": str(getattr(quote, "provider", "") or ""),
                    "model": str(getattr(quote, "model", "") or ""),
                    "endpoint": str(getattr(quote, "endpoint", "") or ""),
                    "bound_micro_usd": int(actual_bound),
                    "created_at": ts,
                    "status": "active",
                    "outcome_recorded": False,
                }
                state["pending_reservations"].pop(nonce, None)
                if grec:
                    grec["uses_used"] = int(grec.get("uses_used") or 0) + 1
                    grec["last_used_at"] = ts
                    grant_charged = True
                    if cat == CATEGORY_RECOVERY:
                        entitlement = (state.get("recovery_entitlements") or {}).get(failure_id)
                        if isinstance(entitlement, dict):
                            entitlement["consumed"] = True
                            entitlement["reservation_id"] = rid
                # WP9306-F07: the durable controller journal write that takes
                # ownership of the reservation happens INSIDE this
                # rollback-protected region. A journal write failure must
                # reach the rollback below and release the ledger hold
                # (exactly one reservation or none) instead of leaving an
                # orphan active hold behind.
                self._save_state_unlocked(state)
            except Exception:
                state["pending_reservations"].pop(nonce, None)
                state.setdefault("reservations", {}).pop(rid, None)
                if grant_charged:
                    grec["uses_used"] = max(0, int(grec.get("uses_used") or 0) - 1)
                # Composed WP-9306 operation: the controller journal could
                # not own the reservation, so roll it back -- exactly one
                # reservation or none, never an orphan protected hold.
                try:
                    self.ledger.release_unbilled(
                        rid, reason="controller_journal_failure")
                except Exception:
                    pass
                try:
                    self._save_state_unlocked(state)
                except Exception:
                    pass
                raise
            lstate2 = self._read_ledger_state()
            self._reconcile_locked(state, lstate2)
            self._record_warnings_locked(state, lstate2)
            return rid

    def reserve_implementation(self, quote: Any, caller_id: str = "worker", *, now: float | None = None) -> str:
        return self.reserve(quote, CATEGORY_IMPLEMENTATION, caller_id, None, now=now)

    def reserve_verification(
        self,
        quote: Any,
        grant: Any = None,
        caller_id: str = "verifier",
        *,
        now: float | None = None,
    ) -> str:
        return self.reserve(quote, CATEGORY_VERIFICATION, caller_id, grant, now=now)

    def reserve_recovery(
        self,
        quote: Any,
        grant: Any = None,
        caller_id: str = "recovery",
        *,
        now: float | None = None,
    ) -> str:
        return self.reserve(quote, CATEGORY_RECOVERY, caller_id, grant, now=now)

    def settle(
        self,
        reservation_id: str,
        cost: billing.AttemptCost,
        *,
        seconds: float = 0.0,
        site: str = "call",
        finish_reason: str = "",
        accepted: bool = True,
        verification_passed: bool | None = None,
        work_id: str = "",
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = self._now(now)
        rid = str(reservation_id)
        with self._locked() as state:
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            meta = (state.get("reservations") or {}).get(rid)
            # Record the intended outcome before the ledger write so restart
            # recovery can apply an explicit verification failure exactly once.
            state.setdefault("pending_settlements", {})[rid] = {
                "verification_passed": verification_passed,
                "accepted": bool(accepted),
                "work_id": str(work_id or ""),
                "reason": str(reason or finish_reason or ""),
                "timestamp": ts,
            }
            self._save_state_unlocked(state)
            try:
                entry = self.ledger.settle(
                    rid,
                    cost,
                    seconds=seconds,
                    site=site,
                    finish_reason=finish_reason,
                    accepted=accepted,
                    now=ts,
                )
            except Exception:
                state.get("pending_settlements", {}).pop(rid, None)
                raise
            lstate2 = self._read_ledger_state()
            if isinstance(meta, dict):
                meta["settlement_finish_reason"] = str(finish_reason or "")
            self._reconcile_locked(state, lstate2)
            state.get("pending_settlements", {}).pop(rid, None)
            self._record_warnings_locked(state, lstate2)
            return dict(entry)

    def release_unbilled(
        self,
        reservation_id: str,
        *,
        reason: str = "",
        status_code: int | None = None,
        now: float | None = None,
    ) -> None:
        rid = str(reservation_id)
        with self._locked() as state:
            self.ledger.release_unbilled(
                rid, reason=reason, status_code=status_code, now=self._now(now)
            )
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            self._record_warnings_locked(state, lstate)

    def mark_dispatched(self, reservation_id: str, *, now: float | None = None) -> None:
        self.ledger.mark_dispatched(str(reservation_id), now=self._now(now))

    def record_wire_post(self, reservation_id: str) -> int:
        return int(self.ledger.record_wire_post(str(reservation_id)))

    def export_receipt(self, *, output_path: str | Path | None = None, now: float | None = None) -> dict[str, Any]:
        return self.ledger.export_receipt(output_path=output_path, now=self._now(now))

    def retain_ambiguous(
        self,
        reservation_id: str,
        *,
        reason: str = "",
        poison: bool = False,
        now: float | None = None,
    ) -> None:
        with self._locked() as state:
            self.ledger.retain_ambiguous(
                str(reservation_id), reason=reason, poison=poison, now=self._now(now)
            )
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            self._record_warnings_locked(state, lstate)

    def reconcile_late_receipt(
        self,
        reservation_id: str,
        actual_usd: Any,
        *,
        note: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Apply a late receipt for an ambiguous/missing-usage hold once."""
        rid = str(reservation_id)
        validated_usd = _validated_nonnegative_decimal(actual_usd, "actual_usd")
        with self._locked() as state:
            changed = self.ledger.reconcile_ambiguous(
                rid, validated_usd,
                note=note, now=self._now(now),
            )
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            self._record_warnings_locked(state, lstate)
            meta = (state.get("reservations") or {}).get(rid) or {}
            return {
                "reservation_id": rid,
                "applied": bool(changed),
                "category": str(meta.get("category") or ""),
                "charge_micro_usd": int(meta.get("charge_micro_usd") or 0),
                "status": str(meta.get("status") or ""),
            }

    def reconcile_ambiguous(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.reconcile_late_receipt(*args, **kwargs)

    def import_receipt(
        self,
        source: Any,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        with self._locked() as state:
            result = self.ledger.import_receipt(source, now=self._now(now))
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            self._record_warnings_locked(state, lstate)
            result = dict(result)
            result["category_committed_micro_usd"] = self._committed_by_category_locked(
                state, lstate
            )
            return result

    reconcile_receipt = import_receipt
    merge_export = import_receipt
    merge_receipt = import_receipt

    # ------------------------------------------------------------ work items

    def _normalize_work_status(self, status: str, verified: bool) -> str:
        s = str(status or "").strip().lower()
        complete_aliases = {"complete", "completed", "done", "verified", "success"}
        if s in complete_aliases and not verified:
            return "implemented_unverified"
        if not s:
            return "verified" if verified else "implemented_unverified"
        if s in complete_aliases and verified:
            return "verified"
        return s

    def record_work(
        self,
        work_id: str,
        *,
        description: str = "",
        status: str = "implemented_unverified",
        verified: bool = False,
        evidence: Iterable[str] | None = None,
        files_changed: Iterable[str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        wid = str(work_id or "").strip()
        if not wid:
            raise BudgetCompletionError("work_id is required")
        with self._locked() as state:
            work = state.setdefault("work", {})
            existing = work.get(wid) if isinstance(work.get(wid), dict) else {}
            # Any new work record/update invalidates prior verification;
            # verification must be re-established independently on the new
            # revision via record_verification()/a settled verification pass.
            effective_verified = False
            rec = {
                "work_id": wid,
                "description": str(description or existing.get("description") or ""),
                "status": self._normalize_work_status(status, effective_verified),
                "verified": bool(effective_verified),
                "evidence": list(existing.get("evidence") or []),
                "files_changed": list(existing.get("files_changed") or []),
                "updated_at": self._now(now),
            }
            if evidence:
                rec["evidence"].extend(str(x) for x in evidence)
            if files_changed:
                rec["files_changed"].extend(str(x) for x in files_changed)
            rec["evidence"] = list(dict.fromkeys(rec["evidence"]))
            rec["files_changed"] = list(dict.fromkeys(rec["files_changed"]))
            work[wid] = rec
            return dict(rec)

    def _mark_work_verified_locked(
        self,
        state: dict[str, Any],
        work_id: str,
        *,
        evidence: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        wid = str(work_id or "").strip()
        work = state.setdefault("work", {})
        rec = work.get(wid) if isinstance(work.get(wid), dict) else {
            "work_id": wid,
            "description": "",
            "evidence": [],
            "files_changed": [],
        }
        rec["verified"] = True
        rec["status"] = "verified"
        ev = list(rec.get("evidence") or [])
        for item in evidence or ():
            s = str(item)
            if s and s not in ev:
                ev.append(s)
        rec["evidence"] = ev
        rec["updated_at"] = self._now(None)
        work[wid] = rec
        return rec

    def record_verification(
        self,
        work_id: str,
        *,
        passed: bool,
        evidence: Iterable[str] | None = None,
        verification_id: str = "",
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        wid = str(work_id or "").strip()
        if not wid:
            raise BudgetCompletionError("work_id is required")
        with self._locked() as state:
            if passed:
                rec = self._mark_work_verified_locked(state, wid, evidence=evidence)
                if verification_id:
                    ev = rec.setdefault("evidence", [])
                    tag = f"verification:{verification_id}"
                    if tag not in ev:
                        ev.append(tag)
                return dict(rec)
            work = state.setdefault("work", {})
            rec = work.get(wid) if isinstance(work.get(wid), dict) else {
                "work_id": wid,
                "description": "",
                "evidence": [],
                "files_changed": [],
            }
            rec["verified"] = False
            rec["status"] = "verification_failed"
            rec["failure_reason"] = str(reason or "verification_failed")
            rec["updated_at"] = self._now(now)
            work[wid] = rec
            if verification_id:
                failure_id = str(verification_id)
            else:
                failure_id = f"vf_manual_{uuid.uuid4().hex[:12]}"
            state.setdefault("verification_failures", {})[failure_id] = {
                "failure_id": failure_id,
                "verification_reservation_id": str(verification_id or ""),
                "root_task_id": "",
                "caller_id": "",
                "work_id": wid,
                "reason": str(reason or "verification_failed"),
                "status": "failed",
                "recorded_at": self._now(now),
            }
            state.setdefault("recovery_entitlements", {}).setdefault(failure_id, {
                "failure_id": failure_id,
                "available": True,
                "grant_id": "",
                "consumed": False,
                "reservation_id": "",
                "created_at": self._now(now),
            })
            return dict(rec)

    def mark_complete(self, work_id: str) -> dict[str, Any]:
        wid = str(work_id or "").strip()
        with self._locked() as state:
            rec = (state.get("work") or {}).get(wid)
            if not isinstance(rec, dict) or not rec.get("verified") or rec.get("status") != "verified":
                self._refuse_locked(
                    state,
                    reason_code="unverified_completion",
                    message=(
                        f"Refusing to mark work {wid!r} complete: independent "
                        "verification has not passed on the current revision."
                    ),
                    category=CATEGORY_IMPLEMENTATION,
                )
            rec["completed"] = True
            rec["completed_at"] = self._now(None)
            return dict(rec)

    complete_work = mark_complete

    # ------------------------------------------------------------ forecasting

    def _forecast_locked(
        self,
        state: Mapping[str, Any],
        lstate: Mapping[str, Any],
        category: str,
        *,
        remaining_steps: int = 1,
        comparable_to: Any = None,
    ) -> dict[str, Any]:
        cat = str(category or "").strip().lower()
        if cat not in CATEGORIES:
            raise BudgetCompletionError(f"unknown category: {category!r}")
        reservations = state.get("reservations") or {}
        entries = self._entries_by_reservation(lstate)
        mv = {}
        if comparable_to is not None:
            if isinstance(comparable_to, Mapping):
                mv = {k: str(v) for k, v in comparable_to.items() if v}
            else:
                for k in ("model", "provider", "role", "root_task_id", "child_id"):
                    val = getattr(comparable_to, k, "")
                    if val:
                        mv[k] = str(val)
        observations: list[int] = []
        matched_by = "category"
        for rid, meta in reservations.items():
            if not isinstance(meta, dict) or meta.get("category") != cat:
                continue
            ent = entries.get(rid)
            if not isinstance(ent, dict):
                continue
            if ent.get("status") != "settled" or ent.get("actual_usd") is None:
                continue
            charge = _entry_charge_micro(ent)
            observations.append(charge)
        if comparable_to is not None and mv:
            comparable: list[int] = []
            for rid, meta in reservations.items():
                if not isinstance(meta, dict) or meta.get("category") != cat:
                    continue
                ent = entries.get(rid)
                if not isinstance(ent, dict):
                    continue
                if ent.get("status") != "settled" or ent.get("actual_usd") is None:
                    continue
                ok = True
                for k in ("model", "provider", "role", "root_task_id", "child_id"):
                    if k in mv and str(ent.get(k) or meta.get(k) or "") != mv[k]:
                        ok = False
                        break
                if ok:
                    comparable.append(_entry_charge_micro(ent))
            if comparable:
                observations = comparable
                matched_by = "category+identity"
        steps = max(0, int(remaining_steps or 0))
        alloc = BudgetAllocation.from_dict(state["allocation"])
        committed = self._committed_by_category_locked(state, lstate).get(cat, 0)
        remaining = max(0, alloc.micro_for(cat) - committed)
        if not observations or steps == 0:
            return {
                "category": cat,
                "comparable_observations": len(observations),
                "matched_by": matched_by,
                "remaining_steps": steps,
                "mean_cost_micro_usd": None,
                "expected_cost_micro_usd": 0 if steps == 0 else None,
                "low_cost_micro_usd": 0 if steps == 0 else None,
                "high_cost_micro_usd": 0 if steps == 0 else None,
                "expected_cost_usd": 0.0 if steps == 0 else None,
                "low_cost_usd": 0.0 if steps == 0 else None,
                "high_cost_usd": 0.0 if steps == 0 else None,
                "remaining_micro_usd": remaining,
                "remaining_usd": _micro_to_float(remaining),
                "uncertainty": "unknown_insufficient_observations" if steps else "not_requested",
                "basis": "no_comparable_settled_work" if steps else "zero_steps",
                "guarantee": False,
            }
        total_obs = Decimal(sum(observations))
        n = Decimal(len(observations))
        mean_micro = total_obs / n
        low_micro = Decimal(min(observations))
        high_micro = Decimal(max(observations))
        steps_d = Decimal(steps)
        expected_micro = mean_micro * steps_d
        low_total = low_micro * steps_d
        high_total = high_micro * steps_d

        def _round_micro(value: Decimal) -> int:
            return int(value.to_integral_value(rounding=ROUND_HALF_UP))

        def _usd_from_decimal_micro(value: Decimal) -> float:
            return float(value / MICRO)

        return {
            "category": cat,
            "comparable_observations": len(observations),
            "matched_by": matched_by,
            "remaining_steps": steps,
            "mean_cost_micro_usd": _round_micro(mean_micro),
            "expected_cost_micro_usd": _round_micro(expected_micro),
            "low_cost_micro_usd": _round_micro(low_total),
            "high_cost_micro_usd": _round_micro(high_total),
            "mean_cost_usd": _usd_from_decimal_micro(mean_micro),
            "expected_cost_usd": _usd_from_decimal_micro(expected_micro),
            "low_cost_usd": _usd_from_decimal_micro(low_total),
            "high_cost_usd": _usd_from_decimal_micro(high_total),
            "remaining_micro_usd": remaining,
            "remaining_usd": _micro_to_float(remaining),
            "expected_within_remaining": expected_micro <= Decimal(remaining),
            "high_within_remaining": high_total <= Decimal(remaining),
            "uncertainty": "observed_min_max_range_not_guarantee",
            "basis": "comparable_settled_work",
            "guarantee": False,
            "advisory": True,
        }

    def forecast(
        self,
        category: str = CATEGORY_IMPLEMENTATION,
        *,
        remaining_steps: int = 1,
        comparable_to: Any = None,
    ) -> dict[str, Any]:
        with self._locked(save=False) as state:
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            return self._forecast_locked(
                state, lstate, category,
                remaining_steps=remaining_steps, comparable_to=comparable_to,
            )

    forecast_remaining = forecast

    # ------------------------------------------------------------ status

    def _status_locked(
        self,
        state: Mapping[str, Any],
        lstate: Mapping[str, Any],
    ) -> dict[str, Any]:
        alloc = BudgetAllocation.from_dict(state["allocation"])
        committed = self._committed_by_category_locked(state, lstate)
        active = lstate.get("active_reservations") or {}
        per_category: dict[str, dict[str, Any]] = {}
        total_committed_mapped = 0
        for cat in CATEGORIES:
            limit = alloc.micro_for(cat)
            committed_m = committed.get(cat, 0)
            total_committed_mapped += committed_m
            reserved_m = 0
            for rid, meta in (state.get("reservations") or {}).items():
                if not isinstance(meta, dict) or meta.get("category") != cat:
                    continue
                if rid in active and isinstance(active[rid], dict):
                    reserved_m += _active_bound_micro(active[rid])
            remaining = max(0, limit - committed_m)
            per_category[cat] = {
                "allocated_micro_usd": limit,
                "allocated_usd": _micro_to_float(limit),
                "committed_micro_usd": committed_m,
                "committed_usd": _micro_to_float(committed_m),
                "reserved_micro_usd": reserved_m,
                "reserved_usd": _micro_to_float(reserved_m),
                "remaining_micro_usd": remaining,
                "remaining_usd": _micro_to_float(remaining),
                "exhausted": remaining <= 0,
                "protected": cat in PROTECTED_CATEGORIES,
            }
        total_remaining = max(0, alloc.total_micro_usd - total_committed_mapped)
        category_remaining_sum = max(
            0,
            sum(per_category[c]["remaining_micro_usd"] for c in CATEGORIES),
        )
        unallocated_micro = max(0, alloc.unallocated_micro_usd)
        ledger_totals = billing.BillingLedger._compute_totals(dict(lstate))
        ledger_cap = billing.to_decimal(lstate.get("max_cost_usd"))
        ledger_remaining = (
            max(0, int(billing.usd_to_micro(
                max(Decimal("0"), ledger_cap - billing._dec(ledger_totals["total_committed_usd"])),
                rounding="ceil",
            ) or 0))
            if ledger_cap and ledger_cap > 0 else None
        )
        headroom_candidates = [total_remaining, category_remaining_sum]
        if ledger_remaining is not None:
            headroom_candidates.append(ledger_remaining)
        paid_headroom = max(0, min(headroom_candidates))
        warnings: list[dict[str, Any]] = []
        for cat in CATEGORIES:
            info = per_category[cat]
            limit = info["allocated_micro_usd"]
            spent = info["committed_micro_usd"]
            if limit <= 0:
                warnings.append({
                    "code": "protected_category_zero",
                    "category": cat,
                    "level": "exhausted",
                    "message": f"{cat} allowance is $0.00 (protected category disabled).",
                })
                continue
            if spent >= limit:
                warnings.append({
                    "code": "category_exhausted",
                    "category": cat,
                    "level": "exhausted",
                    "message": f"{cat} allowance exhausted.",
                })
            elif Decimal(spent) >= Decimal(limit) * self._warn_fraction:
                warnings.append({
                    "code": "category_approaching_exhaustion",
                    "category": cat,
                    "level": "warning",
                    "message": (
                        f"{cat} allowance approaching exhaustion: "
                        f"${info['committed_usd']:.6f} of ${info['allocated_usd']:.6f} committed."
                    ),
                })
        zero_paid_headroom = paid_headroom <= 0
        if zero_paid_headroom:
            warnings.append({
                "code": "zero_paid_headroom",
                "category": "",
                "level": "exhausted",
                "message": "Zero paid headroom remains; checkpoint and local handoff required.",
            })
        return {
            "root_task_id": str(lstate.get("root_task_id") or ""),
            "allocation": alloc.to_dict(),
            "categories": per_category,
            "implementation": per_category[CATEGORY_IMPLEMENTATION],
            "verification": per_category[CATEGORY_VERIFICATION],
            "recovery": per_category[CATEGORY_RECOVERY],
            "total_allocated_micro_usd": alloc.total_micro_usd,
            "total_allocated_usd": _micro_to_float(alloc.total_micro_usd),
            "total_committed_mapped_micro_usd": total_committed_mapped,
            "total_remaining_micro_usd": total_remaining,
            "total_remaining_usd": _micro_to_float(total_remaining),
            "unallocated_micro_usd": unallocated_micro,
            "unallocated_usd": _micro_to_float(unallocated_micro),
            "unallocated_headroom_micro_usd": unallocated_micro,
            "unallocated_headroom_usd": _micro_to_float(unallocated_micro),
            "paid_headroom_micro_usd": paid_headroom,
            "paid_headroom_usd": _micro_to_float(paid_headroom),
            "ledger_hard_ceiling_usd": float(self.ledger.max_cost_usd),
            "ledger_total_committed_usd": ledger_totals["total_committed_usd"],
            "ledger_remaining_micro_usd": ledger_remaining,
            "zero_paid_headroom": zero_paid_headroom,
            "exhausted": zero_paid_headroom,
            "warnings": warnings,
            "warning_log": list(state.get("warning_log") or []),
            "refusals_count": len(state.get("refusals") or []),
            "verification_failures": list((state.get("verification_failures") or {}).values()),
            "recovery_entitlements": list((state.get("recovery_entitlements") or {}).values()),
            "local_continuation_authorized": self._local_authorized_locked(state),
            "limits_unchanged": {
                "hard_ceiling_usd": float(self.ledger.max_cost_usd),
                "allocation_total_usd": _micro_to_float(alloc.total_micro_usd),
            },
        }

    def status(self) -> dict[str, Any]:
        with self._locked(save=False) as state:
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            return self._status_locked(state, lstate)

    def snapshot(self) -> dict[str, Any]:
        return self.status()

    def remaining_micro_usd(self, category: str = CATEGORY_IMPLEMENTATION) -> int:
        cat = str(category or "").strip().lower()
        if cat not in CATEGORIES:
            raise BudgetCompletionError(f"unknown category: {category!r}")
        with self._locked(save=False) as state:
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            return self._remaining_locked(state, lstate, cat)

    def remaining_usd(self, category: str = CATEGORY_IMPLEMENTATION) -> Decimal:
        return _micro_to_decimal(self.remaining_micro_usd(category))

    def warnings(self) -> list[dict[str, Any]]:
        return list(self.status().get("warnings") or [])

    def refusals(self) -> list[dict[str, Any]]:
        with self._locked(save=False) as state:
            return [dict(x) for x in (state.get("refusals") or []) if isinstance(x, dict)]

    def verification_failures(self) -> list[dict[str, Any]]:
        with self._locked(save=False) as state:
            return [
                dict(x) for x in (state.get("verification_failures") or {}).values()
                if isinstance(x, dict)
            ]

    # ------------------------------------------------- local continuation

    @staticmethod
    def _local_authorized_locked(state: Mapping[str, Any]) -> bool:
        if state.get("local_default_authorized"):
            return True
        for rec in (state.get("local_authorizations") or {}).values():
            if not isinstance(rec, dict):
                continue
            if rec.get("revoked"):
                continue
            if int(rec.get("uses_used") or 0) < int(rec.get("max_uses") or 1):
                return True
        return False

    def authorize_local_continuation(
        self,
        *,
        authorized_by: str = "owner",
        reason: str = "",
        max_uses: int = 1,
        now: float | None = None,
    ) -> LocalContinuationGrant:
        """Explicitly authorize continuing on a local-only model."""
        if not str(authorized_by or "").strip():
            raise AllocationError("authorized_by is required for local continuation")
        if int(max_uses) < 1:
            raise AllocationError("max_uses must be >= 1")
        with self._locked() as state:
            gid = f"local_{uuid.uuid4().hex[:16]}"
            token = f"bcl_{secrets.token_urlsafe(32)}"
            state.setdefault("local_authorizations", {})[gid] = {
                "grant_id": gid,
                "token": token,
                "authorized_by": str(authorized_by),
                "reason": str(reason or ""),
                "max_uses": int(max_uses),
                "uses_used": 0,
                "created_at": self._now(now),
                "revoked": False,
            }
            return LocalContinuationGrant(
                grant_id=gid,
                token=token,
                authorized_by=str(authorized_by),
                reason=str(reason or ""),
                max_uses=int(max_uses),
            )

    authorize_local = authorize_local_continuation

    def begin_local_continuation(
        self,
        grant: LocalContinuationGrant | str | None = None,
        *,
        model: str = "local",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Continue on a local model only with explicit owner authorization.

        This consumes no paid allowance, makes no hosted/paid reservation and
        never changes any configured limit.
        """
        token = str(
            grant.token if isinstance(grant, LocalContinuationGrant)
            else (grant.get("token") if isinstance(grant, Mapping) else grant) or ""
        )
        with self._locked() as state:
            authorized = False
            authorized_by = ""
            gid = ""
            if token:
                for cand_id, rec in (state.get("local_authorizations") or {}).items():
                    if not isinstance(rec, dict) or rec.get("revoked"):
                        continue
                    stored = str(rec.get("token") or "")
                    if stored and secrets.compare_digest(stored, token):
                        if int(rec.get("uses_used") or 0) < int(rec.get("max_uses") or 1):
                            rec["uses_used"] = int(rec.get("uses_used") or 0) + 1
                            rec["last_used_at"] = self._now(now)
                            authorized = True
                            authorized_by = str(rec.get("authorized_by") or "")
                            gid = str(cand_id)
                        break
            elif state.get("local_default_authorized"):
                authorized = True
                authorized_by = str(state.get("local_default_authorized_by") or "owner")
            if not authorized:
                self._refuse_locked(
                    state,
                    reason_code="local_continuation_not_authorized",
                    message=(
                        "Local model continuation requires explicit user/owner "
                        "authorization; refusing to continue automatically."
                    ),
                    category="local",
                    exc_cls=LocalContinuationRefusal,
                )
            return {
                "allowed": True,
                "mode": "local_only",
                "model": str(model or "local"),
                "paid_calls": 0,
                "hosted_provider": None,
                "authorized_by": authorized_by,
                "authorization_id": gid,
                "paid_caps_unchanged": True,
                "limits_unchanged": True,
                "message": "Continuing on local model only under explicit authorization.",
            }

    def local_continuation_authorized(self) -> bool:
        with self._locked(save=False) as state:
            return self._local_authorized_locked(state)

    # ----------------------------------------------- checkpoint / handoff

    def _build_handoff_text(
        self,
        state: Mapping[str, Any],
        status_info: Mapping[str, Any],
        checkpoint: Mapping[str, Any],
    ) -> str:
        lines: list[str] = []
        lines.append("# Local handoff — budget checkpoint (zero paid headroom)")
        lines.append("")
        lines.append(
            "Generated deterministically on this machine with **zero paid calls**. "
            "No hosted model was contacted to explain this stop."
        )
        lines.append("")
        lines.append(f"- Root task: `{checkpoint.get('root_task_id', '')}`")
        lines.append(f"- Generated at: `{checkpoint.get('generated_at', '')}`")
        lines.append(
            f"- Spendable paid headroom remaining: **${status_info['paid_headroom_usd']:.6f}** "
            f"(allocation total ${status_info['total_allocated_usd']:.6f}; "
            f"unallocated ${status_info['unallocated_usd']:.6f})"
        )
        lines.append(
            f"- Local model continuation: "
            f"**{'explicitly authorized' if status_info.get('local_continuation_authorized') else 'NOT authorized'}**"
        )
        lines.append("")
        lines.append("## Objective")
        lines.append(str(checkpoint.get("objective") or "(not supplied)").strip() or "(not supplied)")
        lines.append("")
        lines.append("## Verified changes (current revision)")
        verified_changes = checkpoint.get("verified_changes") or []
        if verified_changes:
            for item in verified_changes:
                lines.append(f"- {item}")
        else:
            lines.append("- None independently verified yet.")
        lines.append("")
        lines.append("## Unverified / incomplete work — NOT complete")
        unverified = checkpoint.get("unverified_changes") or []
        if unverified:
            for item in unverified:
                lines.append(f"- {item}")
        else:
            lines.append("- (none listed)")
        lines.append("")
        lines.append("## Failed attempts and causes")
        failed = checkpoint.get("failed_attempts") or []
        if failed:
            for item in failed:
                if isinstance(item, dict):
                    rid = item.get("verification_reservation_id") or item.get("failure_id") or ""
                    reason = item.get("reason") or item.get("cause") or "failed"
                    lines.append(f"- {rid}: {reason}")
                else:
                    lines.append(f"- {item}")
        else:
            lines.append("- (none recorded)")
        lines.append("")
        lines.append("## Evidence")
        evidence = checkpoint.get("evidence") or []
        if evidence:
            for item in evidence:
                lines.append(f"- {item}")
        else:
            lines.append("- (none supplied)")
        lines.append("")
        lines.append("## Budget breakdown")
        lines.append("")
        lines.append("| category | allocated USD | committed USD | remaining USD |")
        lines.append("|---|---:|---:|---:|")
        for cat in CATEGORIES:
            info = status_info["categories"][cat]
            lines.append(
                f"| {cat} | {info['allocated_usd']:.6f} | "
                f"{info['committed_usd']:.6f} | {info['remaining_usd']:.6f} |"
            )
        lines.append(
            f"| total | {status_info['total_allocated_usd']:.6f} | "
            f"${status_info['total_committed_mapped_micro_usd'] / 1_000_000:.6f} | "
            f"${status_info['total_remaining_usd']:.6f} |"
        )
        lines.append("")
        lines.append("## Warnings")
        warnings = status_info.get("warnings") or []
        if warnings:
            for w in warnings:
                lines.append(f"- [{w.get('level')}] {w.get('message')}")
        else:
            lines.append("- (none)")
        lines.append("")
        lines.append("## Failed verification / recovery")
        failures = status_info.get("verification_failures") or []
        if failures:
            for f in failures:
                lines.append(
                    f"- {f.get('failure_id')}: status={f.get('status')} "
                    f"reason={f.get('reason')}"
                )
        else:
            lines.append("- (none)")
        lines.append("")
        lines.append("## Safe next steps (local, deterministic)")
        next_steps = checkpoint.get("next_steps") or []
        if next_steps:
            for item in next_steps:
                lines.append(f"- {item}")
        else:
            lines.append("- Inspect the checkpoint and current files locally.")
        lines.append("")
        lines.append("## Restrictions")
        lines.append("- Paid headroom is zero; paid calls must not be dispatched.")
        lines.append("- Allocations and hard ceilings are unchanged; do not enlarge limits.")
        lines.append(
            "- Local model continuation requires explicit owner authorization; "
            "without it, stop here."
        )
        lines.append("- Unverified work must not be reported as complete.")
        restrictions = checkpoint.get("restrictions") or []
        for item in restrictions:
            lines.append(f"- {item}")
        lines.append("")
        lines.append("## Outstanding work / approvals")
        outstanding = checkpoint.get("outstanding") or []
        if outstanding:
            for item in outstanding:
                lines.append(f"- {item}")
        else:
            lines.append("- (none listed)")
        lines.append("")
        return "\n".join(lines)

    def _prepare_checkpoint_locked(
        self,
        state: dict[str, Any],
        lstate: Mapping[str, Any],
        *,
        objective: str = "",
        verified_changes: Iterable[Any] | None = None,
        unverified_changes: Iterable[Any] | None = None,
        failed_attempts: Iterable[Any] | None = None,
        evidence: Iterable[Any] | None = None,
        outstanding: Iterable[Any] | None = None,
        next_steps: Iterable[Any] | None = None,
        restrictions: Iterable[Any] | None = None,
        files_changed: Iterable[str] | None = None,
        completed: Iterable[Any] | None = None,
        verified: bool = False,
        now: float | None = None,
        handoff_text: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        self._reconcile_locked(state, lstate)
        status_info = self._status_locked(state, lstate)
        work_verified: list[str] = []
        work_unverified: list[str] = []
        work_evidence: list[str] = []
        for wid, rec in (state.get("work") or {}).items():
            if not isinstance(rec, dict):
                continue
            desc = str(rec.get("description") or "")
            label = f"{wid}: {desc}" if desc and desc != wid else str(wid)
            if rec.get("verified") and rec.get("status") == "verified":
                work_verified.append(label)
            else:
                work_unverified.append(
                    f"{label} [{rec.get('status') or 'unverified'}]"
                )
            for ev in rec.get("evidence") or ():
                work_evidence.append(str(ev))
        vc: list[Any] = []
        for item in verified_changes or ():
            vc.append(item)
        for item in work_verified:
            if item not in vc:
                vc.append(item)
        # "completed" is only treated as verified when the caller explicitly
        # marks it verified; otherwise it remains an unverified claim.
        for item in completed or ():
            if verified:
                if item not in vc:
                    vc.append(item)
            else:
                pass
        uc: list[Any] = []
        for item in unverified_changes or ():
            uc.append(item)
        for item in completed or ():
            if not verified and item not in uc:
                uc.append(item)
        for item in work_unverified:
            if item not in uc:
                uc.append(item)
        failures = []
        for f in (state.get("verification_failures") or {}).values():
            if isinstance(f, dict):
                failures.append({
                    "failure_id": f.get("failure_id"),
                    "verification_reservation_id": f.get("verification_reservation_id"),
                    "reason": f.get("reason"),
                    "status": f.get("status"),
                })
        for item in failed_attempts or ():
            failures.append(item)
        ev = [str(x) for x in (evidence or ())]
        for item in work_evidence:
            if item not in ev:
                ev.append(item)
        checkpoint: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "root_task_id": str(lstate.get("root_task_id") or ""),
            "generated_at": self._now(now),
            "objective": str(objective or ""),
            "status": "budget_exhausted" if status_info["zero_paid_headroom"] else "checkpoint",
            "zero_paid_headroom": bool(status_info["zero_paid_headroom"]),
            "paid_calls": 0,
            "paid_headroom_usd": status_info["paid_headroom_usd"],
            "paid_headroom_micro_usd": status_info["paid_headroom_micro_usd"],
            "total_remaining_usd": status_info["total_remaining_usd"],
            "total_remaining_micro_usd": status_info["total_remaining_micro_usd"],
            "unallocated_headroom_usd": status_info["unallocated_headroom_usd"],
            "unallocated_headroom_micro_usd": status_info["unallocated_headroom_micro_usd"],
            "verified_changes": vc,
            "unverified_changes": uc,
            "failed_attempts": failures,
            "evidence": ev,
            "outstanding": [x for x in (outstanding or ())],
            "next_steps": [x for x in (next_steps or ())],
            "restrictions": [str(x) for x in (restrictions or ())],
            "files_changed": [str(x) for x in (files_changed or ())],
            "work": dict(state.get("work") or {}),
            "budget": {
                "allocation": status_info["allocation"],
                "categories": status_info["categories"],
                "total_remaining_micro_usd": status_info["total_remaining_micro_usd"],
                "total_remaining_usd": status_info["total_remaining_usd"],
                "paid_headroom_micro_usd": status_info["paid_headroom_micro_usd"],
                "paid_headroom_usd": status_info["paid_headroom_usd"],
                "unallocated_micro_usd": status_info["unallocated_micro_usd"],
                "unallocated_usd": status_info["unallocated_usd"],
                "warnings": status_info["warnings"],
                "ledger_hard_ceiling_usd": status_info["ledger_hard_ceiling_usd"],
                "limits_unchanged": status_info["limits_unchanged"],
            },
            "local_continuation_authorized": status_info["local_continuation_authorized"],
            "allocations_unchanged": True,
            "complete_only_if_verified": True,
        }
        if handoff_text:
            checkpoint["handoff_text"] = handoff_text
        return checkpoint, status_info, ""

    def checkpoint(
        self,
        objective: str = "",
        *,
        verified_changes: Iterable[Any] | None = None,
        unverified_changes: Iterable[Any] | None = None,
        failed_attempts: Iterable[Any] | None = None,
        evidence: Iterable[Any] | None = None,
        outstanding: Iterable[Any] | None = None,
        next_steps: Iterable[Any] | None = None,
        restrictions: Iterable[Any] | None = None,
        files_changed: Iterable[str] | None = None,
        completed: Iterable[Any] | None = None,
        verified: bool = False,
        path: str | Path | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        with self._locked() as state:
            lstate = self._read_ledger_state()
            checkpoint, _status, _ = self._prepare_checkpoint_locked(
                state, lstate,
                objective=objective,
                verified_changes=verified_changes,
                unverified_changes=unverified_changes,
                failed_attempts=failed_attempts,
                evidence=evidence,
                outstanding=outstanding,
                next_steps=next_steps,
                restrictions=restrictions,
                files_changed=files_changed,
                completed=completed,
                verified=verified,
                now=now,
            )
            target = Path(path) if path is not None else self.checkpoint_path
            billing._atomic_write_json(target, checkpoint)
            checkpoint["path"] = str(target)
            state["checkpoint"] = {
                "path": str(target),
                "generated_at": checkpoint["generated_at"],
                "status": checkpoint["status"],
            }
            self._record_warnings_locked(state, lstate)
            return checkpoint

    def handoff(
        self,
        objective: str = "",
        *,
        verified_changes: Iterable[Any] | None = None,
        unverified_changes: Iterable[Any] | None = None,
        failed_attempts: Iterable[Any] | None = None,
        evidence: Iterable[Any] | None = None,
        outstanding: Iterable[Any] | None = None,
        next_steps: Iterable[Any] | None = None,
        restrictions: Iterable[Any] | None = None,
        files_changed: Iterable[str] | None = None,
        completed: Iterable[Any] | None = None,
        verified: bool = False,
        checkpoint_path: str | Path | None = None,
        handoff_path: str | Path | None = None,
        json_path: str | Path | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Generate a deterministic local handoff with no paid model call."""
        with self._locked() as state:
            lstate = self._read_ledger_state()
            # Build checkpoint first (without nested lock), then render text.
            checkpoint, status_info, _ = self._prepare_checkpoint_locked(
                state, lstate,
                objective=objective,
                verified_changes=verified_changes,
                unverified_changes=unverified_changes,
                failed_attempts=failed_attempts,
                evidence=evidence,
                outstanding=outstanding,
                next_steps=next_steps,
                restrictions=restrictions,
                files_changed=files_changed,
                completed=completed,
                verified=verified,
                now=now,
            )
            text = self._build_handoff_text(state, status_info, checkpoint)
            checkpoint["handoff_text"] = text
            cp_path = Path(checkpoint_path) if checkpoint_path is not None else self.checkpoint_path
            md_path = Path(handoff_path) if handoff_path is not None else self.handoff_path
            js_path = Path(json_path) if json_path is not None else self.handoff_json_path
            billing._atomic_write_json(cp_path, checkpoint)
            _atomic_write_text(md_path, text)
            billing._atomic_write_json(js_path, checkpoint)
            state["checkpoint"] = {
                "path": str(cp_path),
                "handoff_path": str(md_path),
                "handoff_json_path": str(js_path),
                "generated_at": checkpoint["generated_at"],
                "status": checkpoint["status"],
            }
            self._record_warnings_locked(state, lstate)
            result = dict(checkpoint)
            result.update({
                "path": str(cp_path),
                "checkpoint_path": str(cp_path),
                "markdown": text,
                "handoff": text,
                "handoff_text": text,
                "handoff_path": str(md_path),
                "handoff_json_path": str(js_path),
                "paid_calls": 0,
                "paid_calls_in_handoff": 0,
                "zero_paid_headroom": bool(status_info["zero_paid_headroom"]),
                "paid_headroom_usd": status_info["paid_headroom_usd"],
                "paid_headroom_micro_usd": status_info["paid_headroom_micro_usd"],
                "allocations_unchanged": True,
            })
            return result

    local_handoff = handoff
    create_handoff = handoff
    exhaust_and_handoff = handoff
    stop_and_handoff = handoff

    def verify_invariants(self) -> dict[str, Any]:
        """Validate durable allocation/cap invariants without mutating limits."""
        with self._locked(save=False) as state:
            lstate = self._read_ledger_state()
            self._reconcile_locked(state, lstate)
            alloc = BudgetAllocation.from_dict(state["allocation"])
            self._validate_hard_ceiling(state, alloc)
            committed = self._committed_by_category_locked(state, lstate)
            overspent = {
                cat: committed.get(cat, 0)
                for cat in CATEGORIES
                if committed.get(cat, 0) > alloc.micro_for(cat)
            }
            total_committed = sum(int(committed.get(cat, 0)) for cat in CATEGORIES)
            total_within_ceiling = total_committed <= alloc.total_micro_usd
            return {
                "ok": (not overspent) and total_within_ceiling,
                "allocation_valid": True,
                "within_hard_ceiling": True,
                "total_within_ceiling": total_within_ceiling,
                "total_committed_micro_usd": total_committed,
                "total_allocated_micro_usd": alloc.total_micro_usd,
                "overspent_categories": overspent,
                "allocation": alloc.to_dict(),
                "committed_micro_usd": committed,
            }


# Convenience aliases for callers/tests.
BudgetCompletion = BudgetCompletionController
ProtectedBudgetController = BudgetCompletionController
BudgetCompletionBudget = BudgetCompletionController
Allocation = BudgetAllocation


def create_budget_completion(
    ledger: billing.BillingLedger,
    *,
    total_usd: Any = None,
    implementation_usd: Any = None,
    verification_usd: Any = 0,
    recovery_usd: Any = 0,
    **kwargs: Any,
) -> BudgetCompletionController:
    return BudgetCompletionController(
        ledger,
        total_usd=total_usd,
        implementation_usd=implementation_usd,
        verification_usd=verification_usd,
        recovery_usd=recovery_usd,
        **kwargs,
    )


__all__ = [
    "Allocation",
    "AllocationError",
    "BudgetAllocation",
    "BudgetCompletion",
    "BudgetCompletionController",
    "BudgetCompletionError",
    "BudgetCompletionRefusal",
    "CATEGORIES",
    "CATEGORY_IMPLEMENTATION",
    "CATEGORY_RECOVERY",
    "CATEGORY_VERIFICATION",
    "InvalidAmountError",
    "LocalContinuationGrant",
    "LocalContinuationRefusal",
    "OperationGrant",
    "PROTECTED_CATEGORIES",
    "ProtectedBudgetController",
    "UntrustedOperationRefusal",
    "create_budget_completion",
]
