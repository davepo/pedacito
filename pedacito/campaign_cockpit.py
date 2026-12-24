"""Operator actions and live snapshots for the campaign cockpit (WP-8404).

The GUI routes (``gui/routes/campaign.py``) and the TUI ``/campaign`` command
both call these functions, so every surface reads and writes the same durable
journal under ``<root>/.pedacito/campaigns``. Each action loads the journal,
applies one change and saves it atomically. Nothing here calls a model: resume
prepares the journal and the next ``pdc campaign run`` continues the work.

Limits worth knowing: a pause or takeover is durable journal state. A run that
is already executing in another process is not interrupted, and it overwrites
the status on its next save. Steer notes are stored on the work package's
micro-facts, which the runner passes to dependent packages.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Mapping, Iterable

from . import checkpoints as checkpoints_mod
from .campaign_journal import (CampaignJournal, CampaignJournalError,
                               _now_iso, demote_running_wps, list_campaigns,
                               load_campaign_journal, prepare_resume)

NOTE_MAX = 2000
REASON_MAX = 500
PROFILE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
GATE_DECISIONS = ("approve", "reject")
_FINISHED = ("completed",)


class CockpitError(Exception):
    """A refused or failed operator action, carrying an HTTP-style status."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = int(status)
        self.detail = detail


def _text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _load(root: Path | str, campaign_id: Any) -> CampaignJournal:
    cid = str(campaign_id or "").strip()
    if not cid:
        raise CockpitError(400, "A campaign id is required.")
    try:
        return load_campaign_journal(root, cid)
    except CampaignJournalError as exc:
        text = str(exc)
        status = 404 if text.startswith("no campaign journal") else 400
        raise CockpitError(status, text) from exc


def _save(journal: CampaignJournal) -> None:
    try:
        journal.save()
    except (CampaignJournalError, OSError) as exc:
        raise CockpitError(500, f"could not save the journal: {exc}") from exc


def _find_wp(journal: CampaignJournal, wp_id: Any) -> Any:
    if journal.plan is None:
        raise CockpitError(409, f"{journal.campaign_id} has no plan.")
    wid = str(wp_id or "").strip()
    for wp in journal.plan.work_packages:
        if str(wp.wp_id) == wid:
            return wp
    raise CockpitError(404, f"No work package {wid!r} in {journal.campaign_id}.")


def _has_pending_work(journal: CampaignJournal) -> bool:
    """True when a campaign marked completed still has a restored pending WP."""
    if journal.plan is None:
        return False
    return any(str(getattr(wp, "status", "") or "") == "pending"
               for wp in journal.plan.work_packages)


def _refuse_finished(journal: CampaignJournal, verb: str, *,
                     allow_restored: bool = False) -> None:
    if journal.status in _FINISHED:
        if allow_restored and _has_pending_work(journal):
            return
        raise CockpitError(409, f"{journal.campaign_id} is already completed; "
                                f"it cannot be {verb}.")


def _order(journal: CampaignJournal) -> list[str]:
    plan = journal.plan
    if plan is None:
        return []
    from .campaign import CampaignDAGError, topological_order
    try:
        return topological_order(plan.work_packages)
    except CampaignDAGError:
        return [str(wp.wp_id) for wp in plan.work_packages]


def _budget(journal: CampaignJournal) -> dict[str, Any]:
    led = journal.ledger
    # F-07: a live snapshot during an in-flight WP must count the wall-clock
    # since the campaign started, not just the persisted (pre-completion)
    # elapsed_seconds, or the cockpit would show a stale 0.0s.
    elapsed = journal.live_elapsed_seconds()
    cost_pct = (round(led.cost_usd / led.max_cost * 100, 1)
                if led.max_cost else None)
    time_cap = (led.max_minutes * 60) if led.max_minutes else None
    time_pct = (round(elapsed / time_cap * 100, 1)
                if time_cap else None)
    exceeded = bool(
        (led.max_cost is not None and led.cost_usd >= led.max_cost)
        or (time_cap is not None and elapsed >= time_cap))
    out = {
        "tokens_in": int(led.tokens_in),
        "tokens_out": int(led.tokens_out),
        "cached_tokens": int(led.cached_tokens),
        "cost_usd": round(float(led.cost_usd), 6),
        "max_cost": led.max_cost,
        "cost_pct": cost_pct,
        "elapsed_seconds": round(float(elapsed), 1),
        "max_minutes": led.max_minutes,
        "elapsed_pct": time_pct,
        "exceeded": exceeded,
    }
    try:
        out["usage"] = campaign_usage_summary(
            journal.project_root, journal.campaign_id, journal=journal)
    except Exception:  # noqa: BLE001 - reporting never breaks budget view
        pass
    return out


