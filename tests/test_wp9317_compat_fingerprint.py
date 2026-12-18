"""WP-9317 P1 (slice 17A): the versioned compatibility fingerprint, its
data-only diagnostics, and the model/template negative control.

Hermetic: scripted clients and isolated card storage only -- no network, no
real model server, no product hosted traffic.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import inference_opt, modelcard, profiles
from pedacito.config import Config

ENDPOINT = "http://localhost:11434/v1"


def _cfg(**kw):
    cfg = Config()
    cfg.base_url = kw.pop("base_url", ENDPOINT)
    cfg.model = kw.pop("model", "qwen3:14b")
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _save_card(model, url=ENDPOINT, overall=0.8, tok=30.0,
               size=9_000_000_000, ctx=32768):
    card = {"version": modelcard.CARD_VERSION,
            "key": f"{url.rstrip('/')}|{model}", "ts": time.time(),
            "model": model, "url": url,
            "measured": {"overall": overall, "tok_per_s": tok,
                         "size_bytes": size, "context_length": ctx},
            "choices": {"temperature": 0.3}, "notes": [], "repeats": 3,
            "seconds": 1.0}
    modelcard.save_card(card)
    return card


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated model-card storage (never the real user's cards)."""
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


# ------------------------------------------------------------ the fingerprint
def test_all_seven_dimensions_carry_provenance():
    cfg = _cfg(model_size_bytes=9_000_000_000, k_cache_quant="q4_0")
    info = {"context_length": 32768, "quantization": "Q4_K_M",
            "runtime": "llamacpp", "template": "chatml"}
    fp = inference_opt.compatibility_fingerprint(cfg, info=info)
    assert fp["version"] == inference_opt.COMPAT_VERSION
    assert tuple(fp["fields"]) == inference_opt.COMPAT_DIMENSIONS
    for name, field in fp["fields"].items():
        assert field["status"] in (inference_opt.MEASURED,
                                   inference_opt.ESTIMATED,
                                   inference_opt.UNAVAILABLE), name
        if field["status"] != inference_opt.UNAVAILABLE:
            assert field["provenance"].strip(), name
            assert inference_opt._compat_has_value(field["value"]), name
    # server evidence is measured; configuration alone is estimated
    assert fp["fields"]["model"]["status"] == inference_opt.ESTIMATED
    assert fp["fields"]["quantization"]["status"] == inference_opt.MEASURED
    assert fp["fields"]["endpoint_runtime"]["status"] == inference_opt.MEASURED
    assert fp["fields"]["template"]["status"] == inference_opt.MEASURED
    assert fp["fields"]["context"]["status"] == inference_opt.MEASURED
    assert fp["fields"]["kv_cache_headroom"]["status"] == inference_opt.ESTIMATED


def test_provenance_statuses_track_the_evidence():
    bare = _cfg(base_url="", model="")
    fp = inference_opt.compatibility_fingerprint(bare)
    for name in ("model", "quantization", "endpoint_runtime", "template",
                 "reasoning_parser", "kv_cache_headroom"):
        assert fp["fields"][name]["status"] == inference_opt.UNAVAILABLE, name
        assert fp["fields"][name]["value"] in ("", {}, 0), name
    # the default Config pins context_tokens: an estimated pin, not measured
    assert fp["fields"]["context"]["status"] == inference_opt.ESTIMATED

    cfg = _cfg()
    fp = inference_opt.compatibility_fingerprint(
        cfg, info={"model": "qwen3-14b-q4_k_m", "context_length": 16384})
    assert fp["fields"]["model"]["status"] == inference_opt.MEASURED
    assert fp["fields"]["model"]["value"] == "qwen3-14b-q4_k_m"
    assert fp["fields"]["context"]["status"] == inference_opt.MEASURED

    # a configured model_quant / server_kind is estimated, never measured
    cfg = _cfg(model_quant="Q8_0", server_kind="llama-server")
    fp = inference_opt.compatibility_fingerprint(cfg)
    assert fp["fields"]["quantization"]["status"] == inference_opt.ESTIMATED
    assert fp["fields"]["quantization"]["value"] == "q8_0"
    assert fp["fields"]["endpoint_runtime"]["status"] == inference_opt.ESTIMATED
    assert fp["fields"]["endpoint_runtime"]["value"]["runtime"] == "llama.cpp"

    # a discovery label measures the runtime even without server metadata
    fp = inference_opt.compatibility_fingerprint(cfg, label="LM Studio")
    assert fp["fields"]["endpoint_runtime"]["status"] == inference_opt.MEASURED
    assert fp["fields"]["endpoint_runtime"]["value"]["runtime"] == "lm_studio"


