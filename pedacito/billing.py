"""Core strict cost accounting, immutable quotes, and durable liability ledger (WP-9208).

Implements the five-stage financial invariant pipeline:
    resolve -> render -> reserve -> send -> reconcile

Key guarantees:
- Immutable per-attempt :class:`Quote` computed *after* compaction, routing,
  endpoint/model/effort/tier selection, and complete payload rendering (tools,
  schemas, images, cache creation/storage, context tier thresholds, output and
  reasoning bounds, and billable provider tools).
- Strict separation of explicit ``0.0`` pricing (e.g. free cached reads or
  explicitly zero-priced profiles) from unknown/missing pricing (``None``).
- Strict model/profile price scoping: parent profile prices never leak onto a
  derived role/helper profile or a different routed wire model.
- Durable, cross-process atomic reservations backed by OS file locking and
  atomic temp-file replacement under ``<workspace>/.pedacito/billing/``, so
  outstanding liability survives SIGKILL, crash, and resume.
- Release at ``$0`` *only* when known unbilled (pre-send failure, HTTP
  400/401/402/403/404/422/429/502/503/529 before provider execution); retain
  upper-bound liability on ambiguous post-accept disconnects until reconciled.
- One task, one receipt: stable ``root_task_id``, ``child_id``, ``attempt_id``,
  and ``request_id`` with zero child double-counting, metered API spend kept
  separate from flat-rate quotas, local GPU time, and electricity estimates,
  plus machine-readable JSON receipt export (:func:`export_receipt`).
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import math
import os
import re
import base64
import binascii
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = 1
RATE_VERSION = "v0.9.4"
# WP-9611 conservative liability controls.
MICRO_USD = Decimal("0.000001")
NANO_USD = Decimal("0.000000001")
MILLION = Decimal("1000000")
MAX_LIABILITY_RESERVATION_USD = 2.00

COUNT_EXACT = "exact"
COUNT_DEFENSIBLE_UPPER_BOUND = "defensible_upper_bound"
COUNT_ADVISORY_ESTIMATE = "advisory_estimate"
COUNT_UNKNOWN = "unknown"
COUNT_ADVISORY = COUNT_ADVISORY_ESTIMATE
COUNT_UPPER_BOUND = COUNT_DEFENSIBLE_UPPER_BOUND

BILLING_METERED_API = "metered_api"
BILLING_FLAT_RATE_QUOTA = "flat_rate_quota"
BILLING_LOCAL_GPU = "local_gpu"

BUDGET_MODE_STRICT = "strict"
BUDGET_MODE_ADVISORY = "advisory"

PRICE_STATUS_KNOWN = "known"
PRICE_STATUS_EXPLICIT_ZERO = "explicit_zero"
PRICE_STATUS_UNKNOWN = "unknown"

# WP-9619 shared accounting/receipt projection contract (frozen schemas).
USAGE_EVIDENCE_SCHEMA = "wp9619.usage-evidence.v1"
MONEY_EVIDENCE_SCHEMA = "wp9619.money-evidence.v1"
RECEIPT_CORRECTION_SCHEMA = "wp9619.receipt-correction.v1"

# Usage-evidence component names.
EVIDENCE_COMPONENTS = (
    "fresh_input",
    "cached_input",
    "cache_write",
    "output",
    "reasoning",
    "provider_total",
)
# Usage-evidence provenance labels.
PROVENANCE_PROVIDER_REPORTED = "provider_reported"
PROVENANCE_LOCAL_ESTIMATE = "local_estimate"
PROVENANCE_UNKNOWN = "unknown"
# Usage-evidence inclusion relationships.
INCLUSION_SUBSET_OF_PROMPT = "subset_of_prompt"
INCLUSION_SUBSET_OF_OUTPUT = "subset_of_output"
INCLUSION_ADDITIVE = "additive"
INCLUSION_TOTAL = "total"
INCLUSION_STANDALONE = "standalone"

_FLAT_RATE_MODES = frozenset({"token_plan", "flat_rate_quota", "subscription"})
_PRICE_KEYS = (
    "price_input_per_mtok",
    "price_output_per_mtok",
    "price_cached_per_mtok",
    "price_cache_write_per_mtok",
)
_PROFILE_SOURCE_RE = re.compile(r"^(?:role\s+)?profile\s+'([^']+)'")

# Conservative image token upper bound when image dimensions are not known.
_DEFAULT_IMAGE_TOKENS = 1600
# Conservative per-invocation upper bound for billable provider tools (USD).
_PROVIDER_TOOL_UPPER_USD = {
    "web_search": 0.035,
    "web_search_preview": 0.035,
    "web_search_20250305": 0.035,
    "google_search": 0.035,
    "googlesearch": 0.035,
    "code_execution": 0.03,
    "codeexecution": 0.03,
    "code_interpreter": 0.03,
    "file_search": 0.0025,
}

# Known long-context tier thresholds: (substring_match, threshold_tokens,
# input_multiplier, output_multiplier).
_LONG_CONTEXT_TIERS: tuple[tuple[str, int, float, float], ...] = (
    ("claude-sonnet-4", 200_000, 2.0, 1.5),
    ("claude-opus-4", 200_000, 2.0, 1.5),
    ("claude-3-7", 200_000, 2.0, 1.5),
    ("gemini-2.5-pro", 200_000, 2.0, 1.5),
    ("gemini-2.5-flash", 200_000, 2.0, 1.5),
    ("gemini-1.5-pro", 128_000, 2.0, 2.0),
)

_CURRENT_LEDGER: contextvars.ContextVar["BillingLedger | None"] = contextvars.ContextVar(
    "pedacito_billing_ledger", default=None
)

# WP-9902: per-execution child attribution for delegated subagent calls.
# Context-local so parallel/nested children never corrupt a sibling or the
# parent coordinator's ledger entries.
_CURRENT_CHILD_ATTRIBUTION: contextvars.ContextVar[tuple[str, str]] = (
    contextvars.ContextVar("pedacito_billing_child_attribution", default=("", ""))
)
_WORKER_ROLE_ALIASES = frozenset({
    "coordinator", "lead", "root", "orchestrator",
})


def _resolve_child_attribution(
    cfg: Any = None, *, child_id: str = "", role: str = ""
) -> tuple[str, str]:
    """Resolve ``(child_id, role)`` from explicit args, context, then ``cfg``.

    Delegated worker calls must never persist ``child_id=""`` or
    ``role="coordinator"``: when a child id is known and the effective role is
    blank/coordinator-like, fall back to the conservative ``"worker"`` label.
    Parent coordinator calls (no child id) are left untouched.
    """
    ctx_cid, ctx_role = _CURRENT_CHILD_ATTRIBUTION.get()
    # The active execution context is authoritative: a reused/shared client
    # config may still carry the parent (or a sibling's) attribution.
    cid = str(ctx_cid or "").strip() or str(child_id or "").strip()
    rl = str(ctx_role or "").strip() or str(role or "").strip()
    if not cid or not rl or rl.lower() in _WORKER_ROLE_ALIASES:
        try:
            from . import session_ctx as _session_ctx
            _sess = _session_ctx.current_session()
            _scfg = getattr(_sess, "cfg", None) if _sess is not None else None
            if _scfg is not None:
                _sid_cid = str(
                    getattr(_scfg, "_child_task_id", "")
                    or getattr(_scfg, "_action_child_id", "")
                    or ""
                ).strip()
                _sid_rl = str(
                    getattr(_scfg, "_subagent_role", "")
                    or getattr(_scfg, "_action_role", "")
                    or ""
                ).strip()
                _lineage = getattr(_scfg, "_usage_lineage", None)
                if isinstance(_lineage, Mapping):
                    _sid_cid = _sid_cid or str(
                        _lineage.get("child_id") or "").strip()
                    _sid_rl = _sid_rl or str(
                        _lineage.get("role") or _lineage.get("actor")
                        or "").strip()
                if _sid_cid:
                    if not cid:
                        cid = _sid_cid
                    if (not rl or rl.lower() in _WORKER_ROLE_ALIASES) \
                            and _sid_rl:
                        rl = _sid_rl
        except Exception:
            pass
    if cfg is not None and (not cid or not rl):
        if not cid:
            cid = str(
                getattr(cfg, "_child_task_id", "")
                or getattr(cfg, "_action_child_id", "")
                or ""
            ).strip()
        if not cid:
            lineage = getattr(cfg, "_usage_lineage", None)
            if isinstance(lineage, Mapping):
                cid = str(lineage.get("child_id") or "").strip()
        if not rl:
            rl = str(
                getattr(cfg, "_subagent_role", "")
                or getattr(cfg, "_action_role", "")
                or ""
            ).strip()
        if not rl:
            lineage = getattr(cfg, "_usage_lineage", None)
            if isinstance(lineage, Mapping):
                rl = str(
                    lineage.get("role") or lineage.get("actor") or ""
                ).strip()
    if cid and (not rl or rl.lower() in _WORKER_ROLE_ALIASES):
        rl = "worker"
    return cid, rl


def current_child_attribution(
    cfg: Any = None, *, child_id: str = "", role: str = ""
) -> tuple[str, str]:
    """Return the active child attribution ``(child_id, role)`` (may be empty)."""
    return _resolve_child_attribution(cfg, child_id=child_id, role=role)


@contextlib.contextmanager
def use_child_attribution(*, child_id: str = "", role: str = ""):
    """Bind child billing attribution for the current execution context."""
    token = _CURRENT_CHILD_ATTRIBUTION.set((
        str(child_id or "").strip(), str(role or "").strip(),
    ))
    try:
        yield
    finally:
        _CURRENT_CHILD_ATTRIBUTION.reset(token)


class BillingError(RuntimeError):
    """Base error for billing, quoting, and durable ledger failures."""

    kind = "billing"


class StrictBudgetRefusal(BillingError):
    """Raised before or after dispatch when a strict cost invariant cannot hold."""

    kind = "budget"

    def __init__(self, message: str, *, reason_code: str = "strict_cost") -> None:
        super().__init__(message)
        self.reason_code = str(reason_code or "strict_cost")


class CutoverRoutingRefusal(BillingError):
    """WP-9621 routing hook refused before dispatch (zero egress)."""

    kind = "budget"

    def __init__(self, message: str, *, reason_code: str = "cutover_refused") -> None:
        super().__init__(message)
        self.reason_code = str(reason_code or "cutover_refused")


def to_decimal(value: Any) -> Decimal | None:
    """Convert a numeric/string amount to Decimal without binary-float drift."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def usd_to_micro(value: Any, *, rounding: str = "half_up") -> int | None:
    """Convert USD to integer micro-USD using Decimal rounding."""
    d = to_decimal(value)
    if d is None:
        return None
    mode = ROUND_CEILING if str(rounding) in ("ceil", "ceiling") else ROUND_HALF_UP
    try:
        micro = (d / MICRO_USD).quantize(Decimal("1"), rounding=mode)
    except InvalidOperation:
        return None
    return int(micro)


def micro_to_usd(micro: int | None) -> float | None:
    if micro is None:
        return None
    return float(Decimal(int(micro)) * MICRO_USD)


def _ceil_micro_usd(amount: Decimal) -> Decimal:
    """Conservative reservation rounding: round liability UP to 1e-6 USD."""
    if amount <= 0:
        return Decimal("0")
    return (amount.quantize(MICRO_USD, rounding=ROUND_CEILING))


def _round_nano_usd(amount: Decimal) -> Decimal:
    if amount <= 0:
        return Decimal("0")
    return amount.quantize(NANO_USD, rounding=ROUND_HALF_UP)


def _day_key(timestamp: float | None = None) -> str:
    ts = time.time() if timestamp is None else float(timestamp)
    return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()


@dataclass(frozen=True)
class ResolvedRates:
    """Immutable resolved per-million-token rates and provenance for one model."""

    model: str
    endpoint: str
    provider: str
    billing_mode: str
    price_status: str
    input_per_mtok: float | None
    output_per_mtok: float | None
    cached_per_mtok: float | None
    cache_write_per_mtok: float | None
    context_tier: str = "standard"
    tier_threshold_tokens: int = 0
    tier_input_multiplier: float = 1.0
    tier_output_multiplier: float = 1.0
    rate_source: str = "unknown"
    currency: str = "USD"
    rate_version: str = RATE_VERSION
    resolved_at: float = 0.0
    cache_storage_per_mtok_hour: float | None = None
    storage_source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Quote:
    """Immutable per-attempt financial quote produced after payload rendering."""

    quote_id: str
    attempt_id: str
    request_id: str
    root_task_id: str
    child_id: str
    model: str
    endpoint: str
    provider: str
    billing_mode: str
    effort: str
    service_tier: str
    context_tier: str
    rate_source: str
    currency: str
    rate_version: str
    quoted_at: float
    price_status: str
    input_per_mtok: float | None
    output_per_mtok: float | None
    cached_per_mtok: float | None
    cache_write_per_mtok: float | None
    estimated_input_tokens: int
    max_output_tokens: int
    tool_tokens: int
    image_tokens: int
    schema_tokens: int
    provider_tool_usd: float
    cache_storage_usd: float
    upper_bound_usd: float | None
    payload_digest: str
    # WP-9611 strict counting + context fields (defaults preserve old receipts).
    count_confidence: str = COUNT_ADVISORY_ESTIMATE
    upper_bound_proven: bool = False
    defensible_upper_bound_usd: float | None = None
    bound_input_tokens: int = 0
    bound_output_tokens: int = 0
    reasoning_bound_tokens: int = 0
    storage_bound_usd: float = 0.0
    unknown_components: tuple[str, ...] = ()
    project_id: str = ""
    role: str = ""
    client_id: str = ""
    scheduled_task_id: str = ""
    retry_of: str = ""
    attempt_index: int = 1
    # WP-9619 durable attempt identity (defaults preserve legacy quotes).
    upstream: str = ""
    session_id: str = ""
    parent_task_id: str = ""
    campaign_id: str = ""
    actor: str = ""
    model_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["unknown_components"] = list(self.unknown_components)
        return d


@dataclass(frozen=True)
class AttemptCost:
    """Reconciled cost breakdown for one completed (or unreported) attempt."""

    actual_usd: float | None
    estimated_usd: float
    usage_reported: bool
    is_estimated: bool
    prompt_tokens: int
    completion_tokens: int
    fresh_input_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    provider_tool_usd: float
    billing_mode: str
    price_status: str
    input_cost_usd: float = 0.0
    output_cost_usd: float = 0.0
    cached_cost_usd: float = 0.0
    cache_write_cost_usd: float = 0.0
    reasoning_cost_usd: float = 0.0
    actual_micro_usd: int | None = None
    estimated_micro_usd: int = 0
    # WP-9611 repair 3: provider field presence/provenance. Legacy/default
    # AttemptCost objects remain complete reported usage.
    usage_complete: bool = True
    usage_status: str = "complete"
    missing_usage_components: tuple[str, ...] = ()
    prompt_tokens_estimated: bool = False
    completion_tokens_estimated: bool = False
    # WP-9619 normalized evidence (None keeps legacy AttemptCost semantics).
    provider_total_tokens: int | None = None
    usage_evidence: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["missing_usage_components"] = list(self.missing_usage_components)
        return d


# ------------------------------------------------------------------ helpers


def _finite_nonneg(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n) or n < 0.0:
        return None
    return n


