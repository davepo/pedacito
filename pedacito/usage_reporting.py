"""WP-9619 shared usage projection: versioned read-only UsageQuery -> UsageReport.

This module is the frozen backend contract for every consumer (CLI, TUI, GUI,
desktop, campaign, RPC/daemon/SDK). It reads durable :class:`pedacito.billing`
ledger state only — refreshing a report never mutates accounting state and
never issues an inference request.

Contract highlights
-------------------

- One locked state snapshot (or a validated stable multi-ledger revision
  vector) with a single publication revision. Inconsistent reads are retried
  once and then reported as stale/incomplete rather than guessed.
- Summary keeps current context occupancy separate from cumulative session
  tokens, labels known cost by source, and reports pending maximum
  liability, missing receipts, protected allocations and safe headroom.
- Detail exposes canonical effective attempt rows plus immutable
  adjustments, coverage against dispatched attempts, own/inclusive rollups,
  unattributed attempts, and durable-lineage grandchildren with cycle/
  orphan detection. Day attribution uses the original effective attempt
  time; correction arrival time is retained separately. UTC enforcement
  stays distinct from the selectable IANA reporting timezone.
- Rule counters expose exact values, units, evidence completeness,
  applicability, revision and blocking reasons. The assembled next-request
  input is separate from cumulative session tokens/spend. Counters are
  never derived from floats or formatted display labels.
- Statement comparison reports matched/differing/unmatched/account-only
  amounts locally and credential-free; settlement alone never implies
  invoice reconciliation and history is never silently repriced.
- Exports are redacted allowlisted projections (no prompts, transcripts,
  credentials, headers, endpoint secrets or private paths) with CSV formula
  injection protection that preserves exact numeric strings.
"""
from __future__ import annotations

import csv
import io
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import billing
from .billing import BillingLedger

CONTRACT = "wp9619.usage-report.v1"
SCHEMA_VERSION = 1

# Counter evidence labels.
EV_EXACT = "exact"
EV_DEFENSIBLE_UPPER_BOUND = "defensible_upper_bound"
EV_ESTIMATED = "estimated"
EV_UNKNOWN = "unknown"
EV_LEGACY = "legacy_unverified"

# Headroom status labels.
HEADROOM_BOUNDED = "bounded"
HEADROOM_UNBOUNDED = "unbounded"
HEADROOM_UNAVAILABLE = "unavailable"
HEADROOM_UNCAPPED = "uncapped"
HEADROOM_POISONED = "poisoned"

# Attempt statuses that represent a real dispatch (pre-dispatch refusals are
# excluded from coverage).
_DISPATCH_STATUSES = frozenset({
    "settled", "ambiguous_retained", "released_unbilled", "reconciled",
})

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9_\-./+=]{8,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
)
_ABS_PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}")
_URL_CREDS_RE = re.compile(r"\w+://[^/\s]*:[^/\s]*@")

# Allowlisted public projection keys (defense in depth on top of scrubbing).
_REPORT_TOP_KEYS = frozenset({
    "schema_version", "contract", "generated_at", "identity", "coverage",
    "summary", "detail", "rule_counters", "headroom",
    "statement_comparison", "warnings",
})
_ROW_KEYS = frozenset({
    "entry_id", "reservation_id", "attempt_id", "request_id",
    "root_task_id", "child_id", "parent_task_id", "session_id",
    "campaign_id", "actor", "project_id", "provider", "upstream", "model",
    "model_version", "role", "site", "retry_of", "attempt_index",
    "status", "billing_mode", "price_status", "currency",
    "dispatched", "dispatched_at", "effective_at", "received_at",
    "tokens", "token_evidence", "cost", "money_evidence", "corrections",
    "usage_status", "missing_usage_components",
})


class UsageReportError(RuntimeError):
    """Base error for usage projection failures."""

    kind = "usage_reporting"


class UsageAuthorizationError(UsageReportError):
    """A report path/scope was not authorized for this instance/context."""


@dataclass(frozen=True)
class UsageQuery:
    """Read-only projection query. Frozen: queries never mutate accounting."""

    project_id: str = ""
    root_task_id: str = ""
    session_id: str = ""
    campaign_id: str = ""
    scope: str = "session"  # session | tree | project | campaign | day
    timezone: str = "UTC"  # IANA reporting timezone (enforcement stays UTC)
    as_of: float | None = None
    day: str | None = None
    include_comparison: bool = False
    breakdowns: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "root_task_id": self.root_task_id,
            "session_id": self.session_id,
            "campaign_id": self.campaign_id,
            "scope": self.scope,
            "timezone": self.timezone,
            "as_of": self.as_of,
            "day": self.day,
            "include_comparison": self.include_comparison,
            "breakdowns": list(self.breakdowns),
        }


# --------------------------------------------------------------------- utils


def _dec(value: Any) -> Decimal:
    try:
        return billing.to_decimal(value) or Decimal("0")
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _tz(name: str):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(str(name or "UTC"))
    except Exception as exc:  # noqa: BLE001 - zoneinfo raises various errors
        raise UsageReportError(f"invalid IANA timezone: {name!r}") from exc


def _day_in_tz(ts: float | None, tz_name: str) -> str:
    if ts is None:
        return ""
    return datetime.fromtimestamp(float(ts), tz=_tz(tz_name)).date().isoformat()


def _effective_ts(ent: Mapping[str, Any]) -> float | None:
    for key in ("effective_at", "timestamp"):
        val = ent.get(key)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def _scrub_text(text: str) -> str:
    """Defense-in-depth scrub of secret-looking and private-path content."""
    out = str(text)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[redacted]", out)
    out = _URL_CREDS_RE.sub("[redacted-url]", out)
    out = _ABS_PATH_RE.sub("[redacted-path]", out)
    return out


def scrub_usage_text(value: Any) -> str:
    """Public defense-in-depth scrub for human-rendered usage evidence.

    Uses the same secret/path patterns as the JSON/CSV export projection so
    every surface redacts dynamic report strings consistently.
    """
    return _scrub_text("" if value is None else str(value))


