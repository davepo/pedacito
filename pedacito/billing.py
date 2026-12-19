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
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = 1
RATE_VERSION = "v0.9.3"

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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    )


# ------------------------------------------------------- payload estimation


def _default_estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _count_content_tokens(content: Any, est_fn) -> tuple[int, int]:
    """Return ``(text_tokens, image_tokens)`` for OpenAI/Anthropic/Gemini content."""
    if content is None:
        return 0, 0
    if isinstance(content, str):
        return int(est_fn(content)), 0
    if isinstance(content, list):
        txt = 0
        img = 0
        for part in content:
            if isinstance(part, str):
                txt += int(est_fn(part))
                continue
            if not isinstance(part, dict):
                continue
            ptype = str(part.get("type") or "").lower()
            if ptype in ("image_url", "image", "input_image") or "inlineData" in part or "inline_data" in part:
                img += _DEFAULT_IMAGE_TOKENS
            elif "text" in part and isinstance(part["text"], str):
                txt += int(est_fn(part["text"]))
            else:
                try:
                    txt += int(est_fn(json.dumps(part, ensure_ascii=False)))
                except Exception:
                    txt += int(est_fn(str(part)))
        return txt, img
    if isinstance(content, dict):
        if "parts" in content and isinstance(content["parts"], list):
            return _count_content_tokens(content["parts"], est_fn)
        try:
            return int(est_fn(json.dumps(content, ensure_ascii=False))), 0
        except Exception:
            return int(est_fn(str(content))), 0
    return int(est_fn(str(content))), 0


