"""WP-9618 -- Hosted model capability and economic calibration policy.

Extends the local calibration surface (:mod:`pedacito.modelcard`) with the
hosted economics the v0.9.6 roadmap asks for:

* **Extended model cards** -- observed latency, throughput, rate limits,
  effective & economical context, tool reliability, reasoning cost, completion
  rate and cost per verified outcome. Every measurement carries an explicit
  provenance -- ``documented`` (provider docs / catalog baseline), ``observed``
  (an authorized WP-9611 receipt) or ``unknown``. There is NO guessing: a
  field without evidence stays ``unknown`` and recommendations say so. This
  module performs zero network I/O and never fabricates live probes; observed
  values only enter through :meth:`CapabilityStore.record_receipt` with a
  non-empty receipt id.
* **Task-based settings recommendations** -- questions, investigation,
  implementation, debugging, design, review, UI work and campaigns get
  evidence-backed settings (temperature, tool mode, context budget, reasoning
  budget, batch eligibility) with a confidence score and an explicit list of
  what remains unknown.
* **Six policy modes** with explanations of costs, allowed routes and
  trade-offs (:func:`mode_matrix`):

  1. ``economy``       -- cheapest eligible route; never claims savings from
                          unknown prices.
  2. ``balanced``      -- capability-vs-cost composite.
  3. ``performance``   -- capability-first, cost secondary.
  4. ``fixed_model``   -- pins BOTH model AND endpoint through retries,
                          delegation and compaction; offers optimizations
                          (prompt cache, batch, compaction) WITHOUT switching;
                          works with only ONE provider key; an unavailable pin
                          pauses instead of rerouting.
  5. ``hybrid``        -- local-first; hosted rescue inherits the WP-9613
                          consent model and is never silent (explicit consent +
                          preview required; revocation blocks).
  6. ``custom``        -- ordered user rules hook for WP-9621 (last satisfied
                          rule wins; rules can only narrow, never relax).

* **Hard invariant:** no mode, rule or manual override ever overrides
  ``local_only``, grants, deadlines, privacy boundaries or spend ceilings.
  :func:`resolve_route` enforces the constraints independently of the mode and
  re-checks the winner; a mode that cannot satisfy a constraint denies with a
  reason instead of weakening it. Stale recommendations (changed prices or
  model versions) are invalidated and show uncertainty rather than guessing.

Real enforcement at egress time remains with :mod:`pedacito.outbound_policy`
(SendGate) and :mod:`pedacito.policy` (PolicyEngine); this module is the
planning/calibration layer that feeds them and must never be treated as the
only gate.
"""

from __future__ import annotations

import json
import math
import statistics
import threading
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

VERSION = 1

# --------------------------------------------------------------------------
# Provenance vocabulary -- documented baseline vs observed receipts vs unknown
# --------------------------------------------------------------------------

PROVENANCE_DOCUMENTED = "documented"
PROVENANCE_OBSERVED = "observed"
PROVENANCE_UNKNOWN = "unknown"
PROVENANCES = (PROVENANCE_DOCUMENTED, PROVENANCE_OBSERVED, PROVENANCE_UNKNOWN)


class ModelPolicyError(ValueError):
    """A policy input violated a hard rule (fabricated evidence, unknown
    mode/task, missing receipt id, ...). Raises instead of guessing."""


def _finite_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    return n


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


@dataclass(frozen=True)
class Measurement:
    """One calibrated field with explicit provenance.

    ``provenance`` is one of ``documented`` / ``observed`` / ``unknown``.
    An ``unknown`` measurement NEVER carries a value (zero fabricated
    evidence); ``documented`` requires a source label and ``observed``
    requires a receipt id. ``estimated`` marks an observed value whose cost
    was an estimate (usage not reported by the provider).
    """

    value: float | None = None
    provenance: str = PROVENANCE_UNKNOWN
    unit: str = ""
    source: str = ""
    samples: int = 0
    estimated: bool = False
    as_of: str = ""

    @property
    def known(self) -> bool:
        return (self.value is not None
                and self.provenance in (PROVENANCE_DOCUMENTED,
                                        PROVENANCE_OBSERVED))

    def to_dict(self) -> dict:
        return {
            "value": self.value,
            "provenance": self.provenance,
            "unit": self.unit,
            "source": self.source,
            "samples": int(self.samples),
            "estimated": bool(self.estimated),
            "as_of": str(self.as_of),
        }

    @staticmethod
    def from_dict(raw: Any) -> "Measurement":
        if not isinstance(raw, dict):
            return Measurement()
        prov = _norm(raw.get("provenance"))
        if prov not in PROVENANCES:
            prov = PROVENANCE_UNKNOWN
        value = _finite_or_none(raw.get("value"))
        if prov == PROVENANCE_UNKNOWN:
            value = None
        samples = raw.get("samples")
        try:
            samples = max(0, int(samples))
        except (TypeError, ValueError):
            samples = 0
        return Measurement(
            value=value, provenance=prov,
            unit=str(raw.get("unit") or ""),
            source=str(raw.get("source") or ""),
            samples=samples,
            estimated=bool(raw.get("estimated")),
            as_of=str(raw.get("as_of") or ""))


def make_measurement(value: Any, provenance: Any, *, unit: str = "",
                     source: str = "", samples: int = 0,
                     estimated: bool = False,
                     as_of: str = "") -> Measurement:
    """Strict factory: refuses to pair a number with a missing provenance.

    * unknown provenance -> value is forced to ``None`` (never guess).
    * documented -> ``source`` (the doc/catalog label) is required.
    * observed  -> ``source`` (the receipt id) is required.
    * a promised value that is not a finite number degrades to unknown.
    """
    prov = _norm(provenance)
    if prov not in PROVENANCES:
        raise ModelPolicyError(
            f"unknown provenance {provenance!r}; expected one of "
            f"{PROVENANCES}")
    src = str(source or "").strip()
    if prov == PROVENANCE_UNKNOWN:
        return Measurement(value=None, provenance=PROVENANCE_UNKNOWN,
                           unit=str(unit or ""))
    num = _finite_or_none(value)
    if num is None:
        # Evidence was promised but is missing -> report unknown honestly.
        return Measurement(value=None, provenance=PROVENANCE_UNKNOWN,
                           unit=str(unit or ""), source=src)
    if not src:
        what = ("an observed measurement requires a receipt source"
                if prov == PROVENANCE_OBSERVED
                else "a documented measurement requires a source label")
        raise ModelPolicyError(what)
    if prov == PROVENANCE_OBSERVED and samples <= 0:
        samples = 1
    return Measurement(value=num, provenance=prov, unit=str(unit or ""),
                       source=src, samples=int(samples),
                       estimated=bool(estimated), as_of=str(as_of or ""))


UNKNOWN_MEASUREMENT = Measurement()

# --------------------------------------------------------------------------
# Extended capability card
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _FieldSpec:
    name: str
    unit: str
    kind: str  # "measurement" | "price" | "limit" | "context" | "score"


CARD_FIELDS: tuple[_FieldSpec, ...] = (
    _FieldSpec("latency_p50_s", "s", "measurement"),
    _FieldSpec("latency_p95_s", "s", "measurement"),
    _FieldSpec("throughput_toks_s", "toks/s", "measurement"),
    _FieldSpec("rate_limit_rpm", "req/min", "limit"),
    _FieldSpec("rate_limit_tpm", "toks/min", "limit"),
    _FieldSpec("context_effective_tokens", "tokens", "context"),
    _FieldSpec("context_economical_tokens", "tokens", "context"),
    _FieldSpec("tool_reliability", "score", "score"),
    _FieldSpec("reasoning_cost_toks", "tokens", "measurement"),
    _FieldSpec("completion_rate", "score", "score"),
    _FieldSpec("cost_per_verified_outcome_usd", "USD", "measurement"),
    _FieldSpec("price_input_per_mtok", "USD/Mtok", "price"),
    _FieldSpec("price_output_per_mtok", "USD/Mtok", "price"),
)
CARD_FIELD_NAMES: tuple[str, ...] = tuple(f.name for f in CARD_FIELDS)
_FIELD_UNIT = {f.name: f.unit for f in CARD_FIELDS}
PRICE_FIELDS = ("price_input_per_mtok", "price_output_per_mtok")


