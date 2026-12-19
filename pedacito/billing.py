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
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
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
    "code_execution": 0.03,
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


class BillingError(RuntimeError):
    """Base error for billing, quoting, and durable ledger failures."""

    kind = "billing"


class StrictBudgetRefusal(BillingError):
    """Raised before or after dispatch when a strict cost invariant cannot hold."""

    kind = "budget"

    def __init__(self, message: str, *, reason_code: str = "strict_cost") -> None:
        super().__init__(message)
        self.reason_code = str(reason_code or "strict_cost")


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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
        # Explicitly configured (including explicit 0.0!).
        return val, True, src, False

    # Source is "default": a positive number means caller mutated cfg.price_*
    # directly in Python; 0.0 at "default" means unset/unconfigured.
    if val > 0.0:
        return val, True, "config", False
    return None, False, "", False


def _long_context_tier(
    cfg, model: str, prompt_tokens: int
) -> tuple[str, int, float, float]:
    """Return ``(context_tier, threshold_tokens, in_mult, out_mult)``."""
    threshold = int(getattr(cfg, "price_long_context_threshold", 0) or 0)
    in_mult = float(getattr(cfg, "price_long_context_input_multiplier", 0.0) or 0.0)
    out_mult = float(getattr(cfg, "price_long_context_output_multiplier", 0.0) or 0.0)
    if threshold > 0 and in_mult > 0.0:
        out_m = out_mult if out_mult > 0.0 else in_mult
        if int(prompt_tokens or 0) > threshold:
            return "long_context", threshold, in_mult, out_m
        return "standard", threshold, 1.0, 1.0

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
        if _is_invalid_negative_or_nan(raw_s):
            storage_rate = None
            storage_source = "invalid_storage_price"
            break
        sv = _finite_nonneg(raw_s)
        if sv is not None:
            src_s = str((getattr(cfg, "sources", None) or {}).get(_sk, "config") or "config")
            storage_rate = sv
            storage_source = src_s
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

    if exp_in and p_out is None:
        p_out = 0.0
    if exp_out and p_in is None:
        p_in = 0.0

    rate_source = src_in or src_out or ""

    # Fallback to offline model catalog / provider price table ONLY when
    # explicit scoped prices are absent.
    if p_in is None and p_out is None:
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
                ci = _finite_nonneg(meta.get("price_input_per_mtok"))
                co = _finite_nonneg(meta.get("price_output_per_mtok"))
                if (ci is not None and ci > 0.0) or (co is not None and co > 0.0):
                    cat_in = ci if ci is not None else 0.0
                    cat_out = co if co is not None else 0.0
                    cc = _finite_nonneg(meta.get("price_cached_per_mtok"))
                    cw = _finite_nonneg(meta.get("price_cache_write_per_mtok"))
                    if cc is not None and (cc > 0.0 or "price_cached_per_mtok" in meta):
                        cat_cached = cc
                    if cw is not None and (cw > 0.0 or "price_cache_write_per_mtok" in meta):
                        cat_write = cw
                    cat_source = str(meta.get("source") or "model_catalog")
        except Exception:
            pass

        if cat_in is None and cat_out is None:
            try:
                from . import providers as providers_mod
                ptable = providers_mod.default_prices(
                    str(getattr(cfg, "base_url", "") or ""), model
                )
                if isinstance(ptable, dict) and ptable:
                    ci = _finite_nonneg(ptable.get("price_input_per_mtok"))
                    co = _finite_nonneg(ptable.get("price_output_per_mtok"))
                    if (ci is not None and ci > 0.0) or (co is not None and co > 0.0):
                        cat_in = ci if ci is not None else 0.0
                        cat_out = co if co is not None else 0.0
                        cat_cached = _finite_nonneg(ptable.get("price_cached_per_mtok"))
                        cat_write = _finite_nonneg(ptable.get("price_cache_write_per_mtok"))
                        cat_source = "provider_table"
            except Exception:
                pass

        if cat_in is not None or cat_out is not None:
            p_in = cat_in
            p_out = cat_out
            if not exp_cached and cat_cached is not None:
                p_cached = cat_cached
            if not exp_write and cat_write is not None:
                p_write = cat_write
            rate_source = cat_source or "model_catalog"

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

    # Apply long-context pricing tier multiplier when prompt crosses threshold.
    ctx_tier, thr, in_mult, out_mult = _long_context_tier(cfg, model, prompt_tokens)
    if ctx_tier == "long_context":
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


