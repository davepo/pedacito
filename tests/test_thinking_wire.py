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

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.llm.thinking_wire import (
    ThinkingWirePayload,
    build_thinking_wire,
    resolve_requested_thinking_level,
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