def _campaign_ledger_path_report(root: Path | str, campaign_id: str):
    """Find the authorized durable billing ledger for a campaign, if any."""
    from . import usage_reporting as ur
    root_path = Path(root).expanduser().resolve()
    from . import session_ctx as _sctx
    try:
        return _sctx.resolve_read_only_ledger(
            root_path, root_task_id=campaign_id)
    except ur.UsageAuthorizationError:
        pass
    try:
        real_dir = _sctx.authorized_billing_dir(root_path)
    except ur.UsageAuthorizationError:
        return None
    for path in sorted(real_dir.glob("*.json")):
        try:
            real = path.resolve()
        except OSError:
            continue
        if not real.is_relative_to(real_dir) or not real.is_file():
            continue
        try:
            data = json.loads(real.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        entries = data.get("entries") or []
        if (str(data.get("campaign_id") or "") == campaign_id
                or any(isinstance(e, dict)
                       and str(e.get("campaign_id") or "") == campaign_id
                       for e in entries)):
            return _sctx.read_only_ledger(real)
    return None


def campaign_usage_report(root: Path | str, campaign_id: Any, *,
                          journal: CampaignJournal | None = None,
                          timezone: str = "UTC", day: str | None = None,
                          scope: str = "tree") -> dict[str, Any]:
    """Shared-evidence usage report for one campaign.

    When the durable campaign ledger exists it is projected through the frozen
    ``usage_reporting`` contract (unique attempt rows, lineage coverage,
    corrections, exact money evidence). Older/cost-only journals without a
    durable ledger return a clearly marked legacy-incomplete fallback instead
    of fabricating confirmed zero-cost evidence.
    """
    from . import usage_reporting as ur
    from .campaign_journal import load_campaign_journal
    if journal is None:
        try:
            journal = load_campaign_journal(root, campaign_id)
        except Exception:
            journal = None
    cid = str(getattr(journal, "campaign_id", "") or campaign_id or "")
    root_path = Path(root).expanduser().resolve()
    ledger = _campaign_ledger_path_report(root_path, cid)
    if ledger is not None:
        # WP-9619 F09: keep campaign/tree scope intact so backend filters by
        # campaign_id or transitive durable lineage; never rewrite to an
        # unscoped session query that would include sibling campaigns.
        query = ur.UsageQuery(
            campaign_id=cid,
            root_task_id=cid,
            scope=str(scope or "tree"),
            timezone=str(timezone or "UTC"),
            day=day,
        )
        try:
            report = ur.project_usage(ledger, query)
            wp_records = dict(getattr(journal, "wp_records", {}) or {}) if journal else {}
            done_wps = sum(
                1 for rec in wp_records.values()
                if str((rec or {}).get("status") or "") not in ("pending", ""))
            legacy_cost = float(getattr(journal.ledger, "cost_usd", 0.0) or 0.0) \
                if journal is not None else 0.0
            attempts = (report.get("detail") or {}).get("attempts") or []
            if not attempts and (done_wps > 0 or legacy_cost > 0.0):
                fallback_error = ("durable campaign ledger has no captured "
                                  "attempt rows for recorded work-package spend")
            else:
                report["evidence_source"] = "durable-ledger"
                cov = report.get("coverage") or {}
                report["complete"] = not bool(
                    cov.get("missing") or cov.get("partial"))
                if done_wps:
                    report["journal_dispatched_wps"] = done_wps
                if legacy_cost > 0.0 and not attempts:
                    report["complete"] = False
                from . import session_ctx as _sctx
                return _sctx.scrub_usage_payload(report)
        except Exception as exc:  # noqa: BLE001 - fall back conservatively
            fallback_error = f"{type(exc).__name__}: {exc}"
    else:
        fallback_error = ""
    # Legacy journal fallback: explicitly incomplete, never confirmed.
    led = journal.ledger if journal is not None else None
    tokens_in = int(getattr(led, "tokens_in", 0) or 0)
    tokens_out = int(getattr(led, "tokens_out", 0) or 0)
    cached = int(getattr(led, "cached_tokens", 0) or 0)
    cost_usd = float(getattr(led, "cost_usd", 0.0) or 0.0)
    micro = int(round(cost_usd * 1_000_000)) if cost_usd else 0
    wp_records = dict(getattr(journal, "wp_records", {}) or {}) if journal else {}
    dispatched = sum(
        1 for rec in wp_records.values()
        if str((rec or {}).get("status") or "") not in ("pending", ""))
    missing = dispatched
    return {
        "schema_version": ur.SCHEMA_VERSION,
        "contract": ur.CONTRACT,
        "generated_at": time.time(),
        "evidence_source": "legacy_journal_incomplete",
        "complete": False,
        "identity": {
            "ledger_revision": None,
            "as_of": time.time(),
            "last_sync": time.time(),
            "freshness": "legacy_incomplete",
            "query": {"campaign_id": cid, "root_task_id": cid,
                      "scope": scope, "timezone": timezone, "day": day},
            "timezone_reporting": timezone,
            "enforcement_timezone": "UTC",
        },
        "coverage": {
            "dispatched_attempts": dispatched,
            "complete": 0,
            "partial": 0,
            "missing": missing,
            "unattributed": 0,
            "pre_dispatch_refusals_excluded": 0,
        },
        "summary": {
            "context": {"occupancy_tokens": None,
                        "occupancy_evidence": "unknown",
                        "source": "unavailable", "capacity_tokens": None},
            "cumulative": {
                "prompt_tokens": tokens_in,
                "completion_tokens": tokens_out,
                "total_tokens": tokens_in + tokens_out,
                "cached_tokens": cached,
                "cache_write_tokens": 0,
                "evidence": "legacy_unverified",
            },
            "known_cost": {
                "amount_usd": cost_usd,
                "amount_micro_usd": micro if cost_usd else None,
                "currency": "USD",
                "source": "legacy_journal_unverified",
                "settled_attempts": 0,
            },
            "pending_maximum_liability": {
                "amount_usd": None,
                "amount_micro_usd": None,
                "note": "legacy journal has no per-attempt receipt rows",
            },
            "missing_receipts": missing,
            "protected_allocations": {},
            "flat_rate_quota": {"calls": 0, "tokens": 0},
            "local_usage": {"calls": 0, "seconds": None},
            "provisional": {"partial_usage_attempts": 0},
            "last_update": time.time(),
            "as_of": time.time(),
        },
        "detail": {
            "attempts": [],
            "adjustments": [],
            "rollups": {},
            "own": {"attempts": 0, "settled_micro_usd": 0},
            "inclusive": {"attempts": 0, "settled_micro_usd": 0},
            "unattributed": [],
            "lineage": {
                "root_task_id": cid,
                "descendant_children": sorted(wp_records),
                "grandchildren": [], "cycles": [], "orphans": [],
                "unavailable_evidence": sorted(wp_records),
            },
            "legacy_wp_count": len(wp_records),
        },
        "rule_counters": {
            "schema": "wp9619.rule-counters.v1",
            "revision": None,
            "counters": {
                "assembled_next_request_input_tokens": {
                    "value": None, "unit": "tokens",
                    "evidence": "legacy_unverified",
                    "applicability": "wp-9621 context cutover routing",
                    "blocking_reasons": ["legacy_incomplete"],
                },
                "cumulative_session_tokens": {
                    "value": tokens_in + tokens_out, "unit": "tokens",
                    "evidence": "legacy_unverified",
                    "applicability": "reporting and budget visibility",
                    "blocking_reasons": ["legacy_incomplete"],
                },
                "cumulative_settled_spend": {
                    "value_micro_usd": None, "value_usd": None,
                    "unit": "micro_usd", "evidence": "legacy_unverified",
                    "applicability": "spend-boundary rule evaluation",
                    "blocking_reasons": ["legacy_incomplete"],
                },
            },
            "display_note": "legacy fallback is incomplete; never use for "
                            "rule eligibility or confirmed-zero claims",
        },
        "headroom": {
            "status": "unavailable",
            "amount_usd": None,
            "amount_micro_usd": None,
            "guarantee": False,
            "reason": fallback_error or "no durable campaign ledger",
            "warnings": [],
        },
        "statement_comparison": None,
        "warnings": [
            "legacy campaign journal ledger is incomplete; no durable "
            "per-attempt rows are available"
            + (f" ({fallback_error})" if fallback_error else "")
        ],
    }


def campaign_usage_summary(root: Path | str, campaign_id: Any, *,
                           journal: CampaignJournal | None = None) -> dict[str, Any]:
    """Compact shared-evidence block for status/handoff/cockpit surfaces."""
    report = campaign_usage_report(root, campaign_id, journal=journal)
    detail = report.get("detail") or {}
    summary = report.get("summary") or {}
    adjustments = list(detail.get("adjustments") or [])
    coverage = dict(report.get("coverage") or {})
    return {
        "contract": report.get("contract"),
        "schema_version": report.get("schema_version"),
        "evidence_source": report.get("evidence_source"),
        "complete": bool(report.get("complete")),
        "legacy_incomplete": report.get("evidence_source") != "durable-ledger",
        "ledger_revision": (report.get("identity") or {}).get("ledger_revision"),
        "freshness": (report.get("identity") or {}).get("freshness"),
        "coverage": coverage,
        "own": dict(detail.get("own") or {}),
        "inclusive": dict(detail.get("inclusive") or {}),
        "unattributed": list(detail.get("unattributed") or []),
        "corrections": len(adjustments),
        "unique_attempt_rows": len(detail.get("attempts") or []),
        "money_evidence": {
            "known_cost": summary.get("known_cost"),
            "pending_maximum_liability": summary.get(
                "pending_maximum_liability"),
            "missing_receipts": summary.get("missing_receipts"),
            "flat_rate_quota": summary.get("flat_rate_quota"),
            "local_usage": summary.get("local_usage"),
        },
        "rule_counters": report.get("rule_counters"),
        "headroom": report.get("headroom"),
        "warnings": list(report.get("warnings") or []),
    }


def _lease_snapshot(manager: Any = None) -> dict[str, Any]:
    from . import leases
    mgr = manager if manager is not None else leases.default_lease_manager()
    return mgr.snapshot()


def _wp_leases(snapshot: dict[str, Any], session_id: str | None) -> list[dict]:
    if not session_id:
        return []
    return [dict(lease) for lease in snapshot.get("active_leases", [])
            if lease.get("session_id") == session_id]


# --------------------------------------------------------------------------- #
# WP-9627 completion verdict bridge
# --------------------------------------------------------------------------- #

def verdict_store_path(root: Path | str, campaign_id: Any) -> Path:
    """Durable store location for one campaign's completion verdicts."""
    from .campaign_journal import _campaigns_dir, _safe_campaign_id
    return (_campaigns_dir(root) / _safe_campaign_id(campaign_id)
            / "completion-verdict.json")


def verdict_store(root: Path | str, campaign_id: Any):
    from .completion_verdict import CompletionVerdictStore
    return CompletionVerdictStore(verdict_store_path(root, campaign_id),
                                  root=root)


def wp_verdict_row(store: Any, wp_id: str, status: str, *,
                   approved_command: str | None = None) -> dict[str, Any]:
    """One canonical six-state verdict row for a work package.

    Independent verdict-store evidence wins when the task is registered;
    otherwise the durable journal status is mapped through the
    backward-compatible legacy mapping. Legacy status alone never authorizes
    ``Verified`` or exit 0 -- only the authoritative verdict store can.
    Store corruption/unsafe paths fail closed as ``Failed`` (exit 1).
    """
    from .completion_verdict import (FAILED, IMPLEMENTED, VERIFIED,
                                     CompletionVerdictError, client_view,
                                     exit_code_for, map_legacy_status)
    if store is not None:
        try:
            if wp_id in store.list_tasks():
                evaluated = store.evaluate(wp_id)
                if approved_command is not None:
                    from .completion_verdict import validate_campaign_check
                    # Compare the same snapshot being presented. Independently
                    # registered manual checks can specify a narrower scope.
                    generated = any(r["source"] == "campaign-runner"
                                    for r in evaluated["command_results"])
                    if approved_command or generated or status == "failed":
                        validate_campaign_check(
                            evaluated, approved_command, runner=generated or status == "failed")
                view = client_view(evaluated, "campaign")
                return {
                    "wp_id": wp_id,
                    "state": view["state"],
                    "exit_code": view["exit_code"],
                    "verified": view["verified"],
                    "revision": view["revision"],
                    "evidence": "verdict-store",
                    "authoritative": True,
                    "legacy": False,
                    "reasons": list(view["reasons"]),
                    "underlying_failures": list(
                        view.get("underlying_failures", [])),
                    "stop_reasons": list(view.get("stop_reasons", [])),
                    "summary": view["summary"],
                }
        except (CompletionVerdictError, AttributeError, TypeError,
                ValueError, KeyError) as exc:
            detail = f"completion verdict store error: {type(exc).__name__}: {exc}"
            return {
                "wp_id": wp_id,
                "state": FAILED,
                "exit_code": exit_code_for(FAILED),
                "verified": False,
                "revision": "",
                "evidence": "verdict-store-error",
                "authoritative": False,
                "legacy": False,
                "reasons": [detail],
                "underlying_failures": [{
                    "kind": "verdict_store",
                    "reason": detail,
                    "mandatory": True,
                }],
                "stop_reasons": [{
                    "code": "verdict_store_corrupt",
                    "detail": detail,
                }],
                "summary": f"{FAILED} (verdict store unavailable)",
                "store_error": detail,
            }
    try:
        state = map_legacy_status(status)
    except ValueError:
        state = IMPLEMENTED
    reasons = [f"legacy journal status {status!r}; no independent "
               "verification evidence"]
    if state == VERIFIED:
        # Backward-compatible library mapping still returns VERIFIED, but the
        # campaign bridge must never promote journal status alone to Verified.
        state = IMPLEMENTED
        reasons.append("legacy 'verified' status cannot authorize Verified "
                       "without authoritative verdict-store evidence")
    return {
        "wp_id": wp_id,
        "state": state,
        "exit_code": exit_code_for(state),
        "verified": False,
        "revision": "",
        "evidence": "legacy-status",
        "authoritative": False,
        "legacy": True,
        "reasons": reasons,
        "underlying_failures": [],
        "stop_reasons": [],
        "summary": f"{state} (legacy status {status})",
    }


def _budget_status(journal: CampaignJournal) -> tuple[bool, str]:
    """Non-mutating budget-exceeded check (mirrors check_budget conditions)."""
    led = journal.ledger
    reasons: list[str] = []
    if led.max_cost is not None and led.cost_usd >= led.max_cost:
        reasons.append(
            f"cost ${float(led.cost_usd):.4f} >= max_cost "
            f"${float(led.max_cost):.4f}")
    elapsed = float(journal.live_elapsed_seconds() or 0.0)
    if led.max_minutes is not None and elapsed >= led.max_minutes * 60:
        reasons.append(
            f"elapsed {elapsed:.1f}s >= max_minutes {led.max_minutes:.1f}m")
    return bool(reasons), "; ".join(reasons)


def campaign_verdict_payload(root: Path | str, campaign_id: Any,
                             journal: CampaignJournal | None = None) -> dict[str, Any]:
    """The campaign-wide verdict: one consistent state across every client.

    Aggregation preserves the Failed > Blocked > Budget precedence; only a
    campaign whose work packages are all authoritatively ``Verified`` from the
    verdict store (and at least one exists) reports exit code 0. Journal budget
    exhaustion is reported as ``Budget exhausted``. A corrupt/symlinked store
    fails closed as ``Failed`` (exit 1) rather than crashing the surface.
    """
    from .completion_verdict import (BLOCKED, BUDGET_EXHAUSTED, FAILED,
                                     IMPLEMENTED, PARTIALLY_VERIFIED, VERIFIED,
                                     CompletionVerdictError, exit_code_for)
    if journal is None:
        journal = _load(root, campaign_id)
    ordered = _order(journal)
    wids = list(ordered) + [wid for wid in sorted(journal.wp_records)
                            if wid not in ordered]
    campaign_wp_ids = set(wids)
    store = None
    store_error = ""
    evidence_tasks: list[str] = []
    try:
        store = verdict_store(root, campaign_id)
        evidence_tasks = sorted(
            tid for tid in store.list_tasks() if tid in campaign_wp_ids)
    except (CompletionVerdictError, AttributeError, TypeError,
            ValueError, KeyError) as exc:
        store_error = f"{type(exc).__name__}: {exc}"
        store = None
        evidence_tasks = []
    rows: list[dict[str, Any]] = []
    if store_error:
        for wid in wids:
            rows.append({
                "wp_id": wid,
                "state": FAILED,
                "exit_code": exit_code_for(FAILED),
                "verified": False,
                "revision": "",
                "evidence": "verdict-store-error",
                "authoritative": False,
                "legacy": False,
                "reasons": [f"completion verdict store error: {store_error}"],
                "underlying_failures": [{
                    "kind": "verdict_store",
                    "reason": store_error,
                    "mandatory": True,
                }],
                "stop_reasons": [{
                    "code": "verdict_store_corrupt",
                    "detail": store_error,
                }],
                "summary": f"{FAILED} (verdict store unavailable)",
                "store_error": store_error,
            })
    else:
        approved = journal.plan.acceptance_commands() if journal.plan is not None else {}
        for wid in wids:
            rec = journal.wp_records.get(wid) or {}
            rows.append(wp_verdict_row(
                store, wid, str(rec.get("status") or "pending"),
                approved_command=approved.get(wid)))
    store_error_detail = store_error or next(
        (str(row.get("store_error") or "") for row in rows
         if row.get("store_error")), "")
    states = {row["state"] for row in rows}
    budget_exceeded, budget_detail = _budget_status(journal)
    if store_error_detail:
        overall = FAILED
        reason = f"completion verdict store unavailable: {store_error_detail}"
    elif not rows:
        overall = IMPLEMENTED
        reason = "no work packages registered"
    elif FAILED in states:
        overall, reason = FAILED, "a work package failed verification"
    elif BLOCKED in states:
        overall, reason = BLOCKED, "a work package is blocked"
    elif budget_exceeded:
        overall = BUDGET_EXHAUSTED
        reason = f"budget exhausted: {budget_detail}"
    elif BUDGET_EXHAUSTED in states:
        overall = BUDGET_EXHAUSTED
        reason = "a work package exhausted its budget"
    elif (states == {VERIFIED} and all(
            row.get("verified") is True
            and row.get("evidence") == "verdict-store"
            for row in rows)):
        overall, reason = VERIFIED, "every work package independently verified"
    elif VERIFIED in states or PARTIALLY_VERIFIED in states:
        overall = PARTIALLY_VERIFIED
        reason = "verification incomplete on the current revision"
    else:
        overall, reason = IMPLEMENTED, "verification pending on the current revision"
    underlying_failures: list[dict[str, Any]] = []
    stop_reasons: list[dict[str, Any]] = []
    for row in rows:
        for item in row.get("underlying_failures") or []:
            underlying_failures.append({"wp_id": row["wp_id"], **item})
        for item in row.get("stop_reasons") or []:
            stop_reasons.append({"wp_id": row["wp_id"], **item})
    if budget_exceeded:
        entry = {"code": "budget_exhausted", "detail": budget_detail}
        if not any(str(s.get("code")) == "budget_exhausted"
                   for s in stop_reasons):
            stop_reasons.append(entry)
    if store_error_detail:
        authoritative = False
        legacy = False
        evidence_source = "verdict-store-error"
    elif rows and all(row.get("evidence") == "verdict-store" for row in rows):
        authoritative = True
        legacy = False
        evidence_source = "verdict-store"
    else:
        authoritative = False
        legacy = True
        evidence_source = "legacy-status"
    payload: dict[str, Any] = {
        "campaign_id": str(journal.campaign_id),
        "state": overall,
        "exit_code": exit_code_for(overall),
        "verified": overall == VERIFIED,
        "completed_success": overall == VERIFIED,
        "authoritative": authoritative,
        "legacy": legacy,
        "evidence": evidence_source,
        "reason": reason,
        "reasons": [reason],
        "evidence_tasks": evidence_tasks,
        "work_packages": rows,
        "underlying_failures": underlying_failures,
        "stop_reasons": stop_reasons,
    }
    if store_error_detail:
        payload["store_error"] = store_error_detail
    if budget_exceeded:
        payload["budget_exceeded"] = True
        payload["budget_reason"] = budget_detail
    # Reconcile a stale persisted ``completed`` journal status with the
    # canonical verdict so no surface can present completed alongside a
    # non-Verified state (e.g. after a post-run external file change).
    if journal is not None and str(getattr(journal, "status", "")) == "completed":
        if overall != VERIFIED:
            if overall == BUDGET_EXHAUSTED:
                journal.status = "paused"
            else:
                journal.status = "failed"
            try:
                journal.save()
            except Exception:  # noqa: BLE001 - reporting never crashes
                pass
    return payload


def canonical_campaign_status(journal: CampaignJournal,
                              verdict: dict[str, Any] | None = None
                              ) -> str:
    """Effective campaign status aligned with the canonical verdict.

    A stale persisted ``completed`` status must never be presented alongside
    an unverified/Implemented/Failed/Budget verdict.
    """
    from .completion_verdict import BUDGET_EXHAUSTED, VERIFIED
    raw = str(getattr(journal, "status", "") or "")
    if verdict is None:
        return raw
    state = str(verdict.get("state") or "")
    verified = state == VERIFIED and bool(verdict.get("verified"))
    if raw == "completed" and not verified:
        if state == BUDGET_EXHAUSTED:
            return "paused"
        return "failed"
    return raw


def align_run_with_verdict(summary: dict[str, Any],
                           journal: CampaignJournal,
                           verdict: dict[str, Any], *,
                           paused: bool = False) -> dict[str, Any]:
    """Align run summary ``ok``/status and journal status with the verdict.

    Only authoritative ``Verified`` is a successful completed campaign.
    Failed/Blocked/Budget/partial states never claim ``ok`` or ``completed``.
    """
    from .completion_verdict import (BLOCKED, BUDGET_EXHAUSTED, FAILED,
                                     SCHEMA, SCHEMA_VERSION, STATES, VERIFIED)
    state = str(verdict.get("state") or "")
    verified = state == VERIFIED and bool(verdict.get("verified"))
    summary["verdict"] = verdict
    # Keep the report contract but derive every aggregate and WP row from
    # this evaluation, including invalidations discovered during delivery.
    rows = {row["wp_id"]: row for row in verdict.get("work_packages", ())}
    summary["verdict_report"] = {
        **verdict, "kind": "campaign_report", "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION, "tasks": list(rows), "verdicts": rows,
        "state_counts": {s: sum(row["state"] == s for row in rows.values()) for s in STATES},
        "summary": f"{state} ({len(rows)} task(s))",
    }
    summary["verdict_state"] = state
    summary["verdict_exit_code"] = verdict.get("exit_code")
    summary["ok"] = verified
    if paused:
        summary["status"] = "paused"
        journal.status = "paused"
        return summary
    if verified:
        summary["status"] = "done"
        journal.status = "completed"
    elif state == BUDGET_EXHAUSTED:
        summary["status"] = "budget_exhausted"
        journal.status = "paused"
    elif state == BLOCKED:
        summary["status"] = "blocked"
        journal.status = "failed"
    elif state == FAILED:
        summary["status"] = "failed"
        journal.status = "failed"
    else:
        summary["status"] = "incomplete"
        journal.status = "failed"
    return summary


def _wp_row(journal: CampaignJournal, wp: Any, snapshot: dict[str, Any],
            scope: str) -> dict[str, Any]:
    rec = journal.wp_records.get(str(wp.wp_id)) or {}
    session_id = wp.session_branch_id or rec.get("session_branch_id")
    checkpoint_id = wp.checkpoint_id or rec.get("checkpoint_id")
    return {
        "wp_id": str(wp.wp_id),
        "title": wp.title,
        "status": wp.status,
        "target_files": list(wp.target_files or []),
        "dependencies": list(wp.dependencies),
        "mutex_groups": list(wp.mutex_groups),
        "profile_tier": wp.profile_tier,
        "checkpoint_id": checkpoint_id,
        "session_branch_id": session_id,
        "worktree_path": wp.worktree_path or rec.get("worktree_path"),
        "worktree_branch": wp.worktree_branch or rec.get("worktree_branch"),
        "repair_attempts": int(wp.repair_attempts or 0),
        "escalated": bool(wp.escalated),
        "error": wp.error or rec.get("error"),
        "started_at": rec.get("started_at"),
        "finished_at": rec.get("finished_at"),
        "steer_note": str((wp.micro_facts or {}).get("operator_steer") or ""),
        "gate_decision": rec.get("gate_decision") or None,
        "leases": _wp_leases(snapshot, session_id),
        "links": {
            "checkpoint_id": checkpoint_id,
            "session_branch_id": session_id,
            "trace": {"campaign_id": journal.campaign_id, "wp_id": str(wp.wp_id)},
            "review": str(wp.wp_id),
            "blackboard": scope,
        },
    }


def _matched_session_ids(rows: Iterable[dict]) -> set[str]:
    return {str(row["session_branch_id"]) for row in rows
            if row.get("session_branch_id")}


def list_payload(root: Path | str) -> dict[str, Any]:
    """Every campaign under ``root``, newest first, with its goal and counts."""
    rows: list[dict[str, Any]] = []
    for entry in list_campaigns(root):
        item = dict(entry)
        try:
            journal = load_campaign_journal(root, entry["campaign_id"])
        except CampaignJournalError:
            journal = None
        if journal is not None:
            item["goal"] = journal.plan.goal if journal.plan is not None else ""
            counts: dict[str, int] = {}
            for rec in journal.wp_records.values():
                status = str(rec.get("status") or "pending")
                counts[status] = counts.get(status, 0) + 1
            item["wp_counts"] = counts
            try:
                item["usage"] = campaign_usage_summary(
                    root, journal.campaign_id, journal=journal)
            except Exception:  # noqa: BLE001 - listing never crashes
                pass
            try:
                verdict = campaign_verdict_payload(
                    root, entry["campaign_id"], journal=journal)
                verdict_summary: dict[str, Any] = {
                    "state": verdict.get("state", ""),
                    "exit_code": verdict.get("exit_code"),
                    "verified": bool(verdict.get("verified")),
                    "authoritative": bool(verdict.get("authoritative")),
                    "legacy": bool(verdict.get("legacy")),
                    "evidence": str(verdict.get("evidence") or ""),
                }
                if verdict.get("store_error"):
                    verdict_summary["store_error"] = str(verdict["store_error"])
                item["verdict"] = verdict_summary
                item["status"] = canonical_campaign_status(journal, verdict)
            except Exception as exc:  # noqa: BLE001 - listing never crashes
                item["verdict"] = {
                    "state": "Failed",
                    "exit_code": 1,
                    "verified": False,
                    "authoritative": False,
                    "legacy": False,
                    "evidence": "verdict-store-error",
                    "store_error": f"{type(exc).__name__}: {exc}",
                }
        rows.append(item)
    rows.sort(key=lambda row: row.get("updated_at") or "", reverse=True)
    return {"ok": True, "campaigns": rows}


def latest_campaign_id(root: Path | str) -> str:
    rows = list_payload(root)["campaigns"]
    return str(rows[0]["campaign_id"]) if rows else ""


def detail_payload(root: Path | str, campaign_id: Any, *,
                   lease_manager: Any = None) -> dict[str, Any]:
    """The live snapshot of one campaign: WP DAG, leases, burn and links."""
    journal = _load(root, campaign_id)
    plan = journal.plan
    snapshot = _lease_snapshot(lease_manager)
    scope = str(Path(root).expanduser().resolve())
    by_id = {str(wp.wp_id): wp for wp in plan.work_packages} if plan else {}
    rows = [_wp_row(journal, by_id[wid], snapshot, scope)
            for wid in _order(journal) if wid in by_id]
    matched = _matched_session_ids(rows)
    unmatched = [dict(lease) for lease in snapshot.get("active_leases", [])
                 if lease.get("session_id") not in matched]
    verdict_payload = campaign_verdict_payload(root, campaign_id,
                                               journal=journal)
    return {
        "ok": True,
        "campaign": {
            "campaign_id": journal.campaign_id,
            "goal": plan.goal if plan else "",
            "status": canonical_campaign_status(journal, verdict_payload),
            "approved": bool(plan and plan.approved),
            "is_git": bool(plan and plan.is_git),
            "use_worktrees": bool(plan and plan.use_worktrees),
            "created_at": journal.created_at,
            "updated_at": journal.updated_at,
            "resume_reason": journal.ledger.resume_reason,
            "takeover_wp_id": journal.takeover_wp_id,
            "journal_path": str(journal.path),
            "usage": campaign_usage_summary(
                root, journal.campaign_id, journal=journal),
        },
        "budget": _budget(journal),
        "work_packages": rows,
        "verdict": verdict_payload,
        "mutex_locks": ({k: list(v) for k, v in plan.mutex_locks.items()}
                        if plan else {}),
        "leases": {
            "single_gpu_pool": bool(snapshot.get("single_gpu_pool", True)),
            "active": unmatched,
            "waiters": list(snapshot.get("waiters", [])),
            "pinned": list(snapshot.get("pinned", [])),
        },
        "panels": {
            "checkpoints": {"campaign_id": journal.campaign_id},
            "trace": {"campaign_id": journal.campaign_id},
            "review": {"campaign_id": journal.campaign_id},
            "blackboard": {"scope": scope,
                           "mutex_locks": ({k: list(v) for k, v in plan.mutex_locks.items()}
                                           if plan else {})},
            "session_tree": {"campaign_id": journal.campaign_id},
        },
    }


def plan_campaign_action(root: Path | str, goal: Any,
                         work_packages: Any = None, *,
                         max_cost: Any = None, max_minutes: Any = None,
                         use_worktrees: bool = True,
                         campaign_id: str = "",
                         spec: Any = None) -> dict[str, Any]:
    """Create an unapproved plan and persist it. A single package is used when
    no packages are given, mirroring ``pdc campaign plan``."""
    from .campaign import (CampaignError, load_or_build_index, parse_spec,
                           plan_campaign)
    spec_text = str(spec or "")
    has_spec = bool(spec_text.strip())
    if has_spec:
        spec_goal, spec_wps = parse_spec(spec_text)
    else:
        spec_goal, spec_wps = "", []
    text = _text(goal, 2000) or _text(spec_goal, 2000)
    if not text:
        raise CockpitError(400, "A campaign goal is required.")
    if work_packages in (None, "", []):
        wps: list[dict] = (spec_wps if spec_wps
                           else [{"wp_id": "WP-1", "title": text}])
    elif isinstance(work_packages, list) and all(
            isinstance(item, dict) for item in work_packages):
        wps = [dict(item) for item in work_packages]
    else:
        raise CockpitError(400, "work_packages must be a list of objects.")
    try:
        cost = None if max_cost in (None, "") else float(max_cost)
        minutes = None if max_minutes in (None, "") else float(max_minutes)
    except (TypeError, ValueError) as exc:
        raise CockpitError(400, "max_cost and max_minutes must be numbers.") from exc
    try:
        plan = plan_campaign(
            text, wps, project_root=Path(root).expanduser().resolve(),
            index=load_or_build_index(root),
            use_worktrees=bool(use_worktrees), max_cost=cost,
            max_minutes=minutes, campaign_id=str(campaign_id or ""),
            spec_text=spec_text if has_spec else None)
    except (CampaignError, ValueError, TypeError) as exc:
        raise CockpitError(400, str(exc)) from exc
    journal = CampaignJournal(root, plan.campaign_id, plan=plan)
    _save(journal)
    return {
        "ok": True,
        "campaign_id": plan.campaign_id,
        "approved": False,
        "order": _order(journal),
        "journal_path": str(journal.path),
    }


def approve_campaign(root: Path | str, campaign_id: Any) -> dict[str, Any]:
    from .campaign import approve_plan
    journal = _load(root, campaign_id)
    if journal.plan is None:
        raise CockpitError(409, f"{journal.campaign_id} has no plan to approve.")
    approve_plan(journal.plan)
    journal.sync_plan(journal.plan)
    _save(journal)
    return {"ok": True, "campaign_id": journal.campaign_id, "approved": True}


def pause_campaign(root: Path | str, campaign_id: Any) -> dict[str, Any]:
    journal = _load(root, campaign_id)
    _refuse_finished(journal, "paused")
    journal.status = "paused"
    # B7: a WP still running when the pause lands must not keep reporting
    # "running" under a paused campaign; demote it (checkpoint preserved).
    demote_running_wps(journal)
    _save(journal)
    return {"ok": True, "campaign_id": journal.campaign_id,
            "status": journal.status}


def resume_campaign(root: Path | str, campaign_id: Any) -> dict[str, Any]:
    journal = _load(root, campaign_id)
    _refuse_finished(journal, "resumed", allow_restored=True)
    if journal.plan is None:
        raise CockpitError(409, f"{journal.campaign_id} has no plan to resume.")
    recovered = prepare_resume(journal)
    cleared = journal.takeover_wp_id
    journal.takeover_wp_id = ""
    if journal.status in ("paused", "cooldown", "failed", "running",
                          "completed"):
        journal.status = "pending"
    journal.ledger.cooldown_until = 0.0
    journal.ledger.resume_reason = "resumed by operator"
    budget = journal.check_budget()
    _save(journal)
    return {
        "ok": True,
        "campaign_id": journal.campaign_id,
        "status": journal.status,
        "recovered": recovered,
        "cleared_takeover_wp_id": cleared,
        "budget_exceeded": budget.exceeded,
        "budget_reason": budget.reason,
    }


def validate_run_campaign(root: Path | str, campaign_id: Any, *,
                          cfg: Any = None,
                          allow_unsafe_self_edit: bool = False
                          ) -> tuple[CampaignJournal, Any]:
    """Validate that a campaign exists, is approved and is safe to run."""
    from .campaign_gates import ProfilePolicyEnforcer
    from .campaign_journal import (SelfHostingGuardError,
                                   check_self_hosting_safety)

    journal = _load(root, campaign_id)
    _refuse_finished(journal, "run", allow_restored=True)
    plan = journal.plan
    if plan is None:
        raise CockpitError(409, f"{journal.campaign_id} has no plan to run.")
    if not plan.approved:
        raise CockpitError(409, f"{journal.campaign_id} is not approved; "
                                "approve it before running.")

    try:
        check_self_hosting_safety(
            root, allow_unsafe_self_edit=bool(allow_unsafe_self_edit))
    except SelfHostingGuardError as exc:
        raise CockpitError(409, str(exc)) from exc

    if cfg is None:
        from .config import Config
        cfg = Config()

    enforcer = ProfilePolicyEnforcer(cfg)
    try:
        enforcer.enforce_local_profile("worker")
    except Exception as exc:  # noqa: BLE001 - HostedRoutingBlockedError et al.
        raise CockpitError(409, str(exc)) from exc

    return journal, cfg


def _campaign_gate_stack(root: Path | str, cfg: Any):
    """Build the production gate hook + repair controller for cockpit runs.

    Mirrors ``cmd_campaign._campaign_gate_stack`` so GUI/TUI campaign runs
    enforce the same review gates, local-only policy and repair escalation as
    ``pdc campaign run``. Returns ``(gate_hook, enforcer, repair_controller)``;
    ``gate_hook`` is ``None`` only for a truly profile-less config.
    """
    from .campaign_gates import (HostedRoutingBlockedError,
                                 ProfilePolicyEnforcer,
                                 RepairEscalationController,
                                 TieredGateEvaluator, make_gate_hook)

    enforcer = ProfilePolicyEnforcer(cfg)
    controller = RepairEscalationController(
        root, cfg=cfg, enforcer=enforcer, max_repair_attempts=2)
    gate_profile = str(enforcer.resolve_role_name("gate") or "").strip()
    if not gate_profile:
        gate_profile = str(getattr(cfg, "active_profile", "") or "").strip()
    if not gate_profile:
        gate_profile = str(enforcer.local_fallback("gate") or "").strip()
    if not gate_profile:
        return None, enforcer, controller
    try:
        gate_profile = enforcer.enforce_local_profile(
            "gate", gate_profile) or gate_profile
    except HostedRoutingBlockedError:
        return None, enforcer, controller
    evaluator = TieredGateEvaluator(cfg=cfg, enforcer=enforcer,
                                    profile_used=gate_profile)
    return (make_gate_hook(evaluator, cfg=cfg, enforcer=enforcer),
            enforcer, controller)


def _read_pause_state(root: Path | str, campaign_id: str) -> tuple[bool, str]:
    """Read whether the on-disk campaign journal has been paused/taken over."""
    import json
    from .campaign_journal import _journal_path

    try:
        path = _journal_path(root, campaign_id)
        if not path.is_file():
            return False, ""
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False, ""
    if not isinstance(data, dict):
        return False, ""
    status = str(data.get("status") or "").strip().lower()
    takeover = str(
        data.get("takeover_wp_id")
        or data.get("manual_takeover_wp_id")
        or ""
    ).strip()
    return (status == "paused" or bool(takeover)), takeover


def run_campaign(root: Path | str, campaign_id: Any, *, cfg: Any = None,
                 channels: Any = None, wp_executor: Any = None,
                 allow_unsafe_self_edit: bool = False) -> dict[str, Any]:
    """Run the campaign's pending packages with the real agent executor.

    Mirrors ``pdc campaign run``: the plan must be approved, the self-hosting
    guard and the local-only worker boundary are enforced, then every
    non-applied package runs in dependency order through the injected (or
    real) ``wp_executor``. Returns the same summary shape the CLI reports.
    """
    from .campaign_journal import (CampaignJournalError, CampaignRunConflict,
                                   campaign_run_lease)
    try:
        with campaign_run_lease(root, str(campaign_id or "")):
            return _run_campaign_locked(
                root, campaign_id, cfg=cfg, channels=channels,
                wp_executor=wp_executor,
                allow_unsafe_self_edit=allow_unsafe_self_edit)
    except CampaignRunConflict as exc:
        raise CockpitError(409, str(getattr(exc, "detail", "") or exc)) from exc
    except CampaignJournalError as exc:
        text = str(exc)
        status = 404 if text.startswith("no campaign journal") else 400
        raise CockpitError(status, text) from exc


def _run_campaign_locked(root: Path | str, campaign_id: Any, *, cfg: Any = None,
                         channels: Any = None, wp_executor: Any = None,
                         allow_unsafe_self_edit: bool = False) -> dict[str, Any]:
    from .campaign import (CampaignError, CampaignRunner,
                           build_agent_wp_executor, load_or_build_index,
                           topological_order)
    from .campaign_journal import make_journal_event_callback, make_journal_hook

    journal, cfg = validate_run_campaign(
        root, campaign_id, cfg=cfg,
        allow_unsafe_self_edit=bool(allow_unsafe_self_edit))
    plan = journal.plan
    assert plan is not None

    from .completion_verdict import CompletionVerdictError
    try:
        store = verdict_store(root, campaign_id)
    except CompletionVerdictError as exc:
        detail = f"{type(exc).__name__}: {exc}"
        journal.sync_plan(plan)
        journal.status = "failed"
        _save(journal)
        verdict = campaign_verdict_payload(root, campaign_id, journal=journal)
        return {
            "ok": False,
            "campaign_id": plan.campaign_id,
            "status": "failed",
            "statuses": {},
            "applied": [],
            "failed": [],
            "blocked": [],
            "gated": [],
            "verdict": verdict,
            "verdict_error": detail,
        }

    gate_hook, _enforcer, repair_controller = _campaign_gate_stack(root, cfg)

    executor = wp_executor if wp_executor is not None else \
        build_agent_wp_executor(cfg, index=load_or_build_index(root, cfg))

    orig_save = journal.save
    paused_state = {"paused": False, "takeover": ""}

    def _guarded_save() -> None:
        on_disk_paused, takeover = _read_pause_state(root, journal.campaign_id)
        if on_disk_paused or paused_state["paused"]:
            paused_state["paused"] = True
            if takeover:
                paused_state["takeover"] = takeover
            journal.status = "paused"
            if paused_state["takeover"] and not journal.takeover_wp_id:
                journal.takeover_wp_id = paused_state["takeover"]
        orig_save()

    journal.save = _guarded_save  # type: ignore[method-assign]

    runner = CampaignRunner(
        plan, cfg=cfg, wp_executor=executor,
        gate_hook=gate_hook,
        journal_hook=make_journal_hook(journal),
        event_callback=make_journal_event_callback(journal),
        repair_controller=repair_controller,
        max_repair_attempts=repair_controller.max_repair_attempts,
        run_test_commands=True,
        verdict_store=store,
    )

    journal.status = "running"
    _save(journal)

    order = topological_order(plan.work_packages)
    by_id = {wp.wp_id: wp for wp in plan.work_packages}
    summary: dict[str, Any] = {
        "ok": True,
        "campaign_id": plan.campaign_id,
        "status": "done",
        "statuses": {},
        "applied": [],
        "failed": [],
        "blocked": [],
        "gated": [],
    }
    try:
        for idx, wid in enumerate(order):
            on_disk_paused, takeover = _read_pause_state(root, journal.campaign_id)
            if on_disk_paused or paused_state["paused"] or journal.status == "paused":
                paused_state["paused"] = True
                if takeover:
                    paused_state["takeover"] = takeover
                break
            wp = by_id[wid]
            if wp.status == "applied":
                summary["statuses"][wid] = "applied"
                summary["applied"].append(wid)
                continue
            budget_reason = runner._budget_stop_reason()
            if budget_reason:
                summary["budget"] = budget_reason
                detail = f"campaign budget exhausted ({budget_reason})"
                for rem_wid in order[idx:]:
                    rem_wp = by_id[rem_wid]
                    if rem_wp.status == "applied":
                        continue
                    rem_wp.status = "paused"
                    rem_wp.error = detail
                    runner.record_wp_budget_exhausted(rem_wp, detail)
                    journal.record_wp(rem_wp)
                    summary["statuses"][rem_wid] = rem_wp.status
                break
            missing = [dep for dep in wp.dependencies
                       if by_id[dep].status != "applied"]
            if missing:
                wp.status = "blocked"
                wp.error = ("a dependency failed or was not applied: "
                            + ", ".join(missing))
                runner.record_wp_blocked(wp, wp.error)
            else:
                try:
                    res = runner.execute_wp(wp)
                    if isinstance(res, dict) and res.get("budget"):
                        summary["budget"] = str(res["budget"])
                except CampaignError as exc:
                    wp.status = "failed"
                    wp.error = str(exc)
                    runner.record_wp_blocked(wp, wp.error)
            journal.record_wp(wp)
            summary["statuses"][wid] = wp.status
            if wp.status == "applied":
                summary["applied"].append(wid)
            elif wp.status == "failed":
                summary["failed"].append(wid)
            elif wp.status == "blocked":
                summary["blocked"].append(wid)
            elif wp.status == "gated":
                summary["gated"].append(wp.wp_id if hasattr(wp, "wp_id") else wid)
            on_disk_paused, takeover = _read_pause_state(root, journal.campaign_id)
            if on_disk_paused or paused_state["paused"] or journal.status == "paused":
                paused_state["paused"] = True
                if takeover:
                    paused_state["takeover"] = takeover
                break
    except Exception:
        journal.sync_plan(plan)
        if not paused_state["paused"]:
            journal.status = "failed"
        try:
            journal.save()
        except Exception:  # noqa: BLE001 - preserve original exception
            pass
        raise
    finally:
        journal.save = orig_save  # type: ignore[method-assign]

    if paused_state["paused"] or journal.status == "paused":
        reverify_failed = runner.sync_verdict_states()
        for wid in reverify_failed:
            if wid in summary["applied"]:
                summary["applied"].remove(wid)
            if wid not in summary["failed"]:
                summary["failed"].append(wid)
            summary["statuses"][wid] = "failed"
        journal.sync_plan(plan)
        journal.status = "paused"
        if paused_state["takeover"] and not journal.takeover_wp_id:
            journal.takeover_wp_id = paused_state["takeover"]
        summary["paused"] = True
        verdict = campaign_verdict_payload(root, campaign_id, journal=journal)
        align_run_with_verdict(summary, journal, verdict, paused=True)
        _save(journal)
        return summary

    if summary.get("budget"):
        summary["ok"] = False
        summary["status"] = "budget_exhausted"
    elif summary["blocked"]:
        summary["ok"] = False
        summary["status"] = "blocked"
    elif summary["failed"]:
        summary["ok"] = False
        summary["status"] = "failed"
    # GUI-05: persist the terminal state atomically BEFORE returning the HTTP
    # response. Adopt the live plan (with every updated WorkPackage status,
    # checkpoint_id, changed_files and error), align the journal with the
    # canonical verdict, and save, so a later status never claims completed
    # for an unverified/failed campaign.
    reverify_failed = runner.sync_verdict_states()
    for wid in reverify_failed:
        if wid in summary["applied"]:
            summary["applied"].remove(wid)
        if wid not in summary["failed"]:
            summary["failed"].append(wid)
        summary["statuses"][wid] = "failed"
    journal.sync_plan(plan)
    verdict = campaign_verdict_payload(root, campaign_id, journal=journal)
    align_run_with_verdict(summary, journal, verdict)
    _save(journal)
    return summary


def steer_campaign(root: Path | str, campaign_id: Any, wp_id: Any,
                   note: Any) -> dict[str, Any]:
    journal = _load(root, campaign_id)
    wp = _find_wp(journal, wp_id)
    text = str(note or "").strip()
    if not text:
        raise CockpitError(400, "A steering note is required.")
    if len(text) > NOTE_MAX:
        raise CockpitError(400, f"A steering note is at most {NOTE_MAX} characters.")
    wp.micro_facts = dict(wp.micro_facts or {})
    wp.micro_facts["operator_steer"] = text
    journal.record_wp(wp)
    rec = journal.wp_records[str(wp.wp_id)]
    rec["steer_note"] = text
    rec["steer_at"] = _now_iso()
    _save(journal)
    return {"ok": True, "campaign_id": journal.campaign_id,
            "wp_id": str(wp.wp_id), "note": text}


def reassign_campaign(root: Path | str, campaign_id: Any, wp_id: Any,
                      profile: Any) -> dict[str, Any]:
    journal = _load(root, campaign_id)
    wp = _find_wp(journal, wp_id)
    name = str(profile or "").strip()
    if not PROFILE_RE.fullmatch(name):
        raise CockpitError(400, "A profile name uses letters, digits, '.', '_' or '-'.")
    if wp.status == "running":
        raise CockpitError(409, f"{wp.wp_id} is running; reassign it after it stops.")
    previous = wp.profile_tier
    wp.profile_tier = name
    journal.record_wp(wp)
    _save(journal)
    return {"ok": True, "campaign_id": journal.campaign_id,
            "wp_id": str(wp.wp_id), "profile_tier": name,
            "previous": previous}


def gate_campaign(root: Path | str, campaign_id: Any, wp_id: Any,
                  decision: Any, *, reason: Any = "", channels: Any = None,
                  cfg: Any = None) -> dict[str, Any]:
    journal = _load(root, campaign_id)
    wp = _find_wp(journal, wp_id)
    verdict = str(decision or "").strip().lower()
    if verdict not in GATE_DECISIONS:
        raise CockpitError(400, "decision must be 'approve' or 'reject'.")
    if wp.status != "gated":
        raise CockpitError(409, f"{wp.wp_id} is {wp.status}, not gated.")
    note = _text(reason, REASON_MAX)
    if verdict == "approve":
        wp.status = "applied"
        wp.error = None
    else:
        wp.status = "failed"
        wp.error = "gate rejected by operator" + (f": {note}" if note else "")
    journal.record_wp(wp, event=f"gate_{verdict}")
    rec = journal.wp_records[str(wp.wp_id)]
    rec["gate_decision"] = {"decision": verdict, "reason": note,
                            "at": _now_iso()}
    _save(journal)
    # Keep an existing completion verdict store consistent with the operator's
    # gate decision: approving a gated WP advances the task to a fresh revision
    # (clearing the stale gated failure without fabricating Verified), while
    # rejecting records the failed check. Corrupt stores fail closed untouched.
    try:
        spath = verdict_store_path(root, journal.campaign_id)
        if spath.exists() and not spath.is_symlink():
            from .completion_verdict import CompletionVerdictError
            try:
                store = verdict_store(root, journal.campaign_id)
                wid = str(wp.wp_id)
                if wid in store.list_tasks():
                    task = store.snapshot_task(wid)
                    cur_rev = str(task.get("current_revision") or "rev-1")
                    if verdict == "approve":
                        revisions = set((task.get("revisions") or {}).keys())
                        seq = 1
                        next_rev = f"{cur_rev}-gate-approved"
                        while next_rev in revisions:
                            seq += 1
                            next_rev = f"{cur_rev}-gate-approved-{seq}"
                        store.begin_revision(
                            wid, next_rev,
                            changed_files=list(wp.changed_files or []))
                        store.record_evidence(
                            wid, kind="gate_approval",
                            summary=note or "gate approved by operator",
                            source="campaign-gate", revision=next_rev,
                            passed=None)
                    else:
                        for chk in task.get("checks") or []:
                            cid = str(chk.get("id") or "")
                            if cid:
                                store.record_check_result(
                                    wid, cid, revision=cur_rev, exit_code=1,
                                    output=str(wp.error or "gate rejected"),
                                    source="campaign-gate")
            except CompletionVerdictError:
                pass
    except OSError:
        pass
    notified: dict[str, str] = {}
    if channels:
        from .channels import notify_campaign_event
        notified = notify_campaign_event(channels, "gate_decided", {
            "campaign_id": journal.campaign_id,
            "wp_id": str(wp.wp_id),
            "wp_title": wp.title,
            "decision": verdict,
            "reason": note,
        }, cfg=cfg)
    return {"ok": True, "campaign_id": journal.campaign_id,
            "wp_id": str(wp.wp_id), "status": wp.status,
            "decision": verdict, "notified": notified}


def restore_campaign_checkpoint(root: Path | str, campaign_id: Any,
                                wp_id: Any) -> dict[str, Any]:
    """Roll the workspace back to the checkpoint taken before this package
    ran, then mark the package (and any downstream or later-checkpointed
    packages whose outputs were rolled back) pending so a resume runs them."""
    journal = _load(root, campaign_id)
    wp = _find_wp(journal, wp_id)
    checkpoint_id = wp.checkpoint_id or (
        journal.wp_records.get(str(wp.wp_id)) or {}).get("checkpoint_id")
    if not checkpoint_id:
        raise CockpitError(409, f"{wp.wp_id} has no checkpoint to restore.")

    after_cp_ids: set[str] = set()
    try:
        cp_list = checkpoints_mod.list_checkpoints(root)
        cp_ids = [str(getattr(c, "id", "") or (c.get("id") if isinstance(c, dict) else ""))
                  for c in cp_list]
        if str(checkpoint_id) in cp_ids:
            idx = cp_ids.index(str(checkpoint_id))
            after_cp_ids = {cid for cid in cp_ids[idx + 1:] if cid}
    except Exception:
        after_cp_ids = set()

    try:
        result = checkpoints_mod.restore_checkpoint(root, str(checkpoint_id))
    except checkpoints_mod.CheckpointError as exc:
        raise CockpitError(409, str(exc)) from exc
    except OSError as exc:
        raise CockpitError(500, f"restore failed: {exc}") from exc
    if not result.get("ok", True):
        raise CockpitError(409, str(result.get("detail") or "restore refused"))

    target_wid = str(wp.wp_id)
    reset_ids: set[str] = {target_wid}
    if after_cp_ids:
        if journal.plan is not None:
            for pkg in journal.plan.work_packages:
                pkg_id = str(pkg.wp_id)
                pkg_cp = str(
                    pkg.checkpoint_id
                    or (journal.wp_records.get(pkg_id) or {}).get("checkpoint_id")
                    or ""
                )
                if pkg_cp and pkg_cp in after_cp_ids:
                    reset_ids.add(pkg_id)
        for rec_id, rec in journal.wp_records.items():
            rec_cp = str((rec or {}).get("checkpoint_id") or "")
            if rec_cp and rec_cp in after_cp_ids:
                reset_ids.add(str(rec_id))

    if journal.plan is not None:
        changed_set = True
        while changed_set:
            changed_set = False
            for pkg in journal.plan.work_packages:
                pkg_id = str(pkg.wp_id)
                if pkg_id in reset_ids:
                    continue
                if any(str(dep) in reset_ids for dep in (pkg.dependencies or ())):
                    reset_ids.add(pkg_id)
                    changed_set = True

    reset_wps: list[str] = []
    if journal.plan is not None:
        for pkg in journal.plan.work_packages:
            pkg_id = str(pkg.wp_id)
            if pkg_id not in reset_ids:
                continue
            pkg.status = "pending"
            pkg.error = None
            pkg.repair_attempts = 0
            pkg.escalated = False
            if pkg_id != target_wid:
                pkg.checkpoint_id = None
            journal.record_wp(pkg)
            rec = journal.wp_records[pkg_id]
            rec["finished_at"] = None
            rec["gate_decision"] = None
            if pkg_id != target_wid:
                rec["checkpoint_id"] = None
            reset_wps.append(pkg_id)
    else:
        wp.status = "pending"
        wp.error = None
        journal.record_wp(wp)
        journal.wp_records[target_wid]["finished_at"] = None
        reset_wps.append(target_wid)

    rec = journal.wp_records[target_wid]
    rec["restored_checkpoint"] = str(checkpoint_id)
    # R8-NEW-05: a restored WP re-opens a completed/failed campaign so the
    # GUI/TUI Resume/Run controls can execute the pending package again.
    if journal.status in ("completed", "failed"):
        journal.status = "pending"
    _save(journal)
    return {
        "ok": True,
        "campaign_id": journal.campaign_id,
        "wp_id": target_wid,
        "checkpoint_id": str(checkpoint_id),
        "restored_files": list(result.get("restored_files") or []),
        "deleted": list(result.get("deleted") or []),
        "reset_wps": reset_wps,
        "status": wp.status,
        "campaign_status": journal.status,
    }


def takeover_campaign(root: Path | str, campaign_id: Any,
                      wp_id: Any) -> dict[str, Any]:
    """Pause the campaign and hand one package to the operator: returns the
    context the Task/Diff view needs. Resume once the package is fixed."""
    journal = _load(root, campaign_id)
    wp = _find_wp(journal, wp_id)
    _refuse_finished(journal, "taken over")
    journal.status = "paused"
    journal.takeover_wp_id = str(wp.wp_id)
    # B7: demote any WP still running before persisting the takeover pause.
    demote_running_wps(journal)
    journal.record_wp(wp)
    _save(journal)
    scope = str(Path(root).expanduser().resolve())
    row = _wp_row(journal, wp, {"active_leases": []}, scope)
    return {
        "ok": True,
        "campaign_id": journal.campaign_id,
        "status": journal.status,
        "takeover_wp_id": str(wp.wp_id),
        "work_package": row,
        "worktree_path": row["worktree_path"],
        "session_branch_id": row["session_branch_id"],
        "checkpoint_id": row["checkpoint_id"],
        "mode": "task_diff",
        "resume_banner": True,
    }


__all__ = [
    "CockpitError", "GATE_DECISIONS", "detail_payload", "approve_campaign",
    "gate_campaign", "latest_campaign_id", "list_payload",
    "pause_campaign", "plan_campaign_action", "reassign_campaign",
    "restore_campaign_checkpoint", "resume_campaign", "run_campaign",
    "steer_campaign", "takeover_campaign", "validate_run_campaign",
    "campaign_usage_report", "campaign_usage_summary",
]


def rescue_action(root: Path | str, cfg: Any, action: str,
                  params: Mapping[str, Any] | None = None, *,
                  transport: Any = None) -> dict[str, Any]:
    """Shared WP-9613 scoped-rescue operator workflow for CLI/TUI/GUI.

    All state (preview bindings, one-use consents, advice) is durable under
    ``<root>/.pedacito/rescue`` so a restart cannot replay a consent.
    """
    from . import hybrid_routing as rescue
    try:
        return rescue.rescue_workflow_action(
            cfg, Path(root), action, params, transport=transport)
    except rescue.RescueStaleError as exc:
        raise CockpitError(409, "stale advice/resources: " + ", ".join(
            exc.reasons or (type(exc).__name__,))) from exc
    except rescue.RescueError as exc:
        msg = "scoped rescue refused: " + ", ".join(
            exc.reasons or (str(exc),))
        detail = str(getattr(exc, "detail", "") or "").strip()
        if detail:
            msg = f"{msg} ({detail})"
        raise CockpitError(403, msg) from exc
