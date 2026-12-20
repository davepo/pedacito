"""WP-9306 workstream A: cache/tier/batch accounting tests (offline).

Covers the frozen accounting boundary from plan §4: batch claims return
``batch_unavailable`` until a qualified asynchronous adapter exists;
requested vs wire-requested vs provider-accepted tiers stay independent;
WP-9617 cache economics (minimums, writes, storage, non-stacking) are
reused, not reimplemented; WP-9619 field presence/overlap/unknown/strict
semantics survive; WP-9621 settled counters count once and late corrections
stay idempotent; and ``usage_reporting.economy_spend_evidence`` is strictly
read-only. Simulated fixtures only; no network, no paid probes.
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing
from pedacito import provider_cache_policy as pcp
from pedacito import usage_reporting as ur
from pedacito.config import Config

HOSTED = "https://api.acme.test/v1"


# ---------------------------------------------------------------------------
# Batch boundary (WP-9306 §4)
# ---------------------------------------------------------------------------

def test_batch_unavailable_without_qualified_async_adapter():
    assert pcp.batch_tier_status() == "batch_unavailable"
    assert pcp.economy_tier_recommendation("batch") \
        == "batch_unavailable"
    assert pcp.economy_tier_recommendation("async") \
        == "batch_unavailable"
    assert pcp.economy_tier_recommendation("asynchronous") \
        == "batch_unavailable"


def test_economy_tier_recommendation_synchronous_alternatives():
    # Standard always survives; flex needs a documented capability.
    assert pcp.economy_tier_recommendation("standard") == "standard"
    assert pcp.economy_tier_recommendation("flex",
                                           latency_tolerant=True) \
        == "standard"          # capability unknown -> conservative fallback
    cap = SimpleNamespace(supports_batch=False, supports_flex=True,
                          supports_async=False,
                          latency_tolerant_tiers=("flex",),
                          route=SimpleNamespace(model="m"))
    assert pcp.economy_tier_recommendation("flex", capability=cap,
                                           latency_tolerant=True) == "flex"
    # Even a documented batch capability never unlocks synchronous batch
    # claims without a qualified adapter.
    cap_batch = SimpleNamespace(supports_batch=True, supports_flex=False,
                                supports_async=True,
                                latency_tolerant_tiers=("batch",),
                                route=SimpleNamespace(model="m"))
    assert pcp.batch_tier_status(capability=cap_batch) \
        == "batch_unavailable"
    assert pcp.economy_tier_recommendation("batch", capability=cap_batch,
                                           latency_tolerant=True) \
        == "batch_unavailable"


def test_legacy_tier_contract_preserved_for_qualified_work():
    # WP-9617 decide_service_tier is untouched: legacy latency-tolerant
    # batch selection still works for qualified capabilities.
    cap = SimpleNamespace(supports_batch=True, supports_flex=False,
                          supports_async=True,
                          latency_tolerant_tiers=("batch",),
                          route=SimpleNamespace(model="m"))
    dec = pcp.decide_service_tier(cap, "batch", latency_tolerant=True)
    assert dec.delivered_tier == "batch" and dec.discount_applies
    dec2 = pcp.decide_service_tier(cap, "batch", latency_tolerant=False)
    assert dec2.delivered_tier == "standard"
    assert "not_latency_tolerant" in dec2.reason_code
    dec3 = pcp.decide_service_tier(None, "priority")
    assert dec3.delivered_tier == "standard"
    assert dec3.reason_code == "priority_tier_unqualified"


# ---------------------------------------------------------------------------
# Cache economics reuse (WP-9617 primitives, WP-9306 §4)
# ---------------------------------------------------------------------------

def _catalog_route_with_price():
    cat = pcp.documented_catalog()
    for models in pcp.tier1_routes().values():
        for route in models.values():
            price = cat.lookup_price(route)
            if price is not None:
                cap = cat.lookup_capability(route)
                return route, price, cap
    raise AssertionError("documented catalog has no priced route")


def test_cache_economics_unknown_evidence_strict_refusal():
    route = pcp.Route(provider="acme", endpoint=HOSTED, model="m",
                      version="2026-12", region="global")
    # Strict callers fail closed on unknown pricing/capability evidence.
    with pytest.raises(pcp.CachePolicyRefusal):
        pcp.evaluate_cache_economics(route, None, None, prefix_tokens=2000,
                                     expected_calls=3, strict=True)
    # Non-strict stays conservative: no invented cache savings.
    res = pcp.evaluate_cache_economics(route, None, None, prefix_tokens=2000,
                                       expected_calls=3, strict=False)
    assert res.decision in ("no-cache", "unsupported")
    assert res.cache_exact_usd is None


def test_cache_economics_reuses_documented_catalog():
    route, price, cap = _catalog_route_with_price()
    res = pcp.evaluate_cache_economics(route, cap, price,
                                       prefix_tokens=10,   # below minimums
                                       expected_calls=1)
    assert isinstance(res, pcp.CacheEconomics)
    assert res.decision in ("cache", "no-cache", "unsupported")
    # Money fields are exact Decimals or None (unknown), never floats.
    for field in ("no_cache_exact_usd", "cache_exact_usd",
                  "creation_exact_usd", "read_exact_usd",
                  "storage_exact_usd"):
        val = getattr(res, field)
        assert val is None or isinstance(val, Decimal)


def test_cache_minimum_prefix_blocks_cheap_cache_claim():
    route, price, cap = _catalog_route_with_price()
    below = pcp.evaluate_cache_economics(route, cap, price,
                                         prefix_tokens=1,
                                         expected_calls=2)
    at_least = pcp.evaluate_cache_economics(route, cap, price,
                                            prefix_tokens=1_000_000,
                                            expected_calls=2)
    # A 1-token prefix can never meet provider minimums; the catalog-aware
    # evaluation must not claim cache savings there.
    assert below.decision in ("no-cache", "unsupported") or \
        (below.creation_exact_usd == Decimal(0)
         and below.cache_exact_usd is None)
    assert isinstance(at_least.creation_exact_usd, Decimal)


# ---------------------------------------------------------------------------
# WP-9619 field presence / overlap / unknown / strict
# ---------------------------------------------------------------------------

def test_explicit_zero_is_not_missing_usage():
    zero = pcp.normalize_usage(
        "openai", {"prompt_tokens": 0, "completion_tokens": 0})
    missing = pcp.normalize_usage("openai", None)
    assert zero.fresh_input_tokens == 0
    assert zero.output_tokens == 0
    assert missing.fresh_input_tokens is None
    assert missing.output_tokens is None
    assert missing.missing_fields
    assert not missing.complete


def test_anthropic_disjoint_cache_fields_never_double_counted():
    norm = pcp.normalize_usage("anthropic", {
        "input_tokens": 10,
        "cache_creation_input_tokens": 20,
        "cache_read_input_tokens": 30,
        "output_tokens": 5,
    })
    assert norm.fresh_input_tokens == 10
    assert norm.cache_write_tokens == 20
    assert norm.cache_read_tokens == 30
    assert norm.output_tokens == 5
    assert norm.total_billed_tokens is None or \
        norm.total_billed_tokens == 10 + 20 + 30 + 5


def test_partial_malformed_usage_stays_unknown():
    partial = pcp.normalize_usage("openai", {"prompt_tokens": 10})
    assert partial.output_tokens is None
    assert not partial.complete
    malformed = pcp.normalize_usage("openai", {"prompt_tokens": "abc"})
    assert malformed.fresh_input_tokens is None or \
        "prompt_tokens" in malformed.unknown_components


# ---------------------------------------------------------------------------
# Settled counters once + late corrections idempotent (WP-9621 preserved)
# ---------------------------------------------------------------------------

def _cfg(tmp_path):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "m"
    cfg.provider = "acme"
    cfg.log_events = False
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 0.0
    cfg.sources["price_input_per_mtok"] = "test"
    cfg.sources["price_output_per_mtok"] = "test"
    return cfg


def test_settled_counter_once_and_correction_idempotent(tmp_path):
    from pedacito import session_cutover as sc

    ledger = billing.create_task_ledger(
        "task_acct", max_cost_usd=0.0, strict=False,
        ledger_path=tmp_path / "acct.json", project_id="proj_wp9306")
    cfg = _cfg(tmp_path)
    pol = {"schema": sc.POLICY_SCHEMA, "revision": 0, "enabled": True,
           "initial_route": "main",
           "rules": [{"id": "spend", "metric": "settled_micro_usd",
                      "operator": "gte", "threshold": 10_000_000,
                      "destination": "alt"}]}
    cfg.profiles = {
        "main": {"base_url": HOSTED, "model": "m", "provider": "acme",
                 "tier": "hosted", "context_tokens": 400000,
                 "api_key": "sk-test-000000000000"},
        "alt": {"base_url": HOSTED, "model": "m-alt", "provider": "acme",
                "tier": "hosted", "context_tokens": 400000,
                "api_key": "sk-test-000000000000"},
    }
    sc.save_policy(ledger, cfg, pol, expected_revision=0,
                   authority=sc.owner_authority())
    q = billing.quote_attempt(
        cfg, payload={"model": "m",
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model="m")
    rid = ledger.reserve(q)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        q, {"prompt_tokens": 10_000_000, "completion_tokens": 0})
    ledger.settle(rid, cost)
    ledger.settle(rid, cost)               # late duplicate correction
    ledger.settle(rid, cost)
    q2 = billing.quote_attempt(
        cfg, payload={"model": "m",
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model="m")
    prep = sc.prepare_attempt(ledger, cfg, q2)
    settled = prep["counters"]["settled_micro_usd"]
    assert settled["value"] == 10_000_000  # counted exactly once


# ---------------------------------------------------------------------------
# Read-only economy evidence (WP-9306 §2 dispatch/persistence)
# ---------------------------------------------------------------------------

def test_economy_spend_evidence_is_read_only(tmp_path):
    ledger = billing.create_task_ledger(
        "task_ev", max_cost_usd=1.0, strict=False,
        ledger_path=tmp_path / "ev.json", project_id="proj_wp9306")
    before_bytes = Path(ledger.ledger_path).read_bytes()
    with ledger._locked_state(mutate=False) as state:
        rev_before = int(state.get("revision") or 0)
    evidence = ur.economy_spend_evidence(ledger)
    assert evidence["read_only"] is True
    assert evidence["settlement_authoritative"] is False
    assert evidence["status"]
    # Zero inference: bytes and revision are invariant under viewing.
    assert Path(ledger.ledger_path).read_bytes() == before_bytes
    with ledger._locked_state(mutate=False) as state:
        assert int(state.get("revision") or 0) == rev_before
    # Projected/display-rounded values never substitute for reservations.
    assert Decimal(str(evidence["amount_usd"])) >= 0 \
        if evidence["amount_usd"] is not None else True