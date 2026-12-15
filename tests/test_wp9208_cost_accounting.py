"""WP-9208-C exhaustive real-boundary acceptance tests for hosted cost accounting.

Every scenario runs against the real :class:`LoopbackMultiProviderServer`
(wire HTTP sockets for OpenAI, Anthropic, and Gemini), real ``LLMClient`` /
transport code, a real on-disk :class:`billing.BillingLedger`, and real OS
worker subprocesses for concurrency/SIGKILL coverage.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, roles  # noqa: E402
from pedacito.config import Config, load  # noqa: E402
from pedacito.llm import BudgetExceeded, LLMClient, LLMError  # noqa: E402
from tests.helpers.v092_harnesses import (  # noqa: E402
    LoopbackMultiProviderServer,
    isolated_xdg_env,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = (
    ("openai", "openai_base_url", "gpt-mock"),
    ("anthropic", "anthropic_base_url", "claude-mock"),
    ("gemini", "gemini_base_url", "gemini-2.5-flash-mock"),
)


def _hosted_cfg(
    base_url: str,
    *,
    provider: str = "openai",
    model: str = "gpt-mock",
    price_in: float | None = None,
    price_out: float | None = None,
    price_cached: float | None = None,
    price_write: float | None = None,
    profile: str = "mock",
    tmp_path: Path | None = None,
    **extra,
) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.provider = provider
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = profile
    cfg.api_key = "sk-mock-wp9208c-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    if tmp_path is not None:
        cfg._root = str(tmp_path)
    if price_in is not None:
        cfg.price_input_per_mtok = price_in
        cfg.sources["price_input_per_mtok"] = f"profile '{profile}' (explicit)"
    if price_out is not None:
        cfg.price_output_per_mtok = price_out
        cfg.sources["price_output_per_mtok"] = f"profile '{profile}' (explicit)"
    if price_cached is not None:
        cfg.price_cached_per_mtok = price_cached
        cfg.sources["price_cached_per_mtok"] = f"profile '{profile}' (explicit)"
    if price_write is not None:
        cfg.price_cache_write_per_mtok = price_write
        cfg.sources["price_cache_write_per_mtok"] = f"profile '{profile}' (explicit)"
    for key, value in extra.items():
        setattr(cfg, key, value)
    return cfg


def _worker_env() -> dict[str, str]:
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    return env


# ---------------------------------------------------------------- 1. cold/warm cache + free reads


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("provider,url_attr,model", PROVIDERS)
def test_cold_and_warm_cache_with_explicit_free_cached_reads(
    tmp_path, provider, url_attr, model, stream
):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {
                "provider": provider,
                "text": f"{provider} cold cache reply",
                "usage": {
                    "prompt_tokens": 2000,
                    "completion_tokens": 100,
                    "cached_tokens": 0,
                },
            },
            {
                "provider": provider,
                "text": f"{provider} warm cache reply",
                "usage": {
                    "prompt_tokens": 2000,
                    "completion_tokens": 100,
                    "cached_tokens": 1500,
                },
            },
        )
        cfg = _hosted_cfg(
            getattr(srv, url_attr),
            provider=provider,
            model=model,
            price_in=10.0,
            price_out=30.0,
            price_cached=0.0,  # explicit FREE cached reads
            profile="cache-free",
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            f"cache-{provider}-{stream}",
            max_cost_usd=1.0,
            strict=True,
            workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert (
                client.chat([{"role": "user", "content": "cache me"}], 200, stream=stream)
                == f"{provider} cold cache reply"
            )
            cold_cost = (2000 * 10.0 + 100 * 30.0) / 1_000_000.0
            assert abs(client.stats["cost"] - cold_cost) < 1e-9
            quote = client.last_quote
            assert quote is not None
            assert quote.cached_per_mtok == 0.0
            assert quote.price_status == billing.PRICE_STATUS_KNOWN

            assert (
                client.chat([{"role": "user", "content": "cache me"}], 200, stream=stream)
                == f"{provider} warm cache reply"
            )
            warm_cost = (500 * 10.0 + 1500 * 0.0 + 100 * 30.0) / 1_000_000.0
            naive_full_rate_cost = (2000 * 10.0 + 100 * 30.0) / 1_000_000.0
            assert warm_cost < naive_full_rate_cost
            assert abs((client.stats["cost"] - cold_cost) - warm_cost) < 1e-9
            assert abs(client.stats["cost"] - (cold_cost + warm_cost)) < 1e-9

        assert [(r["provider"], r["model"]) for r in srv.requests] == [
            (provider, model),
            (provider, model),
        ]
        receipt = ledger.export_receipt()
        assert abs(receipt["totals"]["metered_api_usd"] - (cold_cost + warm_cost)) < 1e-9
        settled = [e for e in receipt["entries"] if e["status"] == "settled"]
        assert len(settled) == 2
        assert settled[0]["cached_tokens"] == 0
        assert settled[1]["cached_tokens"] == 1500
        assert abs(settled[0]["actual_usd"] - cold_cost) < 1e-9
        assert abs(settled[1]["actual_usd"] - warm_cost) < 1e-9
        # Explicit 0.0 cached price must be preserved as explicit zero, never
        # rewritten to the full input rate, in every wire format.
        assert settled[1]["price_status"] == billing.PRICE_STATUS_KNOWN
        assert settled[1]["actual_usd"] < naive_full_rate_cost


# ---------------------------------------------------------------- 2. helper price isolation


def test_helper_profile_price_isolation_and_unknown_helper_fails_closed(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {
                "provider": "openai",
                "model": "gpt-parent-mock",
                "text": "parent ok",
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
            },
            {
                "provider": "openai",
                "model": "gpt-helper-priced-mock",
                "text": "priced helper ok",
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
            },
        )
        repo = tmp_path / "repo"
        repo.mkdir()
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            "\n".join(
                [
                    'tier = "hosted"',
                    "log_sessions = false",
                    "log_events = false",
                    "",
                    "[profiles.parent]",
                    f'base_url = "{srv.openai_base_url}"',
                    'provider = "openai"',
                    'model = "gpt-parent-mock"',
                    'api_key = "sk-mock-wp9208c-parent"',
                    "price_input_per_mtok = 10.0",
                    "price_output_per_mtok = 30.0",
                    "price_cached_per_mtok = 0.0",
                    "",
                    "[profiles.helper_unpriced]",
                    f'base_url = "{srv.anthropic_base_url}"',
                    'provider = "anthropic"',
                    'model = "claude-unpriced-helper-9208c"',
                    'api_key = "sk-mock-wp9208c-helper"',
                    "",
                    "[profiles.helper_priced]",
                    f'base_url = "{srv.openai_base_url}"',
                    'provider = "openai"',
                    'model = "gpt-helper-priced-mock"',
                    'api_key = "sk-mock-wp9208c-helper-priced"',
                    "price_input_per_mtok = 2.0",
                    "price_output_per_mtok = 10.0",
                    "price_cached_per_mtok = 0.25",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, isolated_xdg_env(tmp_path / "xdg"), clear=True):
            parent_cfg = load(
                root=repo,
                explicit=cfg_path,
                profile="parent",
                upgrade_user_config=False,
                warn_budgets=False,
            )
        parent_rates = billing.resolve_rates(parent_cfg)
        assert parent_rates.price_status == billing.PRICE_STATUS_KNOWN
        assert parent_rates.input_per_mtok == 10.0
        assert parent_rates.output_per_mtok == 30.0

        unpriced_cfg = roles.derive_config(parent_cfg, "helper_unpriced")
        assert unpriced_cfg is not None
        assert unpriced_cfg.active_profile == "helper_unpriced"
        assert unpriced_cfg.model == "claude-unpriced-helper-9208c"
        # Parent prices are still on the copied attributes, but they belong to
        # the parent profile and MUST be out of scope for the helper model.
        unpriced_rates = billing.resolve_rates(unpriced_cfg)
        assert unpriced_rates.price_status == billing.PRICE_STATUS_UNKNOWN
        assert unpriced_rates.input_per_mtok is None
        assert unpriced_rates.output_per_mtok is None

        priced_cfg = roles.derive_config(parent_cfg, "helper_priced")
        assert priced_cfg is not None
        priced_rates = billing.resolve_rates(priced_cfg)
        assert priced_rates.price_status == billing.PRICE_STATUS_KNOWN
        assert priced_rates.input_per_mtok == 2.0
        assert priced_rates.output_per_mtok == 10.0
        assert priced_rates.cached_per_mtok == 0.25
        assert priced_rates.input_per_mtok != parent_rates.input_per_mtok

        parent_cfg._child_task_id = "parent"
        unpriced_cfg._child_task_id = "helper-unpriced"
        priced_cfg._child_task_id = "helper-priced"
        ledger = billing.create_task_ledger(
            "helper-isolation",
            max_cost_usd=1.0,
            strict=True,
            workspace_root=tmp_path,
        )

        with billing.use_ledger(ledger, parent_cfg):
            parent_client = LLMClient(parent_cfg)
            parent_client.echo_stream = False
            assert (
                parent_client.chat([{"role": "user", "content": "hi"}], 200, stream=False)
                == "parent ok"
            )
        parent_cost = (1000 * 10.0 + 100 * 30.0) / 1_000_000.0
        assert abs(parent_client.stats["cost"] - parent_cost) < 1e-9

        # Unknown helper model price: strict mode must fail closed BEFORE wire.
        with billing.use_ledger(ledger, unpriced_cfg):
            with pytest.raises(BudgetExceeded) as exc:
                LLMClient(unpriced_cfg).chat(
                    [{"role": "user", "content": "hi"}], 200, stream=False
                )
        assert "unknown" in str(exc.value).lower()
        assert len(srv.requests) == 1  # only the parent call reached the wire

        with billing.use_ledger(ledger, priced_cfg):
            priced_client = LLMClient(priced_cfg)
            priced_client.echo_stream = False
            assert (
                priced_client.chat([{"role": "user", "content": "hi"}], 200, stream=False)
                == "priced helper ok"
            )
        helper_cost = (1000 * 2.0 + 100 * 10.0) / 1_000_000.0
        assert abs(priced_client.stats["cost"] - helper_cost) < 1e-9
        assert priced_client.last_quote.model == "gpt-helper-priced-mock"

        assert [(r["provider"], r["model"]) for r in srv.requests] == [
            ("openai", "gpt-parent-mock"),
            ("openai", "gpt-helper-priced-mock"),
        ]
        receipt = ledger.export_receipt()
        assert abs(receipt["totals"]["metered_api_usd"] - (parent_cost + helper_cost)) < 1e-9
        by_child = receipt["by_child"]
        assert abs(by_child["parent"]["metered_api_usd"] - parent_cost) < 1e-9
        assert abs(by_child["helper-priced"]["metered_api_usd"] - helper_cost) < 1e-9
        assert by_child["helper-unpriced"]["metered_api_usd"] == 0.0
        unpriced_entries = [
            e for e in receipt["entries"] if e["child_id"] == "helper-unpriced"
        ]
        assert len(unpriced_entries) == 1
        assert unpriced_entries[0]["status"] == "refused"
        assert unpriced_entries[0]["reason"] == "unknown_pricing"
        assert unpriced_entries[0]["price_status"] == billing.PRICE_STATUS_UNKNOWN


# ---------------------------------------------------------------- 3. long-context tier crossings


def test_long_context_tier_crossing_requotes_quote_and_settlement(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {
                "provider": "anthropic",
                "model": "claude-sonnet-4-mock",
                "text": "long tier reply",
                "usage": {"prompt_tokens": 200_001, "completion_tokens": 1000},
            }
        )
        cfg = _hosted_cfg(
            srv.anthropic_base_url,
            provider="anthropic",
            model="claude-sonnet-4-mock",
            price_in=3.0,
            price_out=15.0,
            profile="longctx",
            tmp_path=tmp_path,
        )

        small_payload = {
            "model": "claude-sonnet-4-mock",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 100,
        }
        large_payload = {
            "model": "claude-sonnet-4-mock",
            "messages": [{"role": "user", "content": "x" * 820_000}],
            "max_tokens": 100,
        }
        small_quote = billing.quote_attempt(cfg, payload=small_payload, max_tokens=100)
        large_quote = billing.quote_attempt(cfg, payload=large_payload, max_tokens=100)
        assert small_quote.context_tier == "standard"
        assert small_quote.input_per_mtok == 3.0
        assert small_quote.output_per_mtok == 15.0
        assert large_quote.context_tier == "long_context"
        assert large_quote.input_per_mtok == 6.0  # 2x input multiplier
        assert large_quote.output_per_mtok == 22.5  # 1.5x output multiplier
        assert large_quote.estimated_input_tokens > 200_000
        assert large_quote.payload_digest != small_quote.payload_digest
        assert large_quote.upper_bound_usd > small_quote.upper_bound_usd

        ledger = billing.create_task_ledger(
            "long-context",
            max_cost_usd=5.0,
            strict=True,
            workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert (
                client.chat([{"role": "user", "content": "hi"}], 1000, stream=False)
                == "long tier reply"
            )
        # Actual usage crossed the 200k threshold even though the pre-send
        # estimate was small: the call must have been requoted at actual tier.
        expected = (200_001 * 6.0 + 1000 * 22.5) / 1_000_000.0
        assert abs(expected - 1.222506) < 1e-9
        assert abs(client.stats["cost"] - expected) < 1e-9
        assert client.last_quote is not None
        assert client.last_quote.context_tier == "long_context"
        assert client.last_quote.input_per_mtok == 6.0
        assert client.last_quote.output_per_mtok == 22.5
        assert client.last_quote.payload_digest
        assert client.last_quote.payload_digest != large_quote.payload_digest

        receipt = ledger.export_receipt()
        assert abs(receipt["totals"]["metered_api_usd"] - expected) < 1e-9
        settled = [e for e in receipt["entries"] if e["status"] == "settled"]
        assert len(settled) == 1
        assert abs(settled[0]["actual_usd"] - expected) < 1e-9
        # The pre-send standard-tier bound was far below the actual long-tier
        # settlement, proving the actual reported usage requoted the attempt.
        assert settled[0]["reserved_usd"] < expected
        assert settled[0]["prompt_tokens"] == 200_001
        assert settled[0]["completion_tokens"] == 1000
        assert len(srv.requests) == 1


# ---------------------------------------------------------------- 4. missing provider usage


def test_missing_usage_strict_retains_liability_poisons_and_blocks_followup(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {
                "provider": "openai",
                "model": "gpt-mock",
                "text": "reply without usage",
                "missing_usage": True,
            },
            {
                "provider": "openai",
                "model": "gpt-mock",
                "text": "must never dispatch after poison",
            },
        )
        cfg = _hosted_cfg(
            srv.openai_base_url,
            model="gpt-mock",
            price_in=10.0,
            price_out=30.0,
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            "missing-usage-strict",
            max_cost_usd=0.02,
            strict=True,
            workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(BudgetExceeded) as exc:
                LLMClient(cfg).chat(
                    [{"role": "user", "content": "hi"}], 400, stream=False
                )
        assert "usage" in str(exc.value).lower() or "unknown" in str(exc.value).lower()
        assert len(srv.requests) == 1

        snap = ledger.snapshot()
        assert snap["poisoned"] is True
        assert snap["ok"] is False
        assert snap["spent_usd"] == 0.0
        # Unknown spend MUST NOT be displayed as settled $0.00: the entire
        # worst-case upper bound stays retained as ambiguous liability.
        assert snap["ambiguous_liability_usd"] >= 0.0119
        assert snap["committed_usd"] >= 0.0119
        assert snap["active_reservations"] == 0

        receipt = ledger.export_receipt()
        entries = receipt["entries"]
        assert len(entries) == 1
        entry = entries[0]
        assert entry["status"] == "ambiguous_retained"
        assert entry["usage_reported"] is False
        assert entry["actual_usd"] is None
        assert entry["retained_liability_usd"] >= 0.0119
        assert entry["reason"] == "missing_usage_strict"
        assert not any(
            e["status"] == "settled" and e["actual_usd"] == 0.0 for e in entries
        )

        # Poisoned strict ledger refuses the follow-up before any wire dispatch.
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(BudgetExceeded) as exc2:
                LLMClient(cfg).chat(
                    [{"role": "user", "content": "hi"}], 400, stream=False
                )
        assert "poison" in str(exc2.value).lower()
        assert len(srv.requests) == 1


def test_missing_usage_advisory_is_estimated_not_reported_as_known_zero(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {
                "provider": "openai",
                "model": "gpt-mock",
                "text": "advisory reply without usage",
                "missing_usage": True,
            }
        )
        cfg = _hosted_cfg(
            srv.openai_base_url,
            model="gpt-mock",
            price_in=10.0,
            price_out=30.0,
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            "missing-usage-advisory",
            max_cost_usd=1.0,
            strict=False,
            workspace_root=tmp_path,
        )
        records: list[dict] = []
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            client.on_call = records.append
            assert (
                client.chat([{"role": "user", "content": "hi"}], 200, stream=False)
                == "advisory reply without usage"
            )
        assert len(records) == 1
        record = records[0]
        assert record["usage_reported"] is False
        assert record["estimated"] is True
        assert record["cost"] > 0.0
        assert client.stats["cost"] > 0.0

        receipt = ledger.export_receipt()
        assert receipt["totals"]["metered_api_usd"] == 0.0
        assert receipt["totals"]["estimated_unreported_usd"] > 0.0
        settled = [e for e in receipt["entries"] if e["status"] == "settled"]
        assert len(settled) == 1
        assert settled[0]["actual_usd"] is None
        assert settled[0]["usage_reported"] is False
        assert settled[0]["estimated_usd"] > 0.0


# ---------------------------------------------------------------- 5. HTTP 429 retry cycle


def test_http_429_releases_unbilled_requotes_retry_without_duplicate_charge(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {
                "provider": "openai",
                "model": "gpt-mock",
                "status": 429,
                "retry_after": 0,
            },
            {
                "provider": "openai",
                "model": "gpt-mock",
                "text": "retry succeeded",
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
            },
        )
        cfg = _hosted_cfg(
            srv.openai_base_url,
            model="gpt-mock",
            price_in=10.0,
            price_out=30.0,
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            "http-429",
            max_cost_usd=0.1,
            strict=True,
            workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert (
                client.chat([{"role": "user", "content": "hi"}], 200, stream=False)
                == "retry succeeded"
            )

        assert len(srv.requests) == 2
        expected = (1000 * 10.0 + 100 * 30.0) / 1_000_000.0
        assert abs(client.stats["cost"] - expected) < 1e-9
        snap = ledger.snapshot()
        assert abs(snap["spent_usd"] - expected) < 1e-9
        assert snap["reserved_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] == 0.0

        receipt = ledger.export_receipt()
        assert receipt["totals"]["released_unbilled_attempts"] == 1
        assert receipt["totals"]["settled_attempts"] == 1
        entries = receipt["entries"]
        assert len(entries) == 2
        released = [e for e in entries if e["status"] == "released_unbilled"]
        settled = [e for e in entries if e["status"] == "settled"]
        assert len(released) == 1
        assert len(settled) == 1
        assert released[0]["status_code"] == 429
        assert released[0]["reserved_usd"] > 0.0
        assert released[0]["actual_usd"] == 0.0
        assert released[0]["retained_liability_usd"] == 0.0
        assert abs(settled[0]["actual_usd"] - expected) < 1e-9
        # Each retry is a fresh immutable attempt/quote/reservation.
        assert released[0]["attempt_id"] != settled[0]["attempt_id"]
        assert released[0]["request_id"] != settled[0]["request_id"]
        assert released[0]["reservation_id"] != settled[0]["reservation_id"]
        assert abs(receipt["totals"]["metered_api_usd"] - expected) < 1e-9


# ---------------------------------------------------------------- 6. post-accept disconnect


def test_post_accept_tcp_disconnect_retains_liability_until_reconcile(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"provider": "openai", "model": "gpt-mock", "tcp_drop": True},
            {
                "provider": "openai",
                "model": "gpt-mock",
                "text": "recovered after reconcile",
                "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
            },
        )
        cfg = _hosted_cfg(
            srv.openai_base_url,
            model="gpt-mock",
            price_in=10.0,
            price_out=30.0,
            tmp_path=tmp_path,
        )
        ledger_path = tmp_path / ".pedacito" / "billing" / "ambiguous.json"
        ledger = billing.BillingLedger(
            ledger_path,
            root_task_id="ambiguous-task",
            max_cost_usd=0.02,
            strict=True,
        )
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(LLMError):
                LLMClient(cfg).chat(
                    [{"role": "user", "content": "hi"}], 400, stream=False
                )
        assert len(srv.requests) == 1

        # Liability must be durable across ledger reopen.
        reopened = billing.BillingLedger(
            ledger_path,
            root_task_id="ambiguous-task",
            max_cost_usd=0.02,
            strict=True,
        )
        snap = reopened.snapshot()
        assert snap["spent_usd"] == 0.0
        assert snap["reserved_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] >= 0.012
        retained = snap["ambiguous_liability_usd"]
        assert snap["committed_usd"] >= retained

        # Follow-up call (~$0.012 bound) would exceed the $0.02 cap while the
        # retained upper bound is still outstanding: refuse before wire.
        with billing.use_ledger(reopened, cfg):
            with pytest.raises(BudgetExceeded):
                LLMClient(cfg).chat(
                    [{"role": "user", "content": "hi"}], 400, stream=False
                )
        assert len(srv.requests) == 1

        receipt = reopened.export_receipt()
        ambiguous = [
            e for e in receipt["entries"] if e["status"] == "ambiguous_retained"
        ]
        assert len(ambiguous) == 1
        assert ambiguous[0]["retained_liability_usd"] == retained
        assert ambiguous[0]["actual_usd"] is None
        res_id = ambiguous[0]["reservation_id"]

        assert reopened.reconcile_ambiguous(
            res_id, 0.002, note="provider invoice reconciliation"
        )
        snap2 = reopened.snapshot()
        assert snap2["ambiguous_liability_usd"] == 0.0
        assert abs(snap2["spent_usd"] - 0.002) < 1e-9

        # After reconciliation the next call fits under the cap and dispatches.
        with billing.use_ledger(reopened, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert (
                client.chat([{"role": "user", "content": "hi"}], 400, stream=False)
                == "recovered after reconcile"
            )
        assert len(srv.requests) == 2
        final_snap = reopened.snapshot()
        expected_second = (1000 * 10.0 + 100 * 30.0) / 1_000_000.0
        assert abs(final_snap["spent_usd"] - (0.002 + expected_second)) < 1e-9
        assert final_snap["committed_usd"] <= 0.02 + 1e-12
        assert final_snap["ambiguous_liability_usd"] == 0.0


# ---------------------------------------------------------------- 7. multi-process race


def test_multiprocess_workers_racing_last_cent_dispatch_exactly_one_call(tmp_path):
    ledger_path = tmp_path / ".pedacito" / "billing" / "race.json"
    cap = 0.0035
    billing.BillingLedger(
        ledger_path, root_task_id="race-task", max_cost_usd=cap, strict=True
    )
    go_file = tmp_path / "go"
    worker_code = """
