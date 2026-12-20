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


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, list):
        return [_scrub_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _scrub_value(v) for k, v in value.items()}
    return value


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
            "prompt": int(ent.get("prompt_tokens") or 0),
            "completion": int(ent.get("completion_tokens") or 0),
            "fresh_input": int(ent.get("fresh_input_tokens") or 0),
            "cached": int(ent.get("cached_tokens") or 0),
            "cache_write": int(ent.get("cache_write_tokens") or 0),
            "reasoning": int(ent.get("reasoning_tokens") or 0),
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


def _is_dispatched(ent: Mapping[str, Any]) -> bool:
    if str(ent.get("status") or "") == "refused":
        return False
    if str(ent.get("status") or "") in _DISPATCH_STATUSES:
        return True
    return bool(ent.get("dispatched")) or int(ent.get("wire_posts") or 0) > 0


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
    """Discover grandchildren from durable lineage; detect cycles/orphans."""
    by_child = {str(r.get("child_id") or ""): r for r in rows if r.get("child_id")}
    descendants: set[str] = set()
    frontier = [str(r.get("child_id") or "") for r in rows
                if str(r.get("child_id") or "") == root_id]
    cycles: list[list[str]] = []
    orphans: list[str] = []
    guard = 0
    while frontier and guard < 10_000:
        guard += 1
        node = frontier.pop()
        if not node or node in descendants:
            continue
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
            if child not in descendants:
                frontier.append(child)
    # Orphan/unavailable evidence: rows referencing parents outside scope.
    known_nodes = descendants | {root_id} | set(by_child.keys())
    for row in rows:
        parent = str(row.get("parent_task_id") or "")
        if parent and parent not in known_nodes and parent != root_id:
            orphans.append(str(row.get("entry_id") or row.get("attempt_id") or ""))
    # Simple cycle detection over parent pointers.
    for row in rows:
        seen: list[str] = []
        cursor = str(row.get("parent_task_id") or "")
        hops = 0
        while cursor and hops < 100:
            if cursor in seen:
                cycles.append(seen + [cursor])
                break
            seen.append(cursor)
            nxt = by_child.get(cursor)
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
        "cycles": cycles,
        "orphans": sorted(set(orphans)),
        "unavailable_evidence": sorted(
            str(r.get("entry_id") or "") for r in rows
            if r.get("token_evidence") == EV_UNKNOWN
        ),
    }


# ----------------------------------------------------------------- headroom


