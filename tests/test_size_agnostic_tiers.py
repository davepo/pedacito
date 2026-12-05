"""WP-8005: size-agnostic open-ended tier bands across the whole stack.

Hermetic and offline: band classification, MoE total-vs-active separation in
setup/inference/foundry, calibration + effective-context overrides, and the
scorecard's open-ended-vs-legacy tier acceptance are all pure function calls.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import foundry  # noqa: E402
from pedacito import inference_opt  # noqa: E402
from pedacito import mcp  # noqa: E402
from pedacito import scorecard  # noqa: E402
from pedacito import setup_wizard  # noqa: E402
from pedacito import tiers  # noqa: E402
from pedacito import tools  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.config import atomic_edits_enabled  # noqa: E402
from pedacito.config import capability_profile, is_local_moe  # noqa: E402


def _cfg(model, **kw):
    cfg = Config()
    cfg.model = model
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# ---------------------------------------------------------- band classification
def test_band_classification_22b_27b_35b_moe_40b_70b_104b_and_hosted():
    cases = {
        "qwen-22b": "15b-39b",
        "gemma-3-27b": "15b-39b",
        "qwen3-35b-a3b": "15b-39b",
        "some-40b": "40b+",
        "llama-3.3-70b": "40b+",
        "glm-104b": "40b+",
    }
    for model, expected in cases.items():
        assert tiers.resolve_model_band(_cfg(model)).band == expected, model

    # MoE total-vs-active: 35B-A3B is total 35 / active 3, never cramped to 4B.
    moe = tiers.resolve_model_band(_cfg("qwen3-35b-a3b"))
    assert moe.is_moe and moe.total_params_b == 35.0 and moe.active_params_b == 3.0
    assert moe.band == "15b-39b"

    # Qwen4 35B-A3B (GGUF filename spelling) is detected as local-moe and sits
    # in the 15b-39b band with total/active separated.
    qwen4 = tiers.resolve_model_band(_cfg("Qwen4-35B-A3B-GGUF-UD-IQ4_NL"))
    assert qwen4.is_moe and qwen4.total_params_b == 35.0 and qwen4.active_params_b == 3.0
    assert qwen4.band == "15b-39b"
    assert qwen4.legacy_tier == "local-moe"

    # The endpoints classifier itself names it local-moe (not local-dense).
    q4_cfg = _cfg("Qwen4-35B-A3B-GGUF-UD-IQ4_NL")
    assert is_local_moe(q4_cfg) is True
    assert capability_profile(q4_cfg) == "local-moe"

    hosted = Config()
    hosted.base_url = "https://api.openai.com/v1"
    hosted.context_tokens = 128000
    assert tiers.resolve_model_band(hosted).band == "hosted"


# ----------------------------- MoE total-vs-active in setup/inference/foundry
def test_moe_total_vs_active_params_separation_in_setup_inference_and_foundry():
    # setup wizard: the 15b-39b spec carries MoE total params for VRAM/RAM fit.
    spec = next(s for s in setup_wizard._TIER_SPECS if s.get("band") == "15b-39b")
    assert spec["total_params_b"] > spec["active_params_b"]
    assert spec["is_moe"] is True
    assert spec["min_vram_gb"] >= 15.0  # sized from TOTAL weights, not 3B active

    cfg = Config()
    cfg.model = "qwen3-35b-a3b"
    cfg.model_params_b = 35.0
    cfg.model_active_params_b = 3.0
    cfg.model_arch = "moe"

    total, active, is_moe = inference_opt.total_active_params(cfg)
    assert (total, active, is_moe) == (35.0, 3.0, True)
    # VRAM math uses TOTAL weights, not the active experts.
    assert inference_opt._model_size_gb(cfg) > 15.0

    # foundry: the VRAM/training estimate uses TOTAL params.
    assert foundry._total_params_b(cfg, "qwen3-35b-a3b") == 35.0
    dense = Config()
    dense.model = "qwen2.5-coder-7b"
    assert foundry._total_params_b(dense, "qwen2.5-coder-7b") == 7.0


# --------------------------- calibration + effective-context overrides
def test_calibration_and_effective_context_override_param_heuristics():
    base = _cfg("qwen2.5-coder-7b", context_tokens=16384)
    band = tiers.resolve_model_band(base)
    assert band.routing_strictness == "deterministic" and band.mcp_max_active_tools == 4

    # a strong card promotes strictness + tool budget one notch
    strong = tiers.resolve_model_band(
        base, card={"measured": {"overall": 0.9, "tool_choice_native": 0.9}})
    assert strong.routing_strictness == "hybrid"
    assert strong.mcp_max_active_tools == 6

    # a weak card tightens to deterministic
    weak = tiers.resolve_model_band(
        base, card={"measured": {"overall": 0.4, "tool_choice_native": 0.5}})
    assert weak.routing_strictness == "deterministic"

    # effective context scales the 40b+ band
    big = _cfg("llama-3.3-70b", context_tokens=65536)
    assert (tiers.resolve_model_band(big).eocc_ceiling_tokens,
            tiers.resolve_model_band(big).eocc_trigger_tokens) == (32768, 24576)
    small = _cfg("llama-3.3-70b", context_tokens=32768)
    assert (tiers.resolve_model_band(small).eocc_ceiling_tokens,
            tiers.resolve_model_band(small).eocc_trigger_tokens) == (24576, 18432)

    # explicit overrides win but are clamped below the effective window
    override = _cfg("qwen2.5-coder-7b", context_tokens=8192,
                    eocc_ceiling_tokens=100_000, eocc_trigger_tokens=90_000)
    ob = tiers.resolve_model_band(override)
    assert ob.eocc_ceiling_tokens <= 8192
    assert ob.eocc_trigger_tokens <= ob.eocc_ceiling_tokens


# ---------------- 27B/35B get atomic edits + MCP tool search + codemode
def test_27b_35b_models_receive_atomic_edits_mcp_tool_search_and_codemode(monkeypatch):
    for model in ("gemma-3-27b", "qwen3-35b-a3b", "qwen-22b", "qwen-32b"):
        cfg = _cfg(model)
        assert atomic_edits_enabled(cfg) is True, model
        assert mcp.active_tool_cap(cfg) == 6, model
        # never cramped: a 15b-39b model keeps the full context-saving tool set
        # even when its prompt pack is "small".
        assert tools._tier_gate(cfg, "small") == (False, False), model

    # 40b+ / hosted keep legacy atomic edits (no staged batch).
    assert atomic_edits_enabled(_cfg("llama-3.3-70b")) is False
    hosted = Config()
    hosted.base_url = "https://api.openai.com/v1"
    assert atomic_edits_enabled(hosted) is False
    assert mcp.active_tool_cap(hosted) == 8

    # codemode is offered for 27B/35B once opted in (band never locks it out).
    monkeypatch.setattr(mcp, "named_servers", lambda cfg: {"s": {"cmd": "x"}})
    for model in ("gemma-3-27b", "qwen3-35b-a3b"):
        cfg = _cfg(model)
        cfg.mcp_codemode = True
        assert tools._mcp_code_offered(cfg) is True, model


# --------------------------------- scorecard open-ended + legacy tier names
def test_scorecard_accepts_open_ended_and_legacy_tiers():
    assert scorecard.SCORECARD_BANDS == ("<=14b", "15b-39b", "40b+", "hosted")
    # normalize accepts legacy canonical names unchanged and maps bands.
    assert scorecard.normalize_scorecard_tier("4b-9b") == "4b-9b"
    assert scorecard.normalize_scorecard_tier("<=14b") == "4b-9b"
    assert scorecard.normalize_scorecard_tier("15b-39b") == "24b-32b-moe"
    assert scorecard.normalize_scorecard_tier("40b+") == "24b-32b-moe"
    assert scorecard.normalize_scorecard_tier("hosted") == "hosted-frontier"
    assert scorecard.normalize_scorecard_tier("bogus") == ""

    # build_scorecard accepts open-ended band names and normalizes on write.
    runs = [
        {"tier": "<=14b", "model": "m1", "language": "python", "passed": True},
        {"tier": "hosted", "model": "m2", "language": "go", "passed": True},
    ]
    card = scorecard.build_scorecard(runs, tiers=("<=14b", "hosted"),
                                     languages=("python", "go"))
    assert sorted(e["tier"] for e in card["entries"]) == ["4b-9b", "hosted-frontier"]
    assert scorecard.validate_scorecard(card) == []

    # validate_scorecard accepts a hand-written card using band names.
    band_card = {
        "schema_version": 1, "generated_at": "", "pedacito_version": "",
        "tiers": ["<=14b"], "languages": ["python"],
        "entries": [{"tier": "<=14b", "model": "m", "language": "python",
                     "tasks_total": 0, "tasks_passed": 0, "pass_rate": 0.0,
                     "first_apply_clean_rate": 0.0, "median_tokens": 0,
                     "median_seconds": 0.0, "kv_cache_hit_pct": 0.0}],
    }
    assert scorecard.validate_scorecard(band_card) == []


# ------------------------- Major 1: tier-aware MCP relevant-tool cap
def test_mcp_relevant_tools_honors_band_cap(monkeypatch):
    descriptors = [
        {"server": "srv", "name": f"search_docs_{i}",
         "description": "search repository documentation index"}
        for i in range(10)
    ]
    monkeypatch.setattr(mcp, "named_servers", lambda cfg: {"srv": {"cmd": "x"}})
    monkeypatch.setattr(mcp, "list_mcp_tools", lambda cfg: descriptors)

    for model, expected_cap in (
        ("qwen2.5-coder-7b", 4),
        ("gemma-3-27b", 6),
        ("qwen3-35b-a3b", 6),
        ("llama-3.3-70b", 8),
    ):
        cfg = _cfg(model)
        cfg._task_text = "search repository documentation index"
        got = tools._mcp_relevant_tools(cfg)
        assert len(got) == expected_cap, (model, len(got))

    hosted = Config()
    hosted.base_url = "https://api.openai.com/v1"
    hosted._task_text = "search repository documentation index"
    assert len(tools._mcp_relevant_tools(hosted)) == 8


# ----------------- Blocker 2: explicit tier & unconfigured Config() fallback
def test_atomic_edits_explicit_tier_and_unconfigured_default():
    assert atomic_edits_enabled(Config()) is False
    for tier in ("tiny", "small", "medium"):
        cfg = Config()
        cfg.tier = tier
        assert atomic_edits_enabled(cfg) is True, tier
    for tier in ("large", "local-moe", "hosted", ""):
        cfg = Config()
        cfg.tier = tier
        assert atomic_edits_enabled(cfg) is False, tier
    hosted = Config()
    hosted.tier = "small"
    hosted.base_url = "https://api.openai.com/v1"
    assert atomic_edits_enabled(hosted) is False
