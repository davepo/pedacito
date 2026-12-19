"""WP-9503 03a: capability calibration evidence, bounded vs opt-in deep
probes, versioned compatibility metadata, stale invalidation and conservative
fallback.

Hermetic: scripted clients, isolated card storage and no network.
"""
from __future__ import annotations

import time

import pytest

from pedacito import calibration, inference_opt, modelcard, profiles
from pedacito.config import Config

ENDPOINT = "http://localhost:11434/v1"
GIB = 1024 ** 3


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _cfg(**kw):
    cfg = Config()
    cfg.base_url = kw.pop("base_url", ENDPOINT)
    cfg.model = kw.pop("model", "qwen3:14b")
    cfg.vram_gb = kw.pop("vram_gb", 24)
    cfg.context_tokens = kw.pop("context_tokens", 32768)
    cfg.reserve_tokens = kw.pop("reserve_tokens", 2048)
    cfg.sources = {}
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _healthy_measurements(**overrides):
    measured = {
        "overall": 0.9,
        "context_length": 32768,
        "needle": 1.0,
        "size_bytes": 8 * GIB,
        "honesty": 0.9,
        "instructions": 1.0,
        "continuation": 1.0,
        "tool_choice": 0.9,
        "json_ok": 1.0,
        "thinking_on_ok": 0.0,
        "thinking_off_ok": 1.0,
        "edit_format": 0.9,
        "edit_format_anchor": 1.0,
        "edit_format_structured": 1.0,
        "kv_cache_hit_ok": True,
        "prefill_tok_per_s": 500.0,
        "decode_tok_per_s": 40.0,
        "tok_per_s": 40.0,
    }
    measured.update(overrides)
    return measured


def _healthy_card(cfg, measurements=None, **extra):
    measured = measurements or _healthy_measurements()
    card = {
        "version": modelcard.CARD_VERSION,
        "key": modelcard.card_key(cfg),
        "ts": time.time(),
        "model": cfg.model,
        "url": cfg.base_url,
        "measured": measured,
        "choices": {"temperature": 0.3, "temperature_answer": 0.3,
                    "prompt_pack": "full"},
        "notes": [],
        "repeats": 3,
        "seconds": 1.0,
    }
    card.update(extra)
    return card


class _NoCallClient:
    """Any call is a bug in a bounded (non-opt-in) path."""

    def __init__(self):
        self.calls = 0

    def chat(self, *a, **kw):
        self.calls += 1
        raise AssertionError("bounded checks must not call the model")

    def chat_json(self, *a, **kw):
        self.calls += 1
        raise AssertionError("bounded checks must not call the model")


class _DeepClient:
    """Scripted answers for every opt-in deep probe."""

    def __init__(self):
        self.calls = 0
        self.last_finish_reason = "stop"
        self.last_reasoning_chars = 0
        self.last_messages = []

    def chat(self, messages, max_tokens, **kw):
        self.calls += 1
        self.last_messages = list(messages)
        last = str((messages[-1] if messages else {}).get("content") or "")
        if "SECRET_PORT" in last:
            return "48213"
        if "frobnicate" in last:
            return "I have not been shown that source, so I cannot say."
        if "17 * 23" in last:
            return "391"
        if "src/m.py" in last and "TASK" in last:
            return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                    "    return lapses >= 8\n=======\n"
                    "    return lapses >= self.threshold\n>>>>>>> REPLACE")
        if "single word OK" in last:
            return "OK."
        return "The module schedules retry lapses against a threshold."

    def chat_json(self, messages, schema, max_tokens, **kw):
        self.calls += 1
        return {"action": "done"}

    def timing_record(self):
        last = str((self.last_messages[-1] if self.last_messages else {}
                    ).get("content") or "")
        prompt_n = 5 if "single word OK" in last else 100
        return {"timings": {"prompt_n": prompt_n,
                            "prompt_per_second": 500.0,
                            "predicted_per_second": 40.0},
                "prompt_tokens": 100, "completion_tokens": 10,
                "elapsed_s": 0.5, "ttft_s": 0.05,
                "stream_tok_per_s": 40.0, "chars_per_token": 4.0}


