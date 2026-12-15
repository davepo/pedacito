"""WP-9208-A real-boundary contract tests for strict cost accounting,
immutable quotes, durable cross-process liability ledger, receipts, and
Round 7 transport reliability fixes.

Uses ``tests/helpers/v092_harnesses.py`` (``LoopbackMultiProviderServer``)
against real loopback HTTP sockets and real OS subprocesses.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing  # noqa: E402
from pedacito.config import Config, is_hosted  # noqa: E402
from pedacito.llm import BudgetExceeded, LLMClient, LLMError  # noqa: E402
from pedacito.llm.routing import _is_local_server, is_external_provider  # noqa: E402
from pedacito.session_ctx import RunBudget, set_run_budget  # noqa: E402
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402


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
    cfg.api_key = "sk-mock-wp9208a-000000000000"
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
    for k, v in extra.items():
        setattr(cfg, k, v)
    return cfg


# ------------------------------------------------------------------ 1. Multi-provider exact math & rendered quote


@pytest.mark.parametrize("stream", [False, True])
def test_multi_provider_exact_accounting_and_immutable_quotes(tmp_path, stream):
    with LoopbackMultiProviderServer() as srv:
        # OpenAI-compat: 1000 prompt, 200 completion, 400 cached, 100 reasoning
        # fresh=600*10 + cached=400*1 + out=200*30 = $0.0124 (reasoning not double-counted)
        srv.enqueue({
            "provider": "openai",
            "text": "openai ok",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "cached_tokens": 400,
                "reasoning_tokens": 100,
            },
        })
        # Anthropic: 1000 prompt (550 fresh + 400 cached + 50 write), 200 out
        # 550*3 + 400*0.3 + 50*3.75 + 200*15 = $0.0049575
        srv.enqueue({
            "provider": "anthropic",
            "text": "anthropic ok",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "cached_tokens": 400,
                "cache_write_tokens": 50,
            },
        })
        # Gemini: 1000 prompt (600 fresh + 400 cached), 200 cand + 100 thoughts = 300 out
        # 600*0.3 + 400*0.075 + 300*2.5 = $0.00096
        srv.enqueue({
            "provider": "gemini",
            "text": "gemini ok",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "cached_tokens": 400,
                "reasoning_tokens": 100,
            },
        })

        ledger = billing.create_task_ledger(
            f"multi-{stream}",
            max_cost_usd=1.0,
            strict=True,
            workspace_root=tmp_path,
        )

        # OpenAI
        cfg_oai = _hosted_cfg(
            srv.openai_base_url, provider="openai", model="gpt-mock",
            price_in=10.0, price_out=30.0, price_cached=1.0, tmp_path=tmp_path,
        )
        with billing.use_ledger(ledger, cfg_oai):
            c_oai = LLMClient(cfg_oai)
            c_oai.echo_stream = False
            out = c_oai.chat([{"role": "user", "content": "hi"}], 250, stream=stream)
            assert out == "openai ok"
            assert abs(c_oai.stats["cost"] - 0.0124) < 1e-9
            assert c_oai.last_quote is not None
            assert c_oai.last_quote.billing_mode == billing.BILLING_METERED_API
            assert c_oai.last_quote.currency == "USD"
            assert c_oai.last_quote.price_status == billing.PRICE_STATUS_KNOWN

        # Anthropic
        cfg_ant = _hosted_cfg(
            srv.anthropic_base_url, provider="anthropic", model="claude-mock",
            price_in=3.0, price_out=15.0, price_cached=0.3, price_write=3.75,
            tmp_path=tmp_path,
        )
        with billing.use_ledger(ledger, cfg_ant):
            c_ant = LLMClient(cfg_ant)
            c_ant.echo_stream = False
            out = c_ant.chat([{"role": "user", "content": "hi"}], 250, stream=stream)
            assert out == "anthropic ok"
            assert abs(c_ant.stats["cost"] - 0.0049575) < 1e-9

        # Gemini
        cfg_gem = _hosted_cfg(
            srv.gemini_base_url, provider="gemini", model="gemini-2.5-flash-mock",
            price_in=0.3, price_out=2.5, price_cached=0.075, tmp_path=tmp_path,
        )
        with billing.use_ledger(ledger, cfg_gem):
            c_gem = LLMClient(cfg_gem)
            c_gem.echo_stream = False
            out = c_gem.chat([{"role": "user", "content": "hi"}], 250, stream=stream)
            assert out == "gemini ok"
            assert abs(c_gem.stats["cost"] - 0.00096) < 1e-9

        snap = ledger.snapshot()
        expected_total = 0.0124 + 0.0049575 + 0.00096
        assert abs(snap["spent_usd"] - expected_total) < 1e-8
        assert snap["reserved_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] == 0.0


def test_quote_includes_rendered_tools_schemas_and_images(tmp_path):
    cfg = _hosted_cfg(
        "http://127.0.0.1:1/v1",
        model="gpt-mock",
        price_in=10.0,
        price_out=30.0,
        tmp_path=tmp_path,
    )
    payload_plain = {
        "model": "gpt-mock",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 100,
    }
    payload_rich = {
        "model": "gpt-mock",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                ],
            }
        ],
        "tools": [
            {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}},
            {"type": "web_search"},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "s", "schema": {"type": "object", "properties": {"a": {"type": "string"}}}},
        },
        "max_tokens": 100,
    }
    q_plain = billing.quote_attempt(cfg, payload=payload_plain, max_tokens=100)
    q_rich = billing.quote_attempt(cfg, payload=payload_rich, max_tokens=100)
    assert q_rich.image_tokens >= 1600
    assert q_rich.tool_tokens > 0
    assert q_rich.schema_tokens > 0
    assert q_rich.provider_tool_usd > 0.0
    assert q_rich.estimated_input_tokens > q_plain.estimated_input_tokens
    assert q_rich.upper_bound_usd > q_plain.upper_bound_usd
    assert q_rich.payload_digest != q_plain.payload_digest


# ------------------------------------------------------------------ 2. Explicit 0.0 vs Unknown pricing


def test_explicit_zero_cached_price_bills_cached_tokens_free(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue({
            "text": "free cache ok",
            "usage": {
                "prompt_tokens": 2000,
                "completion_tokens": 100,
                "cached_tokens": 1000,
            },
        })
        cfg = _hosted_cfg(
            srv.openai_base_url,
            model="gpt-mock",
            price_in=10.0,
            price_out=30.0,
            price_cached=0.0,  # Explicit FREE cached reads!
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            "explicit-zero-cache", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )
        with billing.use_ledger(ledger, cfg):
            c = LLMClient(cfg)
            c.echo_stream = False
            assert c.chat([{"role": "user", "content": "hi"}], 200, stream=False) == "free cache ok"
            # 1000 fresh * $10 + 1000 cached * $0 + 100 out * $30 = $0.0130 (NOT $0.0230!)
            assert abs(c.stats["cost"] - 0.013) < 1e-9
            assert abs(ledger.snapshot()["spent_usd"] - 0.013) < 1e-9


def test_unknown_pricing_strict_refuses_before_send_on_both_ledger_and_run_budget(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue({"text": "should never send"})

        # A. Durable BillingLedger(strict=True)
        cfg1 = _hosted_cfg(
            srv.openai_base_url,
            model="mystery-unpriced-model-9208",
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            "unknown-strict", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )
        with billing.use_ledger(ledger, cfg1):
            c1 = LLMClient(cfg1)
            with pytest.raises(BudgetExceeded) as exc:
                c1.chat([{"role": "user", "content": "hi"}], 200, stream=False)
            assert "unknown" in str(exc.value).lower()
        assert len(srv.requests) == 0

        # B. Session RunBudget(max_cost_usd=1.0) alone
        cfg2 = _hosted_cfg(
            srv.openai_base_url,
            model="mystery-unpriced-model-9208",
            tmp_path=tmp_path,
        )
        rb = RunBudget(max_cost_usd=1.0)
        set_run_budget(rb, cfg2)
        c2 = LLMClient(cfg2)
        with pytest.raises(BudgetExceeded):
            c2.chat([{"role": "user", "content": "hi"}], 200, stream=False)
        assert len(srv.requests) == 0


# ------------------------------------------------------------------ 3. Helper / role price isolation


def test_helper_profile_does_not_inherit_parent_explicit_prices(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue({"text": "must not leak parent price"})
        # Simulate derived role profile copied from parent `remote_priced`
        cfg = _hosted_cfg(
            srv.anthropic_base_url,
            provider="anthropic",
            model="claude-mystery-unpriced",
            profile="remote_anthropic_unpriced",
            tmp_path=tmp_path,
        )
        # Parent profile's prices copied onto cfg, with parent's source stamp:
        cfg.price_input_per_mtok = 10.0
        cfg.price_output_per_mtok = 30.0
        cfg.sources["price_input_per_mtok"] = "profile 'remote_priced' (via config; explicit)"
        cfg.sources["price_output_per_mtok"] = "profile 'remote_priced' (via config; explicit)"

        rates = billing.resolve_rates(cfg)
        assert rates.price_status == billing.PRICE_STATUS_UNKNOWN
        assert rates.input_per_mtok is None
        assert rates.output_per_mtok is None

        ledger = billing.create_task_ledger(
            "helper-isolation", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(BudgetExceeded):
                LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 200, stream=False)
        assert len(srv.requests) == 0


def test_routed_different_wire_model_does_not_inherit_cfg_model_prices(tmp_path):
    cfg = _hosted_cfg(
        "http://127.0.0.1:1/v1",
        model="expensive-primary",
        price_in=10.0,
        price_out=30.0,
        tmp_path=tmp_path,
    )
    # Quoting for a different routed wire_model must not inherit expensive-primary's prices
    rates = billing.resolve_rates(cfg, wire_model="unpriced-helper-wire")
    assert rates.price_status == billing.PRICE_STATUS_UNKNOWN
    assert rates.input_per_mtok is None


def test_long_context_tier_crossing_requotes_multiplier(tmp_path):
    cfg = _hosted_cfg(
        "http://127.0.0.1:1/v1",
        model="claude-sonnet-4-mock",
        price_in=3.0,
        price_out=15.0,
        tmp_path=tmp_path,
    )
    std = billing.resolve_rates(cfg, prompt_tokens=100_000)
    assert std.context_tier == "standard"
    assert std.input_per_mtok == 3.0
    assert std.output_per_mtok == 15.0

    long_ctx = billing.resolve_rates(cfg, prompt_tokens=250_000)
    assert long_ctx.context_tier == "long_context"
    assert long_ctx.input_per_mtok == 6.0
    assert long_ctx.output_per_mtok == 22.5


# ------------------------------------------------------------------ 4. Release unbilled vs Retain ambiguous


def test_unbilled_401_and_429_release_at_zero_while_post_accept_tcp_drop_retains_upper_bound(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        # 1) 401 -> known unbilled -> released at $0
        srv.enqueue({"status": 401, "body": {"error": {"message": "bad key"}}})
        cfg = _hosted_cfg(
            srv.openai_base_url, model="gpt-mock", price_in=10.0, price_out=30.0, tmp_path=tmp_path
        )
        ledger = billing.create_task_ledger(
            "release-vs-retain", max_cost_usd=0.02, strict=True, workspace_root=tmp_path
        )
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(LLMError):
                LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 400, stream=False)
        snap = ledger.snapshot()
        assert snap["spent_usd"] == 0.0
        assert snap["reserved_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] == 0.0

        # 2) Post-accept TCP disconnect -> RETAIN upper-bound liability!
        srv.enqueue({"tcp_drop": True})
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(LLMError):
                LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 400, stream=False)
        snap2 = ledger.snapshot()
        assert snap2["spent_usd"] == 0.0
        assert snap2["ambiguous_liability_usd"] > 0.01  # 400 * $30 / 1M = $0.012 + input
        retained = snap2["ambiguous_liability_usd"]

        # 3) A second 400-token call (~$0.012) MUST be refused because retained + ~$0.012 > $0.02 cap!
        srv.enqueue({"text": "should not dispatch over cap"})
        before_calls = len(srv.requests)
        with billing.use_ledger(ledger, cfg):
            with pytest.raises(BudgetExceeded):
                LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 400, stream=False)
        assert len(srv.requests) == before_calls

        # 4) Explicit reconciliation settles the retained liability
        receipt = ledger.export_receipt()
        amb_entries = [e for e in receipt["entries"] if e["status"] == "ambiguous_retained"]
        assert len(amb_entries) == 1
        assert ledger.reconcile_ambiguous(amb_entries[0]["reservation_id"], 0.002, note="provider bill")
        snap3 = ledger.snapshot()
        assert snap3["ambiguous_liability_usd"] == 0.0
        assert abs(snap3["spent_usd"] - 0.002) < 1e-9
        assert retained > 0.002


# ------------------------------------------------------------------ 5. Multi-process atomic reservation & SIGKILL persistence


def test_multiprocess_atomic_reservation_never_exceeds_shared_cap(tmp_path):
    ledger_path = tmp_path / ".pedacito" / "billing" / "shared_cap.json"
    # Cap = $0.020; each call reserves ~$0.015 (500 out * $30/Mtok = $0.015).
    # Two concurrent OS processes must allow AT MOST ONE dispatch!
    billing.BillingLedger(ledger_path, root_task_id="mp-cap", max_cost_usd=0.020, strict=True)

    with LoopbackMultiProviderServer(default_scenario={
        "text": "worker ok",
        "delay": 0.4,
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }) as srv:
        worker_code = """