def test_fingerprint_is_deterministic_and_json_serializable():
    cfg = _cfg(model_size_bytes=9_000_000_000)
    a = inference_opt.compatibility_fingerprint(cfg,
                                                info={"context_length": 32768})
    b = inference_opt.compatibility_fingerprint(cfg,
                                                info={"context_length": 32768})
    assert a == b
    assert len(a["digest"]) == 64
    assert json.loads(json.dumps(a)) == a


def test_endpoint_spellings_of_one_server_fingerprint_once():
    a = inference_opt.compatibility_fingerprint(
        _cfg(base_url="http://localhost:11434/v1", model="m"))
    b = inference_opt.compatibility_fingerprint(
        _cfg(base_url="http://127.0.0.1:11434", model="m"))
    assert a["digest"] == b["digest"]


def test_reasoning_parser_provenance():
    verified = {"thinking_mode": "low",
                "thinking_wire_mechanism": "reasoning_effort",
                "thinking_verified": True}
    fp = inference_opt.compatibility_fingerprint(_cfg(), thinking=verified)
    field = fp["fields"]["reasoning_parser"]
    assert field["status"] == inference_opt.MEASURED
    assert field["value"] == {"mode": "low", "wire": "reasoning_effort"}
    # the same spec on a card that was never live-verified is an estimate
    unverified = dict(verified, thinking_verified=False)
    fp = inference_opt.compatibility_fingerprint(_cfg(), card=unverified)
    assert fp["fields"]["reasoning_parser"]["status"] == inference_opt.ESTIMATED
    # the live probe wins over the card
    fp = inference_opt.compatibility_fingerprint(
        _cfg(), card={"thinking_mode": "none"}, thinking=verified)
    assert fp["fields"]["reasoning_parser"]["value"]["mode"] == "low"
    fp = inference_opt.compatibility_fingerprint(_cfg())
    assert fp["fields"]["reasoning_parser"]["status"] \
        == inference_opt.UNAVAILABLE


def test_kv_headroom_provenance():
    measured = inference_opt.compatibility_fingerprint(
        _cfg(kv_cache_bytes_per_token=4096))
    assert measured["fields"]["kv_cache_headroom"]["status"] \
        == inference_opt.MEASURED
    assert measured["fields"]["kv_cache_headroom"]["value"] == 4096
    estimated = inference_opt.compatibility_fingerprint(
        _cfg(model_size_bytes=9_000_000_000, k_cache_quant="q4_0"))
    assert estimated["fields"]["kv_cache_headroom"]["status"] \
        == inference_opt.ESTIMATED
    assert estimated["fields"]["kv_cache_headroom"]["value"] > 0
    bare = inference_opt.compatibility_fingerprint(_cfg())
    assert bare["fields"]["kv_cache_headroom"]["status"] \
        == inference_opt.UNAVAILABLE


# ------------------------------------------------------- data-only diagnostics
def test_diagnostics_are_data_only_and_deterministic(tmp_path):
    cfg = _cfg(model_size_bytes=9_000_000_000, vram_gb=24, k_cache_quant="q4_0")
    diag = inference_opt.compatibility_diagnostics(cfg,
                                                   info={"context_length": 32768})
    again = inference_opt.compatibility_diagnostics(cfg,
                                                    info={"context_length": 32768})
    assert json.loads(json.dumps(diag)) == diag      # plain JSON data
    assert diag == again                             # no timestamps, no state
    assert diag["version"] == inference_opt.COMPAT_VERSION
    assert diag["digest"] == diag["fingerprint"]["digest"]
    assert set(diag["headroom"]) == {"kv_bytes_per_token", "context_tokens_fit"}
    assert diag["headroom"]["kv_bytes_per_token"]["status"] \
        == inference_opt.ESTIMATED
    assert diag["headroom"]["context_tokens_fit"]["value"] > 0
    assert diag["headroom"]["context_tokens_fit"]["status"] \
        == inference_opt.ESTIMATED
    assert all(isinstance(w, str) for w in diag["warnings"])
    # nothing was written anywhere under tmp_path
    assert not list(tmp_path.rglob("*"))