class CapabilityCard:
    """One ``endpoint|model`` extended model card.

    Mutable in-memory record; persist through :class:`CapabilityStore`.
    Documented baselines fill only unknown fields; observed receipts (with a
    receipt id) supersede documented values. Changed prices or model versions
    invalidate the card (``invalidated``) so recommendations stop trusting it.
    """

    MAX_SAMPLES = 64

    def __init__(self, endpoint: str, model: str, *,
                 model_version: str = "", price_version: str = "") -> None:
        self.endpoint = str(endpoint or "").strip()
        self.model = str(model or "").strip()
        self.model_version = str(model_version or "").strip()
        self.price_version = str(price_version or "").strip()
        self.fields: dict[str, Measurement] = {}
        self.samples: list[dict] = []
        self.updated_at: float = 0.0
        self.invalidated: str = ""

    @property
    def key(self) -> str:
        return f"{self.endpoint}|{self.model}"

    def get(self, name: str) -> Measurement:
        m = self.fields.get(name)
        return m if isinstance(m, Measurement) else UNKNOWN_MEASUREMENT

    def known(self, name: str) -> bool:
        return self.get(name).known

    def value(self, name: str) -> float | None:
        m = self.get(name)
        return m.value if m.known else None

    def provenance(self, name: str) -> str:
        m = self.get(name)
        return m.provenance if m.known else PROVENANCE_UNKNOWN

    def missing_fields(self) -> list[str]:
        return [n for n in CARD_FIELD_NAMES if not self.known(n)]

    def merge_documented(self, source: str,
                         values: Mapping[str, Any]) -> list[str]:
        """Fill ONLY unknown fields from a documented baseline. Never
        clobbers an observed value. Returns the field names filled."""
        src = str(source or "").strip()
        if not src:
            raise ModelPolicyError("documented merge requires a source label")
        filled: list[str] = []
        for name, value in (values or {}).items():
            if name not in _FIELD_UNIT:
                continue
            if self.known(name):
                continue            # observed/documented evidence stands
            m = make_measurement(value, PROVENANCE_DOCUMENTED,
                                 unit=_FIELD_UNIT[name], source=src)
            if m.value is None:
                continue
            self.fields[name] = m
            filled.append(name)
        if filled:
            self.updated_at = time.time()
        return filled

    def merge_observed(self, receipt_id: str, values: Mapping[str, Any], *,
                       estimated: bool = False) -> list[str]:
        """Record observed values from one receipt. Returns names updated."""
        rid = str(receipt_id or "").strip()
        if not rid:
            raise ModelPolicyError(
                "observed merge requires a non-empty receipt id")
        updated: list[str] = []
        for name, value in (values or {}).items():
            if name not in _FIELD_UNIT:
                continue
            prev = self.get(name)
            m = make_measurement(value, PROVENANCE_OBSERVED,
                                 unit=_FIELD_UNIT[name], source=rid,
                                 samples=max(1, prev.samples + 1),
                                 estimated=estimated)
            if m.value is None:
                continue
            self.fields[name] = m
            updated.append(name)
        if updated:
            self.updated_at = time.time()
        return updated

    def invalidate(self, reason: str) -> None:
        self.invalidated = str(reason or "invalidated").strip()

    def to_dict(self) -> dict:
        return {
            "endpoint": self.endpoint,
            "model": self.model,
            "model_version": self.model_version,
            "price_version": self.price_version,
            "fields": {k: m.to_dict() for k, m in self.fields.items()},
            "samples": list(self.samples),
            "updated_at": self.updated_at,
            "invalidated": self.invalidated,
        }

    @staticmethod
    def from_dict(raw: Any) -> "CapabilityCard | None":
        if not isinstance(raw, dict):
            return None
        endpoint = str(raw.get("endpoint") or "")
        model = str(raw.get("model") or "")
        if not endpoint or not model:
            return None
        card = CapabilityCard(endpoint, model,
                              model_version=str(raw.get("model_version") or ""),
                              price_version=str(raw.get("price_version") or ""))
        fields = raw.get("fields")
        if isinstance(fields, dict):
            card.fields = {str(k): Measurement.from_dict(v)
                           for k, v in fields.items() if k in _FIELD_UNIT}
        samples = raw.get("samples")
        if isinstance(samples, list):
            card.samples = [s for s in samples if isinstance(s, dict)][
                -CapabilityCard.MAX_SAMPLES:]
        try:
            card.updated_at = float(raw.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            card.updated_at = 0.0
        card.invalidated = str(raw.get("invalidated") or "")
        return card


def _pct(sorted_values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile of an already-sorted list (n >= 1)."""
    n = len(sorted_values)
    idx = max(0, min(n - 1, int(math.ceil(pct * n)) - 1))
    return sorted_values[idx]


def _recompute_derived(card: CapabilityCard) -> None:
    """Recompute receipt-derived fields from the stored samples. Fields with
    no evidence stay unknown -- never filled by guessing."""
    samples = card.samples
    lat = sorted(s["latency_s"] for s in samples
                 if isinstance(s.get("latency_s"), (int, float))
                 and s["latency_s"] > 0)
    if lat:
        card.fields["latency_p50_s"] = Measurement(
            value=statistics.median(lat), provenance=PROVENANCE_OBSERVED,
            unit="s", source="receipt-aggregate", samples=len(lat))
        if len(lat) >= 4:
            card.fields["latency_p95_s"] = Measurement(
                value=_pct(lat, 0.95), provenance=PROVENANCE_OBSERVED,
                unit="s", source="receipt-aggregate", samples=len(lat))
    thr = sorted(s["completion_tokens"] / s["latency_s"] for s in samples
                 if isinstance(s.get("completion_tokens"), (int, float))
                 and isinstance(s.get("latency_s"), (int, float))
                 and s["completion_tokens"] > 0 and s["latency_s"] > 0)
    if thr:
        card.fields["throughput_toks_s"] = Measurement(
            value=statistics.median(thr), provenance=PROVENANCE_OBSERVED,
            unit="toks/s", source="receipt-aggregate", samples=len(thr))
    tools = [bool(s["tool_ok"]) for s in samples if s.get("tool_ok") is not None]
    if tools:
        card.fields["tool_reliability"] = Measurement(
            value=sum(tools) / len(tools), provenance=PROVENANCE_OBSERVED,
            unit="score", source="receipt-aggregate", samples=len(tools))
    verified = [bool(s["verified"]) for s in samples
                if s.get("verified") is not None]
    if verified:
        card.fields["completion_rate"] = Measurement(
            value=sum(verified) / len(verified),
            provenance=PROVENANCE_OBSERVED, unit="score",
            source="receipt-aggregate", samples=len(verified))
    spend_known = all(isinstance(s.get("cost_usd"), (int, float))
                      for s in samples) and bool(samples)
    verified_count = sum(1 for s in samples if s.get("verified") is True)
    if spend_known and verified_count > 0:
        total = sum(float(s["cost_usd"]) for s in samples)
        any_estimated = any(bool(s.get("cost_estimated")) for s in samples)
        card.fields["cost_per_verified_outcome_usd"] = Measurement(
            value=total / verified_count, provenance=PROVENANCE_OBSERVED,
            unit="USD", source="receipt-aggregate", samples=len(samples),
            estimated=any_estimated)
    reasoning = sorted(float(s["reasoning_tokens"]) for s in samples
                       if isinstance(s.get("reasoning_tokens"), (int, float))
                       and s["reasoning_tokens"] >= 0)
    if reasoning:
        card.fields["reasoning_cost_toks"] = Measurement(
            value=statistics.median(reasoning),
            provenance=PROVENANCE_OBSERVED, unit="tokens",
            source="receipt-aggregate", samples=len(reasoning))


class CapabilityStore:
    """Persistent store of extended capability cards (JSON, atomic writes).

    * ``apply_documented`` merges a documented baseline (fills unknowns only).
    * ``record_receipt`` ingests ONE authorized receipt (WP-9611 shape) and
      requires a non-empty ``receipt_id`` -- observed evidence without a
      receipt is refused, so nothing can be fabricated as "observed".
    * ``on_price_change`` / ``on_model_version_change`` invalidate stale
      evidence: changed prices clear price fields; a changed model version
      clears every measurement (behaviour may differ entirely).
    """

    STORE_NAME = "model_capability_store.json"

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._cards: dict[str, CapabilityCard] = {}
        self._loaded = False

    @staticmethod
    def default_path() -> Path:
        from .config.paths import user_config_dir
        return user_config_dir() / CapabilityStore.STORE_NAME

    def _resolve_path(self) -> Path:
        return self._path if self._path is not None else self.default_path()

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = json.loads(self._resolve_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        cards = raw.get("cards") if isinstance(raw, dict) else None
        if not isinstance(cards, dict):
            return
        for key, body in cards.items():
            card = CapabilityCard.from_dict(body)
            if card is not None:
                self._cards[card.key] = card

    def _persist(self) -> None:
        from . import fileio
        path = self._resolve_path()
        payload = {"version": VERSION,
                   "cards": {k: c.to_dict() for k, c in self._cards.items()}}
        path.parent.mkdir(parents=True, exist_ok=True)
        fileio.write_bytes(path, json.dumps(payload, indent=1).encode("utf-8"))

    def card_for(self, endpoint: str, model: str) -> CapabilityCard | None:
        with self._lock:
            self._ensure_loaded()
            return self._cards.get(
                f"{str(endpoint or '').strip()}|{str(model or '').strip()}")

    def apply_documented(self, endpoint: str, model: str, source: str,
                         values: Mapping[str, Any], *,
                         model_version: str = "",
                         price_version: str = "",
                         ) -> CapabilityCard:
        with self._lock:
            self._ensure_loaded()
            key = f"{str(endpoint).strip()}|{str(model).strip()}"
            card = self._cards.get(key)
            if card is None:
                card = CapabilityCard(endpoint, model)
                self._cards[key] = card
            if model_version and not card.model_version:
                card.model_version = str(model_version).strip()
            if price_version and not card.price_version:
                card.price_version = str(price_version).strip()
            card.merge_documented(source, values)
            # Re-documenting at the versions the card already carries can lift
            # a price-change invalidation; a model-version change always keeps
            # its full invalidation until receipts re-establish evidence.
            if (card.invalidated == "price_version_changed"
                    and price_version and card.price_version == price_version):
                card.invalidated = ""
            self._persist()
            return card

    def record_receipt(self, receipt: Mapping[str, Any]) -> CapabilityCard | None:
        """Ingest one WP-9611-style settled receipt.

        Required: ``receipt_id`` (non-empty) plus ``endpoint`` and ``model``.
        Optional: ``latency_s``, ``prompt_tokens``, ``completion_tokens``,
        ``reasoning_tokens``, ``actual_usd``, ``estimated_usd``,
        ``usage_reported``, ``tool_ok``, ``verified``, ``ts``.
        """
        if not isinstance(receipt, Mapping):
            raise ModelPolicyError("receipt must be a mapping")
        rid = str(receipt.get("receipt_id") or "").strip()
        if not rid:
            raise ModelPolicyError(
                "receipt requires a non-empty receipt_id: observed evidence "
                "must be traceable to an authorized receipt")
        endpoint = str(receipt.get("endpoint") or "").strip()
        model = str(receipt.get("model") or "").strip()
        if not endpoint or not model:
            raise ModelPolicyError("receipt must identify endpoint and model")
        with self._lock:
            self._ensure_loaded()
            key = f"{endpoint}|{model}"
            card = self._cards.get(key)
            if card is None:
                card = CapabilityCard(endpoint, model)
                self._cards[key] = card
            actual = _finite_or_none(receipt.get("actual_usd"))
            estimated = _finite_or_none(receipt.get("estimated_usd"))
            usage_reported = bool(receipt.get("usage_reported"))
            if usage_reported and actual is not None:
                cost, cost_estimated = actual, False
            elif estimated is not None:
                cost, cost_estimated = estimated, True
            else:
                cost, cost_estimated = None, False
            sample: dict[str, Any] = {"receipt_id": rid,
                                      "ts": float(receipt.get("ts") or time.time())}
            for src_key, dst_key in (("latency_s", "latency_s"),
                                     ("prompt_tokens", "prompt_tokens"),
                                     ("completion_tokens", "completion_tokens"),
                                     ("reasoning_tokens", "reasoning_tokens")):
                num = _finite_or_none(receipt.get(src_key))
                if num is not None and num >= 0:
                    sample[dst_key] = num
            if receipt.get("tool_ok") is not None:
                sample["tool_ok"] = bool(receipt["tool_ok"])
            if receipt.get("verified") is not None:
                sample["verified"] = bool(receipt["verified"])
            if cost is not None:
                sample["cost_usd"] = cost
                sample["cost_estimated"] = cost_estimated
            card.samples.append(sample)
            if len(card.samples) > CapabilityCard.MAX_SAMPLES:
                del card.samples[:-CapabilityCard.MAX_SAMPLES]
            _recompute_derived(card)
            card.updated_at = time.time()
            self._persist()
            return card

    def on_price_change(self, endpoint: str, model: str,
                        new_price_version: str) -> bool:
        """Changed prices invalidate price evidence and stale recommendations."""
        with self._lock:
            self._ensure_loaded()
            card = self._cards.get(
                f"{str(endpoint).strip()}|{str(model).strip()}")
            if card is None:
                return False
            for name in PRICE_FIELDS:
                card.fields.pop(name, None)
            card.price_version = str(new_price_version or "").strip()
            card.invalidate("price_version_changed")
            card.updated_at = time.time()
            self._persist()
            return True

    def on_model_version_change(self, endpoint: str, model: str,
                                new_model_version: str) -> bool:
        """A new model version may behave entirely differently: every
        measurement is cleared and the card is invalidated."""
        with self._lock:
            self._ensure_loaded()
            card = self._cards.get(
                f"{str(endpoint).strip()}|{str(model).strip()}")
            if card is None:
                return False
            card.fields = {}
            card.samples = []
            card.model_version = str(new_model_version or "").strip()
            card.invalidate("model_version_changed")
            card.updated_at = time.time()
            self._persist()
            return True


# --------------------------------------------------------------------------
# Routes, constraints, pins, consent, custom rules
# --------------------------------------------------------------------------


def _endpoint_is_local(endpoint: str, provider: str = "") -> bool:
    try:
        from .config import _endpoint_is_local as _is_local
        return bool(_is_local(endpoint, provider))
    except Exception:
        return False


def _normalize_route_ref(ref: str) -> str:
    """Normalize an ``endpoint|model`` reference by stripping trailing slashes."""
    text = str(ref or "").strip()
    if "|" in text:
        ep, _, model = text.partition("|")
        return f"{ep.strip().rstrip('/')}|{model.strip()}"
    return text


@dataclass(frozen=True)
class Route:
    """One candidate model/endpoint route.

    ``local`` is derived from the endpoint when not given explicitly. Prices
    are documented list prices (USD per Mtok); ``None`` means UNKNOWN -- the
    mode ranking must say so instead of assuming a price. ``allowed_categories``
    lists the data categories this route is permitted to receive (empty =
    unknown, which fails closed under privacy constraints).
    """

    provider: str
    endpoint: str
    model: str
    local: bool | None = None
    available: bool = True
    price_input_per_mtok: float | None = None
    price_output_per_mtok: float | None = None
    max_output_tokens: int | None = None
    latency_p95_s: float | None = None
    allowed_categories: frozenset[str] = frozenset()
    credential_id: str = ""
    # Capability/rate-card evidence attached by the config route builder.
    # Unknown fields stay None / empty -- never fabricated.
    price_version: str = ""
    model_version: str = ""
    rate_limit_rpm: float | None = None
    rate_limit_tpm: float | None = None
    capability_fields: tuple[str, ...] = ()
    capability_stale: tuple[str, ...] = ()
    card_price_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.local is None:
            object.__setattr__(self, "local",
                               _endpoint_is_local(str(self.endpoint or "")))
        object.__setattr__(self, "allowed_categories",
                           frozenset(str(c) for c in (self.allowed_categories or ())))

    @property
    def key(self) -> str:
        return f"{self.endpoint}|{self.model}"

    @property
    def price_known(self) -> bool:
        return (self.price_input_per_mtok is not None
                and self.price_output_per_mtok is not None)

    def estimate_cost_usd(self, input_tokens: int | None = None,
                          output_tokens: int | None = None) -> float | None:
        """Bounded cost estimate for one call, or ``None`` when the cost is
        unknown/unbounded (missing price, or a token count neither given nor
        capped by ``max_output_tokens``)."""
        if self.local:
            return 0.0
        if not self.price_known:
            return None
        out = output_tokens
        if out is None:
            out = self.max_output_tokens
        if out is None:
            return None
        in_tok = int(input_tokens or 0)
        return (in_tok / 1_000_000.0 * float(self.price_input_per_mtok)
                + float(out) / 1_000_000.0 * float(self.price_output_per_mtok))

    def ranking_cost(self, input_tokens: int | None = None,
                     output_tokens: int | None = None) -> float | None:
        """Comparable cost for ranking; ``None`` when the price is unknown.

        Local routes cost $0. With token counts the bounded estimate is used;
        without them the sum of the documented per-Mtok prices is a crude but
        deterministic proxy. Unknown prices never rank as free.
        """
        if self.local:
            return 0.0
        if not self.price_known:
            return None
        est = self.estimate_cost_usd(input_tokens, output_tokens)
        if est is not None:
            return est
        return (float(self.price_input_per_mtok)
                + float(self.price_output_per_mtok))


@dataclass(frozen=True)
class PolicyConstraints:
    """The hard boundaries every mode must respect (never overridden).

    * ``local_only`` / ``offline``: absolute egress boundary.
    * ``spend_cap_usd`` + ``spent_usd``: hard ceiling; unbounded or unknown
      cost under a cap is refused (no unbounded paid work under strict limits).
    * ``deadline_s``: a route whose known p95 latency exceeds it is skipped.
    * ``granted_providers``: hosted providers carrying an explicit grant.
      ``None`` means this layer does not enforce grants (the caller's
      PolicyEngine does); a mode can NEVER add a grant itself.
    * ``privacy_locked``: data categories that must not leave the local
      boundary; hosted routes fail closed when their categories are unknown.
    """

    local_only: bool = False
    offline: bool = False
    spend_cap_usd: float | None = None
    spent_usd: float = 0.0
    deadline_s: float | None = None
    granted_providers: frozenset[str] | None = None
    privacy_locked: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "local_only", bool(self.local_only))
        object.__setattr__(self, "offline", bool(self.offline))
        cap = self.spend_cap_usd
        if cap is not None:
            cap_num = _finite_or_none(cap)
            if cap_num is None or cap_num < 0:
                cap = None
        object.__setattr__(self, "spend_cap_usd", cap)
        spent = _finite_or_none(self.spent_usd)
        object.__setattr__(self, "spent_usd", max(0.0, spent or 0.0))
        dl = self.deadline_s
        object.__setattr__(self, "deadline_s",
                           _finite_or_none(dl) if dl is not None else None)
        if self.granted_providers is not None:
            object.__setattr__(
                self, "granted_providers",
                frozenset(str(p) for p in self.granted_providers))
        object.__setattr__(
            self, "privacy_locked",
            frozenset(str(c) for c in (self.privacy_locked or ())))

    @property
    def local_only_effective(self) -> bool:
        return bool(self.local_only or self.offline)


@dataclass(frozen=True)
class FixedModelPin:
    """Pins BOTH model AND endpoint through retries, delegation and
    compaction. Optimizations are offered WITHOUT switching, and the pin needs
    only ONE provider credential."""

    route: Route
    credential_id: str = ""
    optimizations: tuple[str, ...] = (
        "prompt_cache",
        "batch_when_latency_tolerant",
        "context_compaction",
    )

    def retry_target(self, attempt: int = 1) -> Route:
        """Retries always hit the pinned route -- never a fallback."""
        return self.route

    def delegation_target(self, subtask: str = "") -> Route:
        """Delegated workers inherit the pin -- children cannot reroute."""
        return self.route

    def credentials_needed(self) -> tuple[str, ...]:
        """Exactly one provider key is required for the whole session."""
        cid = str(self.credential_id or self.route.credential_id or "").strip()
        return (cid,) if cid else ()


@dataclass(frozen=True)
class HybridConsent:
    """WP-9613 scoped hybrid-assistance consent (planning-layer mirror).

    The authoritative grant/redemption lives in
    :mod:`pedacito.outbound_policy` (ConsentStore/SendGate); this record lets
    the routing layer refuse hosted hops BEFORE any preview is shown.
    """

    provider: str = ""
    channel: str = "hybrid"
    granted: bool = False
    revoked: bool = False
    expires_at: float | None = None

    def active(self, now: float | None = None) -> bool:
        now = float(time.time() if now is None else now)
        if not self.granted or self.revoked:
            return False
        if self.expires_at is not None and float(self.expires_at) <= now:
            return False
        return True

    def status(self, now: float | None = None) -> str:
        now = float(time.time() if now is None else now)
        if self.revoked:
            return "revoked"
        if not self.granted:
            return "missing"
        if self.expires_at is not None and float(self.expires_at) <= now:
            return "expired"
        return "active"


def consent_from_cfg(cfg: Any) -> HybridConsent | None:
    """Inherit the WP-9613 consent flags already on a config object (same keys
    :func:`pedacito.adaptive_context.hosted_consent` reads). Returns ``None``
    when no consent field exists -- absence is NOT consent."""
    if cfg is None:
        return None
    granted = False
    seen = False
    for key in ("hybrid_consent", "hybrid_assist_consent",
                "hybrid_assistance_consent"):
        val = getattr(cfg, key, None)
        if val is not None:
            seen = True
            granted = bool(val)
    if not seen:
        return None
    revoked = bool(getattr(cfg, "hybrid_consent_revoked", False))
    provider = str(getattr(cfg, "hybrid_consent_provider", "") or "")
    return HybridConsent(provider=provider, granted=granted, revoked=revoked)


@dataclass(frozen=True)
class CustomRule:
    """One ordered user rule for the WP-9621 cutover hook.

    ``when`` predicates (all must hold): ``min_input_tokens``,
    ``min_cumulative_spend_usd``, ``task_type``, ``route_unavailable``,
    ``route_available``. ``route`` is the target stage; ``None`` means "keep
    the current stage". The LAST satisfied rule wins (later satisfied rules
    take precedence). Unknown predicates never fire (fail-safe). Rules can
    only narrow routing within :class:`PolicyConstraints` -- they never relax
    them.
    """

    when: Mapping[str, Any] = field(default_factory=dict)
    route: Route | None = None
    name: str = ""

    def matches(self, ctx: Mapping[str, Any], *,
                routes: Sequence[Route] = ()) -> bool:
        when = self.when if isinstance(self.when, Mapping) else {}
        if not when:
            return False
        available = {r.key for r in routes if r.available}
        for pred, val in when.items():
            pred = str(pred or "")
            if pred == "min_input_tokens":
                got = ctx.get("input_tokens")
                if not isinstance(got, (int, float)) or got < float(val):
                    return False
            elif pred == "min_cumulative_spend_usd":
                got = ctx.get("spent_usd")
                if not isinstance(got, (int, float)) or got < float(val):
                    return False
            elif pred == "task_type":
                if _norm(ctx.get("task_type")) != _norm(val):
                    return False
            elif pred == "route_unavailable":
                if str(val) in available:
                    return False
            elif pred == "route_available":
                if str(val) not in available:
                    return False
            else:
                return False
        return True


def _coerce_rules(rules: Iterable[Any] | None) -> list[CustomRule]:
    out: list[CustomRule] = []
    for item in rules or ():
        if isinstance(item, CustomRule):
            out.append(item)
        elif isinstance(item, Mapping):
            route = item.get("route")
            if route is not None and not isinstance(route, Route):
                raise ModelPolicyError("custom rule route must be a Route")
            when = item.get("when")
            if not isinstance(when, Mapping):
                raise ModelPolicyError("custom rule 'when' must be a mapping")
            out.append(CustomRule(when=dict(when), route=route,
                                  name=str(item.get("name") or "")))
        else:
            raise ModelPolicyError("custom rules must be CustomRule or mapping")
    return out


# --------------------------------------------------------------------------
# Policy modes and their explanations
# --------------------------------------------------------------------------

POLICY_MODES: tuple[str, ...] = (
    "economy", "balanced", "performance", "fixed_model", "hybrid", "custom",
)

_MODE_SPEC_TEXT: dict[str, dict[str, Any]] = {
    "economy": {
        "label": "Economy",
        "cost_posture": ("Minimize metered cost per call: cheapest eligible "
                         "route first, local routes cost $0. Routes with an "
                         "unknown price never count as savings."),
        "allowed_routes": ("Local always. Hosted only when its documented "
                           "price is known and the spend ceiling allows it; "
                           "grants, privacy and deadlines still gate every "
                           "hosted hop."),
        "tradeoffs": ("May pick slower or less capable models; completion "
                      "rate can drop. Unknown prices/capabilities are shown "
                      "as uncertainty, never assumed cheap or good."),
        "requires": (),
    },
    "balanced": {
        "label": "Balanced",
        "cost_posture": ("Composite of measured capability and cost: prefers "
                         "routes with known completion/tool evidence and "
                         "penalizes cost moderately."),
        "allowed_routes": ("Same eligibility gates as Economy (local-only, "
                           "grants, privacy, spend ceiling, deadline); among "
                           "eligible routes the composite score decides."),
        "tradeoffs": ("Middle ground on both axes; unknown capability ranks "
                      "last with an uncertainty note rather than being "
                      "guessed."),
        "requires": (),
    },
    "performance": {
        "label": "Performance",
        "cost_posture": ("Capability-first: highest measured completion/tool "
                         "reliability wins; cost is a tie-breaker, not a "
                         "veto (unless a hard ceiling refuses a route)."),
        "allowed_routes": ("Same eligibility gates as Economy; capability "
                           "ranking decides among eligible routes."),
        "tradeoffs": ("Higher spend and latency variance. Models without "
                      "measurements rank last and say so."),
        "requires": (),
    },
    "fixed_model": {
        "label": "Fixed model",
        "cost_posture": ("Pays the pinned provider's price with NO "
                         "cross-provider arbitrage; savings come only from "
                         "optimizations (prompt cache, batch when "
                         "latency-tolerant, context compaction)."),
        "allowed_routes": ("EXACTLY the pinned model AND endpoint, through "
                           "retries, delegation and compaction. An unavailable "
                           "pin pauses with a reason -- it never switches to "
                           "another route or provider. Works with only ONE "
                           "provider key; no other credential is consulted."),
        "tradeoffs": ("No fallback when the pin degrades (by design); "
                      "optimizations are offered WITHOUT switching. Predictable "
                      "billing and behavior at the cost of resilience."),
        "requires": ("an explicit FixedModelPin (model + endpoint)"),
    },
    "hybrid": {
        "label": "Hybrid",
        "cost_posture": ("Local-first: default work stays local ($0 egress). "
                         "Hosted rescue is considered only after a demonstrated "
                         "blocker and only within the consented scope."),
        "allowed_routes": ("Local always eligible. Hosted ONLY with an active "
                           "WP-9613 consent, scoped per provider, and every "
                           "hosted hop requires a preview (exact context, "
                           "route, max cost) plus approval -- never silent. "
                           "Revoked or expired consent blocks hosted hops."),
        "tradeoffs": ("Coordination overhead and a consent lifecycle to "
                      "maintain; data leaves the local boundary only inside "
                      "consented, previewed scope."),
        "requires": ("explicit WP-9613 consent for any hosted hop "
                     "(HybridConsent / cfg consent flags)"),
    },
    "custom": {
        "label": "Custom",
        "cost_posture": ("User-defined cost/quality cutovers: ordered rules "
                         "move the session between approved stages (e.g. on "
                         "input-token or cumulative-spend thresholds). The "
                         "last satisfied rule wins; no dummy calls to "
                         "intermediate models."),
        "allowed_routes": ("Only routes inside the authorized candidate set "
                           "and inside PolicyConstraints; rules can narrow "
                           "routing but NEVER relax local-only, grants, "
                           "privacy, deadlines or spend ceilings. This is the "
                           "WP-9621 ordered-rules hook."),
        "tradeoffs": ("User-managed complexity; every rule change needs "
                      "re-authorization inside existing grants. Without "
                      "matching rules the current stage is kept."),
        "requires": ("an ordered list of CustomRule entries (WP-9621 hook)"),
    },
}

HARD_INVARIANTS: tuple[str, ...] = (
    "no mode overrides local_only",
    "no mode overrides grants",
    "no mode overrides deadlines",
    "no mode overrides privacy boundaries",
    "no mode overrides spend ceilings",
)


def mode_matrix() -> dict[str, dict]:
    """The six-mode matrix: costs, allowed routes and trade-offs for every
    mode, plus the hard invariants that apply to all of them."""
    out: dict[str, dict] = {}
    for mode in POLICY_MODES:
        spec = dict(_MODE_SPEC_TEXT[mode])
        spec["mode"] = mode
        spec["invariants"] = list(HARD_INVARIANTS)
        out[mode] = spec
    return out


def explain_mode(mode: str) -> dict:
    mode = _norm(mode)
    if mode not in POLICY_MODES:
        raise ModelPolicyError(
            f"unknown policy mode {mode!r}; expected one of {POLICY_MODES}")
    spec = dict(_MODE_SPEC_TEXT[mode])
    spec["mode"] = mode
    spec["invariants"] = list(HARD_INVARIANTS)
    return spec


# --------------------------------------------------------------------------
# Route decisions
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RouteDecision:
    mode: str
    route: Route | None
    allowed: bool
    reasons: tuple[str, ...] = ()
    optimization_hints: tuple[str, ...] = ()
    explanation: str = ""
    needs_consent: bool = False
    preview_required: bool = False
    uncertainty: tuple[str, ...] = ()
    # WP-9306: the immutable ``wp9306.decision.v1`` record when the economy
    # ranking path ran; ``None`` for every other mode and for direct public
    # calls without evidence (additive field, legacy-compatible).
    economy: Any = None

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "route": self.route.key if self.route is not None else None,
            "allowed": bool(self.allowed),
            "reasons": list(self.reasons),
            "optimization_hints": list(self.optimization_hints),
            "explanation": self.explanation,
            "needs_consent": bool(self.needs_consent),
            "preview_required": bool(self.preview_required),
            "uncertainty": list(self.uncertainty),
        }


def _route_eligibility(route: Route, *, constraints: PolicyConstraints,
                       expected_input_tokens: int | None,
                       expected_output_tokens: int | None) -> tuple[str, ...]:
    """Hard-constraint reasons for one route (empty tuple = eligible).

    Applied identically to every mode: a route that fails here is ineligible
    no matter what the mode, a rule or a manual override wants.
    """
    reasons: list[str] = []
    if not route.available:
        reasons.append("route_unavailable")
    if (constraints.deadline_s is not None
            and route.latency_p95_s is not None
            and float(route.latency_p95_s) > float(constraints.deadline_s)):
        reasons.append("deadline_too_tight")
    if not route.local:
        if constraints.local_only_effective:
            reasons.append("local_only")
        if (constraints.granted_providers is not None
                and route.provider not in constraints.granted_providers):
            reasons.append("grant_missing")
        if constraints.privacy_locked:
            if not route.allowed_categories:
                reasons.append("privacy_unknown")
            elif route.allowed_categories & constraints.privacy_locked:
                reasons.append("privacy_boundary")
        if constraints.spend_cap_usd is not None:
            est = route.estimate_cost_usd(expected_input_tokens,
                                          expected_output_tokens)
            if est is None:
                if not route.price_known:
                    reasons.append("price_unknown_under_cap")
                else:
                    reasons.append("cost_unbounded_under_cap")
            elif constraints.spent_usd + est > constraints.spend_cap_usd:
                reasons.append("spend_cap")
    return tuple(reasons)


def _capability_score(card: CapabilityCard | None) -> float | None:
    """Measured capability composite, or None when nothing is measured."""
    if card is None:
        return None
    score = 0.0
    known = 0
    comp = card.value("completion_rate")
    tool = card.value("tool_reliability")
    thr = card.value("throughput_toks_s")
    if comp is not None:
        score += 2.0 * comp
        known += 1
    if tool is not None:
        score += tool
        known += 1
    if thr is not None:
        score += min(thr / 100.0, 1.0) * 0.5
        known += 1
    return score if known else None


def _card_stale_reasons(route: Route,
                        card: CapabilityCard | None) -> tuple[str, ...]:
    """Return staleness reasons when ``card`` is invalidated or mismatched
    against ``route``'s price_version/model_version (or route is flagged stale)."""
    reasons: list[str] = list(route.capability_stale or ())
    if card is not None:
        if card.invalidated:
            reasons.append(f"capability card invalidated: {card.invalidated}")
        if route.price_version and card.price_version \
                and route.price_version != card.price_version:
            reasons.append("capability card price_version_changed")
        if route.model_version and card.model_version \
                and route.model_version != card.model_version:
            reasons.append("capability card model_version_changed")
    return tuple(dict.fromkeys(reasons))


def _fixed_optimization_hints(pinned: FixedModelPin,
                              store: CapabilityStore | None,
                              task_type: str) -> tuple[str, ...]:
    hints = list(pinned.optimizations)
    if store is not None and _norm(task_type) == "campaign":
        card = store.card_for(pinned.route.endpoint, pinned.route.model)
        if card is not None and not _card_stale_reasons(pinned.route, card) \
                and card.value("latency_p50_s") is not None:
            hints.append("batch_for_latency_tolerant_campaign")
    return tuple(dict.fromkeys(hints))


def resolve_route(
    mode: str,
    *,
    routes: Sequence[Route],
    constraints: PolicyConstraints | None = None,
    pinned: FixedModelPin | None = None,
    consent: HybridConsent | None = None,
    custom_rules: Iterable[Any] | None = None,
    current: Route | None = None,
    task_type: str = "",
    expected_input_tokens: int | None = None,
    expected_output_tokens: int | None = None,
    override_route: Route | None = None,
    explicit_route: Route | None = None,
    store: CapabilityStore | None = None,
    now: float | None = None,
    economy: Any = None,
) -> RouteDecision:
    """Resolve one routing decision under a policy mode.

    The mode picks among routes that already satisfy the hard constraints;
    the constraints themselves are enforced here independently of the mode and
    re-checked for the winner. A decision never widens ``local_only``, grants,
    deadlines, privacy or spend ceilings.
    """
    mode = _norm(mode)
    if mode not in POLICY_MODES:
        raise ModelPolicyError(
            f"unknown policy mode {mode!r}; expected one of {POLICY_MODES}")
    constraints = (constraints if isinstance(constraints, PolicyConstraints)
                   else PolicyConstraints())
    now = float(time.time() if now is None else now)

    def _validated_prices(route: Route) -> Route:
        # Configured prices remain authoritative. A cached card quote must
        # still have live evidence at selection time, including under a cap.
        if not route.card_price_fields:
            return route
        card = store.card_for(route.endpoint, route.model) if store else None
        stale = _card_stale_reasons(route, card)
        prices = {key: card.value(key) if card and not stale else None
                  for key in route.card_price_fields}
        return replace(route, capability_stale=stale, **prices)

    cand: list[Route] = []
    seen: set[str] = set()
    for r in routes or ():
        if isinstance(r, Route) and r.key not in seen:
            seen.add(r.key)
            cand.append(_validated_prices(r))
    if current is not None:
        current = _validated_prices(current)
    eligibility: dict[str, tuple[str, ...]] = {}
    for r in cand:
        eligibility[r.key] = _route_eligibility(
            r, constraints=constraints,
            expected_input_tokens=expected_input_tokens,
            expected_output_tokens=expected_output_tokens)
    eligible = [r for r in cand if not eligibility[r.key]]

    def _deny(route: Route | None, reasons: Iterable[str], *,
              hints: Iterable[str] = (), explanation: str = "",
              **kw) -> RouteDecision:
        return RouteDecision(mode=mode, route=route, allowed=False,
                             reasons=tuple(dict.fromkeys(reasons)),
                             optimization_hints=tuple(hints),
                             explanation=explanation, **kw)

    def _elig_for(route: Route | None) -> tuple[str, ...]:
        if route is None:
            return ()
        # A pin/rule/override may be a different snapshot of the same key.
        # Both that snapshot and the candidate must pass the hard constraints.
        own = _route_eligibility(route, constraints=constraints,
                                 expected_input_tokens=expected_input_tokens,
                                 expected_output_tokens=expected_output_tokens)
        return tuple(dict.fromkeys(eligibility.get(route.key, ()) + own))

    def _economy_pinned_decision() -> RouteDecision:
        """WP-9306 precedence item 2: a configured pin beats economy routing
        and any explicit-profile selection; an ineligible pin fails closed."""
        target = _validated_prices(pinned.route)
        reasons = _elig_for(target)
        if reasons:
            return _deny(None, reasons + ("explicit_pin_unavailable",),
                         explanation=("explicit model pin is unavailable "
                                      "under the hard constraints; economy "
                                      "comparison fails closed instead of "
                                      "rerouting"))
        return RouteDecision(
            mode=mode, route=target, allowed=True,
            reasons=("explicit_pin",),
            explanation="explicit model pin wins over economy comparison")

    # -- manual override: wins over mode ranking, never over constraints ----
    if override_route is not None:
        if not isinstance(override_route, Route):
            raise ModelPolicyError("override_route must be a Route")
        override_route = _validated_prices(override_route)
        reasons = _elig_for(override_route)
        if reasons:
            return _deny(
                None, reasons + ("manual_override_refused",),
                explanation=("manual override refused: hard invariants "
                             "(local-only, grants, privacy, spend ceiling, "
                             "deadline) are never overridden by a mode or a "
                             "manual choice"))
        if mode != "hybrid" or override_route.local:
            return RouteDecision(
                mode=mode, route=override_route, allowed=True,
                reasons=("manual_override",),
                explanation="manual override applied; hard invariants still enforced")
        # The operator selected a hosted candidate, but must still pass
        # the same scoped consent and preview as every other hybrid hop.
        eligible = [override_route]

    # -- Fixed model ---------------------------------------------------------
    if mode == "fixed_model":
        if pinned is None:
            return _deny(None, ("fixed_model_requires_pin",),
                         explanation=("fixed-model mode requires an explicit "
                                      "model+endpoint pin"))
        target = _validated_prices(pinned.route)
        reasons = _elig_for(target)
        hints = _fixed_optimization_hints(pinned, store, task_type)
        if reasons:
            extra = (("pinned_route_unavailable",)
                     if "route_unavailable" in reasons else ())
            return _deny(None, reasons + extra, hints=hints,
                         explanation=("pinned route unavailable; fixed model "
                                      "never switches to another route or "
                                      "provider -- optimizations are offered "
                                      "without switching"))
        return RouteDecision(
            mode=mode, route=target, allowed=True,
            reasons=("fixed_model_pinned",), optimization_hints=hints,
            explanation=("model and endpoint pinned through retries, "
                         "delegation and compaction; one provider key suffices"))

    # WP-9306 precedence item 2: in economy mode a configured pin must win
    # BEFORE an explicit profile selection can be honored. Without this gate
    # the explicit branch below bypassed the economy pin contract entirely.
    if (mode == "economy" and pinned is not None
            and explicit_route is not None and override_route is None):
        return _economy_pinned_decision()

    # -- Explicit concrete profile selection -----------------------------------
    # A user-selected profile (CLI --profile, PEDACITO_PROFILE, GUI profile
    # switcher, TUI /profile) is authoritative ahead of mode ranking, but only
    # after a manual override, a fixed-model pin, and the economy pin gate,
    # and never above the hard invariants. In hybrid mode a selected hosted
    # profile still requires the same scoped WP-9613 consent/preview as any
    # other hosted hop.
    if explicit_route is not None and override_route is None:
        target = _validated_prices(explicit_route)
        # Evaluate the explicit profile's OWN route snapshot. The candidate
        # map may hold a different profile with the same endpoint|model key
        # (e.g. gated unavailable or differently priced); that duplicate must
        # not deny or hijack the explicitly selected profile.
        reasons = _route_eligibility(
            target, constraints=constraints,
            expected_input_tokens=expected_input_tokens,
            expected_output_tokens=expected_output_tokens)
        if reasons:
            return _deny(
                None, reasons + ("explicit_profile_refused",),
                explanation=("explicit profile refused: hard invariants "
                             "(local-only, grants, privacy, spend ceiling, "
                             "deadline) still win over a profile selection"))
        if mode == "hybrid" and not target.local:
            status = (consent.status(now)
                      if isinstance(consent, HybridConsent) else "missing")
            if status != "active":
                reason = ("consent_revoked" if status == "revoked"
                          else "consent_missing")
                return _deny(
                    None, (reason,), needs_consent=True,
                    preview_required=True,
                    explanation=(f"hosted explicit profile blocked: WP-9613 "
                                 f"consent {status}; hybrid never switches "
                                 f"silently"))
            if consent.provider and target.provider != consent.provider:
                return _deny(
                    None, ("consent_provider_mismatch",),
                    needs_consent=True, preview_required=True,
                    explanation="consent is scoped to another provider")
            return RouteDecision(
                mode=mode, route=target, allowed=True,
                reasons=("explicit_profile", "hybrid_consent_active"),
                needs_consent=True, preview_required=True,
                explanation=("explicit hosted profile allowed only after a "
                             "preview of the exact context, route and maximum "
                             "cost; never silent"))
        return RouteDecision(
            mode=mode, route=target, allowed=True,
            reasons=("explicit_profile",),
            explanation=("explicit profile selection honored; hard invariants "
                         "still enforced"))

    # -- Hybrid (WP-9613 consent, never silent) -------------------------------
    if mode == "hybrid":
        local_ok = [r for r in eligible if r.local]
        if local_ok:
            return RouteDecision(
                mode=mode, route=local_ok[0], allowed=True,
                reasons=("local_default",), needs_consent=False,
                preview_required=False,
                explanation=("hybrid runs local by default; hosted assistance "
                             "is only considered with explicit WP-9613 consent"))
        hosted = [r for r in eligible if not r.local]
        hosted_reasons = tuple(dict.fromkeys(
            reason for r in cand if not r.local
            for reason in eligibility.get(r.key, ())))
        if not hosted:
            all_reasons = tuple(dict.fromkeys(
                x for r in cand for x in eligibility.get(r.key, ())))
            return _deny(None, all_reasons or ("no_eligible_route",),
                         needs_consent=True, preview_required=True,
                         explanation=("no eligible route; hosted rescue "
                                      "requires explicit WP-9613 consent and "
                                      "is never silent"))
        status = consent.status(now) if isinstance(consent, HybridConsent) \
            else "missing"
        if status != "active":
            reason = ("consent_revoked" if status == "revoked"
                      else "consent_missing")
            return _deny(None, (reason,) + hosted_reasons,
                         needs_consent=True, preview_required=True,
                         explanation=(f"hosted rescue blocked: WP-9613 "
                                      f"consent {status}; hybrid never "
                                      f"switches silently"))
        target = hosted[0]
        if consent.provider and target.provider != consent.provider:
            return _deny(None, ("consent_provider_mismatch",)
                         + _elig_for(target),
                         needs_consent=True, preview_required=True,
                         explanation="consent is scoped to another provider")
        return RouteDecision(
            mode=mode, route=target, allowed=True,
            reasons=(("manual_override", "hybrid_consent_active") if override_route
                     else ("hybrid_consent_active",)), needs_consent=True,
            preview_required=True,
            explanation=("hosted hop allowed only after a preview of the "
                         "exact context, route and maximum cost; never silent"))

    # -- Custom (WP-9621 ordered-rules hook) ----------------------------------
    if mode == "custom":
        rules = _coerce_rules(custom_rules)
        if not rules:
            return _deny(None, ("no_custom_rules",),
                         explanation=("custom mode requires an ordered list "
                                      "of user rules (WP-9621 hook)"))
        ctx = {"input_tokens": expected_input_tokens,
               "spent_usd": constraints.spent_usd,
               "task_type": task_type}
        matched = [rule for rule in rules if rule.matches(ctx, routes=cand)]
        if not matched:
            if current is None:
                return _deny(None, ("no_rule_matched",),
                             explanation=("no custom rule matched and no "
                                          "current stage to keep"))
            reasons = _elig_for(current)
            if reasons:
                return _deny(None, reasons + ("no_rule_matched",),
                             explanation=("no custom rule matched; keeping "
                                          "the current stage is blocked by "
                                          "hard constraints"))
            return RouteDecision(
                mode=mode, route=current, allowed=True,
                reasons=("custom_keep_current",),
                explanation="no rule matched; keeping the current stage")
        winner = matched[-1]        # later satisfied rules take precedence
        label = winner.name or "custom_rule"
        if winner.route is None:
            if current is None:
                return _deny(None, ("rule_target_missing",),
                             explanation=("matched rule keeps the current "
                                          "stage but no current stage exists"))
            reasons = _elig_for(current)
            if reasons:
                return _deny(None, reasons + (label,),
                             explanation=("rule matched but hard constraints "
                                          "block the kept stage"))
            return RouteDecision(
                mode=mode, route=current, allowed=True, reasons=(label,),
                explanation="matched rule keeps the current stage")
        target = _validated_prices(winner.route)
        if target.key not in eligibility:
            return _deny(None, ("rule_target_not_in_routes", label),
                         explanation=("rule targets a route outside the "
                                      "authorized candidate set"))
        reasons = _elig_for(target)
        if reasons:
            return _deny(None, reasons + (label,),
                         explanation=("rule matched but hard invariants "
                                      "refuse the target; rules can never "
                                      "override constraints"))
        return RouteDecision(
            mode=mode, route=target, allowed=True, reasons=(label,),
            explanation="last satisfied custom rule wins; no dummy calls to "
                        "intermediate models")

    # -- economy / balanced / performance -------------------------------------
    if not eligible:
        all_reasons = tuple(dict.fromkeys(
            x for r in cand for x in eligibility.get(r.key, ())))
        return _deny(None, all_reasons or ("no_eligible_route",),
                     explanation="no route satisfies the constraints "
                                 "under this mode")
    # WP-9306: an explicitly constructed economy context (built by
    # resolve_cfg_route from validated economy settings + observed evidence)
    # routes through the frozen pure contract in cost_router. Direct public
    # calls without evidence keep the compatible WP-9618 price ranking.
    if mode == "economy" and economy is not None:
        # Precedence item 2: an explicit model pin wins over the economy
        # comparison and a conflict fails closed -- economy never silently
        # reroutes an explicit choice.
        if pinned is not None:
            return _economy_pinned_decision()
        from . import cost_router
        wp = cost_router.rank_completion_routes(eligible, economy)
        selected = wp.selected_route
        if selected is None:
            return _deny(None, wp.reasons or ("no_eligible_route",),
                         explanation=wp.explanation,
                         uncertainty=wp.uncertainty)
        return RouteDecision(
            mode=mode, route=selected, allowed=True,
            reasons=tuple(dict.fromkeys(
                ("wp9306_economy_selected",) + wp.reasons)),
            explanation=wp.explanation,
            uncertainty=wp.uncertainty,
            economy=wp)
    uncertainty: list[str] = []
    scored: list[tuple[int, Route, float | None, float | None,
                         float | None]] = []
    for idx, r in enumerate(eligible):
        card = store.card_for(r.endpoint, r.model) if store is not None else None
        # WP-9618 Repair 2: check invalidated, route.capability_stale AND
        # price_version/model_version mismatch directly inside resolve_route so
        # direct public callers never price or rank using stale cards.
        if card is not None and _card_stale_reasons(r, card):
            card = None
        cost = r.ranking_cost(expected_input_tokens, expected_output_tokens)
        if cost is None and card is not None:
            pin = card.value("price_input_per_mtok")
            pout = card.value("price_output_per_mtok")
            if pin is not None and pout is not None:
                cost = pin + pout
        cap = _capability_score(card)
        tool = card.value("tool_reliability") if card is not None else None
        if cost is None:
            uncertainty.append(
                f"price unknown for {r.model}: cost ranking uncertain")
        if cap is None:
            uncertainty.append(
                f"capability unknown for {r.model}: quality ranking uncertain")
        scored.append((idx, r, cost, cap, tool))

    if mode == "economy":
        scored.sort(key=lambda t: (t[2] if t[2] is not None else math.inf,
                                   0 if t[1].local else 1, t[0]))
        explanation = ("cheapest eligible route; unknown prices are not "
                       "assumed cheap")
    elif mode == "performance":
        scored.sort(key=lambda t: (-(t[3] if t[3] is not None else -1.0),
                                   -(t[4] if t[4] is not None else -1.0),
                                   t[2] if t[2] is not None else math.inf,
                                   t[0]))
        explanation = ("capability-first ranking; unknown measurements rank "
                       "last with uncertainty shown")
    else:  # balanced
        def _balanced(t) -> float:
            cap = t[3] if t[3] is not None else 0.0
            cost = t[2]
            penalty = (0.3 * min(cost / 10.0, 1.0)) if cost is not None else 0.15
            return cap - penalty
        scored.sort(key=lambda t: (-_balanced(t), t[0]))
        explanation = ("capability-vs-cost composite; unknown evidence "
                       "ranks conservatively")
    _idx, route, _cost, _cap, _tool = scored[0]
    return RouteDecision(
        mode=mode, route=route, allowed=True,
        reasons=(f"{mode}_route_selected",),
        explanation=explanation,
        uncertainty=tuple(list(dict.fromkeys(uncertainty))[:6]))


# --------------------------------------------------------------------------
# Task-based settings recommendations
# --------------------------------------------------------------------------

TASK_TYPES: tuple[str, ...] = (
    "question", "investigation", "implementation", "debugging",
    "design", "review", "ui_work", "campaign",
)

_TASK_ALIASES = {
    "questions": "question", "qa": "question", "ask": "question",
    "investigate": "investigation", "research": "investigation",
    "implement": "implementation", "coding": "implementation",
    "debug": "debugging", "troubleshoot": "debugging",
    "ui": "ui_work", "frontend": "ui_work", "web_ui": "ui_work",
    "campaigns": "campaign",
}

TASK_PROFILES: dict[str, dict[str, Any]] = {
    "question": {
        "temperature": 0.2, "max_output_tokens": 1024,
        "tool_mode": "minimal", "thinking_level": "low",
        "context_fraction": 0.25,
    },
    "investigation": {
        "temperature": 0.3, "max_output_tokens": 4096,
        "tool_mode": "auto", "thinking_level": "medium",
        "context_fraction": 0.6,
    },
    "implementation": {
        "temperature": 0.2, "max_output_tokens": 8192,
        "tool_mode": "auto", "thinking_level": "medium",
        "context_fraction": 0.6,
    },
    "debugging": {
        "temperature": 0.2, "max_output_tokens": 6144,
        "tool_mode": "auto", "thinking_level": "high",
        "context_fraction": 0.6,
    },
    "design": {
        "temperature": 0.4, "max_output_tokens": 8192,
        "tool_mode": "read", "thinking_level": "high",
        "context_fraction": 0.5,
    },
    "review": {
        "temperature": 0.1, "max_output_tokens": 4096,
        "tool_mode": "read", "thinking_level": "medium",
        "context_fraction": 0.5,
    },
    "ui_work": {
        "temperature": 0.3, "max_output_tokens": 6144,
        "tool_mode": "auto", "thinking_level": "medium",
        "context_fraction": 0.5,
    },
    "campaign": {
        "temperature": 0.2, "max_output_tokens": 8192,
        "tool_mode": "auto", "thinking_level": "medium",
        "context_fraction": 0.7, "batch_eligible": True,
    },
}


def normalize_task_type(value: Any) -> str:
    task = _norm(value)
    if not task:
        raise ModelPolicyError("task type is required")
    task = _TASK_ALIASES.get(task, task)
    if task not in TASK_TYPES:
        raise ModelPolicyError(
            f"unknown task type {value!r}; expected one of {TASK_TYPES}")
    return task


@dataclass(frozen=True)
class TaskRecommendation:
    task_type: str
    mode: str
    settings: dict
    confidence: float
    uncertainties: tuple[str, ...]
    stale: bool
    bound_price_version: str
    bound_model_version: str
    computed_at: float
    reason: str

    def to_dict(self) -> dict:
        return {
            "task_type": self.task_type,
            "mode": self.mode,
            "settings": dict(self.settings),
            "confidence": self.confidence,
            "uncertainties": list(self.uncertainties),
            "stale": bool(self.stale),
            "bound_price_version": self.bound_price_version,
            "bound_model_version": self.bound_model_version,
            "computed_at": self.computed_at,
            "reason": self.reason,
        }


def _confidence(card: CapabilityCard) -> float:
    known = sum(1 for n in CARD_FIELD_NAMES if card.known(n))
    observed = sum(1 for n in CARD_FIELD_NAMES
                   if card.known(n) and card.provenance(n) == PROVENANCE_OBSERVED)
    samples = min(len(card.samples), 8)
    evidence = (0.55 * (known / len(CARD_FIELD_NAMES))
                + 0.25 * (observed / len(CARD_FIELD_NAMES))
                + 0.20 * (samples / 8.0))
    return round(min(0.95, evidence), 2)


def recommend_settings(card: CapabilityCard | None, task_type: Any, *,
                       mode: str = "balanced",
                       price_version: str = "",
                       model_version: str = "",
                       now: float | None = None) -> TaskRecommendation:
    """Evidence-backed settings for one task type.

    * No card -> structural task defaults only, confidence 0, and an explicit
      list of what is unknown. Nothing is invented.
    * Stale card (invalidated, or price/model version changed) -> EMPTY
      settings and a reason: recommendations are invalidated, not guessed.
    * Fresh card -> settings gated on measured fields (tool mode, context
      budget, reasoning budget, batch eligibility); every unknown field is
      listed as uncertainty.
    """
    task = normalize_task_type(task_type)
    mode = _norm(mode)
    if mode not in POLICY_MODES:
        raise ModelPolicyError(
            f"unknown policy mode {mode!r}; expected one of {POLICY_MODES}")
    now = float(time.time() if now is None else now)
    profile = TASK_PROFILES[task]

    if card is None:
        uncertainties = [
            "no capability card for this route",
            "tool reliability unknown: tool-heavy mode held at 'minimal'",
            "context window unknown: no context budget recommended",
            "reasoning cost unknown: no reasoning budget recommended",
        ]
        if profile.get("batch_eligible"):
            uncertainties.append(
                "latency unknown: batch eligibility unverified")
        return TaskRecommendation(
            task_type=task, mode=mode,
            settings={"temperature": profile["temperature"],
                      "max_output_tokens": profile["max_output_tokens"],
                      "thinking_level": profile["thinking_level"],
                      "tool_mode": "minimal"},
            confidence=0.0, uncertainties=tuple(uncertainties), stale=False,
            bound_price_version="", bound_model_version="",
            computed_at=now,
            reason=("no measured evidence for this route; only structural "
                    "task defaults are offered and uncertainty is shown"))

    # Staleness: invalidation or a changed price/model version.
    stale_reasons: list[str] = []
    if card.invalidated:
        stale_reasons.append(card.invalidated)
    if price_version and card.price_version and price_version != card.price_version:
        stale_reasons.append("price_version_changed")
    if model_version and card.model_version and model_version != card.model_version:
        stale_reasons.append("model_version_changed")
    if stale_reasons:
        return TaskRecommendation(
            task_type=task, mode=mode, settings={}, confidence=0.0,
            uncertainties=tuple(
                f"recommendation invalidated: {r}; re-document or re-measure "
                f"before trusting settings" for r in stale_reasons),
            stale=True,
            bound_price_version=card.price_version,
            bound_model_version=card.model_version,
            computed_at=now,
            reason=("stale card: changed prices or model versions invalidate "
                    "recommendations instead of guessing"))

    settings: dict[str, Any] = {
        "temperature": profile["temperature"],
        "max_output_tokens": profile["max_output_tokens"],
        "thinking_level": profile["thinking_level"],
    }
    uncertainties: list[str] = []

    # Tool mode: gated on measured tool reliability.
    want_tool = str(profile.get("tool_mode", "minimal"))
    tool_rel = card.value("tool_reliability")
    if want_tool in ("auto", "read"):
        if tool_rel is None:
            settings["tool_mode"] = "minimal"
            uncertainties.append(
                "tool reliability unknown: tool-heavy mode held at 'minimal'")
        elif tool_rel < 0.7:
            settings["tool_mode"] = "minimal"
            uncertainties.append(
                f"tool reliability low ({tool_rel:.2f}): tool-heavy mode "
                f"held at 'minimal'")
        else:
            settings["tool_mode"] = want_tool
    else:
        settings["tool_mode"] = want_tool

    # Context budget: economical window preferred, effective window fallback.
    eff = card.value("context_effective_tokens")
    econ = card.value("context_economical_tokens")
    window = econ if econ is not None else eff
    if window is not None:
        settings["context_budget"] = int(
            float(profile.get("context_fraction", 0.5)) * float(window))
        if econ is None:
            uncertainties.append(
                "economical context unknown: budget capped by the documented "
                "effective window, not the economical one")
    else:
        uncertainties.append("context window unknown: no context budget recommended")

    # Reasoning budget from measured reasoning cost.
    rc = card.value("reasoning_cost_toks")
    if rc is not None:
        settings["reasoning_budget_tokens"] = int(rc)
    else:
        uncertainties.append(
            "reasoning cost unknown: no reasoning budget recommended")

    # Batch eligibility (latency-tolerant work such as campaigns).
    if profile.get("batch_eligible"):
        lat = card.value("latency_p50_s")
        if lat is not None:
            settings["batch_eligible"] = True
        else:
            uncertainties.append(
                "latency unknown: batch eligibility unverified "
                "(latency-tolerant work only)")

    missing = card.missing_fields()
    if missing:
        uncertainties.append("unknown fields: " + ", ".join(missing))

    confidence = _confidence(card)
    observed = sum(1 for n in CARD_FIELD_NAMES
                   if card.known(n) and card.provenance(n) == PROVENANCE_OBSERVED)
    return TaskRecommendation(
        task_type=task, mode=mode, settings=settings,
        confidence=confidence, uncertainties=tuple(uncertainties), stale=False,
        bound_price_version=card.price_version,
        bound_model_version=card.model_version,
        computed_at=now,
        reason=(f"{task} task under {mode} mode: "
                f"{sum(1 for n in CARD_FIELD_NAMES if card.known(n))} known "
                f"fields, {observed} observed, {len(card.samples)} receipt "
                f"samples; unknowns are shown instead of guessed"))


def recommendation_current(rec: TaskRecommendation, *,
                           price_version: str = "",
                           model_version: str = "",
                           now: float | None = None,
                           ttl_s: float = 86400.0) -> tuple[bool, tuple[str, ...]]:
    """Re-validate a recommendation against CURRENT prices/model versions.

    Changed prices or model versions invalidate it; so does expiry. Returns
    ``(current, reasons)``.
    """
    now = float(time.time() if now is None else now)
    reasons: list[str] = []
    if rec.stale:
        reasons.append("recommendation_stale")
    if price_version and rec.bound_price_version \
            and price_version != rec.bound_price_version:
        reasons.append("price_version_changed")
    if model_version and rec.bound_model_version \
            and model_version != rec.bound_model_version:
        reasons.append("model_version_changed")
    if rec.computed_at and (now - rec.computed_at) > float(ttl_s):
        reasons.append("expired")
    return (not reasons, tuple(reasons))


# --------------------------------------------------------------------------
# Facade
# --------------------------------------------------------------------------


class ModelPolicy:
    """Convenience facade binding a store, constraints, pin, consent and
    custom rules together for one session."""

    def __init__(self, store: CapabilityStore | None = None, *,
                 constraints: PolicyConstraints | None = None,
                 pinned: FixedModelPin | None = None,
                 consent: HybridConsent | None = None,
                 custom_rules: Iterable[Any] = ()) -> None:
        self.store = store
        self.constraints = (constraints if isinstance(
            constraints, PolicyConstraints) else PolicyConstraints())
        self.pinned = pinned
        self.consent = consent
        self.custom_rules = _coerce_rules(custom_rules)

    def decide(self, *, mode: str, routes: Sequence[Route],
               task_type: str = "", current: Route | None = None,
               expected_input_tokens: int | None = None,
               expected_output_tokens: int | None = None,
               override_route: Route | None = None,
               consent: HybridConsent | None = None,
               pinned: FixedModelPin | None = None,
               now: float | None = None) -> RouteDecision:
        return resolve_route(
            mode, routes=routes, constraints=self.constraints,
            pinned=pinned if pinned is not None else self.pinned,
            consent=consent if consent is not None else self.consent,
            custom_rules=self.custom_rules, current=current,
            task_type=task_type,
            expected_input_tokens=expected_input_tokens,
            expected_output_tokens=expected_output_tokens,
            override_route=override_route, store=self.store, now=now)

    def recommend(self, task_type: Any, *, mode: str = "balanced",
                  endpoint: str = "", model: str = "",
                  price_version: str = "", model_version: str = "",
                  now: float | None = None) -> TaskRecommendation:
        card = None
        if self.store is not None and endpoint and model:
            card = self.store.card_for(endpoint, model)
        return recommend_settings(
            card, task_type, mode=mode, price_version=price_version,
            model_version=model_version, now=now)

    def explain(self, mode: str | None = None) -> dict:
        return mode_matrix() if not mode else explain_mode(mode)


# --------------------------------------------------------------------------
# Application integration: config/profile -> one explicit resolver path
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ConfigPolicyResolution:
    """Result of resolving the configured policy against real config profiles.

    ``configured`` is False when ``cfg.model_policy_mode`` is empty: every
    caller then keeps its legacy behavior untouched (local-only defaults,
    no silent hosted routing). When True, ``decision`` is the single resolved
    route and ``selected_profile`` names the winning ``[profiles.*]`` entry
    when the route came from one.
    """

    configured: bool
    decision: RouteDecision | None = None
    selected_profile: str = ""
    route: Route | None = None
    profile_for_key: Mapping[str, str] = field(default_factory=dict)
    stale_cards: tuple[str, ...] = ()
    # WP-9306: the immutable ``wp9306.decision.v1`` record when the economy
    # ranking path ran; ``None`` otherwise (additive field).
    economy_decision: Any = None


def cfg_policy_mode(cfg: Any) -> str:
    """The configured policy mode verbatim ('' = legacy, no policy active)."""
    mode = _norm(getattr(cfg, "model_policy_mode", "") if cfg is not None else "")
    if mode and mode not in POLICY_MODES:
        raise ModelPolicyError(
            f"unknown policy mode {mode!r}; expected one of {POLICY_MODES}")
    return mode


def explicit_profile_selection(cfg: Any) -> str:
    """Concrete profile explicitly selected by the user, or ''.

    Only a resolvable name present in ``cfg.profiles`` counts; a stale marker
    is ignored so policy-managed routing still applies. Programmatic Config()
    objects without the marker keep legacy/policy behavior unchanged.
    """
    if cfg is None:
        return ""
    name = str(getattr(cfg, "_explicit_profile", "") or "").strip()
    if not name and bool(getattr(cfg, "_explicit_profile_selection", False)):
        name = str(getattr(cfg, "active_profile", "") or "").strip()
    if not name:
        return ""
    profiles = getattr(cfg, "profiles", None)
    if isinstance(profiles, Mapping) and name in profiles:
        return name
    return ""


def mark_explicit_profile_selection(cfg: Any, profile: str) -> Any:
    """Mark ``profile`` as an explicit user selection on ``cfg`` in place."""
    name = str(profile or "").strip()
    if cfg is None or not name:
        return cfg
    profiles = getattr(cfg, "profiles", None)
    if not isinstance(profiles, Mapping) or name not in profiles:
        return cfg
    try:
        cfg._explicit_profile = name
        cfg._explicit_profile_selection = True
    except Exception:
        pass
    return cfg


def _canonical_policy_json(value: Any) -> str:
    """Deterministic serialization for nested policy structures (rules/profiles)."""
    if not value:
        return ""
    try:
        return json.dumps(value, sort_keys=True, default=repr, separators=(",", ":"))
    except Exception:
        return repr(value)


# --------------------------------------------------------------------------
# WP-9306 validated economy settings + evidence context
# --------------------------------------------------------------------------
#
# The economy configuration is an OPTIONAL validated table (profile body
# ``[profiles.NAME.economy]`` or the programmatic ``cfg.economy_settings``
# attribute). Absence means the legacy WP-9618 economy price-ranking path
# stays untouched -- WP-9306 comparison only activates on explicit opt-in.
# ``cost_optimization="off"`` explicitly disables the new behavior.

ECONOMY_SETTINGS_KEYS = frozenset({
    "enabled", "max_attempts", "max_escalations", "min_samples",
    "max_evidence_age_s", "min_switch_advantage", "min_completion_rate",
    "max_liability_usd", "restriction_ids",
})


@dataclass(frozen=True)
class EconomySettings:
    """Validated economy routing settings (fail-closed on anything else)."""

    enabled: bool = True
    max_attempts: int = 3
    max_escalations: int = 1
    min_samples: int = 5
    max_evidence_age_s: float = 604800.0
    min_switch_advantage: float = 0.02
    min_completion_rate: float | None = None
    max_liability_usd: float | None = None
    restriction_ids: tuple[str, ...] = ()


def _economy_num(value: Any, name: str, *, lo: float, hi: float,
                 integer: bool = False) -> float:
    if isinstance(value, bool) or value is None:
        raise ModelPolicyError(f"economy setting {name!r} must be a number")
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ModelPolicyError(
            f"economy setting {name!r} must be a number") from None
    if not math.isfinite(num) or num < lo or num > hi:
        raise ModelPolicyError(
            f"economy setting {name!r} out of range [{lo}, {hi}]")
    if integer:
        return float(int(num))
    return num


def validate_economy_settings(raw: Any) -> EconomySettings:
    """Strictly validate one economy settings table; fail closed."""
    if not isinstance(raw, Mapping):
        raise ModelPolicyError("economy settings must be a table/mapping")
    unknown = set(str(k) for k in raw) - set(ECONOMY_SETTINGS_KEYS)
    if unknown:
        raise ModelPolicyError(
            f"unknown economy settings: {sorted(unknown)}")
    body = dict(raw)
    enabled = body.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ModelPolicyError("economy setting 'enabled' must be a bool")
    restriction = body.get("restriction_ids", ())
    if isinstance(restriction, str) or not isinstance(restriction,
                                                      (list, tuple, set)):
        raise ModelPolicyError(
            "economy setting 'restriction_ids' must be a list of ids")
    floor = body.get("min_completion_rate")
    if floor is not None:
        floor = _economy_num(floor, "min_completion_rate",
                             lo=0.0, hi=1.0)
    liability = body.get("max_liability_usd")
    if liability is not None:
        liability = _economy_num(liability, "max_liability_usd",
                                 lo=0.0, hi=1e9)
    return EconomySettings(
        enabled=enabled,
        max_attempts=int(_economy_num(body.get("max_attempts", 3),
                                      "max_attempts", lo=1, hi=12,
                                      integer=True)),
        max_escalations=int(_economy_num(body.get("max_escalations", 1),
                                         "max_escalations", lo=0, hi=4,
                                         integer=True)),
        min_samples=int(_economy_num(body.get("min_samples", 5),
                                     "min_samples", lo=1, hi=10000,
                                     integer=True)),
        max_evidence_age_s=_economy_num(
            body.get("max_evidence_age_s", 604800.0),
            "max_evidence_age_s", lo=1.0, hi=7776000.0),
        min_switch_advantage=_economy_num(
            body.get("min_switch_advantage", 0.02),
            "min_switch_advantage", lo=0.0, hi=1.0),
        min_completion_rate=floor,
        max_liability_usd=liability,
        restriction_ids=tuple(str(x) for x in restriction),
    )


def _economy_raw_from_cfg(cfg: Any) -> Mapping | None:
    """The raw economy table from cfg.economy_settings or the active profile."""
    direct = getattr(cfg, "economy_settings", None) if cfg is not None else None
    if isinstance(direct, Mapping) and direct:
        return direct
    if cfg is None:
        return None
    try:
        profiles = getattr(cfg, "profiles", None)
        active = str(getattr(cfg, "active_profile", "") or "")
        if isinstance(profiles, Mapping) and active:
            body = profiles.get(active)
            if isinstance(body, Mapping):
                table = body.get("economy")
                if isinstance(table, Mapping) and table:
                    return table
    except Exception:
        return None
    return None


def economy_settings_from_cfg(cfg: Any) -> EconomySettings | None:
    """Validated economy settings, or ``None`` when not configured (legacy)."""
    raw = _economy_raw_from_cfg(cfg)
    if raw is None:
        return None
    return validate_economy_settings(raw)


def _economy_evidence_from_cfg(cfg: Any) -> dict:
    """Observed per-route evidence from ``cfg._economy_evidence``.

    Production wiring feeds observed verification outcomes here (workstream
    B / integration); invalid entries are dropped, never fabricated.
    """
    from . import cost_router as _cr
    raw = getattr(cfg, "_economy_evidence", None) if cfg is not None else None
    out: dict = {}
    if not isinstance(raw, Mapping):
        return out
    for key, body in raw.items():
        if not isinstance(body, Mapping):
            continue
        try:
            out[str(key)] = _cr.RouteCompletionEvidence(**dict(body))
        except Exception:
            continue
    return out


def economy_context_from_cfg(cfg: Any, *, routes: Sequence[Route],
                             current_route: Route | None = None,
                             spent_usd: float = 0.0,
                             deadline_s: float | None = None,
                             now: float | None = None) -> Any:
    """Build the frozen WP-9306 economy context, or ``None`` (legacy path).

    ``None`` keeps the compatible WP-9618 economy price ranking. The context
    is only built for explicit economy opt-in with validated settings;
    ``cost_optimization="off"`` and disabled settings return ``None``.
    """
    from . import cost_router as _cr
    settings = economy_settings_from_cfg(cfg)
    if settings is None or not settings.enabled:
        return None
    optimization = str(getattr(cfg, "cost_optimization", "auto")
                       or "auto").strip().lower()
    if optimization == "off":
        return None
    policy = _cr.EconomyPolicy(
        max_attempts=settings.max_attempts,
        max_escalations=settings.max_escalations,
        min_samples=settings.min_samples,
        max_evidence_age_s=settings.max_evidence_age_s,
        min_switch_advantage=settings.min_switch_advantage,
        min_completion_rate=(Decimal(str(settings.min_completion_rate))
                             if settings.min_completion_rate is not None
                             else None),
        max_liability_usd=(Decimal(str(settings.max_liability_usd))
                           if settings.max_liability_usd is not None
                           else None),
    )
    flat_rate = str(getattr(cfg, "provider_plan", "") or "").strip().lower()
    flat_keys = frozenset(
        r.key for r in (routes or ())
        if not r.local) if flat_rate in ("glm-coding-plan", "flat-rate") \
        else frozenset()
    allowance = getattr(cfg, "_economy_attempt_allowance", None)
    try:
        allowance = int(allowance) if allowance is not None else None
    except (TypeError, ValueError):
        allowance = None
    # WP9306-F04: the configured hard spend cap gates the MULTI-ATTEMPT
    # expected spend (``spent_usd + expected_spend_usd``), not just a single
    # request estimate. ``cfg.max_cost > 0`` becomes the exact spend cap of
    # the frozen economy context; candidates above it are excluded with
    # ``spend_cap``.
    max_cost = _finite_or_none(getattr(cfg, "max_cost", 0.0))
    spend_cap = (Decimal(str(max_cost))
                 if max_cost is not None and max_cost > 0 else None)
    return _cr.EconomyContext(
        current_route_key=(current_route.key if current_route is not None
                           else ""),
        evidence=_economy_evidence_from_cfg(cfg),
        policy=policy,
        remaining_deadline_s=(_finite_or_none(deadline_s)),
        spent_usd=Decimal(str(max(0.0, float(spent_usd or 0.0)))),
        spend_cap_usd=spend_cap,
        restriction_ids=settings.restriction_ids,
        attempt_allowance=allowance,
        flat_rate_keys=flat_keys,
        now=now,
    )


def _economy_signature_parts(cfg: Any) -> tuple:
    """Economy-affecting settings/evidence revision fingerprint (WP-9306).

    Never raises: an invalid economy table fingerprints as ``invalid`` so a
    broken configuration still invalidates cached/derived clients (fail
    closed) instead of silently reusing a stale signature.
    """
    try:
        raw = _economy_raw_from_cfg(cfg)
        raw_json = _canonical_policy_json(dict(raw)) if raw else ""
    except Exception:
        raw_json = "invalid"
    try:
        evidence_rev = str(getattr(cfg, "_economy_evidence_revision", "")
                           or "")
    except Exception:
        evidence_rev = ""
    return (raw_json, evidence_rev)


def policy_signature(cfg: Any) -> tuple:
    """Fingerprint of ALL policy-affecting fields of ``cfg``.

    WP-9618 Repair 2: includes mode/pin/override/profile/endpoint/model,
    consent flags (including aliases & revocation/provider), hard constraints
    (local_only, offline, max_cost, auto_route_allow_hosted), prices/versions,
    credentials, nested custom rules, and configured profiles so any in-place
    mutation invalidates cached/derived clients before dispatch.
    WP-9306: additionally fingerprints ``cost_optimization`` (the explicit
    economy disable switch), the validated economy settings table and the
    economy evidence revision.
    """
    if cfg is None:
        return ()

    def _opt_bool(name: str):
        val = getattr(cfg, name, None)
        return None if val is None else bool(val)

    economy_settings_json, economy_evidence_rev = _economy_signature_parts(cfg)
    return (
        str(getattr(cfg, "model_policy_mode", "") or ""),
        str(getattr(cfg, "model_policy_pin", "") or ""),
        str(getattr(cfg, "model_policy_override", "") or ""),
        str(getattr(cfg, "active_profile", "") or ""),
        str(getattr(cfg, "_explicit_profile", "") or ""),
        bool(getattr(cfg, "_explicit_profile_selection", False)),
        str(getattr(cfg, "active_tier", "") or ""),
        str(getattr(cfg, "base_url", "") or "").rstrip("/"),
        str(getattr(cfg, "model", "") or ""),
        str(getattr(cfg, "provider", "") or ""),
        _opt_bool("hybrid_consent"),
        _opt_bool("hybrid_assist_consent"),
        _opt_bool("hybrid_assistance_consent"),
        bool(getattr(cfg, "hybrid_consent_revoked", False)),
        str(getattr(cfg, "hybrid_consent_provider", "") or ""),
        bool(getattr(cfg, "local_only", False)),
        bool(getattr(cfg, "offline", False)),
        _finite_or_none(getattr(cfg, "max_cost", 0.0)),
        bool(getattr(cfg, "auto_route_allow_hosted", False)),
        _finite_or_none(getattr(cfg, "price_input_per_mtok", None)),
        _finite_or_none(getattr(cfg, "price_output_per_mtok", None)),
        str(getattr(cfg, "price_version", "") or ""),
        str(getattr(cfg, "model_version", "") or ""),
        int(getattr(cfg, "max_tokens_answer", 0) or 0),
        str(getattr(cfg, "api_key", "") or ""),
        str(getattr(cfg, "api_key_env", "") or ""),
        str(getattr(cfg, "api_key_keyring", "") or ""),
        str(getattr(cfg, "api_key_ref", "") or ""),
        str(getattr(cfg, "credential_id", "") or ""),
        _canonical_policy_json(getattr(cfg, "model_policy_rules", None)),
        _canonical_policy_json(getattr(cfg, "profiles", None)),
        str(getattr(cfg, "cost_optimization", "auto") or "auto"),
        economy_settings_json,
        economy_evidence_rev,
    )


def _cfg_store(cfg: Any, store: CapabilityStore | None) -> CapabilityStore | None:
    if store is not None:
        return store
    candidate = getattr(cfg, "_model_policy_store", None) if cfg is not None else None
    if isinstance(candidate, CapabilityStore):
        return candidate
    try:
        return CapabilityStore()
    except Exception:
        return None


def _profile_prices(body: Mapping[str, Any], cfg: Any, same_endpoint: bool,
                    ) -> tuple[float | None, float | None]:
    def _num(value: Any) -> float | None:
        n = _finite_or_none(value)
        return n if n is not None and n >= 0 else None

    pin = _num(body.get("price_input_per_mtok"))
    pout = _num(body.get("price_output_per_mtok"))
    sources = getattr(cfg, "sources", {}) or {}
    if same_endpoint:
        if pin is None:
            raw = _num(getattr(cfg, "price_input_per_mtok", None))
            if raw is not None and (
                    raw > 0 or sources.get("price_input_per_mtok",
                                           "default") != "default"):
                pin = raw
        if pout is None:
            raw = _num(getattr(cfg, "price_output_per_mtok", None))
            if raw is not None and (
                    raw > 0 or sources.get("price_output_per_mtok",
                                           "default") != "default"):
                pout = raw
    return pin, pout


def route_for_profile(cfg: Any, name: str, body: Mapping[str, Any] | None,
                      *, store: CapabilityStore | None = None,
                      ) -> tuple[Route, tuple[str, ...]]:
    """Build one :class:`Route` (+ stale-card reasons) from a profile body."""
    body = body if isinstance(body, Mapping) else {}
    base_url = str(body.get("base_url") or getattr(cfg, "base_url", "") or "")
    model = str(body.get("model") or getattr(cfg, "model", "") or "")
    # WP-9701: a named profile's provider comes strictly from its OWN table.
    # Never inherit cfg.provider from whichever profile happened to be active
    # (the S1 bug leaked provider="gemini" onto the local daisyrose route).
    # The synthetic active fallback in routes_from_cfg passes cfg.provider
    # explicitly in its body, so that legacy path stays intact.
    body_provider = str(body.get("provider") or "")
    provider = body_provider
    same_ep = (str(base_url).rstrip("/")
               == str(getattr(cfg, "base_url", "") or "").rstrip("/"))
    pin, pout = _profile_prices(body, cfg, same_ep)
    # ARCH-09 / WP-9701: classification comes from this profile's own tier +
    # endpoint/provider only; active profile state never leaks in.
    body_tier = _norm(body.get("tier") or body.get("active_tier") or "")
    local = None
    if body_tier == "hosted":
        # An explicit profile-declared hosted billing class (e.g. a priced
        # loopback mock gateway) is not overridden by endpoint shape.
        local = False
    elif _endpoint_is_local(base_url, body_provider):
        local = True
    elif body_tier in ("local", "self-hosted", "self_hosted", "lan"):
        local = True
    else:
        local = False
    route = Route(
        provider=provider, endpoint=base_url, model=model, local=local,
        price_input_per_mtok=pin, price_output_per_mtok=pout,
        price_version=str(body.get("price_version")
                          or getattr(cfg, "price_version", "") or ""),
        model_version=str(body.get("model_version")
                          or getattr(cfg, "model_version", "") or ""),
        credential_id=str(body.get("credential_id") or ""),
    )
    card = store.card_for(base_url, model) if store is not None else None
    stale = list(_card_stale_reasons(route, card))
    if card is not None and not stale:
        known_fields = tuple(n for n in CARD_FIELD_NAMES if card.known(n))
        # Card prices fill only UNKNOWN route prices; documented config wins.
        prices = {key: card.value(key) for key in PRICE_FIELDS
                  if getattr(route, key) is None and card.known(key)}
        if prices:
            route = replace(route, card_price_fields=tuple(prices),
                            price_version=route.price_version or card.price_version,
                            model_version=route.model_version or card.model_version,
                            **prices)
        lat = card.value("latency_p95_s")
        rpm = card.value("rate_limit_rpm")
        tpm = card.value("rate_limit_tpm")
        route = Route(**{
            **route.__dict__,
            "latency_p95_s": (lat if lat is not None else route.latency_p95_s),
            "rate_limit_rpm": rpm, "rate_limit_tpm": tpm,
            "capability_fields": known_fields,
            "capability_stale": tuple(stale),
        })
    elif stale:
        route = Route(**{**route.__dict__,
                         "capability_stale": tuple(stale)})
    return route, tuple(stale)


def routes_from_cfg(cfg: Any, *, store: CapabilityStore | None = None,
                    ) -> tuple[list[Route], dict[str, str], list[str]]:
    """Explicitly derive candidate routes from the active config + profiles."""
    store = _cfg_store(cfg, store)
    routes: list[Route] = []
    profile_for_key: dict[str, str] = {}
    stale: list[str] = []
    profiles = getattr(cfg, "profiles", None) or {}
    active = str(getattr(cfg, "active_profile", "") or "")
    pin_ref = _normalize_route_ref(getattr(cfg, "model_policy_pin", "") or "")
    override_ref = _normalize_route_ref(
        getattr(cfg, "model_policy_override", "") or "")
    explicit_refs = {r for r in (pin_ref, override_ref) if r}
    explicit_profile = explicit_profile_selection(cfg)
    if explicit_profile:
        explicit_refs.add(explicit_profile)
    active_body = (profiles.get(active) if isinstance(profiles, Mapping)
                   else None)
    active_is_local = True
    if isinstance(active_body, Mapping):
        active_route, _ = route_for_profile(
            cfg, active or "active", active_body, store=store)
        active_is_local = bool(active_route.local)
    elif isinstance(profiles, Mapping):
        active_route, _ = route_for_profile(
            cfg, active or "active", {
                "base_url": getattr(cfg, "base_url", ""),
                "model": getattr(cfg, "model", ""),
                "provider": getattr(cfg, "provider", ""),
            }, store=store)
        active_is_local = bool(active_route.local)
    if isinstance(profiles, Mapping):
        ordered = list(profiles.items())
    else:
        ordered = []
    for name, body in ordered:
        route, why = route_for_profile(cfg, str(name), body, store=store)
        key = route.key
        if any(r.key == key for r in routes):
            continue
        # Automatic adaptive modes never route from a LOCAL active endpoint to
        # a non-active hosted profile unless the operator explicitly allowed
        # hosted routing. An explicit pin/override is an operator choice; a
        # hosted active endpoint is already an explicit operator choice. The
        # explicit reference may name the profile OR its ``endpoint|model``
        # route key, so both spellings keep the pinned route available.
        if (active_is_local and not route.local and str(name) != active
                and str(name) not in explicit_refs
                and route.key not in explicit_refs
                and not bool(getattr(cfg, "auto_route_allow_hosted", False))
                and cfg_policy_mode(cfg) != "hybrid"):
            route = Route(**{**route.__dict__, "available": False})
        routes.append(route)
        profile_for_key[key] = str(name)
        stale.extend(why)
    active_key = None
    if active and isinstance(profiles, Mapping) and active in profiles:
        for r in routes:
            if profile_for_key.get(r.key) == active:
                active_key = r.key
                break
    if not routes or active_key is None:
        route, why = route_for_profile(cfg, active or "active", {
            "base_url": getattr(cfg, "base_url", ""),
            "model": getattr(cfg, "model", ""),
            "provider": getattr(cfg, "provider", ""),
        }, store=store)
        if not any(r.key == route.key for r in routes):
            routes.append(route)
            profile_for_key.setdefault(route.key, active or "")
        stale.extend(why)
    return routes, profile_for_key, list(dict.fromkeys(stale))


def _find_route(ref: str, cfg: Any, routes: Sequence[Route],
                profile_for_key: Mapping[str, str],
                ) -> tuple[Route | None, str]:
    ref = str(ref or "").strip()
    if not ref:
        return None, ""
    norm_ref = _normalize_route_ref(ref)
    profiles = getattr(cfg, "profiles", None) or {}
    if isinstance(profiles, Mapping) and ref in profiles:
        for r in routes:
            if profile_for_key.get(r.key) == ref:
                return r, ref
    for r in routes:
        if r.key == norm_ref:
            return r, profile_for_key.get(r.key, "")
    matches = [r for r in routes if r.model == ref]
    if len(matches) == 1:
        return matches[0], profile_for_key.get(matches[0].key, "")
    if "|" in ref:
        endpoint, _, model = ref.partition("|")
        if endpoint and model:
            # WP-9618 Repair 1: an ``endpoint|model`` pin may only resolve
            # against a CONFIGURED profile with that exact endpoint+model.
            # Arbitrary unconfigured endpoints are refused (no phantom
            # routes), while legitimate configured endpoint|model pins work.
            endpoint = endpoint.rstrip("/")
            for pname, body in ((profiles.items()
                                 if isinstance(profiles, Mapping) else ())):
                if not isinstance(body, Mapping):
                    continue
                b_ep = str(body.get("base_url")
                           or getattr(cfg, "base_url", "") or "").rstrip("/")
                b_model = str(body.get("model")
                              or getattr(cfg, "model", "") or "")
                if b_ep != endpoint or b_model != model:
                    continue
                for r in routes:
                    if r.key == f"{endpoint}|{model}":
                        return r, str(pname)
                route, _ = route_for_profile(
                    cfg, str(pname), body,
                    store=_cfg_store(cfg, None))
                return route, str(pname)
    # Unknown pin/override references are refused instead of synthesizing a
    # route that does not exist in the configured profiles.
    return None, ""


def _constraints_from_cfg(cfg: Any, *, spent_usd: float = 0.0,
                          deadline_s: float | None = None) -> PolicyConstraints:
    local_only = bool(getattr(cfg, "local_only", False)
                      or getattr(cfg, "offline", False))
    cap = _finite_or_none(getattr(cfg, "max_cost", 0.0))
    spend_cap = cap if cap is not None and cap > 0 else None
    # A mode may never widen the existing local-only boundary. auto_route_
    # allow_hosted=False is enforced by marking non-active hosted profiles
    # unavailable in routes_from_cfg.
    return PolicyConstraints(local_only=local_only, spend_cap_usd=spend_cap,
                             spent_usd=spent_usd, deadline_s=deadline_s)


def _custom_rules_from_cfg(cfg: Any, routes: Sequence[Route],
                           profile_for_key: Mapping[str, str],
                           ) -> list[CustomRule]:
    raw = getattr(cfg, "model_policy_rules", None) or ()
    out: list[CustomRule] = []
    if isinstance(raw, (str, Mapping)):
        raw = [raw]
    for item in raw:
        if isinstance(item, CustomRule):
            out.append(item)
            continue
        if not isinstance(item, Mapping):
            raise ModelPolicyError("model_policy_rules entries must be mappings")
        when = item.get("when")
        if not isinstance(when, Mapping):
            raise ModelPolicyError("custom rule 'when' must be a mapping")
        target: Route | None = None
        if item.get("profile"):
            route, _ = _find_route(str(item["profile"]), cfg, routes,
                                   profile_for_key)
            if route is None:
                raise ModelPolicyError(
                    f"custom rule profile {item['profile']!r} is not configured")
            target = route
        elif item.get("route") is not None:
            raw_route = item["route"]
            target = raw_route if isinstance(raw_route, Route) else None
            if target is None:
                route, _ = _find_route(str(raw_route), cfg, routes,
                                       profile_for_key)
                target = route
            if target is None:
                raise ModelPolicyError(
                    f"custom rule route {raw_route!r} is not configured")
        out.append(CustomRule(when=dict(when), route=target,
                              name=str(item.get("name") or "")))
    return out


def resolve_cfg_route(
    cfg: Any,
    *,
    mode: str | None = None,
    role: str = "worker",
    task_type: str = "",
    profile_ref: str = "",
    store: CapabilityStore | None = None,
    expected_input_tokens: int | None = None,
    expected_output_tokens: int | None = None,
    endpoint_scope: str = "",
    spent_usd: float = 0.0,
    deadline_s: float | None = None,
    now: float | None = None,
) -> ConfigPolicyResolution:
    """THE single application resolver: config/profiles/card store -> route.

    Safe defaults: when ``model_policy_mode`` is unset this returns
    ``configured=False`` and callers keep their legacy behavior. When set,
    every mode (all six) passes through :func:`resolve_route` with the hard
    invariants (local_only, grants, privacy, deadline, spend cap) enforced
    independently of the mode. ``local_only`` configs can never select hosted
    routes; hybrid hosted hops require explicit consent and preview; fixed
    model pins never fall back; manual override wins over mode ranking but is
    still refused by hard invariants.
    """
    mode = _norm(mode) if mode is not None else cfg_policy_mode(cfg)
    if not mode:
        return ConfigPolicyResolution(configured=False)
    if mode not in POLICY_MODES:
        raise ModelPolicyError(
            f"unknown policy mode {mode!r}; expected one of {POLICY_MODES}")
    store = _cfg_store(cfg, store)
    routes, profile_for_key, stale = routes_from_cfg(cfg, store=store)
    # WP-9618 Repair 1: ``endpoint_scope`` is advisory only. Filtering the
    # configured route table down to ``cfg.base_url`` BEFORE pin/override/
    # custom/hybrid resolution dropped every pinned/overridden/custom route
    # that lives on another configured endpoint (and every hybrid local-first
    # fallback), producing bogus denials. Unconfigured endpoints stay blocked
    # by ``routes_from_cfg``/``_find_route`` instead -- never by scoping.
    active = str(getattr(cfg, "active_profile", "") or "")
    current_route, _ = _find_route(profile_ref or active, cfg, routes,
                                   profile_for_key)
    pinned = None
    pin_ref = str(getattr(cfg, "model_policy_pin", "") or "").strip()
    if pin_ref:
        pin_route, pin_profile = _find_route(pin_ref, cfg, routes,
                                             profile_for_key)
        if pin_route is None:
            # WP9306-F05: an explicit pin that cannot be resolved fails
            # closed -- it never silently falls through to economy ranking
            # (or any other mode's selection), mirroring the manual
            # override's ``override_route_not_found`` denial.
            return ConfigPolicyResolution(
                configured=True, decision=RouteDecision(
                    mode=mode, route=None, allowed=False,
                    reasons=("explicit_pin_unavailable",),
                    explanation=(f"explicit pin {pin_ref!r} does not match "
                                 "any configured profile/route; refusing "
                                 "rather than silently selecting another "
                                 "route")),
                profile_for_key=profile_for_key, stale_cards=tuple(stale))
        pinned = FixedModelPin(route=pin_route,
                               credential_id=pin_route.credential_id)
    override_route = None
    override_ref = str(getattr(cfg, "model_policy_override", "") or "").strip()
    if override_ref:
        override_route, _ = _find_route(override_ref, cfg, routes,
                                        profile_for_key)
        if override_route is None:
            return ConfigPolicyResolution(
                configured=True, decision=RouteDecision(
                    mode=mode, route=None, allowed=False,
                    reasons=("override_route_not_found",),
                    explanation=(f"manual override {override_ref!r} does not "
                                 "match any configured profile/route")),
                profile_for_key=profile_for_key, stale_cards=tuple(stale))
    explicit_route = None
    explicit_profile = explicit_profile_selection(cfg)
    if explicit_profile:
        # WP-9701 D1: resolve the explicit profile directly from its OWN body.
        # _find_route/profile_for_key collapse duplicate endpoint|model keys
        # onto the first profile, which would return None for the explicit
        # second profile and silently fall through to mode ranking with the
        # wrong provider/credentials. Never fail open for an explicit choice.
        profiles = getattr(cfg, "profiles", None)
        explicit_body = (profiles.get(explicit_profile)
                         if isinstance(profiles, Mapping) else None)
        if isinstance(explicit_body, Mapping):
            try:
                explicit_route, explicit_why = route_for_profile(
                    cfg, explicit_profile, explicit_body, store=store)
            except Exception:
                explicit_route = None
                explicit_why = ()
            if explicit_route is not None and explicit_why:
                stale.extend(explicit_why)
        if explicit_route is None:
            return ConfigPolicyResolution(
                configured=True, decision=RouteDecision(
                    mode=mode, route=None, allowed=False,
                    reasons=("explicit_profile_unavailable",),
                    explanation=(f"explicit profile {explicit_profile!r} "
                                 "could not be resolved from its own "
                                 "configured profile body; refusing rather "
                                 "than silently selecting another profile "
                                 "or credentials")),
                profile_for_key=profile_for_key,
                stale_cards=tuple(dict.fromkeys(stale)))
    if expected_output_tokens is None:
        try:
            expected_output_tokens = int(
                getattr(cfg, "max_tokens_answer", 0) or 0) or None
        except (TypeError, ValueError):
            expected_output_tokens = None
    constraints = _constraints_from_cfg(cfg, spent_usd=spent_usd,
                                        deadline_s=deadline_s)
    custom_rules = (_custom_rules_from_cfg(cfg, routes, profile_for_key)
                    if mode == "custom" else ())
    # WP-9306: build the frozen economy context for explicit economy opt-in;
    # ``None`` keeps the compatible WP-9618 price-ranking path untouched.
    economy_ctx = None
    if mode == "economy":
        economy_ctx = economy_context_from_cfg(
            cfg, routes=routes, current_route=current_route,
            spent_usd=spent_usd, deadline_s=deadline_s, now=now)
    decision = resolve_route(
        mode, routes=routes, constraints=constraints, pinned=pinned,
        consent=consent_from_cfg(cfg), custom_rules=custom_rules,
        current=current_route, task_type=task_type,
        expected_input_tokens=expected_input_tokens,
        expected_output_tokens=expected_output_tokens,
        override_route=override_route, explicit_route=explicit_route,
        store=store, now=now, economy=economy_ctx)
    selected = ""
    if decision.allowed and decision.route is not None:
        if (explicit_profile and explicit_route is not None
                and "explicit_profile" in decision.reasons):
            # The explicit profile's own route/credentials must win even when
            # another profile shares the same endpoint|model key.
            selected = explicit_profile
        else:
            selected = profile_for_key.get(decision.route.key, "")
    return ConfigPolicyResolution(
        configured=True, decision=decision, selected_profile=selected,
        route=decision.route if decision.allowed else None,
        profile_for_key=profile_for_key,
        stale_cards=tuple(dict.fromkeys(stale)),
        economy_decision=(decision.economy
                          if decision is not None else None))


def apply_route_to_cfg(cfg: Any, route: Route, *, selected_profile: str = "",
                       ) -> Any:
    """Return a copy of ``cfg`` pointing at ``route`` (endpoint+model+prices).

    Never mutates the caller's config. Used by client/delegation dispatch so
    the actual wire model and endpoint match the one resolved route.
    """
    import copy

    new = copy.copy(cfg)
    new.sampler = dict(getattr(cfg, "sampler", {}) or {})
    new.sources = dict(getattr(cfg, "sources", {}) or {})
    if selected_profile:
        new.active_profile = selected_profile
        explicit = str(getattr(new, "_explicit_profile", "") or "").strip()
        if explicit and explicit != selected_profile:
            # A policy-selected / pinned / overridden profile is not the
            # user's explicit selection: never carry the marker onto it.
            new._explicit_profile = ""
            new._explicit_profile_selection = False
    new.model = route.model
    new.sources["model"] = "model policy route"
    if route.endpoint:
        new.base_url = route.endpoint
        new.sources["base_url"] = "model policy route"
    if route.provider:
        new.provider = route.provider
    token_price_keys = ("price_input_per_mtok", "price_output_per_mtok",
                        "price_cached_per_mtok", "price_cache_write_per_mtok")
    if route.local:
        for key in token_price_keys:
            setattr(new, key, 0.0)
            new.sources[key] = "local endpoint (no hosted billing)"
    else:
        if route.price_input_per_mtok is not None:
            new.price_input_per_mtok = float(route.price_input_per_mtok)
        if route.price_output_per_mtok is not None:
            new.price_output_per_mtok = float(route.price_output_per_mtok)
        # R02: the selected profile's own explicit price_* fields (including
        # explicit zero cache rates) must carry its provenance after a route
        # switch. Leaving the previous profile's source label makes billing's
        # profile-scope check reject the new route as unknown pricing.
        if selected_profile and isinstance(getattr(cfg, "profiles", None),
                                           Mapping):
            body = cfg.profiles.get(selected_profile) or {}
            if isinstance(body, Mapping):
                for key in token_price_keys:
                    if key not in body or body[key] is None:
                        continue
                    raw = body[key]
                    try:
                        val = float(raw)
                    except (TypeError, ValueError):
                        val = raw
                    setattr(new, key, val)
                    new.sources[key] = (
                        f"profile '{selected_profile}' "
                        "(model policy route; explicit)")
    try:
        new._hosted_server = not bool(route.local)
        new.active_tier = "hosted" if not route.local else (
            "" if _norm(getattr(cfg, "active_tier", "")) == "hosted"
            else getattr(cfg, "active_tier", ""))
    except Exception:
        pass
    # WP-9618 Repair 1 (credential hygiene): switching endpoint/profile must
    # never carry the previous endpoint's secret across. Clear every inherited
    # credential field first, then apply only the target's own fields (and the
    # resolved route's credential_id). A provider-A key is never sent to
    # provider-B or to a local server.
    endpoint_switched = (str(route.endpoint or "").rstrip("/")
                         != str(getattr(cfg, "base_url", "") or "").rstrip("/"))
    if selected_profile or endpoint_switched:
        for key in ("api_key", "api_key_env", "api_key_keyring",
                    "api_key_ref", "credential_id"):
            try:
                setattr(new, key, "")
            except Exception:
                pass
    if route.credential_id:
        try:
            new.credential_id = route.credential_id
        except Exception:
            pass
    if selected_profile and isinstance(getattr(cfg, "profiles", None), Mapping):
        body = cfg.profiles.get(selected_profile) or {}
        if isinstance(body, Mapping):
            for key in ("api_key", "api_key_env", "api_key_keyring",
                        "api_key_ref", "credential_id"):
                if key in body:
                    setattr(new, key, body[key])
    return new


__all__ = [
    "VERSION",
    "ModelPolicyError",
    "PROVENANCE_DOCUMENTED",
    "PROVENANCE_OBSERVED",
    "PROVENANCE_UNKNOWN",
    "PROVENANCES",
    "Measurement",
    "make_measurement",
    "CARD_FIELDS",
    "CARD_FIELD_NAMES",
    "PRICE_FIELDS",
    "CapabilityCard",
    "CapabilityStore",
    "Route",
    "PolicyConstraints",
    "FixedModelPin",
    "HybridConsent",
    "consent_from_cfg",
    "CustomRule",
    "POLICY_MODES",
    "HARD_INVARIANTS",
    "mode_matrix",
    "explain_mode",
    "RouteDecision",
    "resolve_route",
    "TASK_TYPES",
    "TASK_PROFILES",
    "normalize_task_type",
    "TaskRecommendation",
    "recommend_settings",
    "recommendation_current",
    "ModelPolicy",
    "ConfigPolicyResolution",
    "cfg_policy_mode",
    "explicit_profile_selection",
    "mark_explicit_profile_selection",
    "policy_signature",
    "EconomySettings",
    "validate_economy_settings",
    "economy_settings_from_cfg",
    "economy_context_from_cfg",
    "route_for_profile",
    "routes_from_cfg",
    "resolve_cfg_route",
    "apply_route_to_cfg",
]