import sys
import time
from pathlib import Path
from pedacito import billing
from pedacito.config import Config
from pedacito.llm import BudgetExceeded, LLMClient

url, lpath, child_id, go_path = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
cfg = Config()
cfg.base_url = url
cfg.provider = "openai"
cfg.model = "gpt-mock"
cfg.tier = "hosted"
cfg.active_tier = "hosted"
cfg.active_profile = "race"
cfg.api_key = "sk-mock-race-0000"
cfg.price_input_per_mtok = 10.0
cfg.price_output_per_mtok = 30.0
cfg.sources["price_input_per_mtok"] = "profile 'race' (explicit)"
cfg.sources["price_output_per_mtok"] = "profile 'race' (explicit)"
cfg.log_sessions = False
cfg.log_events = False
cfg.circuit_breaker = False
cfg._child_task_id = child_id

while not Path(go_path).exists():
    time.sleep(0.005)
ledger = billing.BillingLedger(lpath, root_task_id="race-task", max_cost_usd=0.0035, strict=True)
with billing.use_ledger(ledger, cfg):
    try:
        out = LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 100, stream=False)
        print("OK:" + str(out))
    except BudgetExceeded:
        print("REFUSED")
"""
    with LoopbackMultiProviderServer(
        default_scenario={
            "provider": "openai",
            "model": "gpt-mock",
            "text": "race ok",
            "delay": 0.4,
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }
    ) as srv:
        procs = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    worker_code,
                    srv.openai_base_url,
                    str(ledger_path),
                    f"worker-{index}",
                    str(go_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True, encoding="utf-8",
                env=_worker_env(),
                cwd=str(REPO_ROOT),
            )
            for index in range(4)
        ]
        try:
            time.sleep(0.15)
            go_file.write_text("go", encoding="utf-8")
            outputs = []
            for proc in procs:
                out, err = proc.communicate(timeout=20)
                assert proc.returncode == 0, err
                outputs.append(out.strip())
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

        assert sorted(outputs) == ["OK:race ok", "REFUSED", "REFUSED", "REFUSED"]
        assert len(srv.requests) == 1
        ledger = billing.BillingLedger(
            ledger_path, root_task_id="race-task", max_cost_usd=cap, strict=True
        )
        snap = ledger.snapshot()
        expected = (100 * 10.0 + 50 * 30.0) / 1_000_000.0
        assert abs(snap["spent_usd"] - expected) < 1e-9
        assert snap["reserved_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] == 0.0
        assert snap["committed_usd"] <= cap + 1e-12
        receipt = ledger.export_receipt()
        assert receipt["totals"]["settled_attempts"] == 1
        assert receipt["totals"]["refused_attempts"] == 3
        settled = [e for e in receipt["entries"] if e["status"] == "settled"]
        assert len(settled) == 1
        assert len(settled) == len(srv.requests)


# ---------------------------------------------------------------- 8. SIGKILL mid-reservation


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL test requires POSIX")
def test_sigkill_mid_reservation_blocks_fresh_process_until_reconciled(tmp_path):
    ledger_path = tmp_path / ".pedacito" / "billing" / "sigkill.json"
    cap = 0.02
    billing.BillingLedger(
        ledger_path, root_task_id="sigkill-task", max_cost_usd=cap, strict=True
    )
    worker_code = """