def scrub_usage_report(obj: Any) -> Any:
    """Return a copy of ``obj`` with every string (and key) scrubbed.

    Export allowlisting is unchanged; this helper is for consumers that
    render a UsageReport directly in text (for example the TUI).
    """
    if isinstance(obj, Mapping):
        return {
            _scrub_text(str(key)): scrub_usage_report(value)
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [scrub_usage_report(value) for value in obj]
    if isinstance(obj, tuple):
        return tuple(scrub_usage_report(value) for value in obj)
    if isinstance(obj, str):
        return _scrub_text(obj)
    return obj


def _redact(obj: Any, *, allowed_keys: frozenset[str] | None = None) -> Any:
    """Allowlist-filter + scrub a projection for export.

    Key filtering applies only at allowlisted levels (report top level and
    canonical attempt rows); deeper values keep their structure but every
    string is scrubbed of secrets/paths as defense in depth.
    """
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for key, val in obj.items():
            k = str(key)
            if allowed_keys is not None and k not in allowed_keys:
                continue
            out[k] = _redact(val, allowed_keys=None)
        return out
    if isinstance(obj, list):
        return [_redact(v, allowed_keys=None) for v in obj]
    if isinstance(obj, str):
        return _scrub_text(obj)
    return obj


# ------------------------------------------------------------ attempt rows


def _token_evidence(ent: Mapping[str, Any]) -> str:
    mode = str(ent.get("billing_mode") or billing.BILLING_METERED_API)
    if mode != billing.BILLING_METERED_API:
        return EV_EXACT
    usage_status = str(ent.get("usage_status") or "")
    if usage_status == "complete" and ent.get("actual_usd") is not None:
        return EV_EXACT
    if usage_status == "partial":
        return EV_ESTIMATED
    if ent.get("usage_reported") is False or ent.get("actual_usd") is None:
        return EV_UNKNOWN
    if usage_status == "complete":
        return EV_EXACT
    return EV_UNKNOWN


def _attempt_row(ent: Mapping[str, Any]) -> dict[str, Any]:
    actual_micro = ent.get("actual_micro_usd")
    actual_usd = ent.get("actual_usd")
    retained_micro = ent.get("retained_liability_micro_usd")
    money = ent.get("money_evidence") if isinstance(ent.get("money_evidence"), dict) else None
    amount_source = (money or {}).get("amount_source") or (
        "calculated_from_reported_usage"
        if actual_usd is not None and ent.get("usage_reported")
        else ("pending" if retained_micro else "usage_estimated")
    )
    # WP-9619 F07: preserve None for missing/unreported token components
    # instead of collapsing absent values to 0. Field-level evidence
    # (money_evidence.usage_evidence) decides presence per component.
    missing_usage_components = {
        str(c) for c in (ent.get("missing_usage_components") or [])}
    ev_components: Mapping[str, Any] = {}
    if money:
        _usage_ev = money.get("usage_evidence")
        if isinstance(_usage_ev, Mapping):
            _comps = _usage_ev.get("components")
            if isinstance(_comps, Mapping):
                ev_components = _comps

    def _token_value(
        entry_key: str, *, missing_key: str = "", ev_name: str = "",
    ) -> int | None:
        if missing_key and missing_key in missing_usage_components:
            return None
        val = ent.get(entry_key)
        if val is None:
            return None
        try:
            n = int(val)
        except (TypeError, ValueError):
            return None
        if ev_name:
            rec = ev_components.get(ev_name)
            if isinstance(rec, Mapping):
                # Field-level evidence present: honour its validity.
                if not (rec.get("valid") and rec.get("value") is not None):
                    return None
        return n

    return {
        "entry_id": str(ent.get("entry_id") or ""),
        "reservation_id": str(ent.get("reservation_id") or ""),
        "attempt_id": str(ent.get("attempt_id") or ""),
        "request_id": str(ent.get("request_id") or ""),
        "root_task_id": str(ent.get("root_task_id") or ""),
        "child_id": str(ent.get("child_id") or ""),
        "parent_task_id": str(ent.get("parent_task_id") or ""),
        "session_id": str(ent.get("session_id") or ""),
        "campaign_id": str(ent.get("campaign_id") or ""),
        "actor": str(ent.get("actor") or ""),
        "project_id": str(ent.get("project_id") or ""),
        "provider": str(ent.get("provider") or ""),
        "upstream": str(ent.get("upstream") or ""),
        "model": str(ent.get("model") or ""),
        "model_version": str(ent.get("model_version") or ""),
        "role": str(ent.get("role") or ""),
        "site": str(ent.get("site") or ""),
        "retry_of": str(ent.get("retry_of") or ""),
        "attempt_index": int(ent.get("attempt_index") or 1),
        "status": str(ent.get("status") or ""),
        "billing_mode": str(ent.get("billing_mode") or billing.BILLING_METERED_API),
        "price_status": str(ent.get("price_status") or ""),
        "currency": str(ent.get("currency") or "USD"),
        "dispatched": bool(ent.get("dispatched")) or int(ent.get("wire_posts") or 0) > 0,
        "dispatched_at": ent.get("dispatched_at"),
        "effective_at": _effective_ts(ent),
        "received_at": ent.get("received_at"),
        "tokens": {
            "prompt": _token_value(
                "prompt_tokens", missing_key="prompt_tokens"),
            "completion": _token_value(
                "completion_tokens", missing_key="completion_tokens"),
            # Derived fresh-input figure stays as booked (it is a billing
            # upper bound, not a provider-reported component).
            "fresh_input": _token_value("fresh_input_tokens"),
            "cached": _token_value("cached_tokens", ev_name="cached_input"),
            "cache_write": _token_value(
                "cache_write_tokens", ev_name="cache_write"),
            "reasoning": _token_value(
                "reasoning_tokens", ev_name="reasoning"),
            "provider_total": ent.get("provider_total_tokens"),
        },
        "token_evidence": _token_evidence(ent),
        "cost": {
            "actual_usd": actual_usd,
            "actual_micro_usd": actual_micro,
            "estimated_usd": ent.get("estimated_usd"),
            "retained_liability_usd": ent.get("retained_liability_usd"),
            "retained_liability_micro_usd": retained_micro,
            "amount_source": amount_source,
        },
        "money_evidence": money,
        "corrections": list(ent.get("correction_sources") or []),
        "usage_status": str(ent.get("usage_status") or ""),
        "missing_usage_components": list(ent.get("missing_usage_components") or []),
    }


def _coverage_class(row: Mapping[str, Any]) -> str:
    mode = str(row.get("billing_mode") or billing.BILLING_METERED_API)
    if mode != billing.BILLING_METERED_API:
        return "complete"
    if str(row.get("status") or "") == "ambiguous_retained":
        return "missing"
    if str(row.get("usage_status") or "") == "partial":
        return "partial"
    cost = row.get("cost") or {}
    if str(row.get("usage_status") or "") == "complete" and cost.get("actual_micro_usd") is not None:
        return "complete"
    if row.get("token_evidence") == EV_EXACT:
        return "complete"
    return "missing"


# ---------------------------------------------------------------- rollups


def _rollup(rows: Sequence[Mapping[str, Any]], key_fn) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = key_fn(row)
        bucket = out.setdefault(key, {
            "attempts": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "settled_micro_usd": 0,
            "retained_liability_micro_usd": 0,
            "complete": 0,
            "partial": 0,
            "missing": 0,
        })
        bucket["attempts"] += 1
        tokens = row.get("tokens") or {}
        bucket["prompt_tokens"] += int(tokens.get("prompt") or 0)
        bucket["completion_tokens"] += int(tokens.get("completion") or 0)
        bucket["cached_tokens"] += int(tokens.get("cached") or 0)
        bucket["cache_write_tokens"] += int(tokens.get("cache_write") or 0)
        bucket["reasoning_tokens"] += int(tokens.get("reasoning") or 0)
        cost = row.get("cost") or {}
        bucket["settled_micro_usd"] += int(cost.get("actual_micro_usd") or 0)
        bucket["retained_liability_micro_usd"] += int(
            cost.get("retained_liability_micro_usd") or 0)
        cls = row.get("_coverage") or _coverage_class(row)
        if cls in bucket:
            bucket[cls] += 1
    return out


# ------------------------------------------------------------------ lineage


def _lineage(rows: Sequence[Mapping[str, Any]], root_id: str) -> dict[str, Any]:
    """Discover grandchildren from durable lineage; detect cycles/orphans.

    WP-9619 F09: traversal is transitive from the root and keeps every
    attempt per ``child_id`` (retries are never overwritten). Rows linked
    via ``parent_task_id``/``retry_of`` to any discovered node expand the
    frontier, so transitive grandchildren are found even when the root
    coordinator itself carries ``child_id == ""``.
    """
    by_child: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        cid = str(r.get("child_id") or "")
        if cid:
            by_child.setdefault(cid, []).append(r)
    descendants: set[str] = set()
    visited: set[str] = set()
    cycles: list[list[str]] = []
    frontier: list[str] = [root_id] if root_id else []
    guard = 0
    while frontier and guard < 10_000:
        guard += 1
        node = frontier.pop()
        if not node or node in visited:
            continue
        visited.add(node)
        if node != root_id:
            descendants.add(node)
        children = [
            str(r.get("child_id") or "") for r in rows
            if str(r.get("parent_task_id") or "") == node
            and str(r.get("child_id") or "")
        ]
        # Durable lineage: child rows may also link via retry_of/parent ids.
        children.extend(
            str(r.get("child_id") or "") for r in rows
            if str(r.get("retry_of") or "") == node
            and str(r.get("child_id") or "") != node
        )
        for child in children:
            if child == node:
                cycles.append([node, node])
                continue
            if child not in visited:
                frontier.append(child)
    # Orphan/unavailable evidence: rows referencing parents outside scope.
    known_nodes = descendants | {root_id} | set(by_child.keys())
    orphans: list[str] = []
    for row in rows:
        parent = str(row.get("parent_task_id") or "")
        if parent and parent not in known_nodes and parent != root_id:
            orphans.append(str(row.get("entry_id") or row.get("attempt_id") or ""))
    # Simple cycle detection over parent pointers (retry attempts kept as
    # lists; the first recorded attempt anchors the pointer walk).
    for row in rows:
        seen: list[str] = []
        cursor = str(row.get("parent_task_id") or "")
        hops = 0
        while cursor and hops < 100:
            if cursor in seen:
                cycles.append(seen + [cursor])
                break
            seen.append(cursor)
            attempts = by_child.get(cursor)
            nxt = attempts[0] if attempts else None
            cursor = str((nxt or {}).get("parent_task_id") or "") if nxt else ""
            hops += 1
    return {
        "root_task_id": root_id,
        "descendant_children": sorted(descendants),
        "grandchildren": sorted(
            str(r.get("child_id") or "") for r in rows
            if str(r.get("parent_task_id") or "") in descendants
            and str(r.get("child_id") or "")
        ),
        "attempts_by_child": {
            cid: [str(r.get("entry_id") or "") for r in attempts]
            for cid, attempts in sorted(by_child.items())
        },
        "cycles": cycles,
        "orphans": sorted(set(orphans)),
        "unavailable_evidence": sorted(
            str(r.get("entry_id") or "") for r in rows
            if r.get("token_evidence") == EV_UNKNOWN
        ),
    }


# ----------------------------------------------------------------- headroom


def _controller_snapshot(controller: Any | None) -> dict[str, Any] | None:
    """Read controller category remainders once, outside any ledger lock.

    WP-9619 F04: ``BudgetCompletionController`` reconciles against ledger
    state under its own lock, so reading it while the ledger snapshot lock
    is held would deadlock on the ledger file lock. Callers inside a locked
    snapshot pass the precomputed result via ``controller_snapshot``.
    """
    if controller is None:
        return None
    try:
        from . import budget_completion as bc
        cats = tuple(getattr(bc, "CATEGORIES", ()))
        prot = tuple(getattr(bc, "PROTECTED_CATEGORIES", ()))
        impl = str(getattr(bc, "CATEGORY_IMPLEMENTATION", "implementation"))
        remaining = {
            str(cat): int(controller.remaining_micro_usd(cat)) for cat in cats
        }
        micro = Decimal(1_000_000)
        return {
            "remaining_usd": {
                cat: float(Decimal(remaining[cat]) / micro) for cat in cats
            },
            "protected_micro_usd": sum(
                int(remaining.get(str(cat), 0)) for cat in prot),
            "implementation_micro_usd": (
                int(remaining[impl]) if impl in remaining else None),
            "categories": {
                str(cat): {
                    "remaining_usd": float(Decimal(remaining[cat]) / micro),
                    "protected": str(cat) in prot,
                }
                for cat in cats
            },
        }
    except Exception:  # noqa: BLE001 - controller optional/best-effort
        return None


def compute_headroom(
    ledger: BillingLedger,
    *,
    controller: Any | None = None,
    state: Mapping[str, Any] | None = None,
    project_id: str = "",
    controller_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remaining permitted spend across applicable constraints.

    Each unresolved exposure (active reservations, retained ambiguous and
    unknown liability) is subtracted exactly once via the ledger's committed
    totals. Protected category funds are reported separately and never
    advertised as generally spendable: bounded headroom subtracts protected
    verification/recovery reserves and never exceeds the controller's
    implementation remainder (WP-9619 F04). Amounts are computed in exact
    Decimal/micro-USD. ``state`` optionally carries an already-locked ledger
    snapshot so callers compute headroom from the same revision as the rest
    of the report; ``project_id`` restricts project cap constraints to the
    queried project instead of applying every ledger project limit.
    """
    warnings: list[str] = []
    if not Path(ledger.ledger_path).exists():
        return {
            "status": HEADROOM_UNAVAILABLE,
            "amount_usd": None,
            "amount_micro_usd": None,
            "enforcement": "none",
            "guarantee": False,
            "reason": "ledger state not found",
            "warnings": warnings,
        }
    # WP-9619 F03: a corrupt/unreadable ledger never advertises spendable
    # headroom; spendable funds are unknown until the state is repaired.
    if str(getattr(ledger, "state_integrity", "ok")) == "corrupt":
        return {
            "status": HEADROOM_UNAVAILABLE,
            "amount_usd": None,
            "amount_micro_usd": None,
            "enforcement": "none",
            "guarantee": False,
            "reason": "corrupt ledger state: spendable headroom unknown",
            "warnings": warnings,
        }
    if state is None:
        # Standalone read: take one raw locked snapshot and derive from it
        # (the summary projection does not expose project limits, so the
        # raw durable state is the correct source for cap constraints).
        try:
            with ledger._locked_state(mutate=False) as raw_state:
                raw = dict(raw_state)
        except Exception as exc:  # noqa: BLE001 - surface as unavailable
            return {
                "status": HEADROOM_UNAVAILABLE,
                "amount_usd": None,
                "amount_micro_usd": None,
                "enforcement": "none",
                "guarantee": False,
                "reason": f"ledger unreadable: {exc}",
                "warnings": warnings,
            }
    else:
        raw = dict(state)
    if raw.get("poisoned"):
        return {
            "status": HEADROOM_POISONED,
            "amount_usd": None,
            "amount_micro_usd": None,
            "enforcement": "strict",
            "guarantee": False,
            "reason": str(raw.get("poison_reason") or "poisoned ledger"),
            "warnings": warnings,
        }
    strict = bool(billing._state_is_strict(raw))
    cap = float(raw.get("max_cost_usd") or 0.0)
    daily_limit = float(raw.get("daily_limit_usd") or 0.0)
    project_limits = dict(raw.get("project_limits_usd") or {})
    committed_d = _dec(
        BillingLedger._compute_totals(raw).get("total_committed_usd"))
    daily_committed_d = _dec(
        BillingLedger._compute_totals(
            raw, day=billing._day_key(time.time())
        ).get("total_committed_usd"))
    missing_receipts_flag = int(
        BillingLedger._compute_totals(raw).get("missing_receipts") or 0) > 0

    def _project_committed(pid: str) -> Decimal:
        return _dec(
            BillingLedger._compute_totals(
                raw, project_id=str(pid)
            ).get("total_committed_usd"))

    constraints: list[dict[str, Any]] = []
    remaining_ds: list[Decimal] = []
    if cap > 0:
        cap_d = _dec(cap)
        task_remaining = max(Decimal("0"), cap_d - committed_d)
        constraints.append({
            "name": "task_cap",
            "limit_usd": float(cap_d),
            "committed_usd": float(committed_d),
            "remaining_usd": float(task_remaining),
        })
        remaining_ds.append(task_remaining)
    if daily_limit > 0:
        daily_limit_d = _dec(daily_limit)
        daily_remaining = max(Decimal("0"), daily_limit_d - daily_committed_d)
        constraints.append({
            "name": "daily_cap",
            "limit_usd": float(daily_limit_d),
            "committed_usd": float(daily_committed_d),
            "remaining_usd": float(daily_remaining),
        })
        remaining_ds.append(daily_remaining)
    # WP-9619 F04: honor the queried project instead of unconditionally
    # applying every configured project limit.
    limit_items = sorted((str(pid), lim) for pid, lim in project_limits.items())
    if project_id:
        limit_items = [
            (pid, lim) for pid, lim in limit_items if pid == str(project_id)]
    for pid, lim in limit_items:
        lim_d = _dec(lim)
        if lim_d <= 0:
            continue
        proj_committed = _project_committed(pid)
        proj_remaining = max(Decimal("0"), lim_d - proj_committed)
        constraints.append({
            "name": f"project_cap:{pid}",
            "limit_usd": float(lim_d),
            "committed_usd": float(proj_committed),
            "remaining_usd": float(proj_remaining),
        })
        remaining_ds.append(proj_remaining)

    if controller_snapshot is None and controller is not None:
        # Standalone reads are safe outside a held ledger snapshot lock.
        controller_snapshot = _controller_snapshot(controller)
    protected: dict[str, Any] = {}
    protected_micro = 0
    impl_micro: int | None = None
    if controller_snapshot:
        protected = {
            "categories": controller_snapshot.get("categories") or {},
            "note": "protected funds are reserved for verification/"
                    "recovery categories and are never advertised as "
                    "generally spendable headroom",
        }
        protected_micro = int(
            controller_snapshot.get("protected_micro_usd") or 0)
        impl_micro = controller_snapshot.get("implementation_micro_usd")

    # WP-9619 F04: without any cap constraint there is no bounded headroom
    # to advertise — even when a controller is supplied. Protected funds
    # stay a separate reported allocation.
    if not constraints:
        if strict:
            status = HEADROOM_UNBOUNDED
            reason = "strict ledger without a configured cap: safety cannot " \
                     "be established"
            amount = None
        else:
            status = HEADROOM_UNCAPPED
            reason = "no cap configured"
            amount = None
        return {
            "status": status,
            "amount_usd": amount,
            "amount_micro_usd": None,
            "enforcement": "strict" if strict else "advisory",
            "guarantee": False,
            "reason": reason,
            "constraints": constraints,
            "protected_allocations": protected,
            "warnings": warnings,
        }
    # Exact Decimal remaining; protected reserves are subtracted from the
    # generally spendable amount and never advertised as spendable.
    ledger_remaining_d = min(remaining_ds)
    spendable_micro = int(
        billing.usd_to_micro(
            billing._round_nano_usd(ledger_remaining_d), rounding="floor") or 0)
    if controller_snapshot is not None:
        spendable_micro = max(
            Decimal("0"),
            Decimal(spendable_micro - protected_micro),
        )
        if impl_micro is not None:
            spendable_micro = min(spendable_micro, int(impl_micro))
    amount_d = Decimal(int(spendable_micro)) / Decimal(1_000_000)
    amount_usd = float(billing._round_nano_usd(amount_d))
    status = HEADROOM_BOUNDED
    if missing_receipts_flag:
        warnings.append(
            "missing receipts: headroom is net of retained maximum liability "
            "but final amounts may still rise")
    return {
        "status": status,
        "amount_usd": amount_usd,
        "amount_micro_usd": int(spendable_micro),
        "enforcement": "strict" if strict else "advisory",
        "guarantee": strict,
        "reason": "",
        "constraints": constraints,
        "protected_allocations": protected,
        "warnings": warnings,
    }


# ------------------------------------------------------------- projections


def _entry_in_scope(
    ent: Mapping[str, Any],
    query: UsageQuery,
    root: str,
) -> bool:
    """Scope/project/day match for one ledger entry (no dedup/refusal skip)."""
    pid = str(ent.get("project_id") or "")
    rid = str(ent.get("root_task_id") or "")
    cid = str(ent.get("child_id") or "")
    sid = str(ent.get("session_id") or "")
    camp = str(ent.get("campaign_id") or "")
    if query.project_id and pid and pid != query.project_id:
        return False
    scope = query.scope
    if scope == "session" and query.session_id:
        if sid != query.session_id and cid != query.session_id \
                and rid != query.session_id:
            return False
    elif scope == "tree" and root:
        # Direct links only; transitive expansion happens in
        # _tree_entry_ids before this predicate is consulted.
        if rid != root and cid != root \
                and str(ent.get("parent_task_id") or "") != root:
            return False
    elif scope == "campaign" and query.campaign_id:
        if camp != query.campaign_id:
            return False
    return True


def _tree_entry_ids(
    entries: Sequence[Any],
    query: UsageQuery,
    root: str,
) -> set[int]:
    """WP-9619 F09: transitive durable-lineage scope for ``tree`` queries.

    Discovers every entry reachable from the root through durable
    ``parent_task_id``/``retry_of``/``root_task_id``/``child_id`` links —
    including transitive grandchildren and retry attempts sharing a
    ``child_id`` — instead of the old one-hop filter. Multiple attempts per
    ``child_id`` are all preserved.
    """
    candidates = [
        ent for ent in entries
        if isinstance(ent, dict) and str(ent.get("status") or "") != "refused"
        and not (query.project_id
                 and str(ent.get("project_id") or "")
                 and str(ent.get("project_id") or "") != query.project_id)
    ]
    allowed: set[int] = set()
    nodes: set[str] = {root}
    # Direct links: the root's own rows, its children and its retries.
    for ent in candidates:
        rid = str(ent.get("root_task_id") or "")
        cid = str(ent.get("child_id") or "")
        parent = str(ent.get("parent_task_id") or "")
        retry = str(ent.get("retry_of") or "")
        if rid == root or cid == root or parent == root or retry == root:
            allowed.add(id(ent))
            if cid:
                nodes.add(cid)
    # Transitive expansion over the durable parent/retry graph.
    for _ in range(10_000):
        added = False
        for ent in candidates:
            if id(ent) in allowed:
                continue
            parent = str(ent.get("parent_task_id") or "")
            retry = str(ent.get("retry_of") or "")
            if parent in nodes or retry in nodes:
                allowed.add(id(ent))
                added = True
                cid = str(ent.get("child_id") or "")
                if cid and cid not in nodes:
                    nodes.add(cid)
                    added = True
        if not added:
            break
    return allowed


def _scope_rows(
    entries: Sequence[Any],
    query: UsageQuery,
    state: Mapping[str, Any],
    allowed_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    root = query.root_task_id or str(state.get("root_task_id") or "")
    for ent in entries:
        if not isinstance(ent, dict):
            continue
        # Pre-dispatch refusals are not attempts: they are counted
        # separately in coverage and never appear as attempt rows.
        if str(ent.get("status") or "") == "refused":
            continue
        eid = str(ent.get("entry_id") or "")
        if eid and eid in seen:
            continue
        if eid:
            seen.add(eid)
        if allowed_ids is not None:
            # WP-9619 F09: transitive durable-lineage tree scope.
            if id(ent) not in allowed_ids:
                continue
        elif not _entry_in_scope(ent, query, root):
            continue
        if query.day:
            day = _day_in_tz(_effective_ts(ent), query.timezone)
            if day != query.day:
                continue
        row = _attempt_row(ent)
        row["_coverage"] = _coverage_class(row)
        rows.append(row)
    return rows


def _reservation_in_scope(res: Mapping[str, Any], query: UsageQuery) -> bool:
    """WP-9619 F02: matching active reservations for a scoped query.

    A reservation matches when its recorded identity lines up with the
    query scope; queries without scope identifiers keep the full
    ledger-wide outstanding set.
    """
    sid = str(query.session_id or "")
    root = str(query.root_task_id or "")
    camp = str(query.campaign_id or "")
    pid = str(query.project_id or "")
    if not (sid or root or camp or pid):
        return True
    qd = res.get("quote") if isinstance(res.get("quote"), Mapping) else {}
    r_root = str(res.get("root_task_id") or (qd or {}).get("root_task_id") or "")
    r_child = str(res.get("child_id") or (qd or {}).get("child_id") or "")
    r_pid = str(res.get("project_id") or (qd or {}).get("project_id") or "")
    r_sid = str((qd or {}).get("session_id") or "")
    r_camp = str((qd or {}).get("campaign_id") or "")
    if sid and sid not in (r_sid, r_child, r_root):
        return False
    if root and root not in (r_root, r_child):
        return False
    if camp and r_camp != camp:
        return False
    if pid and r_pid != pid:
        return False
    return True


def project_usage(
    ledger: BillingLedger,
    query: UsageQuery | None = None,
    *,
    controller: Any | None = None,
) -> dict[str, Any]:
    """Build the versioned read-only UsageReport from one locked snapshot.

    Refreshes never mutate accounting state and never issue inference
    requests; the report is computed purely from persisted ledger state.

    WP-9619 F02: summary, coverage, detail, rule counters and headroom are
    computed from ONE locked state snapshot at one publication revision.
    Summary and rule counters use the scoped/as-of filtered entries and
    matching active reservations; ledger-wide cap constraints stay distinct
    in headroom. WP-9619 F03: corrupt/unreadable durable state surfaces
    explicit visible uncertainty instead of fresh/exact $0 totals.
    """
    query = query or UsageQuery()
    _tz(query.timezone)  # validate IANA zone early
    now = time.time()
    # Controller reads happen OUTSIDE the ledger snapshot lock: the
    # completion controller reconciles against ledger state under its own
    # lock, and nesting would deadlock on the ledger file lock.
    controller_snapshot = _controller_snapshot(controller)
    with ledger._locked_state(mutate=False) as state:  # read-only snapshot
        revision = int(state.get("revision") or 0)
        entries = [dict(e) for e in (state.get("entries") or []) if isinstance(e, dict)]
        adjustments = [dict(a) for a in (state.get("adjustments") or []) if isinstance(a, dict)]
        last_quote = state.get("last_quote_summary") if isinstance(
            state.get("last_quote_summary"), dict) else None
        snapshot_state = dict(state)
        integrity = str(getattr(ledger, "state_integrity", "ok"))
        # Scoped/as-of view: the same entries drive detail rows, summary,
        # rule counters and coverage (single publication revision).
        if query.as_of is not None:
            as_of = float(query.as_of)
            scoped_entries = [e for e in entries
                              if (_effective_ts(e) or 0.0) <= as_of]
        else:
            as_of = now
            scoped_entries = entries
        root = query.root_task_id or str(snapshot_state.get("root_task_id") or "")
        allowed_ids = (
            _tree_entry_ids(scoped_entries, query, root)
            if query.scope == "tree" and root else None)
        scoped = _scoped_entries(scoped_entries, query, root, allowed_ids)
        reservations = state.get("active_reservations") or {}
        scoped_reservations = {
            str(rid): dict(res) for rid, res in reservations.items()
            if isinstance(res, dict) and _reservation_in_scope(res, query)
        }
        rows = _scope_rows(scoped_entries, query, snapshot_state, allowed_ids)
        coverage = {
            "dispatched_attempts": sum(1 for r in rows if r["dispatched"]),
            "complete": sum(1 for r in rows if r["_coverage"] == "complete"),
            "partial": sum(1 for r in rows if r["_coverage"] == "partial"),
            "missing": sum(1 for r in rows if r["_coverage"] == "missing"),
            "pre_dispatch_refusals_excluded": sum(
                1 for e in scoped
                if str(e.get("status") or "") == "refused"),
        }
        # Summary/rule counters from the scoped snapshot totals (never
        # whole-ledger totals for a scoped query); ledger-wide cap
        # constraints stay distinct inside headroom.
        filtered_state = dict(snapshot_state)
        filtered_state["entries"] = scoped
        filtered_state["active_reservations"] = scoped_reservations
        totals = BillingLedger._compute_totals(filtered_state)
        summary = _summary_block(
            ledger, snapshot_state, rows, totals, query, now,
            ((controller_snapshot or {}).get("remaining_usd") or {}))
        detail = _detail_block(rows, adjustments, query, snapshot_state)
        counters = _rule_counters_block(
            revision, last_quote, rows, totals, snapshot_state,
            integrity=integrity)
        headroom = compute_headroom(
            ledger,
            controller=controller,
            state=snapshot_state,
            project_id=query.project_id,
            controller_snapshot=controller_snapshot,
        )
    freshness = "fresh"
    if integrity == "corrupt":
        freshness = "corrupt"
    elif query.as_of is not None and float(query.as_of) < float(
            snapshot_state.get("updated_at") or 0):
        freshness = "stale_as_of"
    warnings = list(headroom.get("warnings") or [])
    if integrity == "corrupt":
        warnings.append(
            "ledger state is corrupt/unreadable: reported totals are unknown "
            "and the durable file was never rewritten")
    if freshness == "stale_as_of":
        warnings.append(
            "as_of precedes the last ledger update: report reflects the "
            "as-of view, not the current revision")
    # WP-9619 F03: corrupt state must never masquerade as exact $0 spend.
    if integrity == "corrupt":
        summary["known_cost"]["amount_usd"] = None
        summary["known_cost"]["amount_micro_usd"] = None
        summary["known_cost"]["source"] = "unknown"
        summary["known_cost"]["evidence"] = EV_UNKNOWN
    report = {
        "schema_version": SCHEMA_VERSION,
        "contract": CONTRACT,
        "generated_at": now,
        "identity": {
            "ledger_revision": revision,
            "ledger_path_name": Path(ledger.ledger_path).name,
            "as_of": as_of,
            "last_sync": now,
            "freshness": freshness,
            "query": query.to_dict(),
            "timezone_reporting": query.timezone,
            "enforcement_timezone": "UTC",
        },
        "coverage": coverage,
        "summary": summary,
        "detail": detail,
        "rule_counters": counters,
        "headroom": headroom,
        "statement_comparison": None,
        "warnings": warnings,
    }
    return report


def _scoped_entries(
    entries: Sequence[Mapping[str, Any]],
    query: UsageQuery,
    root: str,
    allowed_ids: set[int] | None = None,
) -> list[Mapping[str, Any]]:
    """Scope/day/as-of filtered entries (identical predicate to rows)."""
    out: list[Mapping[str, Any]] = []
    for ent in entries:
        if not isinstance(ent, Mapping):
            continue
        if allowed_ids is not None:
            if id(ent) not in allowed_ids:
                continue
        elif not _entry_in_scope(ent, query, root):
            continue
        if query.day:
            day = _day_in_tz(_effective_ts(ent), query.timezone)
            if day != query.day:
                continue
        out.append(ent)
    return out


def _summary_block(
    ledger: BillingLedger,
    state: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    totals: Mapping[str, Any],
    query: UsageQuery,
    now: float,
    protected: Mapping[str, Any] | None,
) -> dict[str, Any]:
    metered_micro = int(totals.get("metered_api_micro_usd") or 0)
    unknown_micro = int(totals.get("unknown_micro_usd") or 0)
    reserved_micro = int(totals.get("reserved_micro_usd") or 0)
    # Context occupancy: most recent assembled request bound (current
    # context), kept separate from cumulative session tokens.
    last_quote = state.get("last_quote_summary") if isinstance(
        state.get("last_quote_summary"), dict) else None
    occupancy = None
    occupancy_source = "unknown"
    if last_quote:
        occupancy = int(last_quote.get("bound_input_tokens") or 0)
        occupancy_source = (
            EV_EXACT if last_quote.get("count_confidence") == billing.COUNT_EXACT
            else EV_DEFENSIBLE_UPPER_BOUND
            if last_quote.get("count_confidence") == billing.COUNT_DEFENSIBLE_UPPER_BOUND
            else EV_ESTIMATED)
    token_evidence = EV_EXACT
    if any(r.get("token_evidence") != EV_EXACT for r in rows):
        token_evidence = EV_UNKNOWN if any(
            r.get("token_evidence") == EV_UNKNOWN for r in rows) else EV_ESTIMATED
    protected_allocations: dict[str, Any] = dict(protected or {})
    return {
        "context": {
            "occupancy_tokens": occupancy,
            "occupancy_evidence": occupancy_source,
            "source": "last_assembled_request",
            "capacity_tokens": None,
        },
        "cumulative": {
            "prompt_tokens": int(totals.get("prompt_tokens") or 0),
            "completion_tokens": int(totals.get("completion_tokens") or 0),
            "total_tokens": (
                int(totals.get("prompt_tokens") or 0)
                + int(totals.get("completion_tokens") or 0)),
            "reasoning_tokens": int(totals.get("reasoning_tokens") or 0),
            "cached_tokens": int(totals.get("cached_tokens") or 0),
            "cache_write_tokens": int(totals.get("cache_write_tokens") or 0),
            "evidence": token_evidence,
        },
        "known_cost": {
            "amount_usd": totals.get("metered_api_usd"),
            "amount_micro_usd": metered_micro,
            "currency": str(state.get("currency") or "USD"),
            "source": "calculated_from_reported_usage",
            "settled_attempts": int(totals.get("settled_attempts") or 0),
        },
        "pending_maximum_liability": {
            "amount_usd": totals.get("unknown_usd"),
            "amount_micro_usd": unknown_micro,
            "reserved_outstanding_usd": totals.get("reserved_usd"),
            "reserved_outstanding_micro_usd": reserved_micro,
            "note": "maximum unresolved exposure; never summed with covered "
                    "charges",
        },
        "missing_receipts": int(totals.get("missing_receipts") or 0),
        "protected_allocations": protected_allocations,
        "flat_rate_quota": {
            "calls": int(totals.get("flat_rate_quota_calls") or 0),
            "tokens": int(totals.get("flat_rate_quota_tokens") or 0),
        },
        "local_usage": {
            "calls": int(totals.get("local_gpu_calls") or 0),
            "seconds": totals.get("local_gpu_seconds"),
        },
        "electricity_estimate": {
            "kwh": totals.get("electricity_kwh_est"),
            "usd": totals.get("electricity_usd_est"),
            "advisory": True,
        },
        "provisional": {
            "note": "provisional stream counters are never settled as "
                    "confirmed; see detail.attempts usage_status",
            "partial_usage_attempts": int(totals.get("ambiguous_attempts") or 0),
        },
        "last_update": float(state.get("updated_at") or now),
        "as_of": now,
    }


def _detail_block(
    rows: Sequence[Mapping[str, Any]],
    adjustments: Sequence[Mapping[str, Any]],
    query: UsageQuery,
    state: Mapping[str, Any],
) -> dict[str, Any]:
    root = query.root_task_id or str(state.get("root_task_id") or "")
    public_rows = [{k: v for k, v in r.items() if k != "_coverage"} for r in rows]
    own_rows = [r for r in rows if not r.get("parent_task_id")
                or str(r.get("child_id") or "") == root]
    by_day = _rollup(rows, lambda r: _day_in_tz(r.get("effective_at"), query.timezone))
    rollups = {
        "by_session": _rollup(rows, lambda r: r.get("session_id") or r.get("child_id") or "unattributed"),
        "by_root": _rollup(rows, lambda r: r.get("root_task_id") or "unattributed"),
        "by_project": _rollup(rows, lambda r: r.get("project_id") or "unattributed"),
        "by_campaign": _rollup(rows, lambda r: r.get("campaign_id") or "unattributed"),
        "by_day": by_day,
        "by_model": _rollup(rows, lambda r: r.get("model") or "unknown"),
        "by_provider": _rollup(rows, lambda r: r.get("provider") or "unknown"),
        "by_upstream": _rollup(rows, lambda r: r.get("upstream") or "unknown"),
        "by_role": _rollup(rows, lambda r: r.get("role") or "worker"),
        "by_attempt": _rollup(rows, lambda r: str(r.get("attempt_index") or 1)),
    }
    unattributed = [
        r.get("entry_id") for r in rows
        if not r.get("project_id") and not r.get("session_id") and not r.get("actor")
    ]
    return {
        "attempts": public_rows,
        "adjustments": [dict(a) for a in adjustments],
        "rollups": rollups,
        "own": {
            "attempts": len(own_rows),
            "settled_micro_usd": sum(
                int((r.get("cost") or {}).get("actual_micro_usd") or 0)
                for r in own_rows),
        },
        "inclusive": {
            "attempts": len(rows),
            "settled_micro_usd": sum(
                int((r.get("cost") or {}).get("actual_micro_usd") or 0)
                for r in rows),
        },
        "unattributed": unattributed,
        "lineage": _lineage(rows, root),
        "day_attribution": {
            "effective_time_basis": "original attempt effective time",
            "correction_arrival_basis": "adjustment.received_at (separate)",
            "reporting_timezone": query.timezone,
            "enforcement_timezone": "UTC",
        },
        "double_rollup_guard": "each attempt row is counted exactly once per "
                               "rollup; parent rollups are never added to "
                               "child rollups in the same total",
    }


def _rule_counters_block(
    revision: int,
    last_quote: Mapping[str, Any] | None,
    rows: Sequence[Mapping[str, Any]],
    totals: Mapping[str, Any],
    state: Mapping[str, Any],
    integrity: str = "ok",
) -> dict[str, Any]:
    blocking: list[str] = []
    # WP-9619 F03: a corrupt/unreadable ledger blocks every counter with an
    # explicit reason instead of reporting safe-looking exact zeros.
    if integrity == "corrupt":
        blocking.append("corrupt_ledger")
    if state.get("poisoned"):
        blocking.append("ledger_poisoned")
    if int(totals.get("missing_receipts") or 0) > 0:
        blocking.append("missing_receipts")
    unknown_token_evidence = any(
        r.get("token_evidence") == EV_UNKNOWN for r in rows)
    estimated_token_evidence = any(
        r.get("token_evidence") == EV_ESTIMATED for r in rows)
    if unknown_token_evidence:
        blocking.append("unknown_token_evidence")
    if estimated_token_evidence:
        blocking.append("estimated_token_evidence")
    # Assembled next-request input (separate from cumulative session tokens).
    assembled_value = None
    assembled_evidence = EV_UNKNOWN
    if last_quote:
        conf = str(last_quote.get("count_confidence") or "")
        assembled_value = int(last_quote.get("bound_input_tokens") or 0)
        if conf == billing.COUNT_EXACT:
            assembled_evidence = EV_EXACT
        elif conf == billing.COUNT_DEFENSIBLE_UPPER_BOUND:
            assembled_evidence = EV_DEFENSIBLE_UPPER_BOUND
        elif conf == billing.COUNT_ADVISORY_ESTIMATE:
            assembled_evidence = EV_ESTIMATED
        if last_quote.get("unknown_components"):
            assembled_evidence = EV_UNKNOWN
    cumulative_tokens = (
        int(totals.get("prompt_tokens") or 0)
        + int(totals.get("completion_tokens") or 0))
    cumulative_evidence = EV_EXACT
    if any(r.get("token_evidence") != EV_EXACT for r in rows):
        cumulative_evidence = EV_UNKNOWN if any(
            r.get("token_evidence") == EV_UNKNOWN for r in rows) else EV_ESTIMATED
    # WP-9619 F02: settled-spend evidence is "unknown" (never "estimated")
    # when the ledger is poisoned/corrupt or unknown exposure is present;
    # only pure estimation gaps degrade to "estimated".
    _unknown_exposure = bool(
        integrity == "corrupt"
        or state.get("poisoned")
        or int(totals.get("missing_receipts") or 0) > 0
        or unknown_token_evidence)
    if _unknown_exposure:
        spend_evidence = EV_UNKNOWN
    elif blocking:
        spend_evidence = EV_ESTIMATED
    else:
        spend_evidence = EV_EXACT
    return {
        "schema": "wp9619.rule-counters.v1",
        "revision": revision,
        "counters": {
            "assembled_next_request_input_tokens": {
                "value": assembled_value,
                "unit": "tokens",
                "evidence": assembled_evidence,
                "applicability": "wp-9621 context cutover routing",
                "blocking_reasons": (
                    ["no_assembled_request"] if last_quote is None
                    else list(last_quote.get("unknown_components") or [])),
            },
            "cumulative_session_tokens": {
                "value": cumulative_tokens,
                "unit": "tokens",
                "evidence": cumulative_evidence,
                "applicability": "reporting and budget visibility",
                "blocking_reasons": list(blocking),
            },
            "cumulative_settled_spend": {
                "value_micro_usd": int(totals.get("metered_api_micro_usd") or 0),
                "value_usd": totals.get("metered_api_usd"),
                "unit": "micro_usd",
                "evidence": spend_evidence,
                "applicability": "spend-boundary rule evaluation",
                "blocking_reasons": list(blocking),
            },
        },
        "display_note": "rule eligibility must use these exact integer/micro "
                        "values, never rounded or formatted display values",
    }


def _merge_summary(reports: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """WP-9619 F08: aggregate summary blocks across all ledgers.

    Numeric accumulations stay exact (micro-USD integers); never copies a
    single ledger's summary as the whole-project total.
    """
    if not reports:
        return None
    first = dict(reports[0].get("summary") or {})
    out = dict(first)

    def _sum(path_keys: tuple[str, str]) -> int:
        block, key = path_keys
        total = 0
        for rep in reports:
            block_data = (rep.get("summary") or {}).get(block) or {}
            total += int(block_data.get(key) or 0)
        return total

    cum = dict(first.get("cumulative") or {})
    for key in ("prompt_tokens", "completion_tokens", "total_tokens",
                "reasoning_tokens", "cached_tokens", "cache_write_tokens"):
        cum[key] = _sum(("cumulative", key))
    out["cumulative"] = cum
    if any((rep.get("summary") or {}).get("cumulative", {}).get("evidence")
           == EV_UNKNOWN for rep in reports):
        cum["evidence"] = EV_UNKNOWN
    elif any((rep.get("summary") or {}).get("cumulative", {}).get("evidence")
             == EV_ESTIMATED for rep in reports):
        cum["evidence"] = EV_ESTIMATED

    known = dict(first.get("known_cost") or {})
    micros = []
    for rep in reports:
        amount = (rep.get("summary") or {}).get("known_cost", {}).get(
            "amount_micro_usd")
        micros.append(int(amount) if amount is not None else None)
    if any(m is None for m in micros):
        known["amount_micro_usd"] = None
        known["amount_usd"] = None
        known["source"] = "unknown"
    else:
        total_micro = sum(micros)  # type: ignore[arg-type]
        known["amount_micro_usd"] = total_micro
        known["amount_usd"] = float(
            Decimal(total_micro) / Decimal(1_000_000))
    known["settled_attempts"] = _sum(("known_cost", "settled_attempts"))
    out["known_cost"] = known

    pending = dict(first.get("pending_maximum_liability") or {})
    pend_micros = []
    for rep in reports:
        amount = (rep.get("summary") or {}).get(
            "pending_maximum_liability", {}).get("amount_micro_usd")
        pend_micros.append(int(amount) if amount is not None else None)
    if any(m is None for m in pend_micros):
        pending["amount_micro_usd"] = None
        pending["amount_usd"] = None
    else:
        total_micro = sum(pend_micros)  # type: ignore[arg-type]
        pending["amount_micro_usd"] = total_micro
        pending["amount_usd"] = float(
            Decimal(total_micro) / Decimal(1_000_000))
    pending["reserved_outstanding_micro_usd"] = _sum(
        ("pending_maximum_liability", "reserved_outstanding_micro_usd"))
    pending["reserved_outstanding_usd"] = float(
        Decimal(int(pending["reserved_outstanding_micro_usd"]))
        / Decimal(1_000_000))
    out["pending_maximum_liability"] = pending

    out["missing_receipts"] = sum(
        int((rep.get("summary") or {}).get("missing_receipts") or 0)
        for rep in reports)
    flat = dict(first.get("flat_rate_quota") or {})
    flat["calls"] = _sum(("flat_rate_quota", "calls"))
    flat["tokens"] = _sum(("flat_rate_quota", "tokens"))
    out["flat_rate_quota"] = flat
    local = dict(first.get("local_usage") or {})
    local["calls"] = _sum(("local_usage", "calls"))
    local["seconds"] = sum(
        float((rep.get("summary") or {}).get("local_usage", {}).get("seconds") or 0)
        for rep in reports)
    out["local_usage"] = local
    elec = dict(first.get("electricity_estimate") or {})
    elec["kwh"] = sum(
        float((rep.get("summary") or {}).get("electricity_estimate", {}).get("kwh") or 0)
        for rep in reports)
    elec["usd"] = sum(
        float((rep.get("summary") or {}).get("electricity_estimate", {}).get("usd") or 0)
        for rep in reports)
    out["electricity_estimate"] = elec
    prov = dict(first.get("provisional") or {})
    prov["partial_usage_attempts"] = _sum(("provisional", "partial_usage_attempts"))
    out["provisional"] = prov
    out["last_update"] = max(
        float((rep.get("summary") or {}).get("last_update") or 0)
        for rep in reports)
    return out


def _merge_rule_counters(reports: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """WP-9619 F08: aggregate rule counters across all ledgers."""
    if not reports:
        return None
    first = dict(reports[0].get("rule_counters") or {})
    counters = {k: dict(v) for k, v in (first.get("counters") or {}).items()}
    out = dict(first)
    spend_values = []
    for rep in reports:
        counters_data = (rep.get("rule_counters") or {}).get("counters") or {}
        spend = counters_data.get("cumulative_settled_spend") or {}
        spend_values.append(int(spend.get("value_micro_usd") or 0))
    spend_total = sum(spend_values)
    evidences = [
        str(((rep.get("rule_counters") or {}).get("counters") or {})
            .get("cumulative_settled_spend", {}).get("evidence") or "")
        for rep in reports]
    blocking: list[str] = []
    for rep in reports:
        reasons = (((rep.get("rule_counters") or {}).get("counters") or {})
                   .get("cumulative_settled_spend", {}).get("blocking_reasons")
                   or [])
        for reason in reasons:
            if reason not in blocking:
                blocking.append(reason)
    if EV_UNKNOWN in evidences or any(
            "corrupt_ledger" in r or "ledger_poisoned" in r for r in blocking):
        spend_evidence = EV_UNKNOWN
    elif EV_ESTIMATED in evidences or blocking:
        spend_evidence = EV_ESTIMATED
    else:
        spend_evidence = EV_EXACT
    if "cumulative_settled_spend" in counters:
        counters["cumulative_settled_spend"]["value_micro_usd"] = spend_total
        counters["cumulative_settled_spend"]["value_usd"] = float(
            Decimal(spend_total) / Decimal(1_000_000))
        counters["cumulative_settled_spend"]["evidence"] = spend_evidence
        counters["cumulative_settled_spend"]["blocking_reasons"] = blocking
    token_values = []
    for rep in reports:
        counters_data = (rep.get("rule_counters") or {}).get("counters") or {}
        token_values.append(int(
            (counters_data.get("cumulative_session_tokens") or {}).get("value")
            or 0))
    token_evidences = [
        str(((rep.get("rule_counters") or {}).get("counters") or {})
            .get("cumulative_session_tokens", {}).get("evidence") or "")
        for rep in reports]
    if "cumulative_session_tokens" in counters:
        counters["cumulative_session_tokens"]["value"] = sum(token_values)
        if EV_UNKNOWN in token_evidences:
            counters["cumulative_session_tokens"]["evidence"] = EV_UNKNOWN
        elif EV_ESTIMATED in token_evidences:
            counters["cumulative_session_tokens"]["evidence"] = EV_ESTIMATED
    # Assembled next-request input is a per-ledger "next request" figure and
    # is not additive across ledgers: the primary ledger's value is reported.
    out["counters"] = counters
    out["aggregation_note"] = (
        "cumulative counters sum every ledger exactly once; "
        "assembled_next_request_input_tokens stays per-primary-ledger")
    return out


def aggregate_usage(
    ledgers: Sequence[BillingLedger],
    query: UsageQuery | None = None,
    *,
    controller: Any | None = None,
) -> dict[str, Any]:
    """Multi-ledger projection with a validated stable revision vector.

    Reads each ledger's revision twice around the snapshot; inconsistent
    reads are retried once, then reported as stale/incomplete with no
    single publication revision. Refreshes never mutate accounting.

    WP-9619 F08: the revision vector uses redacted safe basenames (never
    raw private paths), and summary/rollups/rule counters aggregate across
    every ledger instead of copying the first ledger's blocks.
    """
    query = query or UsageQuery()
    reports: list[dict[str, Any]] = []
    vector: dict[str, int] = {}
    consistent = False
    # Retry inconsistent reads once; then report stale/incomplete.
    for _attempt in range(2):
        stable = True
        vector = {}
        reports = []
        for led in ledgers:
            rid = led.ledger_revision()
            rep = project_usage(led, query, controller=controller)
            rid2 = led.ledger_revision()
            if rid != rid2 or rep["identity"]["ledger_revision"] != rid:
                stable = False
                break
            # Redacted safe basename key: raw absolute ledger paths never
            # leak into the publication identity.
            base = _scrub_text(Path(led.ledger_path).name) or "ledger"
            key = base
            suffix = 2
            while key in vector:
                key = f"{base}#{suffix}"
                suffix += 1
            vector[key] = rid
            reports.append(rep)
        consistent = stable
        if stable:
            break
    if not consistent:
        vector = {}
    primary = reports[0] if reports else None
    merged_rows: list[dict[str, Any]] = []
    seen_rows: set[str] = set()
    for rep in reports:
        for row in rep["detail"]["attempts"]:
            key = str(row.get("entry_id") or "")
            if key and key in seen_rows:
                continue
            if key:
                seen_rows.add(key)
            merged_rows.append(row)
    merged_adjustments: list[dict[str, Any]] = []
    seen_adj: set[str] = set()
    for rep in reports:
        for adj in rep["detail"]["adjustments"]:
            key = str(adj.get("adjustment_id") or "")
            if key and key in seen_adj:
                continue
            if key:
                seen_adj.add(key)
            merged_adjustments.append(adj)
    # WP-9619 F08: cross-ledger rollups from the unique merged attempt rows
    # (never an empty rollups block that silently drops later ledgers).
    rollups = {
        "by_session": _rollup(
            merged_rows,
            lambda r: r.get("session_id") or r.get("child_id") or "unattributed"),
        "by_root": _rollup(
            merged_rows, lambda r: r.get("root_task_id") or "unattributed"),
        "by_project": _rollup(
            merged_rows, lambda r: r.get("project_id") or "unattributed"),
        "by_campaign": _rollup(
            merged_rows, lambda r: r.get("campaign_id") or "unattributed"),
        "by_day": _rollup(
            merged_rows,
            lambda r: _day_in_tz(r.get("effective_at"), query.timezone)),
        "by_model": _rollup(merged_rows, lambda r: r.get("model") or "unknown"),
        "by_provider": _rollup(
            merged_rows, lambda r: r.get("provider") or "unknown"),
        "by_upstream": _rollup(
            merged_rows, lambda r: r.get("upstream") or "unknown"),
        "by_role": _rollup(merged_rows, lambda r: r.get("role") or "worker"),
        "by_attempt": _rollup(
            merged_rows, lambda r: str(r.get("attempt_index") or 1)),
    }
    warnings: list[str] = []
    if not consistent:
        warnings.append(
            "multi-ledger revision vector unstable; report is stale/incomplete")
    if len(reports) > 1:
        # Cross-ledger headroom is not a single constraint picture: each
        # ledger keeps its own caps. Never advertise one ledger's headroom
        # as the aggregate's.
        warnings.append(
            "cross-ledger headroom not aggregated; consult per-ledger reports")
    headroom = (primary or {}).get("headroom") if len(reports) == 1 else None
    report = {
        "schema_version": SCHEMA_VERSION,
        "contract": CONTRACT,
        "generated_at": time.time(),
        "identity": {
            "ledger_revision": None,
            "revision_vector": vector,
            "revision_consistent": consistent,
            "as_of": (primary or {}).get("identity", {}).get("as_of"),
            "last_sync": time.time(),
            "freshness": "fresh" if consistent else "stale_incomplete",
            "query": query.to_dict(),
            "ledgers": len(reports),
        },
        "coverage": {
            "dispatched_attempts": sum(
                (rep.get("coverage") or {}).get("dispatched_attempts", 0)
                for rep in reports),
            "complete": sum((rep.get("coverage") or {}).get("complete", 0) for rep in reports),
            "partial": sum((rep.get("coverage") or {}).get("partial", 0) for rep in reports),
            "missing": sum((rep.get("coverage") or {}).get("missing", 0) for rep in reports),
        },
        "summary": _merge_summary(reports),
        "detail": {
            "attempts": merged_rows,
            "adjustments": merged_adjustments,
            "rollups": rollups,
            "note": "rollups computed across all ledgers from unique attempt "
                    "rows; parent rollups are never added to child rollups",
        },
        "rule_counters": _merge_rule_counters(reports),
        "headroom": headroom,
        "statement_comparison": None,
        "warnings": warnings,
    }
    if consistent:
        report["identity"]["ledger_revision"] = min(vector.values()) if vector else None
    return report


# ------------------------------------------------------------------ exports


def export_usage_json(report: Mapping[str, Any], *, indent: int | None = 2) -> str:
    """Redacted, allowlisted JSON export (never a raw ledger dump)."""
    redacted = _redact(dict(report), allowed_keys=_REPORT_TOP_KEYS)
    detail = redacted.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("attempts"), list):
        detail["attempts"] = [
            _redact(row, allowed_keys=_ROW_KEYS)
            for row in detail["attempts"] if isinstance(row, dict)
        ]
    return json.dumps(redacted, indent=indent, default=str)


def _csv_cell(value: Any) -> Any:
    """Formula-injection protection that preserves exact numeric strings.

    WP-9619 F08: every string cell is scrubbed of secret-looking and
    private-path content, and the injection guard covers leading
    ``[\\r\\n\\t ]`` whitespace/newlines so ``\\n=CMD(...)`` cannot slip
    through unquoted/unprefixed.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float, Decimal)):
        return value
    text = _scrub_text(str(value))
    if not text:
        return ""
    stripped = text.lstrip(" \t\r\n")
    if stripped and stripped[0] in "=+-@":
        try:
            Decimal(stripped)
        except (InvalidOperation, ValueError):
            return "'" + text
    return text