import sys
from pathlib import Path
from pedacito import billing
from pedacito.config import Config
from pedacito.llm import LLMClient, BudgetExceeded

url, lpath, child_id = sys.argv[1], sys.argv[2], sys.argv[3]
cfg = Config()
cfg.base_url = url
cfg.provider = "openai"
cfg.model = "gpt-mock"
cfg.tier = "hosted"
cfg.active_tier = "hosted"
cfg.active_profile = "mock"
cfg.api_key = "sk-mock-mp-0000"
cfg.price_input_per_mtok = 10.0
cfg.price_output_per_mtok = 30.0
cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
cfg.log_sessions = False
cfg.log_events = False
cfg.circuit_breaker = False
cfg._child_task_id = child_id

ledger = billing.BillingLedger(lpath, root_task_id="mp-cap", max_cost_usd=0.020, strict=True)
with billing.use_ledger(ledger, cfg):
    try:
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 500, stream=False)
        print("OK")
    except BudgetExceeded:
        print("REFUSED")
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        p1 = subprocess.Popen(
            [sys.executable, "-c", worker_code, srv.openai_base_url, str(ledger_path), "w1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", env=env,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-c", worker_code, srv.openai_base_url, str(ledger_path), "w2"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", env=env,
        )
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        assert p1.returncode == 0, err1
        assert p2.returncode == 0, err2
        results = sorted([out1.strip(), out2.strip()])
        assert results == ["OK", "REFUSED"], (results, err1, err2)
        assert len(srv.requests) == 1


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL test requires POSIX")
def test_sigkill_mid_reservation_persists_liability_across_restart(tmp_path):
    ledger_path = tmp_path / ".pedacito" / "billing" / "sigkill_cap.json"
    billing.BillingLedger(ledger_path, root_task_id="sigkill-task", max_cost_usd=0.025, strict=True)

    with LoopbackMultiProviderServer(default_scenario={"text": "slow", "delay": 5.0}) as srv:
        child_code = """
import sys
from pedacito import billing
from pedacito.config import Config
from pedacito.llm import LLMClient

url, lpath = sys.argv[1], sys.argv[2]
cfg = Config()
cfg.base_url = url
cfg.provider = "openai"
cfg.model = "gpt-mock"
cfg.tier = "hosted"
cfg.active_tier = "hosted"
cfg.active_profile = "mock"
cfg.api_key = "sk-mock-kill-0000"
cfg.price_input_per_mtok = 10.0
cfg.price_output_per_mtok = 30.0
cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
cfg.log_sessions = False
cfg.log_events = False
cfg.circuit_breaker = False

ledger = billing.BillingLedger(lpath, root_task_id="sigkill-task", max_cost_usd=0.025, strict=True)
with billing.use_ledger(ledger, cfg):
    LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 600, stream=False)
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code, srv.openai_base_url, str(ledger_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", env=env,
        )
        # Wait until the wire request has arrived at the server
        deadline = time.monotonic() + 10.0
        while not srv.requests and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(srv.requests) == 1
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

        # Fresh process/ledger opens the same cap: MUST see persisted active reservation!
        reopened = billing.BillingLedger(
            ledger_path, root_task_id="sigkill-task", max_cost_usd=0.025, strict=True
        )
        snap = reopened.snapshot()
        assert snap["reserved_usd"] >= 0.018  # 600 * $30/Mtok = $0.018
        assert snap["active_reservations"] == 1

        # Fresh attempt needing $0.018 must be refused before wire dispatch!
        cfg_after = _hosted_cfg(
            srv.openai_base_url, model="gpt-mock", price_in=10.0, price_out=30.0, tmp_path=tmp_path
        )
        with billing.use_ledger(reopened, cfg_after):
            with pytest.raises(BudgetExceeded):
                LLMClient(cfg_after).chat([{"role": "user", "content": "hi"}], 600, stream=False)
        assert len(srv.requests) == 1


# ------------------------------------------------------------------ 6. One task, one receipt & billing mode separation


def test_receipt_export_no_child_double_count_and_separates_billing_modes(tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
        "text": "ok",
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
    }) as srv:
        ledger = billing.create_task_ledger(
            "receipt-root", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )

        # Root metered call ($0.013)
        cfg_root = _hosted_cfg(
            srv.openai_base_url, model="gpt-mock", price_in=10.0, price_out=30.0, tmp_path=tmp_path
        )
        with billing.use_ledger(ledger, cfg_root):
            LLMClient(cfg_root).chat([{"role": "user", "content": "root"}], 200, stream=False)

        # Child metered call ($0.013)
        cfg_child = _hosted_cfg(
            srv.openai_base_url, model="gpt-mock", price_in=10.0, price_out=30.0,
            tmp_path=tmp_path, _child_task_id="child-1",
        )
        with billing.use_ledger(ledger, cfg_child):
            LLMClient(cfg_child).chat([{"role": "user", "content": "child"}], 200, stream=False)

        # Flat-rate quota call ($0 metered)
        cfg_quota = _hosted_cfg(
            srv.openai_base_url, model="gpt-sub", billing_mode="token_plan", tmp_path=tmp_path,
            _child_task_id="child-quota",
        )
        with billing.use_ledger(ledger, cfg_quota):
            LLMClient(cfg_quota).chat([{"role": "user", "content": "quota"}], 200, stream=False)

        # Local GPU call ($0 metered, tracks GPU seconds & electricity estimate)
        cfg_local = Config()
        cfg_local.base_url = srv.openai_base_url
        cfg_local.model = "local-qwen"
        cfg_local.tier = "medium"
        cfg_local.active_tier = "medium"
        cfg_local.log_sessions = False
        cfg_local.log_events = False
        cfg_local.circuit_breaker = False
        cfg_local._child_task_id = "child-local"
        with billing.use_ledger(ledger, cfg_local):
            LLMClient(cfg_local).chat([{"role": "user", "content": "local"}], 200, stream=False)

        out_file = tmp_path / "receipt.json"
        receipt = billing.export_receipt(ledger, output_path=out_file)
        assert out_file.exists()
        loaded = json.loads(out_file.read_text(encoding="utf-8"))
        assert loaded["root_task_id"] == receipt["root_task_id"] == "receipt-root"
        assert abs(loaded["totals"]["metered_api_usd"] - 0.026) < 1e-9
        assert loaded["totals"]["flat_rate_quota_calls"] == 1
        assert loaded["totals"]["flat_rate_quota_tokens"] == 1100
        assert loaded["totals"]["local_gpu_calls"] == 1
        assert loaded["totals"]["electricity_kwh_est"] >= 0.0
        # Sum of by_child metered_api_usd equals root total (no double-counting!)
        child_sum = sum(v["metered_api_usd"] for v in loaded["by_child"].values())
        assert abs(child_sum - loaded["totals"]["metered_api_usd"]) < 1e-9


# ------------------------------------------------------------------ 7. Round 7 transport reliability fixes


def test_loopback_tier_hosted_is_consistent_and_sends_zero_warmup(tmp_path):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue({"text": "hosted loopback ok"})
        cfg = _hosted_cfg(
            srv.openai_base_url, model="gpt-mock", price_in=10.0, price_out=30.0, tmp_path=tmp_path
        )
        assert is_hosted(cfg) is True
        assert is_external_provider(cfg) is True
        assert _is_local_server(cfg) is False

        client = LLMClient(cfg)
        client.warmup(force=True)
        # ZERO warmup or unload calls on the wire!
        assert len(srv.requests) == 0

        out = client.chat([{"role": "user", "content": "hi"}], 64, stream=False)
        assert out == "hosted loopback ok"
        assert len(srv.requests) == 1
        # No local accelerator fields sent to hosted profile
        assert "cache_prompt" not in (srv.requests[0]["body"] or {})


@pytest.mark.parametrize(
    "provider,url_attr,model",
    [
        ("openai", "openai_base_url", "gpt-mock"),
        ("anthropic", "anthropic_base_url", "claude-mock"),
        ("gemini", "gemini_base_url", "gemini-2.5-flash-mock"),
    ],
)
def test_truncated_sse_fails_honestly_instead_of_silent_partial_success(
    tmp_path, provider, url_attr, model
):
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue({
            "provider": provider,
            "text": "Hello streaming world this will be cut mid-stream",
            "sse_cut": True,
            "chunks": 4,
            "cut_after": 2,
        })
        cfg = _hosted_cfg(
            getattr(srv, url_attr),
            provider=provider,
            model=model,
            price_in=10.0,
            price_out=30.0,
            tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            f"sse-cut-{provider}", max_cost_usd=1.0, strict=True, workspace_root=tmp_path
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            with pytest.raises(LLMError) as exc:
                client.chat([{"role": "user", "content": "hi"}], 200, stream=True)
            assert "prematurely" in str(exc.value).lower() or "truncated" in str(exc.value).lower()
            assert client.stream_truncated is True
            # Reservation must be retained as ambiguous, NOT released at $0!
            assert ledger.snapshot()["ambiguous_liability_usd"] > 0.0


@pytest.mark.parametrize("fault", ["malformed_json", "truncated_json"])
@pytest.mark.parametrize(
    "provider,url_attr,model",
    [
        ("openai", "openai_base_url", "gpt-mock"),
        ("anthropic", "anthropic_base_url", "claude-mock"),
        ("gemini", "gemini_base_url", "gemini-2.5-flash-mock"),
    ],
)
def test_malformed_or_truncated_non_stream_json_raises_clean_llm_error(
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
        client = LLMClient(cfg)
        with pytest.raises(LLMError) as exc:
            client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
        assert not isinstance(exc.value, json.JSONDecodeError)
        assert "json" in str(exc.value).lower()
