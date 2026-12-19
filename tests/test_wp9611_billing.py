"""WP-9611 aggregate financial controls tests.

Covers strict token counting confidence, Decimal/micro-USD accounting with
conservative reservation rounding, extended durable ledger context, and the
deterministic synthetic v0.9.4 replay (137 sessions, 8,790 records, ~$183.70).
"""
from __future__ import annotations

import base64
import dataclasses
import json
import struct
import threading
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING

import pytest

from pedacito import billing
from pedacito.config import Config
from pedacito.llm.tokens import estimate_tokens


def _cfg(
    *,
    model: str = "gpt-mock",
    provider: str = "openai",
    price_in: float = 10.0,
    price_out: float = 30.0,
    price_cached: float | None = None,
    price_write: float | None = None,
    profile: str = "mock",
    **extra,
) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.provider = provider
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = profile
    cfg.api_key = "sk-mock-wp9611-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = price_in
    cfg.price_output_per_mtok = price_out
    cfg.sources["price_input_per_mtok"] = f"profile '{profile}' (explicit)"
    cfg.sources["price_output_per_mtok"] = f"profile '{profile}' (explicit)"
    if price_cached is not None:
        cfg.price_cached_per_mtok = price_cached
        cfg.sources["price_cached_per_mtok"] = f"profile '{profile}' (explicit)"
    if price_write is not None:
        cfg.price_cache_write_per_mtok = price_write
        cfg.sources["price_cache_write_per_mtok"] = f"profile '{profile}' (explicit)"
    for k, v in extra.items():
        setattr(cfg, k, v)
    return cfg


def _small_quote(bound_usd: float, *, model: str = "gpt-mock", provider: str = "openai", **ctx) -> billing.Quote:
    cfg = _cfg(model=model, provider=provider)
    q = billing.quote_attempt(
        cfg,
        payload={"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10},
        max_tokens=10,
        estimate_fn=estimate_tokens,
    )
    return dataclasses.replace(
        q,
        quote_id=f"qt_{ctx.get('tag', 'x')}",
        attempt_id=ctx.get("attempt_id", q.attempt_id),
        request_id=ctx.get("request_id", q.request_id),
        root_task_id=ctx.get("root_task_id", "root"),
        child_id=ctx.get("child_id", ""),
        role=ctx.get("role", ""),
        client_id=ctx.get("client_id", ""),
        scheduled_task_id=ctx.get("scheduled_task_id", ""),
        retry_of=ctx.get("retry_of", ""),
        attempt_index=ctx.get("attempt_index", 1),
        upper_bound_usd=bound_usd,
        defensible_upper_bound_usd=bound_usd,
        upper_bound_proven=True,
        count_confidence=billing.COUNT_DEFENSIBLE_UPPER_BOUND,
        unknown_components=(),
    )


def _settle_direct(ledger: billing.BillingLedger, quote: billing.Quote, *, prompt: int, completion: int,
                   cached: int = 0, written: int = 0, reasoning: int = 0, accepted: bool = True,
                   now: float | None = None):
    rid = ledger.reserve(quote, now=now)
    ledger.mark_dispatched(rid, now=now)
    ledger.record_wire_post(rid)
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
        "cache_write_tokens": written,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }
    cost = billing.compute_actual_cost(quote, usage)
    return ledger.settle(rid, cost, accepted=accepted, now=now)


# ---------------------------------------------------------------- strict counting


def test_strict_counting_distinguishes_advisory_and_proven_bounds():
    cfg = _cfg()
    # Alternate scripts/cjk/emoji where chars-per-token badly undercounts.
    text = "你好🙂 " * 400
    adv = billing._default_estimate_tokens(text)
    bytes_len = len(text.encode("utf-8"))
    assert adv < bytes_len

    payload = {
        "model": "gpt-mock",
        "messages": [{"role": "user", "content": text}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "multi语言 достъп 文件 🙂",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}},
                    },
                },
            }
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "out", "schema": {"type": "object", "properties": {"x": {"type": "string"}}}},
        },
        "max_tokens": 250,
    }
    est = billing.estimate_payload_tokens(payload, estimate_fn=billing._default_estimate_tokens)
    assert est["count_confidence"] == billing.COUNT_DEFENSIBLE_UPPER_BOUND
    assert est["input_confidence"] == billing.COUNT_DEFENSIBLE_UPPER_BOUND
    assert est["upper_bound_input_tokens"] >= bytes_len
    assert est["advisory_input_tokens"] < est["upper_bound_input_tokens"]
    tools_utf8 = len(json.dumps(payload["tools"], ensure_ascii=False, sort_keys=True).encode("utf-8"))
    schema_utf8 = len(json.dumps(payload["response_format"], ensure_ascii=False, sort_keys=True).encode("utf-8"))
    assert est["bound_tool_tokens"] >= tools_utf8
    assert est["bound_schema_tokens"] >= schema_utf8
    assert est["components"]["output"]["confidence"] == billing.COUNT_DEFENSIBLE_UPPER_BOUND

    q = billing.quote_attempt(cfg, payload=payload, max_tokens=250, estimate_fn=estimate_tokens)
    assert q.count_confidence == billing.COUNT_DEFENSIBLE_UPPER_BOUND
    assert q.upper_bound_proven is True
    assert q.defensible_upper_bound_usd == q.upper_bound_usd
    assert q.bound_input_tokens >= bytes_len
    assert q.bound_output_tokens == 250
    assert q.tool_tokens > 0 and q.schema_tokens > 0
    # Reservation bound covers the exact Decimal worst case and is ceil-micro rounded.
    worst_in = Decimal("10")
    exact = (Decimal(q.bound_input_tokens) * worst_in + Decimal(250) * Decimal("30")) / Decimal(1_000_000)
    expected = (exact / billing.MICRO_USD).quantize(Decimal("1"), rounding=ROUND_CEILING) * billing.MICRO_USD
    assert Decimal(str(q.upper_bound_usd)) == expected
    assert q.upper_bound_usd * 1_000_000 == int(q.upper_bound_usd * 1_000_000)