def export_usage_csv(report: Mapping[str, Any]) -> str:
    """Flat CSV of canonical attempt rows with injection-safe cells."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    columns = [
        "entry_id", "reservation_id", "attempt_id", "request_id",
        "root_task_id", "child_id", "session_id", "campaign_id", "actor",
        "project_id", "provider", "upstream", "model", "model_version",
        "role", "site", "status", "billing_mode", "price_status", "currency",
        "dispatched", "effective_at", "received_at",
        "prompt_tokens", "completion_tokens", "fresh_input_tokens",
        "cached_tokens", "cache_write_tokens", "reasoning_tokens",
        "provider_total_tokens", "token_evidence",
        "actual_usd", "actual_micro_usd", "estimated_usd",
        "retained_liability_micro_usd", "amount_source", "usage_status",
    ]
    writer.writerow(columns)
    detail = report.get("detail") if isinstance(report, Mapping) else None
    rows = detail.get("attempts") if isinstance(detail, Mapping) else None
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        tokens = row.get("tokens") if isinstance(row.get("tokens"), Mapping) else {}
        cost = row.get("cost") if isinstance(row.get("cost"), Mapping) else {}
        writer.writerow([
            _csv_cell(row.get("entry_id")),
            _csv_cell(row.get("reservation_id")),
            _csv_cell(row.get("attempt_id")),
            _csv_cell(row.get("request_id")),
            _csv_cell(row.get("root_task_id")),
            _csv_cell(row.get("child_id")),
            _csv_cell(row.get("session_id")),
            _csv_cell(row.get("campaign_id")),
            _csv_cell(row.get("actor")),
            _csv_cell(row.get("project_id")),
            _csv_cell(row.get("provider")),
            _csv_cell(row.get("upstream")),
            _csv_cell(row.get("model")),
            _csv_cell(row.get("model_version")),
            _csv_cell(row.get("role")),
            _csv_cell(row.get("site")),
            _csv_cell(row.get("status")),
            _csv_cell(row.get("billing_mode")),
            _csv_cell(row.get("price_status")),
            _csv_cell(row.get("currency")),
            _csv_cell(row.get("dispatched")),
            _csv_cell(row.get("effective_at")),
            _csv_cell(row.get("received_at")),
            _csv_cell(tokens.get("prompt")),
            _csv_cell(tokens.get("completion")),
            _csv_cell(tokens.get("fresh_input")),
            _csv_cell(tokens.get("cached")),
            _csv_cell(tokens.get("cache_write")),
            _csv_cell(tokens.get("reasoning")),
            _csv_cell(tokens.get("provider_total")),
            _csv_cell(row.get("token_evidence")),
            _csv_cell(cost.get("actual_usd")),
            _csv_cell(cost.get("actual_micro_usd")),
            _csv_cell(cost.get("estimated_usd")),
            _csv_cell(cost.get("retained_liability_micro_usd")),
            _csv_cell(cost.get("amount_source")),
            _csv_cell(row.get("usage_status")),
        ])
    return buf.getvalue()


def rule_counters(report: Mapping[str, Any]) -> dict[str, Any]:
    """Exact rule-counter accessor over a UsageReport (read-only)."""
    if not isinstance(report, Mapping):
        raise UsageReportError("rule_counters requires a UsageReport mapping")
    counters = report.get("rule_counters")
    if not isinstance(counters, Mapping):
        raise UsageReportError("report has no rule_counters block")
    return dict(counters)


# ------------------------------------------------------- statement comparison


def compare_statement(
    report: Mapping[str, Any],
    statement_charges: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare ledger settlements against a supplied provider statement.

    Local and credential-free. Reports matched / differing / unmatched
    (ledger-side without a statement counterpart) and account-only (statement
    charges without a ledger counterpart, including unrelated synthetic
    charges). Settlement alone never implies invoice reconciliation and
    historical prices are never silently repriced.
    """
    detail = report.get("detail") if isinstance(report, Mapping) else None
    rows = detail.get("attempts") if isinstance(detail, Mapping) else []
    ledger_charges: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        cost = row.get("cost") if isinstance(row.get("cost"), Mapping) else {}
        micro = cost.get("actual_micro_usd")
        if micro is None:
            continue
        ledger_charges.append({
            "entry_id": str(row.get("entry_id") or ""),
            "attempt_id": str(row.get("attempt_id") or ""),
            "reservation_id": str(row.get("reservation_id") or ""),
            "micro_usd": int(micro),
            "matched": False,
        })
    matched: list[dict[str, Any]] = []
    differing: list[dict[str, Any]] = []
    account_only: list[dict[str, Any]] = []
    for charge in statement_charges or []:
        if not isinstance(charge, Mapping):
            continue
        micro = charge.get("micro_usd")
        if micro is None and charge.get("amount_usd") is not None:
            micro = billing.usd_to_micro(_dec(charge.get("amount_usd")),
                                         rounding="half_up") or 0
        micro = int(micro or 0)
        target = None
        attempt_id = str(charge.get("attempt_id") or "")
        reservation_id = str(charge.get("reservation_id") or "")
        for lc in ledger_charges:
            if lc["matched"]:
                continue
            if attempt_id and lc["attempt_id"] == attempt_id:
                target = lc
                break
            if reservation_id and lc["reservation_id"] == reservation_id:
                target = lc
                break
        if target is None and not attempt_id and not reservation_id:
            # Exact-amount fallback: unique exact match only, and only when
            # the statement charge carries no explicit attempt/reservation
            # identity. WP-9619 F11: explicit non-matching IDs must stay
            # account_only — a matching amount never forces a match.
            candidates = [lc for lc in ledger_charges
                          if not lc["matched"] and lc["micro_usd"] == micro]
            if len(candidates) == 1:
                target = candidates[0]
        if target is None:
            account_only.append({
                "charge_id": str(charge.get("charge_id") or ""),
                "micro_usd": micro,
                "attempt_id": attempt_id,
                "reservation_id": reservation_id,
            })
            continue
        target["matched"] = True
        record = {
            "entry_id": target["entry_id"],
            "attempt_id": target["attempt_id"],
            "ledger_micro_usd": target["micro_usd"],
            "statement_micro_usd": micro,
        }
        if target["micro_usd"] == micro:
            matched.append(record)
        else:
            differing.append(record)
    unmatched = [
        {"entry_id": lc["entry_id"], "attempt_id": lc["attempt_id"],
         "micro_usd": lc["micro_usd"]}
        for lc in ledger_charges if not lc["matched"]
    ]
    return {
        "schema": "wp9619.statement-comparison.v1",
        "matched": matched,
        "differing": differing,
        "unmatched_ledger": unmatched,
        "account_only": account_only,
        "totals_micro_usd": {
            "ledger_settled": sum(lc["micro_usd"] for lc in ledger_charges),
            "statement": sum(
                int(c.get("micro_usd") or billing.usd_to_micro(
                    _dec(c.get("amount_usd")), rounding="half_up") or 0)
                for c in (statement_charges or []) if isinstance(c, Mapping)),
            "difference": sum(lc["micro_usd"] for lc in ledger_charges)
            - sum(
                int(c.get("micro_usd") or billing.usd_to_micro(
                    _dec(c.get("amount_usd")), rounding="half_up") or 0)
                for c in (statement_charges or []) if isinstance(c, Mapping)),
        },
        "note": "settlement alone does not establish an invoice; differences "
                "are reported, never silently reconciled or repriced",
    }