def test_diagnostics_warn_on_an_unknown_kv_cost_and_a_tiny_reasoning_window():
    # no model size, no VRAM: KV cost unknown; a 4k pin under a verified
    # reasoning parser: the small-window warning.
    cfg = _cfg(base_url="", context_tokens=4096)
    card = {"thinking_mode": "low", "thinking_wire_mechanism": "reasoning_effort",
            "thinking_verified": True}
    diag = inference_opt.compatibility_diagnostics(cfg, card=card)
    joined = " ".join(diag["warnings"])
    assert "KV cache cost is unknown" in joined
    assert "small for a reasoning model" in joined


# ------------------------------------------- negative control (WP-9317 P1 item 4)
def test_model_change_behind_same_endpoint_invalidates_recommendation():
    before = inference_opt.compatibility_fingerprint(
        _cfg(base_url=ENDPOINT, model="qwen3:14b"))
    saved = {"version": before["version"], "digest": before["digest"],
             "fields": before["fields"]}
    assert inference_opt.recommendation_status(saved, before)["valid"] is True
    # the SAME endpoint now serves another model
    after = inference_opt.compatibility_fingerprint(
        _cfg(base_url=ENDPOINT, model="llama3:8b"))
    assert after["digest"] != before["digest"]
    status = inference_opt.recommendation_status(saved, after)
    assert status["valid"] is False
    assert "model" in status["changed"]


def test_template_change_behind_same_endpoint_invalidates_recommendation():
    before = inference_opt.compatibility_fingerprint(
        _cfg(base_url=ENDPOINT, chat_template="chatml"))
    saved = {"version": before["version"], "digest": before["digest"],
             "fields": before["fields"]}
    assert inference_opt.recommendation_status(saved, before)["valid"] is True
    # the SAME endpoint now serves another chat template
    after = inference_opt.compatibility_fingerprint(
        _cfg(base_url=ENDPOINT, chat_template="gemma"))
    assert after["digest"] != before["digest"]
    status = inference_opt.recommendation_status(saved, after)
    assert status["valid"] is False
    assert "template" in status["changed"]


def test_identical_evidence_keeps_recommendation_valid():
    cfg = _cfg(base_url=ENDPOINT, model="qwen3:14b")
    fp = inference_opt.compatibility_fingerprint(cfg)
    saved = {"version": fp["version"], "digest": fp["digest"],
             "fields": fp["fields"]}
    status = inference_opt.recommendation_status(
        saved, inference_opt.compatibility_fingerprint(cfg))
    assert status["valid"] is True
    assert status["changed"] == []


def test_quant_and_context_changes_also_invalidate():
    before = inference_opt.compatibility_fingerprint(
        _cfg(model="m@q4_k_m", context_tokens=8192))
    saved = {"version": before["version"], "digest": before["digest"],
             "fields": before["fields"]}
    after = inference_opt.compatibility_fingerprint(
        _cfg(model="m@q8_0", context_tokens=8192))
    status = inference_opt.recommendation_status(saved, after)
    assert status["valid"] is False
    assert "quantization" in status["changed"]
    before = inference_opt.compatibility_fingerprint(
        _cfg(model="m", context_tokens=8192))
    saved = {"version": before["version"], "digest": before["digest"],
             "fields": before["fields"]}
    after = inference_opt.compatibility_fingerprint(
        _cfg(model="m", context_tokens=16384))
    status = inference_opt.recommendation_status(saved, after)
    assert status["valid"] is False
    assert "context" in status["changed"]


def test_recommendation_gate_rejects_missing_and_old_records():
    fp = inference_opt.compatibility_fingerprint(_cfg())
    assert inference_opt.recommendation_status(None, fp)["valid"] is False
    assert inference_opt.recommendation_status({}, fp)["valid"] is False
    assert inference_opt.recommendation_status(
        fp, {"version": 1, "fields": {}})["valid"] is False
    saved = {"version": 0, "digest": fp["digest"], "fields": fp["fields"]}
    status = inference_opt.recommendation_status(saved, fp)
    assert status["valid"] is False
    assert "version" in status["reason"].lower()


# ------------------------------------------------- integration: profiles + cards
def _profiles_cfg():
    cfg = Config()
    cfg.base_url = ENDPOINT
    cfg.model = "qwen3:14b"
    cfg.vram_gb = 24
    cfg.profiles = {"worker": {"model": "qwen3:14b", "base_url": ENDPOINT,
                               "tier": "medium", "vram_gb": 24}}
    cfg.active_profile = "worker"
    return cfg


