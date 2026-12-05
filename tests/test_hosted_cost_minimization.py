"""WP-8006: hosted API cost and token-spend minimization.

All tests are offline and deterministic: schedules use explicit UTC datetimes
and no test performs network I/O.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cost_router, events, journal, providers, tools
from pedacito.config import Config
from pedacito.context_manager import ContextManager
from pedacito.gui import core
from pedacito.llm import LLMClient


class Resp:
    """Minimal requests-like response (offline)."""

    def __init__(self, body, status=200):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)
        self.headers = {}

    def json(self):
        return self._body

    def iter_lines(self, decode_unicode=False):
        return iter(())

    def close(self):
        pass


def _openai_body(text="ok"):
    return {"choices": [{"message": {"content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2}}


def _anthropic_body(text="ok"):
    return {"content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 2}}


def _gemini_body(text="ok"):
    return {"candidates": [{"content": {"parts": [{"text": text}]},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2}}


def _responses_body(text="ok"):
    return {"id": "resp_1", "status": "completed",
            "output": [{"type": "message",
                        "content": [{"type": "output_text", "text": text}]}],
            "usage": {"input_tokens": 5, "output_tokens": 2}}


def _cfg(**kw):
    cfg = Config()
    cfg.base_url = "https://generativelanguage.googleapis.com/v1beta"
    cfg.model = "gemini-4-pro"
    cfg.log_events = False
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _route(cfg, **kw):
    return cost_router.select_cost_route(cfg, **kw)


def _cache(state="cold", remaining=0.0, pid="gemini", hit=0.0):
    return cost_router.CacheTTLStatus(
        state=state, remaining_s=remaining, ttl_s=300,
        provider_id=pid, last_hit_at=hit)


# ------------------------------------------------------------------ routing

def test_cache_first_routing_routes_subagents_cheap_and_steps_down_effort_before_model_switch():
    cfg = _cfg(cost_optimization="aggressive", reasoning_effort="high")
    sub = _route(cfg, role="subagent", background=True, prompt_tokens=1000)
    assert sub.selected_model == "gemini-4-flash"
    assert sub.selected_model != cfg.model

    worker = _route(cfg, role="worker", background=False, prompt_tokens=1000,
                    cache_status=_cache("cold"))
    assert worker.selected_model == cfg.model
    assert worker.selected_effort == "medium"
    assert "effort" in worker.reason


def test_deepseek_off_peak_utc_windows_weekends_and_thinking_toggle():
    monday_peak = datetime(2026, 1, 5, 2, 30, tzinfo=timezone.utc)
    monday_off = datetime(2026, 1, 5, 5, 0, tzinfo=timezone.utc)
    saturday = datetime(2026, 1, 10, 3, 0, tzinfo=timezone.utc)
    assert cost_router.is_deepseek_off_peak(monday_peak) is False
    assert cost_router.is_deepseek_off_peak(monday_off) is True
    assert cost_router.is_deepseek_off_peak(saturday) is True
    assert cost_router.is_deepseek_off_peak(
        monday_peak, holidays_utc={"2026-01-05"}) is True

    cfg = _cfg(base_url="https://api.deepseek.com/v1", model="deepseek-v4.1",
               cost_optimization="auto")
    reasoning = _route(cfg, prompt_tokens=100, is_reasoning_turn=True,
                       now_utc=monday_off)
    non_reasoning = _route(cfg, prompt_tokens=100, is_reasoning_turn=False,
                           now_utc=monday_off)
    assert reasoning.off_peak_active is True
    assert reasoning.disable_thinking is None
    assert non_reasoning.disable_thinking is True


def test_qwen_non_stacking_cache_vs_batch_selection():
    cfg = _cfg(base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
               model="qwen3.8-max", cost_optimization="auto")
    econ = providers.provider_for(cfg.base_url, cfg.model).economics
    assert econ.batch_stacks_with_cache is False

    warm = _route(cfg, background=True, cache_status=_cache("warm", 240.0,
                                                            "qwen"))
    cold = _route(cfg, background=True, cache_status=_cache("cold", 0.0,
                                                            "qwen"))
    assert warm.service_tier == "standard"
    assert cold.service_tier == "batch"


def test_kimi_ttl_write_cost_and_avoids_highspeed_on_background():
    cfg = _cfg(base_url="https://api.moonshot.ai/v1",
               model="kimi-k2-highspeed")
    econ = providers.provider_for(cfg.base_url, cfg.model).economics
    assert econ.cache_ttl_seconds == 300
    assert econ.cache_1h_write_multiplier == 2.0
    assert econ.batch_discount_pct == 40.0

    now = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
    now_ts = now.timestamp()
    assert cost_router.cache_status_for(
        cfg, now_ts - 10, now_utc=now).state == "warm"
    assert cost_router.cache_status_for(
        cfg, now_ts - 280, now_utc=now).state == "expiring"
    assert cost_router.cache_status_for(
        cfg, now_ts - 400, now_utc=now).state == "cold"

    decision = _route(cfg, background=True, prompt_tokens=100, now_utc=now)
    assert decision.selected_model == "kimi-k2"


def test_zai_glm_subagent_routing_and_coding_plan_no_throttle():
    cfg = _cfg(base_url="https://api.z.ai/api/paas/v4", model="glm-5.3")
    sub = _route(cfg, role="subagent", background=True)
    assert sub.selected_model == "glm-5.3-flash"

    flat = _cfg(base_url="https://api.z.ai/api/paas/v4", model="glm-5.3",
                provider_plan="glm-coding-plan",
                cost_optimization="aggressive", reasoning_effort="high")
    decision = _route(flat, role="worker", background=True,
                      prompt_tokens=5000, cache_status=_cache("cold"))
    assert decision.flat_rate_plan is True
    assert decision.selected_model == "glm-5.3"
    assert decision.selected_effort == "high"
    assert decision.service_tier == "standard"
    assert decision.disable_thinking is None


def test_gemini_openai_anthropic_flex_batch_and_context_cliff_eocc_trigger(
        tmp_path, monkeypatch):
    for base, cliff in (("https://generativelanguage.googleapis.com/v1beta",
                         200_000),
                        ("https://api.openai.com/v1", 272_000),
                        ("https://api.anthropic.com/v1", 200_000)):
        econ = providers.provider_for(base, "m").economics
        assert econ.context_cliff_tokens == cliff
        assert econ.cheap_subagent_model

    gemini = _cfg(base_url="https://generativelanguage.googleapis.com/v1beta",
                  model="gemini-4-pro", cost_optimization="auto")
    assert _route(gemini, background=True).service_tier == "flex"
    openai = _cfg(base_url="https://api.openai.com/v1", model="gpt-6")
    assert _route(openai, background=True).service_tier == "flex"
    anthropic = _cfg(base_url="https://api.anthropic.com/v1",
                     model="claude-sonnet-5")
    assert _route(anthropic, background=True).service_tier == "batch"

    captured = []

    class FakeLog:
        def emit(self, kind, **fields):
            captured.append((kind, fields))

    monkeypatch.setattr(events, "get", lambda root, cfg=None: FakeLog())
    cfg = _cfg(base_url="https://generativelanguage.googleapis.com/v1beta",
               model="gemini-4-pro", _root=str(tmp_path))
    cm = ContextManager(cfg)
    messages = [
        {"role": "system", "content": "static system"},
        {"role": "user", "content": "static first user"},
        {"role": "assistant", "content": "old work " * 80},
        {"role": "user", "content": "tool result " * 80},
        {"role": "assistant", "content": "more work " * 80},
        {"role": "user", "content": "current goal"},
    ]
    result = cm.maybe_context_cliff_compact(messages, prompt_tokens=180_000)
    assert result is not None and result.compacted is True
    assert result.prefix_preserved is True
    assert captured and captured[0][0] == "context_cliff_guard"


def test_context_cliff_compaction_respects_cost_optimization_off(tmp_path,
                                                                 monkeypatch):
    captured = []

    class FakeLog:
        def emit(self, kind, **fields):
            captured.append(kind)

    monkeypatch.setattr(events, "get", lambda root, cfg=None: FakeLog())
    cfg = _cfg(_root=str(tmp_path), cost_optimization="off")
    cm = ContextManager(cfg)
    messages = [
        {"role": "system", "content": "static system"},
        {"role": "user", "content": "static first user"},
        {"role": "assistant", "content": "old work " * 80},
        {"role": "user", "content": "tool result " * 80},
        {"role": "assistant", "content": "more work " * 80},
        {"role": "user", "content": "current goal"},
    ]
    assert cm.maybe_context_cliff_compact(
        messages, prompt_tokens=190_000) is None
    assert captured == []


def test_hosted_scratch_offload_and_role_max_tokens_caps(tmp_path):
    local = Config()
    local.base_url = "http://127.0.0.1:1234/v1"
    assert tools.hosted_observation_cap(local, 12000) == 12000

    hosted = _cfg(_root=str(tmp_path))
    assert tools.hosted_observation_cap(hosted, 12000) == 6000
    stub = tools.spill_observation(
        hosted, "line of verbose output\n" * 500, "grep",
        tools.hosted_observation_cap(hosted, 12000))
    assert ".pedacito/scratch/" in stub
    logs = list((tmp_path / ".pedacito" / "scratch").glob("*.log"))
    assert len(logs) == 1

    capped = _cfg(role_max_tokens={"gather": 1024, "summarizer": 512})
    client = LLMClient(capped)
    client.site = "gather"
    assert client._role_max_tokens(4096) == 1024
    client.site = "summarizer"
    assert client._role_max_tokens(4096) == 512
    client.site = "answer"
    assert client._role_max_tokens(4096) == 4096


def test_max_cost_circuit_breaker_pauses_cleanly_in_task_journal(tmp_path):
    cfg = _cfg(base_url="https://api.openai.com/v1", model="gpt-6",
               max_cost=0.01, price_input_per_mtok=2.0,
               price_output_per_mtok=10.0, _root=str(tmp_path))
    task_journal = journal.TaskJournal(tmp_path, "cost task", fsync=False)
    cfg._task_journal = task_journal
    client = LLMClient(cfg)
    client.stats["cost"] = 0.02

    from pedacito.llm import BudgetExceeded
    with pytest.raises(BudgetExceeded):
        client._check_budget()

    records = journal.read_journal(task_journal.path)
    pauses = [r for r in records if r.kind == "cost_pause"]
    assert pauses, records
    data = pauses[-1].data
    assert data["spent_usd"] == pytest.approx(0.02)
    assert data["max_cost_usd"] == pytest.approx(0.01)
    assert "subagent_cost_usd" in data


def test_gui_state_exposes_cache_ttl_and_dollar_telemetry(tmp_path,
                                                          monkeypatch):
    monkeypatch.setattr(core, "USER_CONFIG", tmp_path / "config.toml")
    cfg = _cfg(base_url="https://api.openai.com/v1", model="gpt-6")
    client = LLMClient(cfg)
    client.stats["cost"] = 0.0123
    client.stats["by_site"] = {
        "subagent": {"calls": 1, "cost": 0.004},
        "answer": {"calls": 2, "cost": 0.0083},
    }
    client.last_cache_hit_at = time.time()

    fields = core.cost_state_fields(client)
    assert fields["cache_ttl"]["state"] == "warm"
    assert fields["cache_ttl"]["provider_id"] == "openai"
    assert fields["session_cost_usd"] == pytest.approx(0.0123)
    assert fields["subagent_cost_usd"] == pytest.approx(0.004)

    core.STATE.__init__()
    try:
        with core.STATE.lock:
            core.STATE.cfg = None
            core.STATE.client = client
            core.STATE.root = None
        state = core.STATE.status(lite=True)
        assert state["cache_ttl"]["state"] == "warm"
        assert state["session_cost_usd"] == pytest.approx(0.0123)
        assert state["subagent_cost_usd"] == pytest.approx(0.004)
    finally:
        core.STATE.__init__()


# ----------------------------------------------------- wire-level integration

def test_wire_payload_uses_routed_effort_on_every_transport():
    # OpenAI-compatible chat/completions.
    cfg = _cfg(base_url="https://api.openai.com/v1", model="gpt-6",
               cost_optimization="aggressive", reasoning_effort="high")
    client = LLMClient(cfg)
    payloads = []

    def fake_post(payload, stream=False, trip_circuit=True):
        payloads.append(payload)
        return Resp(_openai_body())

    client._post = fake_post
    client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
    assert payloads[-1]["reasoning_effort"] == "medium"

    # Anthropic native /v1/messages.
    cfg = _cfg(base_url="https://api.anthropic.com/v1",
               model="claude-sonnet-5", cost_optimization="aggressive",
               reasoning_effort="high")
    client = LLMClient(cfg)
    payloads = []

    def fake_anthropic(payload, headers, stream=False, trip_circuit=True):
        payloads.append(payload)
        return Resp(_anthropic_body())

    client._anthropic_post = fake_anthropic
    client.chat([{"role": "user", "content": "hi"}], 20000, stream=False)
    assert payloads[-1]["thinking"]["budget_tokens"] == 6144

    # Gemini native generateContent.
    cfg = _cfg(base_url="https://generativelanguage.googleapis.com/v1beta",
               model="gemini-4-pro", cost_optimization="aggressive",
               reasoning_effort="high")
    client = LLMClient(cfg)
    payloads = []

    def fake_native(url, payload, headers, *, stream=False, **kw):
        payloads.append(payload)
        return Resp(_gemini_body())

    client._native_http_post = fake_native
    client.chat([{"role": "user", "content": "hi"}], 20000, stream=False)
    thinking = payloads[-1]["generationConfig"]["thinkingConfig"]
    assert thinking["thinkingBudget"] == 8192

    # OpenAI Responses.
    cfg = _cfg(base_url="https://api.openai.com/v1", model="gpt-6",
               openai_responses=True, cost_optimization="aggressive",
               reasoning_effort="high")
    client = LLMClient(cfg)
    payloads = []

    def fake_responses(url, payload, headers, *, stream=False, **kw):
        payloads.append(payload)
        return Resp(_responses_body())

    client._native_http_post = fake_responses
    client.chat([{"role": "user", "content": "hi"}], 20000, stream=False)
    assert payloads[-1]["reasoning"]["effort"] == "medium"


def test_subagent_and_kimi_background_use_routed_model_on_wire():
    cfg = _cfg(base_url="https://api.openai.com/v1", model="gpt-6")
    client = LLMClient(cfg)
    payloads = []

    def fake_post(payload, stream=False, trip_circuit=True):
        payloads.append(payload)
        return Resp(_openai_body())

    client._post = fake_post
    client.site = "subagent"
    client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
    assert payloads[-1]["model"] == "gpt-6-mini"
    assert cfg.model == "gpt-6"          # session identity unchanged

    cfg = _cfg(base_url="https://api.moonshot.ai/v1",
               model="kimi-k2-highspeed")
    cfg._background_task = True
    client = LLMClient(cfg)
    payloads = []
    client._post = fake_post
    client.site = "worker"
    client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
    assert payloads[-1]["model"] == "kimi-k2"

    # A native path routes the cheap helper model on the wire too.
    cfg = _cfg(base_url="https://api.anthropic.com/v1",
               model="claude-sonnet-5")
    client = LLMClient(cfg)
    payloads = []

    def fake_anthropic(payload, headers, stream=False, trip_circuit=True):
        payloads.append(payload)
        return Resp(_anthropic_body())

    client._anthropic_post = fake_anthropic
    client.site = "scout"
    client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
    assert payloads[-1]["model"] == "claude-haiku-5-5"


def test_openai_sync_never_sends_batch_but_sends_flex():
    for tier, expected in (("batch", None), ("flex", "flex")):
        cfg = _cfg(base_url="https://api.openai.com/v1", model="gpt-6",
                   service_tier=tier)
        client = LLMClient(cfg)
        payloads = []

        def fake_post(payload, stream=False, trip_circuit=True):
            payloads.append(payload)
            return Resp(_openai_body())

        client._post = fake_post
        client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
        assert payloads[-1].get("service_tier") == expected

    # The Responses transport emits flex too, never batch.
    cfg = _cfg(base_url="https://api.openai.com/v1", model="gpt-6",
               openai_responses=True, service_tier="flex")
    client = LLMClient(cfg)
    payloads = []

    def fake_responses(url, payload, headers, *, stream=False, **kw):
        payloads.append(payload)
        return Resp(_responses_body())

    client._native_http_post = fake_responses
    client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
    assert payloads[-1]["service_tier"] == "flex"


def test_account_sets_last_cache_hit_at_from_cached_tokens():
    client = LLMClient(_cfg())
    assert client.last_cache_hit_at == 0.0
    client._account(
        {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 60},
        None, 0.1, 100, "ok")
    assert client.last_cache_hit_at > 0.0


def test_dispatch_applies_hosted_scratch_offloading(tmp_path, monkeypatch):
    cfg = _cfg(_root=str(tmp_path))
    monkeypatch.setattr(
        tools, "tool_grep", lambda *args, **kwargs: "verbose line\n" * 1000)
    out = tools.dispatch(
        SimpleNamespace(root=tmp_path), cfg,
        {"action": "grep", "pattern": "anything"})
    assert ".pedacito/scratch/" in out
    assert list((tmp_path / ".pedacito" / "scratch").glob("*.log"))
