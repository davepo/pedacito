"""Provider-specific caching, tier eligibility and billing policy (WP-9617).

Offline, dependency-light policy core for dated capability/pricing records,
provider-specific cache economics, service-tier eligibility, aggregator route
tracking, token-category normalization and conservative liability reservation.

Design rules (aligned with WP-9610/9611 and the v0.9.6 invariants):

* Every record is keyed by the exact route: provider, endpoint, model/version,
  region and service tier.  No fuzzy route inheritance (an aggregator never
  inherits a direct provider's price or capability assumptions).
* All money is ``Decimal`` USD and integer micro-USD.  Reservations round *up*
  to the micro-dollar; confirmed settlement rounds half-up.  Binary floats are
  never used for arithmetic.
* Evidence labels are always one of ``simulated``, ``documented``,
  ``unsupported`` or ``live-verified``.  This offline module never fabricates
  ``live-verified``: fixtures reject that label and every produced matrix has
  an empty ``live_verified`` list.
* Explicit remote cache storage requires an exact-route, same-instance,
  unexpired :class:`StorageAuthorization`.  Retention and instance boundaries
  are enforced before savings are accepted.
* Missing prices or missing/incomplete usage remain ``unknown`` and are never
  silently treated as free.  Strict callers refuse unknown/unbounded work.
* Reservations always assume a full cache miss (no discount), include creation
  and full requested-TTL storage liability plus outstanding storage, and are
  capped at :data:`MAX_LIABILITY_RESERVATION_USD` (USD 2.00).  Requested batch
  tiers are never counted as discounts until a receipt confirms the delivered
  tier.  Continuation IDs never reduce billing or liability.

No network calls, credentials or hosted requests are made by this module.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext
from typing import Any, Iterable, Mapping
from urllib.parse import quote

__all__ = [
    "CachePolicyError", "CachePolicyRefusal", "UnknownPricingRefusal",
    "UnauthorizedStorageRefusal", "FallbackDeniedRefusal",
    "LiabilityCapRefusal", "IneligibleTierRefusal",
    "ceil_micro_usd", "round_micro_usd", "micro_to_usd",
    "token_cost_exact_usd", "storage_liability_exact_usd",
    "Route", "ContextPricing", "PriceRecord", "CapabilityRecord",
    "PolicyCatalog", "aggregator_billing_route", "tier1_routes",
    "tier2_routes", "documented_catalog",
    "UsageNormalization", "normalize_usage",
    "TierDecision", "decide_service_tier", "batch_tier_status",
    "economy_tier_recommendation",
    "SettlementResult", "settle_usage",
    "StorageAuthorization", "StorageAuthorizationDecision",
    "authorize_storage", "StorageLiabilityLedger",
    "CacheEconomics", "evaluate_cache_economics",
    "LiabilityReservation", "reserve_liability",
    "AggregatorResolution", "resolve_aggregator_route",
    "ContinuationComparison", "compare_continue_vs_switch",
    "SanitizedCacheFixture", "qualify_fixture", "default_tier1_fixtures",
    "qualify_platform_matrix", "qualify_tier1_matrix",
]

VERSION = 1

SIMULATED = "simulated"
DOCUMENTED = "documented"
UNSUPPORTED = "unsupported"
LIVE_VERIFIED = "live-verified"
EVIDENCE_LEVELS = (SIMULATED, DOCUMENTED, UNSUPPORTED, LIVE_VERIFIED)

MICRO_USD = Decimal("0.000001")
MILLION = Decimal("1000000")
MAX_LIABILITY_RESERVATION_USD = Decimal("2.00")
MAX_LIABILITY_RESERVATION_MICRO_USD = 2_000_000

# WP-9611 count-confidence vocabulary (kept local so this module stays
# import-light and can be tested independently of billing.py).
COUNT_EXACT = "exact"
COUNT_DEFENSIBLE_UPPER_BOUND = "defensible_upper_bound"
COUNT_ADVISORY_ESTIMATE = "advisory_estimate"
COUNT_UNKNOWN = "unknown"

PRICE_STATUS_KNOWN = "known"
PRICE_STATUS_EXPLICIT_ZERO = "explicit_zero"
PRICE_STATUS_UNKNOWN = "unknown"

CACHE_MODE_NONE = "none"
CACHE_MODE_IMPLICIT = "implicit"
CACHE_MODE_EXPLICIT = "explicit"
CACHE_MODE_BOTH = "both"
CACHE_MODE_UNKNOWN = "unknown"
CACHE_MODES = (CACHE_MODE_NONE, CACHE_MODE_IMPLICIT, CACHE_MODE_EXPLICIT,
               CACHE_MODE_BOTH, CACHE_MODE_UNKNOWN)

DISCOUNTED_TIERS = frozenset({"batch", "flex", "async", "asynchronous"})
KNOWN_TIERS = frozenset({"standard", "priority"}) | DISCOUNTED_TIERS

TIER1_PLATFORMS = (
    "google_ai_studio",
    "deepseek",
    "openai",
    "anthropic",
    "alibaba_qwen",
)
TIER2_PROVIDERS = ("openrouter", "xai", "compatible")

_PROVIDER_ALIASES = {
    "google": "google_ai_studio",
    "google_ai_studio": "google_ai_studio",
    "gemini": "google_ai_studio",
    "deepseek": "deepseek",
    "openai": "openai",
    "anthropic": "anthropic",
    "alibaba": "alibaba_qwen",
    "alibaba_cloud": "alibaba_qwen",
    "alibaba_qwen": "alibaba_qwen",
    "qwen": "alibaba_qwen",
    "dashscope": "alibaba_qwen",
    "openrouter": "openrouter",
    "xai": "xai",
    "compatible": "compatible",
}


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


class CachePolicyError(RuntimeError):
    """Base error for cache policy and billing qualification."""

    kind = "provider_cache_policy"


class CachePolicyRefusal(CachePolicyError):
    """Fail-closed refusal before/after dispatch with a machine reason code."""

    def __init__(self, message: str, *, reason_code: str = "cache_policy"):
        super().__init__(message)
        self.reason_code = str(reason_code or "cache_policy")


class UnknownPricingRefusal(CachePolicyRefusal):
    """A missing price/usage component prevents a bounded quote."""


class UnauthorizedStorageRefusal(CachePolicyRefusal):
    """Explicit remote cache storage lacks an exact authorization."""


class FallbackDeniedRefusal(CachePolicyRefusal):
    """An aggregator attempted an unrequested or unauthorized upstream route."""


class LiabilityCapRefusal(CachePolicyRefusal):
    """Worst-case reservation exceeded the strict liability cap."""


class IneligibleTierRefusal(CachePolicyRefusal):
    """A discounted/asynchronous tier was requested for ineligible work."""


# ---------------------------------------------------------------------------
# Exact Decimal / micro-USD helpers
# ---------------------------------------------------------------------------


def _today_iso() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _resolve_as_of(as_of: str | None) -> str:
    value = as_of if as_of is not None else _today_iso()
    return _validate_date(value, "as_of")


def _validate_date(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be an ISO date string (YYYY-MM-DD)")
    text = value.strip()
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO date string (YYYY-MM-DD): {value!r}") from exc
    return parsed.isoformat()


def _to_decimal(value: Any, *, field_name: str = "amount", allow_negative: bool = False) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            d = Decimal(str(value).strip())
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"{field_name} is not a decimal number: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"{field_name} must be finite: {value!r}")
    if not allow_negative and d < 0:
        raise ValueError(f"{field_name} must be non-negative: {value!r}")
    return d


def _to_nonneg_int(value: Any, *, field_name: str = "tokens") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer: {value!r}")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative: {value!r}")
    return int(value)


def _validate_evidence(value: Any, *, context: str = "evidence") -> str:
    label = str(value or "").strip().lower()
    if label not in EVIDENCE_LEVELS:
        raise ValueError(f"{context} must be one of {EVIDENCE_LEVELS}: {value!r}")
    if label == LIVE_VERIFIED:
        raise ValueError(
            f"{context}: offline cache policy cannot claim live-verified evidence; "
            "attach explicit live evidence outside this module")
    return label


def ceil_micro_usd(amount: Any) -> int:
    """Conservative reservation rounding: round a non-negative USD amount UP to micro-USD."""
    d = _to_decimal(amount, field_name="amount") or Decimal("0")
    if d <= 0:
        return 0
    micro = d / MICRO_USD
    return int(micro.to_integral_value(rounding=ROUND_CEILING))


def round_micro_usd(amount: Any, *, rounding: str = "half_up") -> int:
    """Round a signed USD amount to integer micro-USD (half-up by default)."""
    d = _to_decimal(amount, field_name="amount", allow_negative=True) or Decimal("0")
    micro = d / MICRO_USD
    mode = {
        "half_up": ROUND_HALF_UP,
        "ceil": ROUND_CEILING,
        "floor": ROUND_FLOOR,
    }.get(str(rounding), ROUND_HALF_UP)
    return int(micro.to_integral_value(rounding=mode))


def micro_to_usd(micro: int | None) -> Decimal | None:
    if micro is None:
        return None
    return Decimal(int(micro)) * MICRO_USD


def token_cost_exact_usd(tokens: int, rate_per_mtok: Any) -> Decimal:
    """Exact Decimal cost for ``tokens`` at a USD-per-million-token rate."""
    n = _to_nonneg_int(tokens)
    rate = _to_decimal(rate_per_mtok, field_name="rate_per_mtok")
    if rate is None:
        raise ValueError("rate_per_mtok is required")
    return Decimal(n) * rate / MILLION


def storage_liability_exact_usd(prefix_tokens: int, rate_per_mtok_hour: Any,
                                ttl_seconds: int) -> Decimal:
    """Exact worst-case storage liability for ``ttl_seconds`` at an hourly rate."""
    n = _to_nonneg_int(prefix_tokens, field_name="prefix_tokens")
    ttl = _to_nonneg_int(ttl_seconds, field_name="ttl_seconds")
    rate = _to_decimal(rate_per_mtok_hour, field_name="storage_rate")
    if rate is None:
        raise ValueError("storage rate is required")
    with localcontext() as ctx:
        ctx.prec = 50
        return Decimal(n) * rate / MILLION * Decimal(ttl) / Decimal(3600)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Route):
        return value.to_dict()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _jsonable(value.to_dict())
    return value


# ---------------------------------------------------------------------------
# Exact route, dated prices and dated capabilities
# ---------------------------------------------------------------------------


def _normalize_endpoint(endpoint: str) -> str:
    text = str(endpoint or "").strip().rstrip("/")
    if not text:
        raise ValueError("endpoint must be non-empty")
    # Lower-case scheme+host while keeping path/query/fragment case intact.
    scheme_sep = text.find("://")
    if scheme_sep > 0:
        scheme = text[:scheme_sep].lower()
        rest = text[scheme_sep + 3:]
        delims = [i for i in (rest.find("/"), rest.find("?"), rest.find("#")) if i >= 0]
        split_at = min(delims) if delims else -1
        if split_at < 0:
            host = rest.lower()
            tail = ""
        else:
            host = rest[:split_at].lower()
            tail = rest[split_at:]
        return f"{scheme}://{host}{tail}"
    return text


@dataclass(frozen=True)
class Route:
    """Exact billing/qualification route key."""

    provider: str
    endpoint: str
    model: str
    version: str
    region: str
    service_tier: str = "standard"

    def __post_init__(self) -> None:
        def _norm(value: Any, name: str) -> str:
            text = str(value or "").strip()
            if not text:
                raise ValueError(f"route.{name} must be non-empty")
            return text

        provider = _norm(self.provider, "provider").lower()
        endpoint = _normalize_endpoint(_norm(self.endpoint, "endpoint"))
        model = _norm(self.model, "model")
        version = _norm(self.version, "version")
        region = _norm(self.region, "region").lower()
        tier = _norm(self.service_tier, "service_tier").lower()
        if tier not in KNOWN_TIERS:
            raise ValueError(f"route.service_tier must be one of {sorted(KNOWN_TIERS)}: {tier!r}")
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "region", region)
        object.__setattr__(self, "service_tier", tier)

    @property
    def key(self) -> tuple[str, str, str, str, str, str]:
        return (self.provider, self.endpoint, self.model, self.version,
                self.region, self.service_tier)

    def with_tier(self, service_tier: str) -> "Route":
        return replace(self, service_tier=service_tier)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "endpoint": self.endpoint,
            "model": self.model,
            "version": self.version,
            "region": self.region,
            "service_tier": self.service_tier,
        }


@dataclass(frozen=True)
class ContextPricing:
    """Resolved long-context tier pricing for a given input token count."""

    tier: str = "standard"
    threshold_tokens: int = 0
    input_multiplier: Decimal = Decimal("1")
    output_multiplier: Decimal = Decimal("1")

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(self.__dict__)


@dataclass(frozen=True)
class PriceRecord:
    """Dated price record for one exact route (USD per million tokens/units)."""

    route: Route
    effective_from: str
    observed_at: str
    input_per_mtok: Decimal | None = None
    output_per_mtok: Decimal | None = None
    cache_write_per_mtok: Decimal | None = None
    cache_read_per_mtok: Decimal | None = None
    cache_storage_per_mtok_hour: Decimal | None = None
    reasoning_per_mtok: Decimal | None = None
    provider_tool_per_call: Decimal | None = None
    cache_write_ttl_rates_per_mtok: tuple[tuple[int, Decimal], ...] = ()
    context_tiers: tuple[int, ...] = ()
    long_context_threshold_tokens: int | None = None
    long_context_input_multiplier: Decimal = Decimal("1")
    long_context_output_multiplier: Decimal = Decimal("1")
    context_tier_multipliers: tuple[tuple[int, Decimal, Decimal], ...] = ()
    currency: str = "USD"
    evidence: str = DOCUMENTED
    source: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.route, Route):
            raise ValueError("PriceRecord.route must be a Route")
        object.__setattr__(self, "effective_from",
                           _validate_date(self.effective_from, "effective_from"))
        object.__setattr__(self, "observed_at",
                           _validate_date(self.observed_at, "observed_at"))
        for name in ("input_per_mtok", "output_per_mtok", "cache_write_per_mtok",
                     "cache_read_per_mtok", "cache_storage_per_mtok_hour",
                     "reasoning_per_mtok", "provider_tool_per_call"):
            value = getattr(self, name)
            object.__setattr__(self, name, _to_decimal(value, field_name=name))
        ttl_rates = []
        for item in self.cache_write_ttl_rates_per_mtok or ():
            try:
                ttl, raw_rate = item
            except (TypeError, ValueError) as exc:
                raise ValueError("cache_write_ttl_rates_per_mtok entries must be (ttl, rate)") from exc
            ttl_i = _to_nonneg_int(int(ttl), field_name="ttl_seconds")
            rate_d = _to_decimal(raw_rate, field_name="cache_write_ttl_rate")
            if rate_d is None:
                raise ValueError("cache write TTL rate cannot be None")
            ttl_rates.append((ttl_i, rate_d))
        ttl_rates.sort(key=lambda pair: pair[0])
        object.__setattr__(self, "cache_write_ttl_rates_per_mtok", tuple(ttl_rates))
        # Context-tier thresholds/multipliers (strictly greater-than breakpoint,
        # matching WP-9611 billing long-context semantics).
        raw_context = self.context_tiers or ()
        context_thresholds: list[int] = []
        implied_multipliers: list[tuple[int, Decimal, Decimal]] = []

        def _add_implied(threshold: Any, im_raw: Any, om_raw: Any) -> None:
            t_i = _to_nonneg_int(int(threshold), field_name="context_tier.threshold_tokens")
            i_m = _to_decimal(im_raw, field_name="context_tier.input_multiplier")
            o_m = _to_decimal(om_raw, field_name="context_tier.output_multiplier")
            if i_m is None or o_m is None:
                raise ValueError("context tier multipliers cannot be None")
            context_thresholds.append(t_i)
            implied_multipliers.append((t_i, i_m, o_m))

        if isinstance(raw_context, Mapping):
            for thr_key, spec in raw_context.items():
                if isinstance(spec, Mapping):
                    _add_implied(thr_key, spec.get("input_multiplier", "1"),
                                 spec.get("output_multiplier", "1"))
                elif isinstance(spec, (tuple, list)) and len(spec) >= 2:
                    _add_implied(thr_key, spec[0], spec[1] if len(spec) > 1 else spec[0])
                elif isinstance(spec, (tuple, list)) and len(spec) == 1:
                    _add_implied(thr_key, spec[0], spec[0])
                else:
                    _add_implied(thr_key, spec, spec)
        else:
            if isinstance(raw_context, (int, str, Decimal)) and not isinstance(raw_context, bool):
                raw_context = (raw_context,)
            for item in raw_context:
                if isinstance(item, Mapping):
                    thr = item.get("threshold_tokens", item.get("threshold"))
                    _add_implied(thr, item.get("input_multiplier", "1"),
                                 item.get("output_multiplier", "1"))
                elif isinstance(item, (tuple, list)) and len(item) == 3:
                    _add_implied(item[0], item[1], item[2])
                else:
                    t_i = _to_nonneg_int(int(item), field_name="context_tiers")
                    context_thresholds.append(t_i)
        object.__setattr__(self, "context_tiers",
                           tuple(sorted(set(context_thresholds))))
        raw_multipliers = self.context_tier_multipliers or ()
        parsed_multipliers: list[tuple[int, Decimal, Decimal]] = []
        for item in raw_multipliers:
            if not isinstance(item, (tuple, list)) or len(item) != 3:
                raise ValueError("context_tier_multipliers entries must be (threshold, input_mult, output_mult)")
            t_i = _to_nonneg_int(int(item[0]), field_name="context_tier.threshold_tokens")
            i_m = _to_decimal(item[1], field_name="context_tier.input_multiplier")
            o_m = _to_decimal(item[2], field_name="context_tier.output_multiplier")
            if i_m is None or o_m is None:
                raise ValueError("context tier multipliers cannot be None")
            parsed_multipliers.append((t_i, i_m, o_m))
        by_threshold: dict[int, tuple[int, Decimal, Decimal]] = {}
        for pair in implied_multipliers + parsed_multipliers:
            if pair[0] not in by_threshold:
                by_threshold[pair[0]] = pair
        lc_threshold = self.long_context_threshold_tokens
        if lc_threshold is not None:
            lc_threshold = _to_nonneg_int(int(lc_threshold),
                                          field_name="long_context_threshold_tokens")
        lc_in = _to_decimal(self.long_context_input_multiplier,
                            field_name="long_context_input_multiplier")
        lc_out = _to_decimal(self.long_context_output_multiplier,
                             field_name="long_context_output_multiplier")
        if lc_in is None or lc_out is None:
            raise ValueError("long_context multipliers cannot be None")
        if lc_threshold is not None:
            by_threshold[lc_threshold] = (lc_threshold, lc_in, lc_out)
        # If thresholds were given as plain ints, pair them with the long-context
        # multiplier fields (default 1) so a threshold still selects its tier.
        for t_i in self.context_tiers:
            if t_i not in by_threshold:
                by_threshold[t_i] = (t_i, lc_in, lc_out)
        merged_explicit = sorted(by_threshold.values(), key=lambda pair: pair[0])
        object.__setattr__(self, "context_tier_multipliers", tuple(merged_explicit))
        object.__setattr__(self, "long_context_threshold_tokens", lc_threshold)
        object.__setattr__(self, "long_context_input_multiplier", lc_in)
        object.__setattr__(self, "long_context_output_multiplier", lc_out)
        evidence = _validate_evidence(self.evidence, context="PriceRecord.evidence")
        object.__setattr__(self, "evidence", evidence)
        currency = str(self.currency or "").strip().upper()
        if currency != "USD":
            raise ValueError("only USD price records are supported")
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "source", str(self.source or ""))

    @property
    def price_status(self) -> str:
        if self.input_per_mtok is None or self.output_per_mtok is None:
            return PRICE_STATUS_UNKNOWN
        if self.input_per_mtok == 0 and self.output_per_mtok == 0:
            return PRICE_STATUS_EXPLICIT_ZERO
        return PRICE_STATUS_KNOWN

    def cache_write_rate_for(self, ttl_seconds: int | None = None) -> Decimal | None:
        if self.cache_write_ttl_rates_per_mtok:
            if ttl_seconds is not None:
                for ttl, rate in self.cache_write_ttl_rates_per_mtok:
                    if int(ttl) == int(ttl_seconds):
                        return rate
                return None
            return self.cache_write_per_mtok
        return self.cache_write_per_mtok

    def resolve_context_pricing(self, input_tokens: int | None) -> ContextPricing:
        """Resolve the pricing tier for ``input_tokens`` (threshold is strict >)."""
        tokens = _to_nonneg_int(int(input_tokens or 0), field_name="input_tokens")
        selected: tuple[int, Decimal, Decimal] | None = None
        for thr, im, om in self.context_tier_multipliers:
            if tokens > thr:
                selected = (thr, im, om)
        if selected is None:
            return ContextPricing()
        return ContextPricing(
            tier="long_context", threshold_tokens=selected[0],
            input_multiplier=selected[1], output_multiplier=selected[2])

    def to_dict(self) -> dict[str, Any]:
        return _jsonable({
            "route": self.route,
            "effective_from": self.effective_from,
            "observed_at": self.observed_at,
            "input_per_mtok": self.input_per_mtok,
            "output_per_mtok": self.output_per_mtok,
            "cache_write_per_mtok": self.cache_write_per_mtok,
            "cache_read_per_mtok": self.cache_read_per_mtok,
            "cache_storage_per_mtok_hour": self.cache_storage_per_mtok_hour,
            "reasoning_per_mtok": self.reasoning_per_mtok,
            "provider_tool_per_call": self.provider_tool_per_call,
            "cache_write_ttl_rates_per_mtok": self.cache_write_ttl_rates_per_mtok,
            "context_tiers": self.context_tiers,
            "long_context_threshold_tokens": self.long_context_threshold_tokens,
            "long_context_input_multiplier": self.long_context_input_multiplier,
            "long_context_output_multiplier": self.long_context_output_multiplier,
            "context_tier_multipliers": self.context_tier_multipliers,
            "currency": self.currency,
            "evidence": self.evidence,
            "source": self.source,
            "price_status": self.price_status,
        })


@dataclass(frozen=True)
class CapabilityRecord:
    """Dated capability/caching record for one exact route."""

    route: Route
    effective_from: str
    observed_at: str
    evidence: str = DOCUMENTED
    cache_mode: str = CACHE_MODE_UNKNOWN
    min_prefix_tokens: int | None = None
    cache_write_ttls_seconds: tuple[int, ...] = ()
    default_cache_ttl_seconds: int | None = None
    max_cache_ttl_seconds: int | None = None
    cache_storage_billing: str = CACHE_MODE_UNKNOWN  # per_mtok_hour | included_in_write | none | unknown
    requires_explicit_remote_storage: bool = False
    supports_automatic_cache: bool = False
    supports_explicit_cache: bool = False
    supports_cache_refresh: bool = False
    supports_cache_breakpoints: bool = False
    max_cache_breakpoints: int | None = None
    supports_reasoning_control: bool = False
    reasoning_controls: tuple[str, ...] = ()
    continuation_billing_policy: str = "unknown"
    supports_tool_cache: bool = False
    supports_batch: bool = False
    supports_flex: bool = False
    supports_async: bool = False
    latency_tolerant_tiers: tuple[str, ...] = ()
    context_tiers: tuple[int, ...] = ()
    retention_scope: str = "unknown"
    max_retention_seconds: int | None = None
    instance_boundary: str = "unknown"
    shared_across_instances: bool = False
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.route, Route):
            raise ValueError("CapabilityRecord.route must be a Route")
        object.__setattr__(self, "effective_from",
                           _validate_date(self.effective_from, "effective_from"))
        object.__setattr__(self, "observed_at",
                           _validate_date(self.observed_at, "observed_at"))
        evidence = _validate_evidence(self.evidence, context="CapabilityRecord.evidence")
        object.__setattr__(self, "evidence", evidence)
        mode = str(self.cache_mode or "").strip().lower()
        if mode not in CACHE_MODES:
            raise ValueError(f"cache_mode must be one of {CACHE_MODES}: {self.cache_mode!r}")
        object.__setattr__(self, "cache_mode", mode)
        billing = str(self.cache_storage_billing or "").strip().lower()
        if billing not in ("per_mtok_hour", "included_in_write", "none", CACHE_MODE_UNKNOWN):
            raise ValueError("cache_storage_billing must be per_mtok_hour/included_in_write/none/unknown")
        object.__setattr__(self, "cache_storage_billing", billing)
        if self.min_prefix_tokens is not None:
            object.__setattr__(self, "min_prefix_tokens",
                               _to_nonneg_int(int(self.min_prefix_tokens), field_name="min_prefix_tokens"))
        ttls = tuple(sorted({_to_nonneg_int(int(t), field_name="ttl_seconds")
                             for t in (self.cache_write_ttls_seconds or ())}))
        object.__setattr__(self, "cache_write_ttls_seconds", ttls)
        for name in ("default_cache_ttl_seconds", "max_cache_ttl_seconds",
                     "max_cache_breakpoints", "max_retention_seconds"):
            val = getattr(self, name)
            if val is not None:
                object.__setattr__(self, name,
                                   _to_nonneg_int(int(val), field_name=name))
        if self.default_cache_ttl_seconds is not None and self.max_cache_ttl_seconds is not None:
            if self.default_cache_ttl_seconds > self.max_cache_ttl_seconds:
                raise ValueError("default_cache_ttl_seconds cannot exceed max_cache_ttl_seconds")
        tiers = tuple(sorted({str(t).strip().lower() for t in (self.latency_tolerant_tiers or ())}))
        object.__setattr__(self, "latency_tolerant_tiers", tiers)
        ctx_tiers = tuple(sorted({_to_nonneg_int(int(t), field_name="context_tier")
                                  for t in (self.context_tiers or ())}))
        object.__setattr__(self, "context_tiers", ctx_tiers)
        controls = tuple(str(c) for c in (self.reasoning_controls or ()))
        object.__setattr__(self, "reasoning_controls", controls)
        object.__setattr__(self, "continuation_billing_policy",
                           str(self.continuation_billing_policy or "unknown"))
        object.__setattr__(self, "retention_scope", str(self.retention_scope or "unknown"))
        object.__setattr__(self, "instance_boundary", str(self.instance_boundary or "unknown"))
        object.__setattr__(self, "notes", str(self.notes or ""))

    def supports_feature(self, feature: str) -> bool | None:
        name = str(feature or "").strip().lower()
        mapping = {
            "implicit_cache": self.supports_automatic_cache,
            "automatic_cache": self.supports_automatic_cache,
            "explicit_cache": self.supports_explicit_cache,
            "cache_refresh": self.supports_cache_refresh,
            "cache_breakpoints": self.supports_cache_breakpoints,
            "reasoning_control": self.supports_reasoning_control,
            "tool_cache": self.supports_tool_cache,
            "tool_definitions_cache": self.supports_tool_cache,
            "batch": self.supports_batch,
            "flex": self.supports_flex,
            "async": self.supports_async,
            "asynchronous": self.supports_async,
            "remote_storage": True if self.supports_explicit_cache else None,
            "compatible_endpoint_cache": (
                self.supports_automatic_cache or self.supports_explicit_cache
                if self.route.provider != "alibaba_qwen" or "compatible" not in self.route.endpoint
                else False
            ),
        }
        if name in mapping:
            return bool(mapping[name])
        return None

    def to_dict(self) -> dict[str, Any]:
        return _jsonable({
            "route": self.route,
            "effective_from": self.effective_from,
            "observed_at": self.observed_at,
            "evidence": self.evidence,
            "cache_mode": self.cache_mode,
            "min_prefix_tokens": self.min_prefix_tokens,
            "cache_write_ttls_seconds": self.cache_write_ttls_seconds,
            "default_cache_ttl_seconds": self.default_cache_ttl_seconds,
            "max_cache_ttl_seconds": self.max_cache_ttl_seconds,
            "cache_storage_billing": self.cache_storage_billing,
            "requires_explicit_remote_storage": self.requires_explicit_remote_storage,
            "supports_automatic_cache": self.supports_automatic_cache,
            "supports_explicit_cache": self.supports_explicit_cache,
            "supports_cache_refresh": self.supports_cache_refresh,
            "supports_cache_breakpoints": self.supports_cache_breakpoints,
            "max_cache_breakpoints": self.max_cache_breakpoints,
            "supports_reasoning_control": self.supports_reasoning_control,
            "reasoning_controls": self.reasoning_controls,
            "continuation_billing_policy": self.continuation_billing_policy,
            "supports_tool_cache": self.supports_tool_cache,
            "supports_batch": self.supports_batch,
            "supports_flex": self.supports_flex,
            "supports_async": self.supports_async,
            "latency_tolerant_tiers": self.latency_tolerant_tiers,
            "context_tiers": self.context_tiers,
            "retention_scope": self.retention_scope,
            "max_retention_seconds": self.max_retention_seconds,
            "instance_boundary": self.instance_boundary,
            "shared_across_instances": self.shared_across_instances,
            "notes": self.notes,
        })


class PolicyCatalog:
    """Dated price/capability catalog with strict exact-route lookup."""

    def __init__(self, prices: Iterable[PriceRecord] = (),
                 capabilities: Iterable[CapabilityRecord] = ()) -> None:
        self._prices: list[PriceRecord] = []
        self._capabilities: list[CapabilityRecord] = []
        for record in prices:
            self.register_price(record)
        for record in capabilities:
            self.register_capability(record)

    def register_price(self, record: PriceRecord) -> None:
        if not isinstance(record, PriceRecord):
            raise TypeError("register_price expects PriceRecord")
        self._prices.append(record)

    def register_capability(self, record: CapabilityRecord) -> None:
        if not isinstance(record, CapabilityRecord):
            raise TypeError("register_capability expects CapabilityRecord")
        self._capabilities.append(record)

    @property
    def prices(self) -> tuple[PriceRecord, ...]:
        return tuple(self._prices)

    @property
    def capabilities(self) -> tuple[CapabilityRecord, ...]:
        return tuple(self._capabilities)

    def lookup_price(self, route: Route, *, as_of: str | None = None) -> PriceRecord | None:
        if not isinstance(route, Route):
            raise TypeError("lookup_price expects a Route")
        cutoff = _resolve_as_of(as_of)
        best: PriceRecord | None = None
        best_key: tuple[str, str, int] | None = None
        for idx, rec in enumerate(self._prices):
            if rec.route != route:
                continue
            if rec.effective_from > cutoff or rec.observed_at > cutoff:
                continue
            key = (rec.effective_from, rec.observed_at, idx)
            if best_key is None or key > best_key:
                best, best_key = rec, key
        return best

    def lookup_capability(self, route: Route, *, as_of: str | None = None) -> CapabilityRecord | None:
        if not isinstance(route, Route):
            raise TypeError("lookup_capability expects a Route")
        cutoff = _resolve_as_of(as_of)
        best: CapabilityRecord | None = None
        best_key: tuple[str, str, int] | None = None
        for idx, rec in enumerate(self._capabilities):
            if rec.route != route:
                continue
            if rec.effective_from > cutoff or rec.observed_at > cutoff:
                continue
            key = (rec.effective_from, rec.observed_at, idx)
            if best_key is None or key > best_key:
                best, best_key = rec, key
        return best

    def price_status(self, route: Route, *, as_of: str | None = None) -> str:
        record = self.lookup_price(route, as_of=as_of)
        return record.price_status if record is not None else PRICE_STATUS_UNKNOWN

    def route_coverage(self) -> list[dict[str, Any]]:
        routes = sorted({r.route for r in self._prices} | {r.route for r in self._capabilities},
                        key=lambda r: r.key)
        return [r.to_dict() for r in routes]


# ---------------------------------------------------------------------------
# Dated documented catalog (offline baseline, never live-verified)
# ---------------------------------------------------------------------------

_DOCUMENTED_DATE = "2026-12-19"
_DOCUMENTED_SOURCE = (
    "offline documented baseline for WP-9617 qualification; verify provider "
    "documentation and live response fields before enabling any optimization")


def _record_is_effective(record: PriceRecord | CapabilityRecord, cutoff: str) -> bool:
    return record.effective_from <= cutoff and record.observed_at <= cutoff


def aggregator_billing_route(requested_route: Route, upstream_route: Route) -> Route:
    """Build the aggregator-scoped billing route for an actual upstream route.

    Keeps aggregator identity (``requested_route.provider`` and
    ``requested_route.endpoint``) while encoding ``upstream_route.provider``
    and ``upstream_route.endpoint`` so distinct upstreams never collide and
    aggregator lookups never inherit direct-API prices or capabilities.
    """
    return Route(
        provider=requested_route.provider,
        endpoint=(f"{requested_route.endpoint}#upstream="
                  f"{quote(upstream_route.provider, safe='')}|"
                  f"{quote(upstream_route.endpoint, safe='')}"),
        model=upstream_route.model,
        version=upstream_route.version,
        region=upstream_route.region,
        service_tier=upstream_route.service_tier,
    )


def _r(provider: str, endpoint: str, model: str, version: str = "2026-12",
       region: str = "global", service_tier: str = "standard") -> Route:
    return Route(provider=provider, endpoint=endpoint, model=model,
                 version=version, region=region, service_tier=service_tier)


def _price(route: Route, *, input_per_mtok: Any, output_per_mtok: Any,
           cache_write_per_mtok: Any = None, cache_read_per_mtok: Any = None,
           cache_storage_per_mtok_hour: Any = None,
           reasoning_per_mtok: Any = None,
           ttl_rates: tuple[tuple[int, Any], ...] = (),
           context_tiers: tuple[Any, ...] = (),
           long_context_threshold_tokens: int | None = None,
           long_context_input_multiplier: Any = "1",
           long_context_output_multiplier: Any = "1",
           source: str = _DOCUMENTED_SOURCE) -> PriceRecord:
    return PriceRecord(
        route=route, effective_from=_DOCUMENTED_DATE, observed_at=_DOCUMENTED_DATE,
        input_per_mtok=input_per_mtok, output_per_mtok=output_per_mtok,
        cache_write_per_mtok=cache_write_per_mtok,
        cache_read_per_mtok=cache_read_per_mtok,
        cache_storage_per_mtok_hour=cache_storage_per_mtok_hour,
        reasoning_per_mtok=reasoning_per_mtok,
        cache_write_ttl_rates_per_mtok=tuple((int(t), str(v)) for t, v in ttl_rates),
        context_tiers=context_tiers,
        long_context_threshold_tokens=long_context_threshold_tokens,
        long_context_input_multiplier=long_context_input_multiplier,
        long_context_output_multiplier=long_context_output_multiplier,
        evidence=DOCUMENTED, source=source)


def _cap(route: Route, **kwargs: Any) -> CapabilityRecord:
    return CapabilityRecord(
        route=route, effective_from=_DOCUMENTED_DATE, observed_at=_DOCUMENTED_DATE,
        evidence=DOCUMENTED, **kwargs)


def tier1_routes() -> dict[str, dict[str, Route]]:
    """Canonical native/compatible routes for the five Tier 1 platforms."""
    return {
        "google_ai_studio": {
            "native": _r("google_ai_studio", "https://generativelanguage.googleapis.com/v1beta",
                         "gemini-3-flash", region="global"),
            "compatible": _r("google_ai_studio",
                             "https://generativelanguage.googleapis.com/v1beta/openai",
                             "gemini-3-flash", region="global"),
        },
        "deepseek": {
            "native": _r("deepseek", "https://api.deepseek.com",
                         "deepseek-v4-flash", region="global"),
            "compatible": _r("deepseek", "https://api.deepseek.com/v1",
                             "deepseek-v4-flash", region="global"),
        },
        "openai": {
            "native": _r("openai", "https://api.openai.com/v1",
                         "gpt-5.4", region="us"),
            "compatible": _r("openai", "https://api.openai.com/v1",
                             "gpt-5.4", region="us"),
        },
        "anthropic": {
            "native": _r("anthropic", "https://api.anthropic.com/v1",
                         "claude-opus-4-6", region="global"),
            "compatible": _r("anthropic", "https://api.anthropic.com/v1",
                             "claude-opus-4-6", region="global"),
        },
        "alibaba_qwen": {
            "native": _r("alibaba_qwen", "https://dashscope-intl.aliyuncs.com/api/v1",
                         "qwen3.8-flash", region="intl"),
            "compatible": _r("alibaba_qwen",
                             "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
                             "qwen3.8-flash", region="intl"),
        },
    }


def tier2_routes() -> dict[str, Route]:
    """Tier 2 aggregator/compatible routes (no direct-API assumptions)."""
    return {
        "openrouter": _r("openrouter", "https://openrouter.ai/api/v1",
                         "openrouter/auto", region="global"),
        "xai": _r("xai", "https://api.x.ai/v1", "grok-4", region="us"),
        "compatible": _r("compatible", "https://compatible.example.invalid/v1",
                         "compatible-model", region="global"),
    }


def documented_catalog() -> PolicyCatalog:
    """Build the dated offline documented catalog for Tier 1 and Tier 2.

    These are documented qualification baselines dated 2026-12-19, not
    live-verified observations and not guarantees of current provider prices.
    """
    cat = PolicyCatalog()
    routes = tier1_routes()

    # 1) Google AI Studio / Gemini Developer API --------------------------
    gm = routes["google_ai_studio"]["native"]
    gm_batch = gm.with_tier("batch")
    cat.register_price(_price(
        gm, input_per_mtok="0.30", output_per_mtok="2.50",
        cache_write_per_mtok="0.30", cache_read_per_mtok="0.075",
        cache_storage_per_mtok_hour="1.00", reasoning_per_mtok="2.50",
        context_tiers=(128000, 1000000),
        long_context_threshold_tokens=128000,
        long_context_input_multiplier="2.00",
        long_context_output_multiplier="1.50",
        source=_DOCUMENTED_SOURCE + " [google_ai_studio native]"))
    cat.register_price(_price(
        gm_batch, input_per_mtok="0.15", output_per_mtok="1.25",
        cache_write_per_mtok="0.15", cache_read_per_mtok="0.0375",
        cache_storage_per_mtok_hour="1.00", reasoning_per_mtok="1.25",
        context_tiers=(128000, 1000000),
        long_context_threshold_tokens=128000,
        long_context_input_multiplier="2.00",
        long_context_output_multiplier="1.50",
        source=_DOCUMENTED_SOURCE + " [google_ai_studio batch]"))
    gm_cap_kwargs = dict(
        cache_mode=CACHE_MODE_BOTH,
        supports_automatic_cache=True, supports_explicit_cache=True,
        supports_cache_refresh=True, supports_cache_breakpoints=False,
        max_cache_breakpoints=0,
        min_prefix_tokens=1024,
        cache_write_ttls_seconds=(300, 3600, 86400),
        default_cache_ttl_seconds=3600, max_cache_ttl_seconds=86400,
        cache_storage_billing="per_mtok_hour",
        requires_explicit_remote_storage=True,
        supports_reasoning_control=True,
        reasoning_controls=("thinking_budget", "include_thoughts"),
        continuation_billing_policy="explicit_cache_resource_not_continuation_discount",
        supports_tool_cache=True,
        supports_batch=True, supports_flex=False, supports_async=True,
        latency_tolerant_tiers=("batch",),
        context_tiers=(128000, 1000000),
        retention_scope="project", max_retention_seconds=86400,
        instance_boundary="same_route_project_instance",
        notes="implicit vs explicit context caching, storage duration, thinking, long-context thresholds, batch",
    )
    cat.register_capability(_cap(gm, **gm_cap_kwargs))
    cat.register_capability(_cap(gm_batch, **gm_cap_kwargs))

    # 2) DeepSeek Platform ------------------------------------------------
    ds = routes["deepseek"]["native"]
    cat.register_price(_price(
        ds, input_per_mtok="0.28", output_per_mtok="0.42",
        cache_write_per_mtok="0", cache_read_per_mtok="0.028",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="0.42",
        source=_DOCUMENTED_SOURCE + " [deepseek platform]"))
    ds_cap_kwargs = dict(
        cache_mode=CACHE_MODE_IMPLICIT,
        supports_automatic_cache=True, supports_explicit_cache=False,
        supports_cache_refresh=False, supports_cache_breakpoints=False,
        min_prefix_tokens=64,
        cache_storage_billing="none",
        requires_explicit_remote_storage=False,
        supports_reasoning_control=True,
        reasoning_controls=("reasoning_content", "thinking"),
        continuation_billing_policy="reasoning_and_tool_continuation_replay_required",
        supports_tool_cache=True,
        supports_batch=False, supports_flex=False, supports_async=False,
        latency_tolerant_tiers=(),
        context_tiers=(64000, 128000),
        retention_scope="account", max_retention_seconds=3600,
        instance_boundary="same_account_route_instance",
        notes="automatic prefix reuse, stable serialization, hit/miss billing, reasoning/tool continuation",
    )
    cat.register_capability(_cap(ds, **ds_cap_kwargs))

    # 3) OpenAI API -------------------------------------------------------
    oa = routes["openai"]["native"]
    oa_batch = oa.with_tier("batch")
    oa_flex = oa.with_tier("flex")
    cat.register_price(_price(
        oa, input_per_mtok="2.50", output_per_mtok="15.00",
        cache_write_per_mtok="2.50", cache_read_per_mtok="0.25",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="15.00",
        source=_DOCUMENTED_SOURCE + " [openai standard]"))
    cat.register_price(_price(
        oa_batch, input_per_mtok="1.25", output_per_mtok="7.50",
        cache_write_per_mtok="1.25", cache_read_per_mtok="0.125",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="7.50",
        source=_DOCUMENTED_SOURCE + " [openai batch]"))
    cat.register_price(_price(
        oa_flex, input_per_mtok="1.25", output_per_mtok="7.50",
        cache_write_per_mtok="1.25", cache_read_per_mtok="0.125",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="7.50",
        source=_DOCUMENTED_SOURCE + " [openai flex]"))
    oa_cap_kwargs = dict(
        cache_mode=CACHE_MODE_IMPLICIT,
        supports_automatic_cache=True, supports_explicit_cache=False,
        supports_cache_refresh=False, supports_cache_breakpoints=False,
        min_prefix_tokens=1024,
        cache_storage_billing="none",
        requires_explicit_remote_storage=False,
        supports_reasoning_control=True,
        reasoning_controls=("reasoning.effort", "verbosity"),
        continuation_billing_policy="responses_continuation_id_never_a_discount",
        supports_tool_cache=True,
        supports_batch=True, supports_flex=True, supports_async=True,
        latency_tolerant_tiers=("batch", "flex"),
        context_tiers=(128000, 272000, 400000),
        retention_scope="account", max_retention_seconds=3600,
        instance_boundary="same_account_org_instance",
        notes="prompt caching/retention, reasoning effort, verbosity, Responses continuation billing, Batch/Flex",
    )
    cat.register_capability(_cap(oa, **oa_cap_kwargs))
    cat.register_capability(_cap(oa_batch, **oa_cap_kwargs))
    cat.register_capability(_cap(oa_flex, **oa_cap_kwargs))

    # 4) Anthropic API ----------------------------------------------------
    an = routes["anthropic"]["native"]
    an_batch = an.with_tier("batch")
    cat.register_price(_price(
        an, input_per_mtok="15.00", output_per_mtok="75.00",
        cache_write_per_mtok="18.75", cache_read_per_mtok="1.50",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="75.00",
        ttl_rates=((300, "18.75"), (3600, "30.00")),
        context_tiers=(200000,),
        long_context_threshold_tokens=200000,
        long_context_input_multiplier="2.00",
        long_context_output_multiplier="1.50",
        source=_DOCUMENTED_SOURCE + " [anthropic standard]"))
    cat.register_price(_price(
        an_batch, input_per_mtok="7.50", output_per_mtok="37.50",
        cache_write_per_mtok="9.375", cache_read_per_mtok="0.75",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="37.50",
        ttl_rates=((300, "9.375"), (3600, "15.00")),
        context_tiers=(200000,),
        long_context_threshold_tokens=200000,
        long_context_input_multiplier="2.00",
        long_context_output_multiplier="1.50",
        source=_DOCUMENTED_SOURCE + " [anthropic batch]"))
    an_cap_kwargs = dict(
        cache_mode=CACHE_MODE_EXPLICIT,
        supports_automatic_cache=False, supports_explicit_cache=True,
        supports_cache_refresh=True, supports_cache_breakpoints=True,
        max_cache_breakpoints=4,
        min_prefix_tokens=1024,
        cache_write_ttls_seconds=(300, 3600),
        default_cache_ttl_seconds=300, max_cache_ttl_seconds=3600,
        cache_storage_billing="included_in_write",
        requires_explicit_remote_storage=True,
        supports_reasoning_control=True,
        reasoning_controls=("thinking.type", "thinking.budget_tokens"),
        continuation_billing_policy="explicit_cache_write_read_no_auto_reuse",
        supports_tool_cache=True,
        supports_batch=True, supports_flex=False, supports_async=True,
        latency_tolerant_tiers=("batch",),
        context_tiers=(200000,),
        retention_scope="account", max_retention_seconds=3600,
        instance_boundary="same_account_route_instance",
        notes="cache breakpoints, writes vs reads, 5m/1h lifetimes, thinking, tool definitions, batch",
    )
    cat.register_capability(_cap(an, **an_cap_kwargs))
    cat.register_capability(_cap(an_batch, **an_cap_kwargs))

    # 5) Alibaba Cloud / Qwen API ----------------------------------------
    qw_native = routes["alibaba_qwen"]["native"]
    qw_compat = routes["alibaba_qwen"]["compatible"]
    qw_batch = qw_native.with_tier("batch")
    cat.register_price(_price(
        qw_native, input_per_mtok="0.20", output_per_mtok="0.80",
        cache_write_per_mtok="0.20", cache_read_per_mtok="0.04",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="0.80",
        source=_DOCUMENTED_SOURCE + " [alibaba_qwen native]"))
    cat.register_price(_price(
        qw_batch, input_per_mtok="0.10", output_per_mtok="0.40",
        cache_write_per_mtok="0.10", cache_read_per_mtok="0.02",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="0.40",
        source=_DOCUMENTED_SOURCE + " [alibaba_qwen batch]"))
    # Compatible mode exists, but caching is not qualified there.
    cat.register_price(_price(
        qw_compat, input_per_mtok="0.20", output_per_mtok="0.80",
        cache_write_per_mtok=None, cache_read_per_mtok=None,
        cache_storage_per_mtok_hour=None, reasoning_per_mtok="0.80",
        source=_DOCUMENTED_SOURCE + " [alibaba_qwen compatible; cache pricing unknown]"))
    qw_cap_kwargs = dict(
        cache_mode=CACHE_MODE_IMPLICIT,
        supports_automatic_cache=True, supports_explicit_cache=False,
        supports_cache_refresh=False, supports_cache_breakpoints=False,
        min_prefix_tokens=1024,
        cache_storage_billing="none",
        requires_explicit_remote_storage=False,
        supports_reasoning_control=True,
        reasoning_controls=("enable_thinking", "thinking_budget"),
        continuation_billing_policy="native_context_cache_no_continuation_discount",
        supports_tool_cache=True,
        supports_batch=True, supports_flex=False, supports_async=True,
        latency_tolerant_tiers=("batch",),
        context_tiers=(32768, 131072, 1000000),
        retention_scope="account", max_retention_seconds=3600,
        instance_boundary="same_account_route_instance",
        notes="native vs compatible endpoints, context cache, thinking budgets, context tiers, batch",
    )
    cat.register_capability(_cap(qw_native, **qw_cap_kwargs))
    cat.register_capability(_cap(qw_batch, **qw_cap_kwargs))
    cat.register_capability(_cap(
        qw_compat, cache_mode=CACHE_MODE_UNKNOWN,
        supports_automatic_cache=False, supports_explicit_cache=False,
        supports_cache_refresh=False, supports_cache_breakpoints=False,
        min_prefix_tokens=None, cache_storage_billing=CACHE_MODE_UNKNOWN,
        requires_explicit_remote_storage=False,
        supports_reasoning_control=True,
        reasoning_controls=("enable_thinking", "thinking_budget"),
        continuation_billing_policy="compatible_surface_unverified",
        supports_tool_cache=False, supports_batch=False, supports_flex=False,
        supports_async=False, latency_tolerant_tiers=(),
        context_tiers=(32768, 131072, 1000000),
        retention_scope="unknown", max_retention_seconds=None,
        instance_boundary="same_account_route_instance",
        notes="compatible mode caching not qualified; do not inherit native assumptions"))

    # Tier 2 aggregators / compatible endpoints --------------------------
    t2 = tier2_routes()
    # OpenRouter: prices are tracked per actual upstream route (never inherit
    # a direct provider price); the aggregator route itself has unknown price.
    or_route = t2["openrouter"]
    cat.register_price(_price(
        or_route, input_per_mtok=None, output_per_mtok=None,
        source=_DOCUMENTED_SOURCE + " [openrouter route; upstream price required]"))
    or_cap = _cap(
        or_route, cache_mode=CACHE_MODE_UNKNOWN,
        supports_automatic_cache=False, supports_explicit_cache=False,
        supports_cache_refresh=False, supports_cache_breakpoints=False,
        min_prefix_tokens=None, cache_storage_billing=CACHE_MODE_UNKNOWN,
        requires_explicit_remote_storage=False,
        supports_reasoning_control=False,
        continuation_billing_policy="upstream_route_must_be_tracked",
        supports_tool_cache=False,
        supports_batch=False, supports_flex=False, supports_async=False,
        latency_tolerant_tiers=(),
        context_tiers=(),
        retention_scope="upstream", max_retention_seconds=None,
        instance_boundary="upstream_affinity",
        notes="aggregator: track actual upstream route, affinity, price, retention and fallback")
    cat.register_capability(or_cap)
    # Aggregator-priced route for the documented upstream example.  Billing
    # preserves aggregator identity while encoding the actual upstream
    # provider/endpoint so distinct upstreams never collide and aggregator
    # lookups never inherit direct-API prices or capabilities.
    or_upstream_billing_route = aggregator_billing_route(
        or_route,
        Route(
            provider="deepseek", endpoint="https://api.deepseek.com",
            model="deepseek/deepseek-v4-flash", version="2026-12",
            region="global", service_tier="standard"),
    )
    cat.register_price(_price(
        or_upstream_billing_route, input_per_mtok="0.32", output_per_mtok="0.48",
        cache_write_per_mtok="0", cache_read_per_mtok="0.032",
        cache_storage_per_mtok_hour="0", reasoning_per_mtok="0.48",
        source=_DOCUMENTED_SOURCE + " [openrouter routed upstream pricing; markup vs direct]"))
    cat.register_capability(_cap(
        or_upstream_billing_route, cache_mode=CACHE_MODE_IMPLICIT,
        supports_automatic_cache=True, supports_explicit_cache=False,
        supports_cache_refresh=False, supports_cache_breakpoints=False,
        min_prefix_tokens=64, cache_storage_billing="none",
        requires_explicit_remote_storage=False,
        supports_reasoning_control=False,
        continuation_billing_policy="aggregator_continuation_never_discount",
        supports_tool_cache=True,
        supports_batch=False, supports_flex=False, supports_async=False,
        latency_tolerant_tiers=(), context_tiers=(),
        retention_scope="upstream", max_retention_seconds=3600,
        instance_boundary="upstream_affinity",
        notes="aggregator upstream route pricing/affinity must match actual metadata"))

    xai_route = t2["xai"]
    cat.register_price(_price(
        xai_route, input_per_mtok="3.00", output_per_mtok="15.00",
        source=_DOCUMENTED_SOURCE + " [xai direct compatible route]"))
    cat.register_capability(_cap(
        xai_route, cache_mode=CACHE_MODE_UNKNOWN,
        supports_automatic_cache=False, supports_explicit_cache=False,
        supports_cache_refresh=False, supports_cache_breakpoints=False,
        min_prefix_tokens=None, cache_storage_billing=CACHE_MODE_UNKNOWN,
        requires_explicit_remote_storage=False,
        supports_reasoning_control=False,
        continuation_billing_policy="compatible_surface_unverified",
        supports_tool_cache=False, supports_batch=False, supports_flex=False,
        supports_async=False, latency_tolerant_tiers=(), context_tiers=(),
        retention_scope="unknown", max_retention_seconds=None,
        instance_boundary="same_route_instance",
        notes="Tier 2 compatible endpoint; detect features before enabling"))

    compat_route = t2["compatible"]
    cat.register_capability(_cap(
        compat_route, cache_mode=CACHE_MODE_UNKNOWN,
        supports_automatic_cache=False, supports_explicit_cache=False,
        supports_cache_refresh=False, supports_cache_breakpoints=False,
        min_prefix_tokens=None, cache_storage_billing=CACHE_MODE_UNKNOWN,
        supports_reasoning_control=False,
        continuation_billing_policy="unknown",
        supports_tool_cache=False, supports_batch=False, supports_flex=False,
        supports_async=False, latency_tolerant_tiers=(), context_tiers=(),
        retention_scope="unknown", max_retention_seconds=None,
        instance_boundary="same_route_instance",
        notes="generic compatible endpoint; missing price stays unknown"))
    return cat


# ---------------------------------------------------------------------------
# Token usage normalization (overlap-safe)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UsageNormalization:
    provider: str
    fresh_input_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    total_input_tokens: int | None
    total_billed_tokens: int | None
    reasoning_included_in_output: bool
    overlap_resolved: tuple[str, ...]
    missing_fields: tuple[str, ...]
    unknown_components: tuple[str, ...]
    complete: bool
    raw: Mapping[str, Any] = field(default_factory=dict)
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return _jsonable({
            "provider": self.provider,
            "fresh_input_tokens": self.fresh_input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_write_5m_tokens": self.cache_write_5m_tokens,
            "cache_write_1h_tokens": self.cache_write_1h_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_input_tokens": self.total_input_tokens,
            "total_billed_tokens": self.total_billed_tokens,
            "reasoning_included_in_output": self.reasoning_included_in_output,
            "overlap_resolved": self.overlap_resolved,
            "missing_fields": self.missing_fields,
            "unknown_components": self.unknown_components,
            "complete": self.complete,
        })


def _canonical_provider(provider: Any) -> str:
    raw = str(provider or "").strip().lower()
    return _PROVIDER_ALIASES.get(raw, raw or "unknown")


def _walk(mapping: Mapping[str, Any], dotted: str) -> tuple[Any, bool]:
    current: Any = mapping
    for part in dotted.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None, False
        current = current[part]
    return current, True


def _read_int(mapping: Mapping[str, Any], *paths: str) -> tuple[int | None, str]:
    for path in paths:
        value, found = _walk(mapping, path)
        if not found:
            continue
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
            return None, "invalid"
        try:
            if isinstance(value, float):
                if not value.is_integer():
                    return None, "invalid"
                number = int(value)
            elif isinstance(value, Decimal):
                if value != value.to_integral_value():
                    return None, "invalid"
                number = int(value)
            else:
                number = int(str(value).strip())
        except (TypeError, ValueError, InvalidOperation):
            return None, "invalid"
        if number < 0:
            return None, "invalid"
        return number, "ok"
    return None, "missing"


_ANTHROPIC_CACHE_CREATION_KEYS = (
    "ephemeral_5m_input_tokens",
    "ephemeral_1h_input_tokens",
)


def _parse_nested_cache_creation(usage: Mapping[str, Any]) -> tuple[int | None, int | None, str]:
    """Parse Anthropic nested cache_creation 5m/1h counts strictly.

    Returns ``(five_minute_tokens, one_hour_tokens, status)`` where status is
    ``missing`` when the field is absent, ``ok`` when valid, or ``invalid`` for
    any corrupted structure/value (non-mapping, empty mapping, unknown key,
    bool, non-int/float/NaN, negative).  Never raises for malformed input.
    """
    nested, found = _walk(usage, "cache_creation")
    if not found:
        return None, None, "missing"
    if not isinstance(nested, Mapping) or not nested:
        return None, None, "invalid"
    values: dict[str, int] = {}
    for key, value in nested.items():
        if key not in _ANTHROPIC_CACHE_CREATION_KEYS:
            return None, None, "invalid"
        if isinstance(value, bool) or not isinstance(value, int):
            return None, None, "invalid"
        if value < 0:
            return None, None, "invalid"
        values[str(key)] = int(value)
    if not values:
        return None, None, "invalid"
    return (values.get("ephemeral_5m_input_tokens", 0),
            values.get("ephemeral_1h_input_tokens", 0), "ok")


def normalize_usage(provider: str, usage: Mapping[str, Any] | None, *,
                    upstream_provider: str | None = None) -> UsageNormalization:
    """Normalize provider usage into disjoint token categories.

    Cached/creation/reasoning categories are resolved against their parent
    totals so overlapping fields are never charged twice:
    * OpenAI/Qwen/xAI-style: cached/write tokens are subsets of prompt tokens;
      reasoning is a subset of completion tokens.
    * DeepSeek: hit and miss are disjoint breakdowns of the prompt total.
    * Anthropic: fresh input, cache write and cache read are disjoint fields.
    * Gemini: cached content is a subset of prompt tokens; thinking tokens are
      added to candidate tokens exactly once as billed output.
    """
    raw: Mapping[str, Any] = usage if isinstance(usage, Mapping) else {}
    prov = _canonical_provider(upstream_provider if upstream_provider else provider)
    if prov == "openrouter" and upstream_provider:
        prov = _canonical_provider(upstream_provider)
    gemini_native_keys = (
        "promptTokenCount", "prompt_token_count",
        "candidatesTokenCount", "candidates_token_count",
        "thoughtsTokenCount", "thoughts_token_count",
        "cachedContentTokenCount", "cached_content_token_count",
        "totalTokenCount", "total_token_count",
    )
    native_gemini = prov == "google_ai_studio" and any(k in raw for k in gemini_native_keys)
    if prov == "google_ai_studio":
        nested_meta = raw.get("usageMetadata")
        if isinstance(nested_meta, Mapping):
            raw = nested_meta
            native_gemini = any(k in raw for k in gemini_native_keys)

    missing: list[str] = []
    unknown: list[str] = []
    overlap: list[str] = []
    fresh: int | None = None
    read: int | None = None
    write: int | None = None
    write_5m: int | None = None
    write_1h: int | None = None
    output: int | None = None
    reasoning: int | None = None
    total_input: int | None = None
    reasoning_in_output = True

    def _bad(path: str, status: str) -> None:
        if status == "invalid":
            missing.append(path + ":invalid")
        else:
            missing.append(path + ":missing")

    if prov == "anthropic":
        inp, st = _read_int(raw, "input_tokens", "prompt_tokens")
        if st != "ok":
            _bad("input_tokens", st)
        out, st_out = _read_int(raw, "output_tokens", "completion_tokens")
        if st_out != "ok":
            _bad("output_tokens", st_out)
        wr, st_w = _read_int(raw, "cache_creation_input_tokens", "cache_write_tokens")
        nested_5m, nested_1h, nested_status = _parse_nested_cache_creation(raw)
        if nested_status == "invalid":
            _bad("cache_creation", "invalid")
            unknown.append("corrupted_cache_creation")
            wr = None
        elif st_w == "invalid":
            _bad("cache_creation_input_tokens", st_w)
            wr = None
        elif nested_status == "ok":
            nested_total = (nested_5m or 0) + (nested_1h or 0)
            if st_w == "ok" and wr != nested_total:
                unknown.append("cache_creation_total_mismatch")
                wr = None
            else:
                wr = nested_total
                write_5m, write_1h = nested_5m or 0, nested_1h or 0
        elif st_w == "missing":
            wr = 0
        rd, st_r = _read_int(raw, "cache_read_input_tokens", "cache_read_tokens")
        if st_r == "invalid":
            _bad("cache_read_input_tokens", st_r)
            rd = None
        elif st_r == "missing":
            rd = 0
        rs, st_rs = _read_int(raw, "reasoning_tokens",
                              "output_tokens_details.reasoning_tokens")
        if st_rs == "invalid":
            _bad("reasoning_tokens", st_rs)
            rs = None
        elif st_rs == "missing":
            rs = 0
        fresh, read, write, output, reasoning = inp, rd, wr, out, rs
        if inp is not None and rd is not None and wr is not None:
            total_input = inp + rd + wr
        if rs is not None and out is not None and rs > out:
            unknown.append("reasoning_exceeds_output")
        overlap.append("input_cache_read_cache_write_disjoint")
        if write_5m is not None and write_1h is not None:
            overlap.append("anthropic_cache_write_5m_1h_split")
        if rs:
            overlap.append("reasoning_tokens_subset_of_output_tokens")

    elif prov == "deepseek":
        p, st_p = _read_int(raw, "prompt_tokens", "prompt_tokens_total", "input_tokens")
        hit, st_hit = _read_int(raw, "prompt_cache_hit_tokens", "prompt_tokens_details.cached_tokens")
        miss, st_miss = _read_int(raw, "prompt_cache_miss_tokens")
        out, st_out = _read_int(raw, "completion_tokens", "output_tokens")
        if st_p == "invalid":
            _bad("prompt_tokens", st_p)
            p = None
        if st_hit == "invalid":
            _bad("prompt_cache_hit_tokens", st_hit)
            hit = None
        if st_miss == "invalid":
            _bad("prompt_cache_miss_tokens", st_miss)
            miss = None
        if st_out != "ok":
            _bad("completion_tokens", st_out)
            out = None
        hit_present = st_hit == "ok"
        miss_present = st_miss == "ok"
        if p is not None and hit_present and miss_present:
            assert hit is not None and miss is not None
            if hit + miss == p:
                fresh, read, total_input = miss, hit, p
                overlap.append("cache_hit_miss_disjoint_with_prompt")
            else:
                # Never drop tokens or rewrite miss; mismatch is unknown.
                unknown.append("cache_hit_miss_prompt_mismatch")
                fresh, read, total_input = None, None, p
        elif p is not None and hit_present:
            assert hit is not None
            if hit <= p:
                fresh, read, total_input = p - hit, hit, p
                overlap.append("cache_hit_miss_disjoint_with_prompt")
            else:
                unknown.append("cached_tokens_exceed_prompt_tokens")
        elif p is not None and miss_present:
            assert miss is not None
            if miss <= p:
                fresh, read, total_input = miss, p - miss, p
                overlap.append("cache_hit_miss_disjoint_with_prompt")
            else:
                unknown.append("cache_miss_exceeds_prompt_tokens")
        elif p is not None:
            fresh, read, total_input = p, 0, p
        elif hit_present and miss_present:
            assert hit is not None and miss is not None
            fresh, read = miss, hit
            total_input = hit + miss
            overlap.append("cache_hit_miss_disjoint_with_prompt")
        write = 0
        output = out
        rs, st_rs = _read_int(raw, "completion_tokens_details.reasoning_tokens",
                              "output_tokens_details.reasoning_tokens",
                              "reasoning_tokens")
        if st_rs == "invalid":
            _bad("reasoning_tokens", st_rs)
            rs = None
        elif st_rs == "missing":
            rs = 0
        reasoning = rs
        if rs is not None and out is not None and rs > out:
            unknown.append("reasoning_exceeds_output")
        if rs:
            overlap.append("reasoning_tokens_subset_of_completion_tokens")

    elif native_gemini:
        p, st_p = _read_int(raw, "promptTokenCount", "prompt_token_count")
        cached, st_c = _read_int(raw, "cachedContentTokenCount", "cached_content_token_count")
        cand, st_cand = _read_int(raw, "candidatesTokenCount", "candidates_token_count",
                                  "candidates_tokens")
        thoughts, st_th = _read_int(raw, "thoughtsTokenCount", "thoughts_token_count")
        tool_prompt, st_tp = _read_int(raw, "toolUsePromptTokenCount", "tool_use_prompt_token_count")
        written, st_w = _read_int(raw, "cacheCreationTokenCount", "cache_write_tokens")
        if st_p != "ok":
            _bad("promptTokenCount", st_p)
            p = None
        if st_cand != "ok":
            _bad("candidatesTokenCount", st_cand)
            cand = None
        if st_c == "invalid":
            _bad("cachedContentTokenCount", st_c)
            cached = None
        elif st_c == "missing":
            cached = 0
        if st_th == "invalid":
            _bad("thoughtsTokenCount", st_th)
            thoughts = None
        elif st_th == "missing":
            thoughts = 0
        if st_w == "invalid":
            _bad("cacheCreationTokenCount", st_w)
            written = None
        elif st_w == "missing":
            written = 0
        if st_tp == "invalid":
            _bad("toolUsePromptTokenCount", st_tp)
        if p is not None and cached is not None and written is not None:
            if cached + written <= p:
                fresh = p - cached - written
                read = cached
                write = written
                total_input = p
            else:
                unknown.append("cached_tokens_exceed_prompt_tokens")
        # Only native Gemini thoughtsTokenCount is additional billed output on
        # top of candidatesTokenCount; OpenAI-compat goes through the else path.
        output = (cand + (thoughts or 0)) if (cand is not None and thoughts is not None) else None
        reasoning = thoughts if thoughts is not None else 0
        reasoning_in_output = True
        if cand is not None and thoughts:
            overlap.append("thoughts_tokens_added_to_candidates_once")
        if p is not None and cached is not None:
            overlap.append("cached_content_subset_of_prompt_tokens")
        if tool_prompt:
            overlap.append("tool_use_prompt_tokens_informational_not_double_charged")

    else:
        # OpenAI, Qwen, xAI, Gemini OpenAI-compatible and compatible aggregators.
        p, st_p = _read_int(raw, "prompt_tokens", "input_tokens")
        out, st_out = _read_int(raw, "completion_tokens", "output_tokens")
        cached, st_c = _read_int(raw, "prompt_tokens_details.cached_tokens",
                                 "input_tokens_details.cached_tokens",
                                 "prompt_cache_hit_tokens", "cached_tokens")
        written, st_w = _read_int(raw, "prompt_tokens_details.cache_write_tokens",
                                  "cache_creation_input_tokens", "cache_write_tokens")
        rs, st_rs = _read_int(raw, "completion_tokens_details.reasoning_tokens",
                              "output_tokens_details.reasoning_tokens",
                              "reasoning_tokens")
        if st_p != "ok":
            _bad("prompt_tokens", st_p)
        if st_out != "ok":
            _bad("completion_tokens", st_out)
        if st_c == "invalid":
            _bad("cached_tokens", st_c)
        elif st_c == "missing":
            cached = 0
        if st_w == "invalid":
            _bad("cache_write_tokens", st_w)
        elif st_w == "missing":
            written = 0
        if st_rs == "invalid":
            _bad("reasoning_tokens", st_rs)
        elif st_rs == "missing":
            rs = 0
        if p is not None and cached is not None and written is not None:
            if cached + written <= p:
                fresh = p - cached - written
                read = cached
                write = written
                total_input = p
            else:
                unknown.append("cached_tokens_exceed_prompt_tokens")
        output = out
        reasoning = rs
        if cached:
            overlap.append("cached_tokens_subset_of_prompt_tokens")
        if written:
            overlap.append("cache_write_tokens_subset_of_prompt_tokens")
        if rs:
            overlap.append("reasoning_tokens_subset_of_completion_tokens")
        if rs is not None and out is not None and rs > out:
            unknown.append("reasoning_exceeds_output")

    # Required categories must be present; optional categories default to 0.
    if fresh is None:
        missing.append("fresh_input_tokens")
    if read is None:
        missing.append("cache_read_tokens")
    if write is None:
        missing.append("cache_write_tokens")
    if output is None:
        missing.append("output_tokens")
    if reasoning is None:
        reasoning = 0
    if total_input is None and fresh is not None and read is not None and write is not None:
        total_input = fresh + read + write
    complete = (
        not missing
        and not unknown
        and fresh is not None
        and read is not None
        and write is not None
        and output is not None
    )
    if not complete:
        unknown_components = tuple(sorted(set(unknown + [m for m in missing])))
    else:
        unknown_components = ()
    total_billed = (
        fresh + read + write + output
        if complete and fresh is not None and read is not None
        and write is not None and output is not None
        else None
    )
    # Strip duplicate/missing internal labels while keeping deterministic order.
    missing_unique = tuple(sorted(set(missing)))
    return UsageNormalization(
        provider=prov,
        fresh_input_tokens=fresh if complete else (fresh if fresh is not None else None),
        cache_read_tokens=read,
        cache_write_tokens=write,
        output_tokens=output,
        reasoning_tokens=reasoning,
        total_input_tokens=total_input,
        total_billed_tokens=total_billed,
        reasoning_included_in_output=reasoning_in_output,
        overlap_resolved=tuple(dict.fromkeys(overlap)),
        missing_fields=missing_unique,
        unknown_components=unknown_components,
        complete=complete,
        raw=raw,
        cache_write_5m_tokens=write_5m,
        cache_write_1h_tokens=write_1h,
    )


# ---------------------------------------------------------------------------
# Service tier eligibility
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TierDecision:
    requested_tier: str
    delivered_tier: str
    eligible: bool
    latency_tolerant: bool
    discount_applies: bool
    reason_code: str
    reasons: tuple[str, ...]
    evidence: str = DOCUMENTED

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(self.__dict__)


def _normalize_tier(tier: Any, default: str = "standard") -> str:
    text = str(tier).strip().lower() if tier is not None else ""
    if not text:
        return default
    aliases = {"default": "standard", "sync": "standard",
               "asynchronous": "async", "batch_api": "batch"}
    return aliases.get(text, text)


def decide_service_tier(capability: CapabilityRecord | None,
                        requested_tier: str = "standard", *,
                        latency_tolerant: bool = False,
                        strict: bool = False) -> TierDecision:
    """Record requested vs delivered tier; only eligible latency-tolerant work
    may use asynchronous batch/flex/discounted tiers."""
    req = _normalize_tier(requested_tier)
    lt = bool(latency_tolerant)

    def _result(delivered: str, eligible: bool, discount: bool,
                code: str, reason: str, evidence: str = DOCUMENTED) -> TierDecision:
        if strict and not eligible:
            raise IneligibleTierRefusal(reason, reason_code=code)
        return TierDecision(
            requested_tier=req, delivered_tier=delivered, eligible=eligible,
            latency_tolerant=lt, discount_applies=discount,
            reason_code=code, reasons=(reason,), evidence=evidence)

    if req not in KNOWN_TIERS:
        return _result("standard", False, False, "unknown_service_tier",
                       f"unknown service tier {req!r}; standard is the only safe fallback",
                       evidence=UNSUPPORTED)
    if req == "standard":
        return TierDecision(
            requested_tier="standard", delivered_tier="standard", eligible=True,
            latency_tolerant=lt, discount_applies=False,
            reason_code="standard", reasons=("standard synchronous tier",),
            evidence=DOCUMENTED)
    if req == "priority":
        return _result("standard", False, False, "priority_tier_unqualified",
                       "priority tier is not documented/qualified for this route",
                       evidence=UNSUPPORTED)
    if not lt:
        return _result("standard", False, False, "not_latency_tolerant",
                       f"{req} tier requires latency-tolerant work; interactive request stays standard")
    if capability is None:
        return _result("standard", False, False, "capability_unknown",
                       "service tier capability record is missing", evidence=UNSUPPORTED)
    supported_field = {
        "batch": capability.supports_batch,
        "flex": capability.supports_flex,
        "async": capability.supports_async,
    }[req]
    listed = (not capability.latency_tolerant_tiers
              or req in capability.latency_tolerant_tiers)
    if not supported_field or not listed:
        return _result("standard", False, False, "tier_unsupported",
                       f"{req} tier is not supported/documented for {capability.route.model}",
                       evidence=UNSUPPORTED)
    return TierDecision(
        requested_tier=req, delivered_tier=req, eligible=True,
        latency_tolerant=lt, discount_applies=True,
        reason_code="tier_eligible",
        reasons=(f"{req} tier eligible for latency-tolerant work",),
        evidence=DOCUMENTED)


# ---------------------------------------------------------------------------
# WP-9306 batch-tier availability (frozen accounting boundary)
# ---------------------------------------------------------------------------
#
# The inspected runtime has NO established real asynchronous batch
# submission path. Synchronous requests may therefore never claim batch
# savings; batch is permitted only for explicitly independent,
# latency-tolerant jobs through a qualified asynchronous provider adapter
# with submission/job/result identity, cancellation, restart and settlement.
# Until such an adapter exists and is qualified, every batch claim returns
# ``batch_unavailable`` and the caller must use an authorized synchronous
# alternative or refuse. Simulated delivery is never real batch savings.

BATCH_UNAVAILABLE = "batch_unavailable"

# Set only by a qualified asynchronous batch adapter (submission/job/result
# identity, cancellation, restart, settlement). None = no qualified adapter.
QUALIFIED_ASYNC_BATCH_ADAPTER: Any = None


def batch_tier_status(*, capability: CapabilityRecord | None = None) -> str:
    """``batch_unavailable`` until a qualified async adapter is registered.

    A documented ``supports_batch`` capability flag is provider metadata,
    not an established synchronous submission path; it never unlocks batch
    claims here on its own.
    """
    if QUALIFIED_ASYNC_BATCH_ADAPTER is None:
        return BATCH_UNAVAILABLE
    if capability is not None and not capability.supports_batch:
        return "tier_unsupported"
    return "batch_qualified"


def economy_tier_recommendation(requested_tier: str, *,
                                capability: CapabilityRecord | None = None,
                                latency_tolerant: bool = False) -> str:
    """The tier an economy decision may actually recommend (WP-9306 §4).

    Batch never survives here without a qualified async adapter: the result
    is ``batch_unavailable`` and the authorized synchronous alternative
    (standard/flex where documented) applies instead.
    """
    req = _normalize_tier(requested_tier)
    if req in ("batch", "async", "asynchronous"):
        status = batch_tier_status(capability=capability)
        if status == BATCH_UNAVAILABLE:
            return BATCH_UNAVAILABLE
        return req
    decision = decide_service_tier(capability, req,
                                   latency_tolerant=latency_tolerant)
    return str(decision.delivered_tier or "standard")


# ---------------------------------------------------------------------------
# Settlement from receipts (usage + delivered tier)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SettlementResult:
    status: str  # settled | unknown
    route: Route
    requested_tier: str
    delivered_tier: str
    delivered_tier_confirmed: bool
    discount_applied: bool
    price_tier_used: str
    usage: UsageNormalization | None
    fresh_input_cost_exact_usd: Decimal | None
    cache_read_cost_exact_usd: Decimal | None
    cache_write_cost_exact_usd: Decimal | None
    output_cost_exact_usd: Decimal | None
    reasoning_cost_exact_usd: Decimal | None
    total_exact_usd: Decimal | None
    total_micro_usd: int | None
    reservation_equivalent_micro_usd: int | None
    count_confidence: str
    price_evidence: str | None
    price_effective_from: str | None
    unknown_components: tuple[str, ...]
    reasons: tuple[str, ...]
    continuation_id: str | None = None
    continuation_billing_reduction_applied: bool = False
    context_tier: str = "standard"
    tier_threshold_tokens: int = 0
    tier_input_multiplier: Decimal = Decimal("1")
    tier_output_multiplier: Decimal = Decimal("1")

    def to_dict(self) -> dict[str, Any]:
        return _jsonable({**self.__dict__, "usage": self.usage.to_dict() if self.usage else None})


def _optional_tier(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    return _normalize_tier(text)


def _extract_receipt_tier(raw_usage: Mapping[str, Any] | None) -> str | None:
    if not isinstance(raw_usage, Mapping):
        return None
    for key in ("service_tier", "delivered_tier", "tier", "serviceTier"):
        value, found = _walk(raw_usage, key)
        if found:
            tier = _optional_tier(value)
            if tier is not None:
                return tier
    return None


_TIER_COST_RANK = {
    "async": 0,
    "asynchronous": 0,
    "batch": 0,
    "flex": 0,
    "standard": 1,
    "priority": 2,
}


def _unknown_settlement(route: Route, requested_tier: str, delivered_tier: str,
                        delivered_confirmed: bool, price_tier: str,
                        usage: UsageNormalization | None,
                        unknown: Iterable[str], reasons: Iterable[str],
                        price: PriceRecord | None,
                        continuation_id: str | None) -> SettlementResult:
    return SettlementResult(
        status="unknown",
        route=route,
        requested_tier=requested_tier,
        delivered_tier=delivered_tier,
        delivered_tier_confirmed=delivered_confirmed,
        discount_applied=False,
        price_tier_used=price_tier,
        usage=usage,
        fresh_input_cost_exact_usd=None,
        cache_read_cost_exact_usd=None,
        cache_write_cost_exact_usd=None,
        output_cost_exact_usd=None,
        reasoning_cost_exact_usd=None,
        total_exact_usd=None,
        total_micro_usd=None,
        reservation_equivalent_micro_usd=None,
        count_confidence=COUNT_UNKNOWN,
        price_evidence=price.evidence if price else None,
        price_effective_from=price.effective_from if price else None,
        unknown_components=tuple(sorted(set(unknown))),
        reasons=tuple(reasons),
        continuation_id=continuation_id,
        continuation_billing_reduction_applied=False,
    )


def settle_usage(
    route: Route,
    raw_usage: Mapping[str, Any] | None,
    *,
    catalog: PolicyCatalog | None = None,
    price: PriceRecord | None = None,
    as_of: str | None = None,
    requested_tier: str | None = None,
    delivered_tier: str | None = None,
    upstream_provider: str | None = None,
    continuation_id: str | None = None,
    strict: bool = False,
) -> SettlementResult:
    """Reconcile usage into exact costs without double counting.

    Missing prices or usage stay ``unknown``.  Discounted tiers are applied
    only when the receipt confirms the same delivered tier that was requested;
    higher-cost delivered tiers (e.g. priority) are billed at delivered-tier
    rates (or stay unknown when that price record is missing).  Long-context
    thresholds and multipliers from :class:`PriceRecord` are applied to input
    and output components.  Anthropic 5m/1h cache writes are billed at their
    respective rates.  Distinct ``reasoning_per_mtok`` prices reasoning tokens
    inside output once.  A continuation ID is recorded but never treated as a
    billing reduction.
    """
    cutoff = _resolve_as_of(as_of)
    req = _normalize_tier(requested_tier if requested_tier is not None else route.service_tier)
    param_tier = _optional_tier(delivered_tier)
    receipt_tier = param_tier if param_tier is not None else _extract_receipt_tier(raw_usage)
    confirmed = param_tier is not None or receipt_tier is not None
    if receipt_tier is None:
        delivered = "standard"
    else:
        delivered = receipt_tier
    reasons: list[str] = []
    if not confirmed:
        reasons.append("delivered_tier_unconfirmed_standard_billing")
    if confirmed and delivered != req:
        reasons.append(f"tier_mismatch_requested_{req}_delivered_{delivered}")

    # Conservative price-tier selection.
    if confirmed and delivered == req:
        price_tier = delivered
        discount_applied = delivered in DISCOUNTED_TIERS
    elif confirmed and delivered in KNOWN_TIERS and (
            _TIER_COST_RANK.get(delivered, 1) > _TIER_COST_RANK.get(req, 1)):
        # Higher-cost delivered tier is billed at delivered-tier rates.
        price_tier = delivered
        discount_applied = False
        reasons.append(f"higher_cost_delivered_tier_{delivered}_billed_at_delivered_rates")
    else:
        price_tier = "standard"
        discount_applied = False
        if confirmed and delivered != "standard":
            reasons.append("unrequested_or_mismatched_tier_change_charged_standard")

    price_record = price
    if price_record is None and catalog is not None:
        price_record = catalog.lookup_price(route.with_tier(price_tier), as_of=cutoff)
    if price_record is not None and price_record.route != route.with_tier(price_tier):
        # Exact-route pricing only: never accept a record for another route.
        reasons.append("price_record_route_mismatch")
        price_record = None
    if price_record is not None and not _record_is_effective(price_record, cutoff):
        reasons.append("price_not_effective_as_of")
        price_record = None

    usage = normalize_usage(route.provider, raw_usage or {}, upstream_provider=upstream_provider)
    unknown: list[str] = []
    if usage is None or not usage.complete:
        for item in (usage.unknown_components if usage else ("usage_unknown",)):
            unknown.append(item)
        reasons.append("incomplete_or_missing_usage")

    if price_record is None:
        unknown.append("price_unknown")
        reasons.append("missing_dated_price_record")
        if strict:
            raise UnknownPricingRefusal(
                f"no dated price record for {route.provider}/{route.model} "
                f"tier={price_tier} at {cutoff}", reason_code="unknown_price")
        return _unknown_settlement(route, req, delivered, confirmed, price_tier,
                                   usage, unknown, reasons, price_record, continuation_id)

    if price_record.input_per_mtok is None:
        unknown.append("input_price_unknown")
    if price_record.output_per_mtok is None:
        unknown.append("output_price_unknown")

    # Check rates required by actually reported categories (explicit 0 is valid).
    if usage is not None:
        if usage.cache_read_tokens and price_record.cache_read_per_mtok is None:
            unknown.append("cache_read_price_unknown")
        if usage.cache_write_tokens:
            has_breakdown = (usage.cache_write_5m_tokens is not None
                             or usage.cache_write_1h_tokens is not None)
            if has_breakdown:
                if usage.cache_write_5m_tokens and price_record.cache_write_rate_for(300) is None:
                    unknown.append("cache_write_5m_price_unknown")
                if usage.cache_write_1h_tokens and price_record.cache_write_rate_for(3600) is None:
                    unknown.append("cache_write_1h_price_unknown")
            elif price_record.cache_write_rate_for(None) is None:
                unknown.append("cache_write_price_unknown")
        if (usage.output_tokens or 0) > 0 and price_record.output_per_mtok is None:
            unknown.append("output_price_unknown")
        if ((usage.reasoning_tokens or 0) > 0
                and price_record.reasoning_per_mtok is not None
                and (usage.output_tokens or 0) < (usage.reasoning_tokens or 0)):
            unknown.append("reasoning_exceeds_output")

    if unknown or usage is None or not usage.complete:
        reasons.append("missing_price_or_usage_component")
        if strict:
            code = "unknown_price" if any("price" in u for u in unknown) else "unknown_usage"
            raise UnknownPricingRefusal(
                f"cannot settle unknown components {sorted(set(unknown))}",
                reason_code=code)
        return _unknown_settlement(route, req, delivered, confirmed, price_tier,
                                   usage, unknown, reasons, price_record, continuation_id)

    p_in_base = price_record.input_per_mtok
    p_out_base = price_record.output_per_mtok
    assert p_in_base is not None and p_out_base is not None
    fresh = usage.fresh_input_tokens or 0
    read = usage.cache_read_tokens or 0
    write = usage.cache_write_tokens or 0
    out = usage.output_tokens or 0
    reasoning = usage.reasoning_tokens or 0
    input_total = usage.total_input_tokens
    if input_total is None:
        input_total = fresh + read + write
    ctx = price_record.resolve_context_pricing(input_total)
    p_in = p_in_base * ctx.input_multiplier
    p_out = p_out_base * ctx.output_multiplier

    p_read = (price_record.cache_read_per_mtok * ctx.input_multiplier
              if price_record.cache_read_per_mtok is not None else Decimal("0"))
    has_breakdown = (usage.cache_write_5m_tokens is not None
                     or usage.cache_write_1h_tokens is not None)
    if write and has_breakdown:
        rate_5m = price_record.cache_write_rate_for(300)
        rate_1h = price_record.cache_write_rate_for(3600)
        w5 = usage.cache_write_5m_tokens or 0
        w1 = usage.cache_write_1h_tokens or 0
        write_cost = Decimal("0")
        if w5 and rate_5m is not None:
            write_cost += token_cost_exact_usd(w5, rate_5m * ctx.input_multiplier)
        if w1 and rate_1h is not None:
            write_cost += token_cost_exact_usd(w1, rate_1h * ctx.input_multiplier)
    elif write:
        rate_w = price_record.cache_write_rate_for(None)
        write_cost = (token_cost_exact_usd(write, rate_w * ctx.input_multiplier)
                      if rate_w is not None else Decimal("0"))
    else:
        write_cost = Decimal("0")

    fresh_cost = token_cost_exact_usd(fresh, p_in)
    read_cost = token_cost_exact_usd(read, p_read) if read else Decimal("0")

    if reasoning and price_record.reasoning_per_mtok is not None:
        p_reason = price_record.reasoning_per_mtok * ctx.output_multiplier
        reasoning_cost = token_cost_exact_usd(reasoning, p_reason)
        non_reasoning_cost = token_cost_exact_usd(max(0, out - reasoning), p_out)
        output_cost = non_reasoning_cost + reasoning_cost
    else:
        output_cost = token_cost_exact_usd(out, p_out)
        reasoning_cost = (token_cost_exact_usd(reasoning, p_out)
                          if reasoning else Decimal("0"))
    total = fresh_cost + read_cost + write_cost + output_cost
    total_micro = round_micro_usd(total, rounding="half_up")
    res_micro = ceil_micro_usd(total)
    return SettlementResult(
        status="settled",
        route=route,
        requested_tier=req,
        delivered_tier=delivered,
        delivered_tier_confirmed=confirmed,
        discount_applied=bool(discount_applied),
        price_tier_used=price_tier,
        usage=usage,
        fresh_input_cost_exact_usd=fresh_cost,
        cache_read_cost_exact_usd=read_cost,
        cache_write_cost_exact_usd=write_cost,
        output_cost_exact_usd=output_cost,
        reasoning_cost_exact_usd=reasoning_cost,
        total_exact_usd=total,
        total_micro_usd=total_micro,
        reservation_equivalent_micro_usd=res_micro,
        count_confidence=COUNT_EXACT,
        price_evidence=price_record.evidence,
        price_effective_from=price_record.effective_from,
        unknown_components=(),
        reasons=tuple(reasons),
        continuation_id=continuation_id,
        continuation_billing_reduction_applied=False,
        context_tier=ctx.tier,
        tier_threshold_tokens=ctx.threshold_tokens,
        tier_input_multiplier=ctx.input_multiplier,
        tier_output_multiplier=ctx.output_multiplier,
    )

# ---------------------------------------------------------------------------
# Storage authorization, retention/instance boundaries, cache economics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StorageAuthorization:
    """Explicit, exact-route, same-instance remote storage authorization."""

    authorized: bool
    route: Route
    instance_id: str
    allow_explicit_remote_storage: bool = True
    max_retention_seconds: int | None = None
    expires_at: str | None = None
    grant_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.route, Route):
            raise ValueError("StorageAuthorization.route must be a Route")
        instance = str(self.instance_id or "").strip()
        if not instance:
            raise ValueError("StorageAuthorization.instance_id must be non-empty")
        object.__setattr__(self, "instance_id", instance)
        if self.max_retention_seconds is not None:
            object.__setattr__(self, "max_retention_seconds",
                               _to_nonneg_int(int(self.max_retention_seconds),
                                              field_name="max_retention_seconds"))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at",
                               _validate_date(self.expires_at, "expires_at"))
        object.__setattr__(self, "authorized", bool(self.authorized))
        object.__setattr__(self, "allow_explicit_remote_storage",
                           bool(self.allow_explicit_remote_storage))
        object.__setattr__(self, "grant_id", str(self.grant_id or ""))

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(self.__dict__)


@dataclass(frozen=True)
class StorageAuthorizationDecision:
    allowed: bool
    reason_code: str
    reasons: tuple[str, ...]
    route: Route
    instance_id: str | None
    ttl_seconds: int | None
    max_retention_seconds: int | None
    evidence: str = DOCUMENTED

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(self.__dict__)


def authorize_storage(
    route: Route,
    capability: CapabilityRecord | None,
    *,
    ttl_seconds: int | None,
    authorization: StorageAuthorization | None,
    instance_id: str | None,
    max_retention_seconds: int | None = None,
    same_instance: bool = True,
    as_of: str | None = None,
) -> StorageAuthorizationDecision:
    """Validate explicit remote-storage authorization and retention/instance boundaries."""
    cutoff = _resolve_as_of(as_of)
    reasons: list[str] = []

    def _deny(code: str, reason: str) -> StorageAuthorizationDecision:
        reasons.append(reason)
        return StorageAuthorizationDecision(
            allowed=False, reason_code=code, reasons=tuple(reasons), route=route,
            instance_id=instance_id, ttl_seconds=ttl_seconds,
            max_retention_seconds=max_retention_seconds)

    if capability is not None and capability.route != route:
        return _deny("capability_route_mismatch",
                     "capability record does not match the exact route")
    if capability is not None and not _record_is_effective(capability, cutoff):
        return _deny("capability_not_effective_as_of",
                     f"capability record is not effective at {cutoff}")
    if authorization is None:
        return _deny("remote_storage_unauthorized",
                     "explicit remote cache storage requires an authorization")
    if not authorization.authorized or not authorization.allow_explicit_remote_storage:
        return _deny("remote_storage_unauthorized",
                     "storage authorization is not granted for explicit remote storage")
    if authorization.route != route:
        return _deny("storage_scope_mismatch",
                     "storage authorization does not match the exact route")
    if not same_instance:
        return _deny("instance_boundary_violation",
                     "cache reuse across instance boundaries is not permitted")
    if instance_id is None or str(instance_id).strip() != authorization.instance_id:
        return _deny("instance_boundary_violation",
                     "storage authorization instance does not match this instance")
    if authorization.expires_at is not None and cutoff > authorization.expires_at:
        return _deny("authorization_expired",
                     f"storage authorization expired at {authorization.expires_at}")
    if ttl_seconds is None:
        return _deny("retention_boundary_unknown",
                     "cache TTL/retention is unknown and cannot be bounded")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 0:
        return _deny("invalid_ttl",
                     f"cache TTL must be a non-negative integer: {ttl_seconds!r}")
    ttl = int(ttl_seconds)
    if authorization.max_retention_seconds is not None and ttl > authorization.max_retention_seconds:
        return _deny("retention_boundary_exceeded",
                     f"ttl {ttl}s exceeds authorized retention {authorization.max_retention_seconds}s")
    if max_retention_seconds is not None and ttl > int(max_retention_seconds):
        return _deny("retention_boundary_exceeded",
                     f"ttl {ttl}s exceeds policy retention boundary {max_retention_seconds}s")
    if capability is not None:
        if capability.max_retention_seconds is not None and ttl > capability.max_retention_seconds:
            return _deny("retention_boundary_exceeded",
                         f"ttl {ttl}s exceeds provider retention {capability.max_retention_seconds}s")
        if capability.max_cache_ttl_seconds is not None and ttl > capability.max_cache_ttl_seconds:
            return _deny("retention_boundary_exceeded",
                         f"ttl {ttl}s exceeds provider max cache ttl {capability.max_cache_ttl_seconds}s")
        if (capability.cache_write_ttls_seconds
                and ttl not in capability.cache_write_ttls_seconds):
            return _deny("ttl_not_offered",
                         f"ttl {ttl}s is not offered; allowed={list(capability.cache_write_ttls_seconds)}")
    return StorageAuthorizationDecision(
        allowed=True, reason_code="authorized",
        reasons=("exact route, same instance, unexpired authorization within retention boundary",),
        route=route, instance_id=instance_id, ttl_seconds=ttl,
        max_retention_seconds=max_retention_seconds)


@dataclass(frozen=True)
class StorageLiabilityLedger:
    """Tracks full-TTL storage liability for active remote caches."""

    entries: tuple[dict[str, Any], ...] = ()

    def reserve(self, entry_id: str, *, route: Route, prefix_tokens: int,
                storage_per_mtok_hour: Decimal | str | int,
                created_at: int | float, ttl_seconds: int) -> "StorageLiabilityLedger":
        key = str(entry_id or "").strip()
        if not key:
            raise ValueError("entry_id must be non-empty")
        if any(e["entry_id"] == key for e in self.entries):
            raise ValueError(f"duplicate storage liability entry: {key}")
        rate = _to_decimal(storage_per_mtok_hour, field_name="storage_per_mtok_hour")
        if rate is None:
            raise ValueError("storage rate is required")
        ttl = _to_nonneg_int(int(ttl_seconds), field_name="ttl_seconds")
        exact = storage_liability_exact_usd(prefix_tokens, rate, ttl)
        entry = {
            "entry_id": key,
            "route": route,
            "prefix_tokens": _to_nonneg_int(prefix_tokens, field_name="prefix_tokens"),
            "storage_per_mtok_hour": rate,
            "created_at": float(created_at),
            "expires_at": float(created_at) + float(ttl),
            "ttl_seconds": ttl,
            "exact_usd": exact,
            "micro_usd": ceil_micro_usd(exact),
        }
        return StorageLiabilityLedger(self.entries + (entry,))

    def expire(self, now: int | float) -> "StorageLiabilityLedger":
        t = float(now)
        return StorageLiabilityLedger(tuple(e for e in self.entries if e["expires_at"] > t))

    def active(self, now: int | float) -> tuple[dict[str, Any], ...]:
        t = float(now)
        return tuple(e for e in self.entries if e["expires_at"] > t)

    def outstanding_exact_usd(self, now: int | float) -> Decimal:
        total = Decimal("0")
        for entry in self.active(now):
            total += entry["exact_usd"]
        return total

    def outstanding_micro_usd(self, now: int | float) -> int:
        return sum(int(e["micro_usd"]) for e in self.active(now))

    def to_dict(self) -> dict[str, Any]:
        return _jsonable({"entries": list(self.entries)})


@dataclass(frozen=True)
class CacheEconomics:
    decision: str  # cache | no-cache | unsupported
    mode: str
    route: Route
    prefix_tokens: int
    min_prefix_tokens: int | None
    expected_calls: int
    ttl_seconds: int | None
    inter_call_seconds: int
    storage_hours: Decimal
    no_cache_exact_usd: Decimal | None
    cache_exact_usd: Decimal | None
    creation_exact_usd: Decimal
    refresh_exact_usd: Decimal
    read_exact_usd: Decimal
    miss_exact_usd: Decimal
    storage_exact_usd: Decimal
    suffix_exact_usd: Decimal
    output_exact_usd: Decimal
    savings_exact_usd: Decimal | None
    no_cache_micro_usd: int | None
    cache_micro_usd: int | None
    savings_micro_usd: int | None
    hit_count: int
    miss_count: int
    expiry_count: int
    refresh_count: int
    reasons: tuple[str, ...]
    refusal_reason: str | None
    storage_authorization_required: bool
    storage_authorized: bool | None
    evidence: str = DOCUMENTED
    context_tier: str = "standard"
    tier_threshold_tokens: int = 0
    tier_input_multiplier: Decimal = Decimal("1")
    tier_output_multiplier: Decimal = Decimal("1")

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(self.__dict__)


def _default_mode(capability: CapabilityRecord) -> str:
    if capability.supports_explicit_cache or capability.cache_mode in (CACHE_MODE_EXPLICIT, CACHE_MODE_BOTH):
        return "explicit"
    if capability.supports_automatic_cache or capability.cache_mode == CACHE_MODE_IMPLICIT:
        return "implicit"
    if capability.cache_mode == CACHE_MODE_NONE:
        return "none"
    return "unknown"


def evaluate_cache_economics(
    route: Route,
    capability: CapabilityRecord | None,
    price: PriceRecord | None,
    *,
    as_of: str | None = None,
    prefix_tokens: int,
    expected_calls: int,
    inter_call_seconds: int = 0,
    suffix_tokens_per_call: int = 0,
    output_tokens_per_call: int = 0,
    mode: str | None = None,
    ttl_seconds: int | None = None,
    refresh_interval_seconds: int | None = None,
    storage_authorization: StorageAuthorization | None = None,
    instance_id: str | None = None,
    max_retention_seconds: int | None = None,
    same_instance: bool = True,
    strict: bool = False,
) -> CacheEconomics:
    """Compare expected cache cost against no-cache and select no-cache when cheaper.

    Includes minimum-prefix eligibility, creation/write cost, read cost, miss
    cost on expiry, optional refresh writes and full-TTL storage cost.
    Explicit caching requires :class:`StorageAuthorization` and honors
    retention/instance boundaries.  Strict callers fail closed on refusals and
    unknown prices.
    """
    cutoff = _resolve_as_of(as_of)
    prefix = _to_nonneg_int(prefix_tokens, field_name="prefix_tokens")
    calls = _to_nonneg_int(expected_calls, field_name="expected_calls")
    if calls < 1:
        raise ValueError("expected_calls must be >= 1")
    gap = _to_nonneg_int(inter_call_seconds, field_name="inter_call_seconds")
    suffix = _to_nonneg_int(suffix_tokens_per_call, field_name="suffix_tokens_per_call")
    output_tokens = _to_nonneg_int(output_tokens_per_call, field_name="output_tokens_per_call")
    requested_mode = str(mode).strip().lower() if mode is not None else None
    if requested_mode in ("no-cache", "none"):
        requested_mode = "none"
    if requested_mode == "auto":
        requested_mode = None

    zero = Decimal("0")

    def _make(decision: str, mode_used: str, ttl: int | None,
              no_cache: Decimal | None, cache_total: Decimal | None,
              creation: Decimal = zero, refresh: Decimal = zero,
              read: Decimal = zero, miss: Decimal = zero,
              storage: Decimal = zero, suffix_c: Decimal = zero,
              output_c: Decimal = zero, savings: Decimal | None = None,
              hits: int = 0, misses: int = 0, expiries: int = 0,
              refreshes: int = 0, reasons: Iterable[str] = (),
              refusal: str | None = None, storage_hours: Decimal = zero,
              auth_required: bool = False, auth_ok: bool | None = None,
              evidence: str = DOCUMENTED,
              ctx_pricing: ContextPricing | None = None) -> CacheEconomics:
        context = ctx_pricing or ContextPricing()
        return CacheEconomics(
            decision=decision, mode=mode_used, route=route,
            prefix_tokens=prefix,
            min_prefix_tokens=capability.min_prefix_tokens if capability else None,
            expected_calls=calls, ttl_seconds=ttl,
            inter_call_seconds=gap, storage_hours=storage_hours,
            no_cache_exact_usd=no_cache, cache_exact_usd=cache_total,
            creation_exact_usd=creation, refresh_exact_usd=refresh,
            read_exact_usd=read, miss_exact_usd=miss,
            storage_exact_usd=storage, suffix_exact_usd=suffix_c,
            output_exact_usd=output_c, savings_exact_usd=savings,
            no_cache_micro_usd=round_micro_usd(no_cache) if no_cache is not None else None,
            cache_micro_usd=round_micro_usd(cache_total) if cache_total is not None else None,
            savings_micro_usd=round_micro_usd(savings) if savings is not None else None,
            hit_count=hits, miss_count=misses, expiry_count=expiries,
            refresh_count=refreshes, reasons=tuple(reasons),
            refusal_reason=refusal,
            storage_authorization_required=auth_required,
            storage_authorized=auth_ok, evidence=evidence,
            context_tier=context.tier,
            tier_threshold_tokens=context.threshold_tokens,
            tier_input_multiplier=context.input_multiplier,
            tier_output_multiplier=context.output_multiplier)

    def _refuse(decision: str, reason: str, mode_used: str, ttl: int | None,
                reasons: Iterable[str], *, strict_raise: bool = True,
                auth_required: bool = False, auth_ok: bool | None = None,
                evidence: str = DOCUMENTED) -> CacheEconomics:
        if strict and strict_raise:
            if reason.startswith(
                    ("remote_storage", "storage_scope", "instance_boundary",
                     "authorization_expired")):
                reason_cls = UnauthorizedStorageRefusal
            elif reason in ("unknown_price", "price_not_effective_as_of"):
                reason_cls = UnknownPricingRefusal
            else:
                reason_cls = CachePolicyRefusal
            raise reason_cls(reason, reason_code=reason)
        return _make(decision=decision, mode_used=mode_used, ttl=ttl,
                     no_cache=None, cache_total=None,
                     reasons=reasons, refusal=reason,
                     auth_required=auth_required, auth_ok=auth_ok,
                     evidence=evidence)

    # Mode resolution and capability checks.
    if capability is None:
        return _refuse("no-cache", "capability_unknown", requested_mode or "unknown",
                       None, ("no dated capability record; caching cannot be claimed",
                              "capability_unknown"),
                       evidence=UNSUPPORTED)
    if capability.route != route:
        return _refuse("no-cache", "capability_route_mismatch",
                       requested_mode or "unknown", ttl_seconds,
                       ("capability record does not match the exact route",),
                       evidence=UNSUPPORTED)
    if not _record_is_effective(capability, cutoff):
        return _refuse("no-cache", "capability_not_effective_as_of",
                       requested_mode or "unknown", ttl_seconds,
                       (f"capability record is not effective at {cutoff}",),
                       evidence=UNSUPPORTED)
    active_mode = requested_mode or _default_mode(capability)
    if active_mode == "unknown":
        return _refuse("no-cache", "capability_unknown", active_mode, None,
                       ("cache capability is unknown for this exact route",),
                       evidence=UNSUPPORTED)
    if active_mode != "none":
        if capability.cache_mode == CACHE_MODE_UNKNOWN:
            return _refuse("no-cache", "capability_unknown", active_mode, None,
                           ("cache capability is documented as unknown",),
                           evidence=UNSUPPORTED)
        if active_mode == "explicit" and not (
                capability.supports_explicit_cache
                or capability.cache_mode in (CACHE_MODE_EXPLICIT, CACHE_MODE_BOTH)):
            return _refuse("unsupported", "explicit_cache_unsupported", active_mode,
                           None, ("explicit caching is not supported on this route",),
                           evidence=UNSUPPORTED)
        if active_mode == "implicit" and not (
                capability.supports_automatic_cache
                or capability.cache_mode in (CACHE_MODE_IMPLICIT, CACHE_MODE_BOTH)):
            return _refuse("unsupported", "implicit_cache_unsupported", active_mode,
                           None, ("automatic/implicit caching is not supported on this route",),
                           evidence=UNSUPPORTED)
        if capability.cache_mode == CACHE_MODE_NONE:
            return _refuse("unsupported", "cache_unsupported", active_mode, None,
                           ("route documents no caching",), evidence=UNSUPPORTED)

    # Price lookup (exact route and tier).
    price_record = price
    if price_record is None:
        return _refuse("no-cache", "unknown_price", active_mode, ttl_seconds,
                       ("dated price record is missing; cost remains unknown",),
                       evidence=UNSUPPORTED)
    if price_record.route != route:
        return _refuse("no-cache", "price_route_mismatch", active_mode, ttl_seconds,
                       ("price record does not match exact route",),
                       evidence=UNSUPPORTED)
    if not _record_is_effective(price_record, cutoff):
        return _refuse("no-cache", "price_not_effective_as_of", active_mode, ttl_seconds,
                       (f"price record is not effective at {cutoff}",),
                       evidence=UNSUPPORTED)
    if price_record.input_per_mtok is None or price_record.output_per_mtok is None:
        return _refuse("no-cache", "unknown_price", active_mode, ttl_seconds,
                       ("input/output price is missing; cost remains unknown",))

    # TTL resolution and capability validation.
    ttl: int | None = ttl_seconds
    if active_mode == "explicit":
        if ttl is None:
            ttl = capability.default_cache_ttl_seconds or capability.max_cache_ttl_seconds
        if ttl is None:
            return _refuse("no-cache", "ttl_unknown", active_mode, None,
                           ("explicit cache TTL is unknown",))
        ttl = _to_nonneg_int(int(ttl), field_name="ttl_seconds")
        if capability.cache_write_ttls_seconds and ttl not in capability.cache_write_ttls_seconds:
            return _refuse("unsupported", "ttl_not_offered", active_mode, ttl,
                           (f"ttl {ttl}s not in {list(capability.cache_write_ttls_seconds)}",),
                           evidence=UNSUPPORTED)
        if capability.max_cache_ttl_seconds is not None and ttl > capability.max_cache_ttl_seconds:
            return _refuse("unsupported", "ttl_exceeds_max", active_mode, ttl,
                           (f"ttl {ttl}s exceeds max {capability.max_cache_ttl_seconds}s",),
                           evidence=UNSUPPORTED)
        if refresh_interval_seconds is not None:
            _to_nonneg_int(int(refresh_interval_seconds), field_name="refresh_interval_seconds")
            if not capability.supports_cache_refresh:
                return _refuse("unsupported", "cache_refresh_unsupported", active_mode, ttl,
                               ("cache refresh is not supported on this route",),
                               evidence=UNSUPPORTED)
    elif active_mode == "implicit":
        if ttl is None:
            ttl = capability.max_retention_seconds or capability.max_cache_ttl_seconds
        if ttl is None:
            return _refuse("no-cache", "retention_unknown", active_mode, None,
                           ("implicit cache retention is unknown",))
        ttl = _to_nonneg_int(int(ttl), field_name="ttl_seconds")
        if refresh_interval_seconds is not None:
            return _refuse("unsupported", "cache_refresh_unsupported", active_mode, ttl,
                           ("implicit caching does not accept explicit refresh controls",),
                           evidence=UNSUPPORTED)
    # Retention/instance policy boundaries apply to every cache mode.
    if max_retention_seconds is not None and ttl is not None:
        if int(ttl) > int(max_retention_seconds):
            return _refuse("no-cache", "retention_boundary_exceeded", active_mode, ttl,
                           (f"ttl {ttl}s exceeds policy retention boundary {max_retention_seconds}s",),
                           auth_required=(active_mode == "explicit"),
                           auth_ok=None if active_mode == "explicit" else None)
    if ttl is not None:
        if (capability.max_retention_seconds is not None
                and int(ttl) > capability.max_retention_seconds):
            return _refuse("no-cache", "retention_boundary_exceeded", active_mode, ttl,
                           (f"ttl {ttl}s exceeds provider retention {capability.max_retention_seconds}s",),
                           auth_required=(active_mode == "explicit"),
                           auth_ok=None if active_mode == "explicit" else None)
        if (capability.max_cache_ttl_seconds is not None
                and int(ttl) > capability.max_cache_ttl_seconds):
            return _refuse("no-cache", "retention_boundary_exceeded", active_mode, ttl,
                           (f"ttl {ttl}s exceeds provider max cache ttl {capability.max_cache_ttl_seconds}s",),
                           auth_required=(active_mode == "explicit"),
                           auth_ok=None if active_mode == "explicit" else None)
    if not same_instance:
        return _refuse("no-cache", "instance_boundary_violation", active_mode, ttl,
                       ("reuse across instance boundaries is not allowed",),
                       auth_required=(active_mode == "explicit"))

    # Minimum prefix gate.
    if active_mode != "none":
        if capability.min_prefix_tokens is None:
            return _refuse("no-cache", "min_prefix_unknown", active_mode, ttl,
                           ("minimum prefix size is unknown; cannot claim cache eligibility",))
        if prefix < capability.min_prefix_tokens:
            return _refuse("no-cache", "below_min_prefix", active_mode, ttl,
                           (f"prefix {prefix} < minimum {capability.min_prefix_tokens}",),
                           strict_raise=False)

    # Explicit remote storage authorization.
    auth_required = active_mode == "explicit"
    auth_ok: bool | None = None
    if auth_required:
        auth_dec = authorize_storage(
            route, capability, ttl_seconds=ttl,
            authorization=storage_authorization, instance_id=instance_id,
            max_retention_seconds=max_retention_seconds,
            same_instance=same_instance, as_of=cutoff)
        auth_ok = auth_dec.allowed
        if not auth_dec.allowed:
            return _refuse("no-cache", auth_dec.reason_code, active_mode, ttl,
                           auth_dec.reasons, auth_required=True, auth_ok=False)
    elif storage_authorization is not None:
        # An implicit cache still cannot reuse across a different instance.
        if (instance_id is not None and storage_authorization.instance_id
                and str(instance_id) != storage_authorization.instance_id):
            return _refuse("no-cache", "instance_boundary_violation", active_mode, ttl,
                           ("instance does not match authorization scope",))

    # Rate requirements and context-tier multipliers (threshold on input per call).
    base_in = price_record.input_per_mtok
    base_out = price_record.output_per_mtok
    assert base_in is not None and base_out is not None
    ctx_pricing = price_record.resolve_context_pricing(prefix + suffix)
    p_in = base_in * ctx_pricing.input_multiplier
    p_out = base_out * ctx_pricing.output_multiplier

    def _u(amount: Any) -> Decimal:
        return _to_decimal(amount, field_name="rate") or zero

    suffix_cost = token_cost_exact_usd(suffix, p_in) * calls if suffix else zero
    output_cost = token_cost_exact_usd(output_tokens, p_out) * calls if output_tokens else zero
    no_cache = (token_cost_exact_usd(prefix, p_in) * calls) + suffix_cost + output_cost

    if active_mode == "none":
        return _make(decision="no-cache", mode_used="none", ttl=None,
                     no_cache=no_cache, cache_total=None,
                     suffix_c=suffix_cost, output_c=output_cost,
                     reasons=("no caching requested",), ctx_pricing=ctx_pricing)

    # Storage rate/billing semantics.
    storage_billing = capability.cache_storage_billing
    storage_rate = price_record.cache_storage_per_mtok_hour
    if storage_billing == "per_mtok_hour":
        if storage_rate is None:
            return _refuse("no-cache", "unknown_cache_storage_price", active_mode, ttl,
                           ("storage price is missing for per-hour billed cache",),
                           auth_required=auth_required, auth_ok=auth_ok)
    elif storage_billing in ("none", "included_in_write"):
        if storage_rate is None:
            storage_rate = zero
    else:
        if storage_rate is None:
            return _refuse("no-cache", "unknown_cache_storage_price", active_mode, ttl,
                           ("storage billing mode/price is unknown",),
                           auth_required=auth_required, auth_ok=auth_ok)
    assert storage_rate is not None and ttl is not None

    times = [i * gap for i in range(calls)]
    creation = refresh_c = read_cost = miss_cost = zero
    hits = misses = expiries = refreshes = 0
    write_times: list[int] = []
    storage_seconds_total = 0

    if active_mode == "explicit":
        read_rate_base = price_record.cache_read_per_mtok
        write_rate_base = price_record.cache_write_rate_for(ttl)
        read_rate = (read_rate_base * ctx_pricing.input_multiplier
                     if read_rate_base is not None else None)
        write_rate = (write_rate_base * ctx_pricing.input_multiplier
                      if write_rate_base is not None else None)
        if read_rate is None:
            return _refuse("no-cache", "unknown_cache_read_price", active_mode, ttl,
                           ("cache read price is missing",),
                           auth_required=auth_required, auth_ok=auth_ok)
        if write_rate is None:
            return _refuse("no-cache", "unknown_cache_write_price", active_mode, ttl,
                           ("cache write price is missing for requested TTL",),
                           auth_required=auth_required, auth_ok=auth_ok)
        write_cost_one = token_cost_exact_usd(prefix, write_rate)
        read_cost_one = token_cost_exact_usd(prefix, read_rate)
        miss_cost_one = token_cost_exact_usd(prefix, p_in)
        last_write: int | None = None
        for idx, t in enumerate(times):
            if idx == 0:
                creation += write_cost_one
                write_times.append(t)
                last_write = t
                continue
            dt = t - (last_write if last_write is not None else 0)
            if (refresh_interval_seconds is not None
                    and refresh_interval_seconds > 0
                    and dt >= int(refresh_interval_seconds)
                    and dt < ttl):
                refresh_c += write_cost_one
                refreshes += 1
                write_times.append(t)
                last_write = t
                read_cost += read_cost_one
                hits += 1
            elif dt < ttl:
                read_cost += read_cost_one
                hits += 1
            else:
                expiries += 1
                misses += 1
                miss_cost += miss_cost_one
                creation += write_cost_one
                write_times.append(t)
                last_write = t
    else:
        read_rate_base = price_record.cache_read_per_mtok
        read_rate = (read_rate_base * ctx_pricing.input_multiplier
                     if read_rate_base is not None else None)
        if read_rate is None:
            return _refuse("no-cache", "unknown_cache_read_price", active_mode, ttl,
                           ("cache read price is missing",),
                           auth_required=auth_required, auth_ok=auth_ok)
        read_cost_one = token_cost_exact_usd(prefix, read_rate)
        miss_cost_one = token_cost_exact_usd(prefix, p_in)
        first_established: int | None = None
        for idx, t in enumerate(times):
            if idx == 0:
                # First call pays normal input; implicit establishment has no write premium.
                miss_cost += miss_cost_one
                misses += 1
                first_established = t
                write_times.append(t)
                continue
            dt = t - (first_established if first_established is not None else 0)
            if dt < ttl:
                read_cost += read_cost_one
                hits += 1
            else:
                expiries += 1
                misses += 1
                miss_cost += miss_cost_one
                first_established = t
                write_times.append(t)

    # Storage accrues for each cache period up to TTL; last period includes
    # the remaining full TTL after the last write/call (outstanding liability).
    for idx, start in enumerate(write_times):
        end = start + ttl
        if idx + 1 < len(write_times):
            end = min(end, write_times[idx + 1])
        if end > start:
            storage_seconds_total += end - start
    with localcontext() as ctx:
        ctx.prec = 50
        storage_hours = Decimal(storage_seconds_total) / Decimal(3600)
        storage_cost = Decimal(prefix) * storage_rate / MILLION * storage_hours
    cache_total = (creation + refresh_c + read_cost + miss_cost
                   + storage_cost + suffix_cost + output_cost)
    savings = no_cache - cache_total
    if savings > 0:
        decision = "cache"
        refusal = None
        reasons = (
            f"expected reuse savings {savings} exceed creation/storage/read/miss costs",
            f"hits={hits} misses={misses} expiries={expiries} refreshes={refreshes}",
        )
    else:
        decision = "no-cache"
        refusal = "cache_not_cheaper"
        reasons = (
            "cache expected cost is not cheaper than no-cache",
            f"hits={hits} misses={misses} expiries={expiries} refreshes={refreshes}",
        )
    return _make(
        decision=decision, mode_used=active_mode, ttl=ttl,
        no_cache=no_cache, cache_total=cache_total,
        creation=creation, refresh=refresh_c, read=read_cost,
        miss=miss_cost, storage=storage_cost, suffix_c=suffix_cost,
        output_c=output_cost, savings=savings,
        hits=hits, misses=misses, expiries=expiries, refreshes=refreshes,
        reasons=reasons, refusal=refusal, storage_hours=storage_hours,
        auth_required=auth_required, auth_ok=auth_ok,
        ctx_pricing=ctx_pricing)


# ---------------------------------------------------------------------------
# Worst-case liability reservation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LiabilityReservation:
    status: str  # reserved | refused | unknown
    route: Route
    reason_code: str
    reasons: tuple[str, ...]
    as_of: str
    requested_tier: str
    planned_tier: str
    reservation_tier: str
    latency_tolerant: bool
    tier_decision: TierDecision | None
    cache_mode: str
    cache_enabled: bool
    prefix_tokens: int
    input_tokens_max: int | None
    max_output_tokens: int | None
    reasoning_tokens_max: int
    ttl_seconds: int | None
    input_miss_exact_usd: Decimal | None = None
    output_exact_usd: Decimal | None = None
    cache_creation_exact_usd: Decimal = Decimal("0")
    new_storage_exact_usd: Decimal = Decimal("0")
    outstanding_storage_exact_usd: Decimal = Decimal("0")
    total_exact_usd: Decimal | None = None
    components_micro_usd: Mapping[str, int] = field(default_factory=dict)
    total_micro_usd: int | None = None
    cap_micro_usd: int = MAX_LIABILITY_RESERVATION_MICRO_USD
    headroom_micro_usd: int | None = None
    attempts: int = 1
    count_confidence: str = COUNT_DEFENSIBLE_UPPER_BOUND
    discount_assumed: bool = False
    continuation_id: str | None = None
    continuation_reduced_liability: bool = False
    price_evidence: str | None = None
    price_effective_from: str | None = None
    reasoning_exact_usd: Decimal = Decimal("0")
    evidence: str = DOCUMENTED
    context_tier: str = "standard"
    tier_threshold_tokens: int = 0
    tier_input_multiplier: Decimal = Decimal("1")
    tier_output_multiplier: Decimal = Decimal("1")

    def to_dict(self) -> dict[str, Any]:
        return _jsonable({**self.__dict__, "tier_decision": self.tier_decision.to_dict() if self.tier_decision else None})


def reserve_liability(
    route: Route,
    *,
    as_of: str | None = None,
    catalog: PolicyCatalog | None = None,
    price: PriceRecord | None = None,
    input_tokens_max: int | None,
    max_output_tokens: int | None,
    prefix_tokens: int = 0,
    cache_mode: str = "none",
    ttl_seconds: int | None = None,
    requested_tier: str | None = None,
    latency_tolerant: bool = False,
    storage_authorization: StorageAuthorization | None = None,
    instance_id: str | None = None,
    max_retention_seconds: int | None = None,
    same_instance: bool = True,
    reasoning_tokens_max: int = 0,
    attempts: int = 1,
    outstanding_storage_exact_usd: Decimal | str | int = Decimal("0"),
    continuation_id: str | None = None,
    strict: bool = True,
    cap_micro_usd: int = MAX_LIABILITY_RESERVATION_MICRO_USD,
    evidence: str = DOCUMENTED,
) -> LiabilityReservation:
    """Reserve worst-case dispatch liability before sending a request.

    Always includes a full input miss at the non-discounted standard price,
    maximum output tokens, explicit cache creation, full requested-TTL cache
    storage liability and any outstanding storage liability.  The total is
    rounded up per component and capped at USD 2.00 by default.  Requested
    discounts and continuation IDs never reduce the reservation.
    """
    cutoff = _resolve_as_of(as_of)
    req_tier = _normalize_tier(
        requested_tier if requested_tier is not None else route.service_tier)
    mode_in = str(cache_mode or "none").strip().lower()
    if mode_in == "auto":
        mode_in = "auto"
    cap_micro = _to_nonneg_int(int(cap_micro_usd), field_name="cap_micro_usd")
    attempts_i = _to_nonneg_int(int(attempts), field_name="attempts")
    if attempts_i < 1:
        raise ValueError("attempts must be >= 1")
    max_out_info = max_output_tokens
    inp_info = input_tokens_max
    prefix_info = _to_nonneg_int(prefix_tokens, field_name="prefix_tokens") if prefix_tokens is not None else 0
    reasoning_info = _to_nonneg_int(int(reasoning_tokens_max), field_name="reasoning_tokens_max")
    evidence_label = _validate_evidence(evidence, context="reservation.evidence")

    def _base(status: str, code: str, reasons: Iterable[str], *,
              planned: str = "standard", tier_dec: TierDecision | None = None,
              mode_used: str = mode_in, total_exact: Decimal | None = None,
              comps: Mapping[str, int] | None = None,
              total_micro: int | None = None,
              headroom: int | None = None,
              price_record: PriceRecord | None = None,
              ctx_pricing: ContextPricing | None = None) -> LiabilityReservation:
        context = ctx_pricing or ContextPricing()
        return LiabilityReservation(
            status=status, route=route, reason_code=code, reasons=tuple(reasons),
            as_of=cutoff, requested_tier=req_tier, planned_tier=planned,
            reservation_tier="standard", latency_tolerant=bool(latency_tolerant),
            tier_decision=tier_dec, cache_mode=mode_used, cache_enabled=(mode_used not in ("none", "no-cache")),
            prefix_tokens=prefix_info, input_tokens_max=inp_info,
            max_output_tokens=max_out_info, reasoning_tokens_max=reasoning_info,
            ttl_seconds=ttl_seconds, total_exact_usd=total_exact,
            components_micro_usd=dict(comps or {}), total_micro_usd=total_micro,
            cap_micro_usd=cap_micro, headroom_micro_usd=headroom,
            attempts=attempts_i,
            continuation_id=continuation_id,
            continuation_reduced_liability=False,
            price_evidence=price_record.evidence if price_record else None,
            price_effective_from=price_record.effective_from if price_record else None,
            evidence=evidence_label,
            context_tier=context.tier,
            tier_threshold_tokens=context.threshold_tokens,
            tier_input_multiplier=context.input_multiplier,
            tier_output_multiplier=context.output_multiplier)

    def _refuse(status: str, code: str, reasons: Iterable[str], *,
                exc_cls: type[CachePolicyRefusal] = CachePolicyRefusal,
                **kwargs: Any) -> LiabilityReservation:
        reasons_t = tuple(reasons)
        if strict:
            raise exc_cls("; ".join(reasons_t) or code, reason_code=code)
        return _base(status, code, reasons_t, **kwargs)

    if inp_info is None:
        return _refuse("unknown", "unbounded_input", ("input token bound is missing",))
    input_max = _to_nonneg_int(inp_info, field_name="input_tokens_max")
    if max_out_info is None:
        return _refuse("unknown", "unbounded_output", ("max output token bound is missing",))
    max_out = _to_nonneg_int(max_out_info, field_name="max_output_tokens")
    outstanding = _to_decimal(outstanding_storage_exact_usd,
                               field_name="outstanding_storage_exact_usd") or Decimal("0")

    # Capability lookup for tier decision and cache plan.
    cap_tier_route = route.with_tier(req_tier)
    capability = catalog.lookup_capability(cap_tier_route, as_of=cutoff) if catalog else None
    if capability is None and catalog is not None:
        capability = catalog.lookup_capability(route.with_tier("standard"), as_of=cutoff)
    if capability is not None and capability.route not in (
            route, route.with_tier(req_tier), route.with_tier("standard")):
        return _refuse("unknown", "capability_route_mismatch",
                       ("capability record does not match the exact route",),
                       tier_dec=None)
    tier_dec = decide_service_tier(capability, req_tier, latency_tolerant=latency_tolerant, strict=False)
    if not tier_dec.eligible:
        return _refuse("refused", tier_dec.reason_code, tier_dec.reasons,
                       exc_cls=IneligibleTierRefusal, planned="standard", tier_dec=tier_dec)
    planned = tier_dec.delivered_tier

    # Reservation uses standard, non-discounted price even for eligible batch/flex.
    price_route = route.with_tier("standard")
    price_record = price
    if price_record is None and catalog is not None:
        price_record = catalog.lookup_price(price_route, as_of=cutoff)
    if price_record is not None and price_record.route != price_route:
        return _refuse("unknown", "price_route_mismatch",
                       ("price record does not match the exact standard route",),
                       price_record=price_record, tier_dec=tier_dec)
    if price_record is not None and not _record_is_effective(price_record, cutoff):
        return _refuse("unknown", "price_not_effective_as_of",
                       (f"price record is not effective at {cutoff}",),
                       exc_cls=UnknownPricingRefusal, tier_dec=tier_dec,
                       price_record=None)
    if (price_record is None or price_record.input_per_mtok is None
            or price_record.output_per_mtok is None):
        return _refuse("unknown", "unknown_price",
                       ("dated standard price is missing; unbounded paid work refused",),
                       exc_cls=UnknownPricingRefusal, tier_dec=tier_dec,
                       price_record=price_record)
    base_p_in = price_record.input_per_mtok
    base_p_out = price_record.output_per_mtok
    assert base_p_in is not None and base_p_out is not None

    # Cache plan validation and worst-case components.
    if mode_in == "auto":
        if capability is not None:
            if capability.supports_explicit_cache:
                mode_in = "explicit"
            elif capability.supports_automatic_cache:
                mode_in = "implicit"
            else:
                mode_in = "none"
        else:
            return _refuse("unknown", "capability_unknown",
                           ("cannot determine automatic/explicit cache mode",),
                           tier_dec=tier_dec, price_record=price_record)
    if mode_in in ("no-cache", "none"):
        mode_in = "none"
    elif mode_in not in ("explicit", "implicit"):
        raise ValueError("cache_mode must be none|explicit|implicit|auto")
    input_reserved = max(input_max, prefix_info if mode_in == "explicit" else 0)
    ctx_pricing = price_record.resolve_context_pricing(input_reserved)
    p_in = base_p_in * ctx_pricing.input_multiplier
    p_out = base_p_out * ctx_pricing.output_multiplier
    if reasoning_info > max_out:
        return _refuse("unknown", "reasoning_exceeds_output_bound",
                       ("reasoning token bound exceeds max_output_tokens bound",),
                       tier_dec=tier_dec, price_record=price_record)
    if mode_in in ("explicit", "implicit") and not same_instance:
        return _refuse("refused", "instance_boundary_violation",
                       ("cache reuse crosses an instance boundary",),
                       tier_dec=tier_dec, price_record=price_record)
    creation_exact = Decimal("0")
    storage_exact = Decimal("0")
    ttl_resolved: int | None = ttl_seconds

    if mode_in != "none":
        if capability is None:
            return _refuse("unknown", "capability_unknown",
                           ("no dated capability record for requested cache mode",),
                           tier_dec=tier_dec, price_record=price_record)
        if mode_in == "explicit":
            if not (capability.supports_explicit_cache
                    or capability.cache_mode in (CACHE_MODE_EXPLICIT, CACHE_MODE_BOTH)):
                return _refuse("refused", "explicit_cache_unsupported",
                               ("explicit caching is not supported on this exact route",),
                               tier_dec=tier_dec, price_record=price_record)
            if ttl_resolved is None:
                ttl_resolved = (capability.default_cache_ttl_seconds
                                or capability.max_cache_ttl_seconds)
            if ttl_resolved is None:
                return _refuse("unknown", "ttl_unknown",
                               ("explicit cache TTL is unknown",),
                               tier_dec=tier_dec, price_record=price_record)
            ttl_resolved = _to_nonneg_int(int(ttl_resolved), field_name="ttl_seconds")
            if (capability.cache_write_ttls_seconds
                    and ttl_resolved not in capability.cache_write_ttls_seconds):
                return _refuse("refused", "ttl_not_offered",
                               (f"ttl {ttl_resolved}s not offered",),
                               tier_dec=tier_dec, price_record=price_record)
            if (capability.max_cache_ttl_seconds is not None
                    and ttl_resolved > capability.max_cache_ttl_seconds):
                return _refuse("refused", "ttl_exceeds_max",
                               (f"ttl {ttl_resolved}s exceeds max",),
                               tier_dec=tier_dec, price_record=price_record)
            prefix_for_cache = prefix_info if prefix_info > 0 else input_max
            if capability.min_prefix_tokens is None:
                return _refuse("unknown", "min_prefix_unknown",
                               ("minimum prefix size is unknown",),
                               tier_dec=tier_dec, price_record=price_record)
            if prefix_for_cache < capability.min_prefix_tokens:
                return _refuse("refused", "below_min_prefix",
                               (f"prefix {prefix_for_cache} < minimum {capability.min_prefix_tokens}",),
                               tier_dec=tier_dec, price_record=price_record)
            auth_dec = authorize_storage(
                route, capability, ttl_seconds=ttl_resolved,
                authorization=storage_authorization, instance_id=instance_id,
                max_retention_seconds=max_retention_seconds,
                same_instance=same_instance, as_of=cutoff)
            if not auth_dec.allowed:
                return _refuse(
                    "refused", auth_dec.reason_code, auth_dec.reasons,
                    exc_cls=(UnauthorizedStorageRefusal if auth_dec.reason_code.startswith(
                        ("remote_storage", "storage_scope", "instance_boundary",
                         "authorization_expired")) else CachePolicyRefusal),
                    tier_dec=tier_dec, price_record=price_record)
            write_rate_base = price_record.cache_write_rate_for(ttl_resolved)
            if write_rate_base is None:
                return _refuse("unknown", "unknown_cache_write_price",
                               ("cache write price missing for requested TTL",),
                               exc_cls=UnknownPricingRefusal,
                               tier_dec=tier_dec, price_record=price_record)
            write_rate = write_rate_base * ctx_pricing.input_multiplier
            creation_exact = (token_cost_exact_usd(prefix_for_cache, write_rate)
                              * attempts_i)
            storage_prefix = prefix_for_cache
        else:  # implicit
            if not (capability.supports_automatic_cache
                    or capability.cache_mode in (CACHE_MODE_IMPLICIT, CACHE_MODE_BOTH)):
                return _refuse("refused", "implicit_cache_unsupported",
                               ("automatic caching is not supported on this route",),
                               tier_dec=tier_dec, price_record=price_record)
            if ttl_resolved is None:
                ttl_resolved = capability.max_retention_seconds or capability.max_cache_ttl_seconds
            if ttl_resolved is None:
                return _refuse("unknown", "retention_unknown",
                               ("implicit cache retention is unknown",),
                               tier_dec=tier_dec, price_record=price_record)
            ttl_resolved = _to_nonneg_int(int(ttl_resolved), field_name="ttl_seconds")
            storage_prefix = prefix_info if prefix_info > 0 else input_max
        if max_retention_seconds is not None and ttl_resolved is not None:
            if ttl_resolved > int(max_retention_seconds):
                return _refuse("refused", "retention_boundary_exceeded",
                               (f"ttl {ttl_resolved}s exceeds retention boundary",),
                               tier_dec=tier_dec, price_record=price_record)
        if capability.max_retention_seconds is not None and ttl_resolved is not None:
            if ttl_resolved > capability.max_retention_seconds:
                return _refuse("refused", "retention_boundary_exceeded",
                               (f"ttl {ttl_resolved}s exceeds provider retention",),
                               tier_dec=tier_dec, price_record=price_record)
        # Storage liability for full requested TTL.
        billing_mode = capability.cache_storage_billing
        storage_rate = price_record.cache_storage_per_mtok_hour
        if billing_mode == "per_mtok_hour":
            if storage_rate is None:
                return _refuse("unknown", "unknown_cache_storage_price",
                               ("storage price is missing",),
                               exc_cls=UnknownPricingRefusal,
                               tier_dec=tier_dec, price_record=price_record)
        elif billing_mode in ("none", "included_in_write"):
            if storage_rate is None:
                storage_rate = Decimal("0")
        else:
            if storage_rate is None:
                return _refuse("unknown", "unknown_cache_storage_price",
                               ("storage billing mode/price is unknown",),
                               exc_cls=UnknownPricingRefusal,
                               tier_dec=tier_dec, price_record=price_record)
        assert storage_rate is not None
        if ttl_resolved and ttl_resolved > 0 and storage_prefix > 0 and storage_rate > 0:
            storage_exact = storage_liability_exact_usd(storage_prefix, storage_rate, ttl_resolved)
        elif storage_rate > 0 and ttl_resolved is None:
            return _refuse("unknown", "retention_unknown",
                           ("storage rate applies but TTL is unknown",),
                           exc_cls=UnknownPricingRefusal,
                           tier_dec=tier_dec, price_record=price_record)

    input_miss = token_cost_exact_usd(input_reserved, p_in) * attempts_i
    if reasoning_info and price_record.reasoning_per_mtok is not None:
        reasoning_rate = max(
            p_out, price_record.reasoning_per_mtok * ctx_pricing.output_multiplier)
        reasoning_unit_cost = token_cost_exact_usd(reasoning_info, reasoning_rate)
        non_reasoning_unit_cost = token_cost_exact_usd(max_out - reasoning_info, p_out)
        output_cost = (non_reasoning_unit_cost + reasoning_unit_cost) * attempts_i
        reasoning_cost = reasoning_unit_cost * attempts_i
    else:
        output_cost = token_cost_exact_usd(max_out, p_out) * attempts_i
        reasoning_cost = (token_cost_exact_usd(reasoning_info, p_out) * attempts_i
                          if reasoning_info else Decimal("0"))
    comps_exact = {
        "input_miss": input_miss,
        "output": output_cost,
        "cache_creation": creation_exact,
        "new_storage": storage_exact,
        "outstanding_storage": outstanding,
    }
    total_exact = sum(comps_exact.values(), Decimal("0"))
    comps_micro = {k: ceil_micro_usd(v) for k, v in comps_exact.items()}
    total_micro = max(ceil_micro_usd(total_exact), sum(comps_micro.values()))
    headroom = cap_micro - total_micro
    result_kwargs = dict(
        planned=planned, tier_dec=tier_dec, mode_used=mode_in,
        total_exact=total_exact, comps=comps_micro, total_micro=total_micro,
        headroom=headroom, price_record=price_record, ctx_pricing=ctx_pricing)
    if total_micro > cap_micro:
        return _refuse(
            "refused", "liability_cap_exceeded",
            (f"worst-case reservation {total_micro} micro-USD exceeds cap {cap_micro}",),
            exc_cls=LiabilityCapRefusal, **result_kwargs)
    # Fill detailed component fields on a fresh instance via replace.
    base = _base("reserved", "ok",
                 ("worst-case full input miss + output + cache creation + full TTL storage liability",
                  "no discount assumed; continuation IDs never reduce liability"),
                 **result_kwargs)
    return replace(
        base,
        input_miss_exact_usd=input_miss,
        output_exact_usd=output_cost,
        cache_creation_exact_usd=creation_exact,
        new_storage_exact_usd=storage_exact,
        outstanding_storage_exact_usd=outstanding,
        ttl_seconds=ttl_resolved,
        prefix_tokens=prefix_info if mode_in == "explicit" else prefix_info,
        cache_enabled=mode_in in ("explicit", "implicit"),
        reasoning_exact_usd=reasoning_cost,
    )


# ---------------------------------------------------------------------------
# Aggregator / compatible route tracking
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AggregatorResolution:
    decision: str  # allow | deny | unknown
    reason_code: str
    reasons: tuple[str, ...]
    requested_route: Route
    upstream_route: Route | None
    billing_route: Route | None
    upstream_provider: str | None
    upstream_model: str | None
    affinity_key: str | None
    affinity_preserved: bool | None
    fallback_used: bool
    fallback_authorized: bool
    route_changed: bool
    cache_warm: bool
    retention_seconds: int | None
    retention_status: str
    max_retention_seconds: int | None
    price_record: PriceRecord | None
    price_status: str
    capability: CapabilityRecord | None
    evidence: str = SIMULATED

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(self.__dict__)


def _metadata_get(metadata: Mapping[str, Any], *paths: str) -> Any:
    headers = metadata.get("headers") if isinstance(metadata.get("headers"), Mapping) else {}
    lower_headers = {str(k).lower(): v for k, v in headers.items()}
    upstream = metadata.get("upstream") if isinstance(metadata.get("upstream"), Mapping) else {}
    for path in paths:
        value, found = _walk(metadata, path)
        if found and value is not None:
            return value
        if path in lower_headers:
            return lower_headers[path]
        if "." not in path:
            value, found = _walk(upstream, path)
            if found and value is not None:
                return value
    return None


def _as_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def resolve_aggregator_route(
    requested_route: Route,
    response_metadata: Mapping[str, Any] | None,
    *,
    catalog: PolicyCatalog | None = None,
    as_of: str | None = None,
    authorized_upstreams: Iterable[Route] = (),
    pinned_upstream: Route | None = None,
    allow_fallback: bool = False,
    prior_upstream: Route | None = None,
    prior_affinity_key: str | None = None,
    max_retention_seconds: int | None = None,
    require_price: bool = False,
    strict: bool = False,
    evidence: str = SIMULATED,
) -> AggregatorResolution:
    """Detect/track the actual upstream route behind an aggregator response.

    Tracks upstream provider/model/endpoint/version/region, route affinity,
    retention, requested upstream route pricing (never inheriting direct API
    prices) and fallback constraints.  Unauthorized or unrequested fallback is
    denied; missing upstream metadata or price remains unknown.
    """
    cutoff = _resolve_as_of(as_of)
    meta: Mapping[str, Any] = response_metadata if isinstance(response_metadata, Mapping) else {}
    label = _validate_evidence(evidence, context="aggregator evidence")
    auth_routes = tuple(authorized_upstreams or ())
    if any(not isinstance(r, Route) for r in auth_routes):
        raise TypeError("authorized_upstreams must contain Route objects")
    if pinned_upstream is not None and not isinstance(pinned_upstream, Route):
        raise TypeError("pinned_upstream must be a Route or None")

    upstream_provider_raw = _metadata_get(
        meta, "upstream_provider", "upstream.provider", "provider",
        "x-upstream-provider", "x-openrouter-provider", "x-llm-provider")
    upstream_model_raw = _metadata_get(
        meta, "upstream_model", "upstream.model", "model",
        "x-upstream-model", "x-openrouter-model")
    upstream_endpoint_raw = _metadata_get(
        meta, "upstream_endpoint", "upstream.endpoint", "endpoint",
        "x-upstream-endpoint")
    upstream_version_raw = _metadata_get(
        meta, "upstream_version", "upstream.version", "version", "x-upstream-version")
    upstream_region_raw = _metadata_get(
        meta, "upstream_region", "upstream.region", "region", "x-upstream-region")
    tier_raw = _metadata_get(
        meta, "upstream_service_tier", "upstream.service_tier", "service_tier",
        "x-upstream-service-tier")
    affinity_raw = _metadata_get(
        meta, "affinity_key", "upstream.affinity_key", "x-route-affinity",
        "x-provider-affinity", "x-openrouter-affinity")
    retention_raw = _metadata_get(
        meta, "retention_seconds", "x-cache-retention-seconds",
        "upstream.retention_seconds")
    affinity_key = str(affinity_raw).strip() if affinity_raw is not None else None
    if affinity_key == "":
        affinity_key = None
    retention_seconds = _as_optional_int(retention_raw)

    def _deny(decision: str, code: str, reason: str, *,
              upstream: Route | None = None, billing: Route | None = None,
              aff_preserved: bool | None = None,
              fallback_used: bool = False, fallback_auth: bool = False,
              route_changed: bool = False,
              price_record: PriceRecord | None = None,
              capability: CapabilityRecord | None = None,
              exc_cls: type[CachePolicyRefusal] = CachePolicyRefusal) -> AggregatorResolution:
        reasons = (reason,)
        if strict and decision != "allow":
            raise exc_cls(reason, reason_code=code)
        if retention_seconds is None:
            deny_retention_status = "unknown"
        elif max_retention_seconds is not None:
            deny_retention_status = (
                "exceeded" if retention_seconds > int(max_retention_seconds)
                else "within")
        else:
            deny_retention_status = "not_bounded"
        return AggregatorResolution(
            decision=decision, reason_code=code, reasons=reasons,
            requested_route=requested_route,
            upstream_route=upstream, billing_route=billing,
            upstream_provider=(upstream.provider if upstream else (
                str(upstream_provider_raw).strip().lower() if upstream_provider_raw else None)),
            upstream_model=(upstream.model if upstream else (
                str(upstream_model_raw).strip() if upstream_model_raw else None)),
            affinity_key=affinity_key,
            affinity_preserved=aff_preserved,
            fallback_used=fallback_used, fallback_authorized=fallback_auth,
            route_changed=route_changed, cache_warm=False,
            retention_seconds=retention_seconds,
            retention_status=deny_retention_status,
            max_retention_seconds=max_retention_seconds,
            price_record=price_record,
            price_status=(price_record.price_status if price_record else PRICE_STATUS_UNKNOWN),
            capability=capability, evidence=label)

    if not upstream_provider_raw or not upstream_model_raw:
        return _deny("unknown", "upstream_route_unknown",
                     "aggregator response did not identify the actual upstream provider/model")
    model_text = str(upstream_model_raw).strip()
    provider_text = str(upstream_provider_raw).strip().lower()
    endpoint_text = str(upstream_endpoint_raw or "").strip()
    version_text = str(upstream_version_raw or requested_route.version).strip()
    region_text = str(upstream_region_raw or requested_route.region).strip().lower()
    tier_text = _normalize_tier(tier_raw) if tier_raw is not None else requested_route.service_tier

    # Locate authorized upstream route by exact provider/model (+ supplied fields).
    candidates = [r for r in auth_routes
                  if r.provider == provider_text and r.model == model_text]
    if endpoint_text:
        candidates = [r for r in candidates if r.endpoint == _normalize_endpoint(endpoint_text)]
    if upstream_version_raw:
        candidates = [r for r in candidates if r.version == version_text]
    if upstream_region_raw:
        candidates = [r for r in candidates if r.region == region_text]
    if tier_raw:
        candidates = [r for r in candidates if r.service_tier == tier_text]
    if len(candidates) > 1:
        # Always fail closed on ambiguity, regardless of how many metadata
        # fields were supplied and regardless of pinned route preference.
        return _deny("unknown", "upstream_route_ambiguous",
                     "aggregator upstream matched multiple authorized routes")
    upstream: Route | None = None
    if candidates:
        # Prefer exact pinned route if present, else first matching authorized route.
        if pinned_upstream is not None and pinned_upstream in candidates:
            upstream = pinned_upstream
        else:
            upstream = candidates[0]
    else:
        # Construct actual upstream route if metadata supplied all exact fields;
        # otherwise identify an unauthorized/unknown upstream clearly.
        if endpoint_text and upstream_version_raw and upstream_region_raw:
            try:
                upstream = Route(
                    provider=provider_text, endpoint=endpoint_text,
                    model=model_text, version=version_text,
                    region=region_text, service_tier=tier_text)
            except ValueError:
                upstream = None
        if upstream is None:
            # Keep tracking provider/model even when exact route fields are missing.
            return _deny("deny", "unauthorized_upstream",
                         "actual upstream route is missing exact fields or is not authorized",
                         aff_preserved=None,
                         exc_cls=FallbackDeniedRefusal)

    authorized = upstream in auth_routes
    expected_upstream = pinned_upstream
    if expected_upstream is None and len(auth_routes) == 1:
        expected_upstream = auth_routes[0]
    changed_from_prior = prior_upstream is not None and upstream != prior_upstream
    fallback_used = (
        (expected_upstream is not None and upstream != expected_upstream)
        or changed_from_prior
    )
    aff_preserved: bool | None = None
    if prior_affinity_key is not None:
        aff_preserved = affinity_key is not None and affinity_key == prior_affinity_key
    route_changed = changed_from_prior or (
        expected_upstream is not None and upstream != expected_upstream)
    cache_warm = bool(prior_upstream is not None and upstream == prior_upstream
                      and not route_changed
                      and (prior_affinity_key is None or aff_preserved is True))

    # Fallback authorization.
    if not authorized:
        return _deny("deny", "unauthorized_fallback",
                     "actual upstream is not in the authorized upstream route list",
                     upstream=upstream, aff_preserved=aff_preserved,
                     fallback_used=fallback_used, fallback_auth=False,
                     route_changed=route_changed,
                     exc_cls=FallbackDeniedRefusal)
    if fallback_used and not allow_fallback:
        return _deny("deny", "fallback_denied",
                     "fallback/route change is not authorized for this pinned route",
                     upstream=upstream, aff_preserved=aff_preserved,
                     fallback_used=True, fallback_auth=False,
                     route_changed=route_changed,
                     exc_cls=FallbackDeniedRefusal)

    # Billing route preserves aggregator identity while encoding the actual
    # upstream provider and endpoint so distinct upstreams serving the same
    # model ID never collide and aggregator lookups never inherit direct-API
    # prices or capabilities.
    billing_route = aggregator_billing_route(requested_route, upstream)
    price_record = catalog.lookup_price(billing_route, as_of=cutoff) if catalog else None
    capability = catalog.lookup_capability(billing_route, as_of=cutoff) if catalog else None
    price_status = price_record.price_status if price_record else PRICE_STATUS_UNKNOWN

    if max_retention_seconds is not None:
        if retention_seconds is None:
            retention_status = "unknown"
        elif retention_seconds > int(max_retention_seconds):
            retention_status = "exceeded"
        else:
            retention_status = "within"
    else:
        retention_status = "unknown" if retention_seconds is None else "unknown_boundary"
    if max_retention_seconds is None:
        retention_status = "not_bounded" if retention_seconds is not None else "unknown"

    # Retention boundary denial for exceeded and (strict with bound) unknown.
    if max_retention_seconds is not None:
        if retention_seconds is not None and retention_seconds > int(max_retention_seconds):
            return _deny("deny", "retention_boundary_exceeded",
                         f"upstream retention {retention_seconds}s exceeds boundary {max_retention_seconds}s",
                         upstream=upstream, billing=billing_route,
                         aff_preserved=aff_preserved, fallback_used=fallback_used,
                         fallback_auth=bool(fallback_used and allow_fallback),
                         route_changed=route_changed,
                         price_record=price_record, capability=capability,
                         exc_cls=UnauthorizedStorageRefusal)
        if retention_seconds is None:
            # Fail closed even when strict=False: an unknown retention cannot be
            # proven within the requested boundary.
            return _deny("deny", "retention_unknown",
                         "upstream retention is unknown under a retention boundary",
                         upstream=upstream, billing=billing_route,
                         aff_preserved=aff_preserved, fallback_used=fallback_used,
                         fallback_auth=bool(fallback_used and allow_fallback),
                         route_changed=route_changed,
                         price_record=price_record, capability=capability,
                         exc_cls=UnauthorizedStorageRefusal)

    if price_record is None and require_price:
        return _deny("unknown", "unknown_price",
                     "aggregator upstream route has no dated price record; direct-API price not inherited",
                     upstream=upstream, billing=billing_route,
                     aff_preserved=aff_preserved, fallback_used=fallback_used,
                     fallback_auth=bool(fallback_used and allow_fallback),
                     route_changed=route_changed,
                     price_record=price_record, capability=capability,
                     exc_cls=UnknownPricingRefusal)

    # Build allowed result with retention status adjusted.
    return AggregatorResolution(
        decision="allow", reason_code=("fallback_authorized" if fallback_used else "ok"),
        reasons=(("authorized fallback recorded; warm cache invalidated" if fallback_used
                  else "actual upstream route tracked"),
                 f"retention_status={retention_status}"),
        requested_route=requested_route,
        upstream_route=upstream,
        billing_route=billing_route,
        upstream_provider=upstream.provider,
        upstream_model=upstream.model,
        affinity_key=affinity_key,
        affinity_preserved=aff_preserved,
        fallback_used=bool(fallback_used),
        fallback_authorized=bool(fallback_used and allow_fallback),
        route_changed=route_changed,
        cache_warm=cache_warm,
        retention_seconds=retention_seconds,
        retention_status=retention_status,
        max_retention_seconds=max_retention_seconds,
        price_record=price_record,
        price_status=price_status,
        capability=capability,
        evidence=label)


# ---------------------------------------------------------------------------
# Warm continuation vs cold switch comparison (economic advice only)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContinuationComparison:
    recommendation: str  # continue | switch | unknown
    warm_continue_exact_usd: Decimal | None
    switch_cold_exact_usd: Decimal | None
    difference_exact_usd: Decimal | None
    components_exact_usd: Mapping[str, Decimal]
    expected_calls: int
    reasons: tuple[str, ...]
    economic_recommendation_separate_from_safety: bool = True
    cutover_requires_explicit_authorization: bool = True

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(self.__dict__)


def compare_continue_vs_switch(
    *,
    warm_continuation_usd: Any,
    cold_start_usd: Any = 0,
    context_reconstruction_tokens: int = 0,
    context_reconstruction_per_mtok: Any = 0,
    lost_prefix_reuse_tokens: int = 0,
    lost_prefix_reuse_per_mtok: Any = 0,
    reasoning_tokens: int = 0,
    reasoning_per_mtok: Any = 0,
    retry_usd: Any = 0,
    verification_usd: Any = 0,
    expected_calls: int = 1,
) -> ContinuationComparison:
    """Compare continuing warm against a switch including destination cold costs.

    Purely economic advice; safety constraints, explicit cutover authority and
    caps remain separate and are never overridden by this comparison.
    """
    calls = _to_nonneg_int(int(expected_calls), field_name="expected_calls")
    if calls < 1:
        raise ValueError("expected_calls must be >= 1")
    warm = _to_decimal(warm_continuation_usd, field_name="warm_continuation_usd")
    if warm is None:
        raise ValueError("warm_continuation_usd is required")
    cold_start = _to_decimal(cold_start_usd, field_name="cold_start_usd") or Decimal("0")
    recon_tokens = _to_nonneg_int(int(context_reconstruction_tokens),
                                  field_name="context_reconstruction_tokens")
    lost_tokens = _to_nonneg_int(int(lost_prefix_reuse_tokens),
                                 field_name="lost_prefix_reuse_tokens")
    reas_tokens = _to_nonneg_int(int(reasoning_tokens), field_name="reasoning_tokens")
    recon_cost = (token_cost_exact_usd(recon_tokens, context_reconstruction_per_mtok)
                  if recon_tokens else Decimal("0")) * calls
    lost_cost = (token_cost_exact_usd(lost_tokens, lost_prefix_reuse_per_mtok)
                 if lost_tokens else Decimal("0")) * calls
    reasoning_cost = (token_cost_exact_usd(reas_tokens, reasoning_per_mtok)
                      if reas_tokens else Decimal("0")) * calls
    retry = _to_decimal(retry_usd, field_name="retry_usd") or Decimal("0")
    verification = _to_decimal(verification_usd, field_name="verification_usd") or Decimal("0")
    components = {
        "warm_continuation": warm,
        "cold_start": cold_start,
        "context_reconstruction": recon_cost,
        "lost_prefix_reuse": lost_cost,
        "reasoning": reasoning_cost,
        "retries": retry,
        "verification": verification,
    }
    switch_total = sum((v for k, v in components.items() if k != "warm_continuation"),
                       Decimal("0"))
    difference = switch_total - warm
    if difference < 0:
        rec = "switch"
        reasons = ("cold switch estimate is cheaper than continuing warm",)
    else:
        rec = "continue"
        reasons = ("continuing warm is cheaper or equal after cold-start/reconstruction costs",)
    return ContinuationComparison(
        recommendation=rec,
        warm_continue_exact_usd=warm,
        switch_cold_exact_usd=switch_total,
        difference_exact_usd=difference,
        components_exact_usd=components,
        expected_calls=calls,
        reasons=reasons,
    )


# ---------------------------------------------------------------------------
# Sanitized offline qualification fixtures + evidence-labelled matrix
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SanitizedCacheFixture:
    fixture_id: str
    platform: str
    route: Route
    scenario: str
    usage: Mapping[str, Any] = field(default_factory=dict)
    request: Mapping[str, Any] = field(default_factory=dict)
    response_metadata: Mapping[str, Any] = field(default_factory=dict)
    observed_capabilities: Mapping[str, Any] = field(default_factory=dict)
    requested_tier: str = "standard"
    delivered_tier: str | None = None
    observed_at: str = "2026-12-19"
    source: str = SIMULATED
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.route, Route):
            raise ValueError("fixture.route must be a Route")
        object.__setattr__(self, "fixture_id", str(self.fixture_id))
        object.__setattr__(self, "platform", str(self.platform).strip().lower())
        if not self.platform:
            raise ValueError("fixture.platform must be non-empty")
        object.__setattr__(self, "scenario", str(self.scenario).strip().lower())
        label = _validate_evidence(self.source, context="fixture.source")
        object.__setattr__(self, "source", label)
        object.__setattr__(self, "observed_at",
                           _validate_date(self.observed_at, "observed_at"))
        object.__setattr__(self, "requested_tier", _normalize_tier(self.requested_tier))
        if self.delivered_tier is not None:
            object.__setattr__(self, "delivered_tier", _normalize_tier(self.delivered_tier))
        for dim, val in dict(self.observed_capabilities or {}).items():
            if isinstance(val, Mapping) and "evidence" in val:
                _validate_evidence(val.get("evidence"),
                                   context=f"fixture observed capability {dim} evidence")
            if isinstance(val, Mapping) and val.get("evidence") == LIVE_VERIFIED:
                raise ValueError("offline fixtures cannot claim live-verified capability")
        object.__setattr__(self, "notes", str(self.notes or ""))


def qualify_fixture(fixture: SanitizedCacheFixture,
                    catalog: PolicyCatalog | None = None,
                    *,
                    as_of: str | None = None) -> dict[str, Any]:
    """Replay one sanitized fixture into evidence-labelled observations."""
    cutoff = _resolve_as_of(as_of)
    if fixture.source == LIVE_VERIFIED:
        raise ValueError("sanitized fixtures cannot be live-verified")
    # Observe capabilities from fixture metadata, always labelled simulated.
    observed_caps: dict[str, dict[str, Any]] = {}
    for dim, val in dict(fixture.observed_capabilities or {}).items():
        if isinstance(val, Mapping):
            supported = val.get("supported")
            detail = str(val.get("detail") or "declared by sanitized fixture metadata")
        else:
            supported = bool(val) if val is not None else None
            detail = "declared by sanitized fixture metadata"
        observed_caps[str(dim)] = {
            "supported": supported,
            "evidence": SIMULATED,
            "detail": detail,
        }

    cap_record = catalog.lookup_capability(fixture.route, as_of=cutoff) if catalog else None
    documented_caps: dict[str, dict[str, Any]] = {}
    if cap_record is not None:
        for dim in ("implicit_cache", "explicit_cache", "cache_refresh",
                    "cache_breakpoints", "reasoning_control", "tool_cache",
                    "batch", "flex", "async"):
            documented_caps[dim] = {
                "supported": cap_record.supports_feature(dim),
                "evidence": cap_record.evidence,
            }

    # Requested feature support (unsupported case).
    feature = fixture.request.get("feature")
    feature_decision: dict[str, Any] | None = None
    if feature is not None:
        feature_name = str(feature).strip().lower()
        observed_support = observed_caps.get(feature_name, {}).get("supported")
        doc_support = cap_record.supports_feature(feature_name) if cap_record else None
        if observed_support is False or doc_support is False:
            feature_decision = {
                "feature": feature_name,
                "supported": False,
                "evidence": UNSUPPORTED,
                "detail": "requested feature is unsupported on this exact route/fixture",
            }
        elif observed_support is True:
            feature_decision = {
                "feature": feature_name,
                "supported": True,
                "evidence": SIMULATED,
                "detail": "requested feature observed in sanitized fixture",
            }
        elif doc_support is True:
            feature_decision = {
                "feature": feature_name,
                "supported": True,
                "evidence": DOCUMENTED,
                "detail": "requested feature documented for this exact route",
            }
        else:
            feature_decision = {
                "feature": feature_name,
                "supported": None,
                "evidence": UNSUPPORTED,
                "detail": "requested feature support is unknown/unsupported",
            }

    usage_norm = normalize_usage(fixture.route.provider, fixture.usage)
    settlement: SettlementResult | None = None
    refusal: dict[str, Any] | None = None
    try:
        settlement = settle_usage(
            fixture.route.with_tier(fixture.delivered_tier or fixture.requested_tier),
            fixture.usage,
            catalog=catalog,
            as_of=cutoff,
            requested_tier=fixture.requested_tier,
            delivered_tier=fixture.delivered_tier,
            continuation_id=fixture.request.get("continuation_id"),
            strict=False,
        )
    except (CachePolicyRefusal, ValueError) as exc:  # defensive; settle_usage is non-strict
        refusal = {"reason_code": getattr(exc, "reason_code", "error"),
                   "message": str(exc)}

    # For tier-change scenarios with requested batch delivered standard, the
    # price record on the fixture route may itself be standard; route above
    # already uses standard.  Keep evidence labels honest: fixtures are simulated.
    return _jsonable({
        "fixture_id": fixture.fixture_id,
        "platform": fixture.platform,
        "provider": fixture.route.provider,
        "route": fixture.route.to_dict(),
        "scenario": fixture.scenario,
        "evidence": fixture.source,
        "observed_at": fixture.observed_at,
        "requested_tier": fixture.requested_tier,
        "delivered_tier": fixture.delivered_tier,
        "observed_capabilities": observed_caps,
        "documented_capabilities": documented_caps,
        "feature_decision": feature_decision,
        "usage": usage_norm.to_dict(),
        "receipt_complete": bool(usage_norm.complete),
        "cost": settlement.to_dict() if settlement else refusal,
        "refused": refusal,
        "notes": fixture.notes,
        "live_verified": False,
    })


def default_tier1_fixtures() -> list[SanitizedCacheFixture]:
    """Sanitized cold/warm/expired/unsupported/incomplete/tier-change fixtures
    for all five Tier 1 platforms (offline replay only, never live-verified)."""
    routes = tier1_routes()
    fixtures: list[SanitizedCacheFixture] = []

    def _usage(platform: str, scenario: str) -> dict[str, Any]:
        warm = scenario in ("warm", "expired_warm")
        if platform == "google_ai_studio":
            return {
                "usageMetadata": {
                    "promptTokenCount": 2000,
                    "cachedContentTokenCount": 1500 if warm else 0,
                    "candidatesTokenCount": 8,
                    "thoughtsTokenCount": 2,
                    "totalTokenCount": 2010,
                }
            }
        if platform == "deepseek":
            hit = 1500 if warm else 0
            return {
                "prompt_tokens": 2000,
                "prompt_cache_hit_tokens": hit,
                "prompt_cache_miss_tokens": 2000 - hit,
                "completion_tokens": 10,
                "completion_tokens_details": {"reasoning_tokens": 4},
            }
        if platform == "anthropic":
            return {
                "input_tokens": 500 if warm else 2000,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 1500 if warm else 0,
                "output_tokens": 10,
            }
        if platform == "alibaba_qwen":
            return {
                "prompt_tokens": 2000,
                "prompt_tokens_details": {"cached_tokens": 1500 if warm else 0},
                "completion_tokens": 10,
                "completion_tokens_details": {"reasoning_tokens": 2},
            }
        return {
            "prompt_tokens": 2000,
            "prompt_tokens_details": {"cached_tokens": 1500 if warm else 0},
            "completion_tokens": 10,
            "completion_tokens_details": {"reasoning_tokens": 4},
        }

    unsupported_feature = {
        "google_ai_studio": "cache_breakpoints",
        "deepseek": "explicit_cache",
        "openai": "cache_breakpoints",
        "anthropic": "implicit_cache",
        "alibaba_qwen": "compatible_endpoint_cache",
    }
    for platform in TIER1_PLATFORMS:
        route = routes[platform]["native"]
        for scenario in ("cold", "warm", "expired", "unsupported",
                         "incomplete_receipt", "tier_change"):
            if scenario == "incomplete_receipt":
                if platform == "google_ai_studio":
                    usage = {"usageMetadata": {"promptTokenCount": 2000}}
                elif platform == "anthropic":
                    usage = {"input_tokens": 2000}
                else:
                    usage = {"prompt_tokens": 2000}
                req = {"feature": "cache", "incomplete": True}
                meta: dict[str, Any] = {}
            elif scenario == "unsupported":
                usage = _usage(platform, "cold")
                feat = unsupported_feature[platform]
                req = {"feature": feat}
                meta = {"observed_capabilities": {feat: False}}
            elif scenario == "tier_change":
                usage = _usage(platform, "cold")
                req = {"latency_tolerant": True, "feature": "batch"}
                meta = {}
            elif scenario == "expired":
                usage = _usage(platform, "cold")
                req = {"cache_expired": True}
                meta = {}
            else:
                usage = _usage(platform, scenario)
                req = {"cache_requested": True}
                meta = {}
            fixtures.append(SanitizedCacheFixture(
                fixture_id=f"{platform}:{scenario}",
                platform=platform,
                route=route,
                scenario=scenario,
                usage=usage,
                request=req,
                observed_capabilities=meta.get("observed_capabilities", {}),
                requested_tier="batch" if scenario == "tier_change" else "standard",
                delivered_tier="standard" if scenario == "tier_change" else (
                    "standard" if scenario != "expired" else "standard"),
                observed_at=_DOCUMENTED_DATE,
                source=SIMULATED,
                notes=f"sanitized offline fixture for {platform} {scenario}",
            ))
    return fixtures


def qualify_platform_matrix(
    fixtures: Iterable[SanitizedCacheFixture],
    catalog: PolicyCatalog | None = None,
    *,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Build a per-platform evidence-labelled qualification matrix.

    All fixture observations stay ``simulated``; catalog claims stay
    ``documented``; explicitly unsupported features stay ``unsupported``.
    ``live_verified`` is always empty for offline fixtures.
    """
    cutoff = _resolve_as_of(as_of)
    catalog = catalog if catalog is not None else documented_catalog()
    by_platform: dict[str, list[dict[str, Any]]] = {}
    for fixture in fixtures:
        if not isinstance(fixture, SanitizedCacheFixture):
            raise TypeError("fixtures must be SanitizedCacheFixture instances")
        result = qualify_fixture(fixture, catalog, as_of=cutoff)
        by_platform.setdefault(fixture.platform, []).append(result)

    total_counts = {"simulated": 0, "documented": 0, "unsupported": 0,
                    "live-verified": 0}
    platforms_out: dict[str, dict[str, Any]] = {}
    for platform in sorted(by_platform):
        results = by_platform[platform]
        counts = {"simulated": 0, "documented": 0, "unsupported": 0,
                  "live-verified": 0}
        for result in results:
            if result["evidence"] in counts:
                counts[result["evidence"]] += 1
            for cap in (result.get("documented_capabilities") or {}).values():
                label = cap.get("evidence")
                if label in counts:
                    counts[label] += 1
            feature_decision = result.get("feature_decision")
            if isinstance(feature_decision, Mapping) and feature_decision.get("evidence") in counts:
                counts[feature_decision["evidence"]] += 1
        # Never allow a fixture to contribute live-verified observations.
        counts["live-verified"] = 0
        for key in total_counts:
            total_counts[key] += counts[key]
        platforms_out[platform] = {
            "platform": platform,
            "provider": results[0]["provider"] if results else "",
            "fixtures": results,
            "scenarios": sorted({r["scenario"] for r in results}),
            "counts": counts,
            "live_verified": [],
            "unsupported_features": sorted({
                fd["feature"] for r in results
                for fd in [r.get("feature_decision")]
                if isinstance(fd, Mapping) and fd.get("supported") is False
            }),
        }
    return _jsonable({
        "version": VERSION,
        "basis": "sanitized offline fixtures + dated documented catalog; no live hosted calls",
        "as_of": cutoff,
        "evidence_levels": list(EVIDENCE_LEVELS),
        "platforms": platforms_out,
        "summary": total_counts,
        "live_verified": [],
    })


def qualify_tier1_matrix(catalog: PolicyCatalog | None = None,
                        *, as_of: str | None = None) -> dict[str, Any]:
    """Qualify all five Tier 1 platforms using the built-in offline fixtures."""
    return qualify_platform_matrix(default_tier1_fixtures(), catalog, as_of=as_of)
