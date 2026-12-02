"""WP-7003: inference optimization (``pedacito/inference_opt.py``).

Covers speculative-decoding acceptance telemetry, prefix-affinity routing,
the speculative fit check, and the hardware-aware server flag advisor.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.config import Config
from pedacito.inference_opt import (
    ServerFlagAdvice,
    SpeculativeFit,
    advise_server_flags,
    check_speculative_fit,
    record_speculative_acceptance,
    select_prefix_affinity_server,
)


def _snap(total_gb: float, used_gb: float = 0.0) -> dict:
    free = max(0.0, total_gb - used_gb)
    return {
        "vram": {"total_gb": total_gb, "used_gb": used_gb, "free_gb": free},
        "vram_total_gb": total_gb,
        "vram_used_gb": used_gb,
    }


# ---------------------------------------------------- acceptance-rate telemetry

def test_record_acceptance_returns_the_rate():
    assert record_speculative_acceptance(3, 10) == 0.3
    assert record_speculative_acceptance(10, 10) == 1.0
    assert record_speculative_acceptance(0, 10) == 0.0


def test_record_acceptance_is_zero_when_no_draft_was_made():
    assert record_speculative_acceptance(0, 0) == 0.0
    assert record_speculative_acceptance(5, 0) == 0.0


def test_record_acceptance_emits_speculative_telemetry():
    seen = []

    def bus(kind, **fields):
        seen.append((kind, fields))

    rate = record_speculative_acceptance(2, 8, event_bus=bus)
    assert rate == 0.25
    assert seen and seen[0][0] == "speculative_telemetry"
    fields = seen[0][1]
    assert fields["accepted"] == 2
    assert fields["drafted"] == 8
    assert fields["rate"] == 0.25


def test_record_acceptance_swallows_a_raising_event_bus():
    def bus(kind, **fields):
        raise RuntimeError("no events here")

    assert record_speculative_acceptance(4, 8, event_bus=bus) == 0.5


def test_record_acceptance_accepts_negative_input_as_zero():
    assert record_speculative_acceptance(-1, -2) == 0.0


# -------------------------------------------------------- prefix-affinity routing

def _servers() -> list[dict]:
    return [
        {"name": "a", "base_url": "http://127.0.0.1:8080/v1",
         "model_id": "qwen", "loaded_models": ["qwen"],
         "prefix_hashes": ["abc123"]},
        {"name": "b", "base_url": "http://127.0.0.1:8081/v1",
         "model_id": "qwen", "loaded_models": ["qwen"],
         "prefix_hashes": ["def456"]},
    ]


def test_select_prefix_affinity_server_picks_the_matching_server():
    found = select_prefix_affinity_server(_servers(), prefix_sha="def456",
                                          model_id="qwen")
    assert found is not None and found["name"] == "b"


def test_select_prefix_affinity_server_matches_prefix_sha256_field():
    servers = [{"name": "c", "base_url": "http://127.0.0.1:8082/v1",
                "model_id": "qwen", "prefix_sha256": "abcdef"}]
    found = select_prefix_affinity_server(servers, prefix_sha="abcdef",
                                          model_id="qwen")
    assert found is not None and found["name"] == "c"


def test_select_prefix_affinity_server_returns_none_without_a_match():
    assert select_prefix_affinity_server(_servers(), prefix_sha="nomatch",
                                         model_id="qwen") is None
    assert select_prefix_affinity_server(_servers(), prefix_sha="abc123",
                                         model_id="other") is None
    assert select_prefix_affinity_server(_servers(), prefix_sha="",
                                         model_id="qwen") is None
    assert select_prefix_affinity_server([], prefix_sha="abc123",
                                         model_id="qwen") is None


def test_select_prefix_affinity_server_skips_model_check_when_model_empty():
    servers = [{"name": "d", "base_url": "http://127.0.0.1:8083/v1",
                "prefix_hashes": ["abc123"]}]
    found = select_prefix_affinity_server(servers, prefix_sha="abc123",
                                          model_id="")
    assert found is not None and found["name"] == "d"


# -------------------------------------------------------------- speculative fit

def _fit_cfg() -> Config:
    cfg = Config()
    cfg.model = "qwen3-27b"
    cfg.model_size_bytes = 14 * 1024 ** 3
    cfg.context_tokens = 32768
    cfg.k_cache_quant = "q8_0"
    cfg.v_cache_quant = "q8_0"
    return cfg


def test_speculative_fit_is_true_when_vram_is_plentiful():
    fit = check_speculative_fit(_fit_cfg(), draft_model="qwen3-4b",
                                runtime="llamacpp",
                                snapshot=_snap(100.0))
    assert isinstance(fit, SpeculativeFit)
    assert fit.fits is True
    assert fit.draft_model == "qwen3-4b"
    assert fit.target_vram_gb > 0
    assert fit.recommended_flags[0] == "--model-draft"
    assert fit.recommended_flags[1] == "qwen3-4b"


def test_speculative_fit_is_false_when_vram_is_tight():
    fit = check_speculative_fit(_fit_cfg(), draft_model="qwen3-4b",
                                runtime="llamacpp", snapshot=_snap(2.0))
    assert fit.fits is False


def test_speculative_fit_is_false_with_no_draft_model():
    fit = check_speculative_fit(_fit_cfg(), draft_model="",
                                runtime="llamacpp", snapshot=_snap(100.0))
    assert fit.fits is False
    assert "no draft model" in fit.reason.lower()
    assert fit.recommended_flags == ()


def test_speculative_fit_abstains_when_vram_is_unknown():
    fit = check_speculative_fit(_fit_cfg(), draft_model="qwen3-4b",
                                runtime="llamacpp", snapshot=_snap(0.0))
    assert fit.fits is False
    assert "unknown" in fit.reason.lower()


def test_speculative_fit_spells_flags_per_runtime():
    for runtime, lead in (("llamacpp", "--model-draft"),
                          ("mlx", "--draft-model"),
                          ("vllm", "--speculative-model")):
        fit = check_speculative_fit(_fit_cfg(), draft_model="d",
                                    runtime=runtime, snapshot=_snap(100.0))
        assert fit.recommended_flags[0] == lead, runtime


# -------------------------------------------------------------- server flags

def test_advise_abstains_when_vram_is_unknown():
    advice = advise_server_flags(Config(), runtime="llamacpp",
                                 snapshot=_snap(0.0))
    assert isinstance(advice, ServerFlagAdvice)
    assert advice.flags == ()
    assert advice.notes and any("unknown" in n.lower() for n in advice.notes)


def test_advise_recommends_offload_and_flash_attention_when_fits():
    advice = advise_server_flags(Config(), runtime="llamacpp",
                                 snapshot=_snap(24.0))
    assert "-ngl 999" in advice.flags
    assert "-fa" in advice.flags
    assert any(f.startswith("-ctk") for f in advice.flags)
    assert any(f.startswith("-ctv") for f in advice.flags)


def test_advise_uses_configured_kv_quantization():
    cfg = Config()
    cfg.k_cache_quant = "q4_0"
    cfg.v_cache_quant = "q4_1"
    advice = advise_server_flags(cfg, runtime="llamacpp",
                                 snapshot=_snap(24.0))
    assert "-ctk q4_0" in advice.flags
    assert "-ctv q4_1" in advice.flags


def test_advise_recommends_cpu_moe_for_a_tiered_moe():
    cfg = Config()
    cfg.provider = "strata"
    advice = advise_server_flags(cfg, runtime="llamacpp",
                                 snapshot=_snap(24.0))
    assert any(f.startswith("--n-cpu-moe") for f in advice.flags)


def test_advise_reports_estimated_and_available_vram():
    advice = advise_server_flags(Config(), runtime="llamacpp",
                                 snapshot=_snap(24.0, used_gb=8.0))
    assert advice.available_vram_gb == 16.0
    assert advice.estimated_vram_gb >= 0.0