def _image_bytes_from_part(part: dict[str, Any]) -> bytes | None:
    try:
        candidates: list[Any] = []
        for key in ("image_url", "url", "image", "source"):
            if key in part:
                val = part[key]
                if isinstance(val, dict):
                    for k2 in ("url", "data", "bytes", "base64"):
                        if k2 in val:
                            candidates.append(val[k2])
                else:
                    candidates.append(val)
        for key in ("data", "b64_json", "base64"):
            if key in part:
                candidates.append(part[key])
        for raw in candidates:
            if not isinstance(raw, str):
                continue
            if raw.startswith("data:"):
                if "," not in raw:
                    return None
                head, payload = raw.split(",", 1)
                if ";base64" not in head:
                    return payload.encode("utf-8", "replace")
                raw = payload
            raw = raw.strip()
            if not raw:
                continue
            try:
                return base64.b64decode(raw, validate=False)
            except (binascii.Error, ValueError):
                try:
                    return base64.b64decode(raw + "=" * (-len(raw) % 4))
                except Exception:
                    return None
    except Exception:
        return None
    return None


def _image_upper_bound_tokens(dimensions: tuple[int, int] | None, part: dict[str, Any]) -> int | None:
    explicit = None
    for k in ("token_bound", "token_count", "tokens"):
        if k in part and isinstance(part[k], (int, float)) and not isinstance(part[k], bool):
            try:
                explicit = max(0, int(part[k]))
            except Exception:
                explicit = None
    if explicit is not None:
        return explicit
    if dimensions is None:
        return None
    w, h = dimensions
    # Conservative provider-patch upper bound: one token per full 28x28 patch
    # (ceil) plus 64 framing tokens; never below the 1600 default image bound.
    tiles = ((w + 27) // 28) * ((h + 27) // 28)
    return max(_DEFAULT_IMAGE_TOKENS, tiles + 64)


def _count_content_tokens(content: Any, est_fn) -> tuple[int, int]:
    """Return ``(text_tokens, image_tokens)`` advisory counts (legacy API)."""
    b = _count_content_bounds(content, est_fn)
    return int(b["advisory_text"]), int(b["advisory_images"])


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
            ptype = str(part.get("type") or "").lower()
            is_image = (
                ptype in ("image_url", "image", "input_image")
                or "inlineData" in part or "inline_data" in part
            )
            if is_image:
                out["advisory_images"] += _DEFAULT_IMAGE_TOKENS
                dims = _parse_image_dimensions(_image_bytes_from_part(part) or b"")
                upper = _image_upper_bound_tokens(dims, part)
                if upper is None:
                    out["proven"] = False
                    out["unknown"].append("attachment:image_dimensions_unknown")
                else:
                    out["upper_images"] += int(upper)
                continue
            if ptype in ("document", "file", "pdf", "attachment", "audio", "input_audio", "video"):
                if isinstance(part.get("text"), str):
                    a, u = _text_advisory_upper(part["text"], est_fn)
                    out["advisory_text"] += a
                    out["upper_text"] += u
                else:
                    explicit = None
                    for k in ("token_bound", "token_count", "tokens"):
                        v = part.get(k)
                        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                            explicit = int(v)
                    if explicit is None:
                        out["proven"] = False
                        out["unknown"].append(f"attachment:{ptype}_unknown")
                    else:
                        out["upper_text"] += explicit
                        out["advisory_text"] += explicit
                continue
            if "text" in part and isinstance(part["text"], str):
                a, u = _text_advisory_upper(part["text"], est_fn)
                out["advisory_text"] += a
                out["upper_text"] += u
            else:
                a, u = _json_bytes_upper(part, est_fn)
                out["advisory_text"] += a
                out["upper_text"] += u
        return out
    if isinstance(content, dict):
        if "parts" in content and isinstance(content["parts"], list):
            return _count_content_bounds(content["parts"], est_fn)
        a, u = _json_bytes_upper(content, est_fn)
        out["advisory_text"] += a
        out["upper_text"] += u
        return out
    a, u = _text_advisory_upper(str(content), est_fn)
    out["advisory_text"] += a
    out["upper_text"] += u
    return out


def _extract_reasoning_config(payload: dict[str, Any]) -> tuple[int, bool, int]:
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
                    try:
                        n = int(obj[k])
                        if n < 0:
                            invalid += 1
                        else:
                            budget = max(budget, n)
                    except (TypeError, ValueError):
                        invalid += 1
        elif isinstance(obj, (str, bool, int)):
            if obj not in (False, "", None):
                requested = True
                if isinstance(obj, int) and obj > 0:
                    budget = max(budget, int(obj))
    for key in ("reasoning_effort", "effort"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip() and v.strip().lower() not in ("none", "off", "default"):
            requested = True
    gen_cfg = payload.get("generationConfig")
    if isinstance(gen_cfg, dict):
        tcfg = gen_cfg.get("thinkingConfig")
        if isinstance(tcfg, dict):
            if tcfg:
                requested = True
            tb = tcfg.get("thinkingBudget")
            if tb is not None:
                try:
                    n = int(tb)
                    if n < 0:
                        invalid += 1
                    else:
                        budget = max(budget, n)
                except (TypeError, ValueError):
                    invalid += 1
    return budget, requested, invalid


def _payload_cache_ttl_hours(payload: dict[str, Any]) -> tuple[bool, float]:
    """Detect explicit cache markers and a conservative max TTL in hours."""
    has_cache = False
    ttl_hours = 0.0

    def _scan(obj: Any) -> None:
        nonlocal has_cache, ttl_hours
        if isinstance(obj, dict):
            if "cache_control" in obj and obj.get("cache_control"):
                has_cache = True
                cc = obj.get("cache_control")
                if isinstance(cc, dict):
                    ttl = str(cc.get("ttl") or "").strip().lower()
                    if ttl.endswith("h"):
                        try:
                            ttl_hours = max(ttl_hours, float(ttl[:-1]))
                        except ValueError:
                            pass
                    elif ttl.endswith("m"):
                        try:
                            ttl_hours = max(ttl_hours, float(ttl[:-1]) / 60.0)
                        except ValueError:
                            pass
            for v in obj.values():
                _scan(v)
        elif isinstance(obj, list):
            for v in obj:
                _scan(v)

    _scan(payload)
    for k in ("cache_ttl_hours", "cache_retention_hours", "storage_hours"):
        if payload.get(k) is not None:
            try:
                ttl_hours = max(ttl_hours, float(payload[k]))
            except (TypeError, ValueError):
                pass
    if has_cache and ttl_hours <= 0.0:
        ttl_hours = 1.0
    return has_cache, ttl_hours


def estimate_payload_tokens(
    payload: dict[str, Any] | None,
    *,
    messages: list[dict] | None = None,
    max_tokens: int = 0,
    estimate_fn=None,
) -> dict[str, Any]:
    """Estimate token/tool/image/schema bounds of a rendered payload.

    ``input_tokens`` remains the advisory chars-per-token estimate for legacy
    callers. ``upper_bound_input_tokens`` is a defensible upper bound (UTF-8
    bytes, conservative framing, proven attachment dimensions); ``None`` when
    any component is unknown. Strict limits must only use the proven bound.
    """
    est = estimate_fn or _default_estimate_tokens
    payload = payload if isinstance(payload, dict) else {}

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
                role = str(m.get("role") or m.get("type") or "")
                bound_msg += 8 + _utf8_len(role)
                if "content" in m:
                    b = _count_content_bounds(m["content"], est)
                    msg_tokens += int(b["advisory_text"])
                    image_tokens += int(b["advisory_images"])
                    bound_msg += int(b["upper_text"])
                    bound_images += int(b["upper_images"])
                    unknown_components.extend(b["unknown"])
                elif "parts" in m:
                    b = _count_content_bounds(m["parts"], est)
                    msg_tokens += int(b["advisory_text"])
                    image_tokens += int(b["advisory_images"])
                    bound_msg += int(b["upper_text"])
                    bound_images += int(b["upper_images"])
                    unknown_components.extend(b["unknown"])
                if m.get("tool_calls"):
                    a, u = _json_bytes_upper(m["tool_calls"], est)
                    msg_tokens += a
                    bound_msg += u
            else:
                a, u = _text_advisory_upper(str(m), est)
                msg_tokens += a
                bound_msg += 8 + u

    # Tools (OpenAI, Anthropic, Gemini, Responses) + billable provider tools.
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        a, u = _json_bytes_upper(tools, est)
        tool_tokens += a
        bound_tools += u + 8 * len(tools)
        known_builtin_prefixes = (
            "web_search", "google_search", "code_", "file_search",
            "computer_", "image_generation", "text_editor", "shell", "bash",
        )
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            ttype = str(tool.get("type") or "").strip().lower()
            if ttype in _PROVIDER_TOOL_UPPER_USD:
                provider_tool_usd += _PROVIDER_TOOL_UPPER_USD[ttype]
            elif ttype and ttype not in ("function", "custom", "local", "tool"):
                if ttype.startswith(known_builtin_prefixes) or ttype == "mcp":
                    unknown_components.append(f"provider_tool:{ttype}")
            for k in tool:
                kl = str(k).lower()
                if kl in _PROVIDER_TOOL_UPPER_USD:
                    provider_tool_usd += _PROVIDER_TOOL_UPPER_USD[kl]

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
        if key in payload and payload[key] is not None:
            try:
                n = int(payload[key])
                if n < 0:
                    out_invalid = True
                out_cap = max(out_cap, n)
            except (TypeError, ValueError):
                out_invalid = True
    gen_cfg = payload.get("generationConfig")
    if isinstance(gen_cfg, dict) and gen_cfg.get("maxOutputTokens") is not None:
        try:
            n = int(gen_cfg["maxOutputTokens"])
            if n < 0:
                out_invalid = True
            out_cap = max(out_cap, n)
        except (TypeError, ValueError):
            out_invalid = True
    if out_cap <= 0 and max_tokens:
        try:
            n = int(max_tokens)
            if n < 0:
                out_invalid = True
            out_cap = max(out_cap, n)
        except (TypeError, ValueError):
            out_invalid = True

    reasoning_budget, reasoning_requested, reasoning_invalid = _extract_reasoning_config(payload)
    if out_invalid or reasoning_invalid:
        unknown_components.append("output:invalid_bound")
    if reasoning_requested and reasoning_budget <= 0:
        unknown_components.append("reasoning:budget_unknown")
    if out_cap <= 0:
        unknown_components.append("output:unbounded")
        bound_output = 0
    else:
        # Conservative: reasoning budget is ADDED to the output cap in case a
        # provider bills it outside max_tokens (prevents under-reservation).
        bound_output = out_cap + max(0, reasoning_budget)
    reasoning_bound = reasoning_budget if reasoning_budget > 0 else (bound_output if reasoning_requested else 0)

    # Gemini thinkingBudget compatibility for legacy max_output_tokens display.
    legacy_out_cap = out_cap
    if isinstance(gen_cfg, dict):
        tcfg = gen_cfg.get("thinkingConfig")
        if isinstance(tcfg, dict):
            try:
                tb = int(tcfg.get("thinkingBudget") or 0)
            except (TypeError, ValueError):
                tb = 0
            if tb > 0 and legacy_out_cap > 0 and tb > legacy_out_cap:
                legacy_out_cap = tb

    has_cache_markers, cache_ttl_hours = _payload_cache_ttl_hours(payload)
    storage_requested = bool(payload.get("store") is True or payload.get("storage"))

    # Hash of rendered payload structure/size (no raw prompt stored).
    try:
        raw_bytes = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    except Exception:
        raw_bytes = repr(payload).encode("utf-8", "replace")
    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]

    advisory_input = max(0, msg_tokens + image_tokens + tool_tokens + schema_tokens)
    fallback_input = max(0, bound_msg + bound_images + bound_tools + bound_schemas)
    # Deduplicate unknown component labels deterministically.
    unknown_components = list(dict.fromkeys(unknown_components))
    proven_input = max(0, bound_msg + bound_images + bound_tools + bound_schemas)
    input_token_unknown = [
        u for u in unknown_components
        if u.startswith(("attachment:", "messages:", "tools:", "schemas:"))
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
        "reasoning_bound_tokens": reasoning_bound,
        "reasoning_requested": reasoning_requested,
        "output_cap_tokens": out_cap,
        "count_confidence": count_confidence,
        "input_confidence": input_confidence,
        "unknown_components": unknown_components,
        "has_cache_markers": has_cache_markers,
        "cache_ttl_hours": cache_ttl_hours,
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
) -> Quote:
    """Create an immutable per-attempt :class:`Quote` from the complete rendered payload.

    The reservation uses a defensible upper bound (UTF-8 bytes for text/tools/
    schemas, conservative attachment bounds, output+reasoning, storage), never
    the advisory chars/4 heuristic. Any unproven component marks the quote
    ``count_confidence='unknown'`` so strict mode refuses before dispatch.
    """
    now = time.time()
    est = estimate_payload_tokens(
        payload, messages=messages, max_tokens=max_tokens, estimate_fn=estimate_fn
    )
    model = str(
        wire_model
        or (payload.get("model") if isinstance(payload, dict) else "")
        or getattr(cfg, "model", "")
        or ""
    ).strip()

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
    if rates.storage_source == "invalid_storage_price":
        storage_unknown = True
    elif rates.cache_storage_per_mtok_hour is not None:
        srate = to_decimal(rates.cache_storage_per_mtok_hour) or Decimal("0")
        ttl_hours = Decimal(str(est.get("cache_ttl_hours") or 0))
        if ttl_hours <= 0 and (est.get("has_cache_markers") or est.get("storage_requested")):
            ttl_hours = Decimal("1")
        if srate > 0 and ttl_hours > 0 and proven_input_tokens > 0:
            storage_bound = (Decimal(proven_input_tokens) * srate * ttl_hours) / MILLION
            storage_bound_usd = float(_ceil_micro_usd(storage_bound))
    elif est.get("storage_requested") or est.get("has_cache_markers"):
        # Provider-side storage/beyond-standard charges cannot be proven zero
        # unless an explicit storage price (including explicit 0) is configured.
        storage_unknown = True

    unknown_components = list(est["unknown_components"])
    if storage_unknown:
        unknown_components.append("storage:unknown")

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
        effort=str(effort or ""),
        service_tier=str(
            service_tier
            or (payload.get("service_tier") if isinstance(payload, dict) else "")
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
    )


def _usage_int(usage: dict[str, Any], *keys: str) -> int:
    for k in keys:
        v = usage.get(k)
        if v is not None:
            try:
                n = int(v)
                if n > 0:
                    return n
            except (TypeError, ValueError):
                pass
    for nested_key in ("prompt_tokens_details", "input_tokens_details"):
        nested = usage.get(nested_key)
        if isinstance(nested, dict):
            for k in keys:
                v = nested.get(k)
                if v is not None:
                    try:
                        n = int(v)
                        if n > 0:
                            return n
                    except (TypeError, ValueError):
                        pass
    return 0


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
    pt_raw = int(usage.get("prompt_tokens") or 0)
    ct_raw = int(usage.get("completion_tokens") or 0)
    usage_reported = bool(usage) and (pt_raw > 0 or ct_raw > 0)

    pt = pt_raw if usage_reported else max(0, int(prompt_est or 0))
    ct = ct_raw if usage_reported else max(0, int(out_tokens_est or 0))

    details = usage.get("completion_tokens_details")
    reasoning = (
        int((details or {}).get("reasoning_tokens") or 0)
        if isinstance(details, dict)
        else 0
    )
    if not reasoning:
        try:
            reasoning = int(usage.get("reasoning_tokens") or 0)
        except (TypeError, ValueError):
            reasoning = 0
    cached = _usage_int(
        usage, "cached_tokens", "prompt_cache_hit_tokens", "cache_read_input_tokens"
    )
    if not cached and isinstance(timings, dict):
        try:
            cached = max(0, int(timings.get("cache_n") or 0))
        except (TypeError, ValueError):
            cached = 0
    written = _usage_int(
        usage, "cache_creation_input_tokens", "cache_write_tokens"
    )
    fresh = max(0, pt - cached - written)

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


class BillingLedger:
    """Durable, cross-process atomic reservation & liability ledger.

    Every mutating operation acquires both an in-process ``threading.RLock``
    and an OS-level exclusive lock on ``<ledger_path>.lock``, reloads the
    latest persisted state, enforces invariants, and atomically writes the
    updated JSON to disk before releasing the lock.

    WP-9611 extends the ledger across roots, projects, daily limits (UTC day
    rollover), nested agents/children, retries, scheduled tasks, clients,
    provider switches and restarts while keeping the WP-9208 receipt contract.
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
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self._lock_path = self.ledger_path.with_suffix(self.ledger_path.suffix + ".lock")
        self._thread_lock = threading.RLock()
        self._clock = clock

        mode = str(budget_mode or "").strip().lower()
        if mode not in (BUDGET_MODE_STRICT, BUDGET_MODE_ADVISORY):
            mode = BUDGET_MODE_STRICT if strict else BUDGET_MODE_ADVISORY
            if strict:
                mode = BUDGET_MODE_STRICT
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
        return self._budget_mode == BUDGET_MODE_STRICT and self._max_cost_usd > 0.0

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
    ):
        with self._thread_lock:
            with _exclusive_file_lock(self._lock_path):
                state = self._read_state_unlocked()
                created = False
                if state is None:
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
                yield state
                if mutate or created:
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
            eid = str(ent.get("entry_id") or "")
            if eid and eid in seen_entries:
                continue
            if eid:
                seen_entries.add(eid)
            if not _in_scope(ent):
                continue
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
            "attempts": len(seen_entries) if seen_entries else len(state.get("entries") or ()),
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
    def _check_state_strict(state: dict[str, Any]) -> None:
        is_strict = (
            str(state.get("budget_mode")) == BUDGET_MODE_STRICT
            and float(state.get("max_cost_usd") or 0.0) > 0.0
        )
        if not is_strict:
            return
        if state.get("poisoned"):
            reason = str(state.get("poison_reason") or "prior call had unknown pricing or usage")
            raise StrictBudgetRefusal(
                f"Strict cost cap poisoned ({reason}); refusing to continue on estimates.",
                reason_code="poisoned",
            )
        totals = BillingLedger._compute_totals(state)
        cap = _dec(state.get("max_cost_usd"))
        if _dec(totals["total_committed_usd"]) >= cap - Decimal("1e-12"):
            raise StrictBudgetRefusal(
                f"Strict cost cap exhausted (${totals['total_committed_usd']:.4f} "
                f"committed of ${float(cap):.4f}).",
                reason_code="cap_exceeded",
            )

    def check(self) -> None:
        with self._locked_state(mutate=False) as state:
            self._check_state_strict(state)

    def _entry_context(self, state: dict[str, Any], res: dict[str, Any], q: dict[str, Any]) -> dict[str, Any]:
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
        }

    def reserve(self, quote: Quote, *, now: float | None = None) -> str:
        """Atomically reserve ``quote`` maximum liability across processes before sending."""
        ts = self._now(now)
        res_id = f"res_{uuid.uuid4().hex[:16]}"
        refusal: tuple[str, str] | None = None
        with self._locked_state(mutate=True) as state:
            is_strict = (
                str(state.get("budget_mode")) == BUDGET_MODE_STRICT
                and float(state.get("max_cost_usd") or 0.0) > 0.0
            )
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

            if is_strict:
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
                        elif any(u.startswith("provider_tool:") for u in unk):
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
                            _record_refusal(
                                "max_reservation_exceeded",
                                f"Strict cost cap: maximum liability reservation "
                                f"${float(bound_d):.6f} exceeds per-call bound "
                                f"${float(max_res_d):.4f}.",
                            )
                        elif committed_d + bound_d > cap_d + Decimal("1e-12"):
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
                return res_id
        # Raise only AFTER the locked state has been atomically persisted.
        assert refusal is not None
        raise StrictBudgetRefusal(refusal[1], reason_code=refusal[0])

    def mark_dispatched(self, reservation_id: str, *, now: float | None = None) -> None:
        """Persist that request bytes are leaving the process."""
        with self._locked_state(mutate=True) as state:
            res = state["active_reservations"].get(str(reservation_id))
            if isinstance(res, dict):
                res["state"] = "dispatched"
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
            # Already settled: exactly-once, never double count.
            if any(
                isinstance(e, dict)
                and e.get("reservation_id") == str(reservation_id)
                and e.get("status") == "settled"
                for e in state.get("entries") or ()
            ):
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
    ) -> dict[str, Any]:
        """Settle a completed attempt, enforcing strict fail-closed on missing usage."""
        ts = self._now(now)
        pending_refusal: tuple[str, str] | None = None
        with self._locked_state(mutate=True) as state:
            is_strict = (
                str(state.get("budget_mode")) == BUDGET_MODE_STRICT
                and float(state.get("max_cost_usd") or 0.0) > 0.0
            )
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
                ctx = self._entry_context(state, res, q)
                bound_d = max(Decimal("0"), _ceil_micro_usd(_dec(res.get("upper_bound_usd"))))
                usage_count_conf = (
                    COUNT_EXACT if cost.usage_reported
                    else (COUNT_ADVISORY_ESTIMATE if cost.estimated_usd else COUNT_UNKNOWN)
                )

                if (
                    is_strict
                    and cost.billing_mode == BILLING_METERED_API
                    and (not cost.usage_reported or cost.actual_usd is None)
                ):
                    # Retain worst-case bound and poison strict ledger so no
                    # further call runs on estimates.
                    entry = {
                        "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                        "reservation_id": str(reservation_id),
                        "site": str(site or "call"),
                        "status": "ambiguous_retained",
                        "reason": "missing_usage_strict",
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
                        "prompt_tokens": cost.prompt_tokens,
                        "completion_tokens": cost.completion_tokens,
                        "fresh_input_tokens": cost.fresh_input_tokens,
                        "cached_tokens": cost.cached_tokens,
                        "cache_write_tokens": cost.cache_write_tokens,
                        "reasoning_tokens": cost.reasoning_tokens,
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
                    state["entries"].append(entry)
                    state["poisoned"] = True
                    state["poison_reason"] = "provider reported no usage under strict cap"
                    pending_refusal = (
                        "unknown_usage",
                        "Strict cost cap: the provider reported no usage, so actual "
                        "cost is unknown; retaining upper-bound liability and "
                        "refusing further dispatches.",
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
                        "price_status": cost.price_status,
                        "prompt_tokens": cost.prompt_tokens,
                        "completion_tokens": cost.completion_tokens,
                        "fresh_input_tokens": cost.fresh_input_tokens,
                        "cached_tokens": cost.cached_tokens,
                        "cache_write_tokens": cost.cache_write_tokens,
                        "reasoning_tokens": cost.reasoning_tokens,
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

        Deduplicates by ``entry_id`` and by settled ``reservation_id`` so
        re-importing the same export or reconciling after restart never double
        counts charges or retained liabilities.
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
        with self._locked_state(mutate=True) as state:
            seen_ids = {
                str(e.get("entry_id") or "")
                for e in state.get("entries") or ()
                if isinstance(e, dict) and e.get("entry_id")
            }
            settled_res = {
                str(e.get("reservation_id") or "")
                for e in state.get("entries") or ()
                if isinstance(e, dict)
                and e.get("status") == "settled"
                and e.get("reservation_id")
            }
            imported = 0
            duplicates = 0
            for raw in entries:
                if not isinstance(raw, dict):
                    continue
                ent = dict(raw)
                eid = str(ent.get("entry_id") or "")
                rid = str(ent.get("reservation_id") or "")
                if eid and eid in seen_ids:
                    duplicates += 1
                    continue
                if rid and rid in settled_res and str(ent.get("status") or "") == "settled":
                    duplicates += 1
                    continue
                if not eid:
                    eid = "ent_" + hashlib.sha256(
                        json.dumps(ent, sort_keys=True, default=str).encode("utf-8")
                    ).hexdigest()[:16]
                    ent["entry_id"] = eid
                ent.setdefault("timestamp", ts)
                ent.setdefault("project_id", str(receipt.get("project_id") or state.get("project_id") or ""))
                state["entries"].append(ent)
                seen_ids.add(eid)
                if rid and ent.get("status") == "settled":
                    settled_res.add(rid)
                imported += 1
            if receipt.get("poisoned") and str(state.get("budget_mode")) == BUDGET_MODE_STRICT:
                state["poisoned"] = True
                state["poison_reason"] = str(
                    state.get("poison_reason") or receipt.get("poison_reason") or "imported poisoned receipt"
                )
            totals = self._compute_totals(state)
        return {
            "imported": imported,
            "duplicates_skipped": duplicates,
            "totals": totals,
        }

    # Common aliases used by reconciliation callers.
    reconcile_export = import_receipt
    merge_export = import_receipt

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
        is_strict = str(state.get("budget_mode")) == BUDGET_MODE_STRICT and cap > 0.0
        poisoned = bool(state.get("poisoned"))
        ok = True
        reason = ""
        if is_strict and poisoned:
            ok = False
            reason = str(state.get("poison_reason") or "poisoned")
        elif is_strict and committed_d >= cap_d - Decimal("1e-12"):
            ok = False
            reason = "cap_exceeded"
        remaining = _f_usd(max(Decimal("0"), cap_d - committed_d)) if cap > 0 else None
        daily_limit_d = _dec(state.get("daily_limit_usd"))
        daily_limit = float(daily_limit_d)
        daily_committed_d = _dec(daily["total_committed_usd"])
        if daily_limit > 0:
            daily_remaining = _f_usd(max(Decimal("0"), daily_limit_d - daily_committed_d))
            if ok and daily_committed_d >= daily_limit_d - Decimal("1e-12"):
                ok = False
                reason = reason or "daily_cap_exceeded"
        else:
            daily_remaining = None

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
        for ent in state.get("entries") or ():
            if not isinstance(ent, dict):
                continue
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
            "strict": is_strict,
            "max_cost_usd": cap,
            "max_reservation_usd": float(state.get("max_reservation_usd") or 0.0),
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
            "active_reservations": len(state.get("active_reservations") or {}),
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
        "max_cost_usd": cap,
        "max_reservation_usd": float(state.get("max_reservation_usd") or 0.0),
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
    """Reconcile multiple exports/ledgers into unique totals without double count."""
    entries: dict[str, dict[str, Any]] = {}
    settled_reservations: set[str] = set()
    duplicates = 0
    for source in sources:
        if isinstance(source, BillingLedger):
            receipt = source.export_receipt()
        elif isinstance(source, (str, Path)):
            receipt = json.loads(Path(source).read_text(encoding="utf-8"))
        elif isinstance(source, dict):
            receipt = source
        else:
            continue
        for ent in receipt.get("entries") or ():
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("entry_id") or "")
            rid = str(ent.get("reservation_id") or "")
            if eid and eid in entries:
                duplicates += 1
                continue
            if rid and rid in settled_reservations and str(ent.get("status") or "") == "settled":
                duplicates += 1
                continue
            if not eid:
                eid = "ent_" + hashlib.sha256(
                    json.dumps(ent, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()[:16]
            entries[eid] = dict(ent)
            if rid and ent.get("status") == "settled":
                settled_reservations.add(rid)
    state = {"entries": list(entries.values()), "active_reservations": {}}
    totals = BillingLedger._compute_totals(state)
    provider_d = to_decimal(provider_total_usd)
    variance = None
    if provider_d is not None:
        variance = float(_round_nano_usd(provider_d - _dec(totals["metered_api_usd"])))
    return {
        "unique_entries": len(entries),
        "duplicates_skipped": duplicates,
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
    "PRICE_STATUS_EXPLICIT_ZERO",
    "PRICE_STATUS_KNOWN",
    "PRICE_STATUS_UNKNOWN",
    "Quote",
    "RATE_VERSION",
    "ResolvedRates",
    "SCHEMA_VERSION",
    "StrictBudgetRefusal",
    "aggregate_ledgers",
    "bind_ledger",
    "compute_actual_cost",
    "create_project_ledger",
    "create_task_ledger",
    "current_ledger",
    "estimate_local_electricity",
    "estimate_payload_tokens",
    "export_receipt",
    "micro_to_usd",
    "outside_control_summary",
    "quote_attempt",
    "reconcile_receipts",
    "reconcile_totals",
    "resolve_billing_mode",
    "resolve_rates",
    "to_decimal",
    "usd_to_micro",
    "use_ledger",
]
