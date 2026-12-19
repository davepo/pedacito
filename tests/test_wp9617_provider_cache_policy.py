"""WP-9617 provider cache policy and billing optimization tests.

All fixtures are sanitized/offline.  No hosted call is made and no
``live-verified`` claim is produced by any fixture or catalog record.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from pedacito import provider_cache_policy as pcp


AS_OF = "2026-12-19"


def _dec(value) -> Decimal:
    return Decimal(str(value))


def _routes():
    return pcp.tier1_routes()


def _auth(route, *, instance_id="inst-1", max_retention=86400,
          expires_at=None, authorized=True):
    return pcp.StorageAuthorization(
        authorized=authorized,
        route=route,
        instance_id=instance_id,
        max_retention_seconds=max_retention,
        expires_at=expires_at,
        grant_id="grant-wp9617",
    )


def test_dated_exact_route_records_and_lookup_boundaries():
    route = pcp.Route(
        provider="example", endpoint="https://api.example.test/v1/",
        model="model-a", version="2026-01", region="us-east",
        service_tier="standard")
    # Endpoint trailing slash is normalized; callers must match all five keys.
    assert route.endpoint == "https://api.example.test/v1"
    cat = pcp.PolicyCatalog()
    cat.register_price(pcp.PriceRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="2.00", evidence="documented"))
    cat.register_price(pcp.PriceRecord(
        route=route, effective_from="2026-06-01", observed_at="2026-06-01",
        input_per_mtok="3.00", output_per_mtok="4.00", evidence="documented"))
    cat.register_capability(pcp.CapabilityRecord(
        route=route, effective_from="2026-06-01", observed_at="2026-06-01",
        evidence="documented", cache_mode="explicit",
        supports_explicit_cache=True, min_prefix_tokens=100))

    assert cat.lookup_price(route, as_of="2025-12-31") is None
    old = cat.lookup_price(route, as_of="2026-03-01")
    assert old is not None and old.input_per_mtok == Decimal("1.00")
    new = cat.lookup_price(route, as_of=AS_OF)
    assert new is not None and new.input_per_mtok == Decimal("3.00")
    assert cat.lookup_capability(route, as_of="2026-03-01") is None
    assert cat.lookup_capability(route, as_of=AS_OF) is not None

    # Any difference in provider/endpoint/model/version/region/tier is unknown.
    variants = [
        pcp.Route("other", route.endpoint, route.model, route.version, route.region),
        pcp.Route(route.provider, "https://other.example.test/v1", route.model,
                  route.version, route.region),
        pcp.Route(route.provider, route.endpoint, "model-b", route.version, route.region),
        pcp.Route(route.provider, route.endpoint, route.model, "2026-02", route.region),
        pcp.Route(route.provider, route.endpoint, route.model, route.version, "eu-west"),
        route.with_tier("batch"),
    ]
    for variant in variants:
        assert cat.lookup_price(variant, as_of=AS_OF) is None
        assert cat.price_status(variant, as_of=AS_OF) == "unknown"

    # Explicit zero prices are known, not unknown.
    zero_route = route.with_tier("priority")
    cat.register_price(pcp.PriceRecord(
        route=zero_route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="0", output_per_mtok="0",
        cache_read_per_mtok="0", cache_write_per_mtok="0",
        cache_storage_per_mtok_hour="0", evidence="documented"))
    assert cat.price_status(zero_route, as_of=AS_OF) == "explicit_zero"

    # Evidence labels cannot fabricate live-verified offline.
    with pytest.raises(ValueError):
        pcp.PriceRecord(route=route, effective_from="2026-01-01",
                        observed_at="2026-01-01", input_per_mtok="1",
                        output_per_mtok="1", evidence="live-verified")
    with pytest.raises(ValueError):
        pcp.CapabilityRecord(route=route, effective_from="2026-01-01",
                             observed_at="2026-01-01", evidence="live-verified")


def test_exact_decimal_micro_arithmetic_fractional_and_many_tiny_calls():
    tiny = pcp.token_cost_exact_usd(1, "0.30")
    assert tiny == Decimal("0.0000003")
    assert pcp.ceil_micro_usd(tiny) == 1
    assert pcp.round_micro_usd(tiny) == 0
    # Accumulation stays exact Decimal (no binary-float drift).
    many = sum((pcp.token_cost_exact_usd(1, "0.30") for _ in range(1000)), Decimal("0"))
    assert many == Decimal("0.0003")
    assert pcp.round_micro_usd(many) == 300
    assert pcp.ceil_micro_usd(many) == 300
    assert pcp.micro_to_usd(300) == Decimal("0.000300")

    # Fractional rate / token boundary through real settlement.
    route = pcp.Route("custom", "https://api.custom.test/v1", "m", "1", "global")
    price = pcp.PriceRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="0.333333", output_per_mtok="1.000001",
        evidence="documented")
    cat = pcp.PolicyCatalog(prices=[price])
    usage = {"prompt_tokens": 7, "completion_tokens": 3}
    settled = pcp.settle_usage(route, usage, catalog=cat, as_of=AS_OF,
                               requested_tier="standard", delivered_tier="standard")
    expected = (Decimal(7) * Decimal("0.333333") / Decimal("1000000")
                + Decimal(3) * Decimal("1.000001") / Decimal("1000000"))
    assert settled.status == "settled"
    assert settled.total_exact_usd == expected
    assert settled.total_micro_usd == pcp.round_micro_usd(expected)
    assert settled.reservation_equivalent_micro_usd == pcp.ceil_micro_usd(expected)


def test_documented_catalog_covers_tier1_tier2_and_is_never_live():
    cat = pcp.documented_catalog()
    routes = _routes()
    for platform in pcp.TIER1_PLATFORMS:
        native = routes[platform]["native"]
        assert cat.lookup_price(native, as_of=AS_OF) is not None
        assert cat.lookup_capability(native, as_of=AS_OF) is not None
    # Qwen native and compatible are distinct records with distinct capabilities.
    qn = routes["alibaba_qwen"]["native"]
    qc = routes["alibaba_qwen"]["compatible"]
    assert qn != qc
    assert cat.lookup_capability(qn, as_of=AS_OF).supports_automatic_cache is True
    compat_cap = cat.lookup_capability(qc, as_of=AS_OF)
    assert compat_cap.supports_automatic_cache is False
    assert compat_cap.cache_mode == "unknown"
    # Provider-specific documented details.
    gm = cat.lookup_capability(routes["google_ai_studio"]["native"], as_of=AS_OF)
    assert gm.cache_mode == "both" and gm.cache_write_ttls_seconds
    assert gm.supports_reasoning_control and gm.supports_batch
    ds = cat.lookup_capability(routes["deepseek"]["native"], as_of=AS_OF)
    assert ds.cache_mode == "implicit" and ds.supports_explicit_cache is False
    oa = cat.lookup_capability(routes["openai"]["native"], as_of=AS_OF)
    assert oa.supports_batch and oa.supports_flex
    assert "continuation" in oa.continuation_billing_policy
    an = cat.lookup_capability(routes["anthropic"]["native"], as_of=AS_OF)
    assert an.cache_mode == "explicit" and an.supports_cache_breakpoints
    assert an.supports_tool_cache and an.supports_batch
    qw = cat.lookup_capability(qn, as_of=AS_OF)
    assert qw.supports_reasoning_control and qw.supports_batch
    assert qw.context_tiers == (32768, 131072, 1000000)
    # Tier 2 routes present with unknown caching/price where not qualified.
    t2 = pcp.tier2_routes()
    assert cat.lookup_capability(t2["xai"], as_of=AS_OF).cache_mode == "unknown"
    assert cat.lookup_price(t2["compatible"], as_of=AS_OF) is None
    assert cat.lookup_capability(t2["openrouter"], as_of=AS_OF) is not None
    for record in list(cat.prices) + list(cat.capabilities):
        assert record.evidence in ("documented", "unsupported")
        assert record.evidence != "live-verified"


def test_five_tier1_platforms_qualified_with_honest_evidence_labels():
    cat = pcp.documented_catalog()
    matrix = pcp.qualify_tier1_matrix(cat, as_of=AS_OF)
    assert set(matrix["platforms"]) == set(pcp.TIER1_PLATFORMS)
    assert matrix["live_verified"] == []
    assert matrix["summary"]["live-verified"] == 0
    assert matrix["summary"]["simulated"] > 0
    assert matrix["summary"]["documented"] > 0
    assert matrix["summary"]["unsupported"] > 0
    expected_scenarios = {"cold", "warm", "expired", "unsupported",
                          "incomplete_receipt", "tier_change"}
    for platform, entry in matrix["platforms"].items():
        assert expected_scenarios.issubset(set(entry["scenarios"]))
        assert entry["live_verified"] == []
        assert entry["counts"]["live-verified"] == 0
        scenarios = {f["scenario"]: f for f in entry["fixtures"]}
        cold = scenarios["cold"]
        warm = scenarios["warm"]
        expired = scenarios["expired"]
        assert cold["evidence"] == "simulated"
        assert warm["evidence"] == "simulated"
        assert expired["evidence"] == "simulated"
        assert cold["live_verified"] is False
        cold_cost = _dec(cold["cost"]["total_exact_usd"])
        warm_cost = _dec(warm["cost"]["total_exact_usd"])
        assert warm_cost < cold_cost, platform
        # Expired cache shows cold miss billing (no stale hit discount).
        assert _dec(expired["cost"]["total_exact_usd"]) == cold_cost
        # Incomplete receipt remains unknown.
        incomplete = scenarios["incomplete_receipt"]
        assert incomplete["cost"]["status"] == "unknown"
        assert incomplete["receipt_complete"] is False
        # Unsupported feature is labelled unsupported, not simulated success.
        unsupported = scenarios["unsupported"]
        assert unsupported["feature_decision"]["supported"] is False
        assert unsupported["feature_decision"]["evidence"] == "unsupported"
        # Tier change records requested vs delivered and never applies discount.
        tier_change = scenarios["tier_change"]
        assert tier_change["requested_tier"] == "batch"
        assert tier_change["delivered_tier"] == "standard"
        assert tier_change["cost"]["requested_tier"] == "batch"
        assert tier_change["cost"]["delivered_tier"] == "standard"
        assert tier_change["cost"]["discount_applied"] is False
        assert _dec(tier_change["cost"]["total_exact_usd"]) == cold_cost

    # Fixtures cannot claim live-verified evidence.
    route = _routes()["openai"]["native"]
    with pytest.raises(ValueError):
        pcp.SanitizedCacheFixture(
            fixture_id="bad", platform="openai", route=route,
            scenario="cold", source="live-verified")
    with pytest.raises(ValueError):
        pcp.SanitizedCacheFixture(
            fixture_id="bad2", platform="openai", route=route,
            scenario="cold",
            observed_capabilities={"batch": {"supported": True,
                                             "evidence": "live-verified"}})
    # Output is JSON-serializable.
    json.dumps(matrix)


def test_usage_normalization_handles_overlap_without_double_charge():
    cat = pcp.documented_catalog()
    routes = _routes()

    # OpenAI: cached subset of prompt; reasoning subset of completion.
    oa = routes["openai"]["native"]
    u = pcp.normalize_usage("openai", {
        "prompt_tokens": 1000,
        "prompt_tokens_details": {"cached_tokens": 600},
        "completion_tokens": 100,
        "completion_tokens_details": {"reasoning_tokens": 50},
    })
    assert u.complete
    assert (u.fresh_input_tokens, u.cache_read_tokens, u.cache_write_tokens,
            u.output_tokens, u.reasoning_tokens) == (400, 600, 0, 100, 50)
    assert u.reasoning_included_in_output is True
    assert u.total_billed_tokens == 1100  # 400 + 600 + 100 (reasoning not extra)
    s = pcp.settle_usage(oa, {
        "prompt_tokens": 1000,
        "prompt_tokens_details": {"cached_tokens": 600},
        "completion_tokens": 100,
        "completion_tokens_details": {"reasoning_tokens": 50},
    }, catalog=cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    # 400*2.5 + 600*0.25 + 100*15 = 2650 / 1e6
    assert s.total_exact_usd == Decimal("0.00265")

    # Anthropic: fresh input, write and read are disjoint.
    an = routes["anthropic"]["native"]
    an_usage = {
        "input_tokens": 300, "cache_creation_input_tokens": 500,
        "cache_read_input_tokens": 700, "output_tokens": 200,
    }
    au = pcp.normalize_usage("anthropic", an_usage)
    assert au.complete
    assert au.total_input_tokens == 1500
    assert au.total_billed_tokens == 1700
    assert "input_cache_read_cache_write_disjoint" in au.overlap_resolved
    aset = pcp.settle_usage(an, an_usage, catalog=cat, as_of=AS_OF,
                            requested_tier="standard", delivered_tier="standard")
    # 300*15 + 500*18.75 + 700*1.5 + 200*75 = 29925 / 1e6
    assert aset.total_exact_usd == Decimal("0.029925")

    # DeepSeek: hit+miss are a disjoint breakdown of prompt_tokens.
    ds = routes["deepseek"]["native"]
    ds_usage = {
        "prompt_tokens": 1000, "prompt_cache_hit_tokens": 800,
        "prompt_cache_miss_tokens": 200, "completion_tokens": 100,
        "completion_tokens_details": {"reasoning_tokens": 30},
    }
    du = pcp.normalize_usage("deepseek", ds_usage)
    assert du.complete and du.fresh_input_tokens == 200 and du.cache_read_tokens == 800
    dset = pcp.settle_usage(ds, ds_usage, catalog=cat, as_of=AS_OF,
                            requested_tier="standard", delivered_tier="standard")
    # 200*0.28 + 800*0.028 + 100*0.42 = 120.4 / 1e6
    assert dset.total_exact_usd == Decimal("0.0001204")

    # Gemini: cached content is subset of prompt; thoughts add to candidates once.
    gm = routes["google_ai_studio"]["native"]
    gm_usage = {
        "usageMetadata": {
            "promptTokenCount": 1000, "cachedContentTokenCount": 400,
            "candidatesTokenCount": 100, "thoughtsTokenCount": 40,
            "totalTokenCount": 1140,
        }
    }
    gu = pcp.normalize_usage("google_ai_studio", gm_usage)
    assert gu.complete
    assert gu.fresh_input_tokens == 600 and gu.cache_read_tokens == 400
    assert gu.output_tokens == 140 and gu.reasoning_tokens == 40
    gset = pcp.settle_usage(gm, gm_usage, catalog=cat, as_of=AS_OF,
                            requested_tier="standard", delivered_tier="standard")
    # 600*0.30 + 400*0.075 + 140*2.5 = 560 / 1e6
    assert gset.total_exact_usd == Decimal("0.00056")

    # Invalid overlapping counts are unknown, never silently clamped.
    bad = pcp.normalize_usage("openai", {
        "prompt_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 200},
        "completion_tokens": 10,
    })
    assert bad.complete is False
    assert any("cached_tokens_exceed" in u for u in bad.unknown_components)


def test_cache_economics_one_off_loses_money_repeated_pays_off():
    cat = pcp.documented_catalog()
    an = _routes()["anthropic"]["native"]
    price = cat.lookup_price(an, as_of=AS_OF)
    cap = cat.lookup_capability(an, as_of=AS_OF)
    auth = _auth(an, max_retention=3600)

    one_off = pcp.evaluate_cache_economics(
        an, cap, price, as_of=AS_OF, prefix_tokens=10_000, expected_calls=1,
        mode="explicit", storage_authorization=auth, instance_id="inst-1",
        max_retention_seconds=3600)
    assert one_off.decision == "no-cache"
    assert one_off.no_cache_exact_usd == Decimal("0.15")
    # 10,000 * 18.75 / 1e6 creation; no reads; no extra storage charge.
    assert one_off.creation_exact_usd == Decimal("0.1875")
    assert one_off.cache_exact_usd == Decimal("0.1875")
    assert one_off.savings_exact_usd == Decimal("-0.0375")
    assert one_off.refusal_reason == "cache_not_cheaper"

    repeated = pcp.evaluate_cache_economics(
        an, cap, price, as_of=AS_OF, prefix_tokens=10_000, expected_calls=5,
        inter_call_seconds=60, mode="explicit", storage_authorization=auth,
        instance_id="inst-1", max_retention_seconds=3600)
    assert repeated.decision == "cache"
    assert repeated.no_cache_exact_usd == Decimal("0.75")
    # creation 0.1875 + 4 reads * 0.015
    assert repeated.creation_exact_usd == Decimal("0.1875")
    assert repeated.read_exact_usd == Decimal("0.06")
    assert repeated.cache_exact_usd == Decimal("0.2475")
    assert repeated.savings_exact_usd == Decimal("0.5025")
    assert repeated.hit_count == 4 and repeated.expiry_count == 0
    assert repeated.storage_authorized is True

    # Implicit caching has no write premium: one-off is a tie -> no-cache,
    # repeated warm reads pay off.
    oa = _routes()["openai"]["native"]
    oa_price = cat.lookup_price(oa, as_of=AS_OF)
    oa_cap = cat.lookup_capability(oa, as_of=AS_OF)
    imp_one = pcp.evaluate_cache_economics(
        oa, oa_cap, oa_price, as_of=AS_OF, prefix_tokens=1024, expected_calls=1,
        mode="implicit")
    assert imp_one.decision == "no-cache"
    assert imp_one.savings_exact_usd == 0
    imp_many = pcp.evaluate_cache_economics(
        oa, oa_cap, oa_price, as_of=AS_OF, prefix_tokens=1024, expected_calls=5,
        inter_call_seconds=60, mode="implicit")
    assert imp_many.decision == "cache"
    assert imp_many.savings_exact_usd > 0


def test_minimum_prefix_ttl_expiry_refresh_and_storage_costs():
    cat = pcp.documented_catalog()
    routes = _routes()

    # Minimum prefix boundary: 1024 accepted, 1023 falls back to no-cache.
    oa = routes["openai"]["native"]
    oa_price = cat.lookup_price(oa, as_of=AS_OF)
    oa_cap = cat.lookup_capability(oa, as_of=AS_OF)
    below = pcp.evaluate_cache_economics(
        oa, oa_cap, oa_price, as_of=AS_OF, prefix_tokens=1023,
        expected_calls=5, inter_call_seconds=60, mode="implicit", strict=True)
    assert below.decision == "no-cache"
    assert below.refusal_reason == "below_min_prefix"
    at_min = pcp.evaluate_cache_economics(
        oa, oa_cap, oa_price, as_of=AS_OF, prefix_tokens=1024,
        expected_calls=5, inter_call_seconds=60, mode="implicit")
    assert at_min.decision == "cache"

    # Expiry at ttl boundary: 300s TTL, calls 400s apart recreate every time.
    an = routes["anthropic"]["native"]
    an_price = cat.lookup_price(an, as_of=AS_OF)
    an_cap = cat.lookup_capability(an, as_of=AS_OF)
    auth = _auth(an, max_retention=3600)
    expired = pcp.evaluate_cache_economics(
        an, an_cap, an_price, as_of=AS_OF, prefix_tokens=10_000,
        expected_calls=3, inter_call_seconds=400, mode="explicit",
        ttl_seconds=300, storage_authorization=auth, instance_id="inst-1",
        max_retention_seconds=3600)
    assert expired.decision == "no-cache"
    assert expired.expiry_count == 2
    assert expired.creation_exact_usd == Decimal("0.5625")  # 3 creations
    assert expired.miss_exact_usd == Decimal("0.30")
    assert expired.cache_exact_usd == Decimal("0.8625")

    # Refresh before expiry adds write cost and can flip decision to no-cache.
    no_refresh = pcp.evaluate_cache_economics(
        an, an_cap, an_price, as_of=AS_OF, prefix_tokens=10_000,
        expected_calls=4, inter_call_seconds=200, mode="explicit",
        ttl_seconds=300, storage_authorization=auth, instance_id="inst-1",
        max_retention_seconds=3600)
    refreshed = pcp.evaluate_cache_economics(
        an, an_cap, an_price, as_of=AS_OF, prefix_tokens=10_000,
        expected_calls=4, inter_call_seconds=200, mode="explicit",
        ttl_seconds=300, refresh_interval_seconds=150,
        storage_authorization=auth, instance_id="inst-1",
        max_retention_seconds=3600)
    assert no_refresh.decision == "cache" and no_refresh.expiry_count == 1
    assert refreshed.decision == "no-cache"
    assert refreshed.refresh_count == 3
    assert refreshed.refresh_exact_usd == Decimal("0.5625")
    assert refreshed.cache_exact_usd > no_refresh.cache_exact_usd

    # Gemini storage liability is billed per MTok-hour and included in decision.
    gm = routes["google_ai_studio"]["native"]
    gm_price = cat.lookup_price(gm, as_of=AS_OF)
    gm_cap = cat.lookup_capability(gm, as_of=AS_OF)
    gm_auth = _auth(gm, max_retention=86400)
    low_reuse = pcp.evaluate_cache_economics(
        gm, gm_cap, gm_price, as_of=AS_OF, prefix_tokens=100_000,
        expected_calls=2, inter_call_seconds=60, ttl_seconds=3600,
        mode="explicit", storage_authorization=gm_auth,
        instance_id="inst-1", max_retention_seconds=86400)
    assert low_reuse.storage_exact_usd == Decimal("0.10")
    assert low_reuse.decision == "no-cache"
    high_reuse = pcp.evaluate_cache_economics(
        gm, gm_cap, gm_price, as_of=AS_OF, prefix_tokens=100_000,
        expected_calls=10, inter_call_seconds=60, ttl_seconds=3600,
        mode="explicit", storage_authorization=gm_auth,
        instance_id="inst-1", max_retention_seconds=86400)
    assert high_reuse.storage_exact_usd == Decimal("0.10")
    assert high_reuse.cache_exact_usd == Decimal("0.1975")
    assert high_reuse.no_cache_exact_usd == Decimal("0.30")
    assert high_reuse.decision == "cache"

    # Explicit TTL 1h uses the separate 1h write price (30.00/M).
    an_1h = pcp.evaluate_cache_economics(
        an, an_cap, an_price, as_of=AS_OF, prefix_tokens=10_000,
        expected_calls=1, ttl_seconds=3600, mode="explicit",
        storage_authorization=auth, instance_id="inst-1",
        max_retention_seconds=3600)
    assert an_1h.creation_exact_usd == Decimal("0.30")


def test_storage_authorization_retention_and_instance_boundaries():
    cat = pcp.documented_catalog()
    an = _routes()["anthropic"]["native"]
    price = cat.lookup_price(an, as_of=AS_OF)
    cap = cat.lookup_capability(an, as_of=AS_OF)
    base = dict(as_of=AS_OF, prefix_tokens=10_000, expected_calls=5,
                inter_call_seconds=60, ttl_seconds=300, mode="explicit")

    # Explicit remote storage requires authorization.
    unauth = pcp.evaluate_cache_economics(an, cap, price, **base)
    assert unauth.decision == "no-cache"
    assert unauth.refusal_reason == "remote_storage_unauthorized"
    assert unauth.storage_authorization_required is True
    assert unauth.storage_authorized is False
    with pytest.raises(pcp.UnauthorizedStorageRefusal) as exc:
        pcp.evaluate_cache_economics(an, cap, price, strict=True, **base)
    assert exc.value.reason_code == "remote_storage_unauthorized"

    good_auth = _auth(an, max_retention=3600)
    ok = pcp.evaluate_cache_economics(
        an, cap, price, storage_authorization=good_auth,
        instance_id="inst-1", max_retention_seconds=3600, **base)
    assert ok.decision == "cache"

    # Wrong exact route.
    other_route = an.with_tier("batch")
    scope = pcp.evaluate_cache_economics(
        an, cap, price, storage_authorization=_auth(other_route),
        instance_id="inst-1", **base)
    assert scope.decision == "no-cache"
    assert scope.refusal_reason == "storage_scope_mismatch"

    # Different instance boundary.
    inst = pcp.evaluate_cache_economics(
        an, cap, price, storage_authorization=good_auth,
        instance_id="inst-2", **base)
    assert inst.refusal_reason == "instance_boundary_violation"
    same_inst = pcp.evaluate_cache_economics(
        an, cap, price, storage_authorization=good_auth,
        instance_id="inst-1", same_instance=False, **base)
    assert same_inst.refusal_reason == "instance_boundary_violation"

    # Expired authorization.
    expired_auth = _auth(an, max_retention=3600, expires_at="2026-12-18")
    exp = pcp.evaluate_cache_economics(
        an, cap, price, storage_authorization=expired_auth,
        instance_id="inst-1", **base)
    assert exp.refusal_reason == "authorization_expired"

    # Retention boundary below requested TTL.
    short_auth = _auth(an, max_retention=120)
    retained = pcp.evaluate_cache_economics(
        an, cap, price, storage_authorization=short_auth,
        instance_id="inst-1", **base)
    assert retained.decision == "no-cache"
    assert retained.refusal_reason == "retention_boundary_exceeded"
    with pytest.raises(pcp.CachePolicyRefusal):
        pcp.evaluate_cache_economics(
            an, cap, price, storage_authorization=short_auth,
            instance_id="inst-1", strict=True, **base)

    # Implicit caching does not need explicit remote-storage authorization,
    # but still honors the retention boundary.
    oa = _routes()["openai"]["native"]
    oa_price = cat.lookup_price(oa, as_of=AS_OF)
    oa_cap = cat.lookup_capability(oa, as_of=AS_OF)
    implicit = pcp.evaluate_cache_economics(
        oa, oa_cap, oa_price, as_of=AS_OF, prefix_tokens=2048,
        expected_calls=5, inter_call_seconds=60, mode="implicit")
    assert implicit.decision == "cache"
    implicit_boundary = pcp.evaluate_cache_economics(
        oa, oa_cap, oa_price, as_of=AS_OF, prefix_tokens=2048,
        expected_calls=5, inter_call_seconds=60, mode="implicit",
        max_retention_seconds=120)
    assert implicit_boundary.decision == "no-cache"
    assert implicit_boundary.refusal_reason == "retention_boundary_exceeded"


def test_worst_case_liability_reservation_miss_storage_and_cap():
    cat = pcp.documented_catalog()
    routes = _routes()
    an = routes["anthropic"]["native"]
    auth = _auth(an, max_retention=3600)

    res = pcp.reserve_liability(
        an, catalog=cat, as_of=AS_OF, input_tokens_max=20_000,
        max_output_tokens=1_000, prefix_tokens=10_000,
        cache_mode="explicit", ttl_seconds=300,
        requested_tier="standard", storage_authorization=auth,
        instance_id="inst-1", max_retention_seconds=3600,
        outstanding_storage_exact_usd="0.05")
    assert res.status == "reserved"
    assert res.discount_assumed is False
    assert res.reservation_tier == "standard"
    assert res.input_miss_exact_usd == Decimal("0.30")
    assert res.output_exact_usd == Decimal("0.075")
    assert res.cache_creation_exact_usd == Decimal("0.1875")
    assert res.new_storage_exact_usd == Decimal("0")
    assert res.outstanding_storage_exact_usd == Decimal("0.05")
    assert res.total_exact_usd == Decimal("0.6125")
    assert res.total_micro_usd == 612_500
    assert res.cap_micro_usd == pcp.MAX_LIABILITY_RESERVATION_MICRO_USD
    assert res.cap_micro_usd == 2_000_000
    assert res.headroom_micro_usd == 2_000_000 - 612_500
    assert pcp.MAX_LIABILITY_RESERVATION_USD == Decimal("2.00")

    # Gemini full requested-TTL storage liability is reserved even for a hit plan.
    gm = routes["google_ai_studio"]["native"]
    gm_auth = _auth(gm, max_retention=86400)
    gm_res = pcp.reserve_liability(
        gm, catalog=cat, as_of=AS_OF, input_tokens_max=100_000,
        max_output_tokens=1_000, prefix_tokens=100_000,
        cache_mode="explicit", ttl_seconds=3600,
        storage_authorization=gm_auth, instance_id="inst-1",
        max_retention_seconds=86400)
    assert gm_res.status == "reserved"
    assert gm_res.input_miss_exact_usd == Decimal("0.03")
    assert gm_res.output_exact_usd == Decimal("0.0025")
    assert gm_res.cache_creation_exact_usd == Decimal("0.03")
    assert gm_res.new_storage_exact_usd == Decimal("0.10")
    assert gm_res.total_exact_usd == Decimal("0.1625")
    assert gm_res.total_micro_usd == 162_500

    # Worst-case cap USD 2.00 refuses before dispatch.
    with pytest.raises(pcp.LiabilityCapRefusal) as exc:
        pcp.reserve_liability(
            an, catalog=cat, as_of=AS_OF, input_tokens_max=1_000_000,
            max_output_tokens=1_000, requested_tier="standard")
    assert exc.value.reason_code == "liability_cap_exceeded"
    refused = pcp.reserve_liability(
        an, catalog=cat, as_of=AS_OF, input_tokens_max=1_000_000,
        max_output_tokens=1_000, requested_tier="standard", strict=False)
    assert refused.status == "refused"
    assert refused.reason_code == "liability_cap_exceeded"
    assert refused.total_micro_usd > refused.cap_micro_usd

    # Unbounded output / missing input bound is refused under strict limits.
    with pytest.raises(pcp.CachePolicyRefusal) as exc2:
        pcp.reserve_liability(
            an, catalog=cat, as_of=AS_OF, input_tokens_max=1_000,
            max_output_tokens=None)
    assert exc2.value.reason_code == "unbounded_output"
    unk = pcp.reserve_liability(
        an, catalog=cat, as_of=AS_OF, input_tokens_max=1_000,
        max_output_tokens=None, strict=False)
    assert unk.status == "unknown"

    # Continuation IDs never reduce liability.
    with_cont = pcp.reserve_liability(
        an, catalog=cat, as_of=AS_OF, input_tokens_max=20_000,
        max_output_tokens=1_000, prefix_tokens=10_000,
        cache_mode="explicit", ttl_seconds=300,
        storage_authorization=auth, instance_id="inst-1",
        outstanding_storage_exact_usd="0.05",
        continuation_id="resp_123", max_retention_seconds=3600)
    assert with_cont.total_micro_usd == res.total_micro_usd
    assert with_cont.continuation_reduced_liability is False
    assert with_cont.continuation_id == "resp_123"

    # Explicit cache creation/storage still requires authorization before reserve.
    with pytest.raises(pcp.UnauthorizedStorageRefusal):
        pcp.reserve_liability(
            an, catalog=cat, as_of=AS_OF, input_tokens_max=20_000,
            max_output_tokens=1_000, prefix_tokens=10_000,
            cache_mode="explicit", ttl_seconds=300)


def test_service_tier_eligibility_and_requested_vs_delivered_billing():
    cat = pcp.documented_catalog()
    routes = _routes()
    oa = routes["openai"]["native"]
    oa_cap = cat.lookup_capability(oa, as_of=AS_OF)

    # Interactive work cannot use batch/flex; strict refuses.
    ineligible = pcp.decide_service_tier(oa_cap, "batch", latency_tolerant=False)
    assert ineligible.eligible is False
    assert ineligible.requested_tier == "batch"
    assert ineligible.delivered_tier == "standard"
    assert ineligible.discount_applies is False
    assert ineligible.reason_code == "not_latency_tolerant"
    with pytest.raises(pcp.IneligibleTierRefusal) as exc:
        pcp.decide_service_tier(oa_cap, "batch", latency_tolerant=False, strict=True)
    assert exc.value.reason_code == "not_latency_tolerant"

    eligible = pcp.decide_service_tier(oa_cap, "batch", latency_tolerant=True)
    assert eligible.eligible is True
    assert eligible.delivered_tier == "batch"
    assert eligible.discount_applies is True
    flex = pcp.decide_service_tier(oa_cap, "flex", latency_tolerant=True)
    assert flex.eligible and flex.delivered_tier == "flex"

    # DeepSeek does not document batch; even latency-tolerant work stays standard.
    ds = routes["deepseek"]["native"]
    ds_cap = cat.lookup_capability(ds, as_of=AS_OF)
    ds_batch = pcp.decide_service_tier(ds_cap, "batch", latency_tolerant=True)
    assert ds_batch.eligible is False and ds_batch.delivered_tier == "standard"
    assert ds_batch.reason_code == "tier_unsupported"

    # Reservation for eligible batch still uses standard non-discounted pricing.
    res = pcp.reserve_liability(
        oa, catalog=cat, as_of=AS_OF, input_tokens_max=1_000,
        max_output_tokens=100, requested_tier="batch", latency_tolerant=True)
    assert res.status == "reserved"
    assert res.requested_tier == "batch"
    assert res.planned_tier == "batch"
    assert res.reservation_tier == "standard"
    assert res.discount_assumed is False
    # standard: 1000*2.5 + 100*15 = 4000 / 1e6 -> $0.004
    assert res.total_exact_usd == Decimal("0.004")
    with pytest.raises(pcp.IneligibleTierRefusal):
        pcp.reserve_liability(
            oa, catalog=cat, as_of=AS_OF, input_tokens_max=1_000,
            max_output_tokens=100, requested_tier="batch", latency_tolerant=False)

    usage = {"prompt_tokens": 1_000, "completion_tokens": 100}
    # Confirmed delivered batch -> discount applies once.
    batch = pcp.settle_usage(oa, {**usage, "service_tier": "batch"}, catalog=cat,
                             as_of=AS_OF, requested_tier="batch",
                             delivered_tier="batch")
    assert batch.status == "settled"
    assert batch.requested_tier == "batch" and batch.delivered_tier == "batch"
    assert batch.delivered_tier_confirmed is True
    assert batch.discount_applied is True
    assert batch.price_tier_used == "batch"
    assert batch.total_exact_usd == Decimal("0.002")

    # Requested batch but delivered standard (downgrade) -> standard price.
    downgraded = pcp.settle_usage(oa, usage, catalog=cat, as_of=AS_OF,
                                  requested_tier="batch", delivered_tier="standard")
    assert downgraded.discount_applied is False
    assert downgraded.price_tier_used == "standard"
    assert downgraded.total_exact_usd == Decimal("0.004")
    assert any("tier_mismatch" in r for r in downgraded.reasons)

    # Unconfirmed delivered tier -> standard conservatively.
    unconfirmed = pcp.settle_usage(oa, usage, catalog=cat, as_of=AS_OF,
                                   requested_tier="batch")
    assert unconfirmed.delivered_tier == "standard"
    assert unconfirmed.delivered_tier_confirmed is False
    assert unconfirmed.discount_applied is False
    assert unconfirmed.total_exact_usd == Decimal("0.004")

    # Requested standard but receipt claims batch -> no unrequested discount.
    surprising = pcp.settle_usage(oa, usage, catalog=cat, as_of=AS_OF,
                                  requested_tier="standard", delivered_tier="batch")
    assert surprising.price_tier_used == "standard"
    assert surprising.discount_applied is False
    assert surprising.total_exact_usd == Decimal("0.004")
    assert surprising.delivered_tier == "batch"


def test_missing_price_or_usage_stays_unknown_and_strict_refuses():
    cat = pcp.documented_catalog()
    routes = _routes()
    oa = routes["openai"]["native"]

    # Missing usage.
    missing_usage = pcp.settle_usage(oa, {}, catalog=cat, as_of=AS_OF,
                                     requested_tier="standard",
                                     delivered_tier="standard")
    assert missing_usage.status == "unknown"
    assert missing_usage.total_exact_usd is None
    assert missing_usage.count_confidence == "unknown"
    with pytest.raises(pcp.UnknownPricingRefusal) as exc:
        pcp.settle_usage(oa, {}, catalog=cat, as_of=AS_OF, strict=True)
    assert exc.value.reason_code == "unknown_usage"

    # Incomplete receipt (one required field absent) never guesses zero.
    partial = pcp.settle_usage(oa, {"prompt_tokens": 100}, catalog=cat,
                               as_of=AS_OF, requested_tier="standard",
                               delivered_tier="standard")
    assert partial.status == "unknown"
    assert any("output" in u for u in partial.unknown_components)
    with pytest.raises(pcp.UnknownPricingRefusal):
        pcp.settle_usage(oa, {"prompt_tokens": 100}, catalog=cat,
                         as_of=AS_OF, strict=True)

    # Missing exact route price.
    unknown_route = pcp.Route("unknown", "https://api.unknown.test/v1",
                              "x", "1", "global")
    no_price = pcp.settle_usage(
        unknown_route, {"prompt_tokens": 100, "completion_tokens": 10},
        catalog=cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    assert no_price.status == "unknown"
    assert "price_unknown" in no_price.unknown_components
    with pytest.raises(pcp.UnknownPricingRefusal) as exc:
        pcp.settle_usage(
            unknown_route, {"prompt_tokens": 100, "completion_tokens": 10},
            catalog=cat, as_of=AS_OF, strict=True)
    assert exc.value.reason_code == "unknown_price"

    # Qwen compatible has input/output price but no cache read price:
    # cached tokens -> unknown component rather than silent fallback.
    qc = routes["alibaba_qwen"]["compatible"]
    q_compat = pcp.settle_usage(
        qc, {"prompt_tokens": 1000,
             "prompt_tokens_details": {"cached_tokens": 400},
             "completion_tokens": 10}, catalog=cat, as_of=AS_OF,
        requested_tier="standard", delivered_tier="standard")
    assert q_compat.status == "unknown"
    assert "cache_read_price_unknown" in q_compat.unknown_components

    # Missing cache storage price for a per-hour billed explicit cache.
    route = pcp.Route("custom", "https://api.custom.test/v1", "m", "1", "global")
    cap = pcp.CapabilityRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        evidence="documented", cache_mode="explicit",
        supports_explicit_cache=True, min_prefix_tokens=10,
        cache_write_ttls_seconds=(300,), default_cache_ttl_seconds=300,
        max_cache_ttl_seconds=300, cache_storage_billing="per_mtok_hour",
        requires_explicit_remote_storage=True, max_retention_seconds=3600)
    price = pcp.PriceRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="2.00",
        cache_write_per_mtok="1.25", cache_read_per_mtok="0.10",
        cache_storage_per_mtok_hour=None, evidence="documented")
    econ = pcp.evaluate_cache_economics(
        route, cap, price, as_of=AS_OF, prefix_tokens=1000,
        expected_calls=5, mode="explicit", ttl_seconds=300,
        storage_authorization=_auth(route), instance_id="inst-1")
    assert econ.decision == "no-cache"
    assert econ.refusal_reason == "unknown_cache_storage_price"

    # Explicitly zero prices are real zero, not unknown.
    zero_route = route
    zero_price = pcp.PriceRecord(
        route=zero_route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="0", output_per_mtok="0", evidence="documented")
    zero_cat = pcp.PolicyCatalog(prices=[zero_price])
    zero = pcp.settle_usage(
        zero_route, {"prompt_tokens": 100, "completion_tokens": 10},
        catalog=zero_cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    assert zero.status == "settled"
    assert zero.total_exact_usd == Decimal("0")
    assert zero.total_micro_usd == 0


def test_aggregator_upstream_tracking_affinity_price_retention_and_fallback():
    cat = pcp.documented_catalog()
    requested = pcp.tier2_routes()["openrouter"]
    auth_upstream = pcp.Route(
        provider="deepseek", endpoint="https://api.deepseek.com",
        model="deepseek/deepseek-v4-flash", version="2026-12",
        region="global", service_tier="standard")
    meta = {
        "upstream_provider": "deepseek",
        "upstream_model": "deepseek/deepseek-v4-flash",
        "upstream_endpoint": "https://api.deepseek.com",
        "upstream_version": "2026-12",
        "upstream_region": "global",
        "upstream_service_tier": "standard",
        "affinity_key": "aff-1",
        "retention_seconds": 600,
    }
    ok = pcp.resolve_aggregator_route(
        requested, meta, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(auth_upstream,), pinned_upstream=auth_upstream,
        allow_fallback=False, prior_upstream=auth_upstream,
        prior_affinity_key="aff-1", max_retention_seconds=3600,
        require_price=True)
    assert ok.decision == "allow"
    assert ok.upstream_provider == "deepseek"
    assert ok.upstream_model == "deepseek/deepseek-v4-flash"
    assert ok.upstream_route == auth_upstream
    assert ok.affinity_key == "aff-1" and ok.affinity_preserved is True
    assert ok.fallback_used is False and ok.fallback_authorized is False
    assert ok.route_changed is False and ok.cache_warm is True
    assert ok.retention_seconds == 600 and ok.retention_status == "within"
    # Price comes from the aggregator-specific upstream record (0.32), never
    # the direct DeepSeek API price (0.28).
    assert ok.price_record is not None
    assert ok.price_record.input_per_mtok == Decimal("0.32")
    assert ok.price_record.input_per_mtok != Decimal("0.28")
    assert ok.evidence == "simulated"

    # Affinity change on same upstream invalidates warm reuse tracking.
    affinity_change = pcp.resolve_aggregator_route(
        requested, {**meta, "affinity_key": "aff-2"}, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(auth_upstream,), pinned_upstream=auth_upstream,
        prior_upstream=auth_upstream, prior_affinity_key="aff-1")
    assert affinity_change.decision == "allow"
    assert affinity_change.affinity_preserved is False
    assert affinity_change.cache_warm is False
    assert affinity_change.route_changed is False

    # Fallback to another authorized upstream is denied unless authorized.
    auth2 = pcp.Route(
        provider="anthropic", endpoint="https://api.anthropic.com/v1",
        model="claude-opus-4-6", version="2026-12", region="global")
    meta2 = {
        "upstream_provider": "anthropic",
        "upstream_model": "claude-opus-4-6",
        "upstream_endpoint": "https://api.anthropic.com/v1",
        "upstream_version": "2026-12",
        "upstream_region": "global",
        "upstream_service_tier": "standard",
        "affinity_key": "aff-9", "retention_seconds": 300,
    }
    denied = pcp.resolve_aggregator_route(
        requested, meta2, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(auth_upstream, auth2),
        pinned_upstream=auth_upstream, allow_fallback=False,
        prior_upstream=auth_upstream, prior_affinity_key="aff-1",
        max_retention_seconds=3600)
    assert denied.decision == "deny"
    assert denied.reason_code == "fallback_denied"
    assert denied.fallback_used is True and denied.fallback_authorized is False
    assert denied.route_changed is True and denied.cache_warm is False
    with pytest.raises(pcp.FallbackDeniedRefusal) as exc:
        pcp.resolve_aggregator_route(
            requested, meta2, catalog=cat, as_of=AS_OF,
            authorized_upstreams=(auth_upstream, auth2),
            pinned_upstream=auth_upstream, allow_fallback=False,
            prior_upstream=auth_upstream, strict=True)
    assert exc.value.reason_code == "fallback_denied"

    # Authorized fallback is allowed, invalidates warm cache, and still tracks
    # missing aggregator price as unknown (no direct-API price inheritance).
    allowed_fb = pcp.resolve_aggregator_route(
        requested, meta2, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(auth_upstream, auth2),
        pinned_upstream=auth_upstream, allow_fallback=True,
        prior_upstream=auth_upstream, prior_affinity_key="aff-1",
        max_retention_seconds=3600)
    assert allowed_fb.decision == "allow"
    assert allowed_fb.fallback_used is True and allowed_fb.fallback_authorized is True
    assert allowed_fb.route_changed is True and allowed_fb.cache_warm is False
    assert allowed_fb.price_record is None
    assert allowed_fb.price_status == "unknown"
    with pytest.raises(pcp.UnknownPricingRefusal):
        pcp.resolve_aggregator_route(
            requested, meta2, catalog=cat, as_of=AS_OF,
            authorized_upstreams=(auth_upstream, auth2),
            pinned_upstream=auth_upstream, allow_fallback=True,
            prior_upstream=auth_upstream, max_retention_seconds=3600,
            require_price=True, strict=True)

    # Unauthorized upstream is denied even if fallback is allowed.
    unauth_meta = {
        "upstream_provider": "rogue", "upstream_model": "rogue-1",
        "upstream_endpoint": "https://rogue.example.test/v1",
        "upstream_version": "1", "upstream_region": "global",
        "upstream_service_tier": "standard",
        "affinity_key": "aff-x", "retention_seconds": 60,
    }
    unauth = pcp.resolve_aggregator_route(
        requested, unauth_meta, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(auth_upstream,), allow_fallback=True,
        max_retention_seconds=3600)
    assert unauth.decision == "deny"
    assert unauth.reason_code == "unauthorized_fallback"
    assert unauth.fallback_authorized is False
    with pytest.raises(pcp.FallbackDeniedRefusal):
        pcp.resolve_aggregator_route(
            requested, unauth_meta, catalog=cat, as_of=AS_OF,
            authorized_upstreams=(auth_upstream,), allow_fallback=True,
            strict=True)

    # Missing upstream identification remains unknown and strict refuses.
    missing = pcp.resolve_aggregator_route(
        requested, {"affinity_key": "aff-1"}, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(auth_upstream,), max_retention_seconds=3600)
    assert missing.decision == "unknown"
    assert missing.reason_code == "upstream_route_unknown"
    with pytest.raises(pcp.CachePolicyRefusal):
        pcp.resolve_aggregator_route(
            requested, {"affinity_key": "aff-1"}, catalog=cat, as_of=AS_OF,
            authorized_upstreams=(auth_upstream,), max_retention_seconds=3600,
            strict=True)

    # Retention beyond the boundary is denied and labelled exceeded.
    exceeded = pcp.resolve_aggregator_route(
        requested, {**meta, "retention_seconds": 7200}, catalog=cat,
        as_of=AS_OF, authorized_upstreams=(auth_upstream,),
        pinned_upstream=auth_upstream, max_retention_seconds=3600)
    assert exceeded.decision == "deny"
    assert exceeded.reason_code == "retention_boundary_exceeded"
    assert exceeded.retention_status == "exceeded"
    with pytest.raises(pcp.UnauthorizedStorageRefusal):
        pcp.resolve_aggregator_route(
            requested, {**meta, "retention_seconds": 7200}, catalog=cat,
            as_of=AS_OF, authorized_upstreams=(auth_upstream,),
            pinned_upstream=auth_upstream, max_retention_seconds=3600,
            strict=True)


def test_storage_liability_ledger_tracks_and_releases_outstanding_liability():
    route = pcp.tier1_routes()["google_ai_studio"]["native"]
    ledger = pcp.StorageLiabilityLedger()
    ledger = ledger.reserve(
        "cache-1", route=route, prefix_tokens=100_000,
        storage_per_mtok_hour="1.00", created_at=1000, ttl_seconds=3600)
    assert ledger.outstanding_exact_usd(1001) == Decimal("0.1")
    assert ledger.outstanding_micro_usd(1001) == 100_000
    # Still outstanding right before expiry, released at expiry.
    assert ledger.outstanding_micro_usd(4599) == 100_000
    assert ledger.outstanding_micro_usd(4600) == 0
    expired = ledger.expire(4600)
    assert expired.entries == ()
    with pytest.raises(ValueError):
        ledger.reserve("cache-1", route=route, prefix_tokens=1,
                       storage_per_mtok_hour="1", created_at=1, ttl_seconds=1)


def test_compare_warm_continue_vs_cold_switch_includes_cold_costs_only_as_advice():
    cheaper_to_switch = pcp.compare_continue_vs_switch(
        warm_continuation_usd="0.10",
        cold_start_usd="0.03",
        context_reconstruction_tokens=1000,
        context_reconstruction_per_mtok="10",
        lost_prefix_reuse_tokens=1000,
        lost_prefix_reuse_per_mtok="10",
        reasoning_tokens=100,
        reasoning_per_mtok="10",
        retry_usd="0.002",
        verification_usd="0.003",
        expected_calls=1)
    # switch total = .03 + .01 + .01 + .001 + .002 + .003 = .056
    assert cheaper_to_switch.switch_cold_exact_usd == Decimal("0.056")
    assert cheaper_to_switch.recommendation == "switch"
    assert cheaper_to_switch.economic_recommendation_separate_from_safety is True
    assert cheaper_to_switch.cutover_requires_explicit_authorization is True

    expensive_switch = pcp.compare_continue_vs_switch(
        warm_continuation_usd="0.05", cold_start_usd="0.04",
        context_reconstruction_tokens=1000,
        context_reconstruction_per_mtok="10",
        lost_prefix_reuse_tokens=1000,
        lost_prefix_reuse_per_mtok="10")
    assert expensive_switch.switch_cold_exact_usd == Decimal("0.06")
    assert expensive_switch.recommendation == "continue"

    tie = pcp.compare_continue_vs_switch(
        warm_continuation_usd="0.06", cold_start_usd="0.04",
        context_reconstruction_tokens=1000,
        context_reconstruction_per_mtok="10",
        lost_prefix_reuse_tokens=1000,
        lost_prefix_reuse_per_mtok="10")
    assert tie.recommendation == "continue"


def test_reservation_includes_implicit_cache_storage_only_when_price_unknown_refused():
    route = pcp.tier1_routes()["openai"]["native"]
    cat = pcp.documented_catalog()
    # OpenAI implicit cache has no storage charge: standard worst-case only.
    res = pcp.reserve_liability(
        route, catalog=cat, as_of=AS_OF, input_tokens_max=2_000,
        max_output_tokens=100, prefix_tokens=2_000,
        cache_mode="implicit", ttl_seconds=300)
    assert res.status == "reserved"
    assert res.new_storage_exact_usd == Decimal("0")
    assert res.cache_creation_exact_usd == Decimal("0")
    # 2000*2.5 + 100*15 = 6500 / 1e6
    assert res.total_exact_usd == Decimal("0.0065")
    assert res.cache_enabled is True


# ---------------------------------------------------------------------------
# WP-9617 REPAIR 1 regression tests (all 7 acceptance findings)
# ---------------------------------------------------------------------------


def test_repair1_deepseek_hit_miss_mismatch_is_unknown_not_rewritten():
    cat = pcp.documented_catalog()
    ds = _routes()["deepseek"]["native"]
    for hit, miss in ((800, 150), (800, 300), (1100, 0)):
        usage = {
            "prompt_tokens": 1000,
            "prompt_cache_hit_tokens": hit,
            "prompt_cache_miss_tokens": miss,
            "completion_tokens": 100,
        }
        norm = pcp.normalize_usage("deepseek", usage)
        assert norm.complete is False, (hit, miss)
        assert "cache_hit_miss_prompt_mismatch" in norm.unknown_components
        settled = pcp.settle_usage(
            ds, usage, catalog=cat, as_of=AS_OF, requested_tier="standard",
            delivered_tier="standard")
        assert settled.status == "unknown"
        assert settled.total_exact_usd is None
        with pytest.raises(pcp.UnknownPricingRefusal):
            pcp.settle_usage(ds, usage, catalog=cat, as_of=AS_OF,
                             requested_tier="standard",
                             delivered_tier="standard", strict=True)
    # Exact equality remains complete and billed as disjoint hit+miss.
    ok_usage = {
        "prompt_tokens": 1000, "prompt_cache_hit_tokens": 800,
        "prompt_cache_miss_tokens": 200, "completion_tokens": 100,
    }
    ok = pcp.normalize_usage("deepseek", ok_usage)
    assert ok.complete is True
    assert (ok.fresh_input_tokens, ok.cache_read_tokens) == (200, 800)
    assert "cache_hit_miss_prompt_mismatch" not in ok.unknown_components


def test_repair1_gemini_openai_compat_does_not_double_charge_reasoning():
    cat = pcp.documented_catalog()
    gm = _routes()["google_ai_studio"]["native"]
    compat_usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "reasoning_tokens": 50,
        "completion_tokens_details": {"reasoning_tokens": 50},
    }
    norm = pcp.normalize_usage("google_ai_studio", compat_usage)
    assert norm.complete is True
    assert norm.fresh_input_tokens == 1000
    assert norm.output_tokens == 100  # reasoning already inside completion_tokens
    assert norm.reasoning_tokens == 50
    assert norm.total_billed_tokens == 1100
    assert "thoughts_tokens_added_to_candidates_once" not in norm.overlap_resolved
    settled = pcp.settle_usage(
        gm, compat_usage, catalog=cat, as_of=AS_OF,
        requested_tier="standard", delivered_tier="standard")
    # 1000*0.30 + 100*2.50 = 550 / 1e6 (NOT +50*2.5 on top)
    assert settled.total_exact_usd == Decimal("0.00055")

    # Wrapped usageMetadata with OpenAI-compatible fields also stays compat.
    wrapped = {"usageMetadata": {"prompt_tokens": 1000, "completion_tokens": 100,
                                 "reasoning_tokens": 50}}
    wrapped_norm = pcp.normalize_usage("google_ai_studio", wrapped)
    assert wrapped_norm.complete is True
    assert wrapped_norm.output_tokens == 100

    # Native Gemini thoughtsTokenCount is still added once to candidates.
    native = pcp.normalize_usage("google_ai_studio", {
        "usageMetadata": {
            "promptTokenCount": 1000, "candidatesTokenCount": 100,
            "thoughtsTokenCount": 40,
        }
    })
    assert native.complete is True
    assert native.output_tokens == 140
    assert "thoughts_tokens_added_to_candidates_once" in native.overlap_resolved


def test_repair1_anthropic_1h_write_rates_and_corrupted_nested_creation():
    cat = pcp.documented_catalog()
    an = _routes()["anthropic"]["native"]
    usage = {
        "input_tokens": 100,
        "cache_creation_input_tokens": 600,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 200,
            "ephemeral_1h_input_tokens": 400,
        },
        "cache_read_input_tokens": 0,
        "output_tokens": 0,
    }
    norm = pcp.normalize_usage("anthropic", usage)
    assert norm.complete is True
    assert norm.cache_write_tokens == 600
    assert norm.cache_write_5m_tokens == 200
    assert norm.cache_write_1h_tokens == 400
    assert "anthropic_cache_write_5m_1h_split" in norm.overlap_resolved
    settled = pcp.settle_usage(
        an, usage, catalog=cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    assert settled.status == "settled"
    # 100*15 + 200*18.75 (5m) + 400*30.00 (1h) = 17250 / 1e6
    assert settled.total_exact_usd == Decimal("0.01725")
    assert settled.cache_write_cost_exact_usd == Decimal("0.01575")

    # Nested total without top-level cache_creation_input_tokens is derived.
    nested_only = {
        "input_tokens": 10, "output_tokens": 5,
        "cache_creation": {"ephemeral_5m_input_tokens": 3,
                           "ephemeral_1h_input_tokens": 7},
    }
    n = pcp.normalize_usage("anthropic", nested_only)
    assert n.complete is True and n.cache_write_tokens == 10
    assert (n.cache_write_5m_tokens, n.cache_write_1h_tokens) == (3, 7)

    # Corrupted nested values/structures mark receipt unknown and never raise
    # during normalization or non-strict settlement.
    corrupted_cases = [
        {"ephemeral_5m_input_tokens": True},
        {"ephemeral_5m_input_tokens": 1.5},
        {"ephemeral_5m_input_tokens": float("nan")},
        {"ephemeral_5m_input_tokens": -5},
        {"ephemeral_5m_input_tokens": "10"},
        {"ephemeral_5m_input_tokens": None},
        {"ephemeral_5m_input_tokens": [10]},
        {"ephemeral_5m_input_tokens": 10, "unknown_key": 5},
        {},
    ]
    for nested in corrupted_cases:
        bad_usage = {
            "input_tokens": 10, "cache_creation_input_tokens": 10,
            "cache_creation": nested, "output_tokens": 5,
        }
        bad_norm = pcp.normalize_usage("anthropic", bad_usage)
        assert bad_norm.complete is False, nested
        assert any("cache_creation" in u for u in bad_norm.unknown_components)
        bad_settled = pcp.settle_usage(
            an, bad_usage, catalog=cat, as_of=AS_OF,
            requested_tier="standard", delivered_tier="standard")
        assert bad_settled.status == "unknown"
        assert bad_settled.total_exact_usd is None
        with pytest.raises(pcp.CachePolicyRefusal):
            pcp.settle_usage(an, bad_usage, catalog=cat, as_of=AS_OF,
                             requested_tier="standard",
                             delivered_tier="standard", strict=True)
    for bad_shape in ("not-a-mapping", [1, 2], 5, None):
        bad_usage = {
            "input_tokens": 10, "cache_creation_input_tokens": 10,
            "cache_creation": bad_shape, "output_tokens": 5,
        }
        bad_norm = pcp.normalize_usage("anthropic", bad_usage)
        assert bad_norm.complete is False
        assert pcp.settle_usage(
            an, bad_usage, catalog=cat, as_of=AS_OF,
            requested_tier="standard", delivered_tier="standard").status == "unknown"

    # Top-level total that disagrees with nested valid breakdown is unknown.
    mismatch = {
        "input_tokens": 10, "cache_creation_input_tokens": 99,
        "cache_creation": {"ephemeral_5m_input_tokens": 3,
                           "ephemeral_1h_input_tokens": 7},
        "output_tokens": 5,
    }
    m_norm = pcp.normalize_usage("anthropic", mismatch)
    assert m_norm.complete is False
    assert "cache_creation_total_mismatch" in m_norm.unknown_components


def test_repair1_distinct_reasoning_price_settlement_and_reservation():
    route = pcp.Route("reason", "https://api.reason.test/v1", "m", "1", "global")
    price = pcp.PriceRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="2.00",
        reasoning_per_mtok="5.00", evidence="documented")
    cat = pcp.PolicyCatalog(prices=[price])
    usage = {
        "prompt_tokens": 100, "completion_tokens": 100,
        "completion_tokens_details": {"reasoning_tokens": 40},
    }
    settled = pcp.settle_usage(
        route, usage, catalog=cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    # input 100*1 + non-reasoning 60*2 + reasoning 40*5 = 420 / 1e6
    assert settled.status == "settled"
    assert settled.fresh_input_cost_exact_usd == Decimal("0.0001")
    assert settled.output_cost_exact_usd == Decimal("0.00032")
    assert settled.reasoning_cost_exact_usd == Decimal("0.0002")
    assert settled.total_exact_usd == Decimal("0.00042")

    reserved = pcp.reserve_liability(
        route, catalog=cat, as_of=AS_OF, input_tokens_max=100,
        max_output_tokens=100, reasoning_tokens_max=40,
        requested_tier="standard")
    assert reserved.status == "reserved"
    assert reserved.input_miss_exact_usd == Decimal("0.0001")
    assert reserved.output_exact_usd == Decimal("0.00032")
    assert reserved.reasoning_exact_usd == Decimal("0.0002")
    assert reserved.total_exact_usd == Decimal("0.00042")
    assert reserved.total_micro_usd == 420

    with pytest.raises(pcp.CachePolicyRefusal) as exc:
        pcp.reserve_liability(
            route, catalog=cat, as_of=AS_OF, input_tokens_max=100,
            max_output_tokens=100, reasoning_tokens_max=101,
            requested_tier="standard")
    assert exc.value.reason_code == "reasoning_exceeds_output_bound"

    # Without distinct reasoning price, all output tokens use output rate once.
    price_noreason = pcp.PriceRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="2.00", evidence="documented")
    cat2 = pcp.PolicyCatalog(prices=[price_noreason])
    res2 = pcp.reserve_liability(
        route, catalog=cat2, as_of=AS_OF, input_tokens_max=100,
        max_output_tokens=100, reasoning_tokens_max=40,
        requested_tier="standard")
    assert res2.total_exact_usd == Decimal("0.0003")  # 100*1 + 100*2


def test_repair1_long_context_thresholds_and_context_tier_wiring():
    route = pcp.Route("ctx", "https://api.ctx.test/v1", "m", "1", "global")
    price = pcp.PriceRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="2.00",
        cache_read_per_mtok="0.10", cache_write_per_mtok="1.00",
        cache_storage_per_mtok_hour="0", evidence="documented",
        context_tiers=(128000,), long_context_threshold_tokens=128000,
        long_context_input_multiplier="2.00",
        long_context_output_multiplier="1.50")
    cap = pcp.CapabilityRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        evidence="documented", cache_mode="implicit",
        supports_automatic_cache=True, min_prefix_tokens=1,
        cache_storage_billing="none", max_retention_seconds=3600)
    cat = pcp.PolicyCatalog(prices=[price], capabilities=[cap])

    # Boundary is strict >: 128000 standard, 128001 long_context.
    under = pcp.settle_usage(
        route, {"prompt_tokens": 128_000, "completion_tokens": 1000},
        catalog=cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    assert under.status == "settled"
    assert under.context_tier == "standard"
    assert under.tier_input_multiplier == Decimal("1")
    assert under.tier_output_multiplier == Decimal("1")
    # 128000*1 + 1000*2 = 130000 / 1e6
    assert under.total_exact_usd == Decimal("0.130")

    over = pcp.settle_usage(
        route, {"prompt_tokens": 128_001, "completion_tokens": 1000},
        catalog=cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    assert over.status == "settled"
    assert over.context_tier == "long_context"
    assert over.tier_threshold_tokens == 128_000
    assert over.tier_input_multiplier == Decimal("2.00")
    assert over.tier_output_multiplier == Decimal("1.50")
    # 128001*1*2 + 1000*2*1.5 = 256002 + 3000 = 259002 / 1e6
    assert over.total_exact_usd == Decimal("0.259002")

    # Economics applies the same threshold/multipliers.
    econ_under = pcp.evaluate_cache_economics(
        route, cap, price, as_of=AS_OF, prefix_tokens=128_000,
        expected_calls=1, mode="implicit")
    econ_over = pcp.evaluate_cache_economics(
        route, cap, price, as_of=AS_OF, prefix_tokens=128_001,
        expected_calls=1, mode="implicit")
    assert econ_under.context_tier == "standard"
    assert econ_over.context_tier == "long_context"
    assert econ_under.no_cache_exact_usd == Decimal("0.128")
    assert econ_over.no_cache_exact_usd == Decimal("0.256002")

    # Reservation applies the same threshold/multipliers (input_tokens_max).
    res_under = pcp.reserve_liability(
        route, catalog=cat, as_of=AS_OF, input_tokens_max=128_000,
        max_output_tokens=1000, requested_tier="standard")
    res_over = pcp.reserve_liability(
        route, catalog=cat, as_of=AS_OF, input_tokens_max=128_001,
        max_output_tokens=1000, requested_tier="standard")
    assert res_under.context_tier == "standard"
    assert res_over.context_tier == "long_context"
    assert res_under.total_exact_usd == Decimal("0.130")
    assert res_over.total_exact_usd == Decimal("0.259002")

    # Explicit breakpoint-multiplier table works as an alternative wiring.
    route2 = pcp.Route("ctx2", "https://api.ctx2.test/v1", "m", "1", "global")
    price2 = pcp.PriceRecord(
        route=route2, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="2.00",
        context_tier_multipliers=((1000, "3.00", "4.00"),),
        evidence="documented")
    cat2 = pcp.PolicyCatalog(prices=[price2])
    s2 = pcp.settle_usage(
        route2, {"prompt_tokens": 1001, "completion_tokens": 10},
        catalog=cat2, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    assert s2.context_tier == "long_context"
    # 1001*3 + 10*2*4 = 3003 + 80 = 3083 / 1e6
    assert s2.total_exact_usd == Decimal("0.003083")


def test_repair1_micro_rounding_boundaries_and_two_dollar_cap_boundaries():
    # Micro-USD rounding: 0.49 -> 0 (half-up), 0.50 -> 1, 0.51 -> 1; ceil -> 1.
    assert pcp.round_micro_usd("0.00000049") == 0
    assert pcp.round_micro_usd("0.00000050") == 1
    assert pcp.round_micro_usd("0.00000051") == 1
    assert pcp.ceil_micro_usd("0.00000049") == 1
    for idx, (rate, expected_half_up) in enumerate((
            ("0.49", 0), ("0.50", 1), ("0.51", 1))):
        r = pcp.Route("round", f"https://api.round{idx}.test/v1", "m", "1", "global")
        pr = pcp.PriceRecord(
            route=r, effective_from="2026-01-01", observed_at="2026-01-01",
            input_per_mtok=rate, output_per_mtok="0", evidence="documented")
        c = pcp.PolicyCatalog(prices=[pr])
        s = pcp.settle_usage(
            r, {"prompt_tokens": 1, "completion_tokens": 0},
            catalog=c, as_of=AS_OF, requested_tier="standard",
            delivered_tier="standard")
        assert s.status == "settled"
        assert s.total_exact_usd == Decimal(rate) / Decimal("1000000")
        assert s.total_micro_usd == expected_half_up
        assert s.reservation_equivalent_micro_usd == 1

    # $2.00 cap boundary: 1_999_999 ok, 2_000_000 ok, 2_000_001 refused.
    route = pcp.Route("cap", "https://api.cap.test/v1", "m", "1", "global")
    price = pcp.PriceRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="0", evidence="documented")
    cat = pcp.PolicyCatalog(prices=[price])
    for tokens in (1_999_999, 2_000_001 - 1):
        res = pcp.reserve_liability(
            route, catalog=cat, as_of=AS_OF, input_tokens_max=tokens,
            max_output_tokens=0, requested_tier="standard")
        assert res.status == "reserved"
        assert res.total_micro_usd == tokens
        assert res.headroom_micro_usd == 2_000_000 - tokens
    with pytest.raises(pcp.LiabilityCapRefusal) as exc:
        pcp.reserve_liability(
            route, catalog=cat, as_of=AS_OF, input_tokens_max=2_000_001,
            max_output_tokens=0, requested_tier="standard")
    assert exc.value.reason_code == "liability_cap_exceeded"
    refused = pcp.reserve_liability(
        route, catalog=cat, as_of=AS_OF, input_tokens_max=2_000_001,
        max_output_tokens=0, requested_tier="standard", strict=False)
    assert refused.status == "refused"
    assert refused.total_micro_usd == 2_000_001
    assert refused.headroom_micro_usd == -1


def test_repair1_aggregator_ambiguity_provider_collision_and_retention_fail_closed():
    requested = pcp.tier2_routes()["openrouter"]

    # Ambiguity is denied whenever multiple authorized routes match, even when
    # endpoint/version/region were supplied and only service_tier differs.
    shared_a = pcp.Route(
        provider="shared", endpoint="https://a.shared.test/v1",
        model="same-model", version="2026-12", region="global",
        service_tier="standard")
    shared_b = shared_a.with_tier("batch")
    ambiguous_meta = {
        "upstream_provider": "shared", "upstream_model": "same-model",
        "upstream_endpoint": "https://a.shared.test/v1",
        "upstream_version": "2026-12", "upstream_region": "global",
        "affinity_key": "a1", "retention_seconds": 300,
    }
    ambiguous = pcp.resolve_aggregator_route(
        requested, ambiguous_meta, authorized_upstreams=(shared_a, shared_b),
        pinned_upstream=shared_a, max_retention_seconds=3600)
    assert ambiguous.decision == "unknown" or ambiguous.decision == "deny"
    assert ambiguous.reason_code == "upstream_route_ambiguous"
    with pytest.raises(pcp.CachePolicyRefusal):
        pcp.resolve_aggregator_route(
            requested, ambiguous_meta, authorized_upstreams=(shared_a, shared_b),
            pinned_upstream=shared_a, max_retention_seconds=3600, strict=True)

    # Two upstream providers serving the same model ID have distinct
    # aggregator-scoped billing routes encoding upstream provider and endpoint,
    # with distinct prices and no inheritance of direct-API prices.
    up_a = pcp.Route(
        provider="prov-a", endpoint="https://a.upstream.test/v1",
        model="shared-model", version="2026-12", region="global")
    up_b = pcp.Route(
        provider="prov-b", endpoint="https://b.upstream.test/v1",
        model="shared-model", version="2026-12", region="global")
    cat = pcp.PolicyCatalog()
    for up, direct_rate, agg_rate in ((up_a, "0.50", "1.00"), (up_b, "0.75", "2.00")):
        cat.register_price(pcp.PriceRecord(
            route=up, effective_from="2026-01-01", observed_at="2026-01-01",
            input_per_mtok=direct_rate, output_per_mtok="0",
            evidence="documented"))
        cat.register_price(pcp.PriceRecord(
            route=pcp.aggregator_billing_route(requested, up),
            effective_from="2026-01-01", observed_at="2026-01-01",
            input_per_mtok=agg_rate, output_per_mtok="0",
            evidence="documented"))
    meta_a = {
        "upstream_provider": "prov-a", "upstream_model": "shared-model",
        "upstream_endpoint": "https://a.upstream.test/v1",
        "upstream_version": "2026-12", "upstream_region": "global",
        "upstream_service_tier": "standard",
        "affinity_key": "a1", "retention_seconds": 300,
    }
    meta_b = {
        "upstream_provider": "prov-b", "upstream_model": "shared-model",
        "upstream_endpoint": "https://b.upstream.test/v1",
        "upstream_version": "2026-12", "upstream_region": "global",
        "upstream_service_tier": "standard",
        "affinity_key": "b1", "retention_seconds": 300,
    }
    res_a = pcp.resolve_aggregator_route(
        requested, meta_a, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(up_a,), pinned_upstream=up_a,
        max_retention_seconds=3600, require_price=True)
    res_b = pcp.resolve_aggregator_route(
        requested, meta_b, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(up_b,), pinned_upstream=up_b,
        max_retention_seconds=3600, require_price=True)
    assert res_a.decision == "allow" and res_b.decision == "allow"
    assert res_a.billing_route is not None and res_b.billing_route is not None
    assert res_a.billing_route.provider == requested.provider
    assert res_a.billing_route.endpoint == (
        f"{requested.endpoint}#upstream="
        f"{__import__('urllib.parse', fromlist=['quote']).quote(up_a.provider, safe='')}|"
        f"{__import__('urllib.parse', fromlist=['quote']).quote(up_a.endpoint, safe='')}")
    assert res_b.billing_route.provider == requested.provider
    assert res_b.billing_route.endpoint == (
        f"{requested.endpoint}#upstream="
        f"{__import__('urllib.parse', fromlist=['quote']).quote(up_b.provider, safe='')}|"
        f"{__import__('urllib.parse', fromlist=['quote']).quote(up_b.endpoint, safe='')}")
    assert res_a.billing_route != res_b.billing_route
    assert res_a.price_record.input_per_mtok == Decimal("1.00")
    assert res_b.price_record.input_per_mtok == Decimal("2.00")

    # Unknown retention fails closed when max_retention_seconds is set, even
    # with strict=False.
    unknown_retention = {k: v for k, v in meta_a.items() if k != "retention_seconds"}
    closed = pcp.resolve_aggregator_route(
        requested, unknown_retention, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(up_a,), pinned_upstream=up_a,
        max_retention_seconds=3600, require_price=True, strict=False)
    assert closed.decision == "deny"
    assert closed.reason_code == "retention_unknown"
    assert closed.retention_status == "unknown"
    with pytest.raises(pcp.UnauthorizedStorageRefusal) as exc:
        pcp.resolve_aggregator_route(
            requested, unknown_retention, catalog=cat, as_of=AS_OF,
            authorized_upstreams=(up_a,), pinned_upstream=up_a,
            max_retention_seconds=3600, require_price=True, strict=True)
    assert exc.value.reason_code == "retention_unknown"


def test_repair1_exact_route_as_of_negative_ttl_and_tier_edges():
    cat = pcp.documented_catalog()
    routes = _routes()
    oa = routes["openai"]["native"]
    oa_price = cat.lookup_price(oa, as_of=AS_OF)
    oa_cap = cat.lookup_capability(oa, as_of=AS_OF)
    usage = {"prompt_tokens": 1000, "completion_tokens": 100}

    # Capability route mismatch fails closed in economics.
    wrong_cap = cat.lookup_capability(oa.with_tier("batch"), as_of=AS_OF)
    mismatch = pcp.evaluate_cache_economics(
        oa, wrong_cap, oa_price, as_of=AS_OF, prefix_tokens=2048,
        expected_calls=5, inter_call_seconds=60, mode="implicit")
    assert mismatch.decision == "no-cache"
    assert mismatch.refusal_reason == "capability_route_mismatch"
    with pytest.raises(pcp.CachePolicyRefusal) as exc:
        pcp.evaluate_cache_economics(
            oa, wrong_cap, oa_price, as_of=AS_OF, prefix_tokens=2048,
            expected_calls=5, inter_call_seconds=60, mode="implicit",
            strict=True)
    assert exc.value.reason_code == "capability_route_mismatch"

    # Invalid as_of dates are rejected in all three entry points.
    with pytest.raises(ValueError):
        pcp.evaluate_cache_economics(
            oa, oa_cap, oa_price, as_of="2026-13-40", prefix_tokens=2048,
            expected_calls=1, mode="implicit")
    with pytest.raises(ValueError):
        pcp.settle_usage(oa, usage, catalog=cat, as_of="not-a-date")
    with pytest.raises(ValueError):
        pcp.reserve_liability(
            oa, catalog=cat, as_of="2026-02-30", input_tokens_max=100,
            max_output_tokens=10)

    # Direct-price exact-route checks still hold even when price is passed.
    batch_price = cat.lookup_price(oa.with_tier("batch"), as_of=AS_OF)
    direct_mismatch = pcp.settle_usage(
        oa, usage, price=batch_price, as_of=AS_OF,
        requested_tier="standard", delivered_tier="standard")
    assert direct_mismatch.status == "unknown"
    assert "price_unknown" in direct_mismatch.unknown_components
    with pytest.raises(pcp.CachePolicyRefusal) as exc:
        pcp.reserve_liability(
            oa, price=batch_price, as_of=AS_OF, input_tokens_max=100,
            max_output_tokens=10, requested_tier="standard")
    assert exc.value.reason_code == "price_route_mismatch"

    # Negative TTL rejected by authorize_storage.
    an = routes["anthropic"]["native"]
    an_cap = cat.lookup_capability(an, as_of=AS_OF)
    auth = _auth(an, max_retention=3600)
    neg = pcp.authorize_storage(
        an, an_cap, ttl_seconds=-1, authorization=auth,
        instance_id="inst-1", max_retention_seconds=3600, as_of=AS_OF)
    assert neg.allowed is False
    assert neg.reason_code == "invalid_ttl"
    assert pcp.authorize_storage(
        an, an_cap, ttl_seconds=True, authorization=auth,
        instance_id="inst-1", as_of=AS_OF).allowed is False

    # reserve_liability requested_tier=None defaults to route.service_tier, so
    # batch route + interactive latency is refused.
    oa_batch = oa.with_tier("batch")
    with pytest.raises(pcp.IneligibleTierRefusal) as exc:
        pcp.reserve_liability(
            oa_batch, catalog=cat, as_of=AS_OF, input_tokens_max=100,
            max_output_tokens=10, latency_tolerant=False)
    assert exc.value.reason_code == "not_latency_tolerant"
    refused = pcp.reserve_liability(
        oa_batch, catalog=cat, as_of=AS_OF, input_tokens_max=100,
        max_output_tokens=10, latency_tolerant=False, strict=False)
    assert refused.status == "refused"
    assert refused.requested_tier == "batch"
    assert refused.reason_code == "not_latency_tolerant"
    eligible = pcp.reserve_liability(
        oa_batch, catalog=cat, as_of=AS_OF, input_tokens_max=100,
        max_output_tokens=10, latency_tolerant=True)
    assert eligible.status == "reserved"
    assert eligible.requested_tier == "batch"
    assert eligible.planned_tier == "batch"
    assert eligible.reservation_tier == "standard"
    assert eligible.discount_assumed is False

    # delivered_tier="" (or whitespace) is NOT confirmed standard billing.
    for blank in ("", "   ", None):
        settled = pcp.settle_usage(
            oa, usage, catalog=cat, as_of=AS_OF, requested_tier="batch",
            delivered_tier=blank)
        assert settled.delivered_tier == "standard"
        assert settled.delivered_tier_confirmed is False
        assert settled.discount_applied is False
        assert settled.price_tier_used == "standard"
        assert settled.total_exact_usd == Decimal("0.004")
        assert any("delivered_tier_unconfirmed" in r for r in settled.reasons)

    # Higher-cost delivered tier (priority) billed at delivered-tier rates, or
    # unknown if the delivered-tier price record is missing.
    priority_route = oa.with_tier("priority")
    missing_priority = pcp.settle_usage(
        oa, usage, catalog=cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="priority")
    assert missing_priority.status == "unknown"
    assert missing_priority.price_tier_used == "priority"
    assert "price_unknown" in missing_priority.unknown_components
    with pytest.raises(pcp.UnknownPricingRefusal):
        pcp.settle_usage(oa, usage, catalog=cat, as_of=AS_OF,
                         requested_tier="standard", delivered_tier="priority",
                         strict=True)
    priority_price = pcp.PriceRecord(
        route=priority_route, effective_from="2026-01-01",
        observed_at="2026-01-01", input_per_mtok="5.00",
        output_per_mtok="30.00", evidence="documented")
    priority_cat = pcp.PolicyCatalog(prices=[priority_price])
    priority = pcp.settle_usage(
        oa, usage, catalog=priority_cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="priority")
    assert priority.status == "settled"
    assert priority.price_tier_used == "priority"
    assert priority.discount_applied is False
    # 1000*5 + 100*30 = 8000 / 1e6
    assert priority.total_exact_usd == Decimal("0.008")


# ---------------------------------------------------------------------------
# WP-9617 REPAIR 2 regression tests (4 gate items)
# ---------------------------------------------------------------------------


def test_repair2_aggregator_billing_route_preserves_identity_and_never_inherits_direct_api():
    cat = pcp.documented_catalog()
    requested = pcp.tier2_routes()["openrouter"]
    direct_anthropic = _routes()["anthropic"]["native"]
    assert cat.lookup_price(direct_anthropic, as_of=AS_OF) is not None
    assert cat.lookup_capability(direct_anthropic, as_of=AS_OF) is not None

    meta_an = {
        "upstream_provider": direct_anthropic.provider,
        "upstream_model": direct_anthropic.model,
        "upstream_endpoint": direct_anthropic.endpoint,
        "upstream_version": direct_anthropic.version,
        "upstream_region": direct_anthropic.region,
        "upstream_service_tier": direct_anthropic.service_tier,
        "affinity_key": "aff-an",
        "retention_seconds": 300,
    }
    res = pcp.resolve_aggregator_route(
        requested, meta_an, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(direct_anthropic,),
        pinned_upstream=direct_anthropic,
        max_retention_seconds=3600)
    assert res.decision == "allow"
    assert res.billing_route is not None
    assert res.billing_route.provider == requested.provider
    assert res.billing_route.endpoint == (
        f"{requested.endpoint}#upstream="
        f"{__import__('urllib.parse', fromlist=['quote']).quote(direct_anthropic.provider, safe='')}|"
        f"{__import__('urllib.parse', fromlist=['quote']).quote(direct_anthropic.endpoint, safe='')}")
    # Percent-encoding prevents delimiter collision across distinct upstream pairs.
    c1 = pcp.aggregator_billing_route(
        requested, pcp.Route("a|b", "c", "m", "2026-12", "global", "standard"))
    c2 = pcp.aggregator_billing_route(
        requested, pcp.Route("a", "b|c", "m", "2026-12", "global", "standard"))
    assert c1 != c2 and c1.endpoint != c2.endpoint
    assert res.billing_route != direct_anthropic
    # Must NEVER inherit direct-API Anthropic price or capability.
    assert res.price_record is None
    assert res.price_status == "unknown"
    assert res.capability is None
    with pytest.raises(pcp.UnknownPricingRefusal):
        pcp.resolve_aggregator_route(
            requested, meta_an, catalog=cat, as_of=AS_OF,
            authorized_upstreams=(direct_anthropic,),
            pinned_upstream=direct_anthropic,
            max_retention_seconds=3600, require_price=True, strict=True)

    # Documented OpenRouter->DeepSeek billing route preserves aggregator identity
    # and resolves the aggregator-specific price (0.32), never direct DeepSeek (0.28).
    ds_up = pcp.Route(
        provider="deepseek", endpoint="https://api.deepseek.com",
        model="deepseek/deepseek-v4-flash", version="2026-12", region="global")
    meta_ds = {
        "upstream_provider": ds_up.provider,
        "upstream_model": ds_up.model,
        "upstream_endpoint": ds_up.endpoint,
        "upstream_version": ds_up.version,
        "upstream_region": ds_up.region,
        "upstream_service_tier": ds_up.service_tier,
        "affinity_key": "aff-ds",
        "retention_seconds": 600,
    }
    res_ds = pcp.resolve_aggregator_route(
        requested, meta_ds, catalog=cat, as_of=AS_OF,
        authorized_upstreams=(ds_up,), pinned_upstream=ds_up,
        max_retention_seconds=3600, require_price=True)
    assert res_ds.decision == "allow"
    assert res_ds.billing_route == pcp.aggregator_billing_route(requested, ds_up)
    assert res_ds.billing_route.provider == "openrouter"
    assert res_ds.price_record is not None
    assert res_ds.price_record.input_per_mtok == Decimal("0.32")


def test_repair2_as_of_cutoff_enforced_on_directly_passed_price_and_capability():
    route = pcp.Route("dated", "https://api.dated.test/v1", "m", "1", "global")
    cutoff = "2026-06-01"
    usage = {"prompt_tokens": 1000, "completion_tokens": 100}
    valid_price = pcp.PriceRecord(
        route=route, effective_from="2026-06-01", observed_at="2026-06-01",
        input_per_mtok="1.00", output_per_mtok="2.00",
        cache_read_per_mtok="0.10", cache_write_per_mtok="1.00",
        cache_storage_per_mtok_hour="0", evidence="documented")
    valid_cap = pcp.CapabilityRecord(
        route=route, effective_from="2026-06-01", observed_at="2026-06-01",
        evidence="documented", cache_mode="implicit",
        supports_automatic_cache=True, min_prefix_tokens=1,
        cache_storage_billing="none", max_retention_seconds=3600)

    # Boundary equality (effective_from == observed_at == cutoff) is accepted.
    assert pcp.settle_usage(
        route, usage, price=valid_price, as_of=cutoff,
        requested_tier="standard", delivered_tier="standard",
        strict=True).status == "settled"
    assert pcp.reserve_liability(
        route, price=valid_price, as_of=cutoff, input_tokens_max=1000,
        max_output_tokens=100, strict=True).status == "reserved"
    assert pcp.evaluate_cache_economics(
        route, valid_cap, valid_price, as_of=cutoff, prefix_tokens=1000,
        expected_calls=5, inter_call_seconds=10, mode="implicit",
        strict=True).decision == "cache"

    # Both future effective_from and future observed_at are rejected across all
    # direct-record entry points.
    future_cases = (
        ("2026-06-02", "2026-06-01"),
        ("2026-06-01", "2026-06-02"),
    )
    for eff, obs in future_cases:
        future_price = pcp.PriceRecord(
            route=route, effective_from=eff, observed_at=obs,
            input_per_mtok="1.00", output_per_mtok="2.00",
            cache_read_per_mtok="0.10", cache_write_per_mtok="1.00",
            cache_storage_per_mtok_hour="0", evidence="documented")
        future_cap = pcp.CapabilityRecord(
            route=route, effective_from=eff, observed_at=obs,
            evidence="documented", cache_mode="implicit",
            supports_automatic_cache=True, min_prefix_tokens=1,
            cache_storage_billing="none", max_retention_seconds=3600)

        # settle_usage with directly passed future price
        s = pcp.settle_usage(
            route, usage, price=future_price, as_of=cutoff,
            requested_tier="standard", delivered_tier="standard", strict=False)
        assert s.status == "unknown"
        assert s.total_exact_usd is None
        assert "price_unknown" in s.unknown_components
        assert "price_not_effective_as_of" in s.reasons
        with pytest.raises(pcp.UnknownPricingRefusal):
            pcp.settle_usage(
                route, usage, price=future_price, as_of=cutoff,
                requested_tier="standard", delivered_tier="standard",
                strict=True)

        # reserve_liability with directly passed future price
        r = pcp.reserve_liability(
            route, price=future_price, as_of=cutoff, input_tokens_max=1000,
            max_output_tokens=100, strict=False)
        assert r.status == "unknown"
        assert r.reason_code == "price_not_effective_as_of"
        assert r.total_exact_usd is None
        with pytest.raises(pcp.UnknownPricingRefusal) as exc_r:
            pcp.reserve_liability(
                route, price=future_price, as_of=cutoff, input_tokens_max=1000,
                max_output_tokens=100, strict=True)
        assert exc_r.value.reason_code == "price_not_effective_as_of"

        # evaluate_cache_economics with future capability
        ec_cap = pcp.evaluate_cache_economics(
            route, future_cap, valid_price, as_of=cutoff, prefix_tokens=1000,
            expected_calls=5, inter_call_seconds=10, mode="implicit",
            strict=False)
        assert ec_cap.decision == "no-cache"
        assert ec_cap.refusal_reason == "capability_not_effective_as_of"
        with pytest.raises(pcp.CachePolicyRefusal) as exc_ec_cap:
            pcp.evaluate_cache_economics(
                route, future_cap, valid_price, as_of=cutoff,
                prefix_tokens=1000, expected_calls=5, inter_call_seconds=10,
                mode="implicit", strict=True)
        assert exc_ec_cap.value.reason_code == "capability_not_effective_as_of"

        # evaluate_cache_economics with future price
        ec_pr = pcp.evaluate_cache_economics(
            route, valid_cap, future_price, as_of=cutoff, prefix_tokens=1000,
            expected_calls=5, inter_call_seconds=10, mode="implicit",
            strict=False)
        assert ec_pr.decision == "no-cache"
        assert ec_pr.refusal_reason == "price_not_effective_as_of"
        with pytest.raises(pcp.UnknownPricingRefusal) as exc_ec_pr:
            pcp.evaluate_cache_economics(
                route, valid_cap, future_price, as_of=cutoff,
                prefix_tokens=1000, expected_calls=5, inter_call_seconds=10,
                mode="implicit", strict=True)
        assert exc_ec_pr.value.reason_code == "price_not_effective_as_of"

        # authorize_storage with future capability
        auth = _auth(route, max_retention=3600)
        ad = pcp.authorize_storage(
            route, future_cap, ttl_seconds=300, authorization=auth,
            instance_id="inst-1", max_retention_seconds=3600, as_of=cutoff)
        assert ad.allowed is False
        assert ad.reason_code == "capability_not_effective_as_of"


def test_repair2_cheaper_reasoning_rate_never_reduces_worst_case_reservation():
    route = pcp.Route("cheap-reason", "https://api.cheap.test/v1", "m", "1", "global")
    price = pcp.PriceRecord(
        route=route, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="10.00",
        reasoning_per_mtok="2.00",
        context_tiers=(1000,), long_context_threshold_tokens=1000,
        long_context_input_multiplier="2.00",
        long_context_output_multiplier="1.50",
        evidence="documented")
    cat = pcp.PolicyCatalog(prices=[price])

    # Standard context: output rate is $10/Mtok, reasoning rate is $2/Mtok.
    # Worst-case output liability MUST remain 100 * $10/Mtok (never discounted).
    no_reasoning_bound = pcp.reserve_liability(
        route, catalog=cat, as_of=AS_OF, input_tokens_max=100,
        max_output_tokens=100, reasoning_tokens_max=0,
        requested_tier="standard")
    with_reasoning_bound = pcp.reserve_liability(
        route, catalog=cat, as_of=AS_OF, input_tokens_max=100,
        max_output_tokens=100, reasoning_tokens_max=60,
        requested_tier="standard")
    assert with_reasoning_bound.status == "reserved"
    assert with_reasoning_bound.output_exact_usd == Decimal("0.001")
    assert with_reasoning_bound.total_exact_usd == no_reasoning_bound.total_exact_usd
    assert with_reasoning_bound.total_exact_usd == Decimal("0.0011")

    # Long context: output rate is $15/Mtok, scaled reasoning is $3/Mtok ->
    # worst-case still prices all 100 output tokens at $15/Mtok.
    lc_res = pcp.reserve_liability(
        route, catalog=cat, as_of=AS_OF, input_tokens_max=1001,
        max_output_tokens=100, reasoning_tokens_max=60,
        requested_tier="standard")
    assert lc_res.context_tier == "long_context"
    # input: 1001 * 2 = 2002; output: 100 * 15 = 1500 -> 3502 / 1e6
    assert lc_res.output_exact_usd == Decimal("0.0015")
    assert lc_res.total_exact_usd == Decimal("0.003502")

    # Settlement still bills actual reasoning tokens at their actual $2/Mtok rate.
    settled = pcp.settle_usage(
        route,
        {"prompt_tokens": 100, "completion_tokens": 100,
         "completion_tokens_details": {"reasoning_tokens": 60}},
        catalog=cat, as_of=AS_OF, requested_tier="standard",
        delivered_tier="standard")
    # input 100*1 + non-reasoning 40*10 + reasoning 60*2 = 620 / 1e6
    assert settled.status == "settled"
    assert settled.total_exact_usd == Decimal("0.00062")


def test_repair2_deduplicated_context_tier_multipliers_and_batch_long_context():
    cat = pcp.documented_catalog()
    routes = _routes()

    # Every documented catalog PriceRecord has strictly unique, sorted thresholds.
    for rec in cat.prices:
        thresholds = [thr for thr, _, _ in rec.context_tier_multipliers]
        assert thresholds == sorted(set(thresholds)), rec.route

    # Explicit duplicate threshold inputs are deduplicated cleanly.
    r = pcp.Route("dedup", "https://api.dedup.test/v1", "m", "1", "global")
    pr = pcp.PriceRecord(
        route=r, effective_from="2026-01-01", observed_at="2026-01-01",
        input_per_mtok="1.00", output_per_mtok="2.00",
        context_tiers=(128000, 128000, 1000000),
        context_tier_multipliers=((128000, "1.25", "1.25"), (128000, "9.00", "9.00")),
        long_context_threshold_tokens=128000,
        long_context_input_multiplier="2.00",
        long_context_output_multiplier="1.50",
        evidence="documented")
    assert pr.context_tier_multipliers == (
        (128000, Decimal("2.00"), Decimal("1.50")),
        (1000000, Decimal("2.00"), Decimal("1.50")),
    )

    # gm_batch and an_batch carry context_tiers and long-context multipliers.
    gm_batch = routes["google_ai_studio"]["native"].with_tier("batch")
    gm_batch_price = cat.lookup_price(gm_batch, as_of=AS_OF)
    assert gm_batch_price is not None
    assert gm_batch_price.context_tiers == (128000, 1000000)
    assert gm_batch_price.long_context_threshold_tokens == 128000
    assert gm_batch_price.context_tier_multipliers == (
        (128000, Decimal("2.00"), Decimal("1.50")),
        (1000000, Decimal("2.00"), Decimal("1.50")),
    )
    gm_batch_over = pcp.settle_usage(
        gm_batch,
        {"usageMetadata": {"promptTokenCount": 128_001, "candidatesTokenCount": 1000}},
        catalog=cat, as_of=AS_OF, requested_tier="batch", delivered_tier="batch")
    assert gm_batch_over.status == "settled"
    assert gm_batch_over.context_tier == "long_context"
    assert gm_batch_over.tier_input_multiplier == Decimal("2.00")
    assert gm_batch_over.tier_output_multiplier == Decimal("1.50")
    # 128001 * (0.15 * 2.00) + 1000 * (1.25 * 1.50) = 38400.3 + 1875 = 40275.3 / 1e6
    assert gm_batch_over.total_exact_usd == Decimal("0.0402753")

    an_batch = routes["anthropic"]["native"].with_tier("batch")
    an_batch_price = cat.lookup_price(an_batch, as_of=AS_OF)
    assert an_batch_price is not None
    assert an_batch_price.context_tiers == (200000,)
    assert an_batch_price.long_context_threshold_tokens == 200000
    assert an_batch_price.context_tier_multipliers == (
        (200000, Decimal("2.00"), Decimal("1.50")),
    )
    an_batch_over = pcp.settle_usage(
        an_batch,
        {"input_tokens": 200_001, "output_tokens": 1000},
        catalog=cat, as_of=AS_OF, requested_tier="batch", delivered_tier="batch")
    assert an_batch_over.status == "settled"
    assert an_batch_over.context_tier == "long_context"
    assert an_batch_over.tier_input_multiplier == Decimal("2.00")
    assert an_batch_over.tier_output_multiplier == Decimal("1.50")
    # 200001 * (7.50 * 2.00) + 1000 * (37.50 * 1.50) = 3000015 + 56250 = 3056265 / 1e6
    assert an_batch_over.total_exact_usd == Decimal("3.056265")
