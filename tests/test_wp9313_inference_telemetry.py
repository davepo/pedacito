"""WP-9313: detailed inference telemetry, runtime fingerprinting and
capability probing (``pedacito/inference_opt.py`` + ``pedacito/servers.py``).

Hermetic: pure metadata parsing and pure capability tables; no GPU, socket or
model server is touched.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import inference_opt, servers  # noqa: E402

TELEMETRY_FIELDS = (
    "load_ms", "queue_ms", "prefill_ms", "generation_ms", "swaps",
    "cache_reuse", "peak_memory_mb", "lan_ms",
)


# ------------------------------------------------------- detailed telemetry

def test_extract_telemetry_all_eight_fields_from_meta_and_overrides():
    meta = {
        "load_ms": 120.5,
        "queue_ms": 8.25,
        "timings": {
            "prompt_ms": 310.0,
            "predicted_ms": 820.5,
            "cache_n": 512,
            "prompt_n": 1024,
        },
        "swaps": 2,
        "peak_memory_mb": 8192.0,
        "lan_ms": 3.5,
    }
    out = inference_opt.extract_inference_telemetry(meta)
    assert set(TELEMETRY_FIELDS).issubset(out)
    assert out["load_ms"] == 120.5
    assert out["queue_ms"] == 8.25
    assert out["prefill_ms"] == 310.0
    assert out["generation_ms"] == 820.5
    assert out["swaps"] == 2
    assert out["cache_reuse"] == 0.5
    assert out["peak_memory_mb"] == 8192.0
    assert out["lan_ms"] == 3.5


def test_extract_telemetry_keyword_overrides_win():
    out = inference_opt.extract_inference_telemetry(
        {"swaps": 1, "peak_memory_mb": 100.0},
        lan_ms=12.5, swaps=0, peak_memory_mb=2048.5)
    assert out["lan_ms"] == 12.5
    assert out["swaps"] == 0  # known zero, not unknown
    assert out["peak_memory_mb"] == 2048.5


def test_extract_telemetry_ollama_nanoseconds_and_cache_flag():
    meta = {
        "load_duration": 2_500_000_000,
        "prompt_eval_duration": 400_000_000,
        "eval_duration": 1_500_000_000,
        "prompt_eval_count": 100,
        "eval_count": 50,
        "cache_n": 0,
    }
    out = inference_opt.extract_inference_telemetry(meta)
    assert out["load_ms"] == 2500.0
    assert out["prefill_ms"] == 400.0
    assert out["generation_ms"] == 1500.0
    assert out["cache_reuse"] is False
    assert out["queue_ms"] is None
    assert out["swaps"] is None


def test_unavailable_metrics_stay_none_never_zero():
    out = inference_opt.extract_inference_telemetry({})
    for field in TELEMETRY_FIELDS:
        assert field in out
        assert out[field] is None, field
    assert out["energy_wh"] is None
    assert out["energy_source"] == "unknown"

    # Explicit zeros are known measurements and preserved.
    zeros = inference_opt.extract_inference_telemetry({
        "load_ms": 0, "queue_ms": 0, "prefill_ms": 0, "generation_ms": 0,
        "swaps": 0, "peak_memory_mb": 0, "lan_ms": 0,
    })
    for field in ("load_ms", "queue_ms", "prefill_ms", "generation_ms",
                  "swaps", "peak_memory_mb", "lan_ms"):
        assert zeros[field] == 0, field


def test_energy_fields_are_labeled_measured_estimated_or_unknown():
    measured = inference_opt.extract_inference_telemetry({
        "energy_measured_wh": 1.25,
    })
    assert measured["energy_wh"] == 1.25
    assert measured["energy_source"] == "measured"

    estimated = inference_opt.extract_inference_telemetry({
        "energy": {"estimated_wh": 0.75, "source": "estimated"},
    })
    assert estimated["energy_wh"] == 0.75
    assert estimated["energy_source"] == "estimated"

    explicit = inference_opt.extract_inference_telemetry({
        "energy_wh": 0.5, "energy_source": "measured",
    })
    assert explicit["energy_wh"] == 0.5
    assert explicit["energy_source"] == "measured"

    unsourced = inference_opt.extract_inference_telemetry({
        "energy_wh": 0.4,
    })
    assert unsourced["energy_wh"] == 0.4
    assert unsourced["energy_source"] == "unknown"

    none = inference_opt.extract_inference_telemetry({})
    assert none["energy_wh"] is None
    assert none["energy_source"] == "unknown"


def test_inference_timings_dataclass_dict_roundtrip():
    timings = inference_opt.InferenceTimings(
        load_ms=10.0, prefill_ms=20.0, generation_ms=30.0,
        energy_source="estimated")
    as_dict = timings.to_dict()
    assert as_dict["load_ms"] == 10.0
    assert as_dict["queue_ms"] is None
    assert as_dict["energy_source"] == "estimated"
    assert timings["swaps"] is None
    assert "lan_ms" in as_dict


# ------------------------------------------------------- runtime fingerprints

KINDS = (
    "llama.cpp", "ollama", "lm_studio", "lemonade", "mlx_lm", "vllm",
    "sglang", "openai_compat",
)


def test_runtime_fingerprint_covers_all_runtimes_deterministically():
    for kind in KINDS:
        fp = inference_opt.runtime_fingerprint(
            kind, model="qwen", template="chatml", version="1.2.3",
            endpoint="http://127.0.0.1:8080/v1")
        assert isinstance(fp, dict)
        assert fp["server_kind"] == kind
        assert fp["kind"] == kind
        assert fp["model"] == "qwen"
        assert fp["template"] == "chatml"
        assert fp["version"] == "1.2.3"
        assert len(fp["fingerprint"]) == 64
        again = inference_opt.runtime_fingerprint(
            kind, model="qwen", template="chatml", version="1.2.3",
            endpoint="http://127.0.0.1:8080/v1/")
        assert again["fingerprint"] == fp["fingerprint"]


def test_runtime_fingerprint_aliases_and_input_drift():
    assert inference_opt.runtime_fingerprint("llama-server")["server_kind"] \
        == "llama.cpp"
    assert inference_opt.runtime_fingerprint("lmstudio")["server_kind"] \
        == "lm_studio"
    assert inference_opt.runtime_fingerprint("mlx-lm")["server_kind"] \
        == "mlx_lm"

    base = inference_opt.runtime_fingerprint("vllm", model="m", template="t",
                                             version="1", endpoint="http://x")
    variants = [
        inference_opt.runtime_fingerprint("vllm", model="m2", template="t",
                                          version="1", endpoint="http://x"),
        inference_opt.runtime_fingerprint("vllm", model="m", template="t2",
                                          version="1", endpoint="http://x"),
        inference_opt.runtime_fingerprint("vllm", model="m", template="t",
                                          version="2", endpoint="http://x"),
        inference_opt.runtime_fingerprint("vllm", model="m", template="t",
                                          version="1", endpoint="http://y"),
    ]
    for variant in variants:
        assert variant["fingerprint"] != base["fingerprint"]


def test_servers_module_exposes_runtime_fingerprint():
    fp = servers.runtime_fingerprint(
        "sglang", model="m", template="t", version="v", endpoint="http://x")
    assert fp["server_kind"] == "sglang"
    assert fp == inference_opt.runtime_fingerprint(
        "sglang", model="m", template="t", version="v", endpoint="http://x")


# ------------------------------------------------------- capability probing

def test_capability_probe_runtime_defaults_never_enable_options():
    for kind in KINDS:
        caps = inference_opt.probe_server_capabilities(kind)
        for name in ("grammar", "prompt_lookup", "speculative"):
            assert isinstance(caps[name], bool)
            assert caps["enabled"][name] is False
            assert caps[f"{name}_enabled"] is False
            assert caps["capabilities"][name]["enabled"] is False
        assert caps["options"] == {}
        assert caps["default_enabled"] is False
    llama = inference_opt.probe_server_capabilities("llama.cpp")
    assert llama["grammar"] is True
    assert llama["prompt_lookup"] is True
    assert llama["speculative"] is True
    ollama = inference_opt.probe_server_capabilities("ollama")
    assert ollama["grammar"] is True
    assert ollama["prompt_lookup"] is False
    assert ollama["speculative"] is False


def test_capability_probe_explicit_false_and_probe_response():
    caps = inference_opt.probe_server_capabilities(
        "llama.cpp",
        probe_response={
            "grammar": False,
            "supports_prompt_lookup": False,
            "speculative": "unsupported",
        })
    assert caps["grammar"] is False
    assert caps["prompt_lookup"] is False
    assert caps["speculative"] is False
    for name in ("grammar", "prompt_lookup", "speculative"):
        assert caps[name] is False
        assert caps[f"{name}_enabled"] is False
        assert caps["enabled"][name] is False
    assert caps["options"] == {}

    enabled = inference_opt.probe_server_capabilities(
        "openai_compat",
        probe_response={"capabilities": ["grammar", "prompt_lookup"]})
    assert enabled["grammar"] is True
    assert enabled["prompt_lookup"] is True
    assert enabled["speculative"] is False
    assert enabled["enabled"]["grammar"] is False
    assert enabled["options"] == {}


def test_capability_probe_error_text_marks_option_unsupported():
    rejected = inference_opt.probe_server_capabilities(
        "openai_compat",
        probe_response={
            "status_code": 400,
            "error": "unknown parameter prompt_lookup_num_tokens",
        })
    assert rejected["prompt_lookup"] is False
    assert rejected["enabled"]["prompt_lookup"] is False
    assert rejected["options"] == {}

    grammar_rejected = inference_opt.probe_server_capabilities(
        "llama.cpp",
        probe_response={"status_code": 422,
                        "error": "grammar response_format not supported"})
    assert grammar_rejected["grammar"] is False
    assert grammar_rejected["enabled"]["grammar"] is False


def test_servers_module_exposes_capability_probe():
    via_servers = servers.probe_server_capabilities(
        "ollama", probe_response={"grammar": False})
    assert via_servers["grammar"] is False
    assert via_servers["enabled"]["grammar"] is False
    assert via_servers == inference_opt.probe_server_capabilities(
        "ollama", probe_response={"grammar": False})
