"""WP-9006: single EndpointProfile resolution, the data-driven architecture
library, unified auto-config + two-tier calibration, and the KV-cache /
compaction / thinking-wire fixes.

Hermetic: scripted clients, monkeypatched card storage and hardware readers,
no network and no real model server. Covers the NEW behaviour only -- the
existing calibration / budget / profiler suites keep their own pins green.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import inference_opt, kv_persist, kvcache  # noqa: E402
from pedacito import modelcard, profiler, roles  # noqa: E402
from pedacito import servers as servers_mod  # noqa: E402
from pedacito.config import budgets  # noqa: E402
from pedacito.config.schema import Config  # noqa: E402
from pedacito.context_manager import ContextManager  # noqa: E402
from pedacito.llm.transports.local import _LocalTransportMixin  # noqa: E402
from test_features_misc import Model  # noqa: E402  (scripted calibration client)

LOCAL = "http://127.0.0.1:8080/v1"
HOSTED = "https://api.deepseek.com/v1"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated model-card storage (never the real user's cards)."""
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _cfg(model="test-model", url=LOCAL, **kw):
    cfg = Config()
    cfg.base_url = url
    cfg.model = model
    cfg.vram_gb = 24
    cfg.sources = {}
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _save_card(cfg, *, measured=None, choices=None, fingerprint=None, tier=None):
    card = {"version": modelcard.CARD_VERSION, "key": modelcard.card_key(cfg),
            "ts": time.time(), "model": cfg.model, "url": cfg.base_url,
            "measured": measured or {}, "choices": choices or {},
            "notes": [], "repeats": 1, "seconds": 1.0}
    if fingerprint is not None:
        card["fingerprint"] = fingerprint
    if tier is not None:
        card["tier"] = tier
    modelcard.save_card(card)
    return card


class _FakeMicroClient:
    """A scripted client for the Tier-0 micro-probe.

    ``complete_once`` is called three times (tokenizer ratio, prefill/decode
    speed, KV second turn); each sets the timing attributes ``_micro_timing``
    reads. ``kv`` selects the second-turn prefix behaviour: "hit" processes
    only the new suffix, "miss" reprocesses the whole prefix, "unknown"
    exposes neither server timings nor a time-to-first-token.
    """

    def __init__(self, *, kv="hit", broken=False, native_ok=True):
        self.kv = kv
        self.broken = broken
        self.calls = 0
        self.chars_per_token = 3.5
        self.native_override = None
        self._native_ok = native_ok
        self.last_timings = {}
        self.prompt_tokens = self.completion_tokens = 0
        self.elapsed_s = self.request_started_at = self.first_token_at = 0.0
        self.stream_tok_per_s = 0.0
        self.last_reasoning_chars = 0
        self.last_finish_reason = "stop"

    def model_info(self):
        if self.broken:
            raise RuntimeError("offline")
        return {"size_bytes": 5_000_000_000, "context_length": 32768,
                "digest": "sha256:abc", "quantization": "Q4_K_M",
                "architecture": "qwen3"}

    def timing_record(self):
        return None

    def _set(self, prompt_n, predicted_n, ttft, prefill, decode):
        self.last_timings = {"prompt_n": prompt_n, "predicted_n": predicted_n,
                             "prompt_per_second": prefill,
                             "predicted_per_second": decode}
        self.prompt_tokens, self.completion_tokens = prompt_n, predicted_n
        self.request_started_at, self.first_token_at = 100.0, 100.0 + ttft
        self.elapsed_s = ttft + predicted_n / max(decode, 1)
        self.stream_tok_per_s = decode

    def complete_once(self, messages, max_tokens, stream=False,
                      disable_thinking=True):
        if self.broken:
            raise RuntimeError("offline")
        self.calls += 1
        if self.calls == 1:                       # tokenizer ratio probe
            self._set(120, 2, 0.2, 600.0, 40.0)
            return "OK"
        if self.calls == 2:                       # prefill / decode probe
            self._set(900, 60, 1.5, 600.0, 40.0)
            return "A scheduler module."
        if self.kv == "hit":                      # warm slot: only the suffix
            self._set(20, 2, 0.05, 600.0, 40.0)
        elif self.kv == "miss":                   # cold slot: whole prefix
            self._set(900, 2, 1.5, 600.0, 40.0)
        else:                                     # unknown: no evidence
            self.last_timings = {}
            self.prompt_tokens = self.completion_tokens = 0
            self.request_started_at = self.first_token_at = 0.0
            self.elapsed_s = self.stream_tok_per_s = 0.0
        return "OK"

    def chat(self, messages, max_tokens=100, stream=False,
             disable_thinking=True):
        if self.broken:
            raise RuntimeError("offline")
        return "OK"

    def chat_json(self, msgs, schema, budget, disable_thinking=True):
        if self.broken:
            raise RuntimeError("offline")
        return {"action": "read", "path": "src/scheduler.py",
                "start": 82, "end": 90}


_GOOD = {"tool_choice": 1.0, "json_ok": 1.0, "edit_format": 1.0,
         "instructions": 1.0, "honesty": 1.0, "continuation": 1.0}


# ------------------------------------------------- choose(): needle honesty
def test_quick_card_scores_only_the_arms_it_measured():
    good = dict(_GOOD, needle_probed=False)
    ch = modelcard.choose(good, hosted=False)
    assert good["overall"] == 1.0 and ch["prompt_pack"] == "full"
    weak = {"tool_choice": 0.4, "json_ok": 0.5, "edit_format": 0.3,
            "instructions": 0.5, "honesty": 0.5, "needle_probed": False}
    ch = modelcard.choose(weak, hosted=False)
    # No fake needle credit: (2*.4+.5+2*.3+.5+.5)/7 = 0.41, not inflated.
    assert weak["overall"] < 0.5 and ch["prompt_pack"] == "tiny"


def test_legacy_eight_arm_formula_when_needle_probed_absent():
    measured = dict(_GOOD, needle=1.0)
    modelcard.choose(measured, hosted=False)
    assert measured["overall"] == 1.0
    # An absent needle still counts as 0 in the legacy 8-arm denominator.
    partial = dict(_GOOD)
    modelcard.choose(partial, hosted=False)
    assert partial["overall"] == round(7 / 8, 2)


# ------------------------------------------------- choose(): thinking verdict
def test_thinking_off_split_records_level_and_legacy_flag():
    measured = dict(_GOOD, thinking_on_ok=0.0, thinking_off_ok=1.0)
    ch = modelcard.choose(measured, hosted=False)
    assert ch["thinking_level"] == "off" and ch["disable_thinking"] is True


def test_thinking_on_mirror_split_records_on():
    measured = dict(_GOOD, thinking_on_ok=1.0, thinking_off_ok=0.0)
    ch = modelcard.choose(measured, hosted=False)
    assert ch["thinking_level"] == "on"
    assert "disable_thinking" not in ch


def test_no_decisive_thinking_split_leaves_setting_alone():
    ch = modelcard.choose(dict(_GOOD), hosted=False)
    assert "thinking_level" not in ch and "disable_thinking" not in ch


# ------------------------------------------------- choose(): execution mode
def test_grammar_only_card_is_two_phase_even_hosted():
    # No native evidence -> grammar-only -> the interleaved engine has no
    # grammar fallback, so two_phase wins even on a hosted band.
    assert modelcard.choose(dict(_GOOD), hosted=True)["execution_mode"] \
        == "two_phase"
    assert modelcard.choose(dict(_GOOD), hosted=False)["execution_mode"] \
        == "two_phase"


def test_native_strong_card_is_interleaved():
    measured = dict(_GOOD, tool_choice_native=1.0, json_ok_native=1.0,
                    prefer_native_tools=True)
    assert modelcard.choose(measured, hosted=False)["execution_mode"] \
        == "interleaved"
    assert modelcard.choose(measured, hosted=True)["execution_mode"] \
        == "interleaved"


