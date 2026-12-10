"""WP-9005: unified ``LLMClient.chat_turn()``, thread-safe ``RunBudget``,
accurate speed/spend telemetry, warmup hygiene and interleaved parity.

Hermetic: scripted clients, monkeypatched transports and ``RunBudget`` -- no
network, no real model server.
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import model_catalog
from pedacito import transport_anthropic as ta
from pedacito import transport_gemini as tg
from pedacito.config import Config
from pedacito.gui import jobs
from pedacito.interleaved import build_tool_schemas
from pedacito.llm import LLMClient, RunCancelledError
from pedacito.session_ctx import RunBudget


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "tiny"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _json_response(obj) -> requests.Response:
    r = requests.Response()
    r.status_code = 200
    r._content = json.dumps(obj).encode("utf-8")
    r._content_consumed = True
    r.headers["Content-Type"] = "application/json"
    r.encoding = "utf-8"
    return r


# ------------------------------------------------------------- config defaults

def test_execution_mode_defaults_to_auto_and_new_fields():
    cfg = Config()
    assert cfg.execution_mode == "auto"
    assert cfg.max_prefill_seconds == 0.0
    assert cfg.auto_micro_calibrate is True


# ----------------------------------------------------- thread-safe RunBudget

def test_reserve_call_releases_leftover_without_poisoning():
    cfg = _cfg(price_input_per_mtok=1.0, price_output_per_mtok=2.0)
    client = LLMClient(cfg)
    budget = RunBudget(max_cost_usd=100.0)
    cfg._run_budget = budget
    tok1 = client._reserve_call([{"role": "user", "content": "hi"}], 100)
    assert tok1 is not None
    # A retry / fallback downgrade re-reserves: the leftover is RELEASED ($0),
    # never settled as unknown, so a strict budget is never poisoned.
    tok2 = client._reserve_call([{"role": "user", "content": "hi"}], 100)
    assert tok2 is not None and tok2 != tok1
    assert budget.snapshot()["poisoned"] is False
    client._settle_call(tok2, 0.000001)
    assert budget.snapshot()["poisoned"] is False


def test_chat_turn_precancel_runs_before_reservation():
    cfg = _cfg(price_input_per_mtok=1.0, price_output_per_mtok=2.0)
    client = LLMClient(cfg)
    budget = RunBudget(max_cost_usd=100.0)
    cfg._run_budget = budget
    ev = threading.Event()
    ev.set()
    with pytest.raises(RunCancelledError):
        client.chat_turn([{"role": "user", "content": "hi"}], tools=[],
                         max_tokens=50, cancel_event=ev)
    snap = budget.snapshot()
    assert snap["reserved_usd"] == 0.0
    assert snap["poisoned"] is False


def test_reservation_is_thread_local():
    cfg = _cfg(price_input_per_mtok=1.0, price_output_per_mtok=2.0)
    client = LLMClient(cfg)
    budget = RunBudget(max_cost_usd=1000.0)
    cfg._run_budget = budget
    tokens = {}

    def reserve():
        tokens[threading.current_thread().name] = \
            client._reserve_call([{"role": "user", "content": "hi"}], 100)

    threads = [threading.Thread(target=reserve, name=f"t{i}")
               for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Each thread got its own reservation; none clobbered another's slot.
    assert len(set(tokens.values())) == 4
    assert budget.snapshot()["poisoned"] is False


# --------------------------------------------------------------- chat_turn()

def test_chat_turn_openai_compat_tool_calls():
    cfg = _cfg()
    client = LLMClient(cfg)
    sent = {}

    def fake_post(payload, stream=False, trip_circuit=True):
        sent["payload"] = payload
        return _json_response({"choices": [{"finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "read",
                              "arguments": '{"file": "a.py"}'}}]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    client._post = fake_post
    out = client.chat_turn(
        [{"role": "user", "content": "go"}],
        tools=[{"type": "function", "function": {
            "name": "read", "parameters": {"type": "object", "properties": {}}}}],
        max_tokens=100)
    assert sent["payload"]["tool_choice"] == "auto"
    assert sent["payload"]["tools"][0]["function"]["name"] == "read"
    assert out["tool_calls"][0]["function"]["name"] == "read"
    assert out["finish_reason"] == "tool_calls"
    assert out["usage"]["completion_tokens"] == 5
    assert client.stats["calls"] == 1


def test_chat_turn_anthropic_tool_calls():
    cfg = _cfg(base_url="https://api.anthropic.com/v1", model="claude-test",
               api_key="sk-test")
    client = LLMClient(cfg)
    sent = {}

    def fake_anthropic_post(payload, headers, stream=False, trip_circuit=True):
        sent["payload"] = payload
        return _json_response({"content": [
            {"type": "tool_use", "id": "tu_1", "name": "read",
             "input": {"file": "a.py"}}],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "output_tokens": 3}})

    client._anthropic_post = fake_anthropic_post
    out = client.chat_turn(
        [{"role": "user", "content": "go"}],
        tools=[{"type": "function", "function": {
            "name": "read", "parameters": {"type": "object", "properties": {}}}}],
        max_tokens=100)
    assert sent["payload"]["tools"][0]["name"] == "read"
    assert out["tool_calls"][0]["name"] == "read"
    assert out["tool_calls"][0]["arguments_json"] == '{"file": "a.py"}'


def test_chat_turn_gemini_tool_calls():
    cfg = _cfg(base_url="https://generativelanguage.googleapis.com/v1beta",
               model="gemini-2.5-pro", provider="gemini", api_key="k")
    client = LLMClient(cfg)

    def fake_native_post(url, payload, headers, stream=False, auth_hint="",
                         trip_circuit=True):
        return _json_response({"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "read", "args": {"file": "a.py"}}}]},
            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 4}})

    client._native_http_post = fake_native_post
    out = client.chat_turn(
        [{"role": "user", "content": "go"}],
        tools=[{"type": "function", "function": {
            "name": "read", "parameters": {"type": "object", "properties": {}}}}],
        max_tokens=100)
    assert out["tool_calls"][0]["name"] == "read"


def test_chat_turn_openai_responses_tool_calls():
    cfg = _cfg(base_url="https://api.openai.com/v1", model="o3",
               provider="openai-responses", openai_responses=True,
               api_key="sk-test")
    client = LLMClient(cfg)

    def fake_native_post(url, payload, headers, stream=False, auth_hint="",
                         trip_circuit=True):
        return _json_response({"id": "resp_1", "status": "completed",
            "output": [{"type": "function_call", "call_id": "fc_1",
                        "name": "read", "arguments": '{"file":"a.py"}'}],
            "usage": {"input_tokens": 8, "output_tokens": 3}})

    client._native_http_post = fake_native_post
    out = client.chat_turn(
        [{"role": "user", "content": "go"}],
        tools=[{"type": "function", "function": {
            "name": "read", "parameters": {"type": "object", "properties": {}}}}],
        max_tokens=100)
    assert out["tool_calls"][0]["name"] == "read"
    assert client.last_response_id == "resp_1"


# ------------------------------------------------------- speed / spend math

def test_account_emits_ttft_prefill_and_decode_speed():
    cfg = Config()
    cfg.context_tokens = 16384
    client = LLMClient(cfg)
    client.request_started_at = 100.0
    client.first_token_at = 100.5          # 0.5s prefill
    client._account({"prompt_tokens": 500, "completion_tokens": 100},
                    None, 2.5, 0)
    assert client.last_ttft_s == pytest.approx(0.5)
    assert client.last_prefill_tok_per_s == pytest.approx(500 / 0.5)
    # decode seconds exclude TTFT: 2.5 - 0.5 = 2.0
    assert client.last_decode_tok_per_s == pytest.approx(100 / 2.0)
    t = client.telemetry()
    assert t["ttft_s"] == pytest.approx(0.5)
    assert t["prefill_tok_per_sec"] == pytest.approx(1000.0)
    assert t["decode_tok_per_sec"] == pytest.approx(50.0)


def test_account_uses_server_reported_timings():
    cfg = Config()
    client = LLMClient(cfg)
    client._account({"prompt_tokens": 500, "completion_tokens": 100},
                    {"prompt_per_second": 120.0, "predicted_per_second": 40.0},
                    5.0, 0)
    assert client.last_prefill_tok_per_s == 120.0
    assert client.last_decode_tok_per_s == 40.0
    assert client.last_tok_per_s == 40.0


def test_account_catalog_pricing_fallback(monkeypatch):
    cfg = _cfg(base_url="https://api.example.com/v1", model="gpt-5")
    client = LLMClient(cfg)
    monkeypatch.setattr(
        model_catalog, "lookup_model_meta",
        lambda base_url, model, allow_fetch=False, cfg=None: {
            "price_input_per_mtok": 2.5, "price_output_per_mtok": 10.0})
    client._account({"prompt_tokens": 1000, "completion_tokens": 100},
                    None, 1.0, 0)
    assert client.stats["cost"] == pytest.approx(
        (1000 * 2.5 + 100 * 10.0) / 1_000_000)


def test_account_token_plan_is_zero_marginal_spend():
    cfg = _cfg(price_input_per_mtok=2.5, price_output_per_mtok=10.0,
               billing_mode="token_plan")
    client = LLMClient(cfg)
    client._account({"prompt_tokens": 1000, "completion_tokens": 100},
                    None, 1.0, 0)
    assert client.stats["cost"] == 0.0


# ------------------------------------------------------- thinking wire fixes

def test_anthropic_thinking_off_preserves_temperature_and_forced_tool():
    cfg = _cfg(base_url="https://api.anthropic.com/v1",
               model="claude-sonnet-4-5", thinking_level="off")
    body = ta.build_payload(
        cfg, [{"role": "user", "content": "hi"}], 100,
        thinking_level="off", temperature=0.7,
        tools=[{"type": "function", "function": {
            "name": "step", "parameters": {}}}],
        tool_choice={"type": "function", "function": {"name": "step"}})
    assert body["thinking"] == {"type": "disabled"}
    # thinking is off, so temperature is NOT stripped and the forced tool
    # choice is NOT downgraded to auto (ARCH-13).
    assert body["temperature"] == 0.7
    assert body["tool_choice"] == {"type": "tool", "name": "step"}


def test_gemini_modern_thinking_off_uses_thinking_level_not_budget():
    cfg = _cfg(base_url="https://generativelanguage.googleapis.com/v1beta",
               model="gemini-3-pro", disable_thinking=True)
    body = tg.build_request(cfg, [{"role": "user", "content": "hi"}], 100)
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}


# ------------------------------------------------------- reasoning replay

def test_reasoning_replay_matches_pure_tool_call_turn():
    client = LLMClient(_cfg())
    tool_calls = [{"id": "tu_1", "name": "read",
                   "arguments_json": '{"file": "a.py"}'}]
    items = [{"type": "thinking", "thinking": "hmm", "signature": "sig1"}]
    client._record_reasoning("", "anthropic", items, "hmm",
                             tool_calls=tool_calls)
    # An assistant turn whose content is empty matches by tool-call digest.
    msgs = [{"role": "assistant", "content": None, "tool_calls": [
        {"id": "tu_1", "type": "function",
         "function": {"name": "read", "arguments": '{"file": "a.py"}'}}]}]
    out = client._attach_cached_reasoning_items(msgs, transport="anthropic")
    assert out[0]["reasoning_items"] == items


# ---------------------------------------------------------------- warmup()

def test_warmup_skips_hosted_endpoints():
    cfg = _cfg(base_url="https://api.deepseek.com/v1", model="deepseek-chat")
    client = LLMClient(cfg)
    calls = []
    client.chat = lambda *a, **k: calls.append(1)
    client.loaded_models = lambda: None
    client.warmup()
    assert calls == []


def test_warmup_detaches_stream_and_restores_stats():
    cfg = _cfg()  # loopback = local
    client = LLMClient(cfg)
    client.stream_callback = lambda d: None
    client.echo_stream = True
    leaked = []
    client.stream_callback = leaked.append
    client.stats["calls"] = 0
    client.stats["completion_tokens"] = 0
    client.loaded_models = lambda: None
    client._schema_supported = True            # skip the schema probe
    client.calibrate_tokenizer = lambda: None   # skip tokenizer probe
    client.chat = lambda *a, **k: None
    client.warmup()
    assert leaked == []                        # "ok" never leaked
    assert client.stats["calls"] == 0          # not folded into turn stats


# ------------------------------------------------------ GUI usage merge

def test_merge_client_usage_copies_new_fields_and_overwrites_reasoning():
    shared = LLMClient(_cfg())
    iso = LLMClient(_cfg(model="other"))
    iso.last_timings = {"predicted_per_second": 40.0}
    iso.last_thinking_level = "high"
    iso.last_thinking_mechanism = "reasoning_effort"
    iso.last_thinking_ui_hint = "hint"
    iso.active_model_role = {"profile": "x", "model": "m", "role": "planner"}
    iso.last_ttft_s = 0.5
    iso.last_prefill_tok_per_s = 100.0
    iso.last_prompt_tokens = 123
    iso.last_reasoning_tokens = 0             # must overwrite the stale value
    shared.last_reasoning_tokens = 999
    jobs._merge_client_usage(shared, iso)
    assert shared.last_timings == {"predicted_per_second": 40.0}
    assert shared.last_thinking_level == "high"
    assert shared.last_thinking_mechanism == "reasoning_effort"
    assert shared.last_thinking_ui_hint == "hint"
    assert shared.active_model_role == {"profile": "x", "model": "m",
                                        "role": "planner"}
    assert shared.last_ttft_s == 0.5
    assert shared.last_prefill_tok_per_s == 100.0
    assert shared.last_prompt_tokens == 123
    assert shared.last_reasoning_tokens == 0   # overwritten including 0


# ------------------------------------------------------- tool schema parity

def test_default_schema_is_unchanged():
    names = [s["function"]["name"] for s in build_tool_schemas(Config())]
    assert names == ["read", "grep", "find", "outline", "edit_file",
                     "write_file", "delete_file", "run_test", "git", "diff",
                     "finish"]


def test_build_tool_schemas_web_subagent_memory_parity():
    cfg = Config()
    cfg._root = "/tmp/proj"
    cfg.enable_web = True
    cfg.allow_subagents = True
    cfg.allow_browser = True
    cfg.allow_screenshots = True
    names = [s["function"]["name"] for s in build_tool_schemas(cfg)]
    assert "web_search" in names and "fetch_url" in names
    assert "browser" in names and "screenshot" in names
    assert "task" in names
    assert "remember" in names and "skill" in names and "todo" in names
    assert names[-1] == "finish"


def test_move_is_broker_aware(monkeypatch):
    from pedacito import security
    cfg = Config()
    # allow_write off, no broker -> move absent
    assert "move" not in [s["function"]["name"]
                          for s in build_tool_schemas(cfg)]
    # a live broker makes move available even without allow_write
    monkeypatch.setattr(security, "permission_broker_active", lambda: True)
    assert "move" in [s["function"]["name"] for s in build_tool_schemas(cfg)]
