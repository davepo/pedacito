"""WP-8601: the 3-layer thinking capability registry & calibration probe.

Covers the four model classes (none / toggle / always_on_levels / levels), the
layer precedence (verified card > server metadata > family/provider DB >
fallback), ``clamp_level`` edge cases, Ollama ``/api/show`` parsing, model-card
serialization round-trips, and the calibration probe's suppression vs
always-on fallback (and its persistence onto the saved card). Hermetic: no
network, no live model server.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import arch_defaults, modelcard, profiler, providers, servers
from pedacito import thinking
from pedacito.config import Config


# ------------------------------------------------------------ four classes ---

def test_none_class():
    spec = thinking.resolve_thinking_spec("qwen2.5-coder-14b")
    assert spec.mode == "none"
    assert spec.levels == ()
    assert spec.default == "none"
    assert spec.supports_thinking is False
    assert spec.supports_off is False
    assert spec.dropdown_options() == ()


def test_toggle_class():
    spec = thinking.resolve_thinking_spec("qwen3-8b")
    assert spec.mode == "toggle"
    assert spec.levels == ("off", "on")
    assert spec.default == "on"
    assert spec.supports_thinking is True
    assert spec.supports_off is True
    assert spec.dropdown_options() == ("default", "off", "on")


def test_always_on_levels_class():
    spec = thinking.resolve_thinking_spec("gpt-oss-120b")
    assert spec.mode == "always_on_levels"
    assert spec.levels == ("low", "medium", "high")
    assert spec.default == "medium"
    assert spec.wire_hint == "reasoning_effort"
    assert spec.supports_thinking is True
    assert spec.supports_off is False
    assert spec.dropdown_options() == ("default", "low", "medium", "high")


def test_levels_class():
    spec = thinking.resolve_thinking_spec(
        "gemini-2.5-pro",
        base_url="https://generativelanguage.googleapis.com/v1beta")
    assert spec.mode == "levels"
    assert spec.levels == ("off", "low", "medium", "high", "xhigh")
    assert spec.default == "medium"
    assert spec.wire_hint == "gemini_thinking_config"
    assert spec.supports_off is True


# -------------------------------------------------------- 3-layer precedence ---

def _verified_card(**overrides):
    card = {
        "thinking_verified": True,
        "thinking_mode": "levels",
        "supported_thinking_levels": ["off", "low", "medium", "high", "xhigh"],
        "thinking_default": "medium",
        "thinking_wire_mechanism": "anthropic_thinking",
        "thinking_ui_hint": "",
    }
    card.update(overrides)
    return card


def test_layer_precedence_verified_card_beats_everything():
    meta = {"mode": "toggle", "levels": ["off", "on"], "default": "on",
            "wire_hint": "ollama_think"}
    spec = thinking.resolve_thinking_spec(
        "qwen3-8b", server_metadata=meta, model_card=_verified_card())
    assert spec.source == "model_card"
    assert spec.mode == "levels"
    assert spec.verified is True


def test_layer_precedence_server_metadata_beats_family_db():
    meta = {"mode": "toggle", "levels": ["off", "on"], "default": "on",
            "wire_hint": "ollama_think"}
    spec = thinking.resolve_thinking_spec("qwen3-8b", server_metadata=meta)
    assert spec.source == "server_metadata"
    assert spec.mode == "toggle"


def test_layer_precedence_raw_ollama_metadata_is_normalized():
    raw = {"thinking": {"values": [False, True], "default": True}}
    spec = thinking.resolve_thinking_spec("qwen3-8b", server_metadata=raw)
    assert spec.source == "server_metadata"
    assert spec.mode == "toggle"
    assert spec.levels == ("off", "on")


def test_layer_precedence_family_then_provider_then_fallback():
    spec = thinking.resolve_thinking_spec("qwen3-8b")
    assert spec.source == "family_db" and spec.mode == "toggle"

    spec = thinking.resolve_thinking_spec(
        "deepseek-reasoner", base_url="https://api.deepseek.com/v1")
    assert spec.source == "provider_db" and spec.mode == "toggle"

    spec = thinking.resolve_thinking_spec("totally-unknown-model")
    assert spec.source == "fallback" and spec.mode == "none"


def test_unverified_card_does_not_win():
    spec = thinking.resolve_thinking_spec(
        "qwen3-8b", model_card=_verified_card(thinking_verified=False))
    assert spec.source == "family_db"


# ------------------------------------------------------------- clamp_level ---

def _spec(mode, levels, default="on"):
    return thinking.ThinkingSpec(mode=mode, levels=levels, default=default)


def test_clamp_none_mode():
    spec = _spec("none", ())
    assert spec.clamp_level("off") == "off"
    assert spec.clamp_level("default") == "default"
    assert spec.clamp_level("high") == "off"


def test_clamp_toggle_collapses_effort_levels():
    spec = _spec("toggle", ("off", "on"), "on")
    assert spec.clamp_level("off") == "off"
    assert spec.clamp_level("on") == "on"
    assert spec.clamp_level("low") == "on"
    assert spec.clamp_level("high") == "on"
    assert spec.clamp_level("xhigh") == "on"


def test_clamp_always_on_refuses_off():
    spec = _spec("always_on_levels", ("low", "medium", "high"), "medium")
    assert spec.clamp_level("off") == "low"
    assert spec.clamp_level("on") == "medium"
    assert spec.clamp_level("high") == "high"
    assert spec.clamp_level("xhigh") == "high"       # no xhigh supported


def test_clamp_levels_and_max_level_ceiling():
    spec = _spec("levels", ("off", "low", "medium", "high", "xhigh"), "medium")
    assert spec.clamp_level("on") == "medium"
    assert spec.clamp_level("high", max_level="medium") == "medium"
    assert spec.clamp_level("low", max_level="off") == "off"
    assert spec.clamp_level("xhigh") == "xhigh"


def test_clamp_legacy_normalization():
    spec = _spec("levels", ("off", "low", "medium", "high"), "medium")
    assert spec.clamp_level("minimal") == "low"
    assert spec.clamp_level("max") == "high"          # xhigh not supported
    assert spec.clamp_level("none") == "off"
    assert spec.clamp_level("true") == "medium"       # "true" -> on -> default
    spec_xh = _spec("levels", ("off", "low", "medium", "high", "xhigh"), "medium")
    assert spec_xh.clamp_level("max") == "xhigh"


# ----------------------------------------------------- level normalization ---

def test_normalize_and_coerce_levels():
    assert thinking.normalize_level(True) == "on"
    assert thinking.normalize_level(False) == "off"
    assert thinking.normalize_level("minimal") == "low"
    assert thinking.normalize_level("max") == "xhigh"
    assert thinking.normalize_level("none") == "off"
    assert thinking.normalize_level("garbage") == "garbage"
    assert thinking.coerce_thinking_levels(["high", "off", "low"]) \
        == ("off", "low", "high")
    assert thinking.coerce_thinking_levels(["off", "off", "default", "low"]) \
        == ("off", "low")


def test_classify_levels():
    assert thinking.classify_levels(["off", "on"]) == ("toggle", ("off", "on"))
    assert thinking.classify_levels(["off", "low", "medium", "high"]) \
        == ("levels", ("off", "low", "medium", "high"))
    assert thinking.classify_levels(["low", "medium", "high"]) \
        == ("always_on_levels", ("low", "medium", "high"))
    assert thinking.classify_levels([]) == ("none", ())


def test_spec_to_dict_round_trip():
    spec = thinking.resolve_thinking_spec("gpt-oss-120b")
    clone = thinking.ThinkingSpec.from_dict(spec.to_dict())
    assert clone == spec


# ----------------------------------------------------- Ollama /api/show parse ---

def test_ollama_boolean_values():
    parsed = servers.parse_ollama_show_thinking(
        {"thinking": {"values": [False, True], "default": True}})
    assert parsed == {"mode": "toggle", "levels": ["off", "on"],
                      "default": "on", "wire_hint": "ollama_think"}


def test_ollama_string_levels():
    parsed = servers.parse_ollama_show_thinking(
        {"thinking": {"values": ["low", "medium", "high"],
                      "default": "medium"}})
    assert parsed["mode"] == "always_on_levels"
    assert parsed["levels"] == ["low", "medium", "high"]
    assert parsed["default"] == "medium"


def test_ollama_capabilities_list():
    assert servers.parse_ollama_show_thinking(
        {"capabilities": ["vision", "thinking"]})["mode"] == "toggle"
    assert servers.parse_ollama_show_thinking(
        {"capabilities": ["vision"]})["mode"] == "none"


def test_ollama_non_thinking_and_empty():
    assert servers.parse_ollama_show_thinking({"thinking": False})["mode"] == "none"
    assert servers.parse_ollama_show_thinking({"thinking": {"supported": False}}) \
        ["mode"] == "none"
    assert servers.parse_ollama_show_thinking({}) is None


# ---------------------------------------------------- family/provider DB spec ---

def test_arch_thinking_spec_overrides():
    assert arch_defaults.arch_thinking_spec("qwen2.5-coder-14b")["mode"] == "none"
    assert arch_defaults.arch_thinking_spec("qwen3-coder-30b")["mode"] == "toggle"
    assert arch_defaults.arch_thinking_spec("gemma-3-12b")["mode"] == "none"
    assert arch_defaults.arch_thinking_spec("gemma-4-12b")["mode"] == "toggle"
    assert arch_defaults.arch_thinking_spec("granite-3.2-8b")["mode"] == "toggle"
    assert arch_defaults.arch_thinking_spec("gpt-oss-120b")["mode"] \
        == "always_on_levels"
    assert arch_defaults.arch_thinking_spec("inkling-2")["mode"] \
        == "always_on_levels"
    assert arch_defaults.arch_thinking_spec("lfm3-7b")["mode"] == "toggle"
    assert arch_defaults.arch_thinking_spec("mystery-7b") is None


def test_every_arch_entry_has_thinking_spec():
    for entry in arch_defaults.ARCH_LIBRARY:
        spec = entry.get("thinking_spec")
        assert isinstance(spec, dict), entry["family"]
        assert spec["mode"] in thinking.THINKING_MODES
        assert isinstance(spec.get("levels"), tuple)
        assert spec.get("wire_hint")


def test_provider_thinking_spec():
    assert providers.provider_thinking_spec("openai", "gpt-5")["mode"] == "levels"
    assert providers.provider_thinking_spec("openai", "o3-mini")["mode"] == "levels"
    assert providers.provider_thinking_spec("openai", "gpt-4o")["mode"] == "none"
    assert providers.provider_thinking_spec("anthropic", "claude-sonnet-4-5")[
        "wire_hint"] == "anthropic_thinking"
    assert providers.provider_thinking_spec("deepseek", "deepseek-chat")[
        "mode"] == "none"
    assert providers.provider_thinking_spec("deepseek", "deepseek-reasoner")[
        "wire_hint"] == "deepseek_toggle"
    assert providers.provider_thinking_spec("moonshot", "kimi-k2")["mode"] \
        == "toggle"
    # local runtimes: defer capability, but name the server wire hint
    ollama = providers.provider_thinking_spec("ollama")
    assert ollama["mode"] == ""
    assert ollama["wire_hint"] == "ollama_think"


def test_provider_capabilities_thinking_spec_round_trip():
    caps = providers.ProviderCapabilities(
        reasoning_blocks=True,
        thinking_spec={"mode": "toggle", "levels": ["off", "on"],
                       "default": "on", "wire_hint": "deepseek_toggle"})
    rebuilt = providers.ProviderCapabilities.from_dict(caps.to_dict())
    assert rebuilt.thinking_spec == caps.thinking_spec
    assert rebuilt.reasoning_blocks is True
    # a legacy cache entry without thinking_spec still loads
    legacy = providers.ProviderCapabilities.from_dict({"reasoning_blocks": True})
    assert legacy.thinking_spec is None


# ------------------------------------------- model-card serialization round-trip

def _card(tmp_path, monkeypatch, model, **thinking_fields):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "model_cards.json")
    card = {"version": modelcard.CARD_VERSION,
            "key": f"http://127.0.0.1:11434/v1|{model}",
            "ts": time.time(), "model": model,
            "url": "http://127.0.0.1:11434/v1",
            "measured": {"overall": 0.9}, "choices": {}, "notes": [],
            "repeats": 1, "seconds": 1.0}
    card.update(thinking_fields)
    modelcard.save_card(card)
    return card


def test_model_card_round_trip(tmp_path, monkeypatch):
    _card(tmp_path, monkeypatch, "qwen3-8b",
          thinking_mode="toggle",
          supported_thinking_levels=["off", "on"],
          thinking_default="on",
          thinking_wire_mechanism="chat_template_kwargs",
          thinking_verified=True,
          thinking_ui_hint="")
    loaded = modelcard._load_all()["http://127.0.0.1:11434/v1|qwen3-8b"]
    assert loaded["thinking_mode"] == "toggle"
    assert loaded["supported_thinking_levels"] == ["off", "on"]
    assert loaded["thinking_verified"] is True
    assert loaded["thinking_wire_mechanism"] == "chat_template_kwargs"


def test_pre_v086_card_is_backwards_compatible(tmp_path, monkeypatch):
    # no thinking fields: loads fine and is skipped at Layer 3
    _card(tmp_path, monkeypatch, "old-model")
    loaded = modelcard._load_all()["http://127.0.0.1:11434/v1|old-model"]
    assert "thinking_mode" not in loaded
    spec = thinking.resolve_thinking_spec("old-model", model_card=loaded)
    assert spec.source == "fallback" and spec.mode == "none"


# ------------------------------------------------ calibration thinking probe ---

class _ProbeClient:
    """A scripted client whose `chat` emits reasoning unless disabled."""

    def __init__(self, always: bool = False):
        self.always = always
        self.last_reasoning_chars = 0
        self.seen_off: list[bool] = []

    def chat(self, messages, max_tokens, **kw):
        disabled = bool(kw.get("disable_thinking"))
        self.seen_off.append(disabled)
        if disabled and not self.always:
            self.last_reasoning_chars = 0
        else:
            self.last_reasoning_chars = 120
        return "OK"


def test_probe_verifies_suppression():
    cfg = SimpleNamespace(model="qwen3-8b", base_url="", provider="",
                          server_kind="")
    result = profiler.probe_thinking_control(_ProbeClient(always=False), cfg)
    assert result["thinking_verified"] is True
    assert result["thinking_mode"] == "toggle"
    assert result["supported_thinking_levels"] == ["off", "on"]


def test_probe_always_on_fallback():
    cfg = SimpleNamespace(model="qwen3-8b", base_url="", provider="",
                          server_kind="")
    result = profiler.probe_thinking_control(_ProbeClient(always=True), cfg)
    assert result["thinking_verified"] is True
    assert result["thinking_mode"] == "always_on_levels"
    assert result["supported_thinking_levels"] == ["low", "medium", "high"]


def test_probe_degrades_on_failure():
    class Broken:
        def chat(self, messages, max_tokens, **kw):
            raise RuntimeError("offline")

    cfg = SimpleNamespace(model="qwen3-8b", base_url="", provider="",
                          server_kind="")
    result = profiler.probe_thinking_control(Broken(), cfg)
    assert result["thinking_verified"] is False
    assert "skipped" in result["thinking_ui_hint"]


class _CalibrateClient:
    """Minimal full-suite fake client (all probes return benign answers)."""

    chars_per_token = 3.2
    stats = {"completion_tokens": 0, "seconds": 0.0}

    def __init__(self):
        self.last_reasoning_chars = 0
        self.last_finish_reason = "stop"

    def model_info(self):
        return {}

    def chat_json(self, messages, schema, max_tokens, **kw):
        return {"action": "done"}

    def chat(self, messages, max_tokens, **kw):
        return "ok"


def test_calibrate_persists_thinking_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "model_cards.json")
    probe_result = {
        "thinking_mode": "toggle",
        "supported_thinking_levels": ["off", "on"],
        "thinking_default": "on",
        "thinking_wire_mechanism": "chat_template_kwargs",
        "thinking_verified": True,
        "thinking_ui_hint": "",
    }
    monkeypatch.setattr(profiler, "probe_thinking_control",
                        lambda client, cfg, **kw: dict(probe_result))
    cfg = Config(base_url="http://127.0.0.1:11434/v1", model="qwen3-8b")
    card = modelcard.calibrate(_CalibrateClient(), cfg, verbose=False,
                               quick=True)
    assert card["thinking_mode"] == "toggle"
    assert card["supported_thinking_levels"] == ["off", "on"]
    assert card["thinking_verified"] is True
    assert card["thinking_wire_mechanism"] == "chat_template_kwargs"


def test_calibrate_skips_thinking_fields_when_probe_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "model_cards.json")

    def boom(client, cfg, **kw):
        raise RuntimeError("no server")

    monkeypatch.setattr(profiler, "probe_thinking_control", boom)
    cfg = Config(base_url="http://127.0.0.1:11434/v1", model="qwen3-8b")
    card = modelcard.calibrate(_CalibrateClient(), cfg, verbose=False,
                               quick=True)
    # the probe failure never breaks calibration; the card just omits thinking
    assert "thinking_mode" not in card
    assert card["choices"]["arch_family"] == "qwen3"


def test_qwen4_and_qwen38_resolve_multi_level_thinking_and_upgrade_unverified_cards():
    s4 = thinking.resolve_thinking_spec("Qwen4-35B-A3B-GGUF-UD-IQ4_XS")
    assert s4.mode == "levels"
    assert s4.levels == ("off", "low", "high", "xhigh")
    assert s4.wire_hint == "reasoning_effort"

    s38 = thinking.resolve_thinking_spec("Qwen3.8-27B-GSQ-RCO")
    assert s38.mode == "levels"
    assert s38.levels == ("off", "low", "medium", "xhigh")

    # An old unverified toggle card must upgrade to the richer family multi-level spec
    stale_unverified = {
        "thinking_mode": "toggle",
        "supported_thinking_levels": ["off", "on"],
        "thinking_default": "on",
        "thinking_verified": False,
        "thinking_wire_mechanism": "chat_template_kwargs",
        "thinking_ui_hint": "no reasoning observed during probe",
    }
    upgraded = thinking.resolve_thinking_spec(
        "Qwen4-35B-A3B-GGUF-UD-IQ4_XS", model_card=stale_unverified)
    assert upgraded.mode == "levels"
    assert upgraded.levels == ("off", "low", "high", "xhigh")


def test_ollama_llamacpp_proxy_stub_does_not_wipe_thinking_capability():
    stub = {
        "capabilities": ["completion", "tools", "vision"],
        "details": {"family": "llamacpp", "families": ["llamacpp"]},
        "template": "",
    }
    assert servers.parse_ollama_show_thinking(stub) is None


def test_probe_thinking_parses_llama_server_supported_levels(monkeypatch):
    class _Resp:
        def __init__(self, status_code, text="", data=None):
            self.status_code = status_code
            self.text = text
            self._data = data or {}

        def json(self):
            return self._data

    def fake_post(url, json=None, headers=None, timeout=15):
        lvl = (json or {}).get("reasoning_effort")
        if lvl == "medium":
            return _Resp(
                400,
                '{"error":{"message":"reasoning_effort \\"medium\\" is not supported by the chat template, supported levels: low, high, xhigh"}}',
            )
        return _Resp(200, "", {"choices": [{"message": {"content": "391", "reasoning_content": "17*23"}}]})

    monkeypatch.setattr(profiler.requests, "post", fake_post)
    client = _ProbeClient(always=False)
    client.check = lambda: ""
    cfg = SimpleNamespace(
        model="CustomFineTune-35B", base_url="http://127.0.0.1:11434/v1",
        provider="", server_kind="", api_key="")
    res = profiler.probe_thinking_control(client, cfg)
    assert res["thinking_verified"] is True
    assert res["thinking_mode"] == "levels"
    assert res["supported_thinking_levels"] == ["off", "low", "high", "xhigh"]
    assert res["thinking_wire_mechanism"] == "reasoning_effort"