def test_weak_native_channel_stays_two_phase():
    measured = dict(_GOOD, tool_choice_native=0.5, json_ok_native=1.0,
                    prefer_native_tools=True)
    ch = modelcard.choose(measured, hosted=False)
    assert ch["tool_mode"] == "grammar" and ch["execution_mode"] == "two_phase"


# ------------------------------------------------- apply(): card fills
def test_apply_fills_thinking_level_from_card(home):
    cfg = _cfg()
    _save_card(cfg, choices={"thinking_level": "off", "temperature": 0.3})
    modelcard.apply(cfg)
    assert cfg.thinking_level == "off"
    assert cfg.sources["thinking_level"] == "model card"


def test_apply_execution_mode_band_gate(home):
    # A large local band (15b-39b) may interleave on a native card.
    big = _cfg(model_params_b=30)
    _save_card(big, choices={"execution_mode": "interleaved",
                             "temperature": 0.3})
    modelcard.apply(big)
    assert big.execution_mode == "interleaved"
    # A small band (<=14b) stays on the two_phase ladder (default untouched).
    small = _cfg(model_params_b=8)
    modelcard.apply(small)
    assert small.execution_mode == "auto"
    assert "execution_mode" not in small.sources


def test_apply_two_phase_fills_regardless_of_band(home):
    cfg = _cfg(model_params_b=8)
    _save_card(cfg, choices={"execution_mode": "two_phase",
                             "temperature": 0.3})
    modelcard.apply(cfg)
    assert cfg.execution_mode == "two_phase"


def test_apply_execution_mode_explicit_wins(home):
    cfg = _cfg(model_params_b=30)
    cfg.sources = {"execution_mode": "--execution-mode"}
    cfg.execution_mode = "two_phase"
    _save_card(cfg, choices={"execution_mode": "interleaved",
                             "temperature": 0.3})
    modelcard.apply(cfg)
    assert cfg.execution_mode == "two_phase"


# ------------------------------------------------- fingerprint helpers
def test_card_fingerprint_reads_live_info_and_cfg():
    fp = modelcard.card_fingerprint(
        {"size_bytes": 1000, "context_length": 8192, "digest": "abc",
         "quant": "Q4_K_M"}, None)
    assert fp == {"size_bytes": 1000, "context_length": 8192,
                  "model_digest": "abc", "quantization": "q4_k_m"}
    # cfg supplies size / digest / quant when live info lacks them; the
    # client's context_tokens budget is NEVER a fingerprint field.
    cfg = _cfg(model_size_bytes=2000, model_quant="Q8_0")
    cfg.model_digest = "deadbeef"
    cfg.context_tokens = 4096
    fp2 = modelcard.card_fingerprint({}, cfg)
    assert fp2 == {"size_bytes": 2000, "model_digest": "deadbeef",
                   "quantization": "q8_0"}
    assert "context_length" not in fp2


def test_fingerprint_drift_only_flags_known_differing_fields():
    card = {"fingerprint": {"size_bytes": 1000, "quantization": "q4_k_m"}}
    # Same evidence -> no drift.
    assert modelcard.fingerprint_drift(
        card, {"size_bytes": 1000, "quant": "q4_k_m"}, None) == []
    # A changed size is drift; an unknown field is never a change.
    assert modelcard.fingerprint_drift(card, {"size_bytes": 2000}, None) \
        == ["size_bytes"]
    assert modelcard.fingerprint_drift(card, {}, None) == []
    # A card without a fingerprint (pre-WP-9006) stays valid.
    assert modelcard.fingerprint_drift({}, {"size_bytes": 2000}, None) == []


def test_load_marks_drifted_card_needs_recalibrate(home):
    cfg = _cfg(model_size_bytes=5_000_000_000)
    _save_card(cfg, measured={"overall": 0.8}, choices={"temperature": 0.3},
               fingerprint={"size_bytes": 5_000_000_000})
    assert not modelcard.load(cfg).get("_needs_recalibrate")
    # The served file changed (auto-fit bookkeeping updated from the server).
    cfg.model_size_bytes = 9_000_000_000
    loaded = modelcard.load(cfg)
    assert loaded["_needs_recalibrate"] is True
    assert loaded["_fingerprint_drift"] == ["size_bytes"]


