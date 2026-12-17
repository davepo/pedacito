"""WP-8110: Cross-server & cross-provider compatibility audit & contract matrix.

Deterministic, mocked tests that run on every platform. They assert the wire
contract across every local server runtime and every hosted provider, without
ever touching a real socket:

* per-runtime residency / health / unload / KV-slot adapters for Lemonade,
  Ollama, LM Studio, llama.cpp, vLLM and MLX-LM;
* reasoning / thinking / effort / tool-mode wire fields, and that no
  provider-only field leaks to a strict OpenAI-compatible endpoint or proxy;
* ``cache_control`` (Anthropic-only), cached-token usage normalization, and the
  Flex/Batch/off-peak / ``Retry-After`` degradations;
* cross-OS path / URI / tokenizer / sandbox-fallback contract assertions.

No real model server is contacted: ``servers.requests`` and
``pedacito.llm.requests`` are monkeypatched, and every assertion is pure.
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    context_manager,
    how,
    imagegen,
    providers,
    sandbox,
    sandbox_linux,
    servers,
)
from pedacito import llm as llm_mod  # noqa: E402
from pedacito import transport_anthropic, transport_gemini, transport_openai  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.cost_router import CostRoutingDecision  # noqa: E402
from pedacito.llm import (  # noqa: E402
    LLMClient,
    effort_transport_fields,
    extract_content,
    parse_model_effort,
    resolve_effective_effort,
    strip_reasoning,
    thinking_off_fields,
)
from pedacito.llm.streaming import _retry_after, parse_retry_after  # noqa: E402


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class Resp:
    def __init__(self, status=200, body=None, text="", headers=None):
        self.status_code = status
        self._body = body
        self.text = text or (json.dumps(body) if body is not None else "")
        self.headers = headers or {}

    def json(self):
        return self._body

    def close(self):
        pass


def _cfg(**kw):
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "m"
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _server_cfg(provider, base_url, model):
    cfg = Config()
    cfg.base_url = base_url
    cfg.active_profile = "srv"
    cfg.profiles = {"srv": {"base_url": base_url, "model": model,
                            "provider": provider}}
    return cfg


def _fake_get_by_path(routes):
    """A ``requests.get`` stub keyed by URL suffix (longest match wins)."""
    def get(url, headers=None, timeout=None):
        for suffix in sorted(routes, key=len, reverse=True):
            if str(url).endswith(suffix):
                return routes[suffix]
        return Resp(404, {})
    return get


def _capture_post(posts):
    def post(url, headers=None, json=None, timeout=None):
        posts.append({"url": url, "json": json or {}})
        return Resp(200, {})
    return post


def _msg(role, content):
    return {"role": role, "content": content}


# --------------------------------------------------------------------------- #
# 1. Local-server residency / health / unload / KV-slot adapters
# --------------------------------------------------------------------------- #
def test_lemonade_residency_from_health(monkeypatch):
    monkeypatch.setattr(
        servers.requests, "get",
        _fake_get_by_path({
            "/v1/models": Resp(200, {"data": [{"id": "qwen3.8-flash"},
                                              {"id": "flux-schnell"}]}),
            "/api/v1/health": Resp(200, {"all_models_loaded": [
                {"model_name": "qwen3.8-flash", "pinned": True}]}),
        }))
    cfg = _server_cfg("lemonade", "http://127.0.0.1:8000/api/v1", "qwen3.8-flash")
    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "lemonade"
    assert state["loaded_models"] == ["qwen3.8-flash"]
    assert state["pinned_models"] == ["qwen3.8-flash"]


def test_lemonade_unload_speaks_v1_unload(monkeypatch):
    posts = []
    monkeypatch.setattr(servers.requests, "post", _capture_post(posts))
    state = {"kind": "lemonade", "base_url": "http://127.0.0.1:8000/api/v1",
             "name": "lemon", "loaded_models": ["qwen3.8-flash"]}
    result = servers.unload_server_model(state, "qwen3.8-flash")
    assert result["ok"] is True
    assert posts and posts[0]["url"].endswith("/v1/unload")
    assert posts[0]["json"]["model_name"] == "qwen3.8-flash"


def test_ollama_residency_from_ps_and_tags(monkeypatch):
    monkeypatch.setattr(
        servers.requests, "get",
        _fake_get_by_path({
            "/api/tags": Resp(200, {"models": [{"name": "llama3:8b"},
                                               {"name": "qwen2.5:7b"}]}),
            "/api/ps": Resp(200, {"models": [{"name": "llama3:8b"}]}),
        }))
    cfg = _server_cfg("ollama", "http://127.0.0.1:11434/v1", "llama3:8b")
    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "ollama"
    assert state["online"] is True
    assert state["loaded_models"] == ["llama3:8b"]
    assert "qwen2.5:7b" in state["models"]


def test_ollama_unload_uses_keep_alive_zero(monkeypatch):
    posts = []
    monkeypatch.setattr(servers.requests, "post", _capture_post(posts))
    state = {"kind": "ollama", "base_url": "http://127.0.0.1:11434/v1",
             "name": "ollama", "loaded_models": ["llama3:8b"]}
    result = servers.unload_server_model(state, "llama3:8b")
    assert result["ok"] is True
    assert posts[0]["url"].endswith("/api/generate")
    assert posts[0]["json"] == {"model": "llama3:8b", "keep_alive": 0}


def test_lmstudio_residency_from_v0_models(monkeypatch):
    monkeypatch.setattr(
        servers.requests, "get",
        _fake_get_by_path({
            "/api/v0/models": Resp(200, {"data": [
                {"id": "meta-llama-3.1-8b", "loaded": True},
                {"id": "qwen2.5-7b", "loaded": False}]}),
        }))
    cfg = _server_cfg("lmstudio", "http://127.0.0.1:1234/v1", "meta-llama-3.1-8b")
    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "lmstudio"
    assert state["loaded_models"] == ["meta-llama-3.1-8b"]
    assert "qwen2.5-7b" in state["models"]


def test_lmstudio_unload_speaks_v0_models_unload(monkeypatch):
    posts = []
    monkeypatch.setattr(servers.requests, "post", _capture_post(posts))
    state = {"kind": "lmstudio", "base_url": "http://127.0.0.1:1234/v1",
             "name": "lmstudio", "loaded_models": ["meta-llama-3.1-8b"]}
    result = servers.unload_server_model(state, "meta-llama-3.1-8b")
    assert result["ok"] is True
    assert posts[0]["url"].endswith("/api/v0/models/unload")
    assert posts[0]["json"]["model"] == "meta-llama-3.1-8b"


def test_llamacpp_props_and_slots_parse_kv(monkeypatch):
    monkeypatch.setattr(
        servers.requests, "get",
        _fake_get_by_path({
            "/props": Resp(200, {"model": "models/qwen3.8-flash.gguf"}),
            "/slots": Resp(200, [
                {"id": 0, "state": 1, "n_ctx": 8192, "n_past": 100},
                {"id": 1, "state": 0, "n_ctx": 8192, "n_past": 0},
            ]),
        }))
    cfg = _server_cfg("llama.cpp", "http://127.0.0.1:8080/v1", "qwen3.8-flash")
    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "llama-server"
    assert state["loaded_models"] == ["models/qwen3.8-flash.gguf"]
    assert len(state["kv_slots"]) == 2
    assert {s["id"] for s in state["kv_slots"]} == {0, 1}


def test_vllm_single_model_is_resident(monkeypatch):
    monkeypatch.setattr(
        servers.requests, "get",
        _fake_get_by_path({
            "/v1/models": Resp(200, {"data": [{"id": "mistralai/Mistral-7B"}]}),
        }))
    cfg = _server_cfg("vllm", "http://127.0.0.1:8000/v1", "mistralai/Mistral-7B")
    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "vllm"
    assert state["loaded_models"] == ["mistralai/Mistral-7B"]


def test_mlx_lm_single_model_is_resident(monkeypatch):
    monkeypatch.setattr(
        servers.requests, "get",
        _fake_get_by_path({
            "/v1/models": Resp(200, {"data": [{"id": "mlx-community/Qwen2.5-7B"}]}),
        }))
    cfg = _server_cfg("mlx-lm", "http://127.0.0.1:8080/v1", "mlx-community/Qwen2.5-7B")
    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "mlx-lm"
    assert state["loaded_models"] == ["mlx-community/Qwen2.5-7B"]


def test_vllm_mlx_unload_is_a_clean_noop(monkeypatch):
    monkeypatch.setattr(servers.requests, "post",
                        lambda *a, **k: Resp(500, text="should not be called"))
    for kind in ("vllm", "mlx-lm"):
        state = {"kind": kind, "base_url": "http://127.0.0.1:8000/v1",
                 "name": kind, "loaded_models": ["m"]}
        result = servers.unload_server_model(state, "m")
        assert result["ok"] is True
        assert result["method"] == "none"
        assert "single model" in result["detail"]


def test_server_flag_advice_per_runtime(monkeypatch):
    cases = {
        "ollama": "OLLAMA_HOST",
        "lmstudio": "Serve on Local Network",
        "llama-server": "--host 0.0.0.0",
        "vllm": "--host 0.0.0.0",
        "mlx-lm": "--host 0.0.0.0",
        "lemonade": "--host 0.0.0.0",
    }
    for kind, needle in cases.items():
        state = {"kind": kind, "base_url": "http://192.168.1.50:8000/v1"}
        advice = servers.server_flag_advice(state)
        assert any(needle in line for line in advice), (kind, advice)
    # Loopback servers need no network advice.
    assert servers.server_flag_advice(
        {"kind": "ollama", "base_url": "http://127.0.0.1:11434/v1"}) == []
    # Unknown runtimes degrade to no advice, never raise.
    assert servers.server_flag_advice(
        {"kind": "custom", "base_url": "http://192.168.1.50:8000/v1"}) == []


def test_unlabelled_endpoint_is_detected_as_ollama(monkeypatch):
    monkeypatch.setattr(
        servers.requests, "get",
        _fake_get_by_path({
            "/v1/models": Resp(200, {"data": [{"id": "llama3:8b"}]}),
            "/api/tags": Resp(200, {"models": [{"name": "llama3:8b"}]}),
            "/api/ps": Resp(200, {"models": [{"name": "llama3:8b"}]}),
        }))
    cfg = _server_cfg("local", "http://127.0.0.1:11434/v1", "llama3:8b")
    state = servers.list_server_states(cfg)[0]
    assert state["kind"] == "ollama"
    assert state["loaded_models"] == ["llama3:8b"]


# --------------------------------------------------------------------------- #
# 2. Reasoning / thinking / effort / tool-mode wire compatibility
# --------------------------------------------------------------------------- #
def test_effort_translates_per_provider():
    # Anthropic: thinking budget.
    anth = _cfg(base_url="https://api.anthropic.com/v1",
                model="claude-sonnet-4-5", provider="anthropic")
    _kw, top = effort_transport_fields(anth, "high")
    assert top == {"thinking": {"type": "enabled", "budget_tokens": 16384}}

    # Gemini: thinkingConfig inside generationConfig.
    gem = _cfg(base_url="https://generativelanguage.googleapis.com/v1beta",
               model="gemini-2.5-pro", provider="gemini")
    _kw, top = effort_transport_fields(gem, "high")
    assert top["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 16384

    # OpenAI: reasoning_effort; "max" collapses to "high" on the wire.
    gpt = _cfg(base_url="https://api.openai.com/v1", model="gpt-5",
               provider="openai")
    _kw, top = effort_transport_fields(gpt, "high")
    assert top == {"reasoning_effort": "high"}
    _kw, top = effort_transport_fields(gpt, "max")
    assert top == {"reasoning_effort": "high"}

    # "default" sends nothing at all.
    assert effort_transport_fields(gpt, "default") == ({}, {})


def test_max_effort_level_caps_effort():
    cfg = _cfg(reasoning_effort="high", max_effort_level="low")
    assert resolve_effective_effort(cfg) == "low"
    assert resolve_effective_effort(
        _cfg(reasoning_effort="max", max_effort_level="medium")) == "medium"


def test_model_effort_suffix_parsing():
    assert parse_model_effort("deepseek-chat:low") == ("deepseek-chat", "low")
    assert parse_model_effort("deepseek-chat:none") == ("deepseek-chat", "off")
    assert parse_model_effort("plain-model") == ("plain-model", "")


def test_no_thinking_fields_leak_to_anthropic_or_openai():
    for base_url, model, provider in (
            ("https://api.anthropic.com/v1", "claude-sonnet-4-5", "anthropic"),
            ("https://api.openai.com/v1", "gpt-5", "openai"),
    ):
        cfg = _cfg(base_url=base_url, model=model, provider=provider,
                   disable_thinking=True)
        kwargs, top = thinking_off_fields(cfg)
        # enable_thinking / thinkingConfig are family-specific; neither
        # Anthropic nor OpenAI accepts them.
        assert "enable_thinking" not in kwargs
        assert "enable_thinking" not in top
        assert "thinkingConfig" not in top
        assert "generationConfig" not in top


def test_qwen_uses_enable_thinking_not_think_config():
    cfg = _cfg(base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
               model="qwen3-32b", provider="qwen", disable_thinking=True)
    kwargs, top = thinking_off_fields(cfg)
    assert top.get("enable_thinking") is False
    assert "thinkingConfig" not in top
    assert "generationConfig" not in top


def test_strip_unsupported_wire_fields_removes_cache_control(monkeypatch):
    # cache_control markers in message content and at top level are stripped
    # for every provider except Anthropic / DashScope.
    payload = {
        "messages": [
            _msg("user", [{"type": "text", "text": "hi",
                           "cache_control": {"type": "ephemeral"}}]),
        ],
        "cache_control": {"type": "ephemeral"},
    }
    for pid in ("", "openai", "deepseek", "gemini", "ollama", "vllm"):
        stripped = providers.strip_unsupported_wire_fields(payload, pid)
        assert "cache_control" not in stripped
        part = stripped["messages"][0]["content"][0]
        assert "cache_control" not in part

    kept = providers.strip_unsupported_wire_fields(payload, "anthropic")
    assert "cache_control" in kept["messages"][0]["content"][0]

    kept = providers.strip_unsupported_wire_fields(payload, "qwen")
    assert "cache_control" in kept["messages"][0]["content"][0]


def test_wire_contract_table_is_consistent():
    assert providers.cache_control_allowed("anthropic")
    assert providers.cache_control_allowed("qwen")
    assert not providers.cache_control_allowed("openai")
    assert not providers.cache_control_allowed("")
    assert providers.reasoning_fields_for("openai") == ("reasoning_effort",)
    assert "enable_thinking" in providers.reasoning_fields_for("qwen")
    assert providers.reasoning_fields_for("unknown") == ()


def test_anthropic_transport_emits_cache_control_but_not_other_fields():
    cfg = _cfg(base_url="https://api.anthropic.com/v1",
               model="claude-sonnet-4-5", provider="anthropic")
    body = transport_anthropic.build_payload(
        cfg, [_msg("system", "s"), _msg("user", "u")], 512)
    # Anthropic's own marker is present (system block).
    assert any("cache_control" in block for block in body["system"])
    # No OpenAI-only / Gemini-only / local-only keys.
    assert "reasoning_effort" not in body
    assert "enable_thinking" not in body
    assert "thinkingConfig" not in body
    assert "generationConfig" not in body


def test_gemini_transport_never_emits_cache_control_or_effort_key():
    cfg = _cfg(base_url="https://generativelanguage.googleapis.com/v1beta",
               model="gemini-2.5-pro", provider="gemini")
    body = transport_gemini.build_request(
        cfg, [_msg("user", "u")], 512, effective_effort="high")
    assert "cache_control" not in json.dumps(body)
    assert "reasoning_effort" not in body
    assert "enable_thinking" not in body
    # thinkingConfig only ever lives inside generationConfig.
    assert "thinkingConfig" in body["generationConfig"]


def test_openai_responses_transport_never_emits_cache_control():
    cfg = _cfg(base_url="https://api.openai.com/v1", model="gpt-5",
               provider="openai-responses")
    body = transport_openai.build_request(
        cfg, [_msg("user", "u")], 512, effective_effort="high")
    assert "cache_control" not in json.dumps(body)
    assert "enable_thinking" not in body
    assert "thinkingConfig" not in body
    assert "reasoning_effort" not in body
    # Responses API uses its own reasoning shape.
    assert body.get("reasoning", {}).get("effort") == "high"


def test_openai_compat_path_strips_cache_control_for_proxy(monkeypatch):
    posts = []

    def fake_post(url, headers=None, json=None, timeout=None, stream=False):
        posts.append(json or {})
        return Resp(200, {"choices": [{"message": {"content": "ok"},
                                       "finish_reason": "stop"}],
                          "usage": {}})

    monkeypatch.setattr("pedacito.llm.requests.post", fake_post)
    monkeypatch.setattr("pedacito.llm.requests.get",
                        lambda *a, **k: Resp(404))
    # A generic proxy forced into explicit cache mode must not leak cache_control.
    cfg = _cfg(base_url="https://example.com/v1", model="gpt-5",
               prompt_cache="explicit")
    LLMClient(cfg).chat([_msg("user", "x")], 20)
    sent = json.dumps(posts[0])
    assert "cache_control" not in sent


def test_reasoning_content_is_preserved_and_stripped_from_answer():
    text = "<think>private reasoning</think>the visible answer"
    assert strip_reasoning(text) == "the visible answer"
    # reasoning_content on a message is read, never merged into visible text.
    assert extract_content({"content": "", "thinking": "<think>x</think>ok"}) == "ok"


# --------------------------------------------------------------------------- #
# 3. Cache-control, telemetry normalization & tier fallbacks
# --------------------------------------------------------------------------- #
def test_context_manager_never_tags_cache_control_for_openai():
    cm = context_manager.ContextManager(_cfg(), provider_kind="")
    msgs = cm.apply_cache_breakpoints(
        [_msg("system", "s"), _msg("user", "u")], provider="openai")
    assert not any("cache_control" in m for m in msgs)
    assert "_pedacito_cache" in msgs[0]

    msgs = cm.apply_cache_breakpoints(
        [_msg("system", "s"), _msg("user", "u")], provider="anthropic")
    assert any("cache_control" in m for m in msgs)


def test_record_cache_metrics_normalizes_field_spellings():
    cm = context_manager.ContextManager(_cfg(), provider_kind="")
    for usage in (
        {"input_tokens": 100, "cached_tokens": 40},
        {"input_tokens": 100, "prompt_cache_hit_tokens": 40},
        {"input_tokens": 100, "cache_read_input_tokens": 40},
        {"input_tokens": 100,
         "prompt_tokens_details": {"cached_tokens": 40}},
    ):
        cm.record_cache_metrics(usage)
    assert cm._cache_hit_tokens == 160


def test_account_normalizes_cache_read_and_timings(monkeypatch):
    client = LLMClient(_cfg())
    for usage in (
        {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 40},
        {"prompt_tokens": 100, "completion_tokens": 10,
         "prompt_cache_hit_tokens": 40},
        {"prompt_tokens": 100, "completion_tokens": 10,
         "cache_read_input_tokens": 40},
    ):
        client._account(usage, None, 0.0, 0, "")
    assert client.stats["cached_tokens"] == 120

    # llama.cpp reports cache reuse inside `timings.cache_n`.
    client2 = LLMClient(_cfg())
    client2._account({"prompt_tokens": 100, "completion_tokens": 10},
                     {"cache_n": 40}, 0.0, 0, "")
    assert client2.stats["cached_tokens"] == 40


def test_flex_tier_only_on_openai_sync_never_batch():
    flex = CostRoutingDecision(
        selected_model="", selected_effort="", service_tier="flex",
        disable_thinking=None, use_explicit_cache=False, cache_ttl="5m",
        off_peak_active=False, flat_rate_plan=False,
        context_cliff_warning="", reason="")
    batch = replace(flex, service_tier="batch")

    openai = LLMClient(_cfg(base_url="https://api.openai.com/v1", model="gpt-5"))
    assert openai._openai_service_tier(flex) == "flex"
    assert openai._openai_service_tier(batch) == ""      # batch is async-only

    proxy = LLMClient(_cfg(base_url="https://example.com/v1", model="gpt-5"))
    assert proxy._openai_service_tier(flex) == ""        # proxy gets sync


def test_retry_after_parses_delta_and_http_date_and_clamps():
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("") is None
    assert parse_retry_after(None) is None
    # A fixed HTTP-date, parsed against a fixed now, is deterministic.
    fixed_now = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after("Wed, 01 Jan 2025 12:02:00 GMT",
                             now_utc=fixed_now) == 120.0
    # A past date yields 0.
    assert parse_retry_after("Wed, 01 Jan 2025 11:00:00 GMT",
                             now_utc=fixed_now) == 0.0
    # WP-9105.2: _retry_after preserves raw server cooldowns (>120s) without
    # clamping to 120s so long-cooldown auto-pause is reachable; a 24h sanity
    # ceiling (_MAX_COOLDOWN_SECONDS) still bounds absurd server values.
    resp = Resp(200, headers={"Retry-After": "999999"})
    assert _retry_after(resp) == 86400.0


def test_how_synthesis_route_probe_gating():
    # Native transports and hosted gateways are not probed via GET /models;
    # a local OpenAI-compatible server is.
    assert how._should_probe_local_models(
        _cfg(base_url="https://api.anthropic.com/v1", provider="anthropic")) is False
    assert how._should_probe_local_models(
        _cfg(base_url="https://generativelanguage.googleapis.com/v1beta",
             provider="gemini")) is False
    assert how._should_probe_local_models(
        _cfg(base_url="https://openrouter.ai/api/v1", provider="openrouter")) is False
    assert how._should_probe_local_models(
        _cfg(base_url="http://127.0.0.1:1234/v1", provider="lmstudio")) is True


# --------------------------------------------------------------------------- #
# 4. Cross-OS path / URI / tokenizer / sandbox-fallback contract
# --------------------------------------------------------------------------- #
def test_uri_normalization_is_platform_independent():
    assert servers.normalize_url("http://localhost:8000/v1/") == \
        "http://127.0.0.1:8000"
    assert servers.normalize_url("http://localhost:8000/api/v1") == \
        "http://127.0.0.1:8000"
    assert servers.normalize_url("http://127.0.0.1:8080/v1") == \
        "http://127.0.0.1:8080"
    # IPv6 host and port survive; brackets are stripped by urlparse hostname.
    assert servers._host("http://[::1]:11434/v1") == "::1"


def test_server_root_strips_v1_and_api_v1():
    assert servers._root("http://127.0.0.1:8000/api/v1") == \
        "http://127.0.0.1:8000"
    assert servers._root("http://127.0.0.1:8080/v1") == \
        "http://127.0.0.1:8080"
    assert servers._root("http://127.0.0.1:11434") == \
        "http://127.0.0.1:11434"


def test_image_endpoint_normalisation_is_cross_os():
    assert imagegen.images_endpoint("http://127.0.0.1:8000/v1") == \
        "http://127.0.0.1:8000/v1/images/generations"
    assert imagegen.images_endpoint("http://127.0.0.1:8000/v1/images/generations") \
        == "http://127.0.0.1:8000/v1/images/generations"


def test_tokenizer_estimate_is_deterministic():
    assert llm_mod.estimate_tokens("hello world") > 0
    assert llm_mod.CHARS_PER_TOKEN > 0
    # The same input always yields the same estimate (no OS-dependent path).
    assert llm_mod.estimate_tokens("a" * 100) == llm_mod.estimate_tokens("a" * 100)
    assert llm_mod.estimate_tokens("a" * 100) == llm_mod.estimate_tokens("b" * 100)


def test_sandbox_backend_fallback_per_os(monkeypatch):
    # The sandbox backend is chosen per-platform and degrades to "" when no
    # backend binary exists; the network-off status then reports honestly.
    # Stub every availability probe so the host's own tools (bwrap on Ubuntu,
    # the Job Object on Windows, Landlock, sandbox-exec) cannot leak in.
    monkeypatch.setattr(sandbox, "_probe", lambda backend, network: (True, ""))
    monkeypatch.setattr(sandbox_linux, "probe",
                        lambda: (False, "landlock unavailable"))
    cases = (
        ("win32", lambda n: False, True, "win_restricted"),
        ("win32", lambda n: False, False, ""),
        ("darwin", lambda n: n == "sandbox-exec", False, "seatbelt"),
        ("linux", lambda n: n == "bwrap", False, "bwrap"),
    )
    try:
        for platform, which, win_ready, expected in cases:
            sandbox.reset_linux_probe()
            monkeypatch.setattr(sandbox.sys, "platform", platform)
            monkeypatch.setattr(sandbox.shutil, "which", which)
            monkeypatch.setattr(sandbox, "_win_ready", lambda ready=win_ready: ready)
            assert sandbox.backend_name() == expected, platform
        # No backend -> honest "", never a crash.
        sandbox.reset_linux_probe()
        monkeypatch.setattr(sandbox, "_win_ready", lambda: False)
        monkeypatch.setattr(sandbox.shutil, "which", lambda n: None)
        monkeypatch.setattr(sandbox.sys, "platform", "linux")
        assert sandbox.backend_name() == ""
    finally:
        sandbox.reset_linux_probe()