# ------------------------------------------- bounded vs opt-in deep probes

def test_bounded_initial_checks_never_call_client_or_run_deep_probes():
    cfg = _cfg()
    client = _NoCallClient()
    card = _healthy_card(cfg)
    card_path = modelcard._path()
    card_dir = card_path.parent
    before = set(card_dir.rglob("*")) if card_dir.exists() else set()
    evidence = calibration.bounded_initial_checks(cfg, card=card)
    assert client.calls == 0
    assert evidence["version"] == calibration.CAPABILITY_VERSION
    assert evidence["mode"] == "bounded"
    assert evidence["deep_enabled"] is False
    assert set(evidence["domains"]) == set(calibration.CAPABILITY_DOMAINS)
    assert evidence["initial_checks"] == list(calibration.INITIAL_CHECKS)
    for probe in calibration.DEEP_PROBES:
        rec = evidence["deep_probes"][probe]
        assert rec["status"] == "deferred"
        assert rec["opted_in"] is False
    # nothing was persisted by a pure bounded check
    assert not card_path.exists()
    after = set(card_dir.rglob("*")) if card_dir.exists() else set()
    assert after == before


def test_bounded_initial_checks_measure_every_domain_from_saved_evidence():
    cfg = _cfg()
    card = _healthy_card(
        cfg, thinking_mode="toggle", thinking_wire_mechanism="thinking_toggle",
        thinking_verified=True)
    hardware = {"vram": {"total_gb": 64.0, "free_gb": 60.0},
                "ram": {"total_gb": 64.0, "free_gb": 32.0},
                "platform": "linux"}
    evidence = calibration.bounded_initial_checks(
        cfg, card=card, hardware=hardware)
    domains = evidence["domains"]
    assert set(domains) == set(calibration.CAPABILITY_DOMAINS)
    for name in calibration.CAPABILITY_DOMAINS:
        assert domains[name]["status"] == "measured", name
    assert domains["usable_context"]["value"]["usable_tokens"] == 32768 - 2048
    assert domains["usable_context"]["value"]["verified"] is True
    assert domains["grounded_retrieval"]["value"]["score"] == \
        pytest.approx(0.975, abs=0.01)
    assert domains["tool_json_fidelity"]["value"]["tool_choice"] == 0.9
    assert domains["reasoning_controls"]["value"]["thinking_mode"] == "toggle"
    assert domains["reasoning_controls"]["value"]["thinking_verified"] is True
    assert domains["edits"]["value"]["edit_format_anchor"] == 1.0
    assert domains["prefix_reuse"]["value"]["kv_cache_hit_ok"] is True
    assert domains["latency"]["value"]["decode_tok_per_s"] == 40.0
    assert domains["memory_pressure"]["value"]["level"] in ("low", "moderate")
    assert evidence["fallback"]["applied"] is False


def test_opt_in_deep_probes_measure_all_live_domains():
    cfg = _cfg(model_size_bytes=8 * GIB)
    client = _DeepClient()
    hardware = {"vram": {"total_gb": 64.0, "free_gb": 60.0},
                "ram": {"total_gb": 64.0, "free_gb": 32.0},
                "platform": "linux"}
    out = calibration.run_deep_probes(
        client, cfg, info={"context_length": 32768}, hardware=hardware)
    assert out["opt_in"] is True and out["mode"] == "deep"
    assert client.calls > 0
    for probe in calibration.DEEP_PROBES:
        assert out["probes"][probe]["status"] == "measured", probe
        assert out["probes"][probe]["opted_in"] is True
    caps = out["capabilities"]
    assert caps["mode"] == "deep" and caps["deep_enabled"] is True
    for name in calibration.CAPABILITY_DOMAINS:
        assert caps["domains"][name]["status"] in ("measured", "estimated",
                                                   "overridden"), name
    assert out["measurements"]["needle"] == 1.0
    assert out["measurements"]["grounded_retrieval"] == 1.0
    assert out["measurements"]["tool_choice"] == 1.0
    assert out["measurements"]["json_ok"] == 1.0
    assert out["measurements"]["thinking_off_ok"] == 1.0
    assert out["measurements"]["edit_format"] == 1.0
    assert out["measurements"]["kv_cache_hit_ok"] is True
    assert out["measurements"]["decode_tok_per_s"] == 40.0
    assert caps["fallback"]["applied"] is False


