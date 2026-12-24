"""WP-9619 P0 early gate — normalized usage evidence matrix (backend).

Freezes the evidence expectations independently of billing internals:
complete / input-only / output-only / total-only / explicit zeros / absent /
malformed / interrupted usage, the R7 fixture ($2/$0.50/$8 per M -> exactly
$0.003), cache writes, impossible overlaps, missing prices, tier crossing,
duplicate finals, snapshot vs delta streams, Anthropic additive fields and
Gemini normalize-once semantics. No network: pure unit level.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _cfg(*, price_in=2.0, price_out=8.0, price_cached=0.5,
         price_write=8.0, model="gpt-mock") -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = price_in
    cfg.price_output_per_mtok = price_out
    cfg.price_cached_per_mtok = price_cached
    cfg.price_cache_write_per_mtok = price_write
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_cached_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_cache_write_per_mtok"] = "profile 'mock' (explicit)"
    return cfg


def _quote(cfg: Config, **kw):
    return billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}]},
        max_tokens=200,
        wire_model=cfg.model,
        **kw,
    )


R7_USAGE = {
    "prompt_tokens": 1000,          # includes 400 cached
    "completion_tokens": 200,       # includes 80 reasoning
    "cached_tokens": 400,
    "cache_write_tokens": 0,
    "completion_tokens_details": {"reasoning_tokens": 80},
    "total_tokens": 1200,
}


# ------------------------------------------------------------- R7 fixture


def test_r7_fixture_exact_components_and_amount():
    quote = _quote(_cfg())
    cost = billing.compute_actual_cost(quote, dict(R7_USAGE))
    assert cost.usage_status == "complete"
    assert cost.usage_reported is True
    assert cost.fresh_input_tokens == 600
    assert cost.cached_tokens == 400
    assert cost.cache_write_tokens == 0
    assert cost.completion_tokens == 200
    assert cost.reasoning_tokens == 80
    assert cost.provider_total_tokens == 1200
    # 600*$2/M + 400*$0.50/M + 200*$8/M = 0.0012+0.0002+0.0016 = $0.003
    assert cost.actual_usd == pytest.approx(0.003, abs=1e-12)
    assert cost.actual_micro_usd == 3000
    ev = cost.usage_evidence
    assert ev is not None and ev["schema"] == billing.USAGE_EVIDENCE_SCHEMA
    comps = ev["components"]
    assert comps["fresh_input"]["value"] == 600
    assert comps["cached_input"]["inclusion"] == "subset_of_prompt"
    assert comps["reasoning"]["inclusion"] == "subset_of_output"
    assert comps["provider_total"]["inclusion"] == "total"
    assert ev["checks"]["total_consistent"] is True


def test_r7_cache_write_component_priced_separately():
    quote = _quote(_cfg())
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "cached_tokens": 100,
        "cache_write_tokens": 300,
    }
    cost = billing.compute_actual_cost(quote, usage)
    # fresh 600, cached 100, write 300, output 100
    assert cost.fresh_input_tokens == 600
    assert cost.cache_write_tokens == 300
    expected = (600 * 2.0 + 100 * 0.5 + 300 * 8.0 + 100 * 8.0) / 1e6
    assert cost.actual_usd == pytest.approx(expected, abs=1e-9)


# ------------------------------------------------------ presence matrix


def test_input_only_usage_is_partial_never_confirmed_zero():
    quote = _quote(_cfg())
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 500}, out_tokens_est=100)
    assert cost.usage_status == "partial"
    assert cost.actual_usd is None          # never a confirmed zero
    assert cost.actual_micro_usd is None
    assert cost.completion_tokens_estimated is True
    assert "completion_tokens" in cost.missing_usage_components


def test_output_only_usage_is_partial():
    quote = _quote(_cfg())
    cost = billing.compute_actual_cost(
        quote, {"completion_tokens": 120}, prompt_est=300)
    assert cost.usage_status == "partial"
    assert cost.actual_usd is None
    assert cost.prompt_tokens_estimated is True


def test_total_only_establishes_total_never_components():
    quote = _quote(_cfg())
    cost = billing.compute_actual_cost(quote, {"total_tokens": 1200})
    assert cost.provider_total_tokens == 1200
    assert cost.usage_status != "complete"
    assert cost.actual_usd is None
    ev = cost.usage_evidence
    assert ev["checks"]["total_only"] is True
    assert ev["components"]["fresh_input"]["value"] is None
    assert ev["components"]["output"]["value"] is None


def test_explicit_zero_usage_is_confirmed_zero():
    quote = _quote(_cfg())
    cost = billing.compute_actual_cost(
        quote,
        {"prompt_tokens": 0, "completion_tokens": 0,
         "cached_tokens": 0, "cache_write_tokens": 0,
         "completion_tokens_details": {"reasoning_tokens": 0}})
    assert cost.usage_status == "complete"
    assert cost.actual_usd == 0.0
    assert cost.actual_micro_usd == 0
    assert cost.prompt_tokens == 0
    assert cost.cached_tokens == 0
    ev = cost.usage_evidence
    assert ev["components"]["cached_input"]["value"] == 0
    assert ev["components"]["cached_input"]["valid"] is True


def test_absent_usage_is_missing_not_zero():
    quote = _quote(_cfg())
    cost = billing.compute_actual_cost(quote, None, prompt_est=0)
    assert cost.usage_status == "missing"
    assert cost.actual_usd is None
    assert set(cost.missing_usage_components) >= {"prompt_tokens",
                                                  "completion_tokens"}


@pytest.mark.parametrize("bad", [
    {"prompt_tokens": -5, "completion_tokens": 10},
    {"prompt_tokens": 5.5, "completion_tokens": 10},
    {"prompt_tokens": float("nan"), "completion_tokens": 10},
    {"prompt_tokens": float("inf"), "completion_tokens": 10},
    {"prompt_tokens": True, "completion_tokens": 10},
    {"prompt_tokens": "garbage", "completion_tokens": 10},
    {"prompt_tokens": None, "completion_tokens": 10},
])
def test_malformed_usage_never_silently_zeroed(bad):
    quote = _quote(_cfg())
    cost = billing.compute_actual_cost(quote, dict(bad))
    assert cost.usage_status in ("partial", "missing")
    assert cost.actual_usd is None
    ev = cost.usage_evidence
    rejected = ev["checks"]["rejected_components"]
    assert "fresh_input" in rejected or ev["components"]["fresh_input"][
        "valid"] is False


def test_conflicting_aliases_rejected():
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "cached_tokens": 10,
        "prompt_cache_hit_tokens": 20,   # conflicting alias
    }
    ev = billing.normalize_usage_evidence(usage)
    assert ev["components"]["cached_input"]["conflict"] is True
    assert ev["components"]["cached_input"]["value"] is None
    assert "cached_input" in ev["checks"]["conflicting_aliases"]


def test_impossible_overlap_rejected():
    quote = _quote(_cfg())
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "cached_tokens": 80,
        "cache_write_tokens": 50,   # 80+50 > 100: impossible
    }
    ev = billing.normalize_usage_evidence(usage)
    assert ev["checks"]["impossible_overlap"] is True
    assert ev["components"]["fresh_input"]["value"] is None
    cost = billing.compute_actual_cost(quote, usage)
    assert cost.usage_evidence["checks"]["impossible_overlap"] is True


def test_reasoning_above_output_rejected():
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "completion_tokens_details": {"reasoning_tokens": 90},
    }
    ev = billing.normalize_usage_evidence(usage)
    assert ev["checks"]["impossible_overlap"] is True
    assert ev["components"]["reasoning"]["valid"] is False


def test_missing_prices_stay_unknown():
    cfg = _cfg()
    cfg.price_input_per_mtok = None
    cfg.price_output_per_mtok = None
    cfg.sources.pop("price_input_per_mtok", None)
    cfg.sources.pop("price_output_per_mtok", None)
    quote = _quote(cfg)
    assert quote.price_status == billing.PRICE_STATUS_UNKNOWN
    cost = billing.compute_actual_cost(quote, dict(R7_USAGE))
    assert cost.actual_usd is None
    assert cost.price_status == billing.PRICE_STATUS_UNKNOWN


def test_tier_crossing_settles_at_effective_tier_rates():
    # Long-context tier rates (2x input / 1.5x output) must be the settled
    # tier's prices, persisted explicitly in money evidence.
    cfg = _cfg(model="claude-sonnet-4-20250514")
    quote = billing.Quote(
        **{
            **_quote(cfg).to_dict(),
            "context_tier": "long",
            "input_per_mtok": 4.0,
            "output_per_mtok": 12.0,
            "cached_per_mtok": 0.5,
        })
    cost = billing.compute_actual_cost(quote, dict(R7_USAGE))
    # 600*4 + 400*0.5 + 200*12 = 2400+200+2400 = 5000 / 1e6
    assert cost.actual_micro_usd == 5000
    entry = {"actual_usd": cost.actual_usd,
             "actual_micro_usd": cost.actual_micro_usd}
    money = billing._money_evidence(quote.to_dict(), cost, entry)
    assert money["context_tier"] == "long"
    assert money["arithmetic"]["total_usd"] == "0.005000000"
    assert money["amount_source"] == "calculated_from_reported_usage"


# --------------------------------------------------- provider semantics


def test_anthropic_native_fields_are_additive():
    usage = {
        "input_tokens": 100,                 # excludes cache fields
        "cache_read_input_tokens": 400,
        "cache_creation_input_tokens": 50,
        "output_tokens": 200,
    }
    ev = billing.normalize_usage_evidence(usage)
    assert ev["provider_family"] == "anthropic"
    comps = ev["components"]
    assert comps["fresh_input"]["value"] == 100
    assert comps["cached_input"]["inclusion"] == "additive"
    assert comps["cache_write"]["inclusion"] == "additive"
    # Normalized prompt-style keys always mean subset semantics, even with
    # an anthropic provider label (transport-normalized usage).
    normalized = {
        "prompt_tokens": 550, "completion_tokens": 200,
        "cached_tokens": 400, "cache_write_tokens": 50,
    }
    ev2 = billing.normalize_usage_evidence(
        normalized, provider="anthropic")
    assert ev2["provider_family"] == "openai"
    assert ev2["components"]["fresh_input"]["value"] == 100


def test_gemini_candidate_thought_normalize_once():
    usage = {
        "promptTokenCount": 1000,
        "candidatesTokenCount": 200,
        "cachedContentTokenCount": 400,
        "thoughtsTokenCount": 80,
        "totalTokenCount": 1280,   # prompt + candidates + thoughts
    }
    ev = billing.normalize_usage_evidence(usage)
    assert ev["provider_family"] == "gemini"
    comps = ev["components"]
    # cached is a subset of prompt; thoughts fold into output exactly once
    # (additive, matching the accepted transport normalization).
    assert comps["cached_input"]["inclusion"] == "subset_of_prompt"
    assert comps["reasoning"]["inclusion"] == "additive"
    assert comps["fresh_input"]["value"] == 600
    assert comps["output"]["value"] == 280      # 200 candidates + 80 thoughts
    assert comps["reasoning"]["value"] == 80
    assert ev["checks"]["total_consistent"] is True
    # normalized prompt-style keys from the transport stay subset semantics
    normalized = {
        "prompt_tokens": 1000, "completion_tokens": 280,
        "cached_tokens": 400,
        "completion_tokens_details": {"reasoning_tokens": 80},
    }
    ev2 = billing.normalize_usage_evidence(normalized, provider="gemini")
    assert ev2["provider_family"] == "openai"
    assert ev2["components"]["fresh_input"]["value"] == 600
    assert ev2["components"]["output"]["value"] == 280
    assert ev2["components"]["reasoning"]["value"] == 80


# ------------------------------------------------------- stream semantics


def test_provisional_stream_never_settles():
    tracker = billing.UsageStreamTracker()
    tracker.observe({"prompt_tokens": 100, "completion_tokens": 10},
                    provisional=True)
    tracker.observe({"prompt_tokens": 200, "completion_tokens": 20},
                    provisional=True)
    view = tracker.settled_view()
    assert view["settled"] is False
    assert view["basis"] == "no_observations" or view["usage"] == {}
    assert tracker.provisional_observations == 2


def test_duplicate_finals_counted_once():
    tracker = billing.UsageStreamTracker()
    final = {"prompt_tokens": 1000, "completion_tokens": 200}
    tracker.observe(final, provisional=True)
    tracker.observe(dict(final), final=True)
    tracker.observe(dict(final), final=True)   # duplicate final
    assert tracker.duplicate_finals == 1
    view = tracker.settled_view()
    assert view["settled"] is True
    assert view["basis"] == "final_observation"
    assert view["usage"] == final


def test_snapshot_wins_and_delta_sum_is_unconfirmed():
    tracker = billing.UsageStreamTracker()
    tracker.observe({"prompt_tokens": 100, "completion_tokens": 10})
    tracker.observe({"prompt_tokens": 250, "completion_tokens": 30})
    view = tracker.settled_view()
    assert view["settled"] is True
    assert view["basis"] == "last_cumulative_snapshot"
    assert view["usage"]["prompt_tokens"] == 250

    delta_tracker = billing.UsageStreamTracker()
    delta_tracker.observe({"prompt_tokens": 100, "completion_tokens": 10},
                          delta=True)
    delta_tracker.observe({"prompt_tokens": 150, "completion_tokens": 20},
                          delta=True)
    dview = delta_tracker.settled_view()
    assert dview["settled"] is False
    assert dview["basis"] == "delta_sum_unconfirmed"
    assert dview["usage"] == {"prompt_tokens": 250,
                              "completion_tokens": 30}


def test_interrupted_stream_missing_output_not_zero():
    # A stream interrupted after input-only usage must not confirm zero
    # output: the tracker keeps it unsettled and compute stays partial.
    tracker = billing.UsageStreamTracker()
    tracker.observe({"prompt_tokens": 500}, provisional=True)
    tracker.observe({"prompt_tokens": 500}, provisional=True)
    view = tracker.settled_view()
    assert view["settled"] is False
    quote = _quote(_cfg())
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 500}, out_tokens_est=100)
    assert cost.usage_status == "partial"
    assert cost.actual_usd is None


def test_evidence_preserves_presence_and_provenance():
    ev = billing.normalize_usage_evidence({"cached_tokens": 0})
    rec = ev["components"]["cached_input"]
    assert rec["present"] is True
    assert rec["valid"] is True
    assert rec["value"] == 0
    assert rec["provenance"] == "provider_reported"
    assert rec["unit"] == "tokens"
    ev2 = billing.normalize_usage_evidence({})
    assert ev2["status"] == "missing"
    assert all(r["present"] is False
               for r in ev2["components"].values())