def test_strict_counting_attachments_reasoning_storage_and_tier_changes(tmp_path):
    cfg = _cfg()

    # Valid PNG header with explicit 4096x4096 dimensions -> proven large bound.
    png_head = (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + struct.pack(">II", 4096, 4096)
        + b"\x08\x02\x00\x00\x00"
    )
    valid_payload = {
        "model": "gpt-mock",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + base64.b64encode(png_head).decode()},
                    },
                ],
            }
        ],
        "max_tokens": 50,
    }
    q_valid = billing.quote_attempt(cfg, payload=valid_payload, max_tokens=50, estimate_fn=estimate_tokens)
    assert q_valid.count_confidence == billing.COUNT_DEFENSIBLE_UPPER_BOUND
    assert q_valid.image_tokens == 1600
    assert q_valid.bound_input_tokens > 21_600  # proven patch upper bound, not the 1600 estimate
    assert q_valid.upper_bound_proven is True

    # Unknown attachment dimensions -> unknown exposure; strict refuses before dispatch.
    unknown_payload = {
        "model": "gpt-mock",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                ],
            }
        ],
        "max_tokens": 50,
    }
    q_unknown = billing.quote_attempt(cfg, payload=unknown_payload, max_tokens=50, estimate_fn=estimate_tokens)
    assert q_unknown.count_confidence == billing.COUNT_UNKNOWN
    assert q_unknown.upper_bound_proven is False
    assert q_unknown.defensible_upper_bound_usd is None
    assert any(u.startswith("attachment:") for u in q_unknown.unknown_components)

    strict_led = billing.BillingLedger(
        tmp_path / "strict_unknown.json", root_task_id="strict-unknown", max_cost_usd=5.0, strict=True
    )
    with pytest.raises(billing.StrictBudgetRefusal) as exc:
        strict_led.reserve(q_unknown)
    assert exc.value.reason_code == "unknown_attachment"
    receipt = strict_led.export_receipt()
    assert receipt["totals"]["wire_posts"] == 0
    assert receipt["entries"][-1]["status"] == "refused"

    # Document/PDF attachment without a proven token count is also unknown.
    doc_payload = {
        "model": "gpt-mock",
        "messages": [{"role": "user", "content": [{"type": "document", "data": "AAAA"}]}],
        "max_tokens": 50,
    }
    q_doc = billing.quote_attempt(cfg, payload=doc_payload, max_tokens=50)
    assert q_doc.count_confidence == billing.COUNT_UNKNOWN
    assert any("attachment:document_unknown" in u for u in q_doc.unknown_components)

    # Reasoning budget is added to output cap conservatively.
    reasoning_payload = {
        "model": "gpt-mock",
        "messages": [{"role": "user", "content": "think"}],
        "max_tokens": 1000,
        "reasoning": {"type": "enabled", "budget_tokens": 5000},
    }
    q_reason = billing.quote_attempt(cfg, payload=reasoning_payload, max_tokens=1000)
    assert q_reason.upper_bound_proven is True
    assert q_reason.bound_output_tokens == 6000
    assert q_reason.reasoning_bound_tokens == 5000

    missing_output = {
        "model": "gpt-mock",
        "messages": [{"role": "user", "content": "unbounded"}],
        "reasoning_effort": "high",
    }
    q_unbounded = billing.quote_attempt(cfg, payload=missing_output)
    assert q_unbounded.count_confidence == billing.COUNT_UNKNOWN
    assert q_unbounded.upper_bound_proven is False
    with pytest.raises(billing.StrictBudgetRefusal) as exc2:
        strict_led.reserve(q_unbounded)
    assert exc2.value.reason_code in ("unbounded_output", "unbounded_reasoning")

    # Effort without explicit numeric reasoning budget is unknown even when a
    # general max_tokens cap is present (strict refuses before dispatch).
    effort_only = {
        "model": "gpt-mock",
        "messages": [{"role": "user", "content": "think hard"}],
        "max_tokens": 1000,
        "reasoning_effort": "high",
    }
    q_effort = billing.quote_attempt(cfg, payload=effort_only)
    assert q_effort.count_confidence == billing.COUNT_UNKNOWN
    assert "reasoning:budget_unknown" in q_effort.unknown_components
    with pytest.raises(billing.StrictBudgetRefusal) as exc_effort:
        strict_led.reserve(q_effort)
    assert exc_effort.value.reason_code == "unbounded_reasoning"

    # Storage pricing: explicit storage rate + TTL is bounded; unpriced store request is unknown.
    cached_payload = {
        "model": "gpt-mock",
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "cache me", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]},
            {"role": "user", "content": "hi"},
        ],
        "max_tokens": 20,
    }
    cfg_storage = _cfg(price_cache_storage_per_mtok_hour=2.0)
    q_storage = billing.quote_attempt(cfg_storage, payload=cached_payload, max_tokens=20)
    assert q_storage.upper_bound_proven is True
    assert q_storage.storage_bound_usd > 0.0
    assert q_storage.cache_storage_usd == q_storage.storage_bound_usd
    q_no_storage_price = billing.quote_attempt(cfg, payload=cached_payload, max_tokens=20)
    assert q_no_storage_price.count_confidence == billing.COUNT_UNKNOWN
    assert "storage:unknown" in q_no_storage_price.unknown_components

    store_payload = {
        "model": "gpt-mock",
        "messages": [{"role": "user", "content": "store this"}],
        "max_tokens": 20,
        "store": True,
    }
    q_store = billing.quote_attempt(cfg, payload=store_payload, max_tokens=20)
    assert q_store.count_confidence == billing.COUNT_UNKNOWN
    assert "storage:unknown" in q_store.unknown_components
    with pytest.raises(billing.StrictBudgetRefusal) as exc3:
        strict_led.reserve(q_store)
    assert exc3.value.reason_code == "unknown_storage"

    # Tier change: advisory chars heuristic stays below threshold but proven
    # UTF-8 bound crosses it -> long-context rates must be reserved.
    tier_cfg = _cfg(model="claude-sonnet-4-mock", price_in=3.0, price_out=15.0)
    tier_payload = {
        "model": "claude-sonnet-4-mock",
        "messages": [{"role": "user", "content": "你" * 70_000}],
        "max_tokens": 10,
    }
    q_tier = billing.quote_attempt(tier_cfg, payload=tier_payload, max_tokens=10, estimate_fn=estimate_tokens)
    assert q_tier.estimated_input_tokens < 200_000
    assert q_tier.bound_input_tokens > 200_000
    assert q_tier.context_tier == "long_context"
    assert q_tier.input_per_mtok == 6.0
    assert q_tier.output_per_mtok == 22.5
    exact_tier = (Decimal(q_tier.bound_input_tokens) * Decimal("6.0") + Decimal(10) * Decimal("22.5")) / Decimal(1_000_000)
    assert Decimal(str(q_tier.upper_bound_usd)) >= exact_tier

    # Both sides of the long-context threshold.
    r_eq = billing.resolve_rates(tier_cfg, prompt_tokens=200_000)
    r_over = billing.resolve_rates(tier_cfg, prompt_tokens=200_001)
    assert r_eq.context_tier == "standard" and r_eq.input_per_mtok == 3.0
    assert r_over.context_tier == "long_context" and r_over.input_per_mtok == 6.0


# ---------------------------------------------------------------- decimal / micro accounting