def test_unknown_deep_probe_is_rejected_before_any_call():
    with pytest.raises(ValueError):
        calibration.run_deep_probes(_DeepClient(), _cfg(),
                                    probes=["not-a-probe"])


# ------------------------------------ failed probes & conservative fallback

class _FailingClient(_DeepClient):
    def chat_json(self, messages, schema, max_tokens, **kw):
        self.calls += 1
        raise RuntimeError("tool endpoint exploded")


def test_failed_deep_probe_records_failure_and_falls_back_conservatively():
    client = _FailingClient()
    out = calibration.run_deep_probes(client, _cfg(),
                                      probes=["tool_json_fidelity"])
    rec = out["probes"]["tool_json_fidelity"]
    assert rec["status"] == "failed"
    assert "tool endpoint exploded" in rec["error"]
    assert "tool_choice" not in out["measurements"]
    domain = out["capabilities"]["domains"]["tool_json_fidelity"]
    assert domain["status"] == "failed" and domain["value"] is None
    fallback = out["capabilities"]["fallback"]
    assert fallback["applied"] is True
    assert "tool_json_fidelity" in fallback["degraded_domains"]
    assert fallback["choices"]["tool_mode"] == "grammar"
    assert fallback["choices"]["prompt_pack"] == "tiny"
    assert fallback["choices"]["verify_answer"] == "full"
    assert fallback["choices"]["best_of"] == 2


def test_deep_probe_budget_defers_without_calling_or_inventing_scores():
    client = _DeepClient()
    out = calibration.run_deep_probes(client, _cfg(), probes=["latency"],
                                      budget_seconds=0.0)
    assert out["probes"]["latency"]["status"] == "deferred"
    assert client.calls == 0
    assert out["measurements"] == {}
    assert out["capabilities"]["domains"]["latency"]["status"] == "unavailable"


def test_bounded_failed_map_carries_error_and_conservative_choices():
    cfg = _cfg()
    evidence = calibration.bounded_initial_checks(
        cfg, card=_healthy_card(cfg),
        failed={"edits": "RuntimeError: edit endpoint down"})
    entry = evidence["domains"]["edits"]
    assert entry["status"] == "failed" and entry["value"] is None
    assert "edit endpoint down" in entry["error"]
    assert evidence["fallback"]["applied"] is True
    assert "edits" in evidence["fallback"]["degraded_domains"]


# ------------------------------------------- versioned compatibility fields

def _full_cfg(**kw):
    cfg = _cfg(
        model="m", model_size_bytes=8 * GIB, model_digest="weights-v1",
        model_quant="q4_k_m", chat_template="chatml", server_kind="llamacpp",
        server_build="b100", hardware_id="gpu-a", context_tokens=32768,
        k_cache_quant="q8_0", v_cache_quant="q8_0")
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _full_fp(cfg):
    return inference_opt.compatibility_fingerprint(
        cfg, hardware={"vram_total_gb": 24, "ram_total_gb": 64,
                       "hardware_id": "gpu-a", "platform": "linux"})


def test_fingerprint_versions_weights_quant_template_build_hardware_context():
    cfg = _full_cfg()
    fp = _full_fp(cfg)
    fields = fp["fields"]
    for name in ("weights", "quantization", "template", "server_build",
                 "hardware", "context"):
        assert name in inference_opt.COMPAT_DIMENSIONS
        assert fields[name]["status"] in (inference_opt.MEASURED,
                                          inference_opt.ESTIMATED)
        assert inference_opt._compat_has_value(fields[name]["value"])
    assert fields["weights"]["status"] == inference_opt.ESTIMATED
    assert fields["server_build"]["value"]["build"] == "b100"
    assert fields["hardware"]["value"]["vram_gb"] == 24
    saved = fp
    for change, dimension in (
            ({"model_digest": "weights-v2"}, "weights"),
            ({"model_quant": "q8_0"}, "quantization"),
            ({"chat_template": "gemma"}, "template"),
            ({"server_build": "b101"}, "server_build"),
            ({"hardware_id": "gpu-a", "vram_gb": 48}, "hardware"),
            ({"context_tokens": 16384}, "context")):
        after_cfg = _full_cfg(**change)
        after = (_full_fp_after(after_cfg) if "vram_gb" not in change
                 else inference_opt.compatibility_fingerprint(
                     after_cfg,
                     hardware={"vram_total_gb": 48, "ram_total_gb": 64,
                               "hardware_id": "gpu-a", "platform": "linux"}))
        assert after["digest"] != fp["digest"], change
        status = inference_opt.recommendation_status(saved, after)
        assert status["valid"] is False, change
        assert dimension in status["changed"], (change, status["changed"])


def _full_fp_after(cfg):
    return inference_opt.compatibility_fingerprint(
        cfg, hardware={"vram_total_gb": 24, "ram_total_gb": 64,
                       "hardware_id": "gpu-a", "platform": "linux"})


def test_measured_server_metadata_versions_build_and_weights():
    cfg = _cfg(model="m")
    info = {"model": "m", "resolved_model": "m",
            "size_bytes": 8 * GIB, "digest": "sha256:weights",
            "quantization": "q4_k_m", "template": "chatml",
            "runtime": "llamacpp", "server_build": "build-2",
            "vram_gb": 24, "context_length": 32768}
    fp = inference_opt.compatibility_fingerprint(cfg, info=info)
    assert fp["fields"]["weights"]["status"] == inference_opt.MEASURED
    assert fp["fields"]["weights"]["value"]["digest"] == "sha256:weights"
    assert fp["fields"]["server_build"]["status"] == inference_opt.MEASURED
    assert fp["fields"]["hardware"]["status"] == inference_opt.MEASURED
    changed_info = dict(info, server_build="build-3")
    after = inference_opt.compatibility_fingerprint(cfg, info=changed_info)
    status = inference_opt.recommendation_status(fp, after)
    assert status["valid"] is False
    assert "server_build" in status["changed"]


def test_incomplete_metadata_is_reported_and_losing_a_dimension_invalidates():
    bare = _cfg(base_url="", model="", context_tokens=0)
    diag = inference_opt.compatibility_diagnostics(bare)
    assert diag["complete"] is False
    assert "weights" in diag["required_missing"]
    assert "incomplete compatibility metadata" in " ".join(diag["warnings"])

    cfg = _full_cfg()
    saved = _full_fp(cfg)
    incomplete_current = {
        "version": saved["version"], "digest": "not-equal",
        "fields": {"model": saved["fields"]["model"]},
    }
    status = inference_opt.recommendation_status(saved, incomplete_current)
    assert status["valid"] is False
    assert "weights" in status["changed"]
    assert status["incomplete"]


# ------------------------------------------- stale invalidation / profiles

def _card_with_compat(cfg, info, **extra):
    card = _healthy_card(cfg, **extra)
    card["fingerprint"] = modelcard.card_fingerprint(info, cfg)
    card["compat"] = inference_opt.compatibility_diagnostics(
        cfg, info=info, card=card)
    return card