def _is_invalid_negative_or_nan(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        n = float(value)
    except (TypeError, ValueError):
        return True
    return (not math.isfinite(n)) or n < 0.0


def _normalize_endpoint(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        p = urlparse(raw)
        if not p.scheme or not p.netloc:
            return raw.rstrip("/")
        # Strip any userinfo/query secrets from recorded endpoint URLs.
        host = (p.hostname or "").lower()
        port = f":{p.port}" if p.port else ""
        path = (p.path or "").rstrip("/")
        return f"{p.scheme.lower()}://{host}{port}{path}"
    except Exception:
        return raw.split("?", 1)[0].rstrip("/")


def _is_cfg_local(cfg) -> bool:
    try:
        from . import transport_enterprise as _te
        if _te.is_enterprise_provider(cfg):
            # Native enterprise providers are metered cloud transports even when
            # a contract test points their base_url at a loopback mock.
            return False
    except Exception:
        pass
    try:
        from .llm.routing import _is_local_server
        return bool(_is_local_server(cfg))
    except Exception:
        pass
    tier = str(
        getattr(cfg, "active_tier", "") or getattr(cfg, "tier", "") or ""
    ).strip().lower()
    if tier == "hosted" or bool(getattr(cfg, "_hosted_server", False)):
        return False
    try:
        from .config.endpoints import _endpoint_is_local
        return bool(
            _endpoint_is_local(
                str(getattr(cfg, "base_url", "") or ""),
                str(getattr(cfg, "provider", "") or ""),
            )
        )
    except Exception:
        return False


def _price_source_matches_scope(
    cfg,
    key: str,
    *,
    wire_model: str,
    is_local: bool,
) -> tuple[bool, str]:
    """Return ``(in_scope, source_label)`` for ``cfg.<key>``.

    Prevents parent-profile explicit prices or parent provider-table prices
    from leaking onto a derived role/helper profile or onto a different routed
    wire model.
    """
    sources = getattr(cfg, "sources", None)
    src = str((sources or {}).get(key, "default") or "default").strip()
    cfg_model = str(getattr(cfg, "model", "") or "").strip()
    active_profile = str(getattr(cfg, "active_profile", "") or "").strip()

    # If the cost router (or caller) selected a different wire model than
    # cfg.model, cfg's price fields belong to cfg.model, not wire_model.
    if wire_model and cfg_model and wire_model.strip().lower() != cfg_model.lower():
        return False, src

    # Derived role profile scope check: a price stamped with a different
    # profile name belongs to the parent profile, not this derived profile.
    m = _PROFILE_SOURCE_RE.match(src)
    if m and active_profile and m.group(1) != active_profile:
        return False, src

    # A provider price table entry filled on the parent config must not carry
    # over when a role profile changed the model or base_url.
    if src.startswith("provider price table ("):
        model_src = str((sources or {}).get("model", "") or "")
        url_src = str((sources or {}).get("base_url", "") or "")
        if model_src.startswith("role profile '") or url_src.startswith("role profile '"):
            return False, src

    # A local-endpoint zero stamp does not apply if the profile is now hosted.
    if src == "local endpoint (no hosted billing)" and not is_local:
        return False, src

    return True, src


def _extract_cfg_price(
    cfg,
    key: str,
    *,
    wire_model: str,
    is_local: bool,
) -> tuple[float | None, bool, str, bool]:
    """Extract one price field from ``cfg``.

    Returns ``(value_or_none, is_explicit, source_label, is_invalid)``.
    """
    raw = getattr(cfg, key, None)
    in_scope, src = _price_source_matches_scope(
        cfg, key, wire_model=wire_model, is_local=is_local
    )
    if not in_scope:
        return None, False, "", False

    if _is_invalid_negative_or_nan(raw):
        return None, True, src or "invalid", True

    val = _finite_nonneg(raw)
    if val is None:
        return None, False, "", False

    if src and src != "default":
        # Auto-filled provider price-table defaults are estimates, not user
        # overrides: ignore their cached numbers completely and let
        # resolve_rates() re-derive from catalog/model rows. This is critical
        # for host-only fallbacks, which must resolve as unverified unknown
        # rather than masquerading as an explicit verified rate.
        if src.startswith("provider price table"):
            return None, False, "", False
        # Explicitly configured (including explicit 0.0!).
        return val, True, src, False

    # Source is "default": a positive number means caller mutated cfg.price_*
    # directly in Python; 0.0 at "default" means unset/unconfigured.
    if val > 0.0:
        return val, True, "config", False
    return None, False, "", False


def _catalog_long_context_tiers(meta: dict | None) -> list[dict]:
    """Normalized absolute long-context tiers from a signed/catalog meta row."""
    if not isinstance(meta, dict):
        return []
    status = str(meta.get("pricing_status")
                 or meta.get("rate_status") or "").strip().lower()
    if status in ("absent", "stale", "invalid", "unverified"):
        return []
    tiers = meta.get("long_context_tiers")
    if not isinstance(tiers, list):
        pricing = meta.get("pricing")
        if isinstance(pricing, dict):
            tiers = (pricing.get("long_context_tiers")
                     or pricing.get("long_context")
                     or pricing.get("tiers"))
    if not isinstance(tiers, list):
        return []
    out: list[dict] = []
    for raw in tiers:
        if not isinstance(raw, dict):
            continue
        threshold = 0
        for key in ("threshold_tokens", "min_tokens", "from_tokens",
                    "context_threshold"):
            if raw.get(key) is None:
                continue
            try:
                threshold = int(raw.get(key))
            except (TypeError, ValueError):
                threshold = 0
            break
        if threshold <= 0:
            continue
        tier: dict = {"threshold_tokens": threshold}
        for key in ("input", "output", "cache_read", "cache_write",
                    "reasoning"):
            val = _finite_nonneg(raw.get(key))
            if val is not None:
                tier[key] = val
        if any(k in tier for k in ("input", "output", "cache_read",
                                   "cache_write", "reasoning")):
            out.append(tier)
    out.sort(key=lambda item: item["threshold_tokens"])
    return out


def _select_catalog_long_context_tier(
    meta: dict | None, prompt_tokens: int
) -> tuple[dict | None, int]:
    """Return ``(matching_tier, lowest_threshold)``; highest tier with
    ``prompt_tokens > threshold_tokens`` wins."""
    tiers = _catalog_long_context_tiers(meta)
    if not tiers:
        return None, 0
    tokens = int(prompt_tokens or 0)
    matched = None
    for tier in tiers:
        if tokens > tier["threshold_tokens"]:
            matched = tier
    return matched, tiers[0]["threshold_tokens"]


def _long_context_tier(
    cfg, model: str, prompt_tokens: int, catalog_meta: dict | None = None,
    *, base_input: float | None = None, base_output: float | None = None,
) -> tuple[str, int, float, float]:
    """Return ``(context_tier, threshold_tokens, in_mult, out_mult)``.

    Explicit ``cfg.price_long_context_threshold``/multipliers win first.
    Otherwise, when catalog meta carries signed absolute long-context tiers,
    the highest matching tier is selected (multipliers are reported relative
    to ``base_input``/``base_output`` for diagnostics); resolve_rates applies
    the tier's absolute rates directly. The historical hardcoded multiplier
    table remains the final fallback for models without catalog tiers.
    """
    threshold = int(getattr(cfg, "price_long_context_threshold", 0) or 0)
    in_mult = float(getattr(cfg, "price_long_context_input_multiplier", 0.0) or 0.0)
    out_mult = float(getattr(cfg, "price_long_context_output_multiplier", 0.0) or 0.0)
    if threshold > 0 and in_mult > 0.0:
        out_m = out_mult if out_mult > 0.0 else in_mult
        if int(prompt_tokens or 0) > threshold:
            return "long_context", threshold, in_mult, out_m
        return "standard", threshold, 1.0, 1.0

    catalog_tiers = _catalog_long_context_tiers(catalog_meta)
    if catalog_tiers:
        tier, lowest_thr = _select_catalog_long_context_tier(
            catalog_meta, prompt_tokens)
        if tier is None:
            return "standard", lowest_thr, 1.0, 1.0
        in_m = 1.0
        out_m = 1.0
        if base_input and base_input > 0 and tier.get("input") is not None:
            in_m = float(tier["input"]) / float(base_input)
        if base_output and base_output > 0 and tier.get("output") is not None:
            out_m = float(tier["output"]) / float(base_output)
        return ("long_context", int(tier["threshold_tokens"]),
                in_m, out_m)

    low = str(model or "").strip().lower()
    for needle, thr, im, om in _LONG_CONTEXT_TIERS:
        if needle in low:
            if int(prompt_tokens or 0) > thr:
                return "long_context", thr, im, om
            return "standard", thr, 1.0, 1.0
    return "standard", 0, 1.0, 1.0

def resolve_billing_mode(cfg) -> str:
    """Resolve canonical billing mode: ``metered_api``, ``flat_rate_quota``, or ``local_gpu``."""
    raw = str(getattr(cfg, "billing_mode", "") or "").strip().lower()
    if raw in _FLAT_RATE_MODES:
        return BILLING_FLAT_RATE_QUOTA
    if raw == BILLING_LOCAL_GPU:
        return BILLING_LOCAL_GPU
    if raw == BILLING_METERED_API:
        return BILLING_METERED_API
    if _is_cfg_local(cfg):
        return BILLING_LOCAL_GPU
    return BILLING_METERED_API


def resolve_rates(
    cfg,
    *,
    wire_model: str = "",
    endpoint: str = "",
    prompt_tokens: int = 0,
) -> ResolvedRates:
    """Resolve scoped per-million-token rates and provenance for one call attempt."""
    now = time.time()
    model = str(wire_model or getattr(cfg, "model", "") or "").strip()
    ep = _normalize_endpoint(endpoint or str(getattr(cfg, "base_url", "") or ""))
    provider = str(getattr(cfg, "provider", "") or "").strip().lower() or "openai"
    is_local = _is_cfg_local(cfg)
    billing_mode = resolve_billing_mode(cfg)

    storage_rate: float | None = None
    storage_source = ""
    for _sk in ("price_cache_storage_per_mtok_hour", "price_storage_per_mtok_hour", "price_storage_per_mtok"):
        raw_s = getattr(cfg, _sk, None)
        if raw_s is None:
            continue
        # Scope storage pricing through the same model/profile scope rules as
        # token prices so a parent-model storage rate never leaks onto a
        # different wire model or derived role profile.
        sv, exp_s, src_s, inv_s = _extract_cfg_price(
            cfg, _sk, wire_model=model, is_local=is_local
        )
        if inv_s:
            storage_rate = None
            storage_source = "invalid_storage_price"
            break
        if exp_s and sv is not None:
            storage_rate = sv
            storage_source = src_s or "config"
            break

    p_in, exp_in, src_in, inv_in = _extract_cfg_price(
        cfg, "price_input_per_mtok", wire_model=model, is_local=is_local
    )
    p_out, exp_out, src_out, inv_out = _extract_cfg_price(
        cfg, "price_output_per_mtok", wire_model=model, is_local=is_local
    )
    p_cached, exp_cached, _src_cached, inv_cached = _extract_cfg_price(
        cfg, "price_cached_per_mtok", wire_model=model, is_local=is_local
    )
    p_write, exp_write, _src_write, inv_write = _extract_cfg_price(
        cfg, "price_cache_write_per_mtok", wire_model=model, is_local=is_local
    )

    # Explicit negative/NaN/inf prices are always invalid (unknown) even on
    # local endpoints, so strict mode refuses misconfigured negative rates.
    if inv_in or inv_out or inv_cached or inv_write:
        return ResolvedRates(
            model=model,
            endpoint=ep,
            provider=provider,
            billing_mode=billing_mode,
            price_status=PRICE_STATUS_UNKNOWN,
            input_per_mtok=None,
            output_per_mtok=None,
            cached_per_mtok=None,
            cache_write_per_mtok=None,
            rate_source="invalid_price",
            resolved_at=now,
            cache_storage_per_mtok_hour=storage_rate,
            storage_source=storage_source,
        )

    if billing_mode == BILLING_FLAT_RATE_QUOTA:
        return ResolvedRates(
            model=model,
            endpoint=ep,
            provider=provider,
            billing_mode=BILLING_FLAT_RATE_QUOTA,
            price_status=PRICE_STATUS_EXPLICIT_ZERO,
            input_per_mtok=0.0,
            output_per_mtok=0.0,
            cached_per_mtok=0.0,
            cache_write_per_mtok=0.0,
            rate_source="flat_rate_quota",
            resolved_at=now,
            cache_storage_per_mtok_hour=storage_rate,
            storage_source=storage_source,
        )

    if billing_mode == BILLING_LOCAL_GPU and not (exp_in or exp_out):
        return ResolvedRates(
            model=model,
            endpoint=ep,
            provider=provider,
            billing_mode=BILLING_LOCAL_GPU,
            price_status=PRICE_STATUS_EXPLICIT_ZERO,
            input_per_mtok=0.0,
            output_per_mtok=0.0,
            cached_per_mtok=0.0,
            cache_write_per_mtok=0.0,
            rate_source="local_gpu",
            resolved_at=now,
            cache_storage_per_mtok_hour=storage_rate,
            storage_source=storage_source,
        )

    # If the user explicitly configured per-token prices on a local endpoint
    # (e.g. local proxy or unit test pricing), honour them as metered pricing.
    if billing_mode == BILLING_LOCAL_GPU and (exp_in or exp_out):
        billing_mode = BILLING_METERED_API

    # WP-91004: enterprise providers never inherit direct-provider catalog or
    # discount pricing. Only explicit enterprise/regional config (or an
    # explicitly verified enterprise catalog entry) yields rates; otherwise the
    # quote stays unknown so strict ceilings refuse before egress.
    is_enterprise = False
    rate_source = src_in or src_out or ""
    try:
        from . import transport_enterprise as _te_rates
        is_enterprise = bool(_te_rates.is_enterprise_provider(cfg)
                             or _te_rates.is_enterprise_provider(provider))
    except Exception:
        is_enterprise = False
    if is_enterprise and p_in is None and p_out is None:
        ent = {}
        try:
            cat = getattr(cfg, "enterprise_pricing_catalog", None)
            ent = _te_rates.resolve_enterprise_pricing(
                cfg, provider=provider, model=model, endpoint=ep,
                catalog=cat if isinstance(cat, dict) else None)
        except Exception:
            ent = {}
        if ent.get("price_status") in ("known", "explicit_zero"):
            p_in = ent.get("input_per_mtok")
            p_out = ent.get("output_per_mtok")
            p_cached = ent.get("cached_per_mtok")
            p_write = ent.get("cache_write_per_mtok")
            rate_source = str(ent.get("rate_source") or "enterprise_config")
        else:
            return ResolvedRates(
                model=model,
                endpoint=ep,
                provider=provider,
                billing_mode=billing_mode,
                price_status=PRICE_STATUS_UNKNOWN,
                input_per_mtok=None,
                output_per_mtok=None,
                cached_per_mtok=None,
                cache_write_per_mtok=None,
                rate_source="enterprise_unknown",
                resolved_at=now,
                cache_storage_per_mtok_hour=storage_rate,
                storage_source=storage_source,
            )
    elif is_enterprise:
        rate_source = rate_source or "enterprise_config"

    if exp_in and p_out is None:
        p_out = 0.0
    if exp_out and p_in is None:
        p_in = 0.0

    rate_source = rate_source or src_in or src_out or ""

    # Fallback to offline model catalog / provider price table ONLY when
    # explicit scoped prices are absent (never for enterprise providers).
    catalog_meta: dict = {}
    if not is_enterprise and p_in is None and p_out is None:
        cat_in = cat_out = cat_cached = cat_write = None
        cat_source = ""
        try:
            from . import model_catalog
            meta = model_catalog.lookup_model_meta(
                str(getattr(cfg, "base_url", "") or ""),
                model,
                allow_fetch=False,
                cfg=cfg,
            )
            if isinstance(meta, dict) and meta:
                catalog_meta = meta
                ci = _finite_nonneg(meta.get("price_input_per_mtok"))
                co = _finite_nonneg(meta.get("price_output_per_mtok"))
                meta_status = str(
                    meta.get("pricing_status") or meta.get("rate_status")
                    or ""
                ).strip().lower()
                bad_status = meta_status in ("absent", "stale", "invalid",
                                             "unverified")
                verified_meta = (not bad_status) and (
                    meta_status == "verified" or meta.get("verified") is True)
                accept_catalog = False
                if bad_status:
                    ci = co = None
                elif verified_meta and ci is not None and co is not None:
                    # Verified explicit $0.00 is a real binding quote.
                    accept_catalog = True
                elif (ci is not None and ci > 0.0) or (
                        co is not None and co > 0.0):
                    accept_catalog = True
                if accept_catalog:
                    cat_in = ci if ci is not None else 0.0
                    cat_out = co if co is not None else 0.0
                    cc = _finite_nonneg(meta.get("price_cached_per_mtok"))
                    cw = _finite_nonneg(meta.get("price_cache_write_per_mtok"))
                    if cc is not None and (cc > 0.0 or "price_cached_per_mtok" in meta):
                        cat_cached = cc
                    if cw is not None and (cw > 0.0 or "price_cache_write_per_mtok" in meta):
                        cat_write = cw
                    meta_src = str(
                        meta.get("source") or meta.get("provenance") or ""
                    ).strip().lower()
                    if meta_src.startswith("signed"):
                        cat_source = "signed_catalog"
                    elif meta_src in ("offline-fallback", "offline",
                                      "builtin_estimate", "builtin"):
                        cat_source = "builtin_estimate"
                    else:
                        cat_source = "models_dev"
        except Exception:
            pass

        unverified_host = False
        if cat_in is None and cat_out is None:
            try:
                from . import providers as providers_mod
                if hasattr(providers_mod, "default_prices_with_meta"):
                    ptable, psrc, _pmeta = providers_mod.default_prices_with_meta(
                        str(getattr(cfg, "base_url", "") or ""), model
                    )
                else:
                    ptable = providers_mod.default_prices(
                        str(getattr(cfg, "base_url", "") or ""), model
                    )
                    psrc = "builtin" if ptable else ""
                if psrc == "unverified_host_estimate":
                    unverified_host = True
                elif isinstance(ptable, dict) and ptable:
                    ci = _finite_nonneg(ptable.get("price_input_per_mtok"))
                    co = _finite_nonneg(ptable.get("price_output_per_mtok"))
                    if (ci is not None and ci > 0.0) or (co is not None and co > 0.0):
                        cat_in = ci if ci is not None else 0.0
                        cat_out = co if co is not None else 0.0
                        cat_cached = _finite_nonneg(ptable.get("price_cached_per_mtok"))
                        cat_write = _finite_nonneg(ptable.get("price_cache_write_per_mtok"))
                        cat_source = ("builtin_estimate"
                                      if psrc in ("builtin", "builtin_estimate")
                                      else "models_dev")
            except Exception:
                pass
        if unverified_host:
            # WP-9806A: a per-host flagship guess is not model pricing. Keep
            # the tag for diagnostics, but expose no bound rates and mark the
            # quote unknown so strict cost caps always refuse it.
            return ResolvedRates(
                model=model,
                endpoint=ep,
                provider=provider,
                billing_mode=billing_mode,
                price_status=PRICE_STATUS_UNKNOWN,
                input_per_mtok=None,
                output_per_mtok=None,
                cached_per_mtok=None,
                cache_write_per_mtok=None,
                rate_source="unverified_host_estimate",
                resolved_at=now,
                cache_storage_per_mtok_hour=storage_rate,
                storage_source=storage_source,
            )

        if cat_in is not None or cat_out is not None:
            p_in = cat_in
            p_out = cat_out
            if not exp_cached and cat_cached is not None:
                p_cached = cat_cached
            if not exp_write and cat_write is not None:
                p_write = cat_write
            rate_source = cat_source or "models_dev"

    if p_in is None or p_out is None:
        return ResolvedRates(
            model=model,
            endpoint=ep,
            provider=provider,
            billing_mode=billing_mode,
            price_status=PRICE_STATUS_UNKNOWN,
            input_per_mtok=p_in,
            output_per_mtok=p_out,
            cached_per_mtok=p_cached,
            cache_write_per_mtok=p_write,
            rate_source="unknown",
            resolved_at=now,
            cache_storage_per_mtok_hour=storage_rate,
            storage_source=storage_source,
        )

    # Apply long-context pricing. Explicit cfg threshold/multipliers win;
    # otherwise signed/catalog absolute long-context tiers are consulted, and
    # the historical hardcoded multiplier table is only the final fallback.
    # Catalog-sourced tiers MUST NOT replace an explicit base price override
    # (price_input_per_mtok/price_output_per_mtok): explicit cfg prices keep
    # their own semantics (including the hardcoded Claude fallback), while an
    # explicitly configured threshold + multiplier still applies normally.
    explicit_thr = int(getattr(cfg, "price_long_context_threshold", 0) or 0)
    explicit_in_mult = float(
        getattr(cfg, "price_long_context_input_multiplier", 0.0) or 0.0)
    explicit_base_prices = bool(exp_in or exp_out)
    catalog_tier_meta: dict | None = (
        None if explicit_base_prices else catalog_meta)
    if catalog_tier_meta is not None and not catalog_meta \
            and not (explicit_thr > 0 and explicit_in_mult > 0.0):
        try:
            from . import model_catalog
            meta = model_catalog.lookup_model_meta(
                str(getattr(cfg, "base_url", "") or ""),
                model,
                allow_fetch=False,
                cfg=cfg,
            )
            if isinstance(meta, dict):
                catalog_meta = meta
                catalog_tier_meta = meta
        except Exception:
            catalog_meta = {}
            catalog_tier_meta = None
    ctx_tier, thr, in_mult, out_mult = _long_context_tier(
        cfg, model, prompt_tokens, catalog_tier_meta,
        base_input=p_in, base_output=p_out)
    if ctx_tier == "long_context":
        tier_abs, _lowest_thr = _select_catalog_long_context_tier(
            catalog_tier_meta, prompt_tokens)
        if not (explicit_thr > 0 and explicit_in_mult > 0.0) \
                and tier_abs is not None:
            if tier_abs.get("input") is not None:
                p_in = float(tier_abs["input"])
            if tier_abs.get("output") is not None:
                p_out = float(tier_abs["output"])
            if tier_abs.get("cache_read") is not None:
                p_cached = float(tier_abs["cache_read"])
            if tier_abs.get("cache_write") is not None:
                p_write = float(tier_abs["cache_write"])
        else:
            p_in = round(p_in * in_mult, 9)
            p_out = round(p_out * out_mult, 9)
            if p_cached is not None:
                p_cached = round(p_cached * in_mult, 9)
            if p_write is not None:
                p_write = round(p_write * in_mult, 9)

    price_status = (
        PRICE_STATUS_EXPLICIT_ZERO
        if (p_in == 0.0 and p_out == 0.0)
        else PRICE_STATUS_KNOWN
    )
    return ResolvedRates(
        model=model,
        endpoint=ep,
        provider=provider,
        billing_mode=billing_mode,
        price_status=price_status,
        input_per_mtok=p_in,
        output_per_mtok=p_out,
        cached_per_mtok=p_cached,
        cache_write_per_mtok=p_write,
        context_tier=ctx_tier,
        tier_threshold_tokens=thr,
        tier_input_multiplier=in_mult,
        tier_output_multiplier=out_mult,
        rate_source=rate_source or "config",
        resolved_at=now,
            cache_storage_per_mtok_hour=storage_rate,
            storage_source=storage_source,
    )


# ------------------------------------------- shared profile-rate resolver ---

RATE_SOURCE_EXPLICIT = "explicit"
RATE_SOURCE_PROVIDER = "provider"
RATE_SOURCE_SIGNED_CATALOG = "signed_catalog"
RATE_SOURCE_MODELS_DEV = "models_dev"
RATE_SOURCE_BUILTIN_ESTIMATE = "builtin_estimate"
RATE_SOURCE_UNKNOWN = "unknown"
RATE_SOURCE_VALUES = (
    RATE_SOURCE_EXPLICIT,
    RATE_SOURCE_PROVIDER,
    RATE_SOURCE_SIGNED_CATALOG,
    RATE_SOURCE_MODELS_DEV,
    RATE_SOURCE_BUILTIN_ESTIMATE,
    RATE_SOURCE_UNKNOWN,
)
_REASONING_PRICE_KEY = "price_reasoning_per_mtok"


def _profile_rate_cfg(cfg, profile_name: str):
    """A shallow copy of `cfg` with one profile's identity + price scope.

    Zero I/O, no policy resolution, no auto-fit: just enough for
    `resolve_rates()` to price that profile without letting the active
    profile's endpoint/model/price overrides leak across profiles.
    """
    import copy

    prof = str(profile_name or "").strip()
    if not prof:
        return cfg
    profiles = getattr(cfg, "profiles", None)
    if not isinstance(profiles, dict) or prof not in profiles:
        return cfg
    body = profiles.get(prof) or {}
    if not isinstance(body, dict):
        body = {}
    merged = dict(body)
    preset_tier = ""
    try:
        from . import config as config_mod
        merged, preset_tier = config_mod._apply_preset(
            prof, body, "rate summary")
    except Exception:
        preset_tier = ""

    new = copy.copy(cfg)
    new.sources = dict(getattr(cfg, "sources", {}) or {})
    new.profiles = profiles
    active = str(getattr(cfg, "active_profile", "") or "")

    for key in ("model", "base_url", "provider", "billing_mode",
                "thinking_level", "max_thinking_level", "disable_thinking"):
        if key in merged and merged.get(key) is not None:
            try:
                setattr(new, key, merged[key])
            except (AttributeError, TypeError, ValueError):
                pass
            new.sources[key] = f"profile '{prof}' (rate summary)"
        elif prof != active and key == "billing_mode" \
                and str(new.sources.get(key, "default")).startswith(
                    ("profile ", "role profile", "credential ")):
            try:
                setattr(new, key, "payg")
            except (AttributeError, TypeError, ValueError):
                pass
            new.sources[key] = "default"

    # `_apply_preset` consumes body["tier"] and returns it as the second tuple
    # item; keep that explicit tier (e.g. tier="hosted" on a loopback hosted
    # mock) so non-active profiles classify identically to the active one.
    tier = str(preset_tier or merged.get("tier") or "").strip().lower()
    if tier:
        try:
            new.tier = tier
            new.active_tier = tier
        except (AttributeError, TypeError, ValueError):
            pass
        try:
            new._hosted_server = tier == "hosted"
        except (AttributeError, TypeError, ValueError):
            pass
    elif prof != active:
        # Do not inherit another profile's explicit tier/hosted flag.
        try:
            new.active_tier = ""
            if str(new.sources.get("tier", "default")).startswith(
                    ("profile ", "role profile")):
                new.tier = ""
                new.sources["tier"] = "default"
            new._hosted_server = False
        except (AttributeError, TypeError, ValueError):
            pass
    try:
        new.active_profile = prof
    except (AttributeError, TypeError, ValueError):
        pass

    price_keys = list(_PRICE_KEYS) + [_REASONING_PRICE_KEY]
    for key in price_keys:
        if key in merged and merged.get(key) is not None:
            val = _finite_nonneg(merged.get(key))
            if val is not None:
                try:
                    setattr(new, key, val)
                except (AttributeError, TypeError, ValueError):
                    pass
                new.sources[key] = f"profile '{prof}' (explicit)"
                continue
        if prof == active:
            # cfg already carries the loader-resolved active profile fields.
            continue
        src = str(new.sources.get(key, "default") or "default")
        if (src.startswith("profile ") or src.startswith("role profile")
                or src.startswith("provider price table")
                or src == "local endpoint (no hosted billing)"):
            try:
                setattr(new, key, 0.0)
            except (AttributeError, TypeError, ValueError):
                pass
            new.sources[key] = "default"
    return new


def _summary_rate_source(raw_source: str, billing_mode: str,
                         rates: ResolvedRates) -> str:
    """Map billing.resolve_rates' raw source label to the public enum."""
    if billing_mode in (BILLING_LOCAL_GPU, BILLING_FLAT_RATE_QUOTA):
        return RATE_SOURCE_EXPLICIT
    s = str(raw_source or "").strip().lower()
    if not s or s == "unknown":
        return RATE_SOURCE_UNKNOWN
    # Explicit profile/config sources win FIRST: a profile name may legally
    # contain words like "unverified", "offline", "provider", "invalid" or
    # "signed", and its explicit override must still map to `explicit`.
    if (s.startswith(("profile '", "role profile ", "user config",
                      "project config", "--config", "env ", "gui ", "cli ",
                      "config"))
            or s in ("profile", "explicit", "config")
            or "(explicit)" in s):
        return RATE_SOURCE_EXPLICIT
    if s == "invalid_price" or "invalid" in s:
        return RATE_SOURCE_UNKNOWN
    if "unverified" in s or "host estimate" in s:
        return RATE_SOURCE_UNKNOWN
    if "signed" in s:
        return RATE_SOURCE_SIGNED_CATALOG
    if ("provider price table" in s or "provider_table" in s
            or "builtin" in s or "offline" in s):
        return RATE_SOURCE_BUILTIN_ESTIMATE
    if ("models.dev" in s or "models_dev" in s or "catalog" in s
            or "model_catalog" in s):
        return RATE_SOURCE_MODELS_DEV
    if s == "provider" or "provider" in s:
        return RATE_SOURCE_PROVIDER
    if any(tok in s for tok in ("profile", "config", "explicit", "user",
                                "project", "role", "gui", "cli", "env ")):
        return RATE_SOURCE_EXPLICIT
    if rates.price_status != PRICE_STATUS_UNKNOWN:
        return RATE_SOURCE_EXPLICIT
    return RATE_SOURCE_UNKNOWN


def resolve_profile_rate_summary(cfg, profile_name: str = "") -> dict[str, Any]:
    """Read-only resolved rates + provenance for one profile.

    Zero network I/O on render paths: uses :func:`resolve_rates` (which reads
    only the local models.dev cache) plus the bundled catalog/price-table
    metadata. Explicit ``0.0`` is a real rate and stays ``0.0``; ``None``
    means unset. A per-host flagship fallback (Tier 3 ``unverified_host_estimate``)
    is never exposed as a price: it returns ``rate_source="unknown"``,
    ``verified=False``, ``unknown=True`` and ``None`` rate fields.

    Local GPU/flat-rate profiles expose explicit zero rates with
    ``billing_mode`` naming the local/flat mode (``rate_source="explicit"``,
    ``verified=True``, ``unknown=False``).
    """
    prof = str(profile_name or "").strip()
    unknown_summary = {
        "input_per_mtok": None,
        "output_per_mtok": None,
        "cached_per_mtok": None,
        "cache_write_per_mtok": None,
        "reasoning_per_mtok": None,
        "billing_mode": "",
        "rate_source": RATE_SOURCE_UNKNOWN,
        "effective_date": "",
        "verified": False,
        "unknown": True,
    }
    if prof:
        profiles = getattr(cfg, "profiles", None)
        active = str(getattr(cfg, "active_profile", "") or "")
        if isinstance(profiles, dict) and prof not in profiles and prof != active:
            return unknown_summary
    try:
        eff = _profile_rate_cfg(cfg, prof) if prof else cfg
    except Exception:
        eff = cfg
    model = str(getattr(eff, "model", "") or "").strip()
    base_url = str(getattr(eff, "base_url", "") or "")
    try:
        rates = resolve_rates(eff, wire_model=model, endpoint=base_url)
    except Exception:
        return unknown_summary

    billing_mode = str(rates.billing_mode or "")
    mapped = _summary_rate_source(rates.rate_source, billing_mode, rates)
    if rates.price_status == PRICE_STATUS_UNKNOWN or mapped == RATE_SOURCE_UNKNOWN:
        out = dict(unknown_summary)
        out["billing_mode"] = billing_mode
        return out

    is_local_zero = billing_mode in (BILLING_LOCAL_GPU, BILLING_FLAT_RATE_QUOTA)
    if is_local_zero:
        inp = out_v = cached = write = 0.0
    else:
        inp = rates.input_per_mtok
        out_v = rates.output_per_mtok
        cached = rates.cached_per_mtok
        write = rates.cache_write_per_mtok

    reasoning: float | None = None
    if is_local_zero:
        reasoning = 0.0
    else:
        try:
            rv, rexp, _rsrc, _rinv = _extract_cfg_price(
                eff, _REASONING_PRICE_KEY, wire_model=model,
                is_local=billing_mode == BILLING_LOCAL_GPU)
            if rexp:
                reasoning = rv
        except Exception:
            reasoning = None
        if reasoning is None:
            try:
                from . import model_catalog
                meta = model_catalog.lookup_model_meta(
                    base_url, model, allow_fetch=False, cfg=eff)
                if isinstance(meta, dict) and meta:
                    reasoning = _finite_nonneg(
                        meta.get("price_reasoning_per_mtok"))
            except Exception:
                reasoning = None

    effective_date = ""
    if not is_local_zero:
        try:
            if mapped in (RATE_SOURCE_MODELS_DEV, RATE_SOURCE_SIGNED_CATALOG):
                from . import model_catalog
                meta = model_catalog.lookup_model_meta(
                    base_url, model, allow_fetch=False, cfg=eff)
                if isinstance(meta, dict):
                    effective_date = str(meta.get("effective_date") or "")
            elif mapped == RATE_SOURCE_BUILTIN_ESTIMATE:
                from . import model_catalog
                meta = model_catalog.lookup_model_meta(
                    base_url, model, allow_fetch=False, cfg=eff)
                if isinstance(meta, dict) and meta:
                    effective_date = str(meta.get("effective_date") or "")
                if not effective_date:
                    from . import providers as providers_mod
                    if hasattr(providers_mod, "model_price_effective_date"):
                        effective_date = providers_mod.model_price_effective_date(model)
                    else:
                        effective_date = providers_mod.BUILTIN_PRICE_EFFECTIVE_DATE
            else:
                effective_date = str(
                    getattr(eff, "price_effective_date", "") or "")
        except Exception:
            effective_date = ""

    verified = mapped in (
        RATE_SOURCE_EXPLICIT,
        RATE_SOURCE_PROVIDER,
        RATE_SOURCE_SIGNED_CATALOG,
        RATE_SOURCE_MODELS_DEV,
    )
    return {
        "input_per_mtok": inp,
        "output_per_mtok": out_v,
        "cached_per_mtok": cached,
        "cache_write_per_mtok": write,
        "reasoning_per_mtok": reasoning,
        "billing_mode": billing_mode,
        "rate_source": mapped,
        "effective_date": effective_date,
        "verified": bool(verified),
        "unknown": False,
    }


def _format_rate_number(value: Any) -> str:
    if value is None:
        return "?"
    try:
        n = float(value)
    except (TypeError, ValueError):
        return "?"
    if not math.isfinite(n):
        return "?"
    if n == 0.0:
        return "$0"
    if n >= 0.1:
        return f"${n:.2f}"
    text = f"{n:.4f}".rstrip("0").rstrip(".")
    return "$" + text


def format_rate_label(lang: str | None = None) -> str:
    """Localized `rates:` line prefix (English output stays `rates:`)."""
    try:
        from . import i18n
        code = i18n.normalize_lang(
            lang if lang is not None else i18n.get_current_lang())
        if code == "en":
            return "rates:"
        rendered = i18n.t("tui.rates.line", lang=code,
                          rates="\x00", source="")
        prefix = rendered.split("\x00", 1)[0].strip()
        return prefix or "rates:"
    except Exception:
        return "rates:"


def format_rate_summary(rates: Any, lang: str | None = None) -> str:
    """One-line rate summary for CLI/model-card rendering.

    English output is byte-identical to the historical plain-ASCII format.
    Other active languages use the existing `settings.rates.*` catalog keys.
    """
    try:
        from . import i18n
        code = i18n.normalize_lang(
            lang if lang is not None else i18n.get_current_lang())
    except Exception:
        code = "en"
    if not isinstance(rates, dict):
        if code == "en":
            return "Unknown / unverified"
        from . import i18n
        return i18n.t("settings.rates.unknown", lang=code)
    mode = str(rates.get("billing_mode") or "")
    source = str(rates.get("rate_source") or RATE_SOURCE_UNKNOWN)
    if code == "en":
        if mode == BILLING_LOCAL_GPU and rates.get("unknown") is not True:
            return ("$0 local (billing_mode=local_gpu, source=explicit, "
                    "verified)")
        if rates.get("unknown") is True or source == RATE_SOURCE_UNKNOWN:
            return "Unknown / unverified"
        inp = _format_rate_number(rates.get("input_per_mtok"))
        outp = _format_rate_number(rates.get("output_per_mtok"))
        text = f"{inp} in / {outp} out per Mtok"
        cached = rates.get("cached_per_mtok")
        if cached is not None:
            text += f", cached {_format_rate_number(cached)}"
        write = rates.get("cache_write_per_mtok")
        if write is not None:
            text += f", cache write {_format_rate_number(write)}"
        reasoning = rates.get("reasoning_per_mtok")
        if reasoning is not None:
            text += f", reasoning {_format_rate_number(reasoning)}"
        meta = [source]
        eff = str(rates.get("effective_date") or "").strip()
        if eff:
            meta.append("effective " + eff)
        meta.append("verified" if rates.get("verified") else "unverified")
        if mode:
            meta.append("billing_mode=" + mode)
        return text + " [" + ", ".join(meta) + "]"

    from . import i18n
    tr = lambda key, **kw: i18n.t(key, lang=code, **kw)  # noqa: E731
    if mode == BILLING_LOCAL_GPU and rates.get("unknown") is not True:
        return (
            f"{tr('settings.rates.local')} ("
            f"{tr('settings.rates.billing_mode', mode='local_gpu')}, "
            f"{tr('settings.rates.src.explicit')}, "
            f"{tr('settings.rates.verified')})")
    if rates.get("unknown") is True or source == RATE_SOURCE_UNKNOWN:
        return tr("settings.rates.unknown")
    inp = _format_rate_number(rates.get("input_per_mtok"))
    outp = _format_rate_number(rates.get("output_per_mtok"))
    parts = [tr("settings.rates.pill.in_out", inp=inp, out=outp)]
    cached = rates.get("cached_per_mtok")
    if cached is not None:
        parts.append(tr("settings.rates.pill.cached",
                        val=_format_rate_number(cached)))
    write = rates.get("cache_write_per_mtok")
    if write is not None:
        parts.append(tr("settings.rates.pill.cache_write",
                        val=_format_rate_number(write)))
    reasoning = rates.get("reasoning_per_mtok")
    if reasoning is not None:
        parts.append(tr("settings.rates.pill.reasoning",
                        val=_format_rate_number(reasoning)))
    text = ", ".join(parts)
    src_key = ("settings.rates.src." + source
               if source in RATE_SOURCE_VALUES else
               "settings.rates.src.unknown")
    meta = [tr(src_key)]
    eff = str(rates.get("effective_date") or "").strip()
    meta.append(tr("settings.rates.effective", date=eff) if eff
                else tr("settings.rates.effective_unknown"))
    meta.append(tr("settings.rates.verified") if rates.get("verified")
                else tr("settings.rates.unverified"))
    if mode:
        meta.append(tr("settings.rates.billing_mode", mode=mode))
    return text + " [" + ", ".join(meta) + "]"


# ------------------------------------------------------- payload estimation


def _default_estimate_tokens(text: str) -> int:
    """Advisory chars/4 heuristic only -- NEVER a proven token bound."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _utf8_len(text: Any) -> int:
    try:
        return len(str(text or "").encode("utf-8"))
    except Exception:
        return len(str(text or "").encode("utf-8", "replace"))


def _text_advisory_upper(text: str, est) -> tuple[int, int]:
    advisory = max(0, int(est(text) or 0)) if text else 0
    # A defensible universal upper bound for byte-level BPE tokenizers: every
    # emitted token consumes at least one UTF-8 byte. This covers multilingual
    # text and arbitrary Unicode where chars/4 can badly undercount.
    upper = max(advisory, _utf8_len(text)) if text else 0
    return advisory, upper


def _json_bytes_upper(obj: Any, est) -> tuple[int, int]:
    try:
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    except Exception:
        raw = str(obj)
    return _text_advisory_upper(raw, est)


def _parse_image_dimensions(data: bytes) -> tuple[int, int] | None:
    if not data:
        return None
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            w = int.from_bytes(data[16:20], "big")
            h = int.from_bytes(data[20:24], "big")
            return (w, h) if w > 0 and h > 0 else None
        if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
            w = int.from_bytes(data[6:8], "little")
            h = int.from_bytes(data[8:10], "little")
            return (w, h) if w > 0 and h > 0 else None
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
            chunk = data[12:16]
            if chunk == b"VP8X":
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return (w, h)
            if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
                w = int.from_bytes(data[26:28], "little") & 0x3FFF
                h = int.from_bytes(data[28:30], "little") & 0x3FFF
                return (w, h) if w and h else None
            if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
                bits = int.from_bytes(data[21:25], "little")
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return (w, h)
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                i += 2
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    continue
                if i + 2 > len(data):
                    break
                seglen = int.from_bytes(data[i:i + 2], "big")
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if i + 7 <= len(data):
                        h = int.from_bytes(data[i + 3:i + 5], "big")
                        w = int.from_bytes(data[i + 5:i + 7], "big")
                        return (w, h) if w and h else None
                    return None
                if seglen < 2:
                    break
                i += seglen
    except Exception:
        return None
    return None


def _iter_part_strings(obj: Any, keys: set[str], depth: int = 0):
    """Yield string values under attachment/data keys recursively."""
    if depth > 8:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in keys:
                if isinstance(v, str):
                    yield v
                elif isinstance(v, dict):
                    yield from _iter_part_strings(v, keys, depth + 1)
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str):
                            yield item
                        else:
                            yield from _iter_part_strings(item, keys, depth + 1)
            if isinstance(v, (dict, list)):
                yield from _iter_part_strings(v, keys, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, str):
                yield item
            else:
                yield from _iter_part_strings(item, keys, depth + 1)


def _decode_data_string(raw: str) -> bytes | None:
    if not isinstance(raw, str):
        return None
    txt = raw.strip()
    if not txt:
        return None
    low = txt.lower()
    if low.startswith(("http://", "https://", "gs://", "s3://", "file://")):
        return None
    if txt.startswith("data:"):
        if "," not in txt:
            return None
        head, payload = txt.split(",", 1)
        if ";base64" not in head.lower():
            return payload.encode("utf-8", "replace")
        txt = payload.strip()
    try:
        return base64.b64decode(txt, validate=False)
    except (binascii.Error, ValueError):
        try:
            return base64.b64decode(txt + "=" * (-len(txt) % 4))
        except Exception:
            return None


def _image_bytes_from_part(part: dict[str, Any]) -> bytes | None:
    try:
        data_keys = {
            "image_url", "image", "input_image", "source", "media", "inline_data",
            "inlinedata", "file_data", "filedata", "data", "bytes", "base64",
            "b64_json", "url", "fileuri", "file_uri",
        }
        for raw in _iter_part_strings(part, data_keys):
            payload = _decode_data_string(raw)
            if payload:
                return payload
    except Exception:
        return None
    return None


def _extract_part_mime(part: dict[str, Any]) -> str:
    """Return a lower-case MIME type declared anywhere in an attachment part."""
    def _walk(obj: Any, depth: int = 0) -> str:
        if depth > 8:
            return ""
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in ("media_type", "mime_type", "mimetype", "content_type", "contenttype"):
                    if isinstance(v, str) and v.strip():
                        return v.strip().lower()
                if kl in ("url", "fileuri", "file_uri", "image_url", "file_data", "filedata", "data", "source", "inline_data", "inlinedata", "media"):
                    if isinstance(v, str) and v.strip().lower().startswith("data:"):
                        head = v.strip()[5:].split(",", 1)[0]
                        mime = head.split(";", 1)[0].strip().lower()
                        if mime:
                            return mime
                    if isinstance(v, (dict, list)):
                        got = _walk(v, depth + 1)
                        if got:
                            return got
            # Nested data structures may carry a media type.
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    got = _walk(v, depth + 1)
                    if got:
                        return got
        elif isinstance(obj, list):
            for item in obj:
                got = _walk(item, depth + 1)
                if got:
                    return got
        return ""
    try:
        return _walk(part)
    except Exception:
        return ""


_ATTACHMENT_FIELD_KEYS = {
    "input_file", "file_data", "filedata", "fileuri", "file_uri", "file_id",
    "fileid", "media", "source", "inlinedata", "inline_data", "image_url",
    "image", "input_image", "document", "file", "pdf", "audio", "input_audio",
    "video", "data", "bytes", "base64", "b64_json", "url", "media_url",
    "media_data", "attachment", "attachments",
}
_IMAGE_PART_TYPES = {
    "image_url", "image", "input_image", "image_file", "image_file_data",
    "image_base64", "vision",
}
_ATTACHMENT_PART_TYPES = {
    "document", "file", "pdf", "attachment", "input_file", "file_data",
    "filedata", "media", "audio", "input_audio", "video",
}
_TEXT_PART_TYPES = {"text", "input_text", "output_text"}
_STRUCTURED_TEXT_PART_TYPES = {
    "tool_use", "tool_result", "thinking", "redacted_thinking", "reasoning",
    "json", "json_object", "message", "computer_call", "computer_call_output",
    "web_search_call", "file_search_call", "code_interpreter_call",
    "local_shell_call", "mcp_call",
}
_GEMINI_TOOL_PART_KEYS = {
    "functioncall", "function_call", "functionresponse", "function_response",
}
_SUPPORTED_IMAGE_MIMES = {
    "image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp",
}
_KNOWN_ATTACHMENT_MIMES = {
    "application/pdf", "text/plain", "text/csv", "text/markdown",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def _is_gemini_tool_part(part: dict[str, Any]) -> bool:
    if str(part.get("type") or "").strip():
        return False
    has_tool_key = False
    for k, v in part.items():
        kl = str(k).lower()
        if kl in _GEMINI_TOOL_PART_KEYS and isinstance(v, dict):
            has_tool_key = True
            continue
        if kl == "cache_control":
            continue
        if kl in _ATTACHMENT_FIELD_KEYS and v not in (None, "", [], {}):
            if not (isinstance(v, str) and not v.strip()):
                return False
    return has_tool_key


def _part_has_attachment_fields(part: dict[str, Any], depth: int = 0) -> bool:
    if depth > 8:
        return False
    if isinstance(part, dict):
        ptype = str(part.get("type") or "").strip().lower()
        if ptype in _STRUCTURED_TEXT_PART_TYPES:
            if ptype in ("tool_result", "message") and isinstance(part.get("content"), list):
                return _part_has_attachment_fields(part["content"], depth + 1)
            return False
        if _is_gemini_tool_part(part):
            for k, v in part.items():
                if str(k).lower() in ("functionresponse", "function_response") and isinstance(v, dict):
                    if isinstance(v.get("parts"), list):
                        return _part_has_attachment_fields(v["parts"], depth + 1)
            return False
        for k, v in part.items():
            kl = str(k).lower()
            if kl == "cache_control":
                continue
            if kl in _ATTACHMENT_FIELD_KEYS:
                if v is None:
                    continue
                if isinstance(v, str) and not v.strip():
                    continue
                if isinstance(v, (list, dict)) and not v:
                    continue
                return True
            if isinstance(v, (dict, list)) and kl not in ("parameters", "input_schema"):
                if _part_has_attachment_fields(v, depth + 1):
                    return True
    elif isinstance(part, list):
        return any(isinstance(x, dict) and _part_has_attachment_fields(x, depth + 1) for x in part)
    return False


def _find_explicit_token_bound(obj: Any, depth: int = 0) -> tuple[int | None, bool]:
    """Find an explicit token bound; return ``(value, invalid_bool_or_negative)``."""
    if depth > 8:
        return None, False
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in ("token_bound", "token_count", "tokens"):
                if v is None:
                    continue
                if isinstance(v, bool):
                    return None, True
                try:
                    n = int(v)
                except (TypeError, ValueError):
                    return None, True
                if n < 0:
                    return None, True
                return n, False
        for v in obj.values():
            if isinstance(v, (dict, list)):
                got, bad = _find_explicit_token_bound(v, depth + 1)
                if got is not None or bad:
                    return got, bad
    elif isinstance(obj, list):
        for item in obj:
            got, bad = _find_explicit_token_bound(item, depth + 1)
            if got is not None or bad:
                return got, bad
    return None, False


def _mime_supported_for_attachment(mime: str, ptype: str) -> bool:
    if not mime:
        return True
    if mime in _SUPPORTED_IMAGE_MIMES or mime in _KNOWN_ATTACHMENT_MIMES:
        return True
    if mime.startswith("audio/") and ptype in ("audio", "input_audio", "media", "file", "attachment"):
        return True
    if mime.startswith("video/") and ptype in ("video", "media", "file", "attachment"):
        return True
    if mime.startswith("text/") and ptype in ("document", "file", "attachment", "input_file"):
        return True
    return False


def _image_upper_bound_tokens(dimensions: tuple[int, int] | None, part: dict[str, Any]) -> int | None:
    explicit, invalid = _find_explicit_token_bound(part)
    if invalid:
        return None
    if explicit is not None:
        return explicit
    if dimensions is None:
        return None
    w, h = dimensions
    # Conservative provider-patch upper bound: one token per full 28x28 patch
    # (ceil) plus 64 framing tokens; never below the 1600 default image bound.
    tiles = ((w + 27) // 28) * ((h + 27) // 28)
    return max(_DEFAULT_IMAGE_TOKENS, tiles + 64)


def _count_content_bounds(content: Any, est_fn) -> dict[str, Any]:
    """Return advisory and proven-upper bounds for one content field."""
    out: dict[str, Any] = {
        "advisory_text": 0,
        "advisory_images": 0,
        "upper_text": 0,
        "upper_images": 0,
        "unknown": [],
        "proven": True,
    }
    if content is None:
        return out
    if isinstance(content, str):
        a, u = _text_advisory_upper(content, est_fn)
        out["advisory_text"] += a
        out["upper_text"] += u
        return out
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                a, u = _text_advisory_upper(part, est_fn)
                out["advisory_text"] += a
                out["upper_text"] += u
                continue
            if not isinstance(part, dict):
                a, u = _text_advisory_upper(str(part), est_fn)
                out["advisory_text"] += a
                out["upper_text"] += u
                continue
            ptype = str(part.get("type") or "").strip().lower()
            is_gemini_tool = _is_gemini_tool_part(part)
            if ptype in _STRUCTURED_TEXT_PART_TYPES or is_gemini_tool:
                if ptype in ("tool_result", "message") and isinstance(part.get("content"), list):
                    nested = _count_content_bounds(part["content"], est_fn)
                    out["advisory_text"] += int(nested["advisory_text"])
                    out["advisory_images"] += int(nested["advisory_images"])
                    out["upper_text"] += int(nested["upper_text"])
                    out["upper_images"] += int(nested["upper_images"])
                    if not nested["proven"]:
                        out["proven"] = False
                    out["unknown"].extend(nested["unknown"])
                    wrapper = {k: v for k, v in part.items() if k != "content"}
                    if wrapper:
                        a, u = _json_bytes_upper(wrapper, est_fn)
                        out["advisory_text"] += a
                        out["upper_text"] += u
                elif is_gemini_tool:
                    fn_resp_key = next(
                        (
                            k for k, v in part.items()
                            if str(k).lower() in ("functionresponse", "function_response")
                            and isinstance(v, dict)
                            and isinstance(v.get("parts"), list)
                        ),
                        None,
                    )
                    if fn_resp_key is not None:
                        nested = _count_content_bounds(part[fn_resp_key]["parts"], est_fn)
                        out["advisory_text"] += int(nested["advisory_text"])
                        out["advisory_images"] += int(nested["advisory_images"])
                        out["upper_text"] += int(nested["upper_text"])
                        out["upper_images"] += int(nested["upper_images"])
                        if not nested["proven"]:
                            out["proven"] = False
                        out["unknown"].extend(nested["unknown"])
                        wrapper = dict(part)
                        wrapper[fn_resp_key] = {
                            k: v for k, v in part[fn_resp_key].items() if k != "parts"
                        }
                        a, u = _json_bytes_upper(wrapper, est_fn)
                        out["advisory_text"] += a
                        out["upper_text"] += u
                    else:
                        a, u = _json_bytes_upper(part, est_fn)
                        out["advisory_text"] += a
                        out["upper_text"] += u
                else:
                    a, u = _json_bytes_upper(part, est_fn)
                    out["advisory_text"] += a
                    out["upper_text"] += u
                continue
            has_attach_fields = _part_has_attachment_fields(part)
            mime = _extract_part_mime(part)
            is_image = (
                ptype in _IMAGE_PART_TYPES
                or "image" in ptype
                or mime.startswith("image/")
                or any(str(k).lower() in ("image_url", "image", "input_image")
                       for k in part.keys())
            )
            text_val = part.get("text")
            is_attachment = (
                is_image
                or ptype in _ATTACHMENT_PART_TYPES
                or has_attach_fields
            )
            if not is_attachment:
                if isinstance(text_val, str):
                    a, u = _text_advisory_upper(text_val, est_fn)
                    out["advisory_text"] += a
                    out["upper_text"] += u
                else:
                    a, u = _json_bytes_upper(part, est_fn)
                    out["advisory_text"] += a
                    out["upper_text"] += u
                if (
                    ptype
                    and ptype not in _TEXT_PART_TYPES
                    and ptype not in _STRUCTURED_TEXT_PART_TYPES
                    and ptype not in _ATTACHMENT_PART_TYPES
                ):
                    out["proven"] = False
                    out["unknown"].append(f"attachment:unknown_type:{ptype}")
                continue

            # Always account for any text alongside binary/URI fields too.
            if isinstance(text_val, str):
                a, u = _text_advisory_upper(text_val, est_fn)
                out["advisory_text"] += a
                out["upper_text"] += u

            if is_image:
                out["advisory_images"] += _DEFAULT_IMAGE_TOKENS
                explicit, invalid_explicit = _find_explicit_token_bound(part)
                dims = _parse_image_dimensions(_image_bytes_from_part(part) or b"")
                supported_mime = not mime or mime in _SUPPORTED_IMAGE_MIMES
                if not supported_mime:
                    out["proven"] = False
                    out["unknown"].append(f"attachment:unsupported_mime:{mime}")
                if invalid_explicit:
                    out["proven"] = False
                    out["unknown"].append("attachment:invalid_bound")
                upper = _image_upper_bound_tokens(dims, part)
                if upper is None:
                    out["proven"] = False
                    out["unknown"].append("attachment:image_dimensions_unknown")
                else:
                    out["upper_images"] += int(upper)
                if not supported_mime and upper is not None:
                    # Still keep advisory estimate; proven flag remains false.
                    pass
                continue

            # Non-image attachment (binary/URI/document/audio/video/etc.).
            # Any part with binary/URI fields is inspected even when text exists.
            if ptype in _TEXT_PART_TYPES or not ptype:
                out["proven"] = False
                out["unknown"].append(f"attachment:unknown_type:{ptype or 'unknown'}")
                continue
            if ptype not in _ATTACHMENT_PART_TYPES:
                out["proven"] = False
                out["unknown"].append(f"attachment:unknown_type:{ptype}")
                continue
            if mime and not _mime_supported_for_attachment(mime, ptype):
                out["proven"] = False
                out["unknown"].append(f"attachment:unsupported_mime:{mime}")
                continue
            explicit, invalid_explicit = _find_explicit_token_bound(part)
            if invalid_explicit:
                out["proven"] = False
                out["unknown"].append("attachment:invalid_bound")
            elif explicit is not None:
                out["upper_text"] += explicit
                out["advisory_text"] += explicit
            else:
                out["proven"] = False
                out["unknown"].append(f"attachment:{ptype}_unknown")
        return out
    if isinstance(content, dict):
        if "parts" in content and isinstance(content["parts"], list):
            return _count_content_bounds(content["parts"], est_fn)
        # A content dict carrying binary/URI fields is an attachment even if
        # it also has a text key.
        if _part_has_attachment_fields(content):
            return _count_content_bounds([content], est_fn)
        a, u = _json_bytes_upper(content, est_fn)
        out["advisory_text"] += a
        out["upper_text"] += u
        return out
    a, u = _text_advisory_upper(str(content), est_fn)
    out["advisory_text"] += a
    out["upper_text"] += u
    return out


def _parse_token_bound(value: Any) -> tuple[int | None, bool]:
    """Parse a token bound, rejecting booleans and invalid/negative values."""
    if value is None:
        return None, False
    if isinstance(value, bool):
        return None, True
    if isinstance(value, int):
        try:
            n = value if type(value) is int else int.__int__(value)
        except (TypeError, ValueError):
            return None, True
    elif isinstance(value, float):
        try:
            f = value if type(value) is float else float.__float__(value)
        except (TypeError, ValueError):
            return None, True
        if not math.isfinite(f) or not f.is_integer():
            return None, True
        n = int(f)
    elif isinstance(value, str):
        try:
            s = value if type(value) is str else str.__str__(value)
            n = int(s)
        except (TypeError, ValueError):
            return None, True
    else:
        return None, True
    if n < 0:
        return None, True
    return n, False


_REASONING_WITHIN_OUTPUT_FAMILIES = ("deepseek", "glm-", "glm4", "glm5",
                                      "qwen")
_REASONING_SEPARATE_PROVIDERS = ("anthropic", "gemini", "google", "vertex",
                                "bedrock")


def _reasoning_billed_within_output_cap(
    *,
    model: str = "",
    provider: str = "",
    profile: str = "",
    endpoint: str = "",
    payload: Any = None,
) -> bool:
    """True for OpenAI-compatible reasoning profiles whose reasoning tokens
    are billed inside ``max_tokens`` (DeepSeek Flash, GLM-5.3 Flash, Qwen).

    Those providers accept ``reasoning_effort`` without a separate
    thinkingBudget field and count reasoning tokens within the output cap, so
    ``max_tokens`` is a valid upper bound instead of an unknown reasoning
    budget. Providers that bill reasoning separately (Anthropic/Gemini-style
    thinkingConfig/reasoning objects) stay conservative and return False.
    """
    if isinstance(payload, dict):
        gen = payload.get("generationConfig")
        if isinstance(gen, dict):
            tcfg = gen.get("thinkingConfig")
            if isinstance(tcfg, dict) and tcfg:
                # Gemini-style separate thinkingBudget stays conservative.
                return False
    prov = str(provider or "").strip().lower()
    if any(tok in prov for tok in _REASONING_SEPARATE_PROVIDERS):
        return False
    host = ""
    try:
        from urllib.parse import urlparse
        host = str(urlparse(str(endpoint or "")).hostname or "").lower()
    except Exception:
        host = ""
    if any(tok in host for tok in (
            "anthropic", "generativelanguage.googleapis", "aiplatform",
            "googleapis.com", "openai.azure")):
        return False
    texts = [str(model or "").strip().lower(),
             str(profile or "").strip().lower()]
    if any(family in text
           for text in texts
           for family in _REASONING_WITHIN_OUTPUT_FAMILIES):
        return True
    if any(tok in prov for tok in (
            "deepseek", "dashscope", "zhipu", "bigmodel", "qwen", "alibaba",
            "z-ai", "z.ai")):
        return True
    if any(tok in host for tok in (
            "api.deepseek.com", "dashscope", "aliyuncs.com", "bigmodel.cn",
            "z.ai", "zhipu")):
        return True
    return False


def _extract_reasoning_config(
    payload: dict[str, Any], *, effort: str = ""
) -> tuple[int, bool, int]:
    """Return ``(explicit_reasoning_budget_tokens, reasoning_requested, invalid)``."""
    budget = 0
    requested = False
    invalid = 0
    for key in ("reasoning", "thinking"):
        obj = payload.get(key)
        if isinstance(obj, dict):
            if obj:
                requested = True
            for k in ("max_tokens", "max_completion_tokens", "budget_tokens", "token_budget"):
                if k in obj and obj[k] is not None:
                    requested = True
                    n, bad = _parse_token_bound(obj[k])
                    if bad:
                        invalid += 1
                    elif n is not None:
                        budget = max(budget, n)
        elif isinstance(obj, (str, bool, int)):
            if obj not in (False, "", None):
                requested = True
                if isinstance(obj, bool):
                    invalid += 1
                elif isinstance(obj, int):
                    if obj < 0:
                        invalid += 1
                    else:
                        budget = max(budget, int(obj))
    for key in ("reasoning_effort", "effort"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip() and v.strip().lower() not in ("none", "off", "default"):
            requested = True
    # The explicit quote_attempt(effort=...) kwarg is checked identically to
    # payload["effort"] for unbounded reasoning.
    if isinstance(effort, str) and effort.strip() and effort.strip().lower() not in ("none", "off", "default"):
        requested = True
    gen_cfg = payload.get("generationConfig")
    if isinstance(gen_cfg, dict):
        tcfg = gen_cfg.get("thinkingConfig")
        if isinstance(tcfg, dict):
            if tcfg:
                requested = True
            if "thinkingBudget" in tcfg and tcfg.get("thinkingBudget") is not None:
                requested = True
                n, bad = _parse_token_bound(tcfg.get("thinkingBudget"))
                if bad:
                    invalid += 1
                elif n is not None:
                    budget = max(budget, n)
    return budget, requested, invalid


_TTL_UNIT_HOURS = {
    "s": Decimal("1") / Decimal("3600"),
    "m": Decimal("1") / Decimal("60"),
    "h": Decimal("1"),
    "d": Decimal("24"),
}


def _parse_ttl_hours(value: Any, *, bare_number_unit: str | None = "h") -> tuple[float | None, bool]:
    """Parse a TTL value with s/m/h/d units; return ``(hours, invalid)``."""
    if value is None:
        return None, False
    if isinstance(value, bool):
        return None, True
    if isinstance(value, (int, float)):
        try:
            if not math.isfinite(float(value)) or float(value) <= 0:
                return None, True
            if bare_number_unit is None:
                return None, True
            d = Decimal(str(value))
            unit = Decimal(_TTL_UNIT_HOURS.get(bare_number_unit, "1"))
            return float(d * unit), False
        except Exception:
            return None, True
    if isinstance(value, str):
        txt = value.strip().lower()
        m = re.match(r"^(\d+(?:\.\d+)?)\s*([smhd])$", txt)
        if not m:
            if bare_number_unit is not None and re.match(r"^\d+(?:\.\d+)?$", txt):
                num = Decimal(m.group(0) if m else txt)
                if num <= 0:
                    return None, True
                return float(num * Decimal(_TTL_UNIT_HOURS.get(bare_number_unit, "1"))), False
            return None, True
        num = Decimal(m.group(1))
        if num <= 0:
            return None, True
        return float(num * Decimal(_TTL_UNIT_HOURS[m.group(2)])), False
    return None, True


def _payload_cache_ttl_info(payload: dict[str, Any]) -> tuple[bool, float, bool]:
    """Detect cache markers/requests and conservative TTL; never assume 1h."""
    has_cache = False
    ttl_hours = 0.0
    ttl_unknown = False

    def _record_ttl(value: Any, source: str) -> None:
        nonlocal ttl_hours, ttl_unknown
        if source.endswith("_hours"):
            hours, bad = _parse_ttl_hours(value, bare_number_unit="h")
        elif source in ("ttl", "cache_control_ttl"):
            # cache_control TTL strings require an explicit unit.
            if isinstance(value, str):
                hours, bad = _parse_ttl_hours(value, bare_number_unit=None)
            else:
                hours, bad = _parse_ttl_hours(value, bare_number_unit="s")
        else:
            hours, bad = _parse_ttl_hours(value, bare_number_unit="h")
        if bad or hours is None or hours <= 0:
            ttl_unknown = True
        else:
            ttl_hours = max(ttl_hours, hours)

    def _scan(obj: Any, depth: int = 0) -> None:
        nonlocal has_cache, ttl_unknown
        if depth > 12:
            return
        if isinstance(obj, dict):
            if (
                "cache_control" in obj
                and obj.get("cache_control") is not None
                and obj.get("cache_control") is not False
            ):
                has_cache = True
                cc = obj.get("cache_control")
                if isinstance(cc, dict):
                    if "ttl" in cc and cc.get("ttl") is not None:
                        _record_ttl(cc.get("ttl"), "cache_control_ttl")
                    else:
                        # Missing provider-default TTL: no proven storage bound.
                        ttl_unknown = True
                else:
                    # Bare cache_control string/flag has no explicit TTL.
                    ttl_unknown = True
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in ("cache_ttl_hours", "cache_retention_hours", "storage_hours", "retention_hours"):
                    _record_ttl(v, "ttl_hours")
                elif kl in ("store_ttl", "storage_ttl", "cache_ttl", "retention_ttl"):
                    _record_ttl(v, "storage_ttl")
                if isinstance(v, (dict, list)):
                    _scan(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, (dict, list)):
                    _scan(item, depth + 1)

    _scan(payload)
    # TTLs inside a top-level storage descriptor object.
    for k, v in payload.items():
        if str(k).lower() in ("storage", "store") and isinstance(v, dict):
            for sk, sv in v.items():
                skl = str(sk).lower()
                if skl in ("ttl", "storage_ttl", "store_ttl", "hours", "storage_hours"):
                    _record_ttl(sv, "ttl_hours" if skl.endswith("hours") or skl == "hours" else "storage_ttl")
    return has_cache, ttl_hours, ttl_unknown


class _BillingCanonicalLimitExceeded(Exception):
    pass


def _exact_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value if type(value) is str else str.__str__(value)
    return str(value)


def _canonicalize_billing_containers(
    value: Any,
    *,
    max_depth: int = 64,
    max_nodes: int = 262_144,
    max_shared_nodes: int = 32_768,
    max_shared_chars: int = 16 * 1024 * 1024,
) -> tuple[Any, bool]:
    """Normalize containers to plain JSON types and flag non-canonical input.

    Defense-in-depth for direct billing callers: cycles, non-JSON values,
    non-string/duplicate keys, over-deep nesting, node ceilings,
    shared-reference expansion, and non-finite floats are flagged so strict
    quoting fails closed instead of silently undercounting.
    """
    active: set[int] = set()
    seen_containers: dict[int, Any] = {}
    seen_strings: dict[int, Any] = {}
    nodes = 0
    shared_nodes = 0
    shared_chars = 0
    invalid = False

    def _count_node(in_shared: bool) -> None:
        nonlocal nodes, shared_nodes
        nodes += 1
        if nodes > max_nodes:
            raise _BillingCanonicalLimitExceeded()
        if in_shared:
            shared_nodes += 1
            if shared_nodes > max_shared_nodes:
                raise _BillingCanonicalLimitExceeded()

    def _account_str(raw_obj: Any, s: str, in_shared: bool) -> None:
        nonlocal shared_chars
        if not s:
            return
        oid = id(raw_obj)
        previously_seen = oid in seen_strings
        if not previously_seen:
            seen_strings[oid] = raw_obj
        if in_shared or previously_seen:
            shared_chars += len(s)
            if shared_chars > max_shared_chars:
                raise _BillingCanonicalLimitExceeded()

    def _walk(val: Any, depth: int, in_shared: bool) -> Any:
        nonlocal invalid
        if val is None:
            _count_node(in_shared)
            return None
        if isinstance(val, bool):
            _count_node(in_shared)
            return bool(val)
        if isinstance(val, int):
            _count_node(in_shared)
            try:
                return val if type(val) is int else int.__int__(val)
            except Exception:
                invalid = True
                return 0
        if isinstance(val, float):
            _count_node(in_shared)
            try:
                f = val if type(val) is float else float.__float__(val)
            except Exception:
                invalid = True
                return 0.0
            if not math.isfinite(f):
                invalid = True
                return 0.0
            return f
        if isinstance(val, str):
            try:
                s = val if type(val) is str else str.__str__(val)
            except Exception:
                _count_node(in_shared)
                invalid = True
                return ""
            _account_str(val, s, in_shared)
            _count_node(in_shared)
            try:
                s.encode("utf-8")
            except UnicodeEncodeError:
                invalid = True
            return s
        if isinstance(val, Mapping):
            if depth >= max_depth:
                _count_node(in_shared)
                invalid = True
                return {}
            oid = id(val)
            if oid in active:
                _count_node(in_shared)
                invalid = True
                return {}
            child_shared = in_shared or (oid in seen_containers)
            seen_containers.setdefault(oid, val)
            _count_node(child_shared)
            active.add(oid)
            try:
                out: dict[str, Any] = {}
                for k, v in val.items():
                    if not isinstance(k, str):
                        _count_node(child_shared)
                        invalid = True
                        continue
                    try:
                        ks = k if type(k) is str else str.__str__(k)
                    except Exception:
                        _count_node(child_shared)
                        invalid = True
                        continue
                    _account_str(k, ks, child_shared)
                    try:
                        ks.encode("utf-8")
                    except UnicodeEncodeError:
                        invalid = True
                    if ks in out:
                        invalid = True
                    out[ks] = _walk(v, depth + 1, child_shared)
                return out
            except _BillingCanonicalLimitExceeded:
                raise
            except Exception:
                invalid = True
                return {}
            finally:
                active.remove(oid)
        if isinstance(val, (list, tuple)):
            if depth >= max_depth:
                _count_node(in_shared)
                invalid = True
                return []
            oid = id(val)
            if oid in active:
                _count_node(in_shared)
                invalid = True
                return []
            child_shared = in_shared or (oid in seen_containers)
            seen_containers.setdefault(oid, val)
            _count_node(child_shared)
            active.add(oid)
            try:
                return [
                    _walk(item, depth + 1, child_shared) for item in val
                ]
            except _BillingCanonicalLimitExceeded:
                raise
            except Exception:
                invalid = True
                return []
            finally:
                active.remove(oid)
        _count_node(in_shared)
        invalid = True
        return None

    try:
        try:
            canonical = _walk(value, 0, False)
        except (_BillingCanonicalLimitExceeded, RecursionError):
            invalid = True
            canonical = [] if isinstance(value, (list, tuple)) else {}
    finally:
        seen_containers.clear()
        seen_strings.clear()
    return canonical, invalid


def _prepare_billing_inputs(
    payload: Any, messages: Any,
) -> tuple[dict[str, Any], list[Any] | None, list[str], bool]:
    unknown: list[str] = []
    payload_is_dict = isinstance(payload, dict)
    if payload is not None and not payload_is_dict:
        unknown.append("payload:non_dict")
        canon_payload: dict[str, Any] = {}
    elif payload_is_dict:
        canon_payload, bad = _canonicalize_billing_containers(payload)
        if bad:
            unknown.append("payload:non_canonical")
    else:
        canon_payload = {}
    canon_messages: list[Any] | None = None
    if messages is not None:
        if isinstance(messages, (list, tuple)):
            canon_messages, mbad = _canonicalize_billing_containers(messages)
            if mbad:
                unknown.append("messages:non_canonical")
        else:
            canon_messages = None
            unknown.append("messages:non_canonical")
    return canon_payload, canon_messages, unknown, payload_is_dict


def estimate_payload_tokens(
    payload: dict[str, Any] | None,
    *,
    messages: list[dict] | None = None,
    max_tokens: int = 0,
    estimate_fn=None,
    effort: str = "",
    proven_input_bound: int | None = None,
    input_token_bound: int | None = None,
    proven_input_tokens: int | None = None,
    model: str = "",
    provider: str = "",
    profile: str = "",
    endpoint: str = "",
    reasoning_within_output_cap: bool | None = None,
) -> dict[str, Any]:
    """Estimate token/tool/image/schema bounds of a rendered payload.

    ``input_tokens`` remains the advisory chars-per-token estimate for legacy
    callers. ``upper_bound_input_tokens`` is a defensible upper bound (UTF-8
    bytes, conservative framing, proven attachment dimensions); ``None`` when
    any component is unknown. Strict limits must only use the proven bound.
    """
    canon_payload, canon_messages, initial_unknown, _payload_is_dict = (
        _prepare_billing_inputs(payload, messages))
    return _estimate_canonical_payload_tokens(
        canon_payload,
        messages=canon_messages,
        initial_unknown=initial_unknown,
        max_tokens=max_tokens,
        estimate_fn=estimate_fn,
        effort=_exact_str(effort),
        proven_input_bound=proven_input_bound,
        input_token_bound=input_token_bound,
        proven_input_tokens=proven_input_tokens,
        model=model,
        provider=provider,
        profile=profile,
        endpoint=endpoint,
        reasoning_within_output_cap=reasoning_within_output_cap,
    )


def _estimate_canonical_payload_tokens(
    payload: dict[str, Any],
    *,
    messages: list[Any] | None = None,
    initial_unknown: tuple[str, ...] | list[str] = (),
    max_tokens: int = 0,
    estimate_fn=None,
    effort: str = "",
    proven_input_bound: int | None = None,
    input_token_bound: int | None = None,
    proven_input_tokens: int | None = None,
    model: str = "",
    provider: str = "",
    profile: str = "",
    endpoint: str = "",
    reasoning_within_output_cap: bool | None = None,
) -> dict[str, Any]:
    est = estimate_fn or _default_estimate_tokens

    msg_tokens = 0
    image_tokens = 0
    tool_tokens = 0
    schema_tokens = 0
    provider_tool_usd = 0.0
    cache_storage_usd = 0.0
    bound_msg = 0
    bound_images = 0
    bound_tools = 0
    bound_schemas = 0
    unknown_components: list[str] = []

    explicit_bound_val: int | None = None
    explicit_bound_bad = False
    for _candidate in (proven_input_bound, input_token_bound, proven_input_tokens):
        if _candidate is None:
            continue
        n, bad = _parse_token_bound(_candidate)
        if bad:
            explicit_bound_bad = True
        elif n is not None:
            explicit_bound_val = n
        break
    if explicit_bound_bad:
        unknown_components.append("input:invalid_proven_bound")

    # Messages / system / contents / input across all 4 wire formats.
    for key in ("system", "systemInstruction"):
        if payload.get(key):
            b = _count_content_bounds(payload[key], est)
            msg_tokens += int(b["advisory_text"])
            image_tokens += int(b["advisory_images"])
            bound_msg += int(b["upper_text"])
            bound_images += int(b["upper_images"])
            unknown_components.extend(b["unknown"])
    if isinstance(payload.get("instructions"), str):
        a, u = _text_advisory_upper(payload["instructions"], est)
        msg_tokens += a
        bound_msg += u

    wire_msgs = (
        payload.get("messages")
        or payload.get("contents")
        or payload.get("input")
        or messages
        or []
    )
    if isinstance(wire_msgs, str):
        a, u = _text_advisory_upper(wire_msgs, est)
        msg_tokens += a
        bound_msg += u
    elif isinstance(wire_msgs, list):
        for m in wire_msgs:
            msg_tokens += 4  # legacy advisory framing
            if isinstance(m, dict):
                item_type = str(m.get("type") or "").strip().lower()
                role = str(m.get("role") or m.get("type") or "")
                bound_msg += 8 + _utf8_len(role)
                handled: set[str] = {"role", "type"}
                if "content" in m:
                    handled.add("content")
                    b = _count_content_bounds(m["content"], est)
                    msg_tokens += int(b["advisory_text"])
                    image_tokens += int(b["advisory_images"])
                    bound_msg += int(b["upper_text"])
                    bound_images += int(b["upper_images"])
                    unknown_components.extend(b["unknown"])
                elif "parts" in m:
                    handled.add("parts")
                    b = _count_content_bounds(m["parts"], est)
                    msg_tokens += int(b["advisory_text"])
                    image_tokens += int(b["advisory_images"])
                    bound_msg += int(b["upper_text"])
                    bound_images += int(b["upper_images"])
                    unknown_components.extend(b["unknown"])
                if m.get("tool_calls"):
                    handled.add("tool_calls")
                    a, u = _json_bytes_upper(m["tool_calls"], est)
                    msg_tokens += a
                    bound_msg += u
                # Responses API / server-side item types: count arguments,
                # names, outputs and all unrecognized residual fields.
                if item_type == "function_call":
                    handled.update({"name", "arguments"})
                    for field in ("name", "arguments"):
                        if field in m and m[field] is not None:
                            v = m[field]
                            if isinstance(v, str):
                                a, u = _text_advisory_upper(v, est)
                            else:
                                a, u = _json_bytes_upper(v, est)
                            msg_tokens += a
                            bound_msg += u
                elif item_type == "function_call_output":
                    handled.add("output")
                    if "output" in m and m["output"] is not None:
                        v = m["output"]
                        if isinstance(v, str):
                            a, u = _text_advisory_upper(v, est)
                        else:
                            a, u = _json_bytes_upper(v, est)
                        msg_tokens += a
                        bound_msg += u
                residual = {k: v for k, v in m.items() if k not in handled}
                if residual:
                    a, u = _json_bytes_upper(residual, est)
                    msg_tokens += a
                    bound_msg += u
            else:
                a, u = _text_advisory_upper(str(m), est)
                msg_tokens += a
                bound_msg += 8 + u
    elif wire_msgs:
        b = _count_content_bounds(wire_msgs, est)
        msg_tokens += int(b["advisory_text"])
        image_tokens += int(b["advisory_images"])
        bound_msg += int(b["upper_text"])
        bound_images += int(b["upper_images"])
        unknown_components.extend(b["unknown"])

    # Tools (OpenAI, Anthropic, Gemini, Responses) + billable provider tools.
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        a, u = _json_bytes_upper(tools, est)
        tool_tokens += a
        bound_tools += u + 8 * len(tools)
        recognized_tool_types = {"function", "custom", "local", "tool"}
        recognized_tool_keys = {
            "function", "name", "input_schema", "parameters",
            "functiondeclarations", "function_declarations",
        }
        for tool in tools:
            if not isinstance(tool, dict):
                unknown_components.append("tool:unknown")
                continue
            ttype = str(tool.get("type") or "").strip().lower()
            matched_provider_key = False
            for k, v in tool.items():
                kl = str(k).lower()
                if kl != ttype and kl in _PROVIDER_TOOL_UPPER_USD and v is not None and v is not False:
                    provider_tool_usd += _PROVIDER_TOOL_UPPER_USD[kl]
                    matched_provider_key = True
            if ttype in _PROVIDER_TOOL_UPPER_USD:
                provider_tool_usd += _PROVIDER_TOOL_UPPER_USD[ttype]
            elif not ttype:
                if not matched_provider_key and not any(
                    str(k).lower() in recognized_tool_keys for k in tool
                ):
                    unknown_components.append("tool:unknown")
            elif ttype not in recognized_tool_types:
                unknown_components.append("tool:unknown")
    elif tools:
        unknown_components.append("tool:unknown")
        a, u = _json_bytes_upper(tools, est)
        tool_tokens += a
        bound_tools += u

    # Schemas (response_format, text.format, generationConfig.responseSchema).
    for schema_obj in (
        payload.get("response_format"),
        (payload.get("text") or {}).get("format")
        if isinstance(payload.get("text"), dict)
        else None,
        (payload.get("generationConfig") or {}).get("responseSchema")
        if isinstance(payload.get("generationConfig"), dict)
        else None,
        payload.get("json_schema"),
    ):
        if schema_obj:
            a, u = _json_bytes_upper(schema_obj, est)
            schema_tokens += a
            bound_schemas += u + 8

    # Output + reasoning upper bound from rendered payload.
    out_cap = 0
    out_invalid = False
    for key in ("max_completion_tokens", "max_tokens", "max_output_tokens"):
        if key in payload:
            if payload[key] is None:
                out_invalid = True
            else:
                n, bad = _parse_token_bound(payload[key])
                if bad:
                    out_invalid = True
                elif n is not None:
                    out_cap = max(out_cap, n)
    gen_cfg = payload.get("generationConfig")
    if "generationConfig" in payload and not isinstance(
            payload.get("generationConfig"), dict):
        out_invalid = True
        gen_cfg = None
    if isinstance(gen_cfg, dict) and "maxOutputTokens" in gen_cfg:
        if gen_cfg["maxOutputTokens"] is None:
            out_invalid = True
        else:
            n, bad = _parse_token_bound(gen_cfg["maxOutputTokens"])
            if bad:
                out_invalid = True
            elif n is not None:
                out_cap = max(out_cap, n)
    if isinstance(max_tokens, bool):
        out_invalid = True
    else:
        skip_absent_empty_kwarg = False
        if isinstance(max_tokens, str):
            try:
                mt_str = (max_tokens if type(max_tokens) is str
                          else str.__str__(max_tokens))
            except Exception:
                mt_str = None
            if mt_str == "":
                skip_absent_empty_kwarg = True
        if not skip_absent_empty_kwarg:
            n, bad = _parse_token_bound(max_tokens)
            if bad:
                out_invalid = True
            elif n is not None and out_cap <= 0:
                out_cap = n

    # Completion multiplicity priced by every provider field that requests N
    # completions; invalid/zero counts make the output bound unknown.
    valid_counts: list[int] = []
    for key in ("n", "best_of", "num_completions", "num_generations"):
        if key in payload:
            if payload[key] is None:
                out_invalid = True
            else:
                count, bad = _parse_token_bound(payload[key])
                if bad or count is None or count <= 0:
                    out_invalid = True
                else:
                    valid_counts.append(count)
    if isinstance(gen_cfg, dict) and "candidateCount" in gen_cfg:
        if gen_cfg["candidateCount"] is None:
            out_invalid = True
        else:
            count, bad = _parse_token_bound(gen_cfg["candidateCount"])
            if bad or count is None or count <= 0:
                out_invalid = True
            else:
                valid_counts.append(count)
    completion_multiplier = max([1, *valid_counts])

    reasoning_budget, reasoning_requested, reasoning_invalid = _extract_reasoning_config(
        payload, effort=effort
    )
    if reasoning_within_output_cap is None:
        within_cap = _reasoning_billed_within_output_cap(
            model=str(model or payload.get("model") or ""),
            provider=provider,
            profile=profile,
            endpoint=endpoint,
            payload=payload,
        )
    else:
        within_cap = bool(reasoning_within_output_cap)
    within_cap_bounded = bool(
        within_cap and reasoning_requested and reasoning_budget <= 0
        and out_cap > 0)
    if out_invalid or reasoning_invalid:
        unknown_components.append("output:invalid_bound")
    if (reasoning_requested and reasoning_budget <= 0
            and not within_cap_bounded):
        unknown_components.append("reasoning:budget_unknown")
    if out_cap <= 0:
        unknown_components.append("output:unbounded")
        bound_output = 0
    elif within_cap_bounded:
        # OpenAI-compatible reasoning models (DeepSeek Flash / GLM-5.3 Flash /
        # Qwen) bill reasoning tokens INSIDE max_tokens; the output cap is the
        # valid upper bound, never out_cap + reasoning (which double-counts).
        bound_output = out_cap * completion_multiplier
    else:
        # Conservative: reasoning budget is ADDED to the output cap in case a
        # provider bills it outside max_tokens (prevents under-reservation),
        # then multiplied by every requested completion.
        bound_output = (
            out_cap + max(0, reasoning_budget)) * completion_multiplier
    reasoning_bound = reasoning_budget if reasoning_budget > 0 else (bound_output if reasoning_requested else 0)

    # Gemini thinkingBudget compatibility for legacy max_output_tokens display.
    legacy_out_cap = out_cap
    if isinstance(gen_cfg, dict):
        tcfg = gen_cfg.get("thinkingConfig")
        if isinstance(tcfg, dict) and tcfg.get("thinkingBudget") is not None:
            tb_val, tb_bad = _parse_token_bound(tcfg.get("thinkingBudget"))
            if not tb_bad and tb_val is not None:
                if tb_val > 0 and legacy_out_cap > 0 and tb_val > legacy_out_cap:
                    legacy_out_cap = tb_val
    legacy_out_cap = legacy_out_cap * completion_multiplier

    has_cache_markers, cache_ttl_hours, cache_ttl_unknown = _payload_cache_ttl_info(payload)
    storage_requested = bool(payload.get("store") is True or payload.get("storage"))
    if storage_requested or has_cache_markers:
        if cache_ttl_unknown or cache_ttl_hours <= 0:
            cache_ttl_unknown = True
            unknown_components.append("storage:ttl_unknown")

    # Server-side continuation / cached-content references cannot be bounded
    # locally unless the caller supplies an explicit proven input bound.
    if payload.get("previous_response_id") not in (None, "", False):
        unknown_components.append("continuation:previous_response_id")
    if payload.get("cachedContent") not in (None, "", False) or payload.get("cached_content") not in (None, "", False):
        unknown_components.append("cache_ref:cachedContent")
    gen_cfg = payload.get("generationConfig")
    if isinstance(gen_cfg, dict) and gen_cfg.get("cachedContent") not in (None, "", False):
        unknown_components.append("cache_ref:cachedContent")

    # Hash of rendered payload structure/size (no raw prompt stored).
    try:
        raw_bytes = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    except Exception:
        raw_bytes = repr(payload).encode("utf-8", "replace")
    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]

    advisory_input = max(0, msg_tokens + image_tokens + tool_tokens + schema_tokens)
    fallback_input = max(0, bound_msg + bound_images + bound_tools + bound_schemas)
    proven_input = max(0, bound_msg + bound_images + bound_tools + bound_schemas)
    if explicit_bound_val is not None and not explicit_bound_bad:
        proven_input = max(proven_input, explicit_bound_val)
        unknown_components = [
            u for u in unknown_components
            if not u.startswith((
                "attachment:", "continuation:", "cache_ref:", "messages:",
                "tools:", "schemas:", "input:",
            ))
        ]
    # Structural canonicalization failures are never resolvable by an
    # explicit input bound; prepend them after explicit-bound filtering.
    unknown_components = [*initial_unknown, *unknown_components]
    # Deduplicate unknown component labels deterministically.
    unknown_components = list(dict.fromkeys(unknown_components))
    input_token_unknown = [
        u for u in unknown_components
        if u.startswith((
            "attachment:", "messages:", "tools:", "schemas:", "continuation:",
            "cache_ref:", "input:", "payload:",
        ))
    ]
    input_confidence = (
        COUNT_UNKNOWN if input_token_unknown else COUNT_DEFENSIBLE_UPPER_BOUND
    )
    count_confidence = (
        COUNT_UNKNOWN
        if (unknown_components or out_invalid or reasoning_invalid)
        else COUNT_DEFENSIBLE_UPPER_BOUND
    )
    return {
        "input_tokens": advisory_input,
        "message_tokens": msg_tokens,
        "tool_tokens": tool_tokens,
        "image_tokens": image_tokens,
        "schema_tokens": schema_tokens,
        "max_output_tokens": max(0, bound_output if bound_output > 0 else legacy_out_cap),
        "provider_tool_usd": round(provider_tool_usd, 6),
        "cache_storage_usd": round(cache_storage_usd, 6),
        "payload_digest": digest,
        # WP-9611 strict counting fields
        "advisory_input_tokens": advisory_input,
        "upper_bound_input_tokens": proven_input if input_confidence != COUNT_UNKNOWN else None,
        "fallback_upper_bound_input_tokens": fallback_input,
        "bound_message_tokens": bound_msg,
        "bound_tool_tokens": bound_tools,
        "bound_image_tokens": bound_images,
        "bound_schema_tokens": bound_schemas,
        "bound_output_tokens": bound_output,
        "completion_multiplier": completion_multiplier,
        "reasoning_bound_tokens": reasoning_bound,
        "reasoning_requested": reasoning_requested,
        "output_cap_tokens": out_cap,
        "count_confidence": count_confidence,
        "input_confidence": input_confidence,
        "unknown_components": unknown_components,
        "has_cache_markers": has_cache_markers,
        "cache_ttl_hours": cache_ttl_hours,
        "cache_ttl_unknown": cache_ttl_unknown,
        "storage_requested": storage_requested,
        "components": {
            "messages": {"advisory_tokens": msg_tokens, "upper_bound_tokens": bound_msg, "confidence": COUNT_DEFENSIBLE_UPPER_BOUND},
            "tools": {"advisory_tokens": tool_tokens, "upper_bound_tokens": bound_tools, "confidence": COUNT_DEFENSIBLE_UPPER_BOUND},
            "schemas": {"advisory_tokens": schema_tokens, "upper_bound_tokens": bound_schemas, "confidence": COUNT_DEFENSIBLE_UPPER_BOUND},
            "images": {"advisory_tokens": image_tokens, "upper_bound_tokens": bound_images if not any(u.startswith("attachment:") for u in unknown_components) else None, "confidence": COUNT_UNKNOWN if any(u.startswith("attachment:") for u in unknown_components) else COUNT_DEFENSIBLE_UPPER_BOUND},
            "output": {"advisory_tokens": legacy_out_cap, "upper_bound_tokens": bound_output, "confidence": COUNT_UNKNOWN if out_cap <= 0 or out_invalid else COUNT_DEFENSIBLE_UPPER_BOUND},
            "reasoning": {"advisory_tokens": reasoning_bound, "upper_bound_tokens": reasoning_bound if reasoning_bound > 0 else (bound_output if reasoning_requested else 0), "confidence": COUNT_UNKNOWN if reasoning_invalid or (reasoning_requested and bound_output <= 0) else COUNT_DEFENSIBLE_UPPER_BOUND},
        },
    }


def _is_dashscope_qwen_route(rates, cfg, model: str = "",
                             endpoint: str = "") -> bool:
    """True when this call routes to Alibaba DashScope / Qwen."""
    provider_texts = [
        str(getattr(rates, "provider", "") or ""),
        str(getattr(cfg, "provider", "") or ""),
    ]
    joined = " ".join(provider_texts).lower()
    if any(tok in joined for tok in ("qwen", "dashscope", "alibaba")):
        return True
    urls = [
        str(getattr(rates, "endpoint", "") or ""),
        str(endpoint or ""),
        str(getattr(cfg, "base_url", "") or ""),
    ]
    for url in urls:
        try:
            from urllib.parse import urlparse
            host = str(urlparse(url).hostname or "").lower()
        except Exception:
            host = str(url or "").lower()
        if "dashscope" in host or host == "aliyuncs.com" \
                or host.endswith(".aliyuncs.com"):
            return True
    return False


def quote_attempt(
    cfg,
    *,
    payload: dict[str, Any] | None = None,
    messages: list[dict] | None = None,
    max_tokens: int = 0,
    wire_model: str = "",
    endpoint: str = "",
    effort: str = "",
    service_tier: str = "",
    root_task_id: str = "",
    child_id: str = "",
    attempt_id: str = "",
    request_id: str = "",
    estimate_fn=None,
    project_id: str = "",
    role: str = "",
    client_id: str = "",
    scheduled_task_id: str = "",
    retry_of: str = "",
    attempt_index: int = 1,
    proven_input_bound: int | None = None,
    input_token_bound: int | None = None,
    proven_input_tokens: int | None = None,
    # WP-9619 durable attempt identity (all optional, legacy-compatible).
    upstream: str = "",
    session_id: str = "",
    parent_task_id: str = "",
    campaign_id: str = "",
    actor: str = "",
    model_version: str = "",
) -> Quote:
    """Create an immutable per-attempt :class:`Quote` from the complete rendered payload.

    The reservation uses a defensible upper bound (UTF-8 bytes for text/tools/
    schemas, conservative attachment bounds, output+reasoning, storage), never
    the advisory chars/4 heuristic. Any unproven component marks the quote
    ``count_confidence='unknown'`` so strict mode refuses before dispatch.
    """
    child_id, role = current_child_attribution(
        cfg, child_id=child_id, role=role)
    now = time.time()
    canon_payload, canon_messages, initial_unknown, payload_is_dict = (
        _prepare_billing_inputs(payload, messages))
    wire_model_clean = _exact_str(wire_model).strip()
    effort_clean = _exact_str(effort)
    service_tier_clean = _exact_str(service_tier)
    cfg_model_clean = _exact_str(getattr(cfg, "model", "") or "").strip()
    payload_has_model = payload_is_dict and "model" in canon_payload
    payload_model = canon_payload.get("model") if payload_has_model else None
    payload_model_text = (
        payload_model.strip() if isinstance(payload_model, str) else ""
    )
    model = wire_model_clean or payload_model_text or cfg_model_clean
    cfg_profile = _exact_str(
        getattr(cfg, "active_profile", "") or "").strip()
    cfg_provider = _exact_str(getattr(cfg, "provider", "") or "").strip()
    est = _estimate_canonical_payload_tokens(
        canon_payload,
        messages=canon_messages,
        initial_unknown=initial_unknown,
        max_tokens=max_tokens,
        estimate_fn=estimate_fn,
        effort=effort_clean,
        proven_input_bound=proven_input_bound,
        input_token_bound=input_token_bound,
        proven_input_tokens=proven_input_tokens,
        model=model,
        provider=cfg_provider,
        profile=cfg_profile,
        endpoint=endpoint or str(getattr(cfg, "base_url", "") or ""),
    )

    input_upper = est["upper_bound_input_tokens"]
    proven_input_tokens = int(input_upper) if input_upper is not None else int(est["fallback_upper_bound_input_tokens"])
    pricing_prompt_tokens = max(int(est["input_tokens"]), proven_input_tokens)
    rates = resolve_rates(
        cfg,
        wire_model=model,
        endpoint=endpoint,
        prompt_tokens=pricing_prompt_tokens,
    )

    bound_output_tokens = int(est["bound_output_tokens"] or 0)
    if bound_output_tokens <= 0:
        bound_output_tokens = int(est["max_output_tokens"] or 0)

    # Storage: explicit priced TTL bound when configured; otherwise unbounded
    # provider-side storage is unknown exposure (strict mode refuses).
    storage_unknown = False
    storage_bound = Decimal("0")
    storage_bound_usd = 0.0
    storage_needed = bool(est.get("storage_requested") or est.get("has_cache_markers"))
    ttl_hours = Decimal(str(est.get("cache_ttl_hours") or 0))
    ttl_unknown = bool(est.get("cache_ttl_unknown"))
    # DashScope/Qwen explicit prompt caching carries $0/hour storage (unlike
    # Gemini's per-hour storage). It is provable either from a priced cache
    # write or from an explicitly configured $0 storage rate (which hosted
    # imports now persist); an unpriced profile keeps storage:unknown so
    # strict mode still refuses an unbounded storage exposure.
    dashscope_zero_storage = bool(
        est.get("has_cache_markers")
        and not est.get("storage_requested")
        and rates.storage_source != "invalid_storage_price"
        and (rates.cache_write_per_mtok is not None
             or (rates.cache_storage_per_mtok_hour is not None
                 and float(rates.cache_storage_per_mtok_hour) == 0.0
                 and rates.storage_source != ""))
        and _is_dashscope_qwen_route(rates, cfg, model=model,
                                     endpoint=endpoint)
    )
    if rates.storage_source == "invalid_storage_price":
        storage_unknown = True
    elif dashscope_zero_storage:
        storage_unknown = False
        storage_bound = Decimal("0")
        storage_bound_usd = 0.0
    elif rates.cache_storage_per_mtok_hour is not None:
        srate = to_decimal(rates.cache_storage_per_mtok_hour) or Decimal("0")
        if storage_needed and (ttl_unknown or ttl_hours <= 0):
            # Never silently assume a 1h TTL: without an explicit parsed TTL
            # storage exposure is unknown unless caller removes storage need.
            storage_unknown = True
        elif srate > 0 and ttl_hours > 0 and proven_input_tokens > 0:
            storage_bound = (Decimal(proven_input_tokens) * srate * ttl_hours) / MILLION
            storage_bound_usd = float(_ceil_micro_usd(storage_bound))
    elif storage_needed:
        # Provider-side storage/beyond-standard charges cannot be proven zero
        # unless an explicit storage price (including explicit 0) is configured.
        storage_unknown = True

    unknown_components = [
        u for u in est["unknown_components"]
        if not (dashscope_zero_storage and str(u).startswith("storage:"))
    ]
    if storage_unknown:
        unknown_components.append("storage:unknown")
    if payload_has_model and not isinstance(payload_model, str):
        unknown_components.append("model:wire_mismatch")
    elif (wire_model_clean and payload_model_text
          and payload_model_text.lower() != wire_model_clean.lower()):
        unknown_components.append("model:wire_mismatch")
    unknown_components = list(dict.fromkeys(unknown_components))

    upper_bound: float | None
    defensible_upper: float | None = None
    upper_bound_proven = False
    if rates.billing_mode != BILLING_METERED_API:
        upper_bound = 0.0
        defensible_upper = 0.0
        upper_bound_proven = True
    elif rates.price_status == PRICE_STATUS_UNKNOWN or rates.input_per_mtok is None or rates.output_per_mtok is None:
        upper_bound = None
    elif bound_output_tokens <= 0:
        upper_bound = None
    else:
        # Conservative worst-case input rate (Decimal, no binary float drift).
        p_in_d = to_decimal(rates.input_per_mtok) or Decimal("0")
        p_out_d = to_decimal(rates.output_per_mtok) or Decimal("0")
        in_rates = [p_in_d]
        if rates.cache_write_per_mtok is not None:
            in_rates.append(to_decimal(rates.cache_write_per_mtok) or Decimal("0"))
        if rates.cached_per_mtok is not None:
            in_rates.append(to_decimal(rates.cached_per_mtok) or Decimal("0"))
        worst_in = max(in_rates)
        tool_usd_d = to_decimal(est["provider_tool_usd"]) or Decimal("0")
        # Provider tool bounds in the table are liability upper bounds; unknown
        # provider tools were flagged in unknown_components above.
        exact_bound = (
            Decimal(proven_input_tokens) * worst_in
            + Decimal(bound_output_tokens) * p_out_d
        ) / MILLION + tool_usd_d + storage_bound
        rounded = _ceil_micro_usd(exact_bound)
        upper_bound = float(rounded)
        if not unknown_components:
            defensible_upper = upper_bound
            upper_bound_proven = True

    count_confidence = COUNT_UNKNOWN if unknown_components else COUNT_DEFENSIBLE_UPPER_BOUND
    if not unknown_components and upper_bound is not None and upper_bound_proven:
        count_confidence = COUNT_DEFENSIBLE_UPPER_BOUND

    return Quote(
        quote_id=f"qt_{uuid.uuid4().hex[:16]}",
        attempt_id=attempt_id or f"att_{uuid.uuid4().hex[:16]}",
        request_id=request_id or f"req_{uuid.uuid4().hex[:16]}",
        root_task_id=root_task_id or "",
        child_id=child_id or "",
        model=rates.model,
        endpoint=rates.endpoint,
        provider=rates.provider,
        billing_mode=rates.billing_mode,
        effort=effort_clean,
        service_tier=(
            service_tier_clean
            or (_exact_str(
                canon_payload.get("service_tier")
                if payload_is_dict else "") or "")
            or "standard"
        ),
        context_tier=rates.context_tier,
        rate_source=rates.rate_source,
        currency=rates.currency,
        rate_version=rates.rate_version,
        quoted_at=now,
        price_status=rates.price_status,
        input_per_mtok=rates.input_per_mtok,
        output_per_mtok=rates.output_per_mtok,
        cached_per_mtok=rates.cached_per_mtok,
        cache_write_per_mtok=rates.cache_write_per_mtok,
        estimated_input_tokens=est["input_tokens"],
        max_output_tokens=bound_output_tokens,
        tool_tokens=est["tool_tokens"],
        image_tokens=est["image_tokens"],
        schema_tokens=est["schema_tokens"],
        provider_tool_usd=est["provider_tool_usd"],
        cache_storage_usd=storage_bound_usd,
        upper_bound_usd=upper_bound,
        payload_digest=est["payload_digest"],
        count_confidence=count_confidence,
        upper_bound_proven=upper_bound_proven,
        defensible_upper_bound_usd=defensible_upper,
        bound_input_tokens=proven_input_tokens,
        bound_output_tokens=bound_output_tokens,
        reasoning_bound_tokens=int(est["reasoning_bound_tokens"] or 0),
        storage_bound_usd=storage_bound_usd,
        unknown_components=tuple(unknown_components),
        project_id=str(project_id or ""),
        role=str(role or ""),
        client_id=str(client_id or ""),
        scheduled_task_id=str(scheduled_task_id or ""),
        retry_of=str(retry_of or ""),
        attempt_index=int(attempt_index or 1),
        upstream=str(upstream or ""),
        session_id=str(session_id or ""),
        parent_task_id=str(parent_task_id or ""),
        campaign_id=str(campaign_id or ""),
        actor=str(actor or ""),
        model_version=str(model_version or ""),
    )


def usage_component_field(
    usage: dict[str, Any] | None, *keys: str
) -> tuple[bool, int | None]:
    """Return ``(field_present, valid_nonnegative_int_or_none)`` for usage.

    Explicit zero is a valid provider-reported count; absence, ``None``,
    booleans, negative/non-integral numbers and unparseable values are not.
    The first key present decides the result (malformed values are never
    silently replaced by a different alias).
    """
    if not isinstance(usage, dict):
        return False, None
    for key in keys:
        if key not in usage:
            continue
        value = usage.get(key)
        if value is None or isinstance(value, bool):
            return True, None
        if isinstance(value, int):
            return True, value if value >= 0 else None
        if isinstance(value, float):
            if not math.isfinite(value) or value < 0 or not value.is_integer():
                return True, None
            return True, int(value)
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return True, None
            try:
                n = int(raw)
            except (TypeError, ValueError):
                return True, None
            return True, n if n >= 0 else None
        try:
            n = int(value)
        except (TypeError, ValueError, OverflowError):
            return True, None
        return True, n if n >= 0 else None
    return False, None


# ------------------------------------------------- WP-9619 normalized evidence

_USAGE_ALIAS_GROUPS: dict[str, tuple[str, ...]] = {
    # OpenAI-compatible: prompt_tokens includes cached_tokens (subset);
    # completion_tokens includes reasoning tokens (subset).
    "prompt": ("prompt_tokens", "input_tokens"),
    "completion": ("completion_tokens", "output_tokens"),
    "cached": (
        "cached_tokens",
        "prompt_cache_hit_tokens",
        "cache_read_input_tokens",
        "cache_read_tokens",
    ),
    "cache_write": (
        "cache_creation_input_tokens",
        "cache_write_tokens",
        "cache_creation_tokens",
    ),
    "reasoning": ("reasoning_tokens",),
    "total": ("total_tokens", "totalTokenCount"),
}

_GEMINI_USAGE_KEYS: dict[str, str] = {
    "prompt": "promptTokenCount",
    "completion": "candidatesTokenCount",
    "cached": "cachedContentTokenCount",
    "total": "totalTokenCount",
    "reasoning": "thoughtsTokenCount",
}


def _provider_family(provider: Any, endpoint: Any = "") -> str:
    """Classify provider semantics for usage normalization (hint only)."""
    text = f"{provider or ''} {endpoint or ''}".lower()
    if "anthropic" in text or "claude" in text:
        return "anthropic"
    if "gemini" in text or "generativelanguage" in text:
        return "gemini"
    return "openai"


def _detect_usage_shape(
    usage: Mapping[str, Any] | None, *, provider: Any = "", endpoint: Any = ""
) -> str:
    """Decide normalization semantics from the keys actually present.

    The billing layer receives transport-normalized usage: ``prompt_tokens``
    style keys always mean the OpenAI-compatible subset shape (cached and
    cache-write tokens are subsets of prompt), even when the provider label
    says anthropic/gemini. Native Anthropic/Gemini key sets are only used
    when no normalized keys are present.
    """
    if isinstance(usage, Mapping):
        if any(k in usage for k in (
            "prompt_tokens", "completion_tokens", "cached_tokens",
            "cache_write_tokens",
        )):
            return "openai"
        if any(k in usage for k in (
            "promptTokenCount", "candidatesTokenCount", "totalTokenCount",
            "cachedContentTokenCount",
        )):
            return "gemini"
        if any(k in usage for k in (
            "input_tokens", "output_tokens", "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )):
            return "anthropic"
    return _provider_family(provider, endpoint)


def _evidence_field(
    usage: Mapping[str, Any],
    keys: tuple[str, ...],
    *,
    inclusion: str,
    nested: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One component record: nullable value, presence, provenance, validity."""
    record: dict[str, Any] = {
        "value": None,
        "present": False,
        "valid": False,
        "provenance": PROVENANCE_UNKNOWN,
        "unit": "tokens",
        "inclusion": inclusion,
        "aliases": list(keys),
        "conflict": False,
    }
    sources: list[Mapping[str, Any]] = []
    if isinstance(usage, Mapping):
        sources.append(usage)
    if isinstance(nested, Mapping):
        sources.append(nested)
    values: list[int | None] = []
    present = False
    for src in sources:
        for key in keys:
            if key not in src:
                continue
            present = True
            _p, val = usage_component_field(src, key)
            values.append(val)
    record["present"] = present
    valid_values = [v for v in values if v is not None]
    invalid_present = present and len(valid_values) != len(values)
    distinct = set(valid_values)
    if present and not invalid_present and len(distinct) <= 1:
        record["value"] = valid_values[0] if valid_values else None
        record["valid"] = True
        record["provenance"] = PROVENANCE_PROVIDER_REPORTED
    elif len(distinct) > 1:
        # Conflicting aliases with different valid values: reject the
        # component rather than silently picking one.
        record["valid"] = False
        record["conflict"] = True
        record["provenance"] = PROVENANCE_UNKNOWN
    else:
        # Present but malformed/negative/fractional/nonfinite/None.
        record["valid"] = False
        record["provenance"] = PROVENANCE_UNKNOWN
    return record


def normalize_usage_evidence(
    usage: dict[str, Any] | None,
    *,
    provider: Any = "",
    endpoint: Any = "",
) -> dict[str, Any]:
    """Normalize provider usage into WP-9619 field-level evidence.

    Preserves each field's nullable value, presence, provenance, validity,
    unit and inclusion relationship. Provider-native semantics:

    - cached prompt and reasoning-in-output are subsets of prompt/completion;
    - Anthropic ``input_tokens`` is additive with separately reported
      ``cache_read_input_tokens``/``cache_creation_input_tokens``;
    - Gemini candidate/thought components normalize once (thoughts are a
      subset of candidates; cached content a subset of prompt);
    - a total-only response establishes a total, never its components;
    - impossible overlaps, conflicting aliases, malformed, negative,
      fractional and nonfinite counts are rejected; explicit zero is valid.
    """
    usage = usage if isinstance(usage, dict) else {}
    family = _detect_usage_shape(
        usage, provider=provider, endpoint=endpoint)
    components: dict[str, dict[str, Any]] = {}

    if family == "gemini":
        prompt_rec = _evidence_field(
            usage, (_GEMINI_USAGE_KEYS["prompt"],),
            inclusion=INCLUSION_STANDALONE)
        completion_rec = _evidence_field(
            usage, (_GEMINI_USAGE_KEYS["completion"],),
            inclusion=INCLUSION_STANDALONE)
        cached_rec = _evidence_field(
            usage, (_GEMINI_USAGE_KEYS["cached"],),
            inclusion=INCLUSION_SUBSET_OF_PROMPT)
        reasoning_rec = _evidence_field(
            usage, (_GEMINI_USAGE_KEYS["reasoning"],),
            inclusion=INCLUSION_SUBSET_OF_OUTPUT)
        total_rec = _evidence_field(
            usage, (_GEMINI_USAGE_KEYS["total"],), inclusion=INCLUSION_TOTAL)
        write_rec = {
            "value": None, "present": False, "valid": False,
            "provenance": PROVENANCE_UNKNOWN, "unit": "tokens",
            "inclusion": INCLUSION_ADDITIVE,
            "aliases": ["cache_write_tokens"], "conflict": False,
        }
    elif family == "anthropic":
        prompt_rec = _evidence_field(
            usage, ("input_tokens",), inclusion=INCLUSION_STANDALONE)
        completion_rec = _evidence_field(
            usage, ("output_tokens", "completion_tokens"),
            inclusion=INCLUSION_STANDALONE)
        cached_rec = _evidence_field(
            usage, ("cache_read_input_tokens",),
            inclusion=INCLUSION_ADDITIVE)
        write_rec = _evidence_field(
            usage, ("cache_creation_input_tokens",),
            inclusion=INCLUSION_ADDITIVE)
        total_rec = _evidence_field(usage, (), inclusion=INCLUSION_TOTAL)
        reasoning_rec = _evidence_field(
            usage, ("reasoning_tokens",), inclusion=INCLUSION_SUBSET_OF_OUTPUT)
    else:
        prompt_rec = _evidence_field(
            usage, _USAGE_ALIAS_GROUPS["prompt"],
            inclusion=INCLUSION_STANDALONE)
        completion_rec = _evidence_field(
            usage, _USAGE_ALIAS_GROUPS["completion"],
            inclusion=INCLUSION_STANDALONE)
        _nested_details = usage.get("prompt_tokens_details")
        if not isinstance(_nested_details, dict):
            _nested_details = usage.get("input_tokens_details")
        cached_rec = _evidence_field(
            usage, _USAGE_ALIAS_GROUPS["cached"],
            inclusion=INCLUSION_SUBSET_OF_PROMPT,
            nested=_nested_details if isinstance(_nested_details, dict) else None)
        write_rec = _evidence_field(
            usage, _USAGE_ALIAS_GROUPS["cache_write"],
            inclusion=INCLUSION_SUBSET_OF_PROMPT,
            nested=_nested_details if isinstance(_nested_details, dict) else None)
        total_rec = _evidence_field(
            usage, _USAGE_ALIAS_GROUPS["total"], inclusion=INCLUSION_TOTAL)
        details = usage.get("completion_tokens_details")
        reasoning_rec = _evidence_field(
            usage, _USAGE_ALIAS_GROUPS["reasoning"],
            inclusion=INCLUSION_SUBSET_OF_OUTPUT,
            nested=details if isinstance(details, dict) else None)

    components["fresh_input"] = prompt_rec if family == "anthropic" else {
        **prompt_rec, "inclusion": INCLUSION_STANDALONE}
    components["cached_input"] = cached_rec
    components["cache_write"] = write_rec
    components["output"] = completion_rec
    components["reasoning"] = reasoning_rec
    if family == "gemini":
        # Gemini candidate/thought components normalize once with the same
        # additive semantics as the accepted transport normalization:
        # completion = candidatesTokenCount + thoughtsTokenCount, with
        # thoughts recorded as reasoning. Never double-counted afterwards.
        components["reasoning"]["inclusion"] = INCLUSION_ADDITIVE
    components["provider_total"] = total_rec

    # Resolve fresh input for subset-style providers: prompt includes cached
    # and cache-write tokens, so fresh = prompt - cached - write when all
    # three are valid; otherwise fresh input stays unknown (never derived
    # from a total).
    checks: dict[str, Any] = {
        "impossible_overlap": False,
        "overlap_cause": "",
        "total_consistent": None,
        "conflicting_aliases": [],
        "rejected_components": [],
        "cache_write_unreported": False,
        "malformed_components": [],
    }
    prompt_val = prompt_rec["value"] if prompt_rec["valid"] else None
    if family == "anthropic":
        # Anthropic input_tokens excludes cache fields: additive.
        fresh_val = prompt_val
    else:
        cached_val = cached_rec["value"] if cached_rec["valid"] else None
        write_val = write_rec["value"] if write_rec["valid"] else None
        if prompt_val is not None:
            if cached_val is not None:
                # Cached prompt is a subset; unreported cache writes count
                # as zero for arithmetic (conservative fresh upper bound)
                # while the evidence records the gap.
                write_use = write_val if write_val is not None else 0
                sub = cached_val + write_use
                if sub > prompt_val:
                    checks["impossible_overlap"] = True
                    checks["overlap_cause"] = "cached_subset_exceeds_prompt"
                    fresh_val = None
                else:
                    fresh_val = prompt_val - sub
                if write_val is None:
                    checks["cache_write_unreported"] = True
            else:
                # The cached subset is missing: fresh input stays unknown.
                fresh_val = None
        else:
            fresh_val = None
    components["fresh_input"]["value"] = fresh_val
    if fresh_val is None and prompt_rec["present"] and prompt_rec["valid"]:
        components["fresh_input"]["provenance"] = PROVENANCE_UNKNOWN
        components["fresh_input"]["valid"] = False

    # Gemini: fold thoughts into the output component exactly once
    # (additive, matching the transport contract) before overlap checks.
    out_val = completion_rec["value"] if completion_rec["valid"] else None
    if family == "gemini" and out_val is not None:
        thought_val = reasoning_rec["value"] if reasoning_rec["valid"] else None
        components["output"]["value"] = out_val + (thought_val or 0)
        out_val = components["output"]["value"]

    # Reasoning must be a subset of output when both are valid (subset-style
    # providers only; Gemini thoughts are additive and already folded in).
    reason_val = reasoning_rec["value"] if reasoning_rec["valid"] else None
    if (family != "gemini" and out_val is not None
            and reason_val is not None and reason_val > out_val):
        checks["impossible_overlap"] = True
        if not checks["overlap_cause"]:
            checks["overlap_cause"] = "reasoning_exceeds_output"
        components["reasoning"]["valid"] = False
        components["reasoning"]["value"] = None
        checks["rejected_components"].append("reasoning")

    # Total consistency: a reported total is checked against components but
    # never used to derive them.
    total_val = total_rec["value"] if total_rec["valid"] else None
    if total_val is not None and family == "anthropic":
        parts = [prompt_val, cached_rec["value"] if cached_rec["valid"] else None,
                 write_rec["value"] if write_rec["valid"] else None, out_val]
        if all(p is not None for p in parts):
            checks["total_consistent"] = total_val == sum(parts)  # type: ignore[arg-type]
    elif total_val is not None and prompt_val is not None and out_val is not None:
        checks["total_consistent"] = total_val == prompt_val + out_val
        if not checks["total_consistent"]:
            # A provider total may exclude reasoning tokens that the
            # normalized completion folded in (e.g. Gemini thoughts):
            # exact agreement under either interpretation is consistent.
            reason_folded = reasoning_rec["value"] if reasoning_rec["valid"] else None
            if (reason_folded is not None
                    and total_val == prompt_val + out_val - reason_folded):
                checks["total_consistent"] = True
    if total_val is not None and (prompt_val is None or out_val is None):
        # Total-only usage establishes the total, never its components.
        checks["total_only"] = True
    else:
        checks["total_only"] = False

    for name, rec in components.items():
        if rec.get("conflict"):
            checks["conflicting_aliases"].append(name)
        if rec["present"] and not rec["valid"] and name not in checks["rejected_components"]:
            checks["rejected_components"].append(name)

    # Present-but-invalid provider payload fields (negative, fractional,
    # nonfinite, malformed, conflicting): callers must refuse to treat these
    # as complete/exact evidence. Derived ``fresh_input`` gaps are not
    # payload malformations and are deliberately excluded here.
    _underlying_records = {
        "prompt": prompt_rec,
        "completion": completion_rec,
        "cached": cached_rec,
        "cache_write": write_rec,
        "reasoning": reasoning_rec,
        "total": total_rec,
    }
    for _name, _rec in _underlying_records.items():
        if _rec["present"] and not _rec["valid"]:
            checks["malformed_components"].append(_name)

    reported = [
        name for name, rec in components.items()
        if rec["valid"] and rec["value"] is not None
    ]
    status = "complete"
    if not reported:
        status = "missing"
    elif len(reported) < len(components) and any(
        rec["present"] for rec in components.values()
    ):
        status = "partial"
    return {
        "schema": USAGE_EVIDENCE_SCHEMA,
        "provider_family": family,
        "components": components,
        "checks": checks,
        "status": status,
        "reported_components": reported,
    }


def _stream_usage_numbers(usage: Mapping[str, Any]) -> dict[str, int]:
    """Extract additive usage counts from one streamed usage frame.

    Only valid non-negative counts are published; malformed values are left
    out so the caller can fall back to the raw final frame and let normal
    evidence validation reject them.
    """
    aliases = {
        "prompt": ("prompt_tokens", "input_tokens", "promptTokenCount"),
        "completion": ("completion_tokens", "output_tokens",
                       "candidatesTokenCount"),
        "cached": ("cached_tokens", "prompt_cache_hit_tokens",
                   "cache_read_input_tokens", "cache_read_tokens",
                   "cachedContentTokenCount"),
        "cache_write": ("cache_creation_input_tokens", "cache_write_tokens",
                        "cache_creation_tokens"),
        "reasoning": ("reasoning_tokens", "thoughtsTokenCount"),
        "total": ("total_tokens", "totalTokenCount"),
    }
    nested = {
        "cached": (("prompt_tokens_details", "input_tokens_details"),
                   ("cached_tokens", "cache_read_input_tokens")),
        "cache_write": (("prompt_tokens_details", "input_tokens_details"),
                        ("cache_creation_tokens", "cache_creation_input_tokens",
                         "cache_write_tokens")),
        "reasoning": (("completion_tokens_details",
                       "output_tokens_details"), ("reasoning_tokens",)),
    }
    out: dict[str, int] = {}
    for name, keys in aliases.items():
        present, value = usage_component_field(usage, *keys)
        if present and value is None:
            return {}
        values: list[int] = []
        if value is not None:
            values.append(value)
        if name in nested and isinstance(usage, Mapping):
            nkeys_containers, nkeys = nested[name]
            for nkey in nkeys_containers:
                details = usage.get(nkey)
                if isinstance(details, Mapping):
                    npresent, nvalue = usage_component_field(
                        dict(details), *nkeys)
                    if npresent and nvalue is None:
                        return {}
                    if nvalue is not None:
                        values.append(nvalue)
        if values:
            out[name] = max(values)
    return out


def merge_stream_usage_frames(
    frames: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> tuple[dict[str, Any], str]:
    """Combine streamed provider usage frames into one settled usage dict.

    Cumulative snapshots (including duplicate final frames) are monotonically
    non-decreasing and resolve to the last snapshot. Incremental delta frames
    (where an earlier component decreases, e.g. prompt counted first and
    completion later) are summed for additive counts; subset detail counts
    (cached/reasoning/cache-write) are taken once at their max so a repeated
    detail copy cannot be double-booked. Returns ``(usage, style)`` where style
    is ``"none"``, ``"cumulative"`` or ``"delta"``.
    """
    clean = [dict(f) for f in (frames or ()) if isinstance(f, Mapping) and f]
    if not clean:
        return {}, "none"
    if len(clean) == 1:
        return clean[0], "cumulative"
    numbers = [_stream_usage_numbers(f) for f in clean]
    delta = False
    prev: dict[str, int] | None = None
    for nums in numbers:
        if not nums:
            # Malformed/unknown frame: keep the raw last frame so normal
            # validation decides its status.
            return clean[-1], "cumulative"
        if prev is not None:
            for key in ("prompt", "completion"):
                if (key in prev and key in nums and nums[key] < prev[key]):
                    delta = True
                    break
        if delta:
            break
        prev = nums
    if not delta:
        return clean[-1], "cumulative"
    merged: dict[str, Any] = {}
    prompt_sum = sum(nums.get("prompt", 0) for nums in numbers)
    completion_sum = sum(nums.get("completion", 0) for nums in numbers)
    if any("prompt" in nums for nums in numbers):
        merged["prompt_tokens"] = prompt_sum
    if any("completion" in nums for nums in numbers):
        merged["completion_tokens"] = completion_sum
    # Sum provider totals only when every frame reported one; otherwise omit
    # to avoid fabricating a conflicting total.
    if all("total" in nums for nums in numbers):
        merged["total_tokens"] = sum(nums["total"] for nums in numbers)
    for name, top_key, nested_key, nested_field, any_nested_fn in (
        ("cached", "cached_tokens", "prompt_tokens_details",
         "cached_tokens",
         lambda f: isinstance(f.get("prompt_tokens_details"), Mapping)),
        ("cache_write", "cache_write_tokens", "prompt_tokens_details",
         "cache_write_tokens",
         lambda f: isinstance(f.get("prompt_tokens_details"), Mapping)),
        ("reasoning", "reasoning_tokens", "completion_tokens_details",
         "reasoning_tokens",
         lambda f: isinstance(f.get("completion_tokens_details"), Mapping)),
    ):
        vals = [nums[name] for nums in numbers if name in nums]
        if not vals:
            continue
        value = max(vals)
        use_nested = any(any_nested_fn(f) for f in clean) or any(
            nested_key in f for f in clean if isinstance(f, Mapping))
        # Direct top-level key was used by the provider frames unless only the
        # nested details container carried the component.
        direct_present = any(
            name in nums and not any_nested_fn(f)
            for nums, f in zip(numbers, clean)
        )
        if use_nested:
            details = merged.setdefault(nested_key, {})
            if isinstance(details, dict):
                details[nested_field] = value
        if direct_present or not use_nested:
            merged[top_key] = value
    return merged, "delta"


class UsageStreamTracker:
    """Cumulative snapshots vs deltas vs duplicate finals vs provisional.

    Provisional stream observations are never settled as confirmed: only a
    final observation (or the last cumulative snapshot when no final ever
    arrives, explicitly marked unconfirmed) can produce a settled view.
    """

    def __init__(self, *, provider: Any = "", endpoint: Any = "") -> None:
        self._provider = provider
        self._endpoint = endpoint
        self.observations: list[dict[str, Any]] = []
        self._last_snapshot: dict[str, Any] | None = None
        self._delta_sum: dict[str, Any] | None = None
        self._final: dict[str, Any] | None = None
        self._final_fingerprints: set[str] = set()
        self.duplicate_finals = 0
        self.provisional_observations = 0

    @staticmethod
    def _fingerprint(usage: dict[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps(usage, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

    def observe(
        self,
        usage: dict[str, Any] | None,
        *,
        provisional: bool = False,
        final: bool = False,
        delta: bool = False,
    ) -> dict[str, Any]:
        usage = usage if isinstance(usage, dict) else {}
        evidence = normalize_usage_evidence(
            usage, provider=self._provider, endpoint=self._endpoint)
        rec: dict[str, Any] = {
            "usage": dict(usage),
            "evidence_status": evidence["status"],
            "provisional": bool(provisional),
            "final": bool(final),
            "delta": bool(delta),
            "fingerprint": self._fingerprint(usage),
        }
        self.observations.append(rec)
        if provisional:
            self.provisional_observations += 1
            return rec
        if final:
            if rec["fingerprint"] in self._final_fingerprints:
                self.duplicate_finals += 1
                rec["duplicate"] = True
                return rec
            self._final_fingerprints.add(rec["fingerprint"])
            self._final = rec
            return rec
        if delta:
            if self._delta_sum is None:
                self._delta_sum = {"prompt": 0, "completion": 0}
            _pp, pv = usage_component_field(
                usage, "prompt_tokens", "input_tokens", "promptTokenCount")
            _cp, cv = usage_component_field(
                usage, "completion_tokens", "output_tokens",
                "candidatesTokenCount")
            self._delta_sum["prompt"] += int(pv or 0)
            self._delta_sum["completion"] += int(cv or 0)
            return rec
        self._last_snapshot = rec
        return rec

    def settled_view(self) -> dict[str, Any]:
        """Return the confirmed settled view, or an explicitly unconfirmed one.

        ``settled`` is True only when a non-provisional final observation or
        a cumulative snapshot confirmed the totals. Provisional-only streams
        remain unsettled and must never be booked as confirmed.
        """
        if self._final is not None:
            return {
                "settled": True,
                "basis": "final_observation",
                "usage": dict(self._final["usage"]),
                "evidence": normalize_usage_evidence(
                    self._final["usage"],
                    provider=self._provider, endpoint=self._endpoint),
                "duplicate_finals": self.duplicate_finals,
                "provisional_observations": self.provisional_observations,
            }
        if self._delta_sum is not None:
            return {
                "settled": False,
                "basis": "delta_sum_unconfirmed",
                "usage": {
                    "prompt_tokens": self._delta_sum["prompt"],
                    "completion_tokens": self._delta_sum["completion"],
                },
                "evidence": normalize_usage_evidence(
                    {"prompt_tokens": self._delta_sum["prompt"],
                     "completion_tokens": self._delta_sum["completion"]},
                    provider=self._provider, endpoint=self._endpoint),
                "duplicate_finals": self.duplicate_finals,
                "provisional_observations": self.provisional_observations,
            }
        if self._last_snapshot is not None:
            return {
                "settled": True,
                "basis": "last_cumulative_snapshot",
                "usage": dict(self._last_snapshot["usage"]),
                "evidence": normalize_usage_evidence(
                    self._last_snapshot["usage"],
                    provider=self._provider, endpoint=self._endpoint),
                "duplicate_finals": self.duplicate_finals,
                "provisional_observations": self.provisional_observations,
            }
        return {
            "settled": False,
            "basis": "no_observations",
            "usage": {},
            "evidence": normalize_usage_evidence(
                {}, provider=self._provider, endpoint=self._endpoint),
            "duplicate_finals": 0,
            "provisional_observations": self.provisional_observations,
        }


def _decimal_str(value: Any, places: int = 9) -> str | None:
    """Canonical decimal string at declared precision, or None when unknown."""
    if value is None:
        return None
    try:
        d = _dec(value)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not d.is_finite():
        return None
    return str(d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))


def _money_evidence(
    q: dict[str, Any], cost: AttemptCost, entry: dict[str, Any],
    *, effective: bool = False,
) -> dict[str, Any]:
    """Persist dated effective rates, quantities, prices and arithmetic (WP-9619).

    Amounts are classified distinctly: provider-reported, calculated from
    reported usage at dated rates, usage-estimated, pending, or (only via
    statement comparison) invoice-matched. Missing prices remain unknown;
    nothing here derives rule counters from floats or formatted labels.

    ``effective`` marks rates/tier persisted from the quote actually in force
    at settlement (WP-9619 F07: post-requote tier crossing), never from a
    stale pre-send reservation quote.
    """
    def _price(key: str) -> str | None:
        return _decimal_str(q.get(key), places=6)

    quantities = {
        "fresh_input_tokens": int(cost.fresh_input_tokens or 0),
        "cached_tokens": int(cost.cached_tokens or 0),
        "cache_write_tokens": int(cost.cache_write_tokens or 0),
        "output_tokens": int(cost.completion_tokens or 0),
        "reasoning_tokens": int(cost.reasoning_tokens or 0),
        "provider_total_tokens": cost.provider_total_tokens,
    }
    prices = {
        "input_per_mtok": _price("input_per_mtok"),
        "output_per_mtok": _price("output_per_mtok"),
        "cached_per_mtok": _price("cached_per_mtok"),
        "cache_write_per_mtok": _price("cache_write_per_mtok"),
        "provider_tool_usd": _decimal_str(q.get("provider_tool_usd"), places=9),
        "cache_storage_usd": _decimal_str(q.get("cache_storage_usd"), places=9),
    }
    if cost.usage_reported and cost.actual_usd is not None:
        amount_source = "calculated_from_reported_usage"
    elif cost.is_estimated:
        amount_source = "usage_estimated"
    else:
        amount_source = "pending"
    arithmetic = {
        "formula": (
            "fresh*input_per_mtok/1e6 + cached*cached_per_mtok/1e6 + "
            "write*cache_write_per_mtok/1e6 + output*output_per_mtok/1e6 + "
            "provider_tools + storage"
        ),
        "components_usd": {
            "input_cost_usd": _decimal_str(cost.input_cost_usd),
            "output_cost_usd": _decimal_str(cost.output_cost_usd),
            "cached_cost_usd": _decimal_str(cost.cached_cost_usd),
            "cache_write_cost_usd": _decimal_str(cost.cache_write_cost_usd),
            "reasoning_cost_usd": _decimal_str(cost.reasoning_cost_usd),
            "provider_tool_usd": _decimal_str(cost.provider_tool_usd),
        },
        "total_usd": _decimal_str(entry.get("actual_usd")),
        "total_micro_usd": entry.get("actual_micro_usd"),
        "reasoning_informational": True,
    }
    return {
        "schema": MONEY_EVIDENCE_SCHEMA,
        "currency": str(q.get("currency") or "USD"),
        "rate_version": str(q.get("rate_version") or RATE_VERSION),
        "context_tier": str(q.get("context_tier") or "standard"),
        "context_tier_basis": (
            "settlement_quote" if effective else "reservation_quote"),
        "rates_effective_at": q.get("quoted_at"),
        "prices": prices,
        "quantities": quantities,
        "arithmetic": arithmetic,
        "amount_source": amount_source,
        "usage_evidence": cost.usage_evidence,
        "storage": {
            "bound_usd": _decimal_str(q.get("cache_storage_usd"), places=9),
            "evidenced": bool(q.get("cache_storage_usd")),
        },
        "tools": {
            "provider_tool_usd": _decimal_str(q.get("provider_tool_usd"), places=9),
        },
    }


def compute_actual_cost(
    quote: Quote,
    usage: dict[str, Any] | None,
    *,
    prompt_est: int = 0,
    out_tokens_est: int = 0,
    timings: dict[str, Any] | None = None,
) -> AttemptCost:
    """Compute exact reconciled cost from a :class:`Quote` and provider ``usage``.

    Uses Decimal arithmetic (no binary float drift) with conservative liability
    fields. Provider-reported usage counts are exact; estimates are labelled
    advisory and never guaranteed.
    """
    usage = usage if isinstance(usage, dict) else {}
    pt_present, pt_reported = usage_component_field(
        usage, "prompt_tokens", "input_tokens"
    )
    ct_present, ct_reported = usage_component_field(
        usage, "completion_tokens", "output_tokens"
    )
    prompt_missing = pt_reported is None
    completion_missing = ct_reported is None
    missing_components: list[str] = []
    if prompt_missing:
        missing_components.append("prompt_tokens")
    if completion_missing:
        missing_components.append("completion_tokens")

    # WP-9619 normalized field-level evidence with presence/provenance/
    # validity/inclusion. Impossible overlaps, conflicting aliases,
    # present-but-invalid optional components and inconsistent provider
    # totals prevent complete/exact classification even when prompt and
    # completion look individually valid. Explicit zeros stay exact;
    # malformed/negative/fractional/nonfinite values are rejected and
    # absent/unknown components must never silently become confirmed zeros.
    evidence = normalize_usage_evidence(
        usage, provider=quote.provider, endpoint=quote.endpoint)
    comps = evidence["components"]
    _checks = evidence.get("checks") or {}
    _overlap = bool(_checks.get("impossible_overlap"))
    _cached_subset_rejected = bool(
        _overlap
        and _checks.get("overlap_cause") == "cached_subset_exceeds_prompt")
    _conflicts = list(_checks.get("conflicting_aliases") or [])
    _malformed = list(_checks.get("malformed_components") or ())
    _total_conflict = _checks.get("total_consistent") is False
    # OpenRouter (and some OpenAI-compatible gateways it fronts) can report
    # completion_tokens_details.reasoning_tokens above completion_tokens when
    # an upstream bills reasoning separately from visible output. The overlap
    # check still rejects the optional reasoning component and flags the
    # anomaly, but prompt/completion themselves remain exact and billable
    # (reasoning is informational and never priced separately here); treating
    # this single benign overlap as "no usage" falsely poisons strict ledgers
    # and kills every sibling call. All other overlaps/malformed fields stay
    # fail-closed.
    _provider_text = f"{quote.provider or ''} {quote.endpoint or ''}".lower()
    _openrouter_reasoning_overlap = bool(
        _overlap
        and _checks.get("overlap_cause") == "reasoning_exceeds_output"
        and "openrouter" in _provider_text)
    if _openrouter_reasoning_overlap:
        _malformed = [x for x in _malformed if x != "reasoning"]
    evidence_invalid = bool(
        (_overlap and not _openrouter_reasoning_overlap)
        or _conflicts or _malformed or _total_conflict)

    usage_complete = not missing_components and not evidence_invalid
    # Complete provider-reported prompt+completion (including explicit zeros)
    # is exact only when the normalized evidence is consistent. A single
    # present component, malformed usage or impossible/conflicting evidence
    # is partial; strict settlement retains upper-bound liability instead.
    if usage_complete:
        usage_status = "complete"
    elif pt_present or ct_present:
        usage_status = "partial"
    else:
        usage_status = "missing"
    usage_reported = usage_complete

    try:
        prompt_est_n = max(0, int(prompt_est or 0))
    except (TypeError, ValueError):
        prompt_est_n = 0
    try:
        out_est_n = max(0, int(out_tokens_est or 0))
    except (TypeError, ValueError):
        out_est_n = 0
    pt = pt_reported if pt_reported is not None else prompt_est_n
    ct = ct_reported if ct_reported is not None else out_est_n
    pt_estimated = pt_reported is None
    ct_estimated = ct_reported is None

    def _ev_val(name: str) -> int | None:
        rec = comps.get(name) or {}
        return rec.get("value") if rec.get("valid") else None

    reasoning = _ev_val("reasoning") or 0
    cached = _ev_val("cached_input")
    written = _ev_val("cache_write")
    if _cached_subset_rejected:
        # Cached/write subsets are impossible against the reported prompt:
        # reject them entirely so cached tokens above the prompt can never
        # be charged. The full prompt then bills as fresh input, a
        # defensible upper bound because cached/write price at most fresh
        # input.
        comps["cached_input"] = {
            **comps["cached_input"], "valid": False, "value": None,
            "provenance": PROVENANCE_UNKNOWN,
        }
        comps["cache_write"] = {
            **comps["cache_write"], "valid": False, "value": None,
            "provenance": PROVENANCE_UNKNOWN,
        }
        cached = None
        written = None
    if cached is None and not _cached_subset_rejected \
            and isinstance(timings, dict):
        try:
            n = max(0, int(timings.get("cache_n") or 0))
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            cached = n
            comps["cached_input"] = {
                **comps["cached_input"],
                "value": n,
                "valid": True,
                "provenance": PROVENANCE_LOCAL_ESTIMATE,
            }
    if cached is None:
        cached = 0
    if written is None:
        written = 0
    fresh_ev = _ev_val("fresh_input")
    if fresh_ev is not None:
        fresh = max(0, fresh_ev)
    else:
        fresh = max(0, pt - cached - written)
    provider_total = _ev_val("provider_total")

    if quote.billing_mode != BILLING_METERED_API:
        return AttemptCost(
            actual_usd=0.0,
            estimated_usd=0.0,
            usage_reported=usage_reported,
            is_estimated=not usage_reported,
            prompt_tokens=pt,
            completion_tokens=ct,
            fresh_input_tokens=fresh,
            cached_tokens=cached,
            cache_write_tokens=written,
            reasoning_tokens=reasoning,
            provider_tool_usd=0.0,
            billing_mode=quote.billing_mode,
            price_status=quote.price_status,
            actual_micro_usd=0,
            estimated_micro_usd=0,
            usage_complete=usage_complete,
            usage_status=usage_status,
            missing_usage_components=tuple(missing_components),
            prompt_tokens_estimated=pt_estimated,
            completion_tokens_estimated=ct_estimated,
            provider_total_tokens=provider_total,
            usage_evidence=evidence,
        )

    if (
        quote.price_status == PRICE_STATUS_UNKNOWN
        or quote.input_per_mtok is None
        or quote.output_per_mtok is None
    ):
        return AttemptCost(
            actual_usd=None,
            estimated_usd=0.0,
            usage_reported=usage_reported,
            is_estimated=True,
            prompt_tokens=pt,
            completion_tokens=ct,
            fresh_input_tokens=fresh,
            cached_tokens=cached,
            cache_write_tokens=written,
            reasoning_tokens=reasoning,
            provider_tool_usd=quote.provider_tool_usd,
            billing_mode=quote.billing_mode,
            price_status=PRICE_STATUS_UNKNOWN,
            actual_micro_usd=None,
            estimated_micro_usd=0,
            usage_complete=usage_complete,
            usage_status=usage_status,
            missing_usage_components=tuple(missing_components),
            prompt_tokens_estimated=pt_estimated,
            completion_tokens_estimated=ct_estimated,
            provider_total_tokens=provider_total,
            usage_evidence=evidence,
        )

    p_in = to_decimal(quote.input_per_mtok) or Decimal("0")
    p_out = to_decimal(quote.output_per_mtok) or Decimal("0")
    # CRITICAL: explicit 0.0 stays 0.0; only None falls back to p_in!
    p_cached_d = to_decimal(quote.cached_per_mtok) if quote.cached_per_mtok is not None else p_in
    p_write_d = to_decimal(quote.cache_write_per_mtok) if quote.cache_write_per_mtok is not None else p_in
    if p_cached_d is None:
        p_cached_d = p_in
    if p_write_d is None:
        p_write_d = p_in

    input_cost_d = Decimal(fresh) * p_in / MILLION
    cached_cost_d = Decimal(cached) * p_cached_d / MILLION
    cache_write_cost_d = Decimal(written) * p_write_d / MILLION
    output_cost_d = Decimal(ct) * p_out / MILLION
    reasoning_cost_d = Decimal(reasoning) * p_out / MILLION
    provider_tool_d = to_decimal(quote.provider_tool_usd) or Decimal("0")
    # Reasoning tokens are already included in ct across providers; never
    # double-count them in the total; reasoning_cost is informational.
    total_d = input_cost_d + cached_cost_d + cache_write_cost_d + output_cost_d + provider_tool_d
    rounded = _round_nano_usd(max(Decimal("0"), total_d))
    rounded_usd = float(rounded)
    rounded_micro = usd_to_micro(rounded, rounding="half_up")

    def _fields():
        return {
            "input_cost_usd": float(_round_nano_usd(max(Decimal("0"), input_cost_d))),
            "output_cost_usd": float(_round_nano_usd(max(Decimal("0"), output_cost_d))),
            "cached_cost_usd": float(_round_nano_usd(max(Decimal("0"), cached_cost_d))),
            "cache_write_cost_usd": float(_round_nano_usd(max(Decimal("0"), cache_write_cost_d))),
            "reasoning_cost_usd": float(_round_nano_usd(max(Decimal("0"), reasoning_cost_d))),
        }

    if not usage_reported:
        cost_fields = _fields()
        return AttemptCost(
            actual_usd=None,
            estimated_usd=rounded_usd,
            usage_reported=False,
            is_estimated=True,
            prompt_tokens=pt,
            completion_tokens=ct,
            fresh_input_tokens=fresh,
            cached_tokens=cached,
            cache_write_tokens=written,
            reasoning_tokens=reasoning,
            provider_tool_usd=quote.provider_tool_usd,
            billing_mode=quote.billing_mode,
            price_status=quote.price_status,
            actual_micro_usd=None,
            estimated_micro_usd=int(rounded_micro or 0),
            usage_complete=usage_complete,
            usage_status=usage_status,
            missing_usage_components=tuple(missing_components),
            prompt_tokens_estimated=pt_estimated,
            completion_tokens_estimated=ct_estimated,
            provider_total_tokens=provider_total,
            usage_evidence=evidence,
            **cost_fields,
        )

    cost_fields = _fields()
    return AttemptCost(
        actual_usd=rounded_usd,
        estimated_usd=rounded_usd,
        usage_reported=True,
        is_estimated=False,
        prompt_tokens=pt,
        completion_tokens=ct,
        fresh_input_tokens=fresh,
        cached_tokens=cached,
        cache_write_tokens=written,
        reasoning_tokens=reasoning,
        provider_tool_usd=quote.provider_tool_usd,
        billing_mode=quote.billing_mode,
        price_status=quote.price_status,
        actual_micro_usd=int(rounded_micro or 0),
        estimated_micro_usd=int(rounded_micro or 0),
        usage_complete=usage_complete,
        usage_status=usage_status,
        missing_usage_components=tuple(missing_components),
        prompt_tokens_estimated=pt_estimated,
        completion_tokens_estimated=ct_estimated,
        provider_total_tokens=provider_total,
        usage_evidence=evidence,
        **cost_fields,
    )


def estimate_local_electricity(
    seconds: float, *, watts: float = 250.0, usd_per_kwh: float = 0.16
) -> tuple[float, float]:
    """Estimate local GPU electricity ``(kwh, usd)`` for observability only."""
    secs = max(0.0, float(seconds or 0.0))
    kwh = (secs / 3600.0) * (max(0.0, float(watts)) / 1000.0)
    usd = kwh * max(0.0, float(usd_per_kwh))
    return round(kwh, 9), round(usd, 9)


# ------------------------------------------------------- file locking utils


_WIN_LOCK_RETRY_S = 0.005
_WIN_REPLACE_ATTEMPTS = 100
_WIN_REPLACE_MAX_SLEEP_S = 0.05


def _ensure_windows_lock_byte(fd: int) -> None:
    """msvcrt.locking needs a lockable byte to exist: initialize the 1-byte
    lock file idempotently before any process attempts to lock it."""
    try:
        if os.fstat(fd).st_size < 1:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"0")
            os.fsync(fd)
    except OSError:
        pass


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path):
    """Cross-process exclusive advisory file lock (POSIX flock / Windows msvcrt).

    Windows ``msvcrt.locking`` locks bytes relative to the current file
    position and requires the region to exist, so the lock file is seeded with
    one byte and both lock and unlock seek to offset 0. ``LK_NBLCK`` is polled
    with a short retry loop instead of ``LK_LOCK`` because the latter gives up
    after ~10 seconds and raises under contention.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            _ensure_windows_lock_byte(fd)
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(_WIN_LOCK_RETRY_S)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        try:
            yield
        finally:
            if locked:
                if os.name == "nt":
                    import msvcrt
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _replace_file(tmp: str, path: str) -> None:
    """Atomic replace; on Windows retry transient sharing/access violations
    (another process briefly reading/scanning the destination file)."""
    if os.name != "nt":
        os.replace(tmp, path)
        return
    last_exc: PermissionError | None = None
    for attempt in range(_WIN_REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(min(_WIN_REPLACE_MAX_SLEEP_S,
                           _WIN_LOCK_RETRY_S * (attempt + 1)))
    if last_exc is not None:
        raise last_exc
    raise PermissionError(f"could not replace {path!r}")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    raw = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
    fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        _replace_file(str(tmp), str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------- durable ledger


def _dec(value: Any) -> Decimal:
    d = to_decimal(value)
    return d if d is not None else Decimal("0")


def _state_is_strict(state: dict[str, Any]) -> bool:
    """Strict mode is active whenever budget_mode is strict.

    This is intentionally NOT gated on ``max_cost_usd > 0``: strict=True with
    only a daily cap, project cap, or no global cap must stay fail-closed.
    """
    return str(state.get("budget_mode")) == BUDGET_MODE_STRICT


def _is_coordinator_entry(ent: dict[str, Any]) -> bool:
    role = str(ent.get("role") or "").strip().lower()
    if role in ("coordinator", "lead", "root", "orchestrator"):
        return True
    if role:
        return False
    child = str(ent.get("child_id") or "").strip().lower()
    return child in ("", "root", "coordinator", "lead")


def _bucket_template() -> dict[str, Any]:
    return {
        "attempts": 0,
        "metered_api_usd": 0.0,
        "ambiguous_liability_usd": 0.0,
        "unknown_usd": 0.0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "cache_read_usd": 0.0,
        "cache_write_usd": 0.0,
        "cache_cost_usd": 0.0,
        "coordinator_usd": 0.0,
        "accepted_outcomes": 0,
    }


def _canonical_entry_id(ent: dict[str, Any]) -> str:
    """Return a stable entry_id, computing the synthetic hash before dedup."""
    eid = str(ent.get("entry_id") or "")
    if not eid:
        eid = "ent_" + hashlib.sha256(
            json.dumps(ent, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        ent["entry_id"] = eid
    return eid


def _merge_receipt_entries(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int, int]:
    """Idempotently merge receipt entries.

    Deduplicates by ``entry_id`` and ``reservation_id``. A ``settled`` entry
    always supersedes a stale ``ambiguous_retained`` entry for the same id or
    reservation, a ``settled`` entry with ``actual_usd is not None`` supersedes
    a ``settled`` entry with ``actual_usd is None`` (advisory missing receipt),
    and stale entries can never override or double-count reconciled charges.
    Returns ``(entries, imported, duplicates_skipped, replaced)``.
    """
    clean: list[dict[str, Any]] = []
    by_eid: dict[str, int] = {}
    by_rid_settled: dict[str, int] = {}
    by_rid_ambig: dict[str, int] = {}

    def _supersedes(old: dict[str, Any], new: dict[str, Any]) -> bool:
        if str(new.get("status") or "") != "settled":
            return False
        if str(old.get("status") or "") != "settled":
            return True
        return old.get("actual_usd") is None and new.get("actual_usd") is not None

    def _replace(idx: int, ent: dict[str, Any]) -> None:
        old = clean[idx]
        old_eid = str(old.get("entry_id") or "")
        old_rid = str(old.get("reservation_id") or "")
        if old_rid:
            if by_rid_settled.get(old_rid) == idx:
                del by_rid_settled[old_rid]
            if by_rid_ambig.get(old_rid) == idx:
                del by_rid_ambig[old_rid]
        clean[idx] = ent
        eid = str(ent.get("entry_id") or "")
        if eid:
            by_eid[eid] = idx
        if old_eid and old_eid not in by_eid:
            by_eid[old_eid] = idx
        rid = str(ent.get("reservation_id") or "")
        status = str(ent.get("status") or "")
        if rid:
            if status == "settled":
                by_rid_settled[rid] = idx
            elif status == "ambiguous_retained":
                by_rid_ambig[rid] = idx

    def _append(idx: int, ent: dict[str, Any]) -> None:
        eid = str(ent.get("entry_id") or "")
        rid = str(ent.get("reservation_id") or "")
        status = str(ent.get("status") or "")
        if eid:
            by_eid[eid] = idx
        if rid:
            if status == "settled":
                by_rid_settled[rid] = idx
            elif status == "ambiguous_retained":
                by_rid_ambig[rid] = idx

    # Normalize existing entries first: settled supersedes ambiguous_retained,
    # and settled(actual_usd != None) supersedes settled(actual_usd == None).
    for raw in existing or []:
        if not isinstance(raw, dict):
            continue
        ent = dict(raw)
        eid = _canonical_entry_id(ent)
        rid = str(ent.get("reservation_id") or "")
        if eid in by_eid:
            idx = by_eid[eid]
            if _supersedes(clean[idx], ent):
                _replace(idx, ent)
            continue
        if rid and rid in by_rid_settled:
            idx = by_rid_settled[rid]
            if _supersedes(clean[idx], ent):
                _replace(idx, ent)
            continue
        if rid and rid in by_rid_ambig:
            idx = by_rid_ambig[rid]
            if _supersedes(clean[idx], ent):
                _replace(idx, ent)
            continue
        idx = len(clean)
        clean.append(ent)
        _append(idx, ent)

    imported = 0
    duplicates = 0
    replaced = 0
    for raw in incoming or []:
        if not isinstance(raw, dict):
            continue
        ent = dict(raw)
        # Compute synthetic hash BEFORE checking eid in seen ids.
        eid = _canonical_entry_id(ent)
        rid = str(ent.get("reservation_id") or "")
        if eid in by_eid:
            idx = by_eid[eid]
            if _supersedes(clean[idx], ent):
                _replace(idx, ent)
                imported += 1
                replaced += 1
            else:
                duplicates += 1
            continue
        if rid and rid in by_rid_settled:
            idx = by_rid_settled[rid]
            if _supersedes(clean[idx], ent):
                _replace(idx, ent)
                imported += 1
                replaced += 1
            else:
                duplicates += 1
            continue
        if rid and rid in by_rid_ambig:
            idx = by_rid_ambig[rid]
            if _supersedes(clean[idx], ent):
                _replace(idx, ent)
                imported += 1
                replaced += 1
            else:
                duplicates += 1
            continue
        idx = len(clean)
        clean.append(ent)
        _append(idx, ent)
        imported += 1
    return clean, imported, duplicates, replaced


class BillingLedger:
    """Durable, cross-process atomic reservation & liability ledger.

    Every mutating operation acquires both an in-process ``threading.RLock``
    and an OS-level exclusive lock on ``<ledger_path>.lock``, reloads the
    latest persisted state, enforces invariants, and atomically writes the
    updated JSON to disk before releasing the lock.

    WP-9611 extends the ledger across roots, projects, daily limits (UTC day
    rollover), nested agents/children, retries, scheduled tasks, clients,
    provider switches and restarts while keeping the WP-9208 receipt contract.

    WP-9619 P0 adds an explicit read-only open mode
    (:meth:`open_read_only` / ``read_only=True``): reporting opens the
    persisted state without rewriting the file, bumping the revision or
    mutating accounting state; mutating operations on such a handle raise
    :class:`BillingError`. Default writer behaviour is unchanged.
    """

    def __init__(
        self,
        ledger_path: str | Path,
        *,
        root_task_id: str = "",
        max_cost_usd: float = 0.0,
        strict: bool = False,
        budget_mode: str | None = None,
        currency: str = "USD",
        project_id: str = "",
        daily_limit_usd: float = 0.0,
        daily_cap_usd: float | None = None,
        max_reservation_usd: float | None = None,
        max_liability_usd: float | None = None,
        project_limits_usd: dict[str, float] | None = None,
        clock=None,
        read_only: bool = False,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self._lock_path = self.ledger_path.with_suffix(self.ledger_path.suffix + ".lock")
        self._thread_lock = threading.RLock()
        self._clock = clock
        self._read_only = bool(read_only)
        # WP-9619 F03: visible durability state. "ok" for a fresh/valid
        # ledger, "corrupt" when an existing durable file cannot be read
        # (never silently masked as fresh $0 spend, never overwritten).
        self._state_integrity = "ok"

        requested_cap = max(0.0, float(max_cost_usd or 0.0))
        requested_task_id = str(root_task_id or "").strip() or f"task_{uuid.uuid4().hex[:16]}"
        requested_project = str(project_id or "").strip()
        if daily_limit_usd <= 0.0 and daily_cap_usd is not None:
            daily_limit_usd = float(daily_cap_usd)
        if max_reservation_usd is None and max_liability_usd is not None:
            max_reservation_usd = float(max_liability_usd)
        requested_daily = max(0.0, float(daily_limit_usd or 0.0))
        if max_reservation_usd is None:
            requested_max_res = None
        else:
            requested_max_res = max(0.0, float(max_reservation_usd))
        requested_proj_limits = {
            str(k): max(0.0, float(v))
            for k, v in (project_limits_usd or {}).items()
            if str(k)
        }
        mode = str(budget_mode or "").strip().lower()
        if mode not in (BUDGET_MODE_STRICT, BUDGET_MODE_ADVISORY):
            # Explicit strict=True OR any configured daily/project cap enables
            # strict enforcement even when max_cost_usd == 0. Legacy
            # max_cost-only advisory runs remain advisory for compatibility.
            if strict or requested_daily > 0.0 or requested_proj_limits:
                mode = BUDGET_MODE_STRICT
            else:
                mode = BUDGET_MODE_ADVISORY

        if self._read_only:
            # WP-9619 P0 read-only reporting open: mirror the persisted
            # state without any write, revision bump or metadata rewrite.
            self._load_read_only_view(
                root_task_id=requested_task_id,
                max_cost_usd=requested_cap,
                budget_mode=mode,
                currency=currency,
                project_id=requested_project,
                daily_limit_usd=requested_daily,
                max_reservation_usd=requested_max_res,
                project_limits_usd=requested_proj_limits,
            )
            return

        with self._locked_state(
            init_root_task_id=requested_task_id,
            init_max_cost_usd=requested_cap,
            init_budget_mode=mode,
            init_currency=currency,
            init_project_id=requested_project,
            init_daily_limit_usd=requested_daily,
            init_max_reservation_usd=requested_max_res,
            init_project_limits_usd=requested_proj_limits,
        ) as state:
            # If a shared ledger is reopened by another root, keep the primary
            # state root for legacy receipts but expose the caller's root.
            existing_root = str(state.get("root_task_id") or "")
            if requested_task_id and existing_root and requested_task_id != existing_root:
                self._root_task_id = requested_task_id
                roots = state.setdefault("root_task_ids", {})
                roots.setdefault(requested_task_id, {
                    "first_seen": self._now(None),
                    "project_id": requested_project or str(state.get("project_id") or ""),
                })
                roots[requested_task_id]["last_seen"] = self._now(None)
            else:
                self._root_task_id = existing_root or requested_task_id
                roots = state.setdefault("root_task_ids", {})
                roots.setdefault(self._root_task_id, {
                    "first_seen": self._now(None),
                    "project_id": requested_project or str(state.get("project_id") or ""),
                })
            self._budget_mode = str(state["budget_mode"])
            self._max_cost_usd = float(state["max_cost_usd"])
            self._currency = str(state.get("currency") or "USD")
            self._project_id = requested_project or str(state.get("project_id") or "")
            self._daily_limit_usd = float(state.get("daily_limit_usd") or 0.0)
            self._max_reservation_usd = float(state.get("max_reservation_usd") or 0.0)
            self._project_limits_usd = dict(state.get("project_limits_usd") or {})

    @classmethod
    def open_read_only(
        cls,
        ledger_path: str | Path,
        *,
        strict: bool = False,
        clock=None,
    ) -> "BillingLedger":
        """Open an existing ledger for read-only reporting (WP-9619 P0).

        The returned handle never rewrites the ledger file, bumps its
        revision or mutates accounting state: mutating operations on it
        raise :class:`BillingError`. A missing ledger file raises
        :class:`BillingError` (fail-closed: there is nothing to open);
        corrupt/unreadable state opens as an empty in-memory view so
        reports show visible uncertainty instead of rewriting the file.
        """
        return cls(ledger_path, strict=strict, clock=clock, read_only=True)

    def _load_read_only_view(
        self,
        *,
        root_task_id: str,
        max_cost_usd: float,
        budget_mode: str,
        currency: str,
        project_id: str,
        daily_limit_usd: float,
        max_reservation_usd: float | None,
        project_limits_usd: dict[str, float],
    ) -> None:
        """Mirror persisted state without writing (WP-9619 P0 read-only open).

        Reporting must never mutate accounting state, so the read-only view
        reads the durable file directly: no revision bump, no root-metadata
        rewrite, no cap/mode persistence. Requested caps/limits are never
        applied to the view — persisted state is the single source of
        truth. The in-memory budget mode only tightens (an explicit strict
        request or a persisted strict ledger) and never weakens a persisted
        strict mode, mirroring the writer's in-memory behaviour without the
        persist step.
        """
        state = self._read_state_unlocked()
        if state is None:
            if not self.ledger_path.exists():
                raise BillingError(
                    f"read-only open requires an existing ledger file: "
                    f"{self.ledger_path}")
            # Corrupt/unreadable durable state: keep an empty in-memory
            # view so reports surface visible uncertainty; never rewrite.
            # WP-9619 F03: the corruption stays visible (state_integrity
            # == "corrupt") instead of masquerading as fresh $0 spend.
            self._state_integrity = "corrupt"
            state = self._empty_state(
                root_task_id,
                max_cost_usd,
                budget_mode,
                currency,
                project_id=project_id,
                daily_limit_usd=daily_limit_usd,
                max_reservation_usd=max_reservation_usd,
                project_limits_usd=project_limits_usd,
            )
        existing_root = str(state.get("root_task_id") or "")
        self._root_task_id = existing_root or root_task_id
        existing_mode = str(state.get("budget_mode") or BUDGET_MODE_ADVISORY)
        if budget_mode == BUDGET_MODE_STRICT or existing_mode == BUDGET_MODE_STRICT:
            self._budget_mode = BUDGET_MODE_STRICT
        else:
            self._budget_mode = BUDGET_MODE_ADVISORY
        self._max_cost_usd = float(state.get("max_cost_usd") or 0.0)
        self._currency = str(state.get("currency") or "USD")
        self._project_id = project_id or str(state.get("project_id") or "")
        self._daily_limit_usd = float(state.get("daily_limit_usd") or 0.0)
        self._max_reservation_usd = float(state.get("max_reservation_usd") or 0.0)
        self._project_limits_usd = dict(state.get("project_limits_usd") or {})

    @property
    def read_only(self) -> bool:
        """True for handles opened without writer/mutation rights."""
        return bool(getattr(self, "_read_only", False))

    @property
    def state_integrity(self) -> str:
        """WP-9619 F03: "ok" | "corrupt" durable-state visibility.

        ``"corrupt"`` means an existing ledger file could not be read: the
        in-memory view is empty by necessity, reports must surface visible
        uncertainty and the corrupt file is never overwritten.
        """
        return str(getattr(self, "_state_integrity", "ok"))

    def _now(self, now: float | None) -> float:
        if now is not None:
            return float(now)
        if self._clock is not None:
            try:
                return float(self._clock())
            except Exception:
                pass
        return time.time()

    @property
    def root_task_id(self) -> str:
        return self._root_task_id

    @property
    def budget_mode(self) -> str:
        return self._budget_mode

    @property
    def strict(self) -> bool:
        return str(self._budget_mode) == BUDGET_MODE_STRICT

    @property
    def max_cost_usd(self) -> float:
        return self._max_cost_usd

    @property
    def project_id(self) -> str:
        return self._project_id

    @property
    def daily_limit_usd(self) -> float:
        return self._daily_limit_usd

    @property
    def max_reservation_usd(self) -> float:
        return self._max_reservation_usd

    @property
    def max_liability_usd(self) -> float:
        return self._max_reservation_usd

    @property
    def daily_cap_usd(self) -> float:
        return self._daily_limit_usd

    def _empty_state(
        self,
        root_task_id: str,
        max_cost_usd: float,
        budget_mode: str,
        currency: str,
        project_id: str = "",
        daily_limit_usd: float = 0.0,
        max_reservation_usd: float | None = None,
        project_limits_usd: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        now = self._now(None)
        return {
            "schema_version": SCHEMA_VERSION,
            "root_task_id": root_task_id,
            "root_task_ids": {root_task_id: {"first_seen": now, "last_seen": now, "project_id": project_id}},
            "project_id": project_id,
            "projects": [project_id] if project_id else [],
            "budget_mode": budget_mode,
            "max_cost_usd": float(max_cost_usd),
            "daily_limit_usd": float(daily_limit_usd or 0.0),
            "max_reservation_usd": float(
                MAX_LIABILITY_RESERVATION_USD if max_reservation_usd is None else max_reservation_usd
            ),
            "project_limits_usd": dict(project_limits_usd or {}),
            "currency": str(currency or "USD"),
            "poisoned": False,
            "poison_reason": "",
            "created_at": now,
            "updated_at": now,
            "revision": 0,
            "adjustments": [],
            "active_reservations": {},
            "entries": [],
        }

    def _read_state_unlocked(self) -> dict[str, Any] | None:
        if not self.ledger_path.exists():
            return None
        try:
            raw = self.ledger_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except Exception:
            return None
        return None

    @contextlib.contextmanager
    def _locked_state(
        self,
        *,
        mutate: bool = True,
        init_root_task_id: str = "",
        init_max_cost_usd: float = 0.0,
        init_budget_mode: str = BUDGET_MODE_ADVISORY,
        init_currency: str = "USD",
        init_project_id: str = "",
        init_daily_limit_usd: float = 0.0,
        init_max_reservation_usd: float | None = None,
        init_project_limits_usd: dict[str, float] | None = None,
        skip_persist: list[bool] | None = None,
    ):
        if getattr(self, "_read_only", False) and mutate:
            # WP-9619 P0: a read-only handle must never mutate accounting
            # state; fail closed instead of silently dropping the write.
            raise BillingError(
                "read-only ledger handle cannot mutate accounting state")
        with self._thread_lock:
            with _exclusive_file_lock(self._lock_path):
                state = self._read_state_unlocked()
                created = False
                corrupt = False
                if state is None:
                    if self.ledger_path.exists():
                        # WP-9619 F03: an existing but unreadable/corrupt
                        # ledger file is never overwritten with a fresh
                        # empty state: keep a visible-uncertainty in-memory
                        # view and skip persistence.
                        corrupt = True
                    state = self._empty_state(
                        init_root_task_id or getattr(self, "_root_task_id", f"task_{uuid.uuid4().hex[:16]}"),
                        init_max_cost_usd if init_root_task_id else getattr(self, "_max_cost_usd", 0.0),
                        init_budget_mode if init_root_task_id else getattr(self, "_budget_mode", BUDGET_MODE_ADVISORY),
                        init_currency,
                        project_id=init_project_id,
                        daily_limit_usd=init_daily_limit_usd,
                        max_reservation_usd=init_max_reservation_usd,
                        project_limits_usd=init_project_limits_usd,
                    )
                    created = True
                elif init_root_task_id:
                    # Never silently raise an existing persisted cap or weaken
                    # strict mode to advisory! Only tighten if requested.
                    existing_cap = float(state.get("max_cost_usd") or 0.0)
                    if init_max_cost_usd > 0.0:
                        if existing_cap <= 0.0:
                            state["max_cost_usd"] = float(init_max_cost_usd)
                        else:
                            state["max_cost_usd"] = min(existing_cap, float(init_max_cost_usd))
                    if init_budget_mode == BUDGET_MODE_STRICT:
                        state["budget_mode"] = BUDGET_MODE_STRICT
                    if init_project_id and not state.get("project_id"):
                        state["project_id"] = init_project_id
                    if init_project_id:
                        projects = state.setdefault("projects", [])
                        if init_project_id not in projects:
                            projects.append(init_project_id)
                    if init_daily_limit_usd > 0.0:
                        existing_daily = float(state.get("daily_limit_usd") or 0.0)
                        if existing_daily <= 0.0:
                            state["daily_limit_usd"] = float(init_daily_limit_usd)
                        else:
                            state["daily_limit_usd"] = min(existing_daily, float(init_daily_limit_usd))
                    if init_max_reservation_usd is not None:
                        existing_mr = state.get("max_reservation_usd")
                        if existing_mr is None or float(existing_mr) <= 0.0:
                            state["max_reservation_usd"] = float(init_max_reservation_usd)
                        else:
                            state["max_reservation_usd"] = min(float(existing_mr), float(init_max_reservation_usd))
                    for pk, pv in (init_project_limits_usd or {}).items():
                        pl = state.setdefault("project_limits_usd", {})
                        if pk not in pl or float(pl[pk]) <= 0.0:
                            pl[pk] = float(pv)
                        else:
                            pl[pk] = min(float(pl[pk]), float(pv))
                    # Track additional roots without overwriting the primary.
                    if init_root_task_id:
                        roots = state.setdefault("root_task_ids", {})
                        if init_root_task_id not in roots:
                            roots[init_root_task_id] = {
                                "first_seen": self._now(None),
                                "last_seen": self._now(None),
                                "project_id": init_project_id or str(state.get("project_id") or ""),
                            }
                        else:
                            roots[init_root_task_id]["last_seen"] = self._now(None)

                state.setdefault("active_reservations", {})
                state.setdefault("entries", [])
                state.setdefault("max_reservation_usd", MAX_LIABILITY_RESERVATION_USD)
                state.setdefault("daily_limit_usd", 0.0)
                state.setdefault("project_limits_usd", {})
                state.setdefault("adjustments", [])
                state.setdefault("revision", 0)
                # WP-9619 F03: durability visibility for every handle shape
                # (including bare consumer views without __init__ state).
                self._state_integrity = "corrupt" if corrupt else "ok"
                yield state
                if (mutate or created) and not (skip_persist and skip_persist[0]):
                    if getattr(self, "_read_only", False) or corrupt:
                        # Read-only handles never persist: missing or
                        # corrupt durable state stays an in-memory view
                        # (visible uncertainty), never a rewritten file
                        # and never a revision bump. Corrupt writer views
                        # likewise never overwrite the unreadable file.
                        return
                    state["revision"] = int(state.get("revision") or 0) + 1
                    state["updated_at"] = self._now(None)
                    _atomic_write_json(self.ledger_path, state)

    @staticmethod
    def _compute_totals(
        state: dict[str, Any],
        *,
        day: str | None = None,
        project_id: str | None = None,
        root_task_id: str | None = None,
        include_active: bool = True,
    ) -> dict[str, Any]:
        metered_spent = Decimal("0")
        ambiguous_retained = Decimal("0")
        unknown_retained = Decimal("0")
        estimated_unreported = Decimal("0")
        coordinator_usd = Decimal("0")
        cache_read_usd = Decimal("0")
        cache_write_usd = Decimal("0")
        cache_saved_usd = Decimal("0")
        flat_calls = 0
        flat_tokens = 0
        local_calls = 0
        local_seconds = Decimal("0")
        elec_kwh = Decimal("0")
        elec_usd = Decimal("0")
        prompt_tok = 0
        comp_tok = 0
        cached_tok = 0
        write_tok = 0
        reason_tok = 0
        settled_n = 0
        released_n = 0
        ambiguous_n = 0
        refused_n = 0
        refused_unknown_pricing = 0
        missing_receipts = 0
        accepted_outcomes = 0
        wire_posts = 0
        attempts_n = 0
        seen_entries: set[str] = set()
        provider_sequence: list[tuple[float, str, str, str]] = []

        def _in_scope(ent: dict[str, Any]) -> bool:
            if project_id and str(ent.get("project_id") or "") != str(project_id):
                return False
            if root_task_id and str(ent.get("root_task_id") or "") != str(root_task_id):
                return False
            if day and _day_key(float(ent.get("timestamp") or 0.0)) != day:
                return False
            return True

        for ent in state.get("entries") or ():
            if not isinstance(ent, dict):
                continue
            # Apply scope filters BEFORE dedup bookkeeping so an out-of-scope
            # duplicate can never hide an in-scope entry or inflate attempts.
            if not _in_scope(ent):
                continue
            eid = str(ent.get("entry_id") or "")
            if eid and eid in seen_entries:
                continue
            if eid:
                seen_entries.add(eid)
            attempts_n += 1
            status = str(ent.get("status") or "")
            mode = str(ent.get("billing_mode") or BILLING_METERED_API)
            actual_d = _dec(ent.get("actual_usd")) if ent.get("actual_usd") is not None else None
            retained_d = _dec(ent.get("retained_liability_usd"))
            cached_cost_d = _dec(ent.get("cached_cost_usd"))
            write_cost_d = _dec(ent.get("cache_write_cost_usd"))

            if status == "settled":
                settled_n += 1
                if mode == BILLING_METERED_API:
                    if actual_d is not None:
                        metered_spent += actual_d
                        if ent.get("accepted_outcome", True):
                            accepted_outcomes += 1
                        if _is_coordinator_entry(ent):
                            coordinator_usd += actual_d
                        cache_read_usd += cached_cost_d
                        cache_write_usd += write_cost_d
                        cache_saved_usd += _dec(ent.get("cache_saved_usd"))
                    else:
                        if ent.get("estimated_usd"):
                            estimated_unreported += _dec(ent.get("estimated_usd"))
                        # Retain maximum liability for missing receipts/unknowns.
                        if retained_d > 0:
                            unknown_retained += retained_d
                        if not ent.get("usage_reported", False) or str(ent.get("price_status")) == PRICE_STATUS_UNKNOWN:
                            missing_receipts += 1
                elif mode == BILLING_FLAT_RATE_QUOTA:
                    flat_calls += 1
                    flat_tokens += int(ent.get("prompt_tokens") or 0) + int(ent.get("completion_tokens") or 0)
                elif mode == BILLING_LOCAL_GPU:
                    local_calls += 1
                    local_seconds += _dec(ent.get("local_gpu_seconds"))
                    elec_kwh += _dec(ent.get("electricity_kwh_est"))
                    elec_usd += _dec(ent.get("electricity_usd_est"))
            elif status == "released_unbilled":
                released_n += 1
            elif status == "ambiguous_retained":
                ambiguous_n += 1
                ambiguous_retained += retained_d
                missing_receipts += 1
            elif status == "refused":
                refused_n += 1
                if str(ent.get("reason") or "") == "unknown_pricing":
                    refused_unknown_pricing += 1

            if status in ("settled", "ambiguous_retained"):
                ts = float(ent.get("timestamp") or 0.0)
                provider_sequence.append((
                    ts,
                    str(ent.get("root_task_id") or ""),
                    str(ent.get("child_id") or ""),
                    str(ent.get("provider") or ""),
                ))

            wire_posts += int(ent.get("wire_posts") or 0)
            prompt_tok += int(ent.get("prompt_tokens") or 0)
            comp_tok += int(ent.get("completion_tokens") or 0)
            cached_tok += int(ent.get("cached_tokens") or 0)
            write_tok += int(ent.get("cache_write_tokens") or 0)
            reason_tok += int(ent.get("reasoning_tokens") or 0)

        active_reserved = Decimal("0")
        for res in (state.get("active_reservations") or {}).values():
            if not isinstance(res, dict):
                continue
            if project_id and str(res.get("project_id") or "") != str(project_id):
                continue
            if root_task_id and str(res.get("root_task_id") or "") != str(root_task_id):
                continue
            if include_active:
                # Outstanding reservations always count against daily exposure:
                # crossing UTC midnight must not allow double spend while a
                # day-1 reservation can still settle.
                active_reserved += _dec(res.get("upper_bound_usd"))

        unknown_usd = ambiguous_retained + unknown_retained
        total_committed = metered_spent + active_reserved + unknown_usd
        cache_cost_usd = cache_read_usd + cache_write_usd
        denom = metered_spent + unknown_retained + ambiguous_retained
        coordinator_share = float(coordinator_usd / denom) if denom > 0 else 0.0
        cache_share = float(cache_cost_usd / denom) if denom > 0 else 0.0
        cost_per_accepted = (
            (metered_spent / Decimal(accepted_outcomes)) if accepted_outcomes > 0 else None
        )

        # Provider switch count: transitions of provider within each
        # root/child stream in timestamp order.
        provider_sequence.sort(key=lambda t: t[0])
        last_provider: dict[tuple[str, str], str] = {}
        provider_switches = 0
        for _ts, root_id, child_id, provider in provider_sequence:
            key = (root_id, child_id)
            if key in last_provider and last_provider[key] != provider:
                provider_switches += 1
            last_provider[key] = provider

        def _f(d: Decimal) -> float:
            return float(_round_nano_usd(max(Decimal("0"), d)))

        return {
            "metered_api_usd": _f(metered_spent),
            "settled_usd": _f(metered_spent),
            "reserved_usd": _f(active_reserved),
            "outstanding_usd": _f(active_reserved),
            "ambiguous_liability_usd": _f(ambiguous_retained),
            "unknown_usd": _f(unknown_usd),
            "unknown_exposure_usd": _f(unknown_usd),
            "retained_liability_usd": _f(ambiguous_retained + unknown_retained),
            "total_committed_usd": _f(total_committed),
            "estimated_unreported_usd": _f(estimated_unreported),
            "flat_rate_quota_calls": flat_calls,
            "flat_rate_quota_tokens": flat_tokens,
            "local_gpu_calls": local_calls,
            "local_gpu_seconds": float(local_seconds.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)),
            "electricity_kwh_est": _f(elec_kwh),
            "electricity_usd_est": _f(elec_usd),
            "attempts": attempts_n,
            "settled_attempts": settled_n,
            "released_unbilled_attempts": released_n,
            "ambiguous_attempts": ambiguous_n,
            "refused_attempts": refused_n,
            "refused_unknown_pricing": refused_unknown_pricing,
            "missing_receipts": missing_receipts,
            "accepted_outcomes": accepted_outcomes,
            "cost_per_accepted_outcome_usd": (
                _f_usd(cost_per_accepted) if cost_per_accepted is not None else None
            ),
            "wire_posts": wire_posts,
            "prompt_tokens": prompt_tok,
            "completion_tokens": comp_tok,
            "cached_tokens": cached_tok,
            "cache_write_tokens": write_tok,
            "reasoning_tokens": reason_tok,
            "coordinator_usd": _f(coordinator_usd),
            "coordinator_share": round(coordinator_share, 9),
            "cache_read_usd": _f(cache_read_usd),
            "cache_write_usd": _f(cache_write_usd),
            "cache_cost_usd": _f(cache_cost_usd),
            "cache_share": round(cache_share, 9),
            "cache_saved_usd": _f(cache_saved_usd),
            "provider_switches": provider_switches,
            "metered_api_micro_usd": usd_to_micro(_round_nano_usd(metered_spent), rounding="half_up") or 0,
            "reserved_micro_usd": usd_to_micro(_round_nano_usd(active_reserved), rounding="ceil") or 0,
            "unknown_micro_usd": usd_to_micro(_round_nano_usd(unknown_usd), rounding="ceil") or 0,
            "total_committed_micro_usd": usd_to_micro(_round_nano_usd(total_committed), rounding="ceil") or 0,
        }

    @staticmethod
    def _check_state_strict(state: dict[str, Any], *, now: float | None = None) -> None:
        if not _state_is_strict(state):
            return
        if state.get("poisoned"):
            reason = str(state.get("poison_reason") or "prior call had unknown pricing or usage")
            raise StrictBudgetRefusal(
                f"Strict cost cap poisoned ({reason}); refusing to continue on estimates.",
                reason_code="poisoned",
            )
        cap_d = _dec(state.get("max_cost_usd"))
        if cap_d > 0:
            totals = BillingLedger._compute_totals(state)
            if _dec(totals["total_committed_usd"]) >= cap_d - Decimal("1e-12"):
                raise StrictBudgetRefusal(
                    f"Strict cost cap exhausted (${totals['total_committed_usd']:.4f} "
                    f"committed of ${float(cap_d):.4f}).",
                    reason_code="cap_exceeded",
                )
        daily_limit_d = _dec(state.get("daily_limit_usd"))
        if daily_limit_d > 0:
            day = _day_key(now)
            daily = BillingLedger._compute_totals(state, day=day)
            if _dec(daily["total_committed_usd"]) >= daily_limit_d - Decimal("1e-12"):
                raise StrictBudgetRefusal(
                    f"Daily cost cap exhausted (${daily['total_committed_usd']:.4f} "
                    f"committed of ${float(daily_limit_d):.4f} on {day}).",
                    reason_code="daily_cap_exceeded",
                )
        for project_id, limit in (state.get("project_limits_usd") or {}).items():
            limit_d = _dec(limit)
            if limit_d <= 0:
                continue
            proj = BillingLedger._compute_totals(state, project_id=str(project_id))
            if _dec(proj["total_committed_usd"]) >= limit_d - Decimal("1e-12"):
                raise StrictBudgetRefusal(
                    f"Project cost cap exhausted for '{project_id}' "
                    f"(${proj['total_committed_usd']:.4f} committed of "
                    f"${float(limit_d):.4f}).",
                    reason_code="project_cap_exceeded",
                )

    def check(self, *, now: float | None = None) -> None:
        with self._locked_state(mutate=False) as state:
            self._check_state_strict(state, now=self._now(now))

    def _entry_context(self, state: dict[str, Any], res: dict[str, Any], q: dict[str, Any]) -> dict[str, Any]:
        dispatched_at = res.get("dispatched_at")
        return {
            "root_task_id": res.get("root_task_id") or state["root_task_id"],
            "child_id": str(res.get("child_id") or ""),
            "attempt_id": str(res.get("attempt_id") or ""),
            "request_id": str(res.get("request_id") or ""),
            "project_id": str(q.get("project_id") or res.get("project_id") or state.get("project_id") or ""),
            "role": str(q.get("role") or res.get("role") or ""),
            "client_id": str(q.get("client_id") or res.get("client_id") or ""),
            "scheduled_task_id": str(q.get("scheduled_task_id") or res.get("scheduled_task_id") or ""),
            "retry_of": str(q.get("retry_of") or res.get("retry_of") or ""),
            "attempt_index": int(q.get("attempt_index") or res.get("attempt_index") or 1),
            "model": str(q.get("model") or ""),
            "endpoint": str(q.get("endpoint") or ""),
            "provider": str(q.get("provider") or ""),
            "billing_mode": str(q.get("billing_mode") or BILLING_METERED_API),
            "price_status": str(q.get("price_status") or PRICE_STATUS_UNKNOWN),
            "rate_source": str(q.get("rate_source") or ""),
            "currency": str(q.get("currency") or "USD"),
            "rate_version": str(q.get("rate_version") or RATE_VERSION),
            "context_tier": str(q.get("context_tier") or "standard"),
            "count_confidence": str(q.get("count_confidence") or COUNT_ADVISORY_ESTIMATE),
            "unknown_components": list(q.get("unknown_components") or []),
            # WP-9619 durable attempt identity + dispatch/effective times.
            "upstream": str(q.get("upstream") or res.get("upstream") or ""),
            "session_id": str(q.get("session_id") or res.get("session_id") or ""),
            "parent_task_id": str(
                q.get("parent_task_id") or res.get("parent_task_id") or ""),
            "campaign_id": str(q.get("campaign_id") or res.get("campaign_id") or ""),
            "actor": str(q.get("actor") or res.get("actor") or ""),
            "model_version": str(q.get("model_version") or res.get("model_version") or ""),
            "dispatched": bool(res.get("dispatched")),
            "dispatched_at": float(dispatched_at) if dispatched_at is not None else None,
            "received_at": None,
        }

    def reserve(
        self,
        quote: Quote,
        *,
        now: float | None = None,
        routing_check=None,
        routing_update=None,
    ) -> str:
        """Atomically reserve ``quote`` maximum liability across processes before sending.

        WP-9621: optional ``routing_check(state)`` revalidates a prepared
        cutover decision under the same lock and ``routing_update(state,
        reservation_id, quote, decision)`` commits stage/policy routing state
        in the SAME durable write as this reservation.  A routing refusal
        returns an opt-out so a visible pause can be persisted atomically;
        exceptions raised by the check skip persistence (stale rejection).
        """
        ts = self._now(now)
        res_id = f"res_{uuid.uuid4().hex[:16]}"
        refusal: tuple[str, str] | None = None
        routing_hook_exc: BaseException | None = None
        routing_hook_decision = None
        with self._locked_state(mutate=True) as state:
            is_strict = _state_is_strict(state)
            cap_d = _dec(state.get("max_cost_usd"))
            project_id = str(
                quote.project_id
                or getattr(self, "_project_id", "")
                or state.get("project_id")
                or ""
            )
            role = str(quote.role or "")

            def _record_refusal(reason_code: str, msg: str, *, bound_usd: float = 0.0) -> None:
                nonlocal refusal
                state["entries"].append({
                    "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                    "reservation_id": "",
                    "root_task_id": quote.root_task_id or state["root_task_id"],
                    "child_id": quote.child_id,
                    "attempt_id": quote.attempt_id,
                    "request_id": quote.request_id,
                    "project_id": project_id,
                    "role": role,
                    "client_id": quote.client_id,
                    "scheduled_task_id": quote.scheduled_task_id,
                    "retry_of": quote.retry_of,
                    "attempt_index": int(quote.attempt_index or 1),
                    "site": "reserve",
                    "model": quote.model,
                    "endpoint": quote.endpoint,
                    "provider": quote.provider,
                    "billing_mode": quote.billing_mode,
                    "status": "refused",
                    "reason": reason_code,
                    "message": str(msg),
                    "reserved_usd": 0.0,
                    "reserved_micro_usd": 0,
                    "actual_usd": 0.0,
                    "actual_micro_usd": 0,
                    "retained_liability_usd": 0.0,
                    "estimated_usd": 0.0,
                    "usage_reported": False,
                    "price_status": quote.price_status,
                    "rate_source": quote.rate_source,
                    "currency": quote.currency,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 0,
                    "count_confidence": quote.count_confidence,
                    "unknown_components": list(quote.unknown_components),
                    "accepted_outcome": False,
                    "wire_posts": 0,
                    "timestamp": ts,
                })
                refusal = (str(reason_code), str(msg))

            if routing_check is not None:
                routing_hook_decision = routing_check(state)
                if isinstance(routing_hook_decision, dict) and not routing_hook_decision.get(
                        "allowed", True):
                    _record_refusal(
                        str(routing_hook_decision.get("reason_code") or "cutover_refused"),
                        str(routing_hook_decision.get("message") or "cutover routing refused"),
                    )
                    # The hook may carry the typed exception to raise after
                    # the locked state has been persisted (e.g. resumable pause).
                    routing_hook_exc = routing_hook_decision.get("exception")

            if refusal is None and is_strict:
                if state.get("poisoned"):
                    reason = str(state.get("poison_reason") or "unknown pricing or usage")
                    _record_refusal(
                        "poisoned",
                        f"Strict cost cap poisoned ({reason}); refusing to dispatch.",
                    )
                elif quote.billing_mode == BILLING_METERED_API:
                    if quote.price_status == PRICE_STATUS_UNKNOWN or quote.input_per_mtok is None or quote.output_per_mtok is None:
                        _record_refusal(
                            "unknown_pricing",
                            f"Strict cost cap: pricing for model '{quote.model}' at "
                            f"{quote.endpoint or 'endpoint'} is unknown, so a "
                            "worst-case bound cannot be reserved. Set explicit "
                            "price_* fields for this model or switch to advisory mode.",
                        )
                    elif quote.max_output_tokens <= 0 or quote.upper_bound_usd is None:
                        _record_refusal(
                            "unbounded_output",
                            "Strict cost cap: output token bound is unknown or "
                            "non-positive, so worst-case cost cannot be reserved.",
                        )
                    elif not quote.upper_bound_proven or quote.count_confidence not in (COUNT_DEFENSIBLE_UPPER_BOUND, COUNT_EXACT):
                        unk = [str(u) for u in quote.unknown_components]
                        if any(u.startswith("attachment:") for u in unk):
                            code, detail = "unknown_attachment", "attachment token bound is not proven"
                        elif any(u.startswith("storage:") for u in unk):
                            code, detail = "unknown_storage", "storage cost bound is unknown"
                        elif any(u.startswith(("provider_tool:", "tool:")) for u in unk):
                            code, detail = "unknown_tool_cost", "provider tool cost upper bound is unknown"
                        elif any(u.startswith("reasoning:") for u in unk):
                            code, detail = "unbounded_reasoning", "reasoning token bound is unknown"
                        elif any(u.startswith("output:") for u in unk):
                            code, detail = "unbounded_output", "output token bound is unknown"
                        else:
                            code, detail = "unproven_bound", "strict limit requires a proven token bound"
                        _record_refusal(
                            code,
                            f"Strict cost cap: {detail} for model '{quote.model}'"
                            + (f" ({', '.join(unk)})" if unk else "")
                            + ".",
                        )
                    else:
                        bound_d = _ceil_micro_usd(_dec(quote.defensible_upper_bound_usd if quote.defensible_upper_bound_usd is not None else quote.upper_bound_usd))
                        max_res_d = _dec(state.get("max_reservation_usd"))
                        totals = self._compute_totals(state)
                        committed_d = _dec(totals["total_committed_usd"])
                        daily_limit_d = _dec(state.get("daily_limit_usd"))
                        project_limits = state.get("project_limits_usd") or {}
                        if max_res_d > 0 and bound_d > max_res_d + Decimal("1e-12"):
                            # R13-F4: surface the $2.00 hard per-call liability
                            # safety ceiling explicitly instead of a silent
                            # bound.  --max-cost raises the task budget, never
                            # this per-call ceiling; the diagnostic says so.
                            _is_hard_default = (
                                abs(float(max_res_d) - float(MAX_LIABILITY_RESERVATION_USD))
                                <= 1e-9
                            )
                            _hard_note = (
                                " (hard per-call safety ceiling "
                                f"${MAX_LIABILITY_RESERVATION_USD:.2f}; "
                                "--max-cost does not raise it)"
                                if _is_hard_default else ""
                            )
                            _record_refusal(
                                "max_reservation_exceeded",
                                f"Strict cost cap: maximum liability reservation "
                                f"${float(bound_d):.6f} exceeds per-call bound "
                                f"${float(max_res_d):.4f}{_hard_note}. "
                                "Reduce the call's context/output bound or split "
                                "the work so one call's worst-case cost fits the "
                                "per-call ceiling.",
                            )
                        elif cap_d > 0 and committed_d + bound_d > cap_d + Decimal("1e-12"):
                            _record_refusal(
                                "cap_exceeded",
                                f"Strict cost cap: reserving this call "
                                f"(~${float(bound_d):.6f}) would exceed the "
                                f"${float(cap_d):.4f} cap (${float(committed_d):.4f} "
                                "already spent, reserved, or retained).",
                            )
                        elif daily_limit_d > 0 and (
                            _dec(self._compute_totals(state, day=_day_key(ts))["total_committed_usd"]) + bound_d
                            > daily_limit_d + Decimal("1e-12")
                        ):
                            day_tot = self._compute_totals(state, day=_day_key(ts))
                            _record_refusal(
                                "daily_cap_exceeded",
                                f"Daily cost cap: reserving this call "
                                f"(~${float(bound_d):.6f}) would exceed the "
                                f"${float(daily_limit_d):.4f} daily cap on {_day_key(ts)} "
                                f"(${day_tot['total_committed_usd']:.4f} committed today).",
                            )
                        elif project_id in project_limits and _dec(project_limits.get(project_id)) > 0:
                            pl_d = _dec(project_limits.get(project_id))
                            proj_tot = self._compute_totals(state, project_id=project_id)
                            if _dec(proj_tot["total_committed_usd"]) + bound_d > pl_d + Decimal("1e-12"):
                                _record_refusal(
                                    "project_cap_exceeded",
                                    f"Project cost cap: reserving this call "
                                    f"(~${float(bound_d):.6f}) would exceed the "
                                    f"${float(pl_d):.4f} cap for project '{project_id}'.",
                                )

            if refusal is None:
                if quote.billing_mode == BILLING_METERED_API:
                    if is_strict:
                        bound_d = _ceil_micro_usd(_dec(
                            quote.defensible_upper_bound_usd
                            if quote.defensible_upper_bound_usd is not None
                            else quote.upper_bound_usd
                        ))
                        if bound_d <= 0 and quote.upper_bound_usd:
                            bound_d = _ceil_micro_usd(_dec(quote.upper_bound_usd))
                        # Last-cent serialization: when at most one cent of
                        # strict headroom remains, reserve the whole remaining
                        # cent atomically so two concurrent callers cannot each
                        # reserve a fraction of the last cent and both
                        # dispatch past the cap.
                        if cap_d > 0:
                            _totals_now = self._compute_totals(state)
                            _remaining_d = cap_d - _dec(
                                _totals_now["total_committed_usd"])
                            _max_res_d = _dec(state.get("max_reservation_usd"))
                            _reserve_d = _remaining_d.quantize(
                                MICRO_USD, rounding=ROUND_FLOOR)
                            if (
                                Decimal("0") < _remaining_d
                                <= Decimal("0.01")
                                and _reserve_d > 0
                                and (
                                    _max_res_d <= 0
                                    or _reserve_d <= _max_res_d + Decimal("1e-12")
                                )
                            ):
                                bound_d = max(bound_d, _reserve_d)
                    else:
                        raw_bound = quote.upper_bound_usd
                        bound_d = _ceil_micro_usd(_dec(raw_bound)) if raw_bound is not None else Decimal("0")
                else:
                    bound_d = Decimal("0")
                state["active_reservations"][res_id] = {
                    "reservation_id": res_id,
                    "attempt_id": quote.attempt_id,
                    "request_id": quote.request_id,
                    "root_task_id": quote.root_task_id or state["root_task_id"],
                    "child_id": quote.child_id,
                    "project_id": project_id,
                    "role": role,
                    "client_id": quote.client_id,
                    "scheduled_task_id": quote.scheduled_task_id,
                    "retry_of": quote.retry_of,
                    "attempt_index": int(quote.attempt_index or 1),
                    "pid": os.getpid(),
                    "upper_bound_usd": float(bound_d),
                    "upper_bound_micro_usd": usd_to_micro(bound_d, rounding="ceil") or 0,
                    "state": "reserved",
                    "reserved_at": ts,
                    "dispatched_at": None,
                    "wire_posts": 0,
                    "quote": quote.to_dict(),
                }
                # WP-9619: persist the assembled request's exact input bound
                # so rule counters can expose it separately from cumulative
                # session tokens (never derived from floats/labels).
                state["last_quote_summary"] = {
                    "attempt_id": quote.attempt_id,
                    "request_id": quote.request_id,
                    "reservation_id": res_id,
                    "model": quote.model,
                    "provider": quote.provider,
                    "context_tier": quote.context_tier,
                    "bound_input_tokens": int(quote.bound_input_tokens or 0),
                    "estimated_input_tokens": int(quote.estimated_input_tokens or 0),
                    "bound_output_tokens": int(quote.bound_output_tokens or 0),
                    "count_confidence": quote.count_confidence,
                    "unknown_components": list(quote.unknown_components),
                    "quoted_at": quote.quoted_at,
                }
                if routing_update is not None:
                    routing_update(state, res_id, quote, routing_hook_decision)
                return res_id
        # Raise only AFTER the locked state has been atomically persisted.
        assert refusal is not None
        if routing_hook_exc is None and isinstance(routing_hook_decision, dict):
            routing_hook_exc = routing_hook_decision.get("exception")
        if routing_hook_exc is not None:
            raise routing_hook_exc
        if isinstance(routing_hook_decision, dict) and routing_hook_decision.get("cutover_refusal"):
            raise CutoverRoutingRefusal(refusal[1], reason_code=refusal[0])
        raise StrictBudgetRefusal(refusal[1], reason_code=refusal[0])

    def mark_dispatched(self, reservation_id: str, *, now: float | None = None) -> None:
        """Persist that request bytes are leaving the process.

        Every real dispatch is recorded regardless of outcome; pre-dispatch
        refusals never reach this point and stay excluded from coverage.
        """
        with self._locked_state(mutate=True) as state:
            res = state["active_reservations"].get(str(reservation_id))
            if isinstance(res, dict):
                res["state"] = "dispatched"
                res["dispatched"] = True
                res["dispatched_at"] = self._now(now)

    def record_wire_post(self, reservation_id: str) -> int:
        """Count one wire POST against the active reservation (WP04/R07)."""
        with self._locked_state(mutate=True) as state:
            res = state["active_reservations"].get(str(reservation_id))
            if not isinstance(res, dict):
                return 0
            n = int(res.get("wire_posts") or 0) + 1
            res["wire_posts"] = n
            return n

    def release_unbilled(
        self,
        reservation_id: str,
        *,
        reason: str = "",
        status_code: int | None = None,
        now: float | None = None,
    ) -> None:
        """Release a reservation at ``$0`` ONLY when known unbilled."""
        ts = self._now(now)
        with self._locked_state(mutate=True) as state:
            res = state["active_reservations"].pop(str(reservation_id), None)
            if not isinstance(res, dict):
                return
            # Exactly-once: never release an already settled reservation.
            if any(
                isinstance(e, dict)
                and e.get("reservation_id") == str(reservation_id)
                and e.get("status") == "settled"
                for e in state.get("entries") or ()
            ):
                return
            q = res.get("quote") or {}
            ctx = self._entry_context(state, res, q)
            bound_d = _ceil_micro_usd(_dec(res.get("upper_bound_usd")))
            state["entries"].append({
                "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                "reservation_id": str(reservation_id),
                "site": "release_unbilled",
                "status": "released_unbilled",
                "reason": str(reason or ""),
                "status_code": status_code,
                "reserved_usd": float(bound_d),
                "reserved_micro_usd": usd_to_micro(bound_d, rounding="ceil") or 0,
                "wire_posts": int(res.get("wire_posts") or 0),
                "actual_usd": 0.0,
                "actual_micro_usd": 0,
                "retained_liability_usd": 0.0,
                "estimated_usd": 0.0,
                "usage_reported": False,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "accepted_outcome": False,
                "timestamp": ts,
                **ctx,
            })

    def retain_ambiguous(
        self,
        reservation_id: str,
        *,
        reason: str = "",
        poison: bool = False,
        now: float | None = None,
    ) -> None:
        """Retain the upper-bound liability on an ambiguous post-accept failure."""
        ts = self._now(now)
        with self._locked_state(mutate=True) as state:
            res = state["active_reservations"].pop(str(reservation_id), None)
            if not isinstance(res, dict):
                return
            if any(
                isinstance(e, dict)
                and e.get("reservation_id") == str(reservation_id)
                and e.get("status") in ("settled", "ambiguous_retained")
                for e in state.get("entries") or ()
            ):
                return
            q = res.get("quote") or {}
            ctx = self._entry_context(state, res, q)
            bound_d = max(Decimal("0"), _ceil_micro_usd(_dec(res.get("upper_bound_usd"))))
            state["entries"].append({
                "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                "reservation_id": str(reservation_id),
                "site": "ambiguous",
                "status": "ambiguous_retained",
                "reason": str(reason or "ambiguous post-accept disconnect"),
                "reserved_usd": float(bound_d),
                "reserved_micro_usd": usd_to_micro(bound_d, rounding="ceil") or 0,
                "wire_posts": int(res.get("wire_posts") or 0),
                "actual_usd": None,
                "actual_micro_usd": None,
                "retained_liability_usd": float(bound_d),
                "retained_liability_micro_usd": usd_to_micro(bound_d, rounding="ceil") or 0,
                "estimated_usd": 0.0,
                "usage_reported": False,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "accepted_outcome": False,
                "timestamp": ts,
                **ctx,
            })
            if poison:
                state["poisoned"] = True
                state["poison_reason"] = str(reason or "ambiguous liability")

    def reconcile_ambiguous(
        self,
        reservation_id: str,
        actual_usd: float,
        *,
        note: str = "",
        now: float | None = None,
    ) -> bool:
        """Reconcile a previously retained ambiguous reservation with known actual cost."""
        ts = self._now(now)
        usd_d = _round_nano_usd(max(Decimal("0"), _dec(actual_usd)))
        with self._locked_state(mutate=True) as state:
            # Already settled: exactly-once, never double count. Advisory
            # missing-receipt entries remain status="settled" with
            # actual_usd=None and a retained bound, and must still be
            # reconcilable once a real receipt arrives.
            for e in state.get("entries") or ():
                if (
                    isinstance(e, dict)
                    and e.get("reservation_id") == str(reservation_id)
                    and e.get("status") == "settled"
                ):
                    if e.get("actual_usd") is None and _dec(e.get("retained_liability_usd")) > 0:
                        e["actual_usd"] = float(usd_d)
                        e["actual_micro_usd"] = usd_to_micro(usd_d, rounding="half_up") or 0
                        e["retained_liability_usd"] = 0.0
                        e["retained_liability_micro_usd"] = 0
                        e["estimated_usd"] = float(usd_d)
                        e["usage_reported"] = True
                        e["is_estimated"] = False
                        e["usage_count_confidence"] = COUNT_EXACT
                        e["reconciled_at"] = ts
                        if note:
                            e["reason"] = str(note)
                        return True
                    return False
            res = state["active_reservations"].pop(str(reservation_id), None)
            if isinstance(res, dict):
                q = res.get("quote") or {}
                ctx = self._entry_context(state, res, q)
                state["entries"].append({
                    "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                    "reservation_id": str(reservation_id),
                    "site": "reconciled",
                    "status": "settled",
                    "reason": str(note or "manual reconciliation"),
                    "reserved_usd": float(_ceil_micro_usd(_dec(res.get("upper_bound_usd")))),
                    "reserved_micro_usd": usd_to_micro(res.get("upper_bound_usd"), rounding="ceil") or 0,
                    "wire_posts": int(res.get("wire_posts") or 0),
                    "actual_usd": float(usd_d),
                    "actual_micro_usd": usd_to_micro(usd_d, rounding="half_up") or 0,
                    "retained_liability_usd": 0.0,
                    "estimated_usd": float(usd_d),
                    "usage_reported": True,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 0,
                    "accepted_outcome": True,
                    "reconciled_at": ts,
                    "timestamp": ts,
                    **ctx,
                })
                return True

            for ent in state.get("entries") or ():
                if (
                    isinstance(ent, dict)
                    and ent.get("reservation_id") == str(reservation_id)
                    and ent.get("status") == "ambiguous_retained"
                ):
                    ent["status"] = "settled"
                    ent["actual_usd"] = float(usd_d)
                    ent["actual_micro_usd"] = usd_to_micro(usd_d, rounding="half_up") or 0
                    ent["retained_liability_usd"] = 0.0
                    ent["retained_liability_micro_usd"] = 0
                    ent["usage_reported"] = True
                    ent["accepted_outcome"] = True
                    ent["reconciled_at"] = ts
                    if note:
                        ent["reason"] = str(note)
                    return True
            return False

    def ledger_revision(self) -> int:
        """Monotonic persisted revision of this ledger's effective state."""
        with self._locked_state(mutate=False) as state:
            return int(state.get("revision") or 0)

    def apply_receipt_correction(
        self, correction: dict[str, Any], *, now: float | None = None
    ) -> dict[str, Any]:
        """Apply a versioned receipt correction under the file lock (WP-9619).

        ``correction`` carries a stable ``source_id``, ``sequence``,
        ``version`` and a content fingerprint computed over its payload.
        Immutable adjustment records are appended and the effective attempt
        view is replaced atomically:

        - duplicate (source, version, sequence, fingerprint) tuple updates
          are no-ops;
        - stale (older (version, sequence) tuple from the same source)
          updates are rejected;
        - conflicting updates (different content for the same target from a
          different source) are flagged and rejected, retaining the
          unresolved liability until valid reconciliation;
        - a covered hold is never summed with its charge: the reservation
          bound stays a record while totals count only the effective amount.
        """
        if not isinstance(correction, dict):
            raise BillingError("correction must be a dict")
        source_id = str(correction.get("source_id") or "").strip()
        if not source_id:
            raise BillingError("correction requires a stable source_id")
        try:
            sequence = int(correction.get("sequence") or 0)
            version = int(correction.get("version") or 0)
        except (TypeError, ValueError):
            raise BillingError("correction sequence/version must be integers")
        payload = {
            k: v for k, v in correction.items()
            if k not in ("source_id", "sequence", "version", "received_at")
        }
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        ts = self._now(now)
        rid = str(correction.get("reservation_id") or "")
        eid = str(correction.get("entry_id") or "")
        # WP-9619 F06: no-op outcomes (duplicate/stale/conflict/
        # unknown_target) must leave bytes and revision truly unchanged,
        # so persistence is explicitly suppressed for them.
        no_write = [False]
        with self._locked_state(mutate=True, skip_persist=no_write) as state:
            adjustments = state.setdefault("adjustments", [])
            # Resolve the target first: version/sequence monotonicity is
            # scoped per (source_id, target_entry_id), never globally per
            # source across all target entries.
            target: dict[str, Any] | None = None
            for ent in state.get("entries") or []:
                if not isinstance(ent, dict):
                    continue
                if eid and ent.get("entry_id") == eid:
                    target = ent
                    break
                if (
                    rid
                    and ent.get("reservation_id") == rid
                    and ent.get("status") in ("settled", "ambiguous_retained")
                ):
                    target = ent
                    break
            if target is None:
                no_write[0] = True
                return {"status": "unknown_target", "applied": False}
            target_eid = str(target.get("entry_id") or "")
            # Duplicate/stale/conflict bookkeeping scoped to
            # (source_id, target_entry_id). WP-9619 R1-F01: track the max
            # applied (version, sequence) tuple, never independent component
            # maxima (a version bump resets the sequence legitimately).
            # Starting from None avoids a phantom (0, 0) prior tuple.
            max_vs: tuple[int, int] | None = None
            for adj in adjustments:
                if not isinstance(adj, dict) or adj.get("source_id") != source_id:
                    continue
                if str(adj.get("target_entry_id") or "") != target_eid:
                    continue
                adj_seq = int(adj.get("sequence") or 0)
                adj_version = int(adj.get("version") or 0)
                adj_vs = (adj_version, adj_seq)
                if adj_vs == (version, sequence):
                    if adj.get("fingerprint") != fingerprint:
                        no_write[0] = True
                        return {
                            "status": "conflict",
                            "applied": False,
                            "reason": "same source/version/sequence with a "
                                      "different content fingerprint",
                        }
                    no_write[0] = True
                    return {
                        "status": "duplicate",
                        "applied": False,
                        "adjustment_id": str(adj.get("adjustment_id") or ""),
                    }
                if max_vs is None or adj_vs > max_vs:
                    max_vs = adj_vs
            if max_vs is not None and (version, sequence) < max_vs:
                max_version, max_sequence = max_vs
                no_write[0] = True
                return {
                    "status": "stale",
                    "applied": False,
                    "reason": f"version {version} sequence {sequence} older than "
                              f"applied version {max_version} sequence "
                              f"{max_sequence} for source {source_id} on "
                              f"target {target_eid}",
                    "latest_version": max_version,
                    "latest_sequence": max_sequence,
                }
            for adj in adjustments:
                if (
                    isinstance(adj, dict)
                    and adj.get("target_entry_id") == target_eid
                    and adj.get("source_id") != source_id
                ):
                    no_write[0] = True
                    return {
                        "status": "conflict",
                        "applied": False,
                        "reason": "a conflicting correction is already applied "
                                  "to this attempt; unresolved liability retained",
                        "conflicting_source": str(adj.get("source_id") or ""),
                    }
            # Compute the new effective amount (exact micro-USD when given).
            # WP-9619 F06: negative/nonfinite amounts are rejected with
            # BillingError instead of being silently clamped to $0.00.
            new_d: Decimal | None = None
            if correction.get("actual_micro_usd") is not None:
                try:
                    micro = int(correction.get("actual_micro_usd"))
                except (TypeError, ValueError):
                    raise BillingError("actual_micro_usd must be an integer")
                if micro < 0:
                    raise BillingError("actual_micro_usd must not be negative")
                new_d = _round_nano_usd(Decimal(micro) * MICRO_USD)
            elif correction.get("actual_usd") is not None:
                raw_usd = correction.get("actual_usd")
                try:
                    amt_d = (
                        raw_usd if isinstance(raw_usd, Decimal)
                        else Decimal(str(raw_usd))
                    )
                except (InvalidOperation, TypeError, ValueError):
                    raise BillingError(
                        "actual_usd must be a finite decimal amount")
                if not amt_d.is_finite() or amt_d < 0:
                    raise BillingError(
                        "actual_usd must be a nonnegative finite amount")
                new_d = _round_nano_usd(amt_d)
            else:
                raise BillingError(
                    "correction requires actual_usd or actual_micro_usd")
            before = {
                "actual_usd": target.get("actual_usd"),
                "actual_micro_usd": target.get("actual_micro_usd"),
                "status": target.get("status"),
                "retained_liability_usd": target.get("retained_liability_usd"),
                "retained_liability_micro_usd":
                    target.get("retained_liability_micro_usd"),
                "usage_reported": target.get("usage_reported"),
                "usage_status": target.get("usage_status"),
            }
            # Replace the effective view atomically. Never sum the hold with
            # the covered charge: reserved_usd stays a historical record and
            # totals count only the effective settled amount.
            target["actual_usd"] = float(new_d)
            target["actual_micro_usd"] = usd_to_micro(new_d, rounding="half_up") or 0
            if target.get("status") == "ambiguous_retained":
                target["status"] = "settled"
            target["retained_liability_usd"] = 0.0
            target["retained_liability_micro_usd"] = 0
            target["usage_reported"] = True
            target["is_estimated"] = False
            target["usage_count_confidence"] = COUNT_EXACT
            # WP-9619 F06: the corrected receipt is the provider's final
            # authoritative report for this attempt; stale "missing"/
            # "usage_estimated" labels must not survive a valid correction.
            target["usage_status"] = "complete"
            target["usage_complete"] = True
            target["missing_usage_components"] = []
            target["corrected_at"] = ts
            sources = list(target.get("correction_sources") or [])
            sources.append(source_id)
            target["correction_sources"] = sources
            if correction.get("note"):
                target["reason"] = str(correction.get("note"))
            # WP-9619 F06: keep money evidence consistent with the
            # corrected effective amount (distinct amount source; the
            # original token quantities/prices are never silently repriced).
            money = target.get("money_evidence")
            if isinstance(money, dict):
                money = dict(money)
                arithmetic = dict(money.get("arithmetic") or {})
                arithmetic["total_usd"] = _decimal_str(new_d)
                arithmetic["total_micro_usd"] = int(target["actual_micro_usd"])
                arithmetic["corrected_at"] = ts
                arithmetic["correction_source"] = source_id
                money["arithmetic"] = arithmetic
                money["amount_source"] = "provider_corrected"
                target["money_evidence"] = money
            else:
                target["money_evidence"] = {
                    "schema": MONEY_EVIDENCE_SCHEMA,
                    "currency": str(target.get("currency") or "USD"),
                    "rate_version": str(
                        target.get("rate_version") or RATE_VERSION),
                    "context_tier": str(
                        target.get("context_tier") or "standard"),
                    "prices": {},
                    "quantities": {},
                    "arithmetic": {
                        "total_usd": _decimal_str(new_d),
                        "total_micro_usd": int(target["actual_micro_usd"]),
                        "corrected_at": ts,
                        "correction_source": source_id,
                    },
                    "amount_source": "provider_corrected",
                    "usage_evidence": None,
                    "note": "amount established by receipt correction; "
                            "original usage evidence not persisted",
                }
            adjustment = {
                "adjustment_id": f"adj_{uuid.uuid4().hex[:16]}",
                "schema": RECEIPT_CORRECTION_SCHEMA,
                "source_id": source_id,
                "sequence": sequence,
                "version": version,
                "fingerprint": fingerprint,
                "target_entry_id": target_eid,
                "reservation_id": str(target.get("reservation_id") or ""),
                "occurred_at": correction.get("occurred_at"),
                "received_at": ts,
                "before": before,
                "after": {
                    "actual_usd": target["actual_usd"],
                    "actual_micro_usd": target["actual_micro_usd"],
                    "status": target["status"],
                    "retained_liability_usd": 0.0,
                    "retained_liability_micro_usd": 0,
                    "usage_reported": True,
                    "usage_status": target["usage_status"],
                },
                "payload": payload,
            }
            adjustments.append(adjustment)
            # A corrected entry resolves its liability; unrelated poisoned
            # state is never cleared by resolving one receipt.
            return {
                "status": "applied",
                "applied": True,
                "adjustment_id": adjustment["adjustment_id"],
                "target_entry_id": target_eid,
                "revision": int(state.get("revision") or 0) + 1,
            }

    def settle(
        self,
        reservation_id: str,
        cost: AttemptCost,
        *,
        seconds: float = 0.0,
        site: str = "call",
        finish_reason: str = "",
        accepted: bool = True,
        now: float | None = None,
        effective_quote: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Settle a completed attempt, enforcing strict fail-closed on missing usage.

        ``effective_quote`` (WP-9619 F07) optionally carries the quote that
        was actually in force at settlement — e.g. after a long-context
        tier crossing requoted the pre-send reservation quote. When given,
        its effective ``context_tier``/rates are persisted in the entry and
        money evidence instead of the stale pre-requote reservation quote.
        """
        ts = self._now(now)
        pending_refusal: tuple[str, str] | None = None
        with self._locked_state(mutate=True) as state:
            is_strict = _state_is_strict(state)
            # Exactly-once: repeated settle of an already finalized reservation
            # returns the existing receipt entry without double counting.
            for ent in state.get("entries") or ():
                if (
                    isinstance(ent, dict)
                    and ent.get("reservation_id") == str(reservation_id)
                    and ent.get("status") in ("settled", "ambiguous_retained", "released_unbilled")
                ):
                    return dict(ent)
            res = state["active_reservations"].pop(str(reservation_id), None)
            if not isinstance(res, dict):
                if is_strict:
                    state["poisoned"] = True
                    state["poison_reason"] = f"unknown reservation token {reservation_id}"
                    pending_refusal = (
                        "poisoned",
                        "Strict cost cap: cannot settle unknown reservation token.",
                    )
                else:
                    return {}
            else:
                q = res.get("quote") or {}
                # WP-9619 F07: the effective (post-requote) rates/tier
                # override the reservation quote, while the reservation
                # quote keeps its enriched durable identity fields (lineage
                # is attached at reserve time by consumer wrappers).
                if isinstance(effective_quote, Mapping) and effective_quote:
                    q_eff = dict(q)
                    for _k in (
                        "context_tier", "input_per_mtok", "output_per_mtok",
                        "cached_per_mtok", "cache_write_per_mtok",
                        "rate_source", "price_status", "quoted_at",
                    ):
                        if _k in effective_quote:
                            q_eff[_k] = effective_quote.get(_k)
                    _effective = True
                else:
                    q_eff = q
                    _effective = False
                ctx = self._entry_context(state, res, q_eff)
                bound_d = max(Decimal("0"), _ceil_micro_usd(_dec(res.get("upper_bound_usd"))))
                usage_count_conf = (
                    COUNT_EXACT if cost.usage_reported
                    else (COUNT_ADVISORY_ESTIMATE if cost.estimated_usd else COUNT_UNKNOWN)
                )

                cost_usage_status = str(
                    getattr(cost, "usage_status", "")
                    or ("complete" if cost.usage_reported else "missing")
                )
                cost_usage_complete = bool(
                    getattr(cost, "usage_complete", cost.usage_reported)
                )
                cost_missing_components = list(
                    getattr(cost, "missing_usage_components", ()) or ()
                )
                cost_prompt_estimated = bool(
                    getattr(cost, "prompt_tokens_estimated", False)
                )
                cost_completion_estimated = bool(
                    getattr(cost, "completion_tokens_estimated", False)
                )

                if (
                    is_strict
                    and cost.billing_mode == BILLING_METERED_API
                    and (not cost.usage_reported or cost.actual_usd is None)
                ):
                    # Retain worst-case bound and poison strict ledger so no
                    # further call runs on estimates.
                    partial_usage = cost_usage_status == "partial"
                    refusal_reason = (
                        "partial_usage_strict" if partial_usage
                        else "missing_usage_strict"
                    )
                    entry = {
                        "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                        "reservation_id": str(reservation_id),
                        "site": str(site or "call"),
                        "status": "ambiguous_retained",
                        "reason": refusal_reason,
                        "reserved_usd": float(bound_d),
                        "reserved_micro_usd": usd_to_micro(bound_d, rounding="ceil") or 0,
                        "wire_posts": int(res.get("wire_posts") or 0),
                        "actual_usd": None,
                        "actual_micro_usd": None,
                        "retained_liability_usd": float(bound_d),
                        "retained_liability_micro_usd": usd_to_micro(bound_d, rounding="ceil") or 0,
                        "estimated_usd": cost.estimated_usd,
                        "usage_reported": False,
                        "is_estimated": True,
                        "usage_complete": cost_usage_complete,
                        "usage_status": cost_usage_status,
                        "missing_usage_components": cost_missing_components,
                        "prompt_tokens_estimated": cost_prompt_estimated,
                        "completion_tokens_estimated": cost_completion_estimated,
                        "prompt_tokens": cost.prompt_tokens,
                        "completion_tokens": cost.completion_tokens,
                        "fresh_input_tokens": cost.fresh_input_tokens,
                        "cached_tokens": cost.cached_tokens,
                        "cache_write_tokens": cost.cache_write_tokens,
                        "reasoning_tokens": cost.reasoning_tokens,
                        # WP-9619 F07: persist the provider-reported total so
                        # detail rows never collapse it to an absent/derived 0.
                        "provider_total_tokens": cost.provider_total_tokens,
                        "input_cost_usd": cost.input_cost_usd,
                        "output_cost_usd": cost.output_cost_usd,
                        "cached_cost_usd": cost.cached_cost_usd,
                        "cache_write_cost_usd": cost.cache_write_cost_usd,
                        "reasoning_cost_usd": cost.reasoning_cost_usd,
                        "accepted_outcome": False,
                        "usage_count_confidence": COUNT_UNKNOWN,
                        "count_confidence": str(q.get("count_confidence") or COUNT_ADVISORY_ESTIMATE),
                        "unknown_components": list(q.get("unknown_components") or []),
                        "finish_reason": str(finish_reason or ""),
                        "timestamp": ts,
                        **ctx,
                    }
                    entry["price_status"] = cost.price_status
                    entry["effective_at"] = ts
                    entry["received_at"] = ts
                    entry["money_evidence"] = _money_evidence(
                        q_eff, cost, entry, effective=_effective)
                    state["entries"].append(entry)
                    state["poisoned"] = True
                    if partial_usage:
                        state["poison_reason"] = (
                            "provider reported incomplete usage under strict cap"
                        )
                        pending_refusal = (
                            "unknown_usage",
                            "Strict cost cap: the provider reported incomplete "
                            "usage, so actual cost is unknown; retaining "
                            "upper-bound liability and refusing further "
                            "dispatches.",
                        )
                    else:
                        state["poison_reason"] = (
                            "provider reported no usage under strict cap"
                        )
                        pending_refusal = (
                            "unknown_usage",
                            "Strict cost cap: the provider reported no usage, so "
                            "actual cost is unknown; retaining upper-bound "
                            "liability and refusing further dispatches.",
                        )
                else:
                    kwh, elec_usd = (
                        estimate_local_electricity(seconds)
                        if cost.billing_mode == BILLING_LOCAL_GPU
                        else (0.0, 0.0)
                    )
                    actual_d = (
                        _round_nano_usd(max(Decimal("0"), _dec(cost.actual_usd)))
                        if cost.actual_usd is not None else None
                    )
                    # Retain maximum liability for missing receipts / unknown
                    # exposure even in advisory mode.
                    retained_d = Decimal("0")
                    if cost.billing_mode == BILLING_METERED_API and actual_d is None:
                        retained_d = bound_d
                    # Cache savings: cached tokens priced below fresh input.
                    cache_saved = Decimal("0")
                    try:
                        p_in = to_decimal(quote_value(q, "input_per_mtok"))
                        p_cached = to_decimal(quote_value(q, "cached_per_mtok"))
                        if p_in is not None and p_cached is not None and cost.cached_tokens > 0:
                            diff = max(Decimal("0"), p_in - p_cached)
                            cache_saved = Decimal(int(cost.cached_tokens)) * diff / MILLION
                    except Exception:
                        cache_saved = Decimal("0")
                    actual_micro = (
                        usd_to_micro(actual_d, rounding="half_up") if actual_d is not None else None
                    )
                    entry = {
                        "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                        "reservation_id": str(reservation_id),
                        "site": str(site or "call"),
                        "status": "settled",
                        "reserved_usd": float(bound_d),
                        "reserved_micro_usd": usd_to_micro(bound_d, rounding="ceil") or 0,
                        "wire_posts": int(res.get("wire_posts") or 0),
                        "actual_usd": float(actual_d) if actual_d is not None else None,
                        "actual_micro_usd": actual_micro,
                        "retained_liability_usd": float(_round_nano_usd(retained_d)),
                        "retained_liability_micro_usd": usd_to_micro(retained_d, rounding="ceil") or 0,
                        "estimated_usd": cost.estimated_usd,
                        "usage_reported": cost.usage_reported,
                        "is_estimated": cost.is_estimated,
                        "usage_complete": cost_usage_complete,
                        "usage_status": cost_usage_status,
                        "missing_usage_components": cost_missing_components,
                        "prompt_tokens_estimated": cost_prompt_estimated,
                        "completion_tokens_estimated": cost_completion_estimated,
                        "price_status": cost.price_status,
                        "prompt_tokens": cost.prompt_tokens,
                        "completion_tokens": cost.completion_tokens,
                        "fresh_input_tokens": cost.fresh_input_tokens,
                        "cached_tokens": cost.cached_tokens,
                        "cache_write_tokens": cost.cache_write_tokens,
                        "reasoning_tokens": cost.reasoning_tokens,
                        # WP-9619 F07: persist the provider-reported total so
                        # detail rows never collapse it to an absent/derived 0.
                        "provider_total_tokens": cost.provider_total_tokens,
                        "provider_tool_usd": cost.provider_tool_usd,
                        "input_cost_usd": cost.input_cost_usd,
                        "output_cost_usd": cost.output_cost_usd,
                        "cached_cost_usd": cost.cached_cost_usd,
                        "cache_write_cost_usd": cost.cache_write_cost_usd,
                        "reasoning_cost_usd": cost.reasoning_cost_usd,
                        "cache_saved_usd": float(_round_nano_usd(cache_saved)),
                        "accepted_outcome": bool(accepted),
                        "usage_count_confidence": usage_count_conf,
                        "local_gpu_seconds": round(float(seconds or 0.0), 3) if cost.billing_mode == BILLING_LOCAL_GPU else 0.0,
                        "electricity_kwh_est": kwh,
                        "electricity_usd_est": elec_usd,
                        "flat_rate_quota_units": (cost.prompt_tokens + cost.completion_tokens) if cost.billing_mode == BILLING_FLAT_RATE_QUOTA else 0,
                        "finish_reason": str(finish_reason or ""),
                        "timestamp": ts,
                        **ctx,
                    }
                    # Cost-mode specific status fields from AttemptCost override.
                    entry["billing_mode"] = cost.billing_mode
                    entry["price_status"] = cost.price_status
                    # WP-9619: effective/received times + exact money evidence.
                    entry["effective_at"] = ts
                    entry["received_at"] = ts
                    entry["money_evidence"] = _money_evidence(
                        q_eff, cost, entry, effective=_effective)
                    state["entries"].append(entry)
                    return entry
        # Raise only AFTER the locked state has been atomically persisted.
        assert pending_refusal is not None
        raise StrictBudgetRefusal(pending_refusal[1], reason_code=pending_refusal[0])

    def import_receipt(
        self,
        source: "BillingLedger | str | Path | dict[str, Any]",
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Idempotently merge an exported receipt's entries (restart reconcile).

        Deduplicates by ``entry_id`` and by reservation_id, computes synthetic
        entry hashes before checking seen ids, lets settled supersede stale
        ambiguous_retained entries, and preserves outstanding reservations.
        """
        if isinstance(source, BillingLedger):
            receipt = source.export_receipt()
        elif isinstance(source, (str, Path)):
            receipt = json.loads(Path(source).read_text(encoding="utf-8"))
        elif isinstance(source, dict):
            receipt = source
        else:
            raise BillingError("import_receipt requires a ledger, path, or receipt dict")
        entries = receipt.get("entries") if isinstance(receipt, dict) else None
        if not isinstance(entries, list):
            entries = []
        ts = self._now(now)
        replaced = 0
        with self._locked_state(mutate=True) as state:
            merged, imported, duplicates, replaced = _merge_receipt_entries(
                state.get("entries") or [], entries
            )
            state["entries"] = merged
            settled_rids = {
                str(e.get("reservation_id") or "")
                for e in merged
                if isinstance(e, dict)
                and e.get("status") == "settled"
                and e.get("reservation_id")
            }
            finalized_rids = settled_rids | {
                str(e.get("reservation_id") or "")
                for e in merged
                if isinstance(e, dict)
                and e.get("status") in ("ambiguous_retained", "released_unbilled")
                and e.get("reservation_id")
            }
            state_active = state.setdefault("active_reservations", {})
            for rid in list(state_active.keys()):
                if rid in finalized_rids:
                    state_active.pop(rid, None)
            for act in receipt.get("active_reservations") or []:
                if not isinstance(act, dict):
                    continue
                rid = str(act.get("reservation_id") or "")
                if not rid or rid in state_active or rid in finalized_rids:
                    continue
                rec = dict(act)
                rec.setdefault("reservation_id", rid)
                rec.setdefault("upper_bound_usd", 0.0)
                rec.setdefault("reserved_at", ts)
                rec.setdefault("project_id", str(receipt.get("project_id") or state.get("project_id") or ""))
                rec.setdefault("root_task_id", str(receipt.get("root_task_id") or state.get("root_task_id") or ""))
                rec.setdefault("quote", {})
                state_active[rid] = rec
            if receipt.get("poisoned") and _state_is_strict(state):
                state["poisoned"] = True
                state["poison_reason"] = str(
                    state.get("poison_reason") or receipt.get("poison_reason") or "imported poisoned receipt"
                )
            totals = self._compute_totals(state)
        return {
            "imported": imported,
            "duplicates_skipped": duplicates,
            "replaced": replaced,
            "totals": totals,
        }

    # Common aliases used by reconciliation callers.
    reconcile_export = import_receipt
    merge_export = import_receipt

    @staticmethod
    def _effective_limits(state: dict[str, Any]) -> dict[str, Any]:
        """Expose effective cost limits and their scope.

        ``max_cost_usd`` is a per-task (root-ledger) boundary; ``max_reservation_usd``
        is the per-call liability bound and defaults to the hard ``$2.00``
        safety ceiling.  ``--max-cost`` changes the task budget only and never
        raises that per-call ceiling.
        """
        cap = float(state.get("max_cost_usd") or 0.0)
        per_call = float(state.get("max_reservation_usd") or 0.0)
        hard_default = abs(per_call - float(MAX_LIABILITY_RESERVATION_USD)) <= 1e-9
        return {
            "scope": "task",
            "max_cost_scope": "task",
            "max_cost_usd": cap,
            "per_call_liability_bound_usd": per_call,
            "max_liability_usd": per_call,
            "hard_liability_ceiling_usd": float(MAX_LIABILITY_RESERVATION_USD),
            "per_call_bound_is_hard_default": bool(hard_default),
            "max_cost_raises_per_call_bound": False,
            "daily_limit_usd": float(state.get("daily_limit_usd") or 0.0),
            "project_limits_usd": {
                str(k): float(v)
                for k, v in (state.get("project_limits_usd") or {}).items()
            },
        }

    def refresh(self) -> dict[str, Any]:
        """Reload authoritative persisted spend, caps and mode under lock.

        Used before retries so a stale in-memory handle reflects durable
        accounting (including spend recorded by another client/process) rather
        than reusing a stale cached cap. Returns the live snapshot.
        """
        with self._locked_state(mutate=False) as state:
            if not getattr(self, "_read_only", False):
                self._budget_mode = str(
                    state.get("budget_mode") or BUDGET_MODE_ADVISORY)
                self._max_cost_usd = float(state.get("max_cost_usd") or 0.0)
                self._currency = str(state.get("currency") or "USD")
                self._daily_limit_usd = float(
                    state.get("daily_limit_usd") or 0.0)
                self._max_reservation_usd = float(
                    state.get("max_reservation_usd") or 0.0)
                self._project_limits_usd = dict(
                    state.get("project_limits_usd") or {})
            return self._summary_from_state(state, now=self._now(None))

    def _summary_from_state(
        self,
        state: dict[str, Any],
        *,
        now: float | None = None,
        remaining_attempts: int | None = None,
        project_id: str | None = None,
        root_task_id: str | None = None,
    ) -> dict[str, Any]:
        ts = self._now(now)
        day = _day_key(ts)
        totals = self._compute_totals(state, project_id=project_id, root_task_id=root_task_id)
        daily = self._compute_totals(
            state, day=day, project_id=project_id, root_task_id=root_task_id
        )
        cap = float(state.get("max_cost_usd") or 0.0)
        cap_d = _dec(cap)
        committed_d = _dec(totals["total_committed_usd"])
        is_strict = _state_is_strict(state)
        poisoned = bool(state.get("poisoned"))
        ok = True
        reason = ""
        if is_strict and poisoned:
            ok = False
            reason = str(state.get("poison_reason") or "poisoned")
        elif is_strict and cap > 0 and committed_d >= cap_d - Decimal("1e-12"):
            ok = False
            reason = "cap_exceeded"
        remaining = _f_usd(max(Decimal("0"), cap_d - committed_d)) if cap > 0 else None
        daily_limit_d = _dec(state.get("daily_limit_usd"))
        daily_limit = float(daily_limit_d)
        daily_committed_d = _dec(daily["total_committed_usd"])
        if daily_limit > 0:
            daily_remaining = _f_usd(max(Decimal("0"), daily_limit_d - daily_committed_d))
            if ok and is_strict and daily_committed_d >= daily_limit_d - Decimal("1e-12"):
                ok = False
                reason = reason or "daily_cap_exceeded"
        else:
            daily_remaining = None
        if ok and is_strict:
            for _pid, _plim in (state.get("project_limits_usd") or {}).items():
                _plim_d = _dec(_plim)
                if _plim_d <= 0:
                    continue
                _pt = self._compute_totals(
                    state, project_id=str(_pid), root_task_id=root_task_id
                )
                if _dec(_pt["total_committed_usd"]) >= _plim_d - Decimal("1e-12"):
                    ok = False
                    reason = "project_cap_exceeded"
                    break

        # Advisory forecast: observed average settled cost times expected
        # remaining attempts (default 1) or the largest recent call bound.
        settled_n = int(totals.get("settled_attempts") or 0)
        expected_remaining = int(remaining_attempts) if remaining_attempts is not None else 1
        avg = (
            _dec(totals["metered_api_usd"]) / Decimal(settled_n)
            if settled_n > 0 else Decimal("0")
        )
        forecast = _round_nano_usd(max(Decimal("0"), avg * Decimal(max(0, expected_remaining))))
        by_root: dict[str, dict[str, Any]] = {}
        by_project: dict[str, dict[str, Any]] = {}
        by_provider: dict[str, dict[str, Any]] = {}
        by_client: dict[str, dict[str, Any]] = {}
        by_scheduled: dict[str, dict[str, Any]] = {}
        by_role: dict[str, dict[str, Any]] = {}
        by_child: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}
        by_site: dict[str, dict[str, Any]] = {}
        seen_bucket_ids: set[str] = set()
        for ent in state.get("entries") or ():
            if not isinstance(ent, dict):
                continue
            if project_id and str(ent.get("project_id") or "") != str(project_id):
                continue
            if root_task_id and str(ent.get("root_task_id") or "") != str(root_task_id):
                continue
            eid = str(ent.get("entry_id") or "")
            if eid and eid in seen_bucket_ids:
                continue
            if eid:
                seen_bucket_ids.add(eid)
            eb = _bucket_accumulate(ent)
            keys = [
                (by_root, str(ent.get("root_task_id") or state.get("root_task_id") or "root")),
                (by_project, str(ent.get("project_id") or state.get("project_id") or "default")),
                (by_provider, str(ent.get("provider") or "unknown")),
                (by_client, str(ent.get("client_id") or "local")),
                (by_scheduled, str(ent.get("scheduled_task_id") or "interactive")),
                (by_role, str(ent.get("role") or ("coordinator" if _is_coordinator_entry(ent) else "worker"))),
                (by_child, str(ent.get("child_id") or "root")),
                (by_model, str(ent.get("model") or "unknown")),
                (by_site, str(ent.get("site") or "call")),
            ]
            for bucket_map, key in keys:
                _bucket_add(bucket_map.setdefault(key, _bucket_template()), eb)

        return {
            "schema_version": SCHEMA_VERSION,
            "root_task_id": str(state["root_task_id"]),
            "root_task_ids": sorted((state.get("root_task_ids") or {}).keys()),
            "project_id": str(state.get("project_id") or ""),
            "projects": list(state.get("projects") or []),
            "ledger_path": str(self.ledger_path),
            "budget_mode": str(state["budget_mode"]),
            "budget_scope": "task",
            "strict": is_strict,
            "max_cost_usd": cap,
            "max_liability_usd": float(state.get("max_reservation_usd") or 0.0),
            "max_reservation_usd": float(state.get("max_reservation_usd") or 0.0),
            "effective_limits": self._effective_limits(state),
            "daily_limit_usd": daily_limit,
            "currency": str(state.get("currency") or "USD"),
            "spent_usd": totals["metered_api_usd"],
            "settled_usd": totals["metered_api_usd"],
            "reserved_usd": totals["reserved_usd"],
            "outstanding_usd": totals["reserved_usd"],
            "ambiguous_liability_usd": totals["ambiguous_liability_usd"],
            "unknown_usd": totals["unknown_usd"],
            "unknown_exposure_usd": totals["unknown_exposure_usd"],
            "committed_usd": totals["total_committed_usd"],
            "remaining_usd": remaining,
            "headroom_usd": remaining,
            "daily_spent_usd": daily["metered_api_usd"],
            "daily_reserved_usd": daily["reserved_usd"],
            "daily_unknown_usd": daily["unknown_usd"],
            "daily_committed_usd": daily["total_committed_usd"],
            "daily_remaining_usd": daily_remaining,
            "daily_headroom_usd": daily_remaining,
            "day": day,
            "daily_limit_active": daily_limit > 0,
            "forecast_usd": float(forecast),
            "forecast_advisory": True,
            "forecast_basis": {
                "observed_settled_attempts": settled_n,
                "observed_avg_attempt_usd": _f_usd(avg) if settled_n else 0.0,
                "expected_remaining_attempts": max(0, expected_remaining),
                "kind": "advisory_observed_average_not_guarantee",
            },
            "coordinator_usd": totals["coordinator_usd"],
            "coordinator_share": totals["coordinator_share"],
            "cache_read_usd": totals["cache_read_usd"],
            "cache_write_usd": totals["cache_write_usd"],
            "cache_cost_usd": totals["cache_cost_usd"],
            "cache_share": totals["cache_share"],
            "cache_saved_usd": totals["cache_saved_usd"],
            "cache_costs": {
                "read_usd": totals["cache_read_usd"],
                "write_usd": totals["cache_write_usd"],
                "total_usd": totals["cache_cost_usd"],
                "share": totals["cache_share"],
                "saved_advisory_usd": totals["cache_saved_usd"],
            },
            "accepted_outcomes": totals["accepted_outcomes"],
            "cost_per_accepted_outcome_usd": totals["cost_per_accepted_outcome_usd"],
            "provider_switches": totals["provider_switches"],
            "missing_receipts": totals["missing_receipts"],
            "refused_unknown_pricing": totals["refused_unknown_pricing"],
            "poisoned": poisoned,
            "poison_reason": str(state.get("poison_reason") or ""),
            "ok": ok,
            "reason": reason,
            "active_reservations": sum(
                1
                for _r in (state.get("active_reservations") or {}).values()
                if isinstance(_r, dict)
                and (not project_id or str(_r.get("project_id") or "") == str(project_id))
                and (not root_task_id or str(_r.get("root_task_id") or "") == str(root_task_id))
            ),
            "totals": totals,
            "by_root": _finalize_buckets(by_root),
            "by_project": _finalize_buckets(by_project),
            "by_provider": _finalize_buckets(by_provider),
            "by_client": _finalize_buckets(by_client),
            "by_scheduled_task": _finalize_buckets(by_scheduled),
            "by_role": _finalize_buckets(by_role),
            "by_child": _finalize_buckets(by_child),
            "by_model": _finalize_buckets(by_model),
            "by_site": _finalize_buckets(by_site),
            "provider_estimate_is_guarantee": False,
            "disclaimer": (
                "Provider usage/cost figures are estimates until reconciled with "
                "provider invoices; only durable local receipt entries are exact."
            ),
            "outside_control": {
                "flat_rate_quota_calls": totals["flat_rate_quota_calls"],
                "flat_rate_quota_tokens": totals["flat_rate_quota_tokens"],
                "local_gpu_calls": totals["local_gpu_calls"],
                "local_gpu_seconds": totals["local_gpu_seconds"],
                "electricity_usd_est": totals["electricity_usd_est"],
                "unreconciled_unknown_usd": totals["unknown_usd"],
                "provider_invoice_variance": "unknown (requires provider invoice)",
                "external_product_calls": "not in Pedacito ledger unless explicitly recorded",
                "note": (
                    "Local GPU/electricity, flat-rate quotas, external/hosted product "
                    "calls outside Pedacito, provider discounts/invoices and separate "
                    "planning chats are outside this ledger's metered total."
                ),
            },
        }

    def live_usage_summary(
        self,
        *,
        root_task_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Live own/subagent token + USD breakdown for the running job.

        WP-9902 additive read-only helper used by the GUI live telemetry bar.
        It reads the durable ledger without mutating it and splits settled
        entries into coordinator (own) and delegated child (subagent) buckets,
        preserving cached/reasoning token attribution when present.
        """
        scope_root = str(root_task_id or "").strip()
        with self._locked_state(mutate=False) as state:
            own = {"input": 0, "cached": 0, "cache_write": 0,
                   "output": 0, "reasoning": 0}
            child = {"input": 0, "cached": 0, "cache_write": 0,
                     "output": 0, "reasoning": 0}
            own_fresh = 0
            child_fresh = 0
            own_calls = 0
            child_calls = 0
            own_cost = Decimal("0")
            child_cost = Decimal("0")
            seen: set[str] = set()
            for ent in state.get("entries") or ():
                if not isinstance(ent, dict):
                    continue
                if scope_root and str(ent.get("root_task_id") or "") != scope_root:
                    continue
                eid = str(ent.get("entry_id") or "")
                if eid and eid in seen:
                    continue
                if eid:
                    seen.add(eid)
                status = str(ent.get("status") or "")
                if status not in ("settled", "ambiguous_retained"):
                    continue
                is_child = not _is_coordinator_entry(ent)
                bucket = child if is_child else own
                prompt_n = int(ent.get("prompt_tokens") or 0)
                cached_n = int(ent.get("cached_tokens") or 0)
                write_n = int(ent.get("cache_write_tokens") or 0)
                bucket["input"] += prompt_n
                bucket["cached"] += cached_n
                bucket["cache_write"] += write_n
                bucket["output"] += int(ent.get("completion_tokens") or 0)
                bucket["reasoning"] += int(ent.get("reasoning_tokens") or 0)
                try:
                    fresh_n = int(ent.get("fresh_input_tokens"))
                except (TypeError, ValueError):
                    fresh_n = max(0, prompt_n - cached_n - write_n)
                if fresh_n < 0:
                    fresh_n = max(0, prompt_n - cached_n - write_n)
                if is_child:
                    child_fresh += fresh_n
                    child_calls += 1
                else:
                    own_fresh += fresh_n
                    own_calls += 1
                amt = ent.get("actual_usd")
                if amt is None:
                    amt = (ent.get("estimated_usd")
                           if status == "settled"
                           else ent.get("retained_liability_usd"))
                amt_d = _dec(amt)
                if amt_d < 0:
                    amt_d = Decimal("0")
                if is_child:
                    child_cost += amt_d
                else:
                    own_cost += amt_d
            strict = _state_is_strict(state)
            cap_val = float(state.get("max_cost_usd") or 0.0)
            cap_usd = cap_val if strict and cap_val > 0 else None
            own_f = _f_usd(own_cost)
            child_f = _f_usd(child_cost)
            inclusive_f = _f_usd(own_cost + child_cost)
            remaining = (
                max(0.0, round(cap_usd - inclusive_f, 9))
                if cap_usd is not None else None
            )
            totals = self._compute_totals(
                state, root_task_id=scope_root or None)
            return {
                "own_tokens": {
                    **own, "total": own["input"] + own["output"],
                },
                "subagent_tokens": {
                    **child, "total": child["input"] + child["output"],
                },
                "own_fresh_input_tokens": own_fresh,
                "subagent_fresh_input_tokens": child_fresh,
                "fresh_input_tokens": own_fresh + child_fresh,
                "calls": own_calls + child_calls,
                "own_calls": own_calls,
                "subagent_calls": child_calls,
                "cost_usd": own_f,
                "subagent_cost_usd": child_f,
                "inclusive_cost_usd": inclusive_f,
                "cap_usd": cap_usd,
                "remaining_usd": remaining,
                "strict": strict,
                "budget_mode": str(state.get("budget_mode") or BUDGET_MODE_ADVISORY),
                "committed_usd": float(totals.get("total_committed_usd") or 0.0),
                "attempts": int(totals.get("attempts") or 0),
                "revision": int(state.get("revision") or 0),
                "poisoned": bool(state.get("poisoned")),
            }

    def usage_for_child(
        self,
        child_id: str,
        *,
        root_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Token/cost totals recorded for one delegated child id (or all)."""
        cid = str(child_id or "").strip()
        scope_root = str(root_task_id or "").strip()
        if not cid:
            return {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
                    "calls": 0, "matched": False}
        with self._locked_state(mutate=False) as state:
            tokens_in = 0
            tokens_out = 0
            cost = Decimal("0")
            calls = 0
            matched = False
            seen: set[str] = set()
            for ent in state.get("entries") or ():
                if not isinstance(ent, dict):
                    continue
                if scope_root and str(ent.get("root_task_id") or "") != scope_root:
                    continue
                if str(ent.get("child_id") or "").strip() != cid:
                    continue
                eid = str(ent.get("entry_id") or "")
                if eid and eid in seen:
                    continue
                if eid:
                    seen.add(eid)
                status = str(ent.get("status") or "")
                if status not in ("settled", "ambiguous_retained"):
                    continue
                matched = True
                calls += 1
                tokens_in += int(ent.get("prompt_tokens") or 0)
                tokens_out += int(ent.get("completion_tokens") or 0)
                amt = ent.get("actual_usd")
                if amt is None:
                    amt = (ent.get("estimated_usd")
                           if status == "settled"
                           else ent.get("retained_liability_usd"))
                amt_d = _dec(amt)
                if amt_d > 0:
                    cost += amt_d
            return {
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "cost_usd": _f_usd(cost),
                "calls": calls,
                "matched": matched,
            }

    def snapshot(
        self,
        *,
        now: float | None = None,
        remaining_attempts: int | None = None,
        project_id: str | None = None,
        root_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Return a JSON-safe live summary reloaded from disk under lock."""
        with self._locked_state(mutate=False) as state:
            return self._summary_from_state(
                state,
                now=now,
                remaining_attempts=remaining_attempts,
                project_id=project_id,
                root_task_id=root_task_id,
            )

    def summary(
        self,
        *,
        now: float | None = None,
        remaining_attempts: int | None = None,
        project_id: str | None = None,
        root_task_id: str | None = None,
    ) -> dict[str, Any]:
        return self.snapshot(
            now=now,
            remaining_attempts=remaining_attempts,
            project_id=project_id,
            root_task_id=root_task_id,
        )

    def export_receipt(
        self,
        *,
        output_path: str | Path | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Export one redacted machine-readable receipt for this ledger."""
        with self._locked_state(mutate=False) as state:
            receipt = _build_receipt_from_state(state, now=self._now(now))
        if output_path is not None:
            _atomic_write_json(Path(output_path), receipt)
        return receipt


def quote_value(q: dict[str, Any], key: str) -> Any:
    if isinstance(q, dict):
        return q.get(key)
    return getattr(q, key, None)


def _f_usd(value: Decimal) -> float:
    return float(_round_nano_usd(max(Decimal("0"), value)))


def _bucket_accumulate(ent: dict[str, Any]) -> dict[str, Any]:
    b = _bucket_template()
    b["attempts"] = 1
    status = str(ent.get("status") or "")
    mode = str(ent.get("billing_mode") or BILLING_METERED_API)
    if status == "settled" and mode == BILLING_METERED_API:
        if ent.get("actual_usd") is not None:
            b["metered_api_usd"] = _dec(ent.get("actual_usd"))
            if ent.get("accepted_outcome", True):
                b["accepted_outcomes"] = 1
            if _is_coordinator_entry(ent):
                b["coordinator_usd"] = _dec(ent.get("actual_usd"))
            b["cache_read_usd"] = _dec(ent.get("cached_cost_usd"))
            b["cache_write_usd"] = _dec(ent.get("cache_write_cost_usd"))
            b["cache_cost_usd"] = b["cache_read_usd"] + b["cache_write_usd"]
        else:
            b["unknown_usd"] = _dec(ent.get("retained_liability_usd"))
    elif status == "ambiguous_retained":
        b["ambiguous_liability_usd"] = _dec(ent.get("retained_liability_usd"))
        b["unknown_usd"] = b["ambiguous_liability_usd"]
    b["prompt_tokens"] = int(ent.get("prompt_tokens") or 0)
    b["completion_tokens"] = int(ent.get("completion_tokens") or 0)
    b["cached_tokens"] = int(ent.get("cached_tokens") or 0)
    b["cache_write_tokens"] = int(ent.get("cache_write_tokens") or 0)
    b["reasoning_tokens"] = int(ent.get("reasoning_tokens") or 0)
    return b


def _bucket_add(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for k, v in src.items():
        if isinstance(v, Decimal) or isinstance(dst.get(k), Decimal):
            dst[k] = _dec(dst.get(k)) + _dec(v)
        else:
            dst[k] = (dst.get(k) or 0) + v


def _finalize_buckets(bucket_map: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for key, b in bucket_map.items():
        row: dict[str, Any] = {}
        for k, v in b.items():
            if isinstance(v, Decimal):
                row[k] = _f_usd(v)
            else:
                row[k] = v
        row["cost_per_accepted_outcome_usd"] = (
            _f_usd(_dec(row["metered_api_usd"]) / Decimal(row["accepted_outcomes"]))
            if row.get("accepted_outcomes") else None
        )
        out[key] = row
    return out


def _build_receipt_from_state(state: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    totals = BillingLedger._compute_totals(state)
    by_child: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_site: dict[str, dict[str, Any]] = {}
    by_root: dict[str, dict[str, Any]] = {}
    by_project: dict[str, dict[str, Any]] = {}
    by_provider: dict[str, dict[str, Any]] = {}
    by_client: dict[str, dict[str, Any]] = {}
    by_scheduled: dict[str, dict[str, Any]] = {}
    by_role: dict[str, dict[str, Any]] = {}

    seen_ids: set[str] = set()
    entries: list[dict[str, Any]] = []
    for ent in state.get("entries") or ():
        if not isinstance(ent, dict):
            continue
        eid = str(ent.get("entry_id") or "")
        if eid and eid in seen_ids:
            continue
        if eid:
            seen_ids.add(eid)
        entries.append(dict(ent))

        eb = _bucket_accumulate(ent)
        key_tuples = [
            (by_child, str(ent.get("child_id") or "root")),
            (by_model, str(ent.get("model") or "unknown")),
            (by_site, str(ent.get("site") or "call")),
            (by_root, str(ent.get("root_task_id") or state.get("root_task_id") or "root")),
            (by_project, str(ent.get("project_id") or state.get("project_id") or "default")),
            (by_provider, str(ent.get("provider") or "unknown")),
            (by_client, str(ent.get("client_id") or "local")),
            (by_scheduled, str(ent.get("scheduled_task_id") or "interactive")),
            (by_role, str(ent.get("role") or ("coordinator" if _is_coordinator_entry(ent) else "worker"))),
        ]
        for bucket_map, key in key_tuples:
            _bucket_add(bucket_map.setdefault(key, _bucket_template()), eb)

    active = [
        {
            "reservation_id": str(r.get("reservation_id") or k),
            "attempt_id": str(r.get("attempt_id") or ""),
            "request_id": str(r.get("request_id") or ""),
            "child_id": str(r.get("child_id") or ""),
            "root_task_id": str(r.get("root_task_id") or ""),
            "project_id": str(r.get("project_id") or ""),
            "pid": r.get("pid"),
            "state": str(r.get("state") or "reserved"),
            "upper_bound_usd": float(r.get("upper_bound_usd") or 0.0),
            "upper_bound_micro_usd": int(r.get("upper_bound_micro_usd") or usd_to_micro(r.get("upper_bound_usd") or 0.0, rounding="ceil") or 0),
            "model": str((r.get("quote") or {}).get("model") or ""),
        }
        for k, r in (state.get("active_reservations") or {}).items()
        if isinstance(r, dict)
    ]

    cap = float(state.get("max_cost_usd") or 0.0)
    cap_d = _dec(cap)
    remaining = _f_usd(max(Decimal("0"), cap_d - _dec(totals["total_committed_usd"]))) if cap > 0 else None
    day = _day_key(now)
    daily = BillingLedger._compute_totals(state, day=day)
    daily_limit = float(state.get("daily_limit_usd") or 0.0)
    daily_remaining = (
        _f_usd(max(Decimal("0"), _dec(daily_limit) - _dec(daily["total_committed_usd"])))
        if daily_limit > 0 else None
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "root_task_id": str(state.get("root_task_id") or ""),
        "root_task_ids": sorted((state.get("root_task_ids") or {}).keys()),
        "project_id": str(state.get("project_id") or ""),
        "projects": list(state.get("projects") or []),
        "budget_mode": str(state.get("budget_mode") or BUDGET_MODE_ADVISORY),
        "budget_scope": "task",
        "max_cost_usd": cap,
        "max_liability_usd": float(state.get("max_reservation_usd") or 0.0),
        "max_reservation_usd": float(state.get("max_reservation_usd") or 0.0),
        "effective_limits": BillingLedger._effective_limits(state),
        "daily_limit_usd": daily_limit,
        "currency": str(state.get("currency") or "USD"),
        "poisoned": bool(state.get("poisoned")),
        "poison_reason": str(state.get("poison_reason") or ""),
        "totals": totals,
        "settled_usd": totals["metered_api_usd"],
        "outstanding_usd": totals["reserved_usd"],
        "unknown_usd": totals["unknown_usd"],
        "headroom_usd": remaining,
        "remaining_usd": remaining,
        "daily": {
            "day": day,
            "limit_usd": daily_limit,
            "spent_usd": daily["metered_api_usd"],
            "reserved_usd": daily["reserved_usd"],
            "unknown_usd": daily["unknown_usd"],
            "committed_usd": daily["total_committed_usd"],
            "remaining_usd": daily_remaining,
            "rollover": daily["total_committed_usd"] == 0.0 and daily["metered_api_usd"] == 0.0,
        },
        "coordinator_usd": totals["coordinator_usd"],
        "coordinator_share": totals["coordinator_share"],
        "cache_read_usd": totals["cache_read_usd"],
        "cache_write_usd": totals["cache_write_usd"],
        "cache_cost_usd": totals["cache_cost_usd"],
        "cache_share": totals["cache_share"],
        "cache_costs": {
            "read_usd": totals["cache_read_usd"],
            "write_usd": totals["cache_write_usd"],
            "total_usd": totals["cache_cost_usd"],
            "share": totals["cache_share"],
            "saved_advisory_usd": totals["cache_saved_usd"],
        },
        "accepted_outcomes": totals["accepted_outcomes"],
        "cost_per_accepted_outcome_usd": totals["cost_per_accepted_outcome_usd"],
        "provider_switches": totals["provider_switches"],
        "missing_receipts": totals["missing_receipts"],
        "by_child": _finalize_buckets(by_child),
        "by_model": _finalize_buckets(by_model),
        "by_site": _finalize_buckets(by_site),
        "by_root": _finalize_buckets(by_root),
        "by_project": _finalize_buckets(by_project),
        "by_provider": _finalize_buckets(by_provider),
        "by_client": _finalize_buckets(by_client),
        "by_scheduled_task": _finalize_buckets(by_scheduled),
        "by_role": _finalize_buckets(by_role),
        "active_reservations": active,
        "entries": entries,
        "settled_attempts": totals["settled_attempts"],
        "provider_estimate_is_guarantee": False,
        "forecast_usd": float(
            _round_nano_usd(
                _dec(totals["metered_api_usd"]) / Decimal(totals["settled_attempts"])
                if totals["settled_attempts"] else Decimal("0")
            )
        ),
        "forecast_advisory": True,
        "forecast_basis": {
            "observed_settled_attempts": totals["settled_attempts"],
            "expected_remaining_attempts": 1,
            "kind": "advisory_observed_average_not_guarantee",
        },
        "disclaimer": (
            "Provider usage/cost figures are estimates until reconciled with "
            "provider invoices; only durable local receipt entries are exact."
        ),
        "outside_control": {
            "flat_rate_quota_calls": totals["flat_rate_quota_calls"],
            "flat_rate_quota_tokens": totals["flat_rate_quota_tokens"],
            "local_gpu_calls": totals["local_gpu_calls"],
            "local_gpu_seconds": totals["local_gpu_seconds"],
            "electricity_usd_est": totals["electricity_usd_est"],
            "unreconciled_unknown_usd": totals["unknown_usd"],
            "provider_invoice_variance": "unknown (requires provider invoice)",
            "note": (
                "Local GPU/electricity, flat-rate quotas, external/hosted product "
                "calls outside Pedacito, provider discounts/invoices and separate "
                "planning chats are outside this ledger's metered total."
            ),
        },
        "exported_at": now if now is not None else time.time(),
    }


def export_receipt(
    source: BillingLedger | str | Path,
    *,
    output_path: str | Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Export a machine-readable JSON receipt from a :class:`BillingLedger` or file path."""
    if isinstance(source, BillingLedger):
        return source.export_receipt(output_path=output_path, now=now)
    path = Path(source)
    state = json.loads(path.read_text(encoding="utf-8"))
    receipt = _build_receipt_from_state(state, now=now)
    if output_path is not None:
        _atomic_write_json(Path(output_path), receipt)
    return receipt


def reconcile_receipts(
    *sources: BillingLedger | str | Path | dict[str, Any],
    provider_total_usd: float | None = None,
) -> dict[str, Any]:
    """Reconcile multiple exports/ledgers into unique totals without double count.

    Preserves outstanding ``active_reservations`` and lets ``settled`` entries
    supersede stale ``ambiguous_retained`` entries sharing an entry/reservation.
    """
    merged_entries: list[dict[str, Any]] = []
    active: dict[str, dict[str, Any]] = {}
    duplicates = 0
    replaced = 0
    for source in sources:
        if isinstance(source, BillingLedger):
            receipt = source.export_receipt()
        elif isinstance(source, (str, Path)):
            receipt = json.loads(Path(source).read_text(encoding="utf-8"))
        elif isinstance(source, dict):
            receipt = source
        else:
            continue
        merged_entries, _imported, _dup, _replaced = _merge_receipt_entries(
            merged_entries, receipt.get("entries") or []
        )
        duplicates += _dup
        replaced += _replaced
        for act in receipt.get("active_reservations") or []:
            if not isinstance(act, dict):
                continue
            rid = str(act.get("reservation_id") or "")
            if not rid or rid in active:
                continue
            rec = dict(act)
            rec.setdefault("reservation_id", rid)
            rec.setdefault("upper_bound_usd", 0.0)
            active[rid] = rec
    finalized_rids = {
        str(e.get("reservation_id") or "")
        for e in merged_entries
        if isinstance(e, dict)
        and e.get("status") in ("settled", "ambiguous_retained", "released_unbilled")
        and e.get("reservation_id")
    }
    active = {rid: rec for rid, rec in active.items() if rid not in finalized_rids}
    state = {"entries": merged_entries, "active_reservations": active}
    totals = BillingLedger._compute_totals(state)
    provider_d = to_decimal(provider_total_usd)
    variance = None
    if provider_d is not None:
        variance = float(_round_nano_usd(provider_d - _dec(totals["metered_api_usd"])))
    return {
        "unique_entries": len(merged_entries),
        "duplicates_skipped": duplicates,
        "replaced_entries": replaced,
        "active_reservations": list(active.values()),
        "totals": totals,
        "provider_total_usd": float(provider_d) if provider_d is not None else None,
        "variance_usd": variance,
        "reconciled": (abs(variance) < 1e-9) if variance is not None else None,
    }


reconcile_totals = reconcile_receipts


def aggregate_ledgers(
    sources: list[BillingLedger | str | Path],
) -> dict[str, Any]:
    """Aggregate totals across ledgers/roots/projects without double counting."""
    return reconcile_receipts(*sources)


def outside_control_summary(
    source: BillingLedger | str | Path | dict[str, Any],
    *,
    external_product_calls_usd: float = 0.0,
) -> dict[str, Any]:
    """Report traffic/spend outside Pedacito's metered ledger control."""
    if isinstance(source, BillingLedger):
        receipt = source.export_receipt()
    elif isinstance(source, (str, Path)):
        receipt = json.loads(Path(source).read_text(encoding="utf-8"))
    elif isinstance(source, dict):
        receipt = source
    else:
        receipt = {}
    totals = receipt.get("totals") or {}
    ext = max(0.0, float(external_product_calls_usd or 0.0))
    pedacito_usd = float(totals.get("metered_api_usd") or 0.0)
    return {
        "pedacito_metered_usd": pedacito_usd,
        "external_product_calls_usd": ext,
        "reconstructed_total_usd": round(pedacito_usd + ext, 9),
        "outside_pedacito_control": {
            "external_product_calls_usd": ext,
            "local_gpu_calls": int(totals.get("local_gpu_calls") or 0),
            "local_gpu_seconds": float(totals.get("local_gpu_seconds") or 0.0),
            "electricity_usd_est": float(totals.get("electricity_usd_est") or 0.0),
            "flat_rate_quota_calls": int(totals.get("flat_rate_quota_calls") or 0),
            "unreconciled_unknown_usd": float(totals.get("unknown_usd") or 0.0),
            "provider_invoice_or_discount_variance": "unknown (requires provider invoice)",
            "separate_planning_chats_audit_future_work": "excluded",
        },
    }


# ------------------------------------------------------- context binding


def create_task_ledger(
    root_task_id: str | None = None,
    *,
    max_cost_usd: float = 0.0,
    strict: bool = False,
    budget_dir: str | Path | None = None,
    workspace_root: str | Path | None = None,
    ledger_path: str | Path | None = None,
    project_id: str = "",
    daily_limit_usd: float = 0.0,
    daily_cap_usd: float | None = None,
    max_reservation_usd: float | None = None,
    max_liability_usd: float | None = None,
    project_limits_usd: dict[str, float] | None = None,
    clock=None,
) -> BillingLedger:
    """Create or reopen a durable :class:`BillingLedger` for a task or shared cap."""
    task_id = str(root_task_id or "").strip() or f"task_{uuid.uuid4().hex[:16]}"
    if ledger_path is not None:
        path = Path(ledger_path)
    else:
        from . import instance_paths
        if budget_dir is not None:
            bdir = Path(budget_dir)
        elif workspace_root is not None:
            bdir = instance_paths.project_state_dir(Path(workspace_root)) / "billing"
        else:
            bdir = instance_paths.project_state_dir(Path.cwd()) / "billing"
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", task_id).strip("_") or "default"
        path = bdir / f"{safe_id}.json"
    return BillingLedger(
        path,
        root_task_id=task_id,
        max_cost_usd=max_cost_usd,
        strict=strict,
        project_id=project_id,
        daily_limit_usd=daily_limit_usd,
        daily_cap_usd=daily_cap_usd,
        max_reservation_usd=max_reservation_usd,
        max_liability_usd=max_liability_usd,
        project_limits_usd=project_limits_usd,
        clock=clock,
    )


def create_project_ledger(
    project_id: str,
    *,
    max_cost_usd: float = 0.0,
    strict: bool = False,
    daily_limit_usd: float = 0.0,
    max_reservation_usd: float | None = None,
    budget_dir: str | Path | None = None,
    workspace_root: str | Path | None = None,
    ledger_path: str | Path | None = None,
) -> BillingLedger:
    """Create/reopen a durable ledger shared by all roots in one project."""
    pid = str(project_id or "").strip() or "default"
    safe_pid = re.sub(r"[^A-Za-z0-9_.-]+", "_", pid).strip("_") or "default"
    if ledger_path is None:
        if budget_dir is not None:
            bdir = Path(budget_dir)
        else:
            from . import instance_paths
            bdir = instance_paths.project_state_dir(Path(workspace_root or Path.cwd())) / "billing"
        ledger_path = bdir / f"project_{safe_pid}.json"
    return BillingLedger(
        ledger_path,
        root_task_id=f"project:{pid}",
        max_cost_usd=max_cost_usd,
        strict=strict,
        project_id=pid,
        daily_limit_usd=daily_limit_usd,
        max_reservation_usd=max_reservation_usd,
    )


def configured_daily_limit_usd(cfg) -> float:
    """The configured ``daily_max_cost`` cap (USD, 0 = no daily limit)."""
    try:
        return max(0.0, float(getattr(cfg, "daily_max_cost", 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def bind_ledger(ledger: BillingLedger | None, cfg=None) -> contextvars.Token:
    """Bind ``ledger`` to the current execution context and optionally ``cfg``."""
    if cfg is not None:
        try:
            setattr(cfg, "_billing_ledger", ledger)
        except Exception:
            pass
    return _CURRENT_LEDGER.set(ledger)


def current_ledger(cfg=None) -> BillingLedger | None:
    """Return the active :class:`BillingLedger` from context or ``cfg``."""
    if cfg is not None:
        bound = getattr(cfg, "_billing_ledger", None)
        if isinstance(bound, BillingLedger):
            return bound
    ctx_led = _CURRENT_LEDGER.get()
    if isinstance(ctx_led, BillingLedger):
        return ctx_led
    if cfg is not None:
        path = getattr(cfg, "_billing_ledger_path", None)
        if path:
            led = BillingLedger(
                path,
                root_task_id=str(getattr(cfg, "_root_task_id", "") or ""),
                max_cost_usd=float(getattr(cfg, "max_cost", 0.0) or 0.0),
                strict=bool(getattr(cfg, "strict_cost_budget", False)),
                daily_limit_usd=configured_daily_limit_usd(cfg),
            )
            try:
                setattr(cfg, "_billing_ledger", led)
            except Exception:
                pass
            return led
    return None


@contextlib.contextmanager
def use_ledger(ledger: BillingLedger | None, cfg=None):
    """Context manager that binds ``ledger`` and restores the prior binding on exit."""
    prev_cfg = getattr(cfg, "_billing_ledger", None) if cfg is not None else None
    token = bind_ledger(ledger, cfg=cfg)
    try:
        yield ledger
    finally:
        _CURRENT_LEDGER.reset(token)
        if cfg is not None:
            try:
                setattr(cfg, "_billing_ledger", prev_cfg)
            except Exception:
                pass


def effective_hosted_output_budget(cfg, requested=None, *,
                                   default=None) -> int:
    """Resolve a turn's hosted wire output budget (WP-9901 A).

    Thin compatibility wrapper around
    :func:`pedacito.config.budgets.effective_hosted_output_budget`; the quote
    estimator continues to bound whatever ``max_tokens``/``max_output_tokens``
    the rendered payload actually carries.
    """
    from .config.budgets import (
        HOSTED_DEFAULT_OUTPUT_TOKENS,
        effective_hosted_output_budget as _resolve,
    )
    return _resolve(
        cfg, requested,
        default=(HOSTED_DEFAULT_OUTPUT_TOKENS if default is None else default))


def hosted_output_token_ceiling(cfg) -> int:
    """Provider/catalog output ceiling for a hosted model (0 = unknown)."""
    from .config.budgets import hosted_output_token_ceiling as _ceiling
    return _ceiling(cfg)


def hosted_catalog_output_tokens(cfg) -> int:
    """Catalog-advertised output tokens for a hosted model (0 = unknown)."""
    from .config.budgets import hosted_catalog_output_tokens as _catalog
    return _catalog(cfg)


def clamp_hosted_output_tokens(cfg, max_tokens) -> int:
    """Clamp a wire output budget to the hosted provider/catalog ceiling."""
    from .config.budgets import clamp_hosted_output_tokens as _clamp
    return _clamp(cfg, max_tokens)


__all__ = [
    "AttemptCost",
    "BILLING_FLAT_RATE_QUOTA",
    "BILLING_LOCAL_GPU",
    "BILLING_METERED_API",
    "BUDGET_MODE_ADVISORY",
    "BUDGET_MODE_STRICT",
    "BillingError",
    "BillingLedger",
    "COUNT_ADVISORY",
    "COUNT_ADVISORY_ESTIMATE",
    "COUNT_DEFENSIBLE_UPPER_BOUND",
    "COUNT_EXACT",
    "COUNT_UNKNOWN",
    "COUNT_UPPER_BOUND",
    "MAX_LIABILITY_RESERVATION_USD",
    "MICRO_USD",
    "MONEY_EVIDENCE_SCHEMA",
    "PRICE_STATUS_EXPLICIT_ZERO",
    "PRICE_STATUS_KNOWN",
    "PRICE_STATUS_UNKNOWN",
    "Quote",
    "RATE_VERSION",
    "RECEIPT_CORRECTION_SCHEMA",
    "ResolvedRates",
    "SCHEMA_VERSION",
    "StrictBudgetRefusal",
    "USAGE_EVIDENCE_SCHEMA",
    "UsageStreamTracker",
    "aggregate_ledgers",
    "bind_ledger",
    "clamp_hosted_output_tokens",
    "compute_actual_cost",
    "configured_daily_limit_usd",
    "create_project_ledger",
    "create_task_ledger",
    "current_ledger",
    "effective_hosted_output_budget",
    "hosted_catalog_output_tokens",
    "hosted_output_token_ceiling",
    "RATE_SOURCE_BUILTIN_ESTIMATE",
    "RATE_SOURCE_EXPLICIT",
    "RATE_SOURCE_MODELS_DEV",
    "RATE_SOURCE_PROVIDER",
    "RATE_SOURCE_SIGNED_CATALOG",
    "RATE_SOURCE_UNKNOWN",
    "RATE_SOURCE_VALUES",
    "estimate_local_electricity",
    "estimate_payload_tokens",
    "export_receipt",
    "format_rate_label",
    "format_rate_summary",
    "micro_to_usd",
    "normalize_usage_evidence",
    "outside_control_summary",
    "quote_attempt",
    "reconcile_receipts",
    "resolve_profile_rate_summary",
    "reconcile_totals",
    "resolve_billing_mode",
    "resolve_rates",
    "to_decimal",
    "usd_to_micro",
    "use_ledger",
]