def test_card_meta_marks_drifted_card_stale(home):
    cfg = _cfg(model_size_bytes=5_000_000_000)
    _save_card(cfg, choices={"temperature": 0.3},
               fingerprint={"size_bytes": 5_000_000_000})
    cfg.model_size_bytes = 9_000_000_000
    assert modelcard.card_meta(modelcard.load(cfg))["calibrated_stale"]


def test_apply_refuses_drifted_card(home):
    cfg = _cfg(model_size_bytes=5_000_000_000)
    _save_card(cfg, choices={"temperature": 0.3, "best_of": 2},
               fingerprint={"size_bytes": 5_000_000_000})
    cfg.model_size_bytes = 9_000_000_000
    assert modelcard.apply(cfg) is None
    assert cfg.best_of != 2 or cfg.sources.get("best_of") != "model card"


def test_calibrate_records_fingerprint_and_carries_micro_speeds(home):
    cfg = _cfg(model_size_bytes=5_000_000_000)
    _save_card(cfg, measured={"prefill_tok_per_s": 600.0,
                              "decode_tok_per_s": 40.0,
                              "kv_cache_hit_ok": True,
                              "interleaved_ok": True},
               choices={"temperature": 0.3},
               fingerprint={"size_bytes": 5_000_000_000}, tier=0)
    card = modelcard.calibrate(Model(True), cfg, verbose=False, quick=True)
    m = card["measured"]
    assert m["prefill_tok_per_s"] == 600.0 and m["decode_tok_per_s"] == 40.0
    assert m["kv_cache_hit_ok"] is True and m["interleaved_ok"] is True
    assert card["fingerprint"]["size_bytes"] == 5_000_000_000
    assert m["needle_probed"] is False


def test_calibrate_does_not_carry_speeds_from_drifted_card(home):
    cfg = _cfg(model_size_bytes=5_000_000_000)
    _save_card(cfg, measured={"prefill_tok_per_s": 600.0},
               choices={"temperature": 0.3},
               fingerprint={"size_bytes": 9_999_999_999}, tier=0)
    card = modelcard.calibrate(Model(True), cfg, verbose=False, quick=True)
    assert card["measured"].get("prefill_tok_per_s") is None


# ------------------------------------------------- Tier-0 micro-calibration
def test_micro_calibrate_records_speeds_kv_and_tool_channel():
    cfg = _cfg(model="Qwen3-8B-Q4_K_M.gguf")
    out = modelcard.micro_calibrate(_FakeMicroClient(kv="hit"), cfg)
    m = out["measured"]
    assert m["prefill_tok_per_s"] == 600.0 and m["decode_tok_per_s"] == 40.0
    assert m["kv_cache_hit_ok"] is True
    assert m["interleaved_ok"] is True and m["tool_choice"] == 1.0
    assert m["needle_probed"] is False
    assert out["fingerprint"]["model_digest"] == "sha256:abc"
    assert out["probes"] == 7 and out["chats_ok"] >= 4


def test_micro_calibrate_kv_miss_and_unknown():
    cfg = _cfg(model="Qwen3-8B-Q4_K_M.gguf")
    miss = modelcard.micro_calibrate(_FakeMicroClient(kv="miss"), cfg)
    assert miss["measured"]["kv_cache_hit_ok"] is False
    unknown = modelcard.micro_calibrate(_FakeMicroClient(kv="unknown"), cfg)
    assert "kv_cache_hit_ok" not in unknown["measured"]


def test_micro_calibrate_partial_on_broken_client():
    cfg = _cfg(model="Qwen3-8B-Q4_K_M.gguf")
    out = modelcard.micro_calibrate(_FakeMicroClient(broken=True), cfg)
    assert out["chats_ok"] == 0
    assert out["measured"]["needle_probed"] is False
    assert "prefill_tok_per_s" not in out["measured"]