def test_changed_metadata_invalidates_card_profile_and_recommendation(home):
    cfg = _cfg(model="m")
    cfg.profiles = {"worker": {"model": "m", "base_url": ENDPOINT,
                               "tier": "medium", "vram_gb": 24}}
    cfg.active_profile = "worker"
    info = {"resolved_model": "m", "model": "m",
            "size_bytes": 8 * GIB, "digest": "weights-v1",
            "quantization": "q4_k_m", "template": "chatml",
            "runtime": "llamacpp", "server_build": "b100",
            "context_length": 32768}
    card = _card_with_compat(cfg, info)
    modelcard.save_card(card)
    before = modelcard.load(cfg)
    assert before is not None and not before.get("_needs_recalibrate")
    assert profiles.list_profiles(cfg)[0]["status"] == "ok"

    # same endpoint, changed weights/template/build/quantization
    cfg.model_digest = "weights-v2"
    cfg.chat_template = "gemma"
    cfg.server_build = "b101"
    cfg.model_quant = "q8_0"
    loaded = modelcard.load(cfg)
    assert loaded["_needs_recalibrate"] is True
    changed = loaded["_compat_invalidated"]["changed"]
    for dim in ("weights", "template", "server_build", "quantization"):
        assert dim in changed, (dim, changed)
    assert modelcard.apply(cfg) is None

    row = profiles.list_profiles(cfg)[0]
    assert row["status"] == "stale"
    assert row["compat_status"]["stale"] is True
    assert row["capabilities"]["stale"] is True
    assert row["fallback"]["applied"] is True
    assert row["stale_changed"]
    assert profiles.recommend([row])["default_profile"].get("name") is None

    saved = card["compat"]
    report = calibration.calibration_report(
        cfg, cards={card["key"]: card}, saved=saved)
    assert report["profiles"][0]["status"] == "stale"
    assert report["recommendation_status"]["valid"] is False


def test_incomplete_saved_compat_metadata_is_stale_and_conservative(home):
    cfg = _cfg(model="m")
    cfg.profiles = {"worker": {"model": "m", "base_url": ENDPOINT,
                               "tier": "medium", "vram_gb": 24}}
    cfg.active_profile = "worker"
    card = _healthy_card(cfg)
    card["compat"] = {"version": inference_opt.COMPAT_VERSION,
                      "fields": {"model": {"value": "m", "status": "estimated",
                                           "provenance": "configured"}}}
    modelcard.save_card(card)
    loaded = modelcard.load(cfg)
    assert loaded["_needs_recalibrate"] is True
    assert loaded["_compat_invalidated"]["stale"] is True
    assert "incomplete" in loaded["_compat_invalidated"]["reason"].lower() \
        or loaded["_compat_invalidated"]["saved_incomplete"]
    row = profiles.list_profiles(cfg)[0]
    assert row["status"] == "stale"
    assert row["fallback"]["applied"] is True
    assert row["fallback"]["choices"]["tool_mode"] == "grammar"


def test_stale_ttl_card_falls_back_conservatively_in_evidence(home):
    cfg = _cfg(model="m")
    cfg.profiles = {"worker": {"model": "m", "base_url": ENDPOINT,
                               "tier": "medium", "vram_gb": 24}}
    cfg.active_profile = "worker"
    cfg.model = "m"
    cfg.base_url = ENDPOINT
    card = _healthy_card(cfg, ts=time.time() - 40 * 86400)
    modelcard.save_card(card)
    row = profiles.list_profiles(cfg)[0]
    assert row["status"] == "stale"
    assert row["capabilities"]["stale"] is True
    assert row["capabilities"]["domains"]["edits"]["status"] == "stale"
    assert row["fallback"]["applied"] is True


# ------------------------------------------- manual overrides & fallback

def test_manual_overrides_win_over_stale_and_failed_evidence():
    cfg = _cfg()
    card = _healthy_card(cfg)
    evidence = calibration.bounded_initial_checks(
        cfg, card=card, stale=True, stale_reason="metadata changed",
        failed={"edits": "boom"},
        overrides={"usable_context_tokens": 4096,
                   "edits": {"edit_format": 1.0},
                   "tool_mode": "plain"})
    assert evidence["stale"] is True
    assert evidence["manual_overrides"] == ["edits", "tool_mode",
                                            "usable_context_tokens"]
    usable = evidence["domains"]["usable_context"]
    assert usable["status"] == "overridden"
    assert usable["value"]["usable_tokens"] == 4096
    edits = evidence["domains"]["edits"]
    assert edits["status"] == "overridden"
    assert edits["overridden"] is True and edits["value"]["edit_format"] == 1.0
    # Stale/failed evidence still triggers fallback for the un-overridden
    # domains, but the overridden domain is not listed as degraded.
    assert evidence["fallback"]["applied"] is True
    assert "edits" not in evidence["fallback"]["degraded_domains"]
    assert evidence["fallback"]["choices"]["prompt_pack"] == "tiny"

    # apply_overrides preserves manual overrides on an existing profile.
    copy = calibration.apply_overrides(evidence, {"tool_mode": "native"})
    assert copy["manual_overrides"].count("tool_mode") == 1
    assert copy["domains"]["edits"]["status"] == "overridden"


def test_profile_manual_overrides_surface_and_apply_to_runtime_config(home):
    cfg = _cfg(model="m")
    cfg.profiles = {"worker": {
        "model": "m", "base_url": ENDPOINT, "tier": "medium", "vram_gb": 24,
        "capability_overrides": {"usable_context_tokens": 3072,
                                 "tool_mode": "plain"}}}
    cfg.active_profile = "worker"
    card = _healthy_card(cfg)
    modelcard.save_card(card)
    row = profiles.list_profiles(cfg)[0]
    assert row["capabilities"]["domains"]["usable_context"]["status"] == \
        "overridden"
    assert row["capabilities"]["domains"]["usable_context"]["value"][
        "usable_tokens"] == 3072
    assert "usable_context_tokens" in row["manual_overrides"]
    assert "tool_mode" in row["manual_overrides"]

    applied = _cfg(model="m")
    applied.profiles = {"worker": {
        "model": "m", "base_url": ENDPOINT, "tier": "medium", "vram_gb": 24,
        "capability_overrides": {"tool_mode": "plain",
                                 "usable_context_tokens": 3072}}}
    applied.active_profile = "worker"
    modelcard.apply(applied)
    assert applied.tool_mode == "plain"
    assert applied.sources["tool_mode"] == "manual override"
    assert applied._manual_overrides["usable_context_tokens"] == 3072


def test_conservative_fallback_choices_only_when_evidence_is_untrusted():
    cfg = _cfg()
    healthy = calibration.bounded_initial_checks(cfg,
                                                 card=_healthy_card(cfg))
    assert healthy["fallback"]["applied"] is False
    assert healthy["fallback"]["choices"] == {}
    stale = calibration.bounded_initial_checks(cfg, card=_healthy_card(cfg),
                                               stale=True)
    assert stale["fallback"]["applied"] is True
    assert stale["fallback"]["choices"] == calibration.CONSERVATIVE_CHOICES
    assert calibration.conservative_fallback(
        stale, metadata_incomplete=True)["applied"] is True


# ------------------------------------------- model-card integration

def test_calibrated_card_carries_capability_evidence(home):
    class _Client:
        chars_per_token = 4.0
        stats = {"completion_tokens": 0, "seconds": 0.0}
        last_finish_reason = "stop"
        last_reasoning_chars = 0

        def chat_json(self, messages, schema, max_tokens, **kw):
            return {"action": "done"}

        def chat(self, messages, max_tokens, **kw):
            return "ok"

        def model_info(self):
            return {"context_length": 32768}

    cfg = _cfg(model="qwen3:14b")
    card = modelcard.calibrate(_Client(), cfg, verbose=False, quick=True)
    caps = card.get("capabilities")
    assert isinstance(caps, dict) and caps["version"] == \
        calibration.CAPABILITY_VERSION
    assert set(caps["domains"]) == set(calibration.CAPABILITY_DOMAINS)
    assert caps["deep_enabled"] is False
    assert caps["deep_probes"]["usable_context"]["opted_in"] is False
    micro = modelcard.micro_calibrate(object(), _cfg(model="qwen3:14b"))
    assert isinstance(micro.get("capabilities"), dict)
    assert micro["capabilities"]["deep_enabled"] is False
