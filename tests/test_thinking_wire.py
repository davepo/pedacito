"""WP-8602a: focused unit tests for the cross-server / cross-provider thinking
wire adapters (`pedacito.llm.thinking_wire`).

These cover the core adapter edge cases (level resolution precedence, clamping,
per-endpoint field mapping and the centralized sanitizer) that the WP-8602b
contract matrix will exercise exhaustively through the mocked HTTP transports.
Everything is hermetic: no network, no model server.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.llm.thinking_wire import (
    ThinkingWirePayload,
    build_thinking_wire,
    build_thinking_wire_for_cfg,
    resolve_requested_thinking_level,
    resolve_thinking_summary,
    strip_unsupported_thinking_fields,
    thinking_level_is_set,
)


def _cfg(**kw):
    cfg = SimpleNamespace(
        model="qwen3-8b",
        base_url="http://127.0.0.1:11434/v1",
        provider="",
        server_kind="",
    )
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# --------------------------------------------------------------------------
# Level resolution precedence + clamping
# --------------------------------------------------------------------------

def test_resolve_precedence_per_call_overrides_config():
    cfg = SimpleNamespace(reasoning_effort="low")
    assert resolve_requested_thinking_level(cfg, thinking_level="high") == "high"
    assert resolve_requested_thinking_level(cfg, disable_thinking=True) == "off"


def test_resolve_disable_thinking_false_is_on_unless_concrete():
    cfg = SimpleNamespace(reasoning_effort="low")
    assert resolve_requested_thinking_level(cfg, disable_thinking=False) == "low"
    assert resolve_requested_thinking_level(SimpleNamespace(),
                                            disable_thinking=False) == "on"


def test_resolve_unified_and_legacy_config_fields():
    assert resolve_requested_thinking_level(
        SimpleNamespace(thinking_level="medium")) == "medium"
    assert resolve_requested_thinking_level(
        SimpleNamespace(disable_thinking=True)) == "off"
    assert resolve_requested_thinking_level(
        SimpleNamespace(reasoning_effort="high")) == "high"
    # legacy spellings fold onto canonical levels
    assert resolve_requested_thinking_level(
        SimpleNamespace(reasoning_effort="minimal")) == "low"
    assert resolve_requested_thinking_level(
        SimpleNamespace(reasoning_effort="max")) == "xhigh"
    assert resolve_requested_thinking_level(SimpleNamespace()) == "default"


def test_resolve_clamps_to_max_level():
    assert resolve_requested_thinking_level(
        SimpleNamespace(reasoning_effort="high", max_effort_level="medium")) \
        == "medium"
    assert resolve_requested_thinking_level(
        SimpleNamespace(thinking_level="xhigh", max_thinking_level="high")) \
        == "high"


def test_thinking_level_is_set():
    assert thinking_level_is_set("off")
    assert thinking_level_is_set("xhigh")
    assert not thinking_level_is_set("default")
    assert not thinking_level_is_set("")
    assert not thinking_level_is_set(None)


# --------------------------------------------------------------------------
# Per-endpoint field mapping
# --------------------------------------------------------------------------

def test_generic_unknown_model_sends_no_fields():
    wire = build_thinking_wire(_cfg(model="totally-unknown-model"), level="off")
    assert wire.effective_level == "default"
    assert wire.mechanism == "none"
    assert wire.top_level == {} and wire.chat_template_kwargs == {}
    assert not wire.sends_fields


def test_ollama_native_vs_openai_chat():
    cfg = _cfg(provider="ollama")
    native = build_thinking_wire(cfg, level="on", endpoint_kind="ollama_native")
    assert native.top_level == {"think": True}
    assert native.mechanism == "ollama_think"
    assert "chat_template_kwargs" in native.strip_fields

    compat = build_thinking_wire(cfg, level="off", endpoint_kind="openai_chat")
    assert compat.top_level == {"reasoning_effort": "none"}
    assert "think" in compat.strip_fields


def test_lemonade_toggle_and_always_on_levels():
    off = build_thinking_wire(_cfg(provider="lemonade"), level="off")
    assert off.top_level["enable_thinking"] is False
    assert off.chat_template_kwargs["enable_thinking"] is False
    assert "think" in off.strip_fields

    gptoss = build_thinking_wire(
        _cfg(provider="lemonade", model="gpt-oss-120b"), level="high")
    assert gptoss.top_level == {"reasoning_effort": "high"}
    assert gptoss.chat_template_kwargs == {}


def test_llamacpp_uses_template_kwargs_and_honest_hint():
    wire = build_thinking_wire(_cfg(provider="llamacpp"), level="off")
    assert wire.chat_template_kwargs == {"enable_thinking": False}
    assert "--reasoning off" in wire.ui_hint


def test_vllm_mlx_qwen_prompt_suffix():
    cfg = _cfg(provider="vllm", base_url="http://127.0.0.1:8000/v1",
               model="qwen3-8b")
    off = build_thinking_wire(cfg, level="off")
    assert off.chat_template_kwargs == {"enable_thinking": False}
    assert off.prompt_suffix == "/no_think"
    on = build_thinking_wire(cfg, level="on")
    assert on.chat_template_kwargs == {"enable_thinking": True}
    assert on.prompt_suffix == "/think"


def test_deepseek_variant_routing_and_thinking_object():
    route = build_thinking_wire(
        _cfg(provider="deepseek", base_url="https://api.deepseek.com/v1",
             model="deepseek-chat"), level="on")
    assert route.model_override == "deepseek-reasoner"
    assert route.top_level == {}

    route_off = build_thinking_wire(
        _cfg(provider="deepseek", base_url="https://api.deepseek.com/v1",
             model="deepseek-reasoner"), level="off")
    assert route_off.model_override == "deepseek-chat"

    # user-specified ids are never rewritten
    kept = build_thinking_wire(
        _cfg(provider="deepseek", base_url="https://api.deepseek.com/v1",
             model="deepseek-v4-pro"), level="off")
    assert kept.model_override == ""
    assert kept.top_level == {"thinking": {"type": "disabled"}}


def test_gemini_budget_vs_thinking_level():
    old = build_thinking_wire(
        _cfg(provider="gemini",
             base_url="https://generativelanguage.googleapis.com/v1beta",
             model="gemini-2.5-pro"), level="high",
        endpoint_kind="gemini_native")
    tc = old.top_level["generationConfig"]["thinkingConfig"]
    assert tc == {"thinkingBudget": 16384, "includeThoughts": True}

    new = build_thinking_wire(
        _cfg(provider="gemini",
             base_url="https://generativelanguage.googleapis.com/v1beta",
             model="gemini-3-pro"), level="high",
        endpoint_kind="gemini_native")
    assert new.top_level["generationConfig"]["thinkingConfig"] == {
        "thinkingLevel": "high"}


def test_anthropic_thinking_block():
    off = build_thinking_wire(
        _cfg(provider="anthropic", base_url="https://api.anthropic.com/v1",
             model="claude-sonnet-4-5"), level="off",
        endpoint_kind="anthropic_native")
    assert off.top_level == {"thinking": {"type": "disabled"}}

    high = build_thinking_wire(
        _cfg(provider="anthropic", base_url="https://api.anthropic.com/v1",
             model="claude-sonnet-4-5"), level="high",
        endpoint_kind="anthropic_native")
    assert high.top_level["thinking"]["type"] == "enabled"
    assert high.top_level["thinking"]["budget_tokens"] > 0


def test_openai_responses_reasoning():
    wire = build_thinking_wire(
        _cfg(provider="openai", base_url="https://api.openai.com/v1",
             model="gpt-5"), level="high", endpoint_kind="openai_responses")
    assert wire.top_level == {"reasoning": {"effort": "high"}}


def test_zai_and_moonshot_toggle_object():
    for provider in ("zai", "moonshot"):
        off = build_thinking_wire(_cfg(provider=provider), level="off")
        assert off.top_level == {"thinking": {"type": "disabled"}}


# --------------------------------------------------------------------------
# OpenRouter z-ai/glm-* reasoning_effort wire (WP-91103A)
# --------------------------------------------------------------------------

def _openrouter_glm_cfg(**kw):
    cfg = _cfg(provider="openrouter",
               base_url="https://openrouter.ai/api/v1",
               model="z-ai/glm-5.3-flash")
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def test_openrouter_glm_concrete_levels_send_reasoning_effort():
    # The family DB describes GLM as a binary toggle, which would otherwise
    # clamp every concrete level onto "on". The OpenRouter adapter runs on the
    # REQUESTED level before toggle clamping, so low/medium/high survive as a
    # top-level reasoning_effort dial (xhigh folds onto the high ceiling).
    for level, expected in (("low", "low"), ("medium", "medium"),
                            ("high", "high"), ("xhigh", "high")):
        wire = build_thinking_wire(_openrouter_glm_cfg(), level=level)
        assert wire.top_level == {"reasoning_effort": expected}
        assert wire.sends_fields
        assert wire.mechanism == "openrouter_reasoning_effort"
        assert wire.mechanism != "none"
        assert wire.effective_level == expected
        # The effort dial itself is never in the strip list.
        assert "reasoning_effort" not in wire.strip_fields


def test_openrouter_glm_toggle_and_off_spellings():
    on = build_thinking_wire(_openrouter_glm_cfg(), level="on")
    assert on.top_level == {"reasoning_effort": "medium"}
    assert on.effective_level == "medium"
    assert on.mechanism == "openrouter_reasoning_effort"

    off = build_thinking_wire(_openrouter_glm_cfg(), level="off")
    assert off.top_level == {"reasoning_effort": "none"}
    assert off.effective_level == "off"
    assert off.mechanism == "openrouter_reasoning_effort"


def test_openrouter_glm_default_or_unset_sends_nothing():
    wire = build_thinking_wire_for_cfg(_openrouter_glm_cfg())
    assert wire.mechanism == "none"
    assert wire.top_level == {}
    assert not wire.sends_fields
    assert wire.effective_level == "default"


def test_openrouter_glm_cfg_driven_level_via_for_cfg():
    cfg = _openrouter_glm_cfg(thinking_level="high", max_thinking_level="high")
    wire = build_thinking_wire_for_cfg(cfg)
    assert wire.top_level == {"reasoning_effort": "high"}
    assert wire.effective_level == "high"
    assert wire.mechanism == "openrouter_reasoning_effort"


def test_openrouter_glm_sanitizer_keeps_reasoning_effort():
    wire = build_thinking_wire(_openrouter_glm_cfg(), level="high")
    payload = {
        "model": "z-ai/glm-5.3-flash",
        "messages": [],
        "reasoning_effort": "high",
        # Generic vendor keys must still be stripped/sanitised away.
        "reasoning": "high",
        "enable_thinking": True,
        "think": True,
        "thinking": {"type": "enabled"},
        "chat_template_kwargs": {"x": 1},
        "thinking_budget": 1024,
    }
    out = strip_unsupported_thinking_fields(
        payload, allowed_keys=set(wire.top_level),
        strip_fields=wire.strip_fields)
    assert out["reasoning_effort"] == "high"
    for gone in ("reasoning", "enable_thinking", "think", "thinking",
                 "chat_template_kwargs", "thinking_budget"):
        assert gone not in out
    # Unknown vendor keys outside the GLM list are still stripped.
    out2 = strip_unsupported_thinking_fields(
        {"model": "m", "messages": [], "thinkingConfig": {"x": 1}},
        allowed_keys=set(wire.top_level), strip_fields=wire.strip_fields)
    assert "thinkingConfig" not in out2


def test_non_glm_openrouter_model_is_not_hijacked():
    # Only the z-ai/glm-* family gets the OpenRouter effort adapter; other
    # OpenRouter models keep the generic behaviour unchanged.
    for model in ("qwen/qwen3-coder", "openai/gpt-4o"):
        wire = build_thinking_wire(
            _cfg(provider="openrouter",
                 base_url="https://openrouter.ai/api/v1", model=model),
            level="high")
        assert wire.mechanism != "openrouter_reasoning_effort"


def test_zai_direct_provider_still_emits_toggle_object():
    # The direct z.ai provider keeps the thinking toggle object -- the
    # OpenRouter GLM reasoning_effort adapter never leaks into it.
    wire = build_thinking_wire(_cfg(provider="zai"), level="high")
    assert wire.top_level == {"thinking": {"type": "enabled"}}
    assert wire.mechanism == "zai_thinking"


def test_openrouter_glm_summary_matches_wire_effective_effort():
    for level in ("high", "medium", "low", "off"):
        cfg = _openrouter_glm_cfg(thinking_level=level,
                                  max_thinking_level="high")
        wire = build_thinking_wire(cfg)
        summary = resolve_thinking_summary(cfg)
        assert summary["thinking_level"] == level, level
        assert summary["thinking_effective"] == wire.effective_level, level
        assert summary["thinking_effective"] == (
            "off" if level == "off" else level), level
    # A legacy toggle "on" reports the concrete effort actually sent.
    on_cfg = _openrouter_glm_cfg(thinking_level="on",
                                 max_thinking_level="high")
    on_summary = resolve_thinking_summary(on_cfg)
    assert on_summary["thinking_level"] == "medium"
    assert on_summary["thinking_effective"] == "medium"


def test_openrouter_glm_profile_alias_summary_and_subagent(tmp_path):
    from pedacito import roles, session_ctx, subagent
    from pedacito.config import Config

    cfg = Config()
    cfg.provider = "openrouter"
    cfg.base_url = "https://openrouter.ai/api/v1"
    cfg.model = "z-ai/glm-5.3-flash"
    cfg.profiles = {
        "glm-5_3-flash": {
            "provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "model": "z-ai/glm-5.3-flash",
        },
    }
    derived = roles.derive_config(cfg, "glm-5_3-flash-high")
    assert resolve_thinking_summary(derived) == {
        "thinking_level": "high", "thinking_effective": "high"}

    parent = session_ctx.SessionContext(
        root=tmp_path, cfg=cfg, mode="interactive")
    target = subagent._spec_target(
        parent,
        subagent.SubagentSpec(
            "general", "probe", profile="glm-5_3-flash-high",
            child_id="glm_summary_child"))
    child_cfg = target.get("child_cfg")
    assert resolve_thinking_summary(child_cfg) == {
        "thinking_level": "high", "thinking_effective": "high"}
    assert subagent._thinking_event_fields(child_cfg) == {
        "thinking_level": "high", "thinking_effective": "high"}


# --------------------------------------------------------------------------
# Sanitizer
# --------------------------------------------------------------------------

def test_strip_unsupported_thinking_fields_whitelist_and_denylist():
    payload = {
        "model": "m",
        "messages": [],
        "think": True,
        "enable_thinking": False,
        "reasoning_effort": "high",
        "chat_template_kwargs": {"x": 1},
    }
    out = strip_unsupported_thinking_fields(
        payload, allowed_keys={"reasoning_effort"}, strip_fields=("think",))
    assert out == {"model": "m", "messages": [], "reasoning_effort": "high"}
    # the input is never mutated
    assert payload["think"] is True


def test_strip_unsupported_thinking_fields_keeps_allowed_and_does_not_mutate():
    payload = {"model": "m", "enable_thinking": False}
    out = strip_unsupported_thinking_fields(payload, allowed_keys={"enable_thinking"})
    assert out == payload
    assert out is not payload


def test_payload_dataclass_defaults_and_sends_fields():
    empty = ThinkingWirePayload()
    assert empty.effective_level == "default"
    assert not empty.sends_fields
    filled = ThinkingWirePayload(top_level={"reasoning_effort": "high"})
    assert filled.sends_fields