def test_auto_micro_calibrate_saves_tier0_card(home):
    cfg = _cfg(model="Qwen3-8B-Q4_K_M.gguf", auto_micro_calibrate=True)
    card = modelcard.auto_micro_calibrate(cfg, client=_FakeMicroClient())
    assert card is not None and card["tier"] == 0
    assert card["choices"]["arch_family"] == "qwen3"
    assert "temperature" in card["choices"]
    assert cfg._card is card
    # A fresh card now exists -> a second call is a no-op.
    assert modelcard.auto_micro_calibrate(cfg, client=_FakeMicroClient()) \
        is None


def test_auto_micro_calibrate_gates(home):
    # Feature off.
    off = _cfg(model="Qwen3-8B", auto_micro_calibrate=False)
    assert modelcard.auto_micro_calibrate(off, client=_FakeMicroClient()) \
        is None
    # Hosted endpoint.
    hosted = _cfg(model="Qwen3-8B", url=HOSTED, auto_micro_calibrate=True)
    assert modelcard.auto_micro_calibrate(hosted,
                                          client=_FakeMicroClient()) is None
    # Unreachable server: no probe call landed -> nothing recorded.
    dead = _cfg(model="Qwen3-8B", auto_micro_calibrate=True)
    assert modelcard.auto_micro_calibrate(
        dead, client=_FakeMicroClient(broken=True)) is None


# ------------------------------------------------- passive drift monitoring
def test_detect_card_drift_thinking_overrun():
    calls = [{"finish": "length", "reasoning_tokens": 500,
              "completion_tokens": 10} for _ in range(4)]
    sig = modelcard.detect_card_drift(calls)
    assert any(s["signal"] == "thinking_overrun" for s in sig)
    assert all(s["suggest"] == "recalibrate" for s in sig)


def test_detect_card_drift_context_truncation():
    calls = [{"finish": "length", "completion_tokens": 10} for _ in range(3)]
    assert any(s["signal"] == "context_truncation"
               for s in modelcard.detect_card_drift(calls))


def test_detect_card_drift_empty_replies():
    calls = [{"completion_tokens": 0, "finish": "stop"} for _ in range(3)]
    assert any(s["signal"] == "empty_replies"
               for s in modelcard.detect_card_drift(calls))


def test_detect_card_drift_slowdown_against_card():
    calls = [{"decode_tok_per_sec": 5.0, "completion_tokens": 40,
              "finish": "stop"} for _ in range(4)]
    card = {"measured": {"decode_tok_per_s": 40.0}}
    assert any(s["signal"] == "decode_slowdown"
               for s in modelcard.detect_card_drift(calls, card))
    # Without a calibrated baseline there is no slowdown verdict.
    assert modelcard.detect_card_drift(calls) == []


def test_detect_card_drift_clean_and_empty():
    rows = [{"event": "call", "data": {"finish": "stop",
                                       "completion_tokens": 50}}
            for _ in range(5)]
    assert modelcard.detect_card_drift(rows) == []
    assert modelcard.detect_card_drift([]) == []
    assert modelcard.detect_card_drift(None) == []
    assert modelcard.detect_card_drift([{"event": "edit", "data": {}}]) == []


# ------------------------------------------------- budgets: VRAM autodetect
def test_auto_fit_autodetects_vram_on_loopback(monkeypatch):
    monkeypatch.setattr(
        servers_mod, "get_hardware_memory",
        lambda: {"vram": {"total_gb": 24.0, "cards": [{"total_gb": 24.0}]},
                 "ram": {"total_gb": 64}, "unified": False, "available": True})
    cfg = _cfg(vram_gb=0, model_size_bytes=5_000_000_000,
               auto_detect_context=False, context_tokens=8192)
    notes = budgets.auto_fit(cfg, verbose=False, _probe=True, _quiet=True)
    assert cfg.vram_gb == 24
    assert cfg.sources["vram_gb"] == "auto-detected from hardware"
    assert any("auto-detected" in n and "vram" in n for n in notes)