def compute_headroom(
    ledger: BillingLedger,
    *,
    controller: Any | None = None,
) -> dict[str, Any]:
    """Remaining permitted spend across applicable constraints.

    Each unresolved exposure (active reservations, retained ambiguous and
    unknown liability) is subtracted exactly once via the ledger's committed
    totals. Protected category funds are reported separately and never
    advertised as generally spendable. Spendable funds are never advertised
    when safety cannot be established (poisoned/unavailable/unbounded).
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
    try:
        snap = ledger.snapshot()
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
    if snap.get("poisoned"):
        return {
            "status": HEADROOM_POISONED,
            "amount_usd": None,
            "amount_micro_usd": None,
            "enforcement": "strict",
            "guarantee": False,
            "reason": str(snap.get("poison_reason") or "poisoned ledger"),
            "warnings": warnings,
        }
    strict = bool(snap.get("strict"))
    cap = float(snap.get("max_cost_usd") or 0.0)
    daily_limit = float(snap.get("daily_limit_usd") or 0.0)
    project_limits = dict(snap.get("project_limits_usd") or {})
    committed_d = _dec(snap.get("committed_usd"))
    daily_committed_d = _dec(snap.get("daily_committed_usd"))
    constraints: list[dict[str, Any]] = []
    if cap > 0:
        constraints.append({
            "name": "task_cap",
            "limit_usd": cap,
            "committed_usd": float(committed_d),
            "remaining_usd": float(max(Decimal("0"), _dec(cap) - committed_d)),
        })
    if daily_limit > 0:
        constraints.append({
            "name": "daily_cap",
            "limit_usd": daily_limit,
            "committed_usd": float(daily_committed_d),
            "remaining_usd": float(max(
                Decimal("0"), _dec(daily_limit) - daily_committed_d)),
        })
    for pid, lim in sorted(project_limits.items()):
        lim_d = _dec(lim)
        if lim_d <= 0:
            continue
        pt = ledger.snapshot(project_id=str(pid))
        constraints.append({
            "name": f"project_cap:{pid}",
            "limit_usd": float(lim_d),
            "committed_usd": float(_dec(pt.get("committed_usd"))),
            "remaining_usd": float(max(Decimal("0"), lim_d - _dec(pt.get("committed_usd")))),
        })
    protected: dict[str, Any] = {}
    if controller is not None:
        try:
            from . import budget_completion as bc
            protected = {
                "categories": {
                    cat: {
                        "remaining_usd": float(controller.remaining_usd(cat)),
                        "protected": cat in getattr(bc, "PROTECTED_CATEGORIES", ()),
                    }
                    for cat in getattr(bc, "CATEGORIES", ())
                },
                "note": "protected funds are reserved for verification/"
                        "recovery/implementation categories and are not "
                        "generally spendable headroom",
            }
        except Exception:  # noqa: BLE001 - controller optional/best-effort
            protected = {}
    if not constraints and not protected:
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
    remaining_d = min(
        (_dec(c["remaining_usd"]) for c in constraints), default=Decimal("0"))
    amount_micro = billing.usd_to_micro(
        billing._round_nano_usd(remaining_d), rounding="floor") or 0
    status = HEADROOM_BOUNDED
    if snap.get("missing_receipts"):
        warnings.append(
            "missing receipts: headroom is net of retained maximum liability "
            "but final amounts may still rise")
    return {
        "status": status,
        "amount_usd": float(billing._round_nano_usd(remaining_d)),
        "amount_micro_usd": int(amount_micro),
        "enforcement": "strict" if strict else "advisory",
        "guarantee": strict,
        "reason": "",
        "constraints": constraints,
        "protected_allocations": protected,
        "warnings": warnings,
    }


# ------------------------------------------------------------- projections


def _scope_rows(
    entries: Sequence[Any],
    query: UsageQuery,
    state: Mapping[str, Any],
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
        pid = str(ent.get("project_id") or "")
        rid = str(ent.get("root_task_id") or "")
        cid = str(ent.get("child_id") or "")
        sid = str(ent.get("session_id") or "")
        camp = str(ent.get("campaign_id") or "")
        scope = query.scope
        if query.project_id and pid and pid != query.project_id:
            continue
        if scope == "session" and query.session_id:
            if sid != query.session_id and cid != query.session_id and rid != query.session_id:
                continue
        elif scope == "tree" and root:
            if rid != root and cid != root and str(ent.get("parent_task_id") or "") != root:
                continue
        elif scope == "campaign" and query.campaign_id:
            if camp != query.campaign_id:
                continue
        if query.day:
            day = _day_in_tz(_effective_ts(ent), query.timezone)
            if day != query.day:
                continue
        row = _attempt_row(ent)
        row["_coverage"] = _coverage_class(row)
        rows.append(row)
    return rows


def project_usage(
    ledger: BillingLedger,
    query: UsageQuery | None = None,
    *,
    controller: Any | None = None,
) -> dict[str, Any]:
    """Build the versioned read-only UsageReport from one locked snapshot.

    Refreshes never mutate accounting state and never issue inference
    requests; the report is computed purely from persisted ledger state.
    """
    query = query or UsageQuery()
    _tz(query.timezone)  # validate IANA zone early
    now = time.time()
    with ledger._locked_state(mutate=False) as state:  # read-only snapshot
        revision = int(state.get("revision") or 0)
        entries = [dict(e) for e in (state.get("entries") or []) if isinstance(e, dict)]
        adjustments = [dict(a) for a in (state.get("adjustments") or []) if isinstance(a, dict)]
        last_quote = state.get("last_quote_summary") if isinstance(
            state.get("last_quote_summary"), dict) else None
        snapshot_state = dict(state)
    if query.as_of is not None:
        as_of = float(query.as_of)
        entries = [e for e in entries
                   if (_effective_ts(e) or 0.0) <= as_of]
    else:
        as_of = now
    freshness = "fresh"
    if query.as_of is not None and float(query.as_of) < float(state.get("updated_at") or 0):
        freshness = "stale_as_of"
    rows = _scope_rows(entries, query, snapshot_state)
    coverage = {
        "dispatched_attempts": sum(1 for r in rows if r["dispatched"]),
        "complete": sum(1 for r in rows if r["_coverage"] == "complete"),
        "partial": sum(1 for r in rows if r["_coverage"] == "partial"),
        "missing": sum(1 for r in rows if r["_coverage"] == "missing"),
        "pre_dispatch_refusals_excluded": sum(
            1 for e in entries if str(e.get("status") or "") == "refused"),
    }
    # Summary from the ledger's own totals (single source of truth).
    totals = BillingLedger._compute_totals(snapshot_state)
    summary_state = dict(snapshot_state)
    summary = _summary_block(
        ledger, summary_state, rows, totals, query, now, controller)
    detail = _detail_block(rows, adjustments, query, snapshot_state)
    counters = _rule_counters_block(revision, last_quote, rows, totals, summary_state)
    headroom = compute_headroom(ledger, controller=controller)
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
        "warnings": list(headroom.get("warnings") or []),
    }
    return report


def _summary_block(
    ledger: BillingLedger,
    state: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    totals: Mapping[str, Any],
    query: UsageQuery,
    now: float,
    controller: Any | None,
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
    protected: dict[str, Any] = {}
    if controller is not None:
        try:
            from . import budget_completion as bc
            protected = {
                cat: float(controller.remaining_usd(cat))
                for cat in getattr(bc, "CATEGORIES", ())
            }
        except Exception:  # noqa: BLE001 - best effort
            protected = {}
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
        "protected_allocations": protected,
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
) -> dict[str, Any]:
    blocking: list[str] = []
    if state.get("poisoned"):
        blocking.append("ledger_poisoned")
    if int(totals.get("missing_receipts") or 0) > 0:
        blocking.append("missing_receipts")
    if any(r.get("token_evidence") == EV_UNKNOWN for r in rows):
        blocking.append("unknown_token_evidence")
    if any(r.get("token_evidence") == EV_ESTIMATED for r in rows):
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
                "evidence": EV_EXACT if not blocking else EV_ESTIMATED,
                "applicability": "spend-boundary rule evaluation",
                "blocking_reasons": list(blocking),
            },
        },
        "display_note": "rule eligibility must use these exact integer/micro "
                        "values, never rounded or formatted display values",
    }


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
            vector[str(led.ledger_path)] = rid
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
        "summary": (primary or {}).get("summary"),
        "detail": {
            "attempts": merged_rows,
            "adjustments": merged_adjustments,
            "rollups": {},
            "note": "rollups computed per ledger; cross-ledger totals sum "
                    "unique attempt rows only",
        },
        "rule_counters": (primary or {}).get("rule_counters"),
        "headroom": (primary or {}).get("headroom"),
        "statement_comparison": None,
        "warnings": [] if consistent else [
            "multi-ledger revision vector unstable; report is stale/incomplete"],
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
    """Formula-injection protection that preserves exact numeric strings."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float, Decimal)):
        return value
    text = str(value)
    if not text:
        return ""
    stripped = text.lstrip(" \t")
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
        if target is None:
            # Exact-amount fallback: unique exact match only.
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
    clean = _SAFE_ID_RE.sub("_", str(value or "")).strip("_")
    if not clean or clean in (".", ".."):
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


__all__ = [
    "CONTRACT",
    "SCHEMA_VERSION",
    "UsageAuthorizationError",
    "UsageQuery",
    "UsageReportError",
    "aggregate_usage",
    "compare_statement",
    "compute_headroom",
    "export_usage_csv",
    "export_usage_json",
    "legacy_receipt_view",
    "project_usage",
    "resolve_project_ledger",
    "rule_counters",
]