"""WP-8602b: cross-server / cross-provider thinking-wire contract matrix.

This is the exhaustive, hermetic counterpart to the focused WP-8602a unit tests
(``test_thinking_wire.py``).  It proves, across the full product of

    endpoints (local servers + hosted providers)  x  model classes  x  levels

that the thinking wire never leaks a vendor-specific field onto an endpoint that
does not accept it, and that a strict endpoint therefore never answers HTTP 400.

Three layers of proof, all offline (the HTTP send layer is mocked):

1. **Adapter matrix** -- every endpoint x every model class x every canonical
   level, driven through ``build_thinking_wire`` with an explicit ``ThinkingSpec``
   so the model class is deterministic.  Asserts the adapter only emits keys the
   endpoint accepts, and that a *dirty* payload (every known vendor field injected)
   is sanitized clean exactly the way the transport does it.

2. **End-to-end dispatch matrix** -- every endpoint that has a real client
   dispatch, driven through ``LLMClient.chat`` with ``requests.post`` replaced by a
   strict schema validator that returns a simulated HTTP 400 on any forbidden or
   unknown key.  Asserts zero 400s and zero leaked vendor fields, for both the
   canonical ``thinking_level`` entry path and the legacy
   ``disable_thinking`` / ``reasoning_effort`` entry paths.

3. **Targeted contracts** -- ``max_thinking_level`` / ``max_effort_level`` clamping,
   dirty-payload stripping, DeepSeek variant safety, vLLM/MLX Qwen prompt-suffix
   dedup, llama.cpp ``--reasoning`` ui_hint, LM Studio ``server_toggle_only`` honest
   hint, and the Anthropic ``max_tokens > budget_tokens`` clamp on the wire path.

Coverage: 16 endpoints x 4 model classes x 7 canonical levels = 448 adapter cases,
plus 15 dispatchable endpoints x 7 levels = 105 end-to-end cases (Ollama-native has
no client HTTP dispatch and is covered at the adapter layer only).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import thinking
from pedacito import transport_anthropic as ta
from pedacito import transport_gemini as tg
from pedacito.llm import LLMClient
from pedacito.llm.thinking_wire import (
    build_thinking_wire,
    resolve_requested_thinking_level,
    strip_unsupported_thinking_fields,
)

# --------------------------------------------------------------------------
# Canonical vocabulary
# --------------------------------------------------------------------------

LEVELS = ("default", "off", "on", "low", "medium", "high", "xhigh")
MODES = ("none", "toggle", "always_on_levels", "levels")

# Every vendor-specific thinking field known across the matrix (mirrors
# ``thinking_wire._ALL_VENDOR_FIELDS``).
ALL_VENDOR = (
    "enable_thinking", "chat_template_kwargs", "think", "thinking",
    "thinking_budget", "thinkingConfig", "generationConfig",
    "preserve_thinking", "reasoning_effort", "reasoning",
)

# Plausible dummy values used to dirty a payload before sanitization.
_DIRTY_VALUE = {
    "enable_thinking": True,
    "chat_template_kwargs": {"enable_thinking": True},
    "think": True,
    "thinking": {"type": "enabled"},
    "thinking_budget": 4096,
    "thinkingConfig": {"thinkingBudget": 4096},
    "generationConfig": {"thinkingConfig": {"thinkingBudget": 4096}},
    "preserve_thinking": True,
    "reasoning_effort": "high",
    "reasoning": {"effort": "high"},
}

# A sampler table polluted with foreign vendor thinking keys (the real-world
# leak: a profile written for one runtime reused against a stricter endpoint).
DIRTY_SAMPLER = {
    "enable_thinking": True,
    "thinking_budget": 4096,
    "think": True,
    "reasoning": {"effort": "high"},
    "preserve_thinking": True,
    "chat_template_kwargs": {"enable_thinking": True, "preserve_thinking": True},
}

# The legacy effort/off path deliberately sends local servers the UNION of known
# template spellings (pinned behavior): a top-level ``think`` plus a
# ``chat_template_kwargs`` block, and ``reasoning_effort`` for effort-capable
# families. Local runtimes tolerate these; the strict wire path is the one that
# narrows to each server's exact field. The legacy e2e validator therefore admits
# this union for local endpoints while still rejecting genuinely foreign keys.
LOCAL_LEGACY_UNION = frozenset({"think", "reasoning_effort", "chat_template_kwargs"})


def _spec(mode: str) -> thinking.ThinkingSpec:
    """A deterministic capability spec for one of the four model classes."""
    if mode == "none":
        return thinking.ThinkingSpec(mode="none", levels=(), default="none",
                                     wire_hint="none")
    if mode == "toggle":
        return thinking.ThinkingSpec(mode="toggle", levels=("off", "on"),
                                     default="on", wire_hint="chat_template_kwargs")
    if mode == "always_on_levels":
        return thinking.ThinkingSpec(mode="always_on_levels",
                                     levels=("low", "medium", "high"),
                                     default="medium", wire_hint="reasoning_effort")
    if mode == "levels":
        return thinking.ThinkingSpec(mode="levels",
                                     levels=("off", "low", "medium", "high", "xhigh"),
                                     default="medium", wire_hint="reasoning_effort")
    raise AssertionError(f"unknown mode {mode!r}")


# --------------------------------------------------------------------------
# Strict per-endpoint schema table
# --------------------------------------------------------------------------

_OPENAI_STRUCT = frozenset({
    "model", "messages", "max_tokens", "max_completion_tokens", "stream",
    "temperature", "top_p", "presence_penalty", "frequency_penalty", "stop",
    "n", "response_format", "tools", "tool_choice", "stream_options",
    "service_tier", "prompt_cache_key", "seed", "user", "parallel_tool_calls",
    "store", "metadata",
    # Local-inference acceleration extensions (llama.cpp-style KV cache / n-gram
    # speculative decoding). Only ever attached to self-hosted endpoints; they
    # are legitimate request keys, not vendor thinking fields.
    "cache_prompt", "prompt_lookup_num_tokens",
})
_GEMINI_STRUCT = frozenset({
    "contents", "systemInstruction", "tools", "toolConfig", "cachedContent",
})
_ANTHROPIC_STRUCT = frozenset({
    "model", "max_tokens", "messages", "stream", "system", "tools",
    "tool_choice", "temperature",
})
_RESPONSES_STRUCT = frozenset({
    "model", "input", "stream", "max_output_tokens", "instructions",
    "previous_response_id", "prompt_cache_key", "include", "temperature",
    "tools", "tool_choice", "text",
})
_OLLAMA_NATIVE_STRUCT = frozenset({
    "model", "messages", "stream", "options", "format", "keep_alive", "tools",
})

_STRUCT_BY_TYPE = {
    "openai": _OPENAI_STRUCT,
    "gemini": _GEMINI_STRUCT,
    "anthropic": _ANTHROPIC_STRUCT,
    "responses": _RESPONSES_STRUCT,
    "ollama_native": _OLLAMA_NATIVE_STRUCT,
}


def _endpoint(key, group, struct_type, thinking_allowed, *, server_kind="",
              provider_id="", endpoint_kind="openai_chat", model="m",
              e2e=False, e2e_cfg=None, ok_body=None):
    return {
        "key": key,
        "group": group,
        "struct_type": struct_type,
        "structural": _STRUCT_BY_TYPE[struct_type],
        "thinking_allowed": frozenset(thinking_allowed),
        "forbidden": frozenset(ALL_VENDOR) - frozenset(thinking_allowed),
        "server_kind": server_kind,
        "provider_id": provider_id,
        "endpoint_kind": endpoint_kind,
        "model": model,
        "e2e": e2e,
        "e2e_cfg": e2e_cfg or {},
        "ok_body": ok_body,
    }


_OPENAI_OK = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
              "usage": {}}
_GEMINI_OK = {"candidates": [{"content": {"parts": [{"text": "ok"}]},
                              "finishReason": "STOP"}], "usageMetadata": {}}
_ANTHROPIC_OK = {"content": [{"type": "text", "text": "ok"}],
                 "stop_reason": "end_turn", "usage": {}}
_RESPONSES_OK = {"output": [{"type": "message",
                             "content": [{"type": "output_text", "text": "ok"}]}],
                 "status": "completed", "usage": {}}


# The full endpoint registry.  ``thinking_allowed`` is the set of top-level
# thinking keys the endpoint legitimately accepts; everything else in ALL_VENDOR
# is forbidden and must be stripped before dispatch.
ENDPOINTS = [
    # ---- local servers (OpenAI-compatible surface) ----
    _endpoint("lemonade", "local", "openai",
              {"enable_thinking", "reasoning_effort", "chat_template_kwargs"},
              server_kind="lemonade", model="qwen3-8b", e2e=True,
              e2e_cfg={"base_url": "http://127.0.0.1:8000/v1",
                       "provider": "lemonade", "model": "qwen3-8b"},
              ok_body=_OPENAI_OK),
    _endpoint("ollama_openai", "local", "openai", {"reasoning_effort"},
              server_kind="ollama", model="qwen3-8b", e2e=True,
              e2e_cfg={"base_url": "http://127.0.0.1:11434/v1",
                       "provider": "ollama", "model": "qwen3-8b"},
              ok_body=_OPENAI_OK),
    _endpoint("llama_cpp", "local", "openai",
              {"reasoning_effort", "chat_template_kwargs"},
              server_kind="llama-server", model="qwen3-8b", e2e=True,
              e2e_cfg={"base_url": "http://127.0.0.1:8080/v1",
                       "provider": "llamacpp", "model": "qwen3-8b"},
              ok_body=_OPENAI_OK),
    _endpoint("lmstudio", "local", "openai",
              {"reasoning_effort", "chat_template_kwargs"},
              server_kind="lmstudio", model="qwen3-8b", e2e=True,
              e2e_cfg={"base_url": "http://127.0.0.1:1234/v1",
                       "provider": "lmstudio", "model": "qwen3-8b"},
              ok_body=_OPENAI_OK),
    _endpoint("vllm", "local", "openai",
              {"reasoning_effort", "chat_template_kwargs"},
              server_kind="vllm", model="qwen3-32b", e2e=True,
              e2e_cfg={"base_url": "http://127.0.0.1:8001/v1",
                       "provider": "vllm", "model": "qwen3-32b"},
              ok_body=_OPENAI_OK),
    _endpoint("mlx_lm", "local", "openai",
              {"reasoning_effort", "chat_template_kwargs"},
              server_kind="mlx-lm", model="qwen3-32b", e2e=True,
              e2e_cfg={"base_url": "http://127.0.0.1:8002/v1",
                       "provider": "mlx", "model": "qwen3-32b"},
              ok_body=_OPENAI_OK),
    # ---- Ollama native (/api/chat and /api/generate share the `think` field) ----
    _endpoint("ollama_native", "local", "ollama_native", {"think"},
              server_kind="ollama", endpoint_kind="ollama_native",
              model="qwen3-8b", e2e=False, ok_body=None),
    # ---- hosted providers ----
    _endpoint("gemini_native", "hosted", "gemini", {"generationConfig"},
              provider_id="gemini", endpoint_kind="gemini_native",
              model="gemini-2.5-flash", e2e=True,
              e2e_cfg={"base_url": "https://generativelanguage.googleapis.com/v1beta",
                       "provider": "gemini", "model": "gemini-2.5-flash"},
              ok_body=_GEMINI_OK),
    _endpoint("deepseek", "hosted", "openai", {"thinking"},
              provider_id="deepseek", model="deepseek-v4-pro", e2e=True,
              e2e_cfg={"base_url": "https://api.deepseek.com/v1",
                       "provider": "deepseek", "model": "deepseek-v4-pro"},
              ok_body=_OPENAI_OK),
    _endpoint("qwen_dashscope", "hosted", "openai",
              {"enable_thinking", "thinking_budget"},
              provider_id="qwen", model="qwen3-max", e2e=True,
              e2e_cfg={"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                       "provider": "qwen", "model": "qwen3-max"},
              ok_body=_OPENAI_OK),
    _endpoint("zai_glm", "hosted", "openai", {"thinking"},
              provider_id="zai", model="glm-4.6", e2e=True,
              e2e_cfg={"base_url": "https://api.z.ai/api/paas/v4",
                       "provider": "zai", "model": "glm-4.6"},
              ok_body=_OPENAI_OK),
    _endpoint("moonshot_kimi", "hosted", "openai", {"thinking"},
              provider_id="moonshot", model="kimi-k2", e2e=True,
              e2e_cfg={"base_url": "https://api.moonshot.cn/v1",
                       "provider": "moonshot", "model": "kimi-k2"},
              ok_body=_OPENAI_OK),
    _endpoint("openai_chat", "hosted", "openai", {"reasoning_effort"},
              provider_id="openai", model="o3", e2e=True,
              e2e_cfg={"base_url": "https://api.openai.com/v1",
                       "provider": "openai", "model": "o3"},
              ok_body=_OPENAI_OK),
    _endpoint("openai_responses", "hosted", "responses", {"reasoning"},
              provider_id="openai", endpoint_kind="openai_responses",
              model="o3", e2e=True,
              e2e_cfg={"base_url": "https://api.openai.com/v1",
                       "provider": "openai", "model": "o3",
                       "openai_responses": True},
              ok_body=_RESPONSES_OK),
    _endpoint("anthropic_native", "hosted", "anthropic", {"thinking"},
              provider_id="anthropic", endpoint_kind="anthropic_native",
              model="claude-sonnet-4-5", e2e=True,
              e2e_cfg={"base_url": "https://api.anthropic.com/v1",
                       "provider": "anthropic", "model": "claude-sonnet-4-5"},
              ok_body=_ANTHROPIC_OK),
    # ---- generic OpenAI-compatible proxy (unknown provider / custom server) ----
    _endpoint("generic_proxy", "hosted", "openai",
              {"reasoning_effort", "chat_template_kwargs"},
              provider_id="generic", server_kind="custom", model="some-model",
              e2e=True,
              e2e_cfg={"base_url": "https://proxy.example.com/v1",
                       "provider": "", "model": "qwen3-8b"},
              ok_body=_OPENAI_OK),
]

E2E_ENDPOINTS = [e for e in ENDPOINTS if e["e2e"]]
OPENAI_COMPAT_E2E = [e for e in E2E_ENDPOINTS if e["struct_type"] == "openai"]


def _base_payload(ep) -> dict:
    """A minimal structural request body for the endpoint's native shape."""
    t = ep["struct_type"]
    if t == "gemini":
        return {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
    if t == "responses":
        return {"model": ep["model"],
                "input": [{"role": "user", "content": "hi"}], "stream": False}
    if t == "anthropic":
        return {"model": ep["model"], "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}], "stream": False}
    if t == "ollama_native":
        # Ollama's native body caps output via options.num_predict, not a
        # top-level max_tokens key.
        return {"model": ep["model"],
                "messages": [{"role": "user", "content": "hi"}], "stream": False}
    # openai
    return {"model": ep["model"],
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 64, "stream": False}


def _validate(ep, payload: dict) -> list[str]:
    """Strict schema check: any forbidden or unknown top-level key is a 400."""
    allowed = ep["structural"] | ep["thinking_allowed"]
    violations = []
    for key in payload:
        if key in ep["forbidden"]:
            violations.append(f"forbidden key {key!r}")
        elif key not in allowed:
            violations.append(f"unknown key {key!r}")
    return violations


def _apply_wire_and_strip(ep, wire, base: dict) -> dict:
    """Merge a wire plan into ``base`` and sanitize exactly as the transport does."""
    payload = dict(base)
    if wire.chat_template_kwargs:
        current = payload.get("chat_template_kwargs")
        merged = dict(current) if isinstance(current, dict) else {}
        merged.update(wire.chat_template_kwargs)
        payload["chat_template_kwargs"] = merged
    payload.update(wire.top_level)
    if wire.model_override and "model" in ep["structural"]:
        payload["model"] = wire.model_override
    allowed = set(wire.top_level)
    if wire.chat_template_kwargs:
        allowed.add("chat_template_kwargs")
    return strip_unsupported_thinking_fields(
        payload, allowed_keys=allowed, strip_fields=wire.strip_fields)


# --------------------------------------------------------------------------
# Layer 1: adapter matrix (endpoint x class x level)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("ep", ENDPOINTS, ids=lambda e: e["key"])
def test_adapter_matrix_no_vendor_leak(ep):
    cfg = SimpleNamespace(model=ep["model"])
    for mode in MODES:
        spec = _spec(mode)
        for level in LEVELS:
            wire = build_thinking_wire(
                cfg, level=level, spec=spec, server_kind=ep["server_kind"],
                endpoint_kind=ep["endpoint_kind"], provider_id=ep["provider_id"])

            # (a) The adapter itself must only emit keys this endpoint accepts.
            assert set(wire.top_level) <= ep["thinking_allowed"], (
                f"{ep['key']}/{mode}/{level}: adapter emitted foreign keys "
                f"{set(wire.top_level) - ep['thinking_allowed']}")
            if wire.chat_template_kwargs:
                assert "chat_template_kwargs" in ep["thinking_allowed"], (
                    f"{ep['key']}/{mode}/{level}: kwargs not accepted by endpoint")

            # (b) A dirty payload carrying EVERY vendor field must sanitize clean.
            base = _base_payload(ep)
            for key in ALL_VENDOR:
                base[key] = _DIRTY_VALUE[key]
            clean = _apply_wire_and_strip(ep, wire, base)
            violations = _validate(ep, clean)
            assert not violations, (
                f"{ep['key']}/{mode}/{level}: leaked {violations} in {sorted(clean)}")

            # (c) Clamping: the effective level is the spec-clamped requested level
            #     (DeepSeek classic variant routing is the one documented exception and
            #     is not exercised here because the model id is a non-classic variant).
            requested = resolve_requested_thinking_level(cfg, thinking_level=level)
            assert wire.effective_level in ("default", spec.clamp_level(requested))


def test_matrix_dimensions():
    # Ground the reported coverage counts in the registry itself.
    assert len(ENDPOINTS) == 16
    assert len(MODES) == 4
    assert len(LEVELS) == 7
    assert len(E2E_ENDPOINTS) == 15
    local = [e for e in ENDPOINTS if e["group"] == "local"]
    hosted = [e for e in ENDPOINTS if e["group"] == "hosted"]
    assert len(local) == 7 and len(hosted) == 9


# --------------------------------------------------------------------------
# Layer 2: end-to-end dispatch through a strict mocked HTTP send layer
# --------------------------------------------------------------------------

class _Resp:
    """Minimal requests.Response double parsed as buffered JSON."""

    def __init__(self, status=200, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text or (json.dumps(body) if body is not None else "")
        self.headers = {"content-type": "application/json"}
        self.encoding = "utf-8"

    def json(self):
        return self._body

    def iter_lines(self, decode_unicode=False):
        return iter([])

    def close(self):
        pass


def _e2e_cfg(ep):
    cfg = config_mod.Config()
    for key, value in ep["e2e_cfg"].items():
        setattr(cfg, key, value)
    return cfg


def _strict_post(ep, captured):
    def post(url, **kw):
        payload = kw.get("json")
        captured.append(payload)
        violations = _validate(ep, payload)
        if violations:
            return _Resp(400, text="; ".join(violations))
        return _Resp(200, body=ep["ok_body"])
    return post


@pytest.mark.parametrize("ep", E2E_ENDPOINTS, ids=lambda e: e["key"])
def test_e2e_thinking_level_no_400_no_leak(ep, monkeypatch):
    for level in LEVELS:
        cfg = _e2e_cfg(ep)
        cfg.sampler = dict(DIRTY_SAMPLER)
        captured = []
        monkeypatch.setattr("pedacito.llm.requests.post", _strict_post(ep, captured))

        text = LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 64,
                                   thinking_level=level, stream=False)

        assert text == "ok", f"{ep['key']}/{level}"
        assert captured, f"{ep['key']}/{level}: no request was dispatched"
        for payload in captured:
            assert not _validate(ep, payload), (
                f"{ep['key']}/{level}: dispatched payload violated schema: "
                f"{_validate(ep, payload)}")


_LEGACY_CASES = [
    ("disable_thinking", True),
    ("disable_thinking", False),
    ("reasoning_effort", "high"),
    ("reasoning_effort", "off"),
    ("reasoning_effort", "default"),
]


@pytest.mark.parametrize("ep", OPENAI_COMPAT_E2E, ids=lambda e: e["key"])
def test_e2e_legacy_path_no_400_no_leak(ep, monkeypatch):
    # No canonical thinking_level: exercise the legacy effort/off entry path and
    # prove the WP-8602b legacy strip keeps foreign sampler keys off the wire.
    lep = dict(ep)
    if ep["group"] == "local":
        lep["thinking_allowed"] = ep["thinking_allowed"] | LOCAL_LEGACY_UNION
        lep["forbidden"] = frozenset(ALL_VENDOR) - lep["thinking_allowed"]
    for field, value in _LEGACY_CASES:
        cfg = _e2e_cfg(ep)
        cfg.sampler = dict(DIRTY_SAMPLER)
        setattr(cfg, field, value)
        captured = []
        monkeypatch.setattr("pedacito.llm.requests.post", _strict_post(lep, captured))

        text = LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 64,
                                   stream=False)

        assert text == "ok", f"{ep['key']}/legacy {field}={value}"
        assert captured, f"{ep['key']}/legacy {field}={value}"
        for payload in captured:
            assert not _validate(lep, payload), (
                f"{ep['key']}/legacy {field}={value}: "
                f"{_validate(lep, payload)}")


# --------------------------------------------------------------------------
# Layer 3: clamping (max_thinking_level / max_effort_level)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("cap_field", ["max_thinking_level", "max_effort_level"])
@pytest.mark.parametrize("cap,requested,expected", [
    ("low", "high", "low"),
    ("medium", "xhigh", "medium"),
    ("off", "on", "off"),
    ("high", "medium", "medium"),     # below the ceiling: unchanged
])
def test_max_level_clamps_resolver(cap_field, cap, requested, expected):
    cfg = SimpleNamespace(**{cap_field: cap})
    assert resolve_requested_thinking_level(
        cfg, thinking_level=requested) == expected


def test_strictest_of_two_caps_wins():
    cfg = SimpleNamespace(max_thinking_level="high", max_effort_level="low")
    assert resolve_requested_thinking_level(cfg, thinking_level="xhigh") == "low"
    cfg = SimpleNamespace(max_thinking_level="medium", max_effort_level="high")
    assert resolve_requested_thinking_level(cfg, thinking_level="xhigh") == "medium"


def test_wire_effective_level_respects_cap():
    spec = _spec("levels")
    cfg = SimpleNamespace(model="gemini-2.5-flash", max_thinking_level="medium")
    wire = build_thinking_wire(cfg, level="xhigh", spec=spec,
                               provider_id="gemini", endpoint_kind="gemini_native")
    assert wire.effective_level == "medium"
    tc = wire.top_level["generationConfig"]["thinkingConfig"]
    assert tc["thinkingBudget"] == 8192      # medium budget, not xhigh's 24576


def test_always_on_levels_never_off_and_toggle_folds_levels():
    always = _spec("always_on_levels")
    assert always.clamp_level("off") == "low"
    toggle = _spec("toggle")
    for lvl in ("low", "medium", "high", "xhigh"):
        assert toggle.clamp_level(lvl) == "on"
    levels = _spec("levels")
    assert levels.clamp_level("on") == "medium"   # concrete default


# --------------------------------------------------------------------------
# Layer 3: dirty-payload stripping (sanitizer contract)
# --------------------------------------------------------------------------

def test_strip_removes_foreign_vendor_fields_and_keeps_allowed():
    payload = {k: _DIRTY_VALUE[k] for k in ALL_VENDOR}
    payload["model"] = "m"
    clean = strip_unsupported_thinking_fields(
        payload, allowed_keys={"reasoning_effort"})
    assert clean == {"model": "m", "reasoning_effort": "high"}


def test_strip_fields_denylist_wins_over_allowed():
    payload = {"reasoning_effort": "high", "think": True, "model": "m"}
    clean = strip_unsupported_thinking_fields(
        payload, allowed_keys={"reasoning_effort"}, strip_fields=("reasoning_effort",))
    assert clean == {"model": "m"}


def test_strip_never_mutates_input():
    payload = {k: _DIRTY_VALUE[k] for k in ALL_VENDOR}
    snapshot = json.dumps(payload, sort_keys=True)
    strip_unsupported_thinking_fields(payload, allowed_keys=set())
    assert json.dumps(payload, sort_keys=True) == snapshot


def test_strip_empty_allowed_removes_all_vendor_fields():
    payload = {k: _DIRTY_VALUE[k] for k in ALL_VENDOR}
    payload["messages"] = []
    clean = strip_unsupported_thinking_fields(payload, allowed_keys=set())
    assert clean == {"messages": []}


# --------------------------------------------------------------------------
# Layer 3: DeepSeek variant safety
# --------------------------------------------------------------------------

@pytest.mark.parametrize("model,level,expected_override", [
    ("deepseek-chat", "on", "deepseek-reasoner"),
    ("deepseek-reasoner", "off", "deepseek-chat"),
    ("deepseek-chat", "off", ""),
    ("deepseek-reasoner", "on", ""),
])
def test_deepseek_classic_variant_routing(model, level, expected_override):
    cfg = SimpleNamespace(model=model)
    wire = build_thinking_wire(cfg, level=level, spec=_spec("toggle"),
                               provider_id="deepseek")
    assert wire.model_override == expected_override


@pytest.mark.parametrize("model", ["deepseek-v4-pro", "deepseek-flash",
                                   "deepseek-v3.2", "deepseek-reasoner-v2"])
@pytest.mark.parametrize("level", ["off", "on", "high"])
def test_deepseek_user_variants_never_rewritten(model, level):
    cfg = SimpleNamespace(model=model)
    wire = build_thinking_wire(cfg, level=level, spec=_spec("toggle"),
                               provider_id="deepseek")
    assert wire.model_override == "", f"{model} was rewritten"


# --------------------------------------------------------------------------
# Layer 3: vLLM / MLX Qwen prompt-suffix fallback + dedup
# --------------------------------------------------------------------------

@pytest.mark.parametrize("server_kind", ["vllm", "mlx-lm"])
@pytest.mark.parametrize("level,suffix", [("off", "/no_think"), ("on", "/think")])
def test_vllm_mlx_qwen_suffix(server_kind, level, suffix):
    cfg = SimpleNamespace(model="qwen3-32b")
    wire = build_thinking_wire(cfg, level=level, spec=_spec("toggle"),
                               server_kind=server_kind)
    assert wire.prompt_suffix == suffix


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh"])
def test_vllm_mlx_levels_use_effort_not_suffix(level):
    cfg = SimpleNamespace(model="qwen3-32b")
    wire = build_thinking_wire(cfg, level=level, spec=_spec("levels"),
                               server_kind="vllm")
    assert wire.prompt_suffix == ""
    assert wire.top_level.get("reasoning_effort") in ("low", "medium", "high")


def test_suffix_not_duplicated_across_repeated_calls(monkeypatch):
    ep = next(e for e in ENDPOINTS if e["key"] == "vllm")
    cfg = _e2e_cfg(ep)
    captured = []
    monkeypatch.setattr("pedacito.llm.requests.post", _strict_post(ep, captured))
    client = LLMClient(cfg)
    messages = [{"role": "user", "content": "solve"}]
    for _ in range(3):
        client.chat(messages, 64, thinking_level="off", stream=False)
    assert len(captured) == 3
    for payload in captured:
        last = payload["messages"][-1]["content"]
        assert last.count("/no_think") == 1, f"suffix duplicated: {last!r}"
    # The caller's message list is never mutated.
    assert messages == [{"role": "user", "content": "solve"}]


# --------------------------------------------------------------------------
# Layer 3: llama.cpp ui_hint and LM Studio server_toggle_only honest hint
# --------------------------------------------------------------------------

@pytest.mark.parametrize("level,needle", [("off", "--reasoning off"),
                                          ("on", "--reasoning on")])
def test_llamacpp_reasoning_ui_hint(level, needle):
    cfg = SimpleNamespace(model="qwen3-8b")
    wire = build_thinking_wire(cfg, level=level, spec=_spec("toggle"),
                               server_kind="llama-server")
    assert needle in wire.ui_hint


def test_lmstudio_server_toggle_only_honest_hint():
    spec = thinking.ThinkingSpec(mode="toggle", levels=("off", "on"),
                                 default="on", wire_hint="server_toggle_only")
    cfg = SimpleNamespace(model="some-model")
    wire = build_thinking_wire(cfg, level="on", spec=spec, server_kind="lmstudio")
    assert wire.mechanism == "server_toggle_only"
    assert wire.ui_hint and "LM Studio" in wire.ui_hint
    assert not wire.top_level and not wire.chat_template_kwargs


# --------------------------------------------------------------------------
# Layer 3: Anthropic max_tokens > budget_tokens clamp on the wire path
# --------------------------------------------------------------------------

@pytest.mark.parametrize("level", ["on", "low", "medium", "high", "xhigh"])
def test_anthropic_wire_clamps_max_tokens_above_budget(level):
    cfg = SimpleNamespace(model="claude-sonnet-4-5",
                          base_url="https://api.anthropic.com/v1",
                          provider="anthropic", thinking_level=level)
    body = ta.build_payload(cfg, [{"role": "user", "content": "hi"}], 256,
                            thinking_level=level)
    thinking_block = body.get("thinking")
    assert thinking_block and thinking_block["type"] == "enabled"
    assert body["max_tokens"] > thinking_block["budget_tokens"], (
        f"wire {level}: max_tokens {body['max_tokens']} must exceed budget "
        f"{thinking_block['budget_tokens']} (Anthropic 400 otherwise)")


def test_anthropic_legacy_clamp_still_applies():
    cfg = SimpleNamespace(model="claude-sonnet-4-5",
                          base_url="https://api.anthropic.com/v1",
                          provider="anthropic", reasoning_effort="high")
    body = ta.build_payload(cfg, [{"role": "user", "content": "hi"}], 100,
                            effective_effort="high")
    assert body["max_tokens"] > body["thinking"]["budget_tokens"]


def test_anthropic_off_has_no_thinking_block_and_keeps_temperature():
    cfg = SimpleNamespace(model="claude-sonnet-4-5",
                          base_url="https://api.anthropic.com/v1",
                          provider="anthropic", thinking_level="off")
    body = ta.build_payload(cfg, [{"role": "user", "content": "hi"}], 100,
                            thinking_level="off", temperature=0.7)
    assert body["thinking"] == {"type": "disabled"}
    assert body["max_tokens"] == 100


# --------------------------------------------------------------------------
# Layer 3: Gemini modern (thinkingLevel) vs older (thinkingBudget)
# --------------------------------------------------------------------------

def test_gemini_modern_uses_thinking_level():
    cfg = SimpleNamespace(model="gemini-3-pro")
    wire = build_thinking_wire(cfg, level="high", spec=_spec("levels"),
                               provider_id="gemini", endpoint_kind="gemini_native")
    tc = wire.top_level["generationConfig"]["thinkingConfig"]
    assert tc == {"thinkingLevel": "high"}


def test_gemini_older_uses_thinking_budget_and_off_is_zero():
    cfg = SimpleNamespace(model="gemini-2.5-flash")
    high = build_thinking_wire(cfg, level="high", spec=_spec("levels"),
                               provider_id="gemini", endpoint_kind="gemini_native")
    assert high.top_level["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": 16384, "includeThoughts": True}
    off = build_thinking_wire(cfg, level="off", spec=_spec("levels"),
                              provider_id="gemini", endpoint_kind="gemini_native")
    assert off.top_level["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": 0}


def test_gemini_native_request_carries_only_allowed_keys():
    cfg = SimpleNamespace(model="gemini-2.5-flash",
                          base_url="https://generativelanguage.googleapis.com/v1beta",
                          provider="gemini", thinking_level="high")
    body = tg.build_request(cfg, [{"role": "user", "content": "hi"}], 1024,
                            thinking_level="high")
    ep = next(e for e in ENDPOINTS if e["key"] == "gemini_native")
    assert not _validate(ep, body)
    assert body["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 16384


# --------------------------------------------------------------------------
# Layer 3: Ollama field mapping (native `think`, OpenAI-compat reasoning_effort)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("level,think", [
    ("off", False), ("on", True), ("low", "low"),
    ("medium", "medium"), ("high", "high"), ("xhigh", "high"),
])
def test_ollama_native_think_field(level, think):
    # A levels spec whose default is "on" makes the clamp identity on concrete
    # levels, so this isolates the raw `think` field mapping.
    spec = thinking.ThinkingSpec(mode="levels", default="on",
                                 levels=("off", "on", "low", "medium", "high", "xhigh"))
    cfg = SimpleNamespace(model="qwen3-8b")
    wire = build_thinking_wire(cfg, level=level, spec=spec,
                               server_kind="ollama", endpoint_kind="ollama_native")
    assert wire.top_level == {"think": think}


@pytest.mark.parametrize("level,effort", [
    ("off", "none"), ("low", "low"), ("medium", "medium"),
    ("high", "high"), ("xhigh", "high"),
])
def test_ollama_openai_reasoning_effort(level, effort):
    cfg = SimpleNamespace(model="qwen3-8b")
    wire = build_thinking_wire(cfg, level=level, spec=_spec("levels"),
                               server_kind="ollama", endpoint_kind="openai_chat")
    assert wire.top_level == {"reasoning_effort": effort}


def test_ollama_openai_on_sends_no_field():
    cfg = SimpleNamespace(model="qwen3-8b")
    wire = build_thinking_wire(cfg, level="on", spec=_spec("toggle"),
                               server_kind="ollama", endpoint_kind="openai_chat")
    assert wire.top_level == {}