def test_auto_fit_no_vram_autodetect_on_lan(monkeypatch):
    monkeypatch.setattr(
        servers_mod, "get_hardware_memory",
        lambda: {"vram": {"total_gb": 24.0, "cards": [{"total_gb": 24.0}]}})
    cfg = _cfg(url="http://192.168.1.50:8080/v1", vram_gb=0,
               model_size_bytes=5_000_000_000, auto_detect_context=False,
               context_tokens=8192)
    budgets.auto_fit(cfg, verbose=False, _probe=True, _quiet=True)
    # A LAN server runs on another machine: this client's GPU is not its GPU.
    assert cfg.vram_gb == 0


# ------------------------------------------------- budgets: prefill cap
def test_prefill_prompt_cap_reads_measured_and_toplevel():
    cfg = _cfg(max_prefill_seconds=2.0)
    cfg._card = {"measured": {"prefill_tok_per_s": 500.0}}
    assert budgets._prefill_prompt_cap(cfg) == 1000
    cfg._card = {"prefill_tok_per_s": 500.0}
    assert budgets._prefill_prompt_cap(cfg) == 1000
    assert budgets._prefill_prompt_cap(_cfg(max_prefill_seconds=0.0)) == 0


def test_large_context_scaling_grows_non_explicit_only():
    cfg = _cfg(flat_map_token_budget=2000, max_gathered_chars=8000,
               max_read_lines=300, max_tokens_answer=4000)
    notes = []
    budgets._scale_large_context_budgets(cfg, 131072, 120000, notes)
    assert cfg.flat_map_token_budget > 2000
    assert cfg.max_gathered_chars > 8000 and cfg.max_read_lines > 300
    assert notes
    # An explicit user pin never grows.
    pinned = _cfg(flat_map_token_budget=2000, max_gathered_chars=8000,
                  max_read_lines=300, max_tokens_answer=4000)
    pinned.sources = {"flat_map_token_budget": "config file"}
    budgets._scale_large_context_budgets(pinned, 131072, 120000, [])
    assert pinned.flat_map_token_budget == 2000


# ------------------------------------------------- profiler: headroom
def _snap():
    return {"unified_memory": False,
            "ram": {"total_gb": 64, "free_gb": 48},
            "vram": {"total_gb": 24, "free_gb": 10,
                     "cards": [{"total_gb": 24, "free_gb": 10, "used_gb": 14,
                                "name": "GPU0", "source": "drm-sysfs"}]},
            "sources": {"vram_total_gb": "drm-sysfs",
                        "vram_free_gb": "drm-sysfs",
                        "ram_total_gb": "drm-sysfs",
                        "ram_free_gb": "drm-sysfs"}}


def test_tune_profile_adds_back_loaded_weights_on_fresh_probe():
    cfg = _cfg(context_tokens=8192)
    fp = {"vram_resident_gb": 8.0, "kv_gb_per_1k_tokens": 0.5,
          "confidence": 0.9}
    fresh = profiler.tune_profile(cfg, _snap(), fp, {"ok": True, "age_s": 10})
    cold = profiler.tune_profile(cfg, _snap(), fp, None)
    # The live free pool already excludes the resident weights: adding them
    # back avoids the double count that collapsed the window to the floor.
    assert fresh["memory"]["loaded_weights_gb"] == 8.0
    assert cold["memory"]["loaded_weights_gb"] == 0.0
    assert fresh["values"]["context_tokens"] > cold["values"]["context_tokens"]


def test_tune_profile_measured_loaded_figure_without_probe():
    cfg = _cfg(context_tokens=8192)
    fp = {"vram_resident_gb": 8.0, "kv_gb_per_1k_tokens": 0.5,
          "confidence": 0.9, "vram_loaded_gb": 8.0}
    out = profiler.tune_profile(cfg, _snap(), fp, None)
    assert out["memory"]["loaded_weights_gb"] == 8.0


def test_tune_profile_stale_probe_stays_conservative():
    cfg = _cfg(context_tokens=8192)
    fp = {"vram_resident_gb": 8.0, "kv_gb_per_1k_tokens": 0.5,
          "confidence": 0.9}
    out = profiler.tune_profile(cfg, _snap(), fp, {"ok": True, "age_s": 9999})
    assert out["memory"]["loaded_weights_gb"] == 0.0


# ------------------------------------------------- inference_opt: pure review
def test_server_flag_advice_pure_review():
    over = inference_opt.server_flag_advice(
        vram_gb=24, model_gb=20, kv_gb=10, context_tokens=32768,
        flags=("-ngl 999", "-c 4096"))
    assert "-ngl 0" in over.flags and "-c 32768" in over.flags
    assert "-fa" in over.flags and "-ctk q8_0" in over.flags
    assert any("exceed" in n for n in over.notes)
    fit = inference_opt.server_flag_advice(
        vram_gb=24, model_gb=8, kv_gb=2, context_tokens=32768, flags=())
    assert "-ngl 999" in fit.flags
    # No VRAM figure: the memory verdict abstains but the flag review stands.
    abstain = inference_opt.server_flag_advice(
        vram_gb=0, model_gb=8, kv_gb=2,
        flags=("-fa", "-ctk q8_0", "-ctv q8_0", "-ngl 999"))
    assert abstain.flags == () and abstain.available_vram_gb == 0.0


# ------------------------------------------------- roles: local team suggest
_PROFILES = {
    "big": {"base_url": LOCAL, "model": "Qwen3-Coder-30B-A3B"},
    "small": {"base_url": "http://127.0.0.1:8081/v1", "model": "gemma-4-12b"},
    "cloud": {"base_url": HOSTED, "provider": "deepseek", "model": "deepseek"},
}
_CARDS = {
    "big": {"measured": {"overall": 0.9, "edit_format": 1.0,
                         "decode_tok_per_s": 40},
            "choices": {"arch_family": "qwen2.5-coder"}},
    "small": {"measured": {"overall": 0.7, "edit_format": 0.8,
                           "decode_tok_per_s": 90},
              "choices": {"arch_family": "gemma"}},
}


def test_suggest_local_team_assigns_roles():
    team = roles.suggest_local_team(_PROFILES, _CARDS)
    assert team["worker"] == "big" and team["planner"] == "big"
    # A different arch family is the second opinion; the small fast model
    # summarizes / scouts; the hosted profile is never assigned.
    assert team["verifier"] == "small"
    assert team["summarizer"] == "small" and team["scout"] == "small"
    assert "cloud" not in team.values()


def test_suggest_local_team_single_and_none():
    single = roles.suggest_local_team({"only": _PROFILES["big"]})
    assert set(single.values()) == {"only"}
    assert roles.suggest_local_team({"cloud": _PROFILES["cloud"]}) == {}
    assert roles.suggest_local_team({}) == {}


def test_suggest_local_team_uncalibrated_uses_name_heuristics():
    team = roles.suggest_local_team(_PROFILES)
    # Without cards the largest named model still works / plans.
    assert team["worker"] == "big" and team["planner"] == "big"
    assert "cloud" not in team.values()


# ------------------------------------------------- arch: soft defaults apply
def test_soft_apply_arch_defaults_fills_local():
    cfg = _cfg(model="Qwen3-8B-Q4_K_M.gguf")
    modelcard._soft_apply_arch_defaults(cfg)
    assert cfg.sources["temperature"] == "arch library (qwen3)"
    assert cfg.sources["temperature_answer"] == "arch library (qwen3)"
    assert cfg.sampler                       # family sampler filled


def test_soft_apply_skips_hosted_and_explicit():
    hosted = _cfg(model="Qwen3-8B", url=HOSTED)
    modelcard._soft_apply_arch_defaults(hosted)
    assert "temperature" not in hosted.sources
    pinned = _cfg(model="Qwen3-8B-Q4_K_M.gguf")
    pinned.sources = {"temperature": "config file"}
    pinned.temperature = 0.11
    modelcard._soft_apply_arch_defaults(pinned)
    assert pinned.temperature == 0.11        # explicit value wins