import sys
from pedacito import billing
from pedacito.config import Config
from pedacito.llm import BudgetExceeded, LLMClient

url, lpath = sys.argv[1], sys.argv[2]
cfg = Config()
cfg.base_url = url
cfg.provider = "openai"
cfg.model = "gpt-mock"
cfg.tier = "hosted"
cfg.active_tier = "hosted"
cfg.active_profile = "sigkill"
cfg.api_key = "sk-mock-kill-0000"
cfg.price_input_per_mtok = 10.0
cfg.price_output_per_mtok = 30.0
cfg.sources["price_input_per_mtok"] = "profile 'sigkill' (explicit)"
cfg.sources["price_output_per_mtok"] = "profile 'sigkill' (explicit)"
cfg.log_sessions = False
cfg.log_events = False
cfg.circuit_breaker = False

ledger = billing.BillingLedger(lpath, root_task_id="sigkill-task", max_cost_usd=0.02, strict=True)
with billing.use_ledger(ledger, cfg):
    try:
        out = LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 600, stream=False)
        print("OK:" + str(out))
    except BudgetExceeded:
        print("REFUSED")
"""
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {
                "provider": "openai",
                "model": "gpt-mock",
                "text": "slow original",
                "delay": 8.0,
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
            {
                "provider": "openai",
                "model": "gpt-mock",
                "text": "after reconcile ok",
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                worker_code,
                srv.openai_base_url,
                str(ledger_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
            env=_worker_env(),
            cwd=str(REPO_ROOT),
        )
        try:
            deadline = time.monotonic() + 10.0
            while not srv.requests and time.monotonic() < deadline:
                time.sleep(0.05)
            assert len(srv.requests) == 1
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        reopened = billing.BillingLedger(
            ledger_path,
            root_task_id="sigkill-task",
            max_cost_usd=cap,
            strict=True,
        )
        snap = reopened.snapshot()
        assert snap["reserved_usd"] >= 0.018
        assert snap["active_reservations"] == 1
        assert snap["spent_usd"] == 0.0
        raw_state = json.loads(ledger_path.read_text(encoding="utf-8"))
        active = list(raw_state["active_reservations"].values())
        assert len(active) == 1
        assert active[0]["upper_bound_usd"] >= 0.018

        # A FRESH process against the same ledger/cap must be refused offline.
        fresh_proc = subprocess.run(
            [
                sys.executable,
                "-c",
                worker_code,
                srv.openai_base_url,
                str(ledger_path),
            ],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=20,
            env=_worker_env(),
            cwd=str(REPO_ROOT),
        )
        assert fresh_proc.returncode == 0, fresh_proc.stderr
        assert fresh_proc.stdout.strip() == "REFUSED"
        assert len(srv.requests) == 1

        receipt = reopened.export_receipt()
        assert len(receipt["active_reservations"]) == 1
        res_id = receipt["active_reservations"][0]["reservation_id"]
        assert reopened.reconcile_ambiguous(
            res_id, 0.001, note="resolved crash reservation"
        )
        snap2 = reopened.snapshot()
        assert snap2["reserved_usd"] == 0.0
        assert abs(snap2["spent_usd"] - 0.001) < 1e-9

        # After reconciliation a fresh process fits under the cap and succeeds.
        ok_proc = subprocess.run(
            [
                sys.executable,
                "-c",
                worker_code,
                srv.openai_base_url,
                str(ledger_path),
            ],
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=20,
            env=_worker_env(),
            cwd=str(REPO_ROOT),
        )
        assert ok_proc.returncode == 0, ok_proc.stderr
        assert ok_proc.stdout.strip() == "OK:after reconcile ok"
        assert len(srv.requests) == 2
        final_snap = reopened.snapshot()
        expected_second = (100 * 10.0 + 50 * 30.0) / 1_000_000.0
        assert abs(final_snap["spent_usd"] - (0.001 + expected_second)) < 1e-9
        assert final_snap["committed_usd"] <= cap + 1e-12
        assert final_snap["active_reservations"] == 0


# ---------------------------------------------------------------- 9. truncated SSE / malformed JSON


@pytest.mark.parametrize("provider,url_attr,model", PROVIDERS)
def test_truncated_sse_never_silently_returns_partial_and_retains_liability(
    tmp_path, provider, url_attr, model
):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {
                "provider": provider,
                "text": "partial streamed answer that must not silently succeed",
                "sse_cut": True,
                "chunks": 4,
                "cut_after": 2,
            }
        )
        cfg = _hosted_cfg(
            getattr(srv, url_attr),
            provider=provider,
            model=model,
            price_in=10.0,
            price_out=30.0,
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            f"sse-cut-{provider}",
            max_cost_usd=1.0,
            strict=True,
            workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            with pytest.raises(LLMError) as exc:
                client.chat([{"role": "user", "content": "hi"}], 200, stream=True)
        assert not isinstance(exc.value, json.JSONDecodeError)
        message = str(exc.value).lower()
        assert "premature" in message or "truncated" in message
        assert client.stream_truncated is True
        assert len(srv.requests) == 1
        snap = ledger.snapshot()
        assert snap["spent_usd"] == 0.0
        assert snap["reserved_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] > 0.0
        receipt = ledger.export_receipt()
        assert any(e["status"] == "ambiguous_retained" for e in receipt["entries"])


@pytest.mark.parametrize("fault", ["malformed_json", "truncated_json"])
@pytest.mark.parametrize("provider,url_attr,model", PROVIDERS)
def test_malformed_non_stream_json_200_raises_clean_llm_error_not_zero_cost(
    tmp_path, fault, provider, url_attr, model
):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue({"provider": provider, fault: True})
        cfg = _hosted_cfg(
            getattr(srv, url_attr),
            provider=provider,
            model=model,
            price_in=10.0,
            price_out=30.0,
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            f"bad-json-{fault}-{provider}",
            max_cost_usd=1.0,
            strict=True,
            workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            with pytest.raises(LLMError) as exc:
                client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
        assert not isinstance(exc.value, json.JSONDecodeError)
        assert "json" in str(exc.value).lower()
        assert len(srv.requests) == 1
        snap = ledger.snapshot()
        assert snap["spent_usd"] == 0.0
        assert snap["reserved_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] > 0.0
        receipt = ledger.export_receipt()
        assert any(e["status"] == "ambiguous_retained" for e in receipt["entries"])


# ---------------------------------------------------------------- 10. independent fixture reconciliation


def _independent_bill(provider: str, wire_usage: dict, rates: dict) -> float:
    """Compute ground-truth USD solely from the wire provider + scripted usage."""
    prompt = int(wire_usage.get("prompt_tokens", 0))
    completion = int(wire_usage.get("completion_tokens", 0))
    reasoning = int(wire_usage.get("reasoning_tokens", 0))
    cached = int(wire_usage.get("cached_tokens", 0))
    written = int(wire_usage.get("cache_write_tokens", 0))
    if provider == "gemini":
        # Gemini reports thoughts separately from candidate tokens; the
        # provider normalises completion = candidates + thoughts.
        completion += reasoning
    fresh = max(0, prompt - cached - written)
    p_in = float(rates["in"])
    p_out = float(rates["out"])
    p_cached = rates["cached"] if rates.get("cached") is not None else p_in
    p_write = rates["write"] if rates.get("write") is not None else p_in
    return round(
        (fresh * p_in + cached * p_cached + written * p_write + completion * p_out)
        / 1_000_000.0,
        9,
    )


def test_wire_payloads_reconcile_to_independent_fixture_bill_and_receipt(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        root_turn_1 = {
            "provider": "openai",
            "model": "gpt-root-mock",
            "text": "root turn 1",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "cached_tokens": 0},
        }
        root_turn_2 = {
            "provider": "openai",
            "model": "gpt-root-mock",
            "text": "root turn 2",
            "usage": {
                "prompt_tokens": 1500,
                "completion_tokens": 100,
                "cached_tokens": 1000,
            },
        }
        child_anthropic = {
            "provider": "anthropic",
            "model": "claude-child-mock",
            "text": "anthropic child",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "cached_tokens": 400,
                "cache_write_tokens": 50,
            },
        }
        child_gemini = {
            "provider": "gemini",
            "model": "gemini-2.5-flash-mock",
            "text": "gemini child",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "cached_tokens": 400,
                "reasoning_tokens": 100,
            },
        }
        srv.enqueue(root_turn_1, root_turn_2, child_anthropic, child_gemini)

        rate_table = {
            "gpt-root-mock": {"in": 10.0, "out": 30.0, "cached": 0.0, "write": None},
            "claude-child-mock": {"in": 3.0, "out": 15.0, "cached": 0.3, "write": 3.75},
            "gemini-2.5-flash-mock": {
                "in": 0.3,
                "out": 2.5,
                "cached": 0.075,
                "write": None,
            },
        }
        scripted = [root_turn_1, root_turn_2, child_anthropic, child_gemini]
        expected_total = round(
            sum(
                _independent_bill(str(sc["provider"]), sc["usage"], rate_table[sc["model"]])
                for sc in scripted
            ),
            9,
        )
        expected_by_child = {
            "root": round(
                _independent_bill("openai", root_turn_1["usage"], rate_table["gpt-root-mock"])
                + _independent_bill(
                    "openai", root_turn_2["usage"], rate_table["gpt-root-mock"]
                ),
                9,
            ),
            "child-anthropic": _independent_bill(
                "anthropic", child_anthropic["usage"], rate_table["claude-child-mock"]
            ),
            "child-gemini": _independent_bill(
                "gemini", child_gemini["usage"], rate_table["gemini-2.5-flash-mock"]
            ),
        }
        assert abs(expected_total - 0.0299175) < 1e-9
        assert abs(expected_by_child["root"] - 0.024) < 1e-9
        assert abs(expected_by_child["child-anthropic"] - 0.0049575) < 1e-9
        assert abs(expected_by_child["child-gemini"] - 0.00096) < 1e-9

        cap = round(expected_total + 0.0005, 9)
        ledger = billing.create_task_ledger(
            "reconcile-fixture",
            max_cost_usd=cap,
            strict=True,
            workspace_root=tmp_path,
        )

        root_cfg = _hosted_cfg(
            srv.openai_base_url,
            provider="openai",
            model="gpt-root-mock",
            price_in=10.0,
            price_out=30.0,
            price_cached=0.0,
            profile="root",
            tmp_path=tmp_path,
            _child_task_id="root",
        )
        ant_cfg = _hosted_cfg(
            srv.anthropic_base_url,
            provider="anthropic",
            model="claude-child-mock",
            price_in=3.0,
            price_out=15.0,
            price_cached=0.3,
            price_write=3.75,
            profile="child_anthropic",
            tmp_path=tmp_path,
            _child_task_id="child-anthropic",
        )
        gem_cfg = _hosted_cfg(
            srv.gemini_base_url,
            provider="gemini",
            model="gemini-2.5-flash-mock",
            price_in=0.3,
            price_out=2.5,
            price_cached=0.075,
            profile="child_gemini",
            tmp_path=tmp_path,
            _child_task_id="child-gemini",
        )
        unknown_cfg = _hosted_cfg(
            srv.openai_base_url,
            provider="openai",
            model="mystery-unpriced-child-9208c",
            profile="unknown_child",
            tmp_path=tmp_path,
            _child_task_id="child-unknown",
        )

        with billing.use_ledger(ledger, root_cfg):
            root_client = LLMClient(root_cfg)
            root_client.echo_stream = False
            assert (
                root_client.chat([{"role": "user", "content": "turn one"}], 250, stream=False)
                == "root turn 1"
            )
            assert (
                root_client.chat([{"role": "user", "content": "turn two"}], 250, stream=True)
                == "root turn 2"
            )
        with billing.use_ledger(ledger, ant_cfg):
            ant_client = LLMClient(ant_cfg)
            ant_client.echo_stream = False
            assert (
                ant_client.chat([{"role": "user", "content": "child"}], 250, stream=False)
                == "anthropic child"
            )
        with billing.use_ledger(ledger, gem_cfg):
            gem_client = LLMClient(gem_cfg)
            gem_client.echo_stream = False
            assert (
                gem_client.chat([{"role": "user", "content": "child"}], 250, stream=False)
                == "gemini child"
            )

        # Unknown child pricing fails closed before wire (not shown as free).
        with billing.use_ledger(ledger, unknown_cfg):
            with pytest.raises(BudgetExceeded):
                LLMClient(unknown_cfg).chat(
                    [{"role": "user", "content": "mystery"}], 250, stream=False
                )
        assert len(srv.requests) == 4

        # A final call that would exceed the strict ceiling is refused before wire.
        over_cap_cfg = _hosted_cfg(
            srv.openai_base_url,
            provider="openai",
            model="gpt-root-mock",
            price_in=10.0,
            price_out=30.0,
            price_cached=0.0,
            profile="over_cap",
            tmp_path=tmp_path,
            _child_task_id="child-overcap",
        )
        with billing.use_ledger(ledger, over_cap_cfg):
            with pytest.raises(BudgetExceeded):
                LLMClient(over_cap_cfg).chat(
                    [{"role": "user", "content": "too much"}], 250, stream=False
                )
        assert len(srv.requests) == 4

        # Reconcile the actual wire payloads against the independent fixture bill.
        observed = [(r["provider"], r["model"]) for r in srv.requests]
        assert observed == [(sc["provider"], sc["model"]) for sc in scripted]
        observed_bill = round(
            sum(
                _independent_bill(record["provider"], scenario["usage"], rate_table[scenario["model"]])
                for record, scenario in zip(srv.requests, scripted)
            ),
            9,
        )
        assert abs(observed_bill - expected_total) < 1e-9

        receipt_path = tmp_path / "reconciliation_receipt.json"
        receipt = billing.export_receipt(ledger, output_path=receipt_path)
        assert receipt_path.is_file()
        loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert loaded["root_task_id"] == receipt["root_task_id"] == "reconcile-fixture"
        assert loaded["budget_mode"] == "strict"
        assert loaded["totals"]["metered_api_usd"] == expected_total
        assert abs(loaded["totals"]["metered_api_usd"] - observed_bill) < 1e-9
        assert loaded["totals"]["reserved_usd"] == 0.0
        assert loaded["totals"]["ambiguous_liability_usd"] == 0.0

        # Zero duplicate child charges: unique entries/reservations, exact per-child totals.
        entries = loaded["entries"]
        assert len({e["entry_id"] for e in entries}) == len(entries)
        settled = [e for e in entries if e["status"] == "settled"]
        assert len(settled) == 4
        assert len({e["reservation_id"] for e in settled}) == 4
        assert len({e["attempt_id"] for e in settled}) == 4
        assert [(e["child_id"], e["model"]) for e in settled] == [
            ("root", "gpt-root-mock"),
            ("root", "gpt-root-mock"),
            ("child-anthropic", "claude-child-mock"),
            ("child-gemini", "gemini-2.5-flash-mock"),
        ]
        for child, expected_usd in expected_by_child.items():
            assert loaded["by_child"][child]["metered_api_usd"] == expected_usd
            child_settled = [e for e in settled if e["child_id"] == child]
            assert round(
                sum(float(e["actual_usd"]) for e in child_settled), 9
            ) == expected_usd
        assert round(
            sum(v["metered_api_usd"] for v in loaded["by_child"].values()), 9
        ) == loaded["totals"]["metered_api_usd"]
        assert loaded["by_child"]["child-unknown"]["metered_api_usd"] == 0.0
        assert loaded["by_child"]["child-overcap"]["metered_api_usd"] == 0.0

        # Zero dispatches above the strict ceiling: settled == wire calls, each
        # reservation bound fit, and cumulative committed never exceeded cap.
        assert len(settled) == len(srv.requests)
        cumulative = 0.0
        for entry in settled:
            assert entry["reserved_usd"] <= cap + 1e-12
            assert cumulative + entry["reserved_usd"] <= cap + 1e-12
            cumulative += float(entry["actual_usd"])
            assert cumulative <= cap + 1e-12
        final_snap = ledger.snapshot()
        assert final_snap["spent_usd"] == expected_total
        assert final_snap["committed_usd"] <= cap + 1e-12
        assert final_snap["ok"] is True

        # Zero unknown spend shown as free: unknown-pricing refusal is recorded
        # as refused (never settled at $0), and every settled entry is known.
        unknown_entries = [e for e in entries if e["child_id"] == "child-unknown"]
        assert len(unknown_entries) == 1
        assert unknown_entries[0]["status"] == "refused"
        assert unknown_entries[0]["reason"] == "unknown_pricing"
        assert unknown_entries[0]["price_status"] == billing.PRICE_STATUS_UNKNOWN
        overcap_entries = [e for e in entries if e["child_id"] == "child-overcap"]
        assert len(overcap_entries) == 1
        assert overcap_entries[0]["status"] == "refused"
        assert overcap_entries[0]["reason"] == "cap_exceeded"
        for entry in settled:
            assert entry["price_status"] == billing.PRICE_STATUS_KNOWN
            assert entry["usage_reported"] is True
            assert entry["actual_usd"] is not None
        assert not any(
            e["status"] == "settled"
            and (e["price_status"] == billing.PRICE_STATUS_UNKNOWN or e["actual_usd"] is None)
            for e in entries
        )
        assert loaded["totals"]["estimated_unreported_usd"] == 0.0