def estimate_payload_tokens(
    payload: dict[str, Any] | None,
    *,
    messages: list[dict] | None = None,
    max_tokens: int = 0,
    estimate_fn=None,
) -> dict[str, Any]:
    """Conservatively estimate token/tool/image/schema bounds of a rendered payload."""
    est = estimate_fn or _default_estimate_tokens
    payload = payload if isinstance(payload, dict) else {}

    msg_tokens = 0
    image_tokens = 0
    tool_tokens = 0
    schema_tokens = 0
    provider_tool_usd = 0.0
    cache_storage_usd = 0.0

    # Messages / system / contents / input across all 4 wire formats.
    if "system" in payload and payload["system"]:
        t, i = _count_content_tokens(payload["system"], est)
        msg_tokens += t
        image_tokens += i
    if "systemInstruction" in payload and payload["systemInstruction"]:
        t, i = _count_content_tokens(payload["systemInstruction"], est)
        msg_tokens += t
        image_tokens += i
    if "instructions" in payload and isinstance(payload["instructions"], str):
        msg_tokens += int(est(payload["instructions"]))

    wire_msgs = (
        payload.get("messages")
        or payload.get("contents")
        or payload.get("input")
        or messages
        or []
    )
    if isinstance(wire_msgs, str):
        msg_tokens += int(est(wire_msgs))
    elif isinstance(wire_msgs, list):
        for m in wire_msgs:
            msg_tokens += 4  # role/framing overhead
            if isinstance(m, dict):
                if "content" in m:
                    t, i = _count_content_tokens(m["content"], est)
                    msg_tokens += t
                    image_tokens += i
                elif "parts" in m:
                    t, i = _count_content_tokens(m["parts"], est)
                    msg_tokens += t
                    image_tokens += i
                if m.get("tool_calls"):
                    try:
                        msg_tokens += int(est(json.dumps(m["tool_calls"], ensure_ascii=False)))
                    except Exception:
                        pass
            else:
                msg_tokens += int(est(str(m)))

    # Tools (OpenAI, Anthropic, Gemini, Responses) + billable provider tools.
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        try:
            tool_tokens += int(est(json.dumps(tools, ensure_ascii=False)))
        except Exception:
            tool_tokens += int(est(str(tools)))
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            ttype = str(tool.get("type") or "").strip().lower()
            if ttype in _PROVIDER_TOOL_UPPER_USD:
                provider_tool_usd += _PROVIDER_TOOL_UPPER_USD[ttype]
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
    ):
        if schema_obj:
            try:
                schema_tokens += int(est(json.dumps(schema_obj, ensure_ascii=False)))
            except Exception:
                schema_tokens += int(est(str(schema_obj)))

    # Output + reasoning upper bound from rendered payload.
    out_cap = 0
    for key in ("max_completion_tokens", "max_tokens", "max_output_tokens"):
        if key in payload and payload[key] is not None:
            try:
                out_cap = max(out_cap, int(payload[key]))
            except (TypeError, ValueError):
                pass
    gen_cfg = payload.get("generationConfig")
    if isinstance(gen_cfg, dict) and gen_cfg.get("maxOutputTokens") is not None:
        try:
            out_cap = max(out_cap, int(gen_cfg["maxOutputTokens"]))
        except (TypeError, ValueError):
            pass
    if out_cap <= 0 and max_tokens:
        try:
            out_cap = int(max_tokens)
        except (TypeError, ValueError):
            out_cap = 0

    # Gemini thinkingBudget may add to output tokens if explicitly configured.
    if isinstance(gen_cfg, dict):
        tcfg = gen_cfg.get("thinkingConfig")
        if isinstance(tcfg, dict):
            tb = int(tcfg.get("thinkingBudget") or 0)
            if tb > 0 and out_cap > 0 and tb > out_cap:
                out_cap = tb

    # Hash of rendered payload structure/size (no raw prompt stored).
    try:
        raw_bytes = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    except Exception:
        raw_bytes = repr(payload).encode("utf-8", "replace")
    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]

    total_input = max(0, msg_tokens + image_tokens + tool_tokens + schema_tokens)
    return {
        "input_tokens": total_input,
        "message_tokens": msg_tokens,
        "tool_tokens": tool_tokens,
        "image_tokens": image_tokens,
        "schema_tokens": schema_tokens,
        "max_output_tokens": max(0, out_cap),
        "provider_tool_usd": round(provider_tool_usd, 6),
        "cache_storage_usd": round(cache_storage_usd, 6),
        "payload_digest": digest,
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
) -> Quote:
    """Create an immutable per-attempt :class:`Quote` from the complete rendered payload."""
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
    rates = resolve_rates(
        cfg,
        wire_model=model,
        endpoint=endpoint,
        prompt_tokens=est["input_tokens"],
    )

    upper_bound: float | None
    if rates.billing_mode != BILLING_METERED_API:
        upper_bound = 0.0
    elif rates.price_status == PRICE_STATUS_UNKNOWN or rates.input_per_mtok is None or rates.output_per_mtok is None:
        upper_bound = None
    elif est["max_output_tokens"] <= 0:
        upper_bound = None
    else:
        # Conservative worst-case input rate: max(input, cache_write, cached)
        # using explicit values only (None falls back to input, 0.0 stays 0.0).
        in_rates = [rates.input_per_mtok]
        if rates.cache_write_per_mtok is not None:
            in_rates.append(rates.cache_write_per_mtok)
        if rates.cached_per_mtok is not None:
            in_rates.append(rates.cached_per_mtok)
        worst_in = max(in_rates)
        upper_bound = (
            est["input_tokens"] * worst_in
            + est["max_output_tokens"] * rates.output_per_mtok
        ) / 1_000_000.0 + est["provider_tool_usd"] + est["cache_storage_usd"]
        upper_bound = round(max(0.0, upper_bound), 9)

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
        max_output_tokens=est["max_output_tokens"],
        tool_tokens=est["tool_tokens"],
        image_tokens=est["image_tokens"],
        schema_tokens=est["schema_tokens"],
        provider_tool_usd=est["provider_tool_usd"],
        cache_storage_usd=est["cache_storage_usd"],
        upper_bound_usd=upper_bound,
        payload_digest=est["payload_digest"],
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

    - Explicitly distinguishes ``cached_per_mtok == 0.0`` (free cached reads!)
      from ``cached_per_mtok is None`` (falls back to ``input_per_mtok``).
    - Avoids double-counting cached input tokens and reasoning tokens.
    - Returns ``actual_usd=None, usage_reported=False`` when provider usage is
      missing or pricing is unknown.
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
        )

    p_in = quote.input_per_mtok
    p_out = quote.output_per_mtok
    # CRITICAL: explicit 0.0 stays 0.0; only None falls back to p_in!
    p_cached = quote.cached_per_mtok if quote.cached_per_mtok is not None else p_in
    p_write = quote.cache_write_per_mtok if quote.cache_write_per_mtok is not None else p_in

    # Reasoning tokens are already included in ct across OpenAI, Anthropic,
    # and normalized Gemini usage -- never double-count them.
    computed = (
        fresh * p_in
        + cached * p_cached
        + written * p_write
        + ct * p_out
    ) / 1_000_000.0 + float(quote.provider_tool_usd or 0.0)
    computed = round(max(0.0, computed), 9)

    if not usage_reported:
        return AttemptCost(
            actual_usd=None,
            estimated_usd=computed,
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
        )

    return AttemptCost(
        actual_usd=computed,
        estimated_usd=computed,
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


class BillingLedger:
    """Durable, cross-process atomic reservation & liability ledger.

    Every mutating operation acquires both an in-process ``threading.RLock``
    and an OS-level exclusive lock on ``<ledger_path>.lock``, reloads the
    latest persisted state, enforces invariants, and atomically writes the
    updated JSON to disk before releasing the lock.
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
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self._lock_path = self.ledger_path.with_suffix(self.ledger_path.suffix + ".lock")
        self._thread_lock = threading.RLock()

        mode = str(budget_mode or "").strip().lower()
        if mode not in (BUDGET_MODE_STRICT, BUDGET_MODE_ADVISORY):
            mode = BUDGET_MODE_STRICT if (strict or float(max_cost_usd or 0.0) > 0.0 and strict) else BUDGET_MODE_ADVISORY
            if strict:
                mode = BUDGET_MODE_STRICT
        requested_cap = max(0.0, float(max_cost_usd or 0.0))
        requested_task_id = str(root_task_id or "").strip() or f"task_{uuid.uuid4().hex[:16]}"

        with self._locked_state(
            init_root_task_id=requested_task_id,
            init_max_cost_usd=requested_cap,
            init_budget_mode=mode,
            init_currency=currency,
        ) as state:
            self._root_task_id = str(state["root_task_id"])
            self._budget_mode = str(state["budget_mode"])
            self._max_cost_usd = float(state["max_cost_usd"])
            self._currency = str(state.get("currency") or "USD")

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

    def _empty_state(
        self, root_task_id: str, max_cost_usd: float, budget_mode: str, currency: str
    ) -> dict[str, Any]:
        now = time.time()
        return {
            "schema_version": SCHEMA_VERSION,
            "root_task_id": root_task_id,
            "budget_mode": budget_mode,
            "max_cost_usd": float(max_cost_usd),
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

                state.setdefault("active_reservations", {})
                state.setdefault("entries", [])
                yield state
                if mutate or created:
                    state["updated_at"] = time.time()
                    _atomic_write_json(self.ledger_path, state)

    @staticmethod
    def _compute_totals(state: dict[str, Any]) -> dict[str, Any]:
        metered_spent = 0.0
        ambiguous_retained = 0.0
        estimated_unreported = 0.0
        flat_calls = 0
        flat_tokens = 0
        local_calls = 0
        local_seconds = 0.0
        elec_kwh = 0.0
        elec_usd = 0.0
        prompt_tok = 0
        comp_tok = 0
        cached_tok = 0
        write_tok = 0
        reason_tok = 0
        settled_n = 0
        released_n = 0
        ambiguous_n = 0
        refused_n = 0
        wire_posts = 0
        seen_entries: set[str] = set()

        for ent in state.get("entries") or ():
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("entry_id") or "")
            if eid and eid in seen_entries:
                continue
            if eid:
                seen_entries.add(eid)
            status = str(ent.get("status") or "")
            mode = str(ent.get("billing_mode") or BILLING_METERED_API)
            if status == "settled":
                settled_n += 1
                if mode == BILLING_METERED_API:
                    if ent.get("actual_usd") is not None:
                        metered_spent += float(ent["actual_usd"])
                    elif ent.get("estimated_usd"):
                        estimated_unreported += float(ent["estimated_usd"])
                elif mode == BILLING_FLAT_RATE_QUOTA:
                    flat_calls += 1
                    flat_tokens += int(ent.get("prompt_tokens") or 0) + int(ent.get("completion_tokens") or 0)
                elif mode == BILLING_LOCAL_GPU:
                    local_calls += 1
                    local_seconds += float(ent.get("local_gpu_seconds") or 0.0)
                    elec_kwh += float(ent.get("electricity_kwh_est") or 0.0)
                    elec_usd += float(ent.get("electricity_usd_est") or 0.0)
            elif status == "released_unbilled":
                released_n += 1
            elif status == "ambiguous_retained":
                ambiguous_n += 1
                ambiguous_retained += float(ent.get("retained_liability_usd") or 0.0)
            elif status == "refused":
                refused_n += 1

            # WP04/R07 audit: every recorded wire dispatch maps onto an
            # entry; a total above the entry count means a hidden replay.
            wire_posts += int(ent.get("wire_posts") or 0)

            prompt_tok += int(ent.get("prompt_tokens") or 0)
            comp_tok += int(ent.get("completion_tokens") or 0)
            cached_tok += int(ent.get("cached_tokens") or 0)
            write_tok += int(ent.get("cache_write_tokens") or 0)
            reason_tok += int(ent.get("reasoning_tokens") or 0)

        active_reserved = 0.0
        for res in (state.get("active_reservations") or {}).values():
            if isinstance(res, dict):
                active_reserved += max(0.0, float(res.get("upper_bound_usd") or 0.0))

        total_committed = metered_spent + active_reserved + ambiguous_retained
        return {
            "metered_api_usd": round(metered_spent, 9),
            "reserved_usd": round(active_reserved, 9),
            "ambiguous_liability_usd": round(ambiguous_retained, 9),
            "total_committed_usd": round(total_committed, 9),
            "estimated_unreported_usd": round(estimated_unreported, 9),
            "flat_rate_quota_calls": flat_calls,
            "flat_rate_quota_tokens": flat_tokens,
            "local_gpu_calls": local_calls,
            "local_gpu_seconds": round(local_seconds, 3),
            "electricity_kwh_est": round(elec_kwh, 9),
            "electricity_usd_est": round(elec_usd, 9),
            "attempts": len(seen_entries) if seen_entries else len(state.get("entries") or ()),
            "settled_attempts": settled_n,
            "released_unbilled_attempts": released_n,
            "ambiguous_attempts": ambiguous_n,
            "refused_attempts": refused_n,
            "wire_posts": wire_posts,
            "prompt_tokens": prompt_tok,
            "completion_tokens": comp_tok,
            "cached_tokens": cached_tok,
            "cache_write_tokens": write_tok,
            "reasoning_tokens": reason_tok,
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
        cap = float(state.get("max_cost_usd") or 0.0)
        if totals["total_committed_usd"] >= cap - 1e-12:
            raise StrictBudgetRefusal(
                f"Strict cost cap exhausted (${totals['total_committed_usd']:.4f} "
                f"committed of ${cap:.4f}).",
                reason_code="cap_exceeded",
            )

    def check(self) -> None:
        with self._locked_state(mutate=False) as state:
            self._check_state_strict(state)

    def reserve(self, quote: Quote) -> str:
        """Atomically reserve ``quote.upper_bound_usd`` across processes before sending."""
        res_id = f"res_{uuid.uuid4().hex[:16]}"
        refusal: tuple[str, str] | None = None
        with self._locked_state(mutate=True) as state:
            is_strict = (
                str(state.get("budget_mode")) == BUDGET_MODE_STRICT
                and float(state.get("max_cost_usd") or 0.0) > 0.0
            )
            cap = float(state.get("max_cost_usd") or 0.0)

            def _record_refusal(reason_code: str, msg: str) -> None:
                nonlocal refusal
                state["entries"].append({
                    "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                    "root_task_id": quote.root_task_id or state["root_task_id"],
                    "child_id": quote.child_id,
                    "attempt_id": quote.attempt_id,
                    "request_id": quote.request_id,
                    "site": "reserve",
                    "model": quote.model,
                    "endpoint": quote.endpoint,
                    "provider": quote.provider,
                    "billing_mode": quote.billing_mode,
                    "status": "refused",
                    "reason": reason_code,
                    "reserved_usd": 0.0,
                    "actual_usd": 0.0,
                    "retained_liability_usd": 0.0,
                    "estimated_usd": 0.0,
                    "usage_reported": False,
                    "price_status": quote.price_status,
                    "rate_source": quote.rate_source,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 0,
                    "timestamp": time.time(),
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
                    else:
                        totals = self._compute_totals(state)
                        if totals["total_committed_usd"] + quote.upper_bound_usd > cap + 1e-12:
                            _record_refusal(
                                "cap_exceeded",
                                f"Strict cost cap: reserving this call "
                                f"(~${quote.upper_bound_usd:.6f}) would exceed the "
                                f"${cap:.4f} cap (${totals['total_committed_usd']:.4f} "
                                "already spent, reserved, or retained).",
                            )

            if refusal is None:
                bound = float(quote.upper_bound_usd or 0.0) if quote.billing_mode == BILLING_METERED_API else 0.0
                state["active_reservations"][res_id] = {
                    "reservation_id": res_id,
                    "attempt_id": quote.attempt_id,
                    "request_id": quote.request_id,
                    "root_task_id": quote.root_task_id or state["root_task_id"],
                    "child_id": quote.child_id,
                    "pid": os.getpid(),
                    "upper_bound_usd": round(bound, 9),
                    "state": "reserved",
                    "reserved_at": time.time(),
                    "dispatched_at": None,
                    "wire_posts": 0,
                    "quote": quote.to_dict(),
                }
                return res_id
        # Raise only AFTER the locked state has been atomically persisted.
        assert refusal is not None
        raise StrictBudgetRefusal(refusal[1], reason_code=refusal[0])

    def mark_dispatched(self, reservation_id: str) -> None:
        """Persist that request bytes are leaving the process."""
        with self._locked_state(mutate=True) as state:
            res = state["active_reservations"].get(str(reservation_id))
            if isinstance(res, dict):
                res["state"] = "dispatched"
                res["dispatched_at"] = time.time()

    def record_wire_post(self, reservation_id: str) -> int:
        """Count one wire POST against the active reservation (WP04/R07).

        The transport calls this at the socket-level dispatch point of every
        reserved attempt -- streaming and non-streaming, every provider branch
        alike -- so a receipt can prove wire dispatches map onto ledger
        entries: a settled, released or retained entry carries ``wire_posts``,
        and more than one dispatch on a reservation means a provably
        unaccepted pre-connect retry. Hidden replay of a potentially accepted
        POST beneath the billing boundary is prohibited, so recorded wire
        dispatches can never exceed the ledger entries that account for them.

        Returns the new count, or 0 when the reservation is unknown.
        """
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
    ) -> None:
        """Release a reservation at ``$0`` ONLY when known unbilled."""
        with self._locked_state(mutate=True) as state:
            res = state["active_reservations"].pop(str(reservation_id), None)
            if not isinstance(res, dict):
                return
            q = res.get("quote") or {}
            state["entries"].append({
                "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                "reservation_id": str(reservation_id),
                "root_task_id": res.get("root_task_id") or state["root_task_id"],
                "child_id": str(res.get("child_id") or ""),
                "attempt_id": str(res.get("attempt_id") or ""),
                "request_id": str(res.get("request_id") or ""),
                "site": "release_unbilled",
                "model": str(q.get("model") or ""),
                "endpoint": str(q.get("endpoint") or ""),
                "provider": str(q.get("provider") or ""),
                "billing_mode": str(q.get("billing_mode") or BILLING_METERED_API),
                "status": "released_unbilled",
                "reason": str(reason or ""),
                "status_code": status_code,
                "reserved_usd": float(res.get("upper_bound_usd") or 0.0),
                "wire_posts": int(res.get("wire_posts") or 0),
                "actual_usd": 0.0,
                "retained_liability_usd": 0.0,
                "estimated_usd": 0.0,
                "usage_reported": False,
                "price_status": str(q.get("price_status") or PRICE_STATUS_UNKNOWN),
                "rate_source": str(q.get("rate_source") or ""),
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "timestamp": time.time(),
            })

    def retain_ambiguous(
        self,
        reservation_id: str,
        *,
        reason: str = "",
        poison: bool = False,
    ) -> None:
        """Retain the upper-bound liability on an ambiguous post-accept failure."""
        with self._locked_state(mutate=True) as state:
            res = state["active_reservations"].pop(str(reservation_id), None)
            if not isinstance(res, dict):
                return
            q = res.get("quote") or {}
            bound = max(0.0, float(res.get("upper_bound_usd") or 0.0))
            state["entries"].append({
                "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                "reservation_id": str(reservation_id),
                "root_task_id": res.get("root_task_id") or state["root_task_id"],
                "child_id": str(res.get("child_id") or ""),
                "attempt_id": str(res.get("attempt_id") or ""),
                "request_id": str(res.get("request_id") or ""),
                "site": "ambiguous",
                "model": str(q.get("model") or ""),
                "endpoint": str(q.get("endpoint") or ""),
                "provider": str(q.get("provider") or ""),
                "billing_mode": str(q.get("billing_mode") or BILLING_METERED_API),
                "status": "ambiguous_retained",
                "reason": str(reason or "ambiguous post-accept disconnect"),
                "reserved_usd": bound,
                "wire_posts": int(res.get("wire_posts") or 0),
                "actual_usd": None,
                "retained_liability_usd": bound,
                "estimated_usd": 0.0,
                "usage_reported": False,
                "price_status": str(q.get("price_status") or PRICE_STATUS_UNKNOWN),
                "rate_source": str(q.get("rate_source") or ""),
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "timestamp": time.time(),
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
    ) -> bool:
        """Reconcile a previously retained ambiguous reservation with known actual cost."""
        usd = max(0.0, float(actual_usd))
        with self._locked_state(mutate=True) as state:
            # Check active reservations first (e.g. recovered after SIGKILL).
            res = state["active_reservations"].pop(str(reservation_id), None)
            if isinstance(res, dict):
                q = res.get("quote") or {}
                state["entries"].append({
                    "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                    "reservation_id": str(reservation_id),
                    "root_task_id": res.get("root_task_id") or state["root_task_id"],
                    "child_id": str(res.get("child_id") or ""),
                    "attempt_id": str(res.get("attempt_id") or ""),
                    "request_id": str(res.get("request_id") or ""),
                    "site": "reconciled",
                    "model": str(q.get("model") or ""),
                    "endpoint": str(q.get("endpoint") or ""),
                    "provider": str(q.get("provider") or ""),
                    "billing_mode": str(q.get("billing_mode") or BILLING_METERED_API),
                    "status": "settled",
                    "reason": str(note or "manual reconciliation"),
                    "reserved_usd": float(res.get("upper_bound_usd") or 0.0),
                    "wire_posts": int(res.get("wire_posts") or 0),
                    "actual_usd": round(usd, 9),
                    "retained_liability_usd": 0.0,
                    "estimated_usd": round(usd, 9),
                    "usage_reported": True,
                    "price_status": str(q.get("price_status") or PRICE_STATUS_KNOWN),
                    "rate_source": str(q.get("rate_source") or ""),
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 0,
                    "timestamp": time.time(),
                })
                return True

            for ent in state.get("entries") or ():
                if (
                    isinstance(ent, dict)
                    and ent.get("reservation_id") == str(reservation_id)
                    and ent.get("status") == "ambiguous_retained"
                ):
                    ent["status"] = "settled"
                    ent["actual_usd"] = round(usd, 9)
                    ent["retained_liability_usd"] = 0.0
                    ent["usage_reported"] = True
                    ent["reconciled_at"] = time.time()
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
    ) -> dict[str, Any]:
        """Settle a completed attempt, enforcing strict fail-closed on missing usage."""
        pending_refusal: tuple[str, str] | None = None
        with self._locked_state(mutate=True) as state:
            is_strict = (
                str(state.get("budget_mode")) == BUDGET_MODE_STRICT
                and float(state.get("max_cost_usd") or 0.0) > 0.0
            )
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
                bound = max(0.0, float(res.get("upper_bound_usd") or 0.0))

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
                        "root_task_id": res.get("root_task_id") or state["root_task_id"],
                        "child_id": str(res.get("child_id") or ""),
                        "attempt_id": str(res.get("attempt_id") or ""),
                        "request_id": str(res.get("request_id") or ""),
                        "site": str(site or "call"),
                        "model": str(q.get("model") or ""),
                        "endpoint": str(q.get("endpoint") or ""),
                        "provider": str(q.get("provider") or ""),
                        "billing_mode": cost.billing_mode,
                        "status": "ambiguous_retained",
                        "reason": "missing_usage_strict",
                        "reserved_usd": bound,
                        "wire_posts": int(res.get("wire_posts") or 0),
                        "actual_usd": None,
                        "retained_liability_usd": bound,
                        "estimated_usd": cost.estimated_usd,
                        "usage_reported": False,
                        "price_status": cost.price_status,
                        "rate_source": str(q.get("rate_source") or ""),
                        "prompt_tokens": cost.prompt_tokens,
                        "completion_tokens": cost.completion_tokens,
                        "cached_tokens": cost.cached_tokens,
                        "cache_write_tokens": cost.cache_write_tokens,
                        "reasoning_tokens": cost.reasoning_tokens,
                        "finish_reason": str(finish_reason or ""),
                        "timestamp": time.time(),
                    }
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
                    entry = {
                        "entry_id": f"ent_{uuid.uuid4().hex[:16]}",
                        "reservation_id": str(reservation_id),
                        "root_task_id": res.get("root_task_id") or state["root_task_id"],
                        "child_id": str(res.get("child_id") or ""),
                        "attempt_id": str(res.get("attempt_id") or ""),
                        "request_id": str(res.get("request_id") or ""),
                        "site": str(site or "call"),
                        "model": str(q.get("model") or ""),
                        "endpoint": str(q.get("endpoint") or ""),
                        "provider": str(q.get("provider") or ""),
                        "billing_mode": cost.billing_mode,
                        "status": "settled",
                        "reserved_usd": bound,
                        "wire_posts": int(res.get("wire_posts") or 0),
                        "actual_usd": cost.actual_usd,
                        "retained_liability_usd": 0.0,
                        "estimated_usd": cost.estimated_usd,
                        "usage_reported": cost.usage_reported,
                        "is_estimated": cost.is_estimated,
                        "price_status": cost.price_status,
                        "rate_source": str(q.get("rate_source") or ""),
                        "currency": str(q.get("currency") or "USD"),
                        "rate_version": str(q.get("rate_version") or RATE_VERSION),
                        "context_tier": str(q.get("context_tier") or "standard"),
                        "prompt_tokens": cost.prompt_tokens,
                        "completion_tokens": cost.completion_tokens,
                        "fresh_input_tokens": cost.fresh_input_tokens,
                        "cached_tokens": cost.cached_tokens,
                        "cache_write_tokens": cost.cache_write_tokens,
                        "reasoning_tokens": cost.reasoning_tokens,
                        "provider_tool_usd": cost.provider_tool_usd,
                        "local_gpu_seconds": round(float(seconds or 0.0), 3) if cost.billing_mode == BILLING_LOCAL_GPU else 0.0,
                        "electricity_kwh_est": kwh,
                        "electricity_usd_est": elec_usd,
                        "flat_rate_quota_units": (cost.prompt_tokens + cost.completion_tokens) if cost.billing_mode == BILLING_FLAT_RATE_QUOTA else 0,
                        "finish_reason": str(finish_reason or ""),
                        "timestamp": time.time(),
                    }
                    state["entries"].append(entry)
                    return entry
        # Raise only AFTER the locked state has been atomically persisted.
        assert pending_refusal is not None
        raise StrictBudgetRefusal(pending_refusal[1], reason_code=pending_refusal[0])

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe live summary reloaded from disk under lock."""
        with self._locked_state(mutate=False) as state:
            totals = self._compute_totals(state)
            cap = float(state.get("max_cost_usd") or 0.0)
            is_strict = str(state.get("budget_mode")) == BUDGET_MODE_STRICT and cap > 0.0
            poisoned = bool(state.get("poisoned"))
            ok = True
            reason = ""
            if is_strict and poisoned:
                ok = False
                reason = str(state.get("poison_reason") or "poisoned")
            elif is_strict and totals["total_committed_usd"] >= cap - 1e-12:
                ok = False
                reason = "cap_exceeded"
            return {
                "schema_version": SCHEMA_VERSION,
                "root_task_id": str(state["root_task_id"]),
                "ledger_path": str(self.ledger_path),
                "budget_mode": str(state["budget_mode"]),
                "strict": is_strict,
                "max_cost_usd": cap,
                "currency": str(state.get("currency") or "USD"),
                "spent_usd": totals["metered_api_usd"],
                "reserved_usd": totals["reserved_usd"],
                "ambiguous_liability_usd": totals["ambiguous_liability_usd"],
                "committed_usd": totals["total_committed_usd"],
                "remaining_usd": round(max(0.0, cap - totals["total_committed_usd"]), 9) if cap > 0.0 else None,
                "poisoned": poisoned,
                "poison_reason": str(state.get("poison_reason") or ""),
                "ok": ok,
                "reason": reason,
                "active_reservations": len(state.get("active_reservations") or {}),
            }

    def export_receipt(self, *, output_path: str | Path | None = None) -> dict[str, Any]:
        """Export one redacted machine-readable receipt for this task ledger."""
        with self._locked_state(mutate=False) as state:
            receipt = _build_receipt_from_state(state)
        if output_path is not None:
            _atomic_write_json(Path(output_path), receipt)
        return receipt


def _build_receipt_from_state(state: dict[str, Any]) -> dict[str, Any]:
    totals = BillingLedger._compute_totals(state)
    by_child: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_site: dict[str, dict[str, Any]] = {}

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

        child_key = str(ent.get("child_id") or "root")
        model_key = str(ent.get("model") or "unknown")
        site_key = str(ent.get("site") or "call")
        for bucket_map, key in ((by_child, child_key), (by_model, model_key), (by_site, site_key)):
            b = bucket_map.setdefault(
                key,
                {
                    "attempts": 0,
                    "metered_api_usd": 0.0,
                    "ambiguous_liability_usd": 0.0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 0,
                },
            )
            b["attempts"] += 1
            if ent.get("status") == "settled" and ent.get("billing_mode") == BILLING_METERED_API:
                if ent.get("actual_usd") is not None:
                    b["metered_api_usd"] = round(b["metered_api_usd"] + float(ent["actual_usd"]), 9)
            elif ent.get("status") == "ambiguous_retained":
                b["ambiguous_liability_usd"] = round(
                    b["ambiguous_liability_usd"] + float(ent.get("retained_liability_usd") or 0.0), 9
                )
            b["prompt_tokens"] += int(ent.get("prompt_tokens") or 0)
            b["completion_tokens"] += int(ent.get("completion_tokens") or 0)
            b["cached_tokens"] += int(ent.get("cached_tokens") or 0)
            b["cache_write_tokens"] += int(ent.get("cache_write_tokens") or 0)
            b["reasoning_tokens"] += int(ent.get("reasoning_tokens") or 0)

    active = [
        {
            "reservation_id": str(r.get("reservation_id") or k),
            "attempt_id": str(r.get("attempt_id") or ""),
            "request_id": str(r.get("request_id") or ""),
            "child_id": str(r.get("child_id") or ""),
            "pid": r.get("pid"),
            "state": str(r.get("state") or "reserved"),
            "upper_bound_usd": float(r.get("upper_bound_usd") or 0.0),
            "model": str((r.get("quote") or {}).get("model") or ""),
        }
        for k, r in (state.get("active_reservations") or {}).items()
        if isinstance(r, dict)
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "root_task_id": str(state.get("root_task_id") or ""),
        "budget_mode": str(state.get("budget_mode") or BUDGET_MODE_ADVISORY),
        "max_cost_usd": float(state.get("max_cost_usd") or 0.0),
        "currency": str(state.get("currency") or "USD"),
        "poisoned": bool(state.get("poisoned")),
        "poison_reason": str(state.get("poison_reason") or ""),
        "totals": totals,
        "by_child": by_child,
        "by_model": by_model,
        "by_site": by_site,
        "active_reservations": active,
        "entries": entries,
        "exported_at": time.time(),
    }


def export_receipt(
    source: BillingLedger | str | Path,
    *,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Export a machine-readable JSON receipt from a :class:`BillingLedger` or file path."""
    if isinstance(source, BillingLedger):
        return source.export_receipt(output_path=output_path)
    path = Path(source)
    state = json.loads(path.read_text(encoding="utf-8"))
    receipt = _build_receipt_from_state(state)
    if output_path is not None:
        _atomic_write_json(Path(output_path), receipt)
    return receipt


# ------------------------------------------------------- context binding


def create_task_ledger(
    root_task_id: str | None = None,
    *,
    max_cost_usd: float = 0.0,
    strict: bool = False,
    budget_dir: str | Path | None = None,
    workspace_root: str | Path | None = None,
    ledger_path: str | Path | None = None,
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
    "PRICE_STATUS_EXPLICIT_ZERO",
    "PRICE_STATUS_KNOWN",
    "PRICE_STATUS_UNKNOWN",
    "Quote",
    "RATE_VERSION",
    "ResolvedRates",
    "SCHEMA_VERSION",
    "StrictBudgetRefusal",
    "bind_ledger",
    "compute_actual_cost",
    "create_task_ledger",
    "current_ledger",
    "estimate_local_electricity",
    "estimate_payload_tokens",
    "export_receipt",
    "quote_attempt",
    "resolve_billing_mode",
    "resolve_rates",
    "use_ledger",
]