def test_decimal_micro_accounting_rounding_fractional_and_many_tiny_calls(tmp_path):
    assert billing.usd_to_micro("0.0000001", rounding="ceil") == 1
    assert billing.usd_to_micro("0.0000005", rounding="half_up") == 1
    assert billing.usd_to_micro("0.0000004", rounding="half_up") == 0
    assert billing.micro_to_usd(3) == 0.000003

    # Conservative reservation rounding: fractional micro bound rounds UP.
    cfg = _cfg(price_in=0.1, price_out=0.3)
    payload = {"model": "gpt-mock", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
    q = billing.quote_attempt(cfg, payload=payload, max_tokens=1, estimate_fn=estimate_tokens)
    exact = (
        Decimal(q.bound_input_tokens) * Decimal("0.1")
        + Decimal(q.bound_output_tokens) * Decimal("0.3")
    ) / Decimal(1_000_000)
    expected = (exact / billing.MICRO_USD).quantize(Decimal("1"), rounding=ROUND_CEILING) * billing.MICRO_USD
    assert Decimal(str(q.upper_bound_usd)) == expected
    assert expected >= exact
    assert expected - exact < billing.MICRO_USD

    # Fractional charge from Decimal rates is exact (no binary float drift).
    frac_cfg = _cfg(
        model="qwen-mock",
        provider="dashscope",
        price_in=0.06,
        price_out=0.36,
        price_cached=0.003,
        price_write=0.075,
    )
    frac_q = billing.quote_attempt(
        frac_cfg,
        payload={"model": "qwen-mock", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10},
        max_tokens=10,
    )
    cost = billing.compute_actual_cost(
        frac_q,
        {
            "prompt_tokens": 10_000,
            "completion_tokens": 3_333,
            "cached_tokens": 4_000,
            "cache_write_tokens": 1_500,
        },
    )
    expected_cost = (
        Decimal(4500) * Decimal("0.06")
        + Decimal(4000) * Decimal("0.003")
        + Decimal(1500) * Decimal("0.075")
        + Decimal(3333) * Decimal("0.36")
    ) / Decimal(1_000_000)
    assert Decimal(str(cost.actual_usd)) == expected_cost
    assert cost.actual_usd == float(expected_cost)
    assert cost.input_cost_usd == float(Decimal(4500) * Decimal("0.06") / Decimal(1_000_000))
    assert cost.cached_cost_usd == float(Decimal(4000) * Decimal("0.003") / Decimal(1_000_000))
    assert cost.cache_write_cost_usd == float(Decimal(1500) * Decimal("0.075") / Decimal(1_000_000))
    assert cost.output_cost_usd == float(Decimal(3333) * Decimal("0.36") / Decimal(1_000_000))

    # Many tiny calls: exact Decimal accumulation in the durable ledger.
    tiny_cfg = _cfg(price_in=0.0, price_out=1.3)  # 1 output token = $0.0000013
    tiny_q = billing.quote_attempt(
        tiny_cfg,
        payload={"model": "gpt-mock", "messages": [{"role": "user", "content": ""}], "max_tokens": 1},
        max_tokens=1,
    )
    # Reserve bound covers 1 token at 1.3/M = $0.0000013 -> ceil $0.000002.
    assert tiny_q.upper_bound_usd == 0.000002
    led = billing.BillingLedger(
        tmp_path / "tiny.json", root_task_id="tiny", max_cost_usd=1.0, strict=True, max_reservation_usd=2.0
    )
    for i in range(200):
        rid = led.reserve(tiny_q)
        c = billing.compute_actual_cost(tiny_q, {"prompt_tokens": 0, "completion_tokens": 1})
        led.settle(rid, c)
    snap = led.snapshot()
    assert snap["spent_usd"] == 0.00026
    assert snap["committed_usd"] == 0.00026
    assert snap["totals"]["metered_api_micro_usd"] == 260

    # Both sides of each strict cap boundary (exact fit accepted, +1 micro refused,
    # cap one micro below refused).
    bound = 0.000002
    exact_led = billing.BillingLedger(
        tmp_path / "cap_exact.json", root_task_id="cap", max_cost_usd=bound, strict=True, max_reservation_usd=2.0
    )
    r1 = exact_led.reserve(_small_quote(bound, tag="a"))
    assert r1
    with pytest.raises(billing.StrictBudgetRefusal) as exc:
        exact_led.reserve(_small_quote(0.000001, tag="b"))
    assert exc.value.reason_code == "cap_exceeded"
    below_led = billing.BillingLedger(
        tmp_path / "cap_below.json", root_task_id="cap2", max_cost_usd=0.000001, strict=True, max_reservation_usd=2.0
    )
    with pytest.raises(billing.StrictBudgetRefusal) as exc2:
        below_led.reserve(_small_quote(bound, tag="c"))
    assert exc2.value.reason_code == "cap_exceeded"

    # Per-call maximum liability reservation ($2.00) is enforced before dispatch.
    with pytest.raises(billing.StrictBudgetRefusal) as exc3:
        exact_led.reserve(_small_quote(2.000001, tag="too-big"))
    assert exc3.value.reason_code == "max_reservation_exceeded"


# ---------------------------------------------------------------- ledger context


def test_ledger_context_roots_projects_daily_rollover_nested_retries_clients_scheduled_providers(tmp_path):
    path = tmp_path / "shared.json"
    t_day1 = datetime(2026, 12, 17, 23, 50, tzinfo=timezone.utc).timestamp()
    t_day2 = datetime(2026, 12, 18, 0, 10, tzinfo=timezone.utc).timestamp()

    led = billing.BillingLedger(
        path,
        root_task_id="root-A",
        project_id="proj-1",
        max_cost_usd=10.0,
        daily_limit_usd=0.03,
        project_limits_usd={"proj-1": 0.02},
        strict=True,
        max_reservation_usd=2.0,
    )
    # Failed pre-dispatch retry released at $0; retry succeeds with provider switch.
    q_fail = _small_quote(0.01, tag="retry-fail", root_task_id="root-A", child_id="root-A/worker/child",
                          role="worker", client_id="cli-1", scheduled_task_id="sched-1",
                          attempt_id="att-1", request_id="req-1", attempt_index=1)
    rid_fail = led.reserve(q_fail, now=t_day1)
    led.release_unbilled(rid_fail, reason="http_429", status_code=429, now=t_day1)
    q_ok = _small_quote(0.01, tag="retry-ok", root_task_id="root-A", child_id="root-A/worker/child",
                        role="worker", client_id="cli-1", scheduled_task_id="sched-1",
                        attempt_id="att-2", request_id="req-2", retry_of="att-1", attempt_index=2,
                        provider="anthropic")
    ent_ok = _settle_direct(led, q_ok, prompt=1000, completion=250, accepted=True, now=t_day1)
    assert ent_ok["child_id"] == "root-A/worker/child"
    assert ent_ok["role"] == "worker"
    assert ent_ok["client_id"] == "cli-1"
    assert ent_ok["scheduled_task_id"] == "sched-1"
    assert ent_ok["retry_of"] == "att-1"
    assert ent_ok["attempt_index"] == 2
    assert ent_ok["wire_posts"] == 1
    # Provider switch on the same child stream (anthropic -> openai).
    q_switch = _small_quote(0.0015, tag="retry-switch", root_task_id="root-A",
                            child_id="root-A/worker/child", role="worker", client_id="cli-1",
                            scheduled_task_id="sched-1", attempt_id="att-3", request_id="req-3",
                            retry_of="att-2", attempt_index=3, provider="openai")
    _settle_direct(led, q_switch, prompt=100, completion=10, accepted=True, now=t_day1)
    assert led.snapshot(now=t_day1)["provider_switches"] >= 1

    # Nested coordinator call for a second root/project on the same shared ledger.
    led_b = billing.BillingLedger(
        path,
        root_task_id="root-B",
        project_id="proj-2",
        max_cost_usd=10.0,
        daily_limit_usd=0.03,
        strict=True,
        max_reservation_usd=2.0,
    )
    q_b = _small_quote(0.01, tag="root-b", root_task_id="root-B", child_id="root-B",
                       role="coordinator", client_id="cli-2", scheduled_task_id="sched-2",
                       provider="openai")
    _settle_direct(led_b, q_b, prompt=1000, completion=100, accepted=True, now=t_day1)

    snap1 = led_b.snapshot(now=t_day1, remaining_attempts=2)
    assert set(snap1["root_task_ids"]) >= {"root-A", "root-B"}
    assert set(snap1["by_root"]) >= {"root-A", "root-B"}
    assert {"proj-1", "proj-2"} <= set(snap1["by_project"])
    assert "cli-1" in snap1["by_client"] and "sched-1" in snap1["by_scheduled_task"]
    assert "worker" in snap1["by_role"] and "coordinator" in snap1["by_role"]
    assert "anthropic" in snap1["by_provider"] and "openai" in snap1["by_provider"]
    assert snap1["coordinator_usd"] > 0.0 and snap1["coordinator_share"] > 0.0
    assert snap1["forecast_usd"] >= 0.0 and snap1["forecast_advisory"] is True
    assert snap1["cost_per_accepted_outcome_usd"] is not None
    assert snap1["cache_costs"]["total_usd"] == snap1["cache_cost_usd"]
    assert snap1["headroom_usd"] is not None and snap1["outstanding_usd"] == 0.0
    assert snap1["unknown_usd"] == 0.0
    assert snap1["day"] == "2026-12-17"

    # Daily cap: day 1 headroom is nearly exhausted; next reservation refused.
    # root-A actual total 0.012 + root-B 0.012 = 0.024, bound 0.01 -> 0.034 > 0.03.
    with pytest.raises(billing.StrictBudgetRefusal) as exc_day:
        led_b.reserve(_small_quote(0.01, tag="day-over", root_task_id="root-B", project_id="proj-2"), now=t_day1)
    assert exc_day.value.reason_code == "daily_cap_exceeded"

    # Project cap: proj-1 actual 0.012 + bound 0.01 > 0.02 limit.
    with pytest.raises(billing.StrictBudgetRefusal) as exc_proj:
        led.reserve(_small_quote(0.01, tag="proj-over", root_task_id="root-A", project_id="proj-1"), now=t_day2)
    assert exc_proj.value.reason_code == "project_cap_exceeded"

    # Day rollover: on the next UTC day the daily cap resets while global persists.
    q_day2 = _small_quote(0.01, tag="day2", root_task_id="root-B", project_id="proj-2")
    _settle_direct(led_b, q_day2, prompt=1000, completion=100, accepted=True, now=t_day2)
    snap2 = led_b.snapshot(now=t_day2)
    assert snap2["day"] == "2026-12-18"
    assert snap2["daily_spent_usd"] < 0.02
    assert snap2["daily_reserved_usd"] == 0.0
    assert snap2["spent_usd"] > 0.02
    assert snap2["daily_remaining_usd"] is not None

    # Exactly-once replacement: duplicate settle returns same receipt, no double count.
    receipt = led_b.export_receipt(now=t_day2)
    assert receipt["totals"]["metered_api_usd"] > 0.0
    before = receipt["totals"]["metered_api_usd"]
    # Restart reopen and reconcile exported totals without double counting.
    reopened = billing.BillingLedger(path, root_task_id="root-B", max_cost_usd=10.0, strict=True)
    rec2 = reopened.export_receipt(now=t_day2)
    assert rec2["totals"]["metered_api_usd"] == before
    recon = billing.reconcile_receipts(receipt, rec2, provider_total_usd=before)
    assert recon["reconciled"] is True
    assert recon["duplicates_skipped"] >= len(receipt["entries"])
    assert recon["totals"]["metered_api_usd"] == before
    fresh = billing.BillingLedger(tmp_path / "fresh.json", root_task_id="fresh", max_cost_usd=10.0, strict=True)
    assert fresh.import_receipt(receipt)["imported"] == len(receipt["entries"])
    dup = fresh.import_receipt(receipt)
    assert dup["imported"] == 0 and dup["duplicates_skipped"] == len(receipt["entries"])
    assert fresh.snapshot()["spent_usd"] == before
    agg = billing.aggregate_ledgers([led, led_b])
    assert agg["totals"]["metered_api_usd"] == before


def test_missing_receipts_retain_max_liability_and_retries_are_exactly_once(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "missing.json", root_task_id="missing", max_cost_usd=5.0, strict=True, max_reservation_usd=2.0
    )
    quote = _small_quote(0.444, tag="missing")
    rid = led.reserve(quote)
    led.mark_dispatched(rid)
    led.record_wire_post(rid)
    cost_missing = billing.compute_actual_cost(quote, {})
    assert cost_missing.usage_reported is False and cost_missing.actual_usd is None
    with pytest.raises(billing.StrictBudgetRefusal) as exc:
        led.settle(rid, cost_missing)
    assert exc.value.reason_code == "unknown_usage"
    snap = led.snapshot()
    assert snap["poisoned"] is True
    assert snap["unknown_usd"] == 0.444
    assert snap["ambiguous_liability_usd"] == 0.444
    assert snap["outstanding_usd"] == 0.0
    assert snap["committed_usd"] >= 0.444
    # Strict missing receipt poisons further dispatch before wire.
    with pytest.raises(billing.StrictBudgetRefusal) as exc2:
        led.reserve(_small_quote(0.01, tag="after-missing"))
    assert exc2.value.reason_code == "poisoned"

    # Reconcile exactly once with known actual receipt.
    assert led.reconcile_ambiguous(rid, 0.125, note="provider receipt") is True
    assert led.reconcile_ambiguous(rid, 0.125, note="duplicate") is False
    snap2 = led.snapshot()
    assert snap2["unknown_usd"] == 0.0
    assert snap2["spent_usd"] == 0.125
    assert snap2["ambiguous_liability_usd"] == 0.0
    receipt = led.export_receipt()
    settled = [e for e in receipt["entries"] if e["reservation_id"] == rid and e["status"] == "settled"]
    assert len(settled) == 1

    # Duplicate settle of an already settled reservation never double counts.
    led2 = billing.BillingLedger(
        tmp_path / "dup.json", root_task_id="dup", max_cost_usd=5.0, strict=True, max_reservation_usd=2.0
    )
    q2 = _small_quote(0.01, tag="dup")
    rid2 = led2.reserve(q2)
    c2 = billing.compute_actual_cost(q2, {"prompt_tokens": 1000, "completion_tokens": 100})
    e1 = led2.settle(rid2, c2)
    e2 = led2.settle(rid2, c2)
    assert e1["entry_id"] == e2["entry_id"]
    assert led2.snapshot()["spent_usd"] == e1["actual_usd"]
    assert len([e for e in led2.export_receipt()["entries"] if e["status"] == "settled"]) == 1

    # Advisory missing receipt retains bound in unknown exposure, not metered spend.
    adv = billing.BillingLedger(tmp_path / "adv.json", root_task_id="adv", max_cost_usd=5.0, strict=False)
    q3 = _small_quote(0.25, tag="adv")
    rid3 = adv.reserve(q3)
    adv.mark_dispatched(rid3)
    adv.record_wire_post(rid3)
    cost_miss3 = billing.compute_actual_cost(q3, {}, prompt_est=10_000, out_tokens_est=1_000)
    ent3 = adv.settle(rid3, cost_miss3, accepted=False)
    assert ent3["status"] == "settled" and ent3["actual_usd"] is None
    assert ent3["estimated_usd"] > 0.0
    assert ent3["retained_liability_usd"] == 0.25
    # Unknown-pricing/missing usage advisory path via a quote with unknown rates.
    unknown_cfg = Config()
    unknown_cfg.base_url = "http://127.0.0.1:1/v1"
    unknown_cfg.provider = "openai"
    unknown_cfg.model = "never-priced-model"
    unknown_cfg.tier = "hosted"
    unknown_cfg.active_tier = "hosted"
    unknown_cfg.active_profile = "u"
    unknown_cfg.api_key = "x"
    q_unknown = billing.quote_attempt(
        unknown_cfg,
        payload={"model": "never-priced-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10},
        max_tokens=10,
    )
    rid_u = adv.reserve(q_unknown)
    cost_u = billing.compute_actual_cost(q_unknown, {"prompt_tokens": 100, "completion_tokens": 10})
    assert cost_u.actual_usd is None
    ent_u = adv.settle(rid_u, cost_u)
    assert ent_u["status"] == "settled" and ent_u["actual_usd"] is None
    snap_adv = adv.snapshot()
    assert snap_adv["spent_usd"] == 0.0
    assert snap_adv["unknown_usd"] >= 0.25
    assert snap_adv["totals"]["estimated_unreported_usd"] > 0.0


# ---------------------------------------------------------------- v0.9.4 replay


MODEL_SPECS = {
    "gpt-6.3-astra": {
        "provider": "openai",
        "sessions": 34,
        "records": 1755,
        "price_in": 8.0,
        "price_out": 40.0,
        "price_cached": 0.4,
        "price_write": 10.0,
        "input": 5265,
        "output": 476760,
        "reasoning": 45129,
        "cache_read": 130338176,
        "cache_write": 3346193,
    },
    "gemini-4-hydrogen": {
        "provider": "gemini",
        "sessions": 3,
        "records": 395,
        "price_in": 1.5,
        "price_out": 7.5,
        "price_cached": 0.075,
        "price_write": 0.0,
        "input": 28299995,
        "output": 122801,
        "reasoning": 51064,
        "cache_read": 70346874,
        "cache_write": 0,
    },
    "gemini-4-neon": {
        "provider": "gemini",
        "sessions": 23,
        "records": 417,
        "price_in": 3.0,
        "price_out": 15.0,
        "price_cached": 0.15,
        "price_write": 0.0,
        "input": 2164976,
        "output": 123384,
        "reasoning": 172014,
        "cache_read": 39421836,
        "cache_write": 0,
    },
    "deepseek-flash": {
        "provider": "deepseek",
        "sessions": 62,
        "records": 4956,
        "price_in": 0.15,
        "price_out": 0.6,
        "price_cached": 0.003,
        "price_write": 0.0,
        "input": 16079948,
        "output": 3174648,
        "reasoning": 2648361,
        "cache_read": 1338716032,
        "cache_write": 0,
    },
    "qwen4-35b-a3b": {
        "provider": "dashscope",
        "sessions": 15,
        "records": 1267,
        "price_in": 0.06,
        "price_out": 0.36,
        "price_cached": 0.003,
        "price_write": 0.075,
        "input": 8829,
        "output": 481079,
        "reasoning": 883191,
        "cache_read": 184445550,
        "cache_write": 4608544,
    },
}


def _split_int(total: int, n: int) -> list[int]:
    base, rem = divmod(int(total), int(n))
    return [base + 1 if i < rem else base for i in range(n)]


def _model_quote_template(spec: dict) -> billing.Quote:
    cfg = _cfg(
        model="synthetic",
        provider=spec["provider"],
        price_in=spec["price_in"],
        price_out=spec["price_out"],
        price_cached=spec["price_cached"],
        price_write=spec["price_write"],
    )
    return billing.quote_attempt(
        cfg,
        payload={"model": "synthetic", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1},
        max_tokens=1,
    )


def _build_v094_records() -> list[dict]:
    """Deterministic synthetic v0.9.4 pattern: 137 sessions, 8,790 records.

    Totals match the postmortem reconstruction (~$183.6966) and its
    coordinator/cache shares, including the coordinator's 93 zero-cache-read
    records (~$41.30) vs 294 cached records (~$7.66).
    """
    start = datetime(2026, 12, 17, 3, 17, 56, tzinfo=timezone.utc).timestamp()
    end = datetime(2026, 12, 18, 17, 38, 0, tzinfo=timezone.utc).timestamp()
    records: list[dict] = []
    session_global_idx = 0
    for model, spec in MODEL_SPECS.items():
        template = _model_quote_template(spec)
        n_sessions = spec["sessions"]
        n_records = spec["records"]
        if model == "gemini-4-hydrogen":
            # Coordinator session: 387 records (93 zero-cache + 294 cached).
            sess_records = [387, 3, 5]
            assert sum(sess_records) == n_records
            small_input = 49_125
            small_output = 8
            # Build coordinator records explicitly.
            zero_fresh = _split_int(27_340_000, 93)
            zero_out = _split_int(38_667, 93)
            rest_fresh = _split_int(910_870, 294)
            rest_out = _split_int(84_126, 294)
            rest_reason = _split_int(51_064, 294)
            rest_cache = _split_int(70_346_874, 294)
            small_in = _split_int(small_input, 8)
            small_out_split = _split_int(small_output, 8)
            small_i = 0
            model_seq = 0
            for s_idx, count in enumerate(sess_records):
                session = f"ses_hydrogen_{s_idx}"
                ts_base = start + (end - start) * (session_global_idx / 137.0)
                for r_idx in range(count):
                    if s_idx == 0:
                        if r_idx < 93:
                            fresh, out, reason, cache, write = (
                                zero_fresh[r_idx], zero_out[r_idx], 0, 0, 0
                            )
                        else:
                            j = r_idx - 93
                            fresh, out, reason, cache, write = (
                                rest_fresh[j], rest_out[j], rest_reason[j], rest_cache[j], 0
                            )
                        role = "coordinator"
                        parent = ""
                    else:
                        fresh = small_in[small_i]
                        out = small_out_split[small_i]
                        reason, cache, write = 0, 0, 0
                        small_i += 1
                        role = "worker"
                        parent = "ses_hydrogen_0"
                    ts = ts_base + r_idx * 0.25
                    records.append({
                        "session": session,
                        "parent": parent,
                        "model": model,
                        "provider": spec["provider"],
                        "role": role,
                        "timestamp": ts,
                        "fresh_input": fresh,
                        "output": out,
                        "reasoning": reason,
                        "cache_read": cache,
                        "cache_write": write,
                        "template": template,
                        "seq": model_seq,
                    })
                    model_seq += 1
                session_global_idx += 1
        else:
            sess_records = _split_int(n_records, n_sessions)
            assert sum(sess_records) == n_records
            fresh_all = _split_int(spec["input"], n_records)
            out_all = _split_int(spec["output"], n_records)
            reason_all = _split_int(spec["reasoning"], n_records)
            cache_all = _split_int(spec["cache_read"], n_records)
            write_all = _split_int(spec["cache_write"], n_records)
            model_seq = 0
            for s_idx, count in enumerate(sess_records):
                session = f"ses_{model.replace('.', '_')}_{s_idx}"
                ts_base = start + (end - start) * (session_global_idx / 137.0)
                for r_idx in range(count):
                    records.append({
                        "session": session,
                        "parent": "ses_d7dfe570dffe8qq8CJ6DkfCRme",
                        "model": model,
                        "provider": spec["provider"],
                        "role": "worker",
                        "timestamp": ts_base + r_idx * 0.25,
                        "fresh_input": fresh_all[model_seq],
                        "output": out_all[model_seq],
                        "reasoning": reason_all[model_seq],
                        "cache_read": cache_all[model_seq],
                        "cache_write": write_all[model_seq],
                        "template": template,
                        "seq": model_seq,
                    })
                    model_seq += 1
                session_global_idx += 1
    assert len(records) == 8790
    assert session_global_idx == 137
    # Attach a unique quote and exact Decimal cost to each record.
    for index, rec in enumerate(records):
        template = rec.pop("template")
        usage = {
            "prompt_tokens": rec["fresh_input"] + rec["cache_read"] + rec["cache_write"],
            "completion_tokens": rec["output"] + rec["reasoning"],
            "cached_tokens": rec["cache_read"],
            "cache_write_tokens": rec["cache_write"],
            "completion_tokens_details": {"reasoning_tokens": rec["reasoning"]},
        }
        q0 = dataclasses.replace(
            template,
            quote_id=f"qt_replay_{index:05d}",
            attempt_id=f"att_replay_{index:05d}",
            request_id=f"req_replay_{index:05d}",
            root_task_id="ses_d7dfe570dffe8qq8CJ6DkfCRme",
            child_id=rec["session"],
            role=rec["role"],
            client_id="openchamber-replay",
            scheduled_task_id=rec.get("parent") or "coordinator",
            model=rec["model"],
            provider=rec["provider"],
            count_confidence=billing.COUNT_DEFENSIBLE_UPPER_BOUND,
            upper_bound_proven=True,
            unknown_components=(),
        )
        cost0 = billing.compute_actual_cost(q0, usage)
        assert cost0.actual_usd is not None
        bound_d = billing._ceil_micro_usd(billing.to_decimal(cost0.actual_usd))
        quote = dataclasses.replace(
            q0,
            upper_bound_usd=float(bound_d),
            defensible_upper_bound_usd=float(bound_d),
        )
        rec["quote"] = quote
        rec["usage"] = usage
        rec["cost"] = cost0
        rec["expected_usd"] = float(bound_d)
    return records


def _replay_entry(rec: dict, index: int) -> dict:
    q = rec["quote"]
    c = rec["cost"]
    entry = {
        "entry_id": f"ent_replay_{index:05d}",
        "reservation_id": f"res_replay_{index:05d}",
        "root_task_id": q.root_task_id,
        "child_id": q.child_id,
        "attempt_id": q.attempt_id,
        "request_id": q.request_id,
        "project_id": "v094",
        "role": q.role,
        "client_id": q.client_id,
        "scheduled_task_id": q.scheduled_task_id,
        "retry_of": "",
        "attempt_index": 1,
        "site": "replay",
        "model": q.model,
        "endpoint": q.endpoint,
        "provider": q.provider,
        "billing_mode": q.billing_mode,
        "status": "settled",
        "reserved_usd": q.upper_bound_usd,
        "reserved_micro_usd": billing.usd_to_micro(q.upper_bound_usd, rounding="ceil"),
        "wire_posts": 1,
        "actual_usd": c.actual_usd,
        "actual_micro_usd": c.actual_micro_usd,
        "retained_liability_usd": 0.0,
        "retained_liability_micro_usd": 0,
        "estimated_usd": c.estimated_usd,
        "usage_reported": True,
        "is_estimated": False,
        "price_status": q.price_status,
        "rate_source": q.rate_source,
        "currency": q.currency,
        "rate_version": q.rate_version,
        "context_tier": q.context_tier,
        "prompt_tokens": c.prompt_tokens,
        "completion_tokens": c.completion_tokens,
        "fresh_input_tokens": c.fresh_input_tokens,
        "cached_tokens": c.cached_tokens,
        "cache_write_tokens": c.cache_write_tokens,
        "reasoning_tokens": c.reasoning_tokens,
        "provider_tool_usd": c.provider_tool_usd,
        "input_cost_usd": c.input_cost_usd,
        "output_cost_usd": c.output_cost_usd,
        "cached_cost_usd": c.cached_cost_usd,
        "cache_write_cost_usd": c.cache_write_cost_usd,
        "reasoning_cost_usd": c.reasoning_cost_usd,
        "accepted_outcome": True,
        "usage_count_confidence": billing.COUNT_EXACT,
        "count_confidence": q.count_confidence,
        "unknown_components": [],
        "finish_reason": "stop",
        "timestamp": rec["timestamp"],
    }
    return entry


def test_v094_replay_8790_records_missing_receipts_day_rollover_concurrent_and_reconcile(tmp_path):
    records = _build_v094_records()
    assert len(records) == 8790
    assert len({r["session"] for r in records}) == 137

    # Full synthetic v0.9.4 replay ingested into a durable ledger.
    ledger_path = tmp_path / "v094_replay.json"
    ledger = billing.BillingLedger(
        ledger_path,
        root_task_id="ses_d7dfe570dffe8qq8CJ6DkfCRme",
        project_id="v094",
        max_cost_usd=0.0,
        strict=False,
        max_reservation_usd=2.0,
        clock=lambda: records[-1]["timestamp"],
    )
    entries = [_replay_entry(rec, i) for i, rec in enumerate(records)]
    imported = ledger.import_receipt({"entries": entries}, now=records[-1]["timestamp"])
    assert imported["imported"] == 8790
    receipt = ledger.export_receipt(now=records[-1]["timestamp"])
    totals = receipt["totals"]
    assert totals["settled_attempts"] == 8790
    assert abs(totals["metered_api_usd"] - 183.696639436) < 0.01
    assert abs(totals["metered_api_usd"] - 183.70) < 0.01
    assert totals["attempts"] == 8790
    assert totals["wire_posts"] == 8790

    # Postmortem model shares.
    by_model = receipt["by_model"]
    assert abs(by_model["gpt-6.3-astra"]["metered_api_usd"] - 106.51488) < 0.01
    assert abs(by_model["gemini-4-hydrogen"]["metered_api_usd"] - 49.0300) < 0.02
    assert abs(by_model["gemini-4-neon"]["metered_api_usd"] - 16.83917) < 0.01
    assert abs(by_model["deepseek-flash"]["metered_api_usd"] - 9.92195) < 0.01
    assert abs(by_model["qwen4-35b-a3b"]["metered_api_usd"] - 1.39064) < 0.01

    # Coordinator share (~$48.956 of $183.70 = 26.65%) and cache shares.
    assert abs(receipt["coordinator_usd"] - 48.9563) < 0.01
    assert abs(receipt["coordinator_share"] - (48.9563 / 183.69664)) < 0.005
    astra_cache = (
        by_model["gpt-6.3-astra"]["cache_read_usd"]
        + by_model["gpt-6.3-astra"]["cache_write_usd"]
    )
    assert abs(by_model["gpt-6.3-astra"]["cache_read_usd"] - 52.135) < 0.02
    assert abs(by_model["gpt-6.3-astra"]["cache_write_usd"] - 33.462) < 0.02
    assert abs(astra_cache / by_model["gpt-6.3-astra"]["metered_api_usd"] - 0.803) < 0.02
    assert receipt["cache_cost_usd"] > 0.0
    assert 0.5 < receipt["cache_share"] < 0.65
    assert receipt["cache_costs"]["total_usd"] == receipt["cache_cost_usd"]

    # Coordinator cache loss: 93 zero-cache records cost ~$41.30; 294 cached ~$7.66.
    coord_records = [r for r in records if r["role"] == "coordinator"]
    assert len(coord_records) == 387
    zero_cache = [r for r in coord_records if r["cache_read"] == 0]
    cached = [r for r in coord_records if r["cache_read"] > 0]
    assert len(zero_cache) == 93 and len(cached) == 294
    zero_cost = sum(r["cost"].actual_usd for r in zero_cache)
    cached_cost = sum(r["cost"].actual_usd for r in cached)
    assert abs(zero_cost - 41.30) < 0.05
    assert abs(cached_cost - 7.656) < 0.05
    assert zero_cost > 5.0 * cached_cost  # cache loss is the dominant coordinator cost

    # Missing receipts + day rollover + concurrent reservations on the same
    # deterministic synthetic pattern (strict $50 cap, max reservation $2.00).
    ordered = sorted(records, key=lambda r: (-r["cost"].actual_usd, r["seq"]))
    max_bound = max(r["expected_usd"] for r in records)
    assert max_bound <= 2.00
    strict_path = tmp_path / "v094_strict50.json"
    strict_led = billing.BillingLedger(
        strict_path,
        root_task_id="ses_d7dfe570dffe8qq8CJ6DkfCRme",
        max_cost_usd=50.0,
        strict=True,
        max_reservation_usd=2.0,
    )
    day1 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc).timestamp()
    day2 = datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc).timestamp()
    settled_count = 0
    refusal_seen = None
    first_refusal_bound = None
    for rec in ordered:
        q = dataclasses.replace(
            rec["quote"],
            attempt_id=f"att_strict_{rec['seq']}",
            request_id=f"req_strict_{rec['seq']}",
        )
        now = day1 if rec["timestamp"] < datetime(2026, 12, 18, tzinfo=timezone.utc).timestamp() else day2
        try:
            rid = strict_led.reserve(q, now=now)
        except billing.StrictBudgetRefusal as exc:
            refusal_seen = exc.reason_code
            first_refusal_bound = q.upper_bound_usd
            assert strict_led.snapshot(now=now)["committed_usd"] <= 50.0 + 1e-9
            break
        strict_led.mark_dispatched(rid, now=now)
        strict_led.record_wire_post(rid)
        strict_led.settle(rid, rec["cost"], site="replay", now=now)
        settled_count += 1
    assert refusal_seen == "cap_exceeded"
    snap_strict = strict_led.snapshot(now=day2)
    assert snap_strict["committed_usd"] <= 50.0 + 1e-9
    assert snap_strict["reserved_usd"] == 0.0
    assert snap_strict["outstanding_usd"] == 0.0
    assert settled_count > 0
    strict_receipt = strict_led.export_receipt(now=day2)
    settled_entries = [e for e in strict_receipt["entries"] if e["status"] == "settled"]
    refused_entries = [e for e in strict_receipt["entries"] if e["status"] == "refused"]
    assert len(settled_entries) == settled_count
    assert strict_receipt["totals"]["wire_posts"] == settled_count == len(settled_entries)
    assert all(e["wire_posts"] == 0 for e in refused_entries)
    assert first_refusal_bound is not None
    assert strict_receipt["totals"]["total_committed_usd"] + first_refusal_bound > 50.0
    # The refused attempt was not dispatched.
    assert strict_receipt["totals"]["total_committed_usd"] <= 50.0 + 1e-9

    # Day rollover: a daily-limited ledger refuses day 1 then allows day 2.
    roll_path = tmp_path / "rollover.json"
    roll = billing.BillingLedger(
        roll_path,
        root_task_id="roll",
        max_cost_usd=50.0,
        daily_limit_usd=1.0,
        strict=True,
        max_reservation_usd=2.0,
    )
    day_records = [r for r in ordered if r["expected_usd"] < 0.6][:5]
    accepted_d1 = 0
    for rec in day_records:
        q = dataclasses.replace(rec["quote"], attempt_id=f"att_roll1_{rec['seq']}", request_id=f"req_roll1_{rec['seq']}")
        try:
            rid = roll.reserve(q, now=day1)
        except billing.StrictBudgetRefusal as exc:
            assert exc.reason_code == "daily_cap_exceeded"
            break
        roll.mark_dispatched(rid, now=day1)
        roll.record_wire_post(rid)
        roll.settle(rid, rec["cost"], now=day1)
        accepted_d1 += 1
    assert accepted_d1 >= 2
    assert roll.snapshot(now=day1)["daily_committed_usd"] <= 1.0 + 1e-9
    q_next = dataclasses.replace(day_records[0]["quote"], attempt_id="att_roll2", request_id="req_roll2")
    rid2 = roll.reserve(q_next, now=day2)  # day rollover resets daily cap
    roll.settle(rid2, day_records[0]["cost"], now=day2)
    roll_snap = roll.snapshot(now=day2)
    assert roll_snap["day"] == "2026-12-18"
    assert roll_snap["daily_spent_usd"] == day_records[0]["cost"].actual_usd
    assert roll_snap["spent_usd"] > roll_snap["daily_spent_usd"]

    # Concurrent reservations near the strict $50 ceiling: atomic cap invariant.
    # Pre-charge exactly $8.50 of settled cost so $1.50 headroom remains.
    conc2 = billing.BillingLedger(
        tmp_path / "concurrent2.json",
        root_task_id="conc",
        max_cost_usd=10.0,
        strict=True,
        max_reservation_usd=2.0,
    )
    seed_entry = _replay_entry(
        {
            **records[0],
            "quote": dataclasses.replace(records[0]["quote"], upper_bound_usd=8.5, defensible_upper_bound_usd=8.5),
            "cost": dataclasses.replace(records[0]["cost"], actual_usd=8.5, estimated_usd=8.5),
        },
        99999,
    )
    conc2.import_receipt({"entries": [seed_entry]})
    assert conc2.snapshot()["spent_usd"] == 8.5
    barrier = threading.Barrier(8)
    results: list[str] = []
    lock = threading.Lock()

    def worker(idx: int):
        q = _small_quote(0.5, tag=f"race-{idx}", attempt_id=f"race-att-{idx}", request_id=f"race-req-{idx}")
        barrier.wait()
        try:
            conc2.reserve(q, now=day2)
            outcome = "OK"
        except billing.StrictBudgetRefusal as exc:
            outcome = exc.reason_code
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Headroom $1.50 with $0.50 bounds => exactly 3 may reserve, rest refused.
    assert results.count("OK") == 3
    assert results.count("cap_exceeded") == 5
    conc_receipt = conc2.export_receipt(now=day2)
    assert conc_receipt["totals"]["reserved_usd"] == 1.5
    assert conc_receipt["totals"]["total_committed_usd"] == 10.0
    assert conc_receipt["totals"]["total_committed_usd"] <= 10.0 + 1e-9

    # Missing receipt in a strict replay ledger retains max liability and stops.
    miss = billing.BillingLedger(
        tmp_path / "missing_strict.json",
        root_task_id="miss",
        max_cost_usd=5.0,
        strict=True,
        max_reservation_usd=2.0,
    )
    q_miss = dataclasses.replace(ordered[0]["quote"], attempt_id="att_miss", request_id="req_miss")
    rid_miss = miss.reserve(q_miss, now=day1)
    miss.mark_dispatched(rid_miss, now=day1)
    miss.record_wire_post(rid_miss)
    with pytest.raises(billing.StrictBudgetRefusal) as exc_miss:
        miss.settle(rid_miss, billing.compute_actual_cost(q_miss, {}), now=day1)
    assert exc_miss.value.reason_code == "unknown_usage"
    miss_snap = miss.snapshot(now=day1)
    assert miss_snap["unknown_usd"] == q_miss.upper_bound_usd
    assert miss_snap["poisoned"] is True
    assert miss_snap["wire_posts" if "wire_posts" in miss_snap else "totals"]["wire_posts"] >= 1

    # Restart reconciliation of the full replay export without double counting.
    reopened = billing.BillingLedger(
        ledger_path,
        root_task_id="ses_d7dfe570dffe8qq8CJ6DkfCRme",
        max_cost_usd=0.0,
        strict=False,
    )
    receipt_after_restart = reopened.export_receipt(now=records[-1]["timestamp"])
    assert receipt_after_restart["totals"]["metered_api_usd"] == totals["metered_api_usd"]
    recon = billing.reconcile_receipts(
        receipt,
        receipt_after_restart,
        provider_total_usd=totals["metered_api_usd"],
    )
    assert recon["unique_entries"] == 8790
    assert recon["duplicates_skipped"] == 8790
    assert recon["totals"]["metered_api_usd"] == totals["metered_api_usd"]
    assert recon["variance_usd"] == 0.0 and recon["reconciled"] is True

    # Traffic outside Pedacito's control: SH-2 hosted product calls (~$2.89),
    # local electricity, flat-rate quotas, provider invoice variance.
    outside = billing.outside_control_summary(
        receipt, external_product_calls_usd=0.688 + 0.65 + 1.55
    )
    assert abs(outside["pedacito_metered_usd"] - 183.6966) < 0.01
    assert abs(outside["external_product_calls_usd"] - 2.888) < 1e-9
    assert abs(outside["reconstructed_total_usd"] - 186.5846) < 0.01
    octrl = outside["outside_pedacito_control"]
    assert octrl["external_product_calls_usd"] == 2.888
    assert "unknown" in octrl["provider_invoice_or_discount_variance"]
    assert "excluded" in octrl["separate_planning_chats_audit_future_work"]
    assert receipt["outside_control"]["flat_rate_quota_calls"] == 0
    assert receipt["outside_control"]["local_gpu_seconds"] == 0.0
    assert receipt["provider_estimate_is_guarantee"] is False