def test_profile_rows_carry_the_compat_diagnostics(home):
    _save_card("qwen3:14b")
    cfg = _profiles_cfg()
    rows = profiles.list_profiles(cfg)
    diag = rows[0]["compat"]
    assert diag["version"] == inference_opt.COMPAT_VERSION
    assert len(diag["digest"]) == 64
    assert diag["fingerprint"]["fields"]["model"]["value"] == "qwen3:14b"
    # the card's measured window is measured evidence on the row
    assert diag["fingerprint"]["fields"]["context"]["status"] \
        == inference_opt.MEASURED


def test_recommendations_carry_the_compat_digest_and_invalidate_on_model_change(
        home):
    _save_card("qwen3:14b")
    cfg = _profiles_cfg()
    rows = profiles.list_profiles(cfg)
    recs = profiles.recommend(rows)
    assert recs["default_profile"].get("name") == "worker"
    saved = recs["default_profile"]["compat_digest"]
    assert saved == rows[0]["compat"]["digest"]
    assert inference_opt.recommendation_status(
        rows[0]["compat"], rows[0]["compat"])["valid"] is True
    # the server behind the SAME endpoint now serves another model
    cfg.profiles["worker"]["model"] = "llama3:8b"
    cfg.model = "llama3:8b"
    after = profiles.list_profiles(cfg)
    status = inference_opt.recommendation_status(rows[0]["compat"],
                                                 after[0]["compat"])
    assert status["valid"] is False
    assert "model" in status["changed"]
    # a bare digest record still invalidates (no fields to attribute)
    status = inference_opt.recommendation_status(
        {"version": inference_opt.COMPAT_VERSION, "digest": saved},
        after[0]["compat"])
    assert status["valid"] is False
    assert status["changed"] == []


def test_recommendation_digest_survives_an_endpoint_spelling_change(home):
    # no card involved: every dimension comes from the profile config, so the
    # endpoint spelling is the only thing that changes.
    cfg = _profiles_cfg()
    saved = profiles.list_profiles(cfg)[0]["compat"]
    # the same server spelled the other way keeps the recommendation valid
    cfg.profiles["worker"]["base_url"] = "http://127.0.0.1:11434"
    cfg.base_url = "http://127.0.0.1:11434"
    after = profiles.list_profiles(cfg)[0]
    assert inference_opt.recommendation_status(saved, after["compat"])["valid"] \
        is True


class _ScriptedClient:
    """Canned answers for the quick calibration suite; never touches a network."""

    chars_per_token = 3.2
    stats = {"completion_tokens": 0, "seconds": 0.0}
    last_finish_reason = "stop"
    last_reasoning_chars = 0

    def chat_json(self, messages, schema, max_tokens, **kw):
        return {"action": "done"}

    def chat(self, messages, max_tokens, **kw):
        return "ok"

    def model_info(self, model=None):
        return {"context_length": 32768}


def test_calibrated_card_carries_the_compat_fingerprint():
    cfg = _cfg(model="qwen3:14b")
    card = modelcard.calibrate(_ScriptedClient(), cfg, verbose=False,
                               quick=True)
    compat = card.get("compat")
    assert isinstance(compat, dict) and compat
    assert compat["version"] == inference_opt.COMPAT_VERSION
    assert compat["digest"] == compat["fingerprint"]["digest"]
    fields = compat["fingerprint"]["fields"]
    assert fields["model"]["status"] == inference_opt.ESTIMATED
    assert fields["context"]["status"] == inference_opt.MEASURED
    # the saved recommendation (choices) is only valid while the fingerprint
    # agrees: a template change behind the same endpoint flips it
    saved = {"version": compat["version"], "digest": compat["digest"],
             "fields": fields}
    cfg.chat_template = "gemma"
    after = inference_opt.compatibility_fingerprint(cfg,
                                                    info={"context_length": 32768})
    assert inference_opt.recommendation_status(saved, after)["valid"] is False


def test_micro_calibrate_carries_the_compat_fingerprint():
    # a dead client yields partial fields, never an exception (Tier-0 contract)
    out = modelcard.micro_calibrate(object(), _cfg(model="qwen3:14b"))
    compat = out.get("compat")
    assert isinstance(compat, dict) and compat
    assert compat["version"] == inference_opt.COMPAT_VERSION
    assert compat["fingerprint"]["fields"]["model"]["value"] == "qwen3:14b"
    assert out["chats_ok"] == 0