# ---------------------------------------------------------------- security


def _safe_id(value: str) -> str:
    # WP-9619 F08: traversal/path characters are rejected outright instead
    # of being silently mangled into a different (still unsafe) identifier.
    raw = str(value or "")
    if not raw.strip():
        raise UsageAuthorizationError("unsafe identifier: empty")
    if "/" in raw or "\\" in raw or "\x00" in raw:
        raise UsageAuthorizationError(
            f"unsafe identifier: path/traversal characters in {value!r}")
    clean = _SAFE_ID_RE.sub("_", raw).strip("_")
    if not clean or clean in (".", "..") or clean.startswith(".."):
        raise UsageAuthorizationError(f"unsafe identifier: {value!r}")
    return clean


def resolve_project_ledger(
    root: str | Path,
    *,
    project_id: str = "",
    root_task_id: str = "",
    strict: bool = False,
) -> BillingLedger:
    """Resolve a ledger through instance_paths with authorization checks.

    Rejects arbitrary paths, foreign instances, sibling sessions, traversal
    and symlink escapes: the resolved ledger must live inside this instance's
    project state directory for the given root.

    WP-9619 P0: the returned handle is a read-only :class:`BillingLedger`
    (``BillingLedger.open_read_only``) — resolving a report scope never
    rewrites ledger bytes, bumps the revision or mutates accounting state,
    while strict/authorization semantics are preserved. Missing ledger
    authorization remains fail-closed.

    WP-9619 F08: the ``billing`` directory itself is verified to resolve
    inside the project state directory, so a symlinked ``billing`` dir
    cannot redirect ledger resolution to an external location.
    """
    from . import instance_paths
    root_path = Path(root)
    if not root_path.exists():
        raise UsageAuthorizationError(f"workspace root not found: {root}")
    state_dir = instance_paths.project_state_dir(root_path)
    billing_dir = (state_dir / "billing")
    try:
        billing_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UsageAuthorizationError(
            f"cannot access project state dir: {exc}") from exc
    real_billing = billing_dir.resolve()
    real_state_dir = state_dir.resolve()
    if not real_billing.is_relative_to(real_state_dir):
        raise UsageAuthorizationError(
            "billing directory resolves outside the project state "
            "directory (symlink escape refused)")
    if project_id:
        safe = _safe_id(project_id)
        candidate = real_billing / f"project_{safe}.json"
    elif root_task_id:
        safe = _safe_id(root_task_id)
        candidate = real_billing / f"{safe}.json"
    else:
        raise UsageAuthorizationError(
            "resolve_project_ledger requires project_id or root_task_id")
    real_candidate = candidate.resolve()
    if not real_candidate.is_relative_to(real_billing):
        raise UsageAuthorizationError(
            "ledger resolves outside the authorized project state directory")
    if not real_candidate.exists():
        raise UsageAuthorizationError(
            f"no ledger found for the requested scope: {candidate.name}")
    # Read-only reporting open: never rewrite ledger state bytes or bump the
    # revision when merely resolving a report scope (WP-9619 P0).
    return BillingLedger.open_read_only(real_candidate, strict=strict)