def test_apply_soft_fills_when_no_card(home):
    cfg = _cfg(model="Qwen3-8B-Q4_K_M.gguf")
    assert modelcard.apply(cfg) is None      # no card saved
    assert cfg.sources.get("temperature") == "arch library (qwen3)"


# ------------------------------------------------- KV cache / compaction
def test_kvcache_fp16_default_when_weight_quant_unset():
    # No cache quantization and no legacy weight factor -> FP16 (2 bytes),
    # never the 4-bit weight file's bytes-per-param.
    bpp = kvcache.kv_bytes_per_token(n_layers=32, n_kv_heads=8, head_dim=128)
    assert bpp == 2 * 32 * 8 * 128 * 2
    legacy = kvcache.kv_bytes_per_token(n_layers=32, n_kv_heads=8,
                                        head_dim=128,
                                        weight_bytes_per_param=0.5)
    assert legacy == int(2 * 32 * 8 * 128 * 0.5)
    assert kvcache.kv_bytes_per_token(kv_cache_bytes_per_token=40960,
                                      n_layers=32) == 40960


def test_kv_persist_model_scoped_prefix():
    sha = "a" * 64
    a = kv_persist.model_scoped_prefix_sha(sha, "model-a")
    b = kv_persist.model_scoped_prefix_sha(sha, "model-b")
    assert a != b and len(a) == 64
    assert all(c in "0123456789abcdef" for c in a)
    assert kv_persist.model_scoped_prefix_sha(sha, "") == sha
    fn = kv_persist._filename_for(sha, "model-a")
    assert fn.endswith(".bin") and len(fn) == 20


class _FakeLocal(_LocalTransportMixin):
    def __init__(self, cfg):
        self.cfg = cfg
        self.headers = {}


def _kvcfg(**kw):
    cfg = _cfg(kv_cache_persist=True)
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def test_transport_kv_gate_by_runtime():
    assert _FakeLocal(_kvcfg())._kv_persist_enabled() is True   # custom assumed
    assert _FakeLocal(_kvcfg(provider="ollama"))._kv_persist_enabled() is False
    assert _FakeLocal(_kvcfg(server_kind="vllm"))._kv_persist_enabled() is False
    assert _FakeLocal(_kvcfg(server_kind="llamacpp"))._kv_persist_enabled() \
        is True
    assert _FakeLocal(_kvcfg(kv_cache_persist=False))._kv_persist_enabled() \
        is False


def test_transport_restore_once_per_cold_prefix(monkeypatch):
    calls = []
    monkeypatch.setattr(kv_persist, "restore_slot_cache",
                        lambda base_url, **kw: calls.append(kw.get("prefix_sha")))
    client = _FakeLocal(_kvcfg())
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
            {"role": "assistant", "content": "a"}]
    client._slot_cache_restore(msgs)
    client._slot_cache_restore(msgs)
    assert len(calls) == 1                   # Turn 2+ slot is already warm


def test_transport_save_is_model_scoped(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        kv_persist, "save_slot_cache",
        lambda base_url, **kw: seen.update(kw))
    client = _FakeLocal(_kvcfg(model="model-a"))
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    client._slot_cache_save(msgs)
    expected = kv_persist.model_scoped_prefix_sha(
        kv_persist.prefix_hash(msgs), "model-a")
    assert seen["prefix_sha"] == expected


def test_recent_excerpt_budget_capped_at_half_tail():
    cm = ContextManager(Config())
    msgs = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {"role": "user", "content": "x" * 1000},
            {"role": "assistant", "content": "y" * 1000}]
    excerpt = cm._recent_excerpt(msgs, max_chars=5000)
    # budget = max(200, min(5000, 2000 // 2)) = 1000 chars of content.
    assert excerpt != "(no prior context)"
    assert len(excerpt) <= 1200
    empty = cm._recent_excerpt([{"role": "system", "content": "s"},
                                {"role": "user", "content": "t"}],
                               max_chars=5000)
    assert empty == "(no prior context)"