def legacy_receipt_view(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Conservatively deserialize a legacy (pre-WP-9619) receipt.

    Legacy entries lacking usage/money evidence are reported with unknown
    evidence labels; confirmed evidence is never fabricated.
    """
    if not isinstance(receipt, Mapping):
        raise UsageReportError("legacy receipt must be a mapping")
    rows: list[dict[str, Any]] = []
    for ent in receipt.get("entries") or []:
        if not isinstance(ent, Mapping):
            continue
        row = _attempt_row(dict(ent))
        if not ent.get("usage_status") and not ent.get("money_evidence"):
            row["token_evidence"] = EV_LEGACY
            row["money_evidence"] = None
        rows.append(row)
    totals = receipt.get("totals") if isinstance(receipt.get("totals"), Mapping) else {}
    return {
        "schema_version": SCHEMA_VERSION,
        "contract": CONTRACT + "+legacy",
        "source": "legacy_receipt",
        "attempts": rows,
        "settled_micro_usd": int(totals.get("metered_api_micro_usd") or 0),
        "evidence_note": "legacy receipts deserialize conservatively; "
                         "missing evidence stays unknown",
    }


# --------------------------------------------------------------------------
# WP-9306 read-only spend evidence for the economy routing context
# --------------------------------------------------------------------------

def economy_spend_evidence(ledger: Any, *, controller: Any | None = None,
                           project_id: str = "",
                           state: Mapping[str, Any] | None = None) -> dict:
    """Read-only spend evidence for ``model_policy.economy_context_from_cfg``.

    Wraps :func:`compute_headroom` (exact Decimal/micro-USD, protected funds
    reported separately) and marks the result strictly read-only: projected
    or display-rounded values are EVIDENCE for economy comparisons and never
    trigger cutovers or substitute for an authoritative reservation. Money
    limits are still enforced through :meth:`BillingLedger.reserve`.
    """
    headroom = compute_headroom(ledger, controller=controller,
                                project_id=project_id, state=state)
    return {
        "status": headroom.get("status"),
        "amount_usd": headroom.get("amount_usd"),
        "amount_micro_usd": headroom.get("amount_micro_usd"),
        "enforcement": headroom.get("enforcement"),
        "guarantee": bool(headroom.get("guarantee")),
        "warnings": list(headroom.get("warnings") or ()),
        "read_only": True,
        "settlement_authoritative": False,
    }


__all__ = [
    "CONTRACT",
    "SCHEMA_VERSION",
    "UsageAuthorizationError",
    "UsageQuery",
    "UsageReportError",
    "aggregate_usage",
    "compare_statement",
    "compute_headroom",
    "economy_spend_evidence",
    "export_usage_csv",
    "export_usage_json",
    "legacy_receipt_view",
    "project_usage",
    "resolve_project_ledger",
    "rule_counters",
    "scrub_usage_report",
    "scrub_usage_text",
]
