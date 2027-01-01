"""Calibration badges, hosted lockout, architecture defaults, the three new
specialty probes, `calibrate --all`, and live telemetry (the D1-D7 pass).

Hermetic: scripted clients, monkeypatched card storage and unload calls, and
the shared GUI server fixture -- no network, no real model server.
"""
# `gui` below is test_gui's server fixture: pytest hands it to each test as a
# parameter, which ruff otherwise reads as a redefinition.
# ruff: noqa: F811
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import arch_defaults, cli, modelcard, profiles, roles
from pedacito import config as config_mod
from pedacito import llm as llm_mod
from pedacito.config import Config
from pedacito.gui import core, jobs
from test_gui import gui  # noqa: F401  (the shared server fixture)

LOCAL = "http://127.0.0.1:11434/v1"
HOSTED = "https://api.deepseek.com/v1"

REFUSAL = ("Calibration is only for local models. Profile '{name}' ({model}) "
           "is a hosted provider model and uses provider-table defaults "
           "automatically.")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated model-card storage (never the real user's cards)."""
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _card(model, url=LOCAL, overall=0.88, ts=None, version=None):
    card = {"version": modelcard.CARD_VERSION if version is None else version,
            "key": f"{url.rstrip('/')}|{model}",
            "ts": time.time() if ts is None else ts,
            "model": model, "url": url,
            "measured": {"overall": overall},
            "choices": {"prompt_pack": "coder", "temperature": 0.1},
            "notes": [], "repeats": 3, "seconds": 1.0}
    modelcard.save_card(card)
    return card


def _cfg(model="qwen2.5-coder-14b", url=LOCAL, **kw):
    cfg = Config()
    cfg.base_url = url
    cfg.model = model
    cfg.vram_gb = 24
    cfg.sources = {}
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


# ------------------------------------------------------- D2: hosted lockout

def test_cli_calibrate_refuses_hosted_with_exit_2(capsys):
    cfg = _cfg(model="deepseek-chat", url=HOSTED, active_profile="cloud")
    args = SimpleNamespace(all=False, recalibrate=False, quick=True,
                           repeats=None)
    assert cli._cmd_calibrate(args, cfg) == 2
    err = capsys.readouterr().err
    assert REFUSAL.format(name="cloud", model="deepseek-chat") in err


def test_cli_calibrate_refusal_names_default_without_profile(capsys):
    cfg = _cfg(model="deepseek-chat", url=HOSTED)
    args = SimpleNamespace(all=False, recalibrate=False, quick=True,
                           repeats=None)
    assert cli._cmd_calibrate(args, cfg) == 2
    assert REFUSAL.format(name="(default)", model="deepseek-chat") \
        in capsys.readouterr().err


def test_hosted_predicate_is_endpoint_based_not_tier():
    # a local GGUF with a hosted-sounding name (and tier) stays local
    cfg = _cfg(model="deepseek-coder-6.7b", url=LOCAL, active_profile="box")
    cfg.profiles = {"box": {"model": "deepseek-coder-6.7b", "tier": "hosted"}}
    assert roles.profile_is_hosted(cfg, "box") is False
    cfg.profiles["cloud"] = {"model": "deepseek-chat", "base_url": HOSTED}
    assert roles.profile_is_hosted(cfg, "cloud") is True


def _write_cfg(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


MIXED_CFG = '''\
vram_gb = 24
auto_fit = false
base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5-coder-14b"

[profiles.localcoder]
base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5-coder-14b"

[profiles.localgemma]
base_url = "http://127.0.0.1:11434/v1"
model = "gemma-3-12b-it"

[profiles.cloud]
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
'''


class _FakeClient:
    """Stands in for LLMClient: no network, records its config."""

    def __init__(self, cfg):
        self.cfg = cfg

    def check(self, warn=True):
        pass

    def warmup(self):
        pass


def _patch_calibration(monkeypatch, calls):
    def fake_calibrate(client, cfg, verbose=True, quick=False, repeats=None):
        calls.append(cfg.model)
        return {"version": modelcard.CARD_VERSION,
                "key": modelcard.card_key(cfg), "ts": time.time(),
                "model": cfg.model, "url": cfg.base_url,
                "measured": {"overall": 0.9}, "choices": {}, "notes": [],
                "repeats": 1, "seconds": 0.1}

    monkeypatch.setattr(cli, "LLMClient", _FakeClient)
    monkeypatch.setattr(jobs, "LLMClient", _FakeClient)
    monkeypatch.setattr(modelcard, "calibrate", fake_calibrate)
    monkeypatch.setattr(llm_mod, "unload_model", lambda client: "")


def test_calibrate_all_skips_hosted_and_saves_each_card(tmp_path, monkeypatch,
                                                        capsys):
    cfgfile = tmp_path / "config.toml"
    _write_cfg(cfgfile, MIXED_CFG)
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    rc = cli.main(["calibrate", "--all", "-y", "--config", str(cfgfile)])
    assert rc == 0
    assert calls == ["qwen2.5-coder-14b", "gemma-3-12b-it"]
    assert "hosted" in capsys.readouterr().err.lower()   # the skip note
    saved = json.loads((config_mod.USER_CONFIG.parent / "model_cards.json")
                       .read_text(encoding="utf-8"))
    assert len(saved) == 2                   # one card per local profile
    assert not any("deepseek-chat" in k for k in saved)


def test_calibrate_all_skips_fresh_cards_unless_recalibrate(tmp_path,
                                                            monkeypatch):
    cfgfile = tmp_path / "config.toml"
    _write_cfg(cfgfile, MIXED_CFG)
    _card("qwen2.5-coder-14b")               # fresh card for the first profile
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    assert cli.main(["calibrate", "--all", "-y",
                     "--config", str(cfgfile)]) == 0
    assert calls == ["gemma-3-12b-it"]
    calls.clear()
    assert cli.main(["calibrate", "--all", "-y", "--recalibrate",
                     "--config", str(cfgfile)]) == 0
    assert calls == ["qwen2.5-coder-14b", "gemma-3-12b-it"]


def test_calibrate_all_confirmation_prompt_exact(tmp_path, monkeypatch,
                                                 capsys):
    cfgfile = tmp_path / "config.toml"
    _write_cfg(cfgfile, MIXED_CFG)
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    prompts: list[str] = []

    class Tty:
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr("builtins.input",
                        lambda prompt="": prompts.append(prompt) or "n")
    assert cli.main(["calibrate", "--all", "--config", str(cfgfile)]) == 0
    assert calls == []                        # declined: nothing ran
    assert prompts == [
        "Calibrate 2 local model profile(s) (localcoder, localgemma)? "
        "This loads each model in turn and may take several minutes. [y/N] "]
    # a 'y' proceeds
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert cli.main(["calibrate", "--all", "--config", str(cfgfile)]) == 0
    assert calls == ["qwen2.5-coder-14b", "gemma-3-12b-it"]


def test_calibrate_all_unloads_between_models(tmp_path, monkeypatch):
    cfgfile = tmp_path / "config.toml"
    _write_cfg(cfgfile, MIXED_CFG)
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    unloaded: list[str] = []
    monkeypatch.setattr(llm_mod, "unload_model",
                        lambda client: unloaded.append(client.cfg.model) or "")
    assert cli.main(["calibrate", "--all", "-y",
                     "--config", str(cfgfile)]) == 0
    assert unloaded == ["qwen2.5-coder-14b", "gemma-3-12b-it"]


def test_calibrate_all_continues_when_one_profile_fails(tmp_path, monkeypatch,
                                                      capsys):
    """One failing profile (e.g. an always-thinking or OCR/audio model) must
    unload cleanly, log the error, and let the rest of the batch finish."""
    cfgfile = tmp_path / "config.toml"
    _write_cfg(cfgfile, MIXED_CFG)
    calls: list[str] = []
    unloaded: list[str] = []

    class FlakyClient(_FakeClient):
        def warmup(self):
            if self.cfg.model == "qwen2.5-coder-14b":
                raise llm_mod.LLMError("model always reasons")

    monkeypatch.setattr(cli, "LLMClient", FlakyClient)
    monkeypatch.setattr(llm_mod, "unload_model",
                        lambda client: unloaded.append(client.cfg.model) or "")

    def fake_cal(client, cfg, verbose=True, quick=False, repeats=None):
        calls.append(cfg.model)
        return _card(cfg.model)

    monkeypatch.setattr(modelcard, "calibrate", fake_cal)
    rc = cli.main(["calibrate", "--all", "-y", "--config", str(cfgfile)])
    assert rc == 0
    assert calls == ["gemma-3-12b-it"]
    assert unloaded == ["qwen2.5-coder-14b", "gemma-3-12b-it"]
    out = capsys.readouterr()
    assert "failed" in out.err.lower()
    assert "1 of 2" in out.out


def test_gui_calibrate_refuses_hosted(gui):
    _write_cfg(gui.cfg_path, MIXED_CFG)
    for path in ("/api/models/calibrate", "/api/calibrate"):
        status, j = gui.post(path, {"profile": "cloud", "mode": "quick"})
        assert status == 400 and j["ok"] is False
        assert j["detail"] == REFUSAL.format(name="cloud",
                                             model="deepseek-chat")
    # a local profile still starts the job
    status, j = gui.post("/api/calibrate", {"profile": "localcoder",
                                            "mode": "quick"})
    assert status in (202, 409)
    gui.wait_idle(30)


def test_gui_settings_payload_marks_hosted_and_calibrate_all_excludes(gui,
                                                                      monkeypatch):
    _write_cfg(gui.cfg_path, MIXED_CFG)
    _card("qwen2.5-coder-14b")
    status, j = gui.get("/api/settings")
    assert status == 200
    cal = j["calibration"]
    assert cal["cloud"]["is_hosted"] is True
    assert cal["localcoder"]["is_hosted"] is False
    assert cal["localcoder"]["calibrated"] is True
    assert cal["localgemma"]["calibrated"] is False
    # the batch job walks the local profiles only
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    status, j = gui.post("/api/calibrate/all", {"recalibrate": False})
    assert status == 202 and j["ok"]
    assert gui.wait_idle(30)
    assert calls == ["gemma-3-12b-it"]       # localcoder has a fresh card


def test_gui_calibrate_all_null_profiles_keeps_all_local_behavior(gui,
                                                                  monkeypatch):
    _write_cfg(gui.cfg_path, MIXED_CFG)
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    status, j = gui.post("/api/calibrate/all", {
        "profiles": None, "recalibrate": True,
    })
    assert status == 202 and j["ok"]
    assert gui.wait_idle(30)
    assert calls == ["qwen2.5-coder-14b", "gemma-3-12b-it"]


def test_gui_calibrate_multiple_filters_requested_profiles(gui, monkeypatch):
    _write_cfg(gui.cfg_path, MIXED_CFG)
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    status, j = gui.post("/api/calibrate/all", {
        "profiles": ["localgemma", "cloud", "not-a-profile"],
        "recalibrate": True,
    })
    assert status == 202 and j["ok"]
    assert gui.wait_idle(30)
    assert calls == ["gemma-3-12b-it"]


def test_gui_calibrate_multiple_empty_selection_is_refused(gui, monkeypatch):
    _write_cfg(gui.cfg_path, MIXED_CFG)
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    status, j = gui.post("/api/calibrate/all", {"profiles": []})
    assert status == 400 and j["ok"] is False
    assert j["detail"].startswith("No valid local profile(s) matched:")
    assert "no profiles were selected" in j["detail"]
    assert calls == []                       # no job was ever spawned


def test_gui_calibrate_all_unknown_profiles_is_refused(gui, monkeypatch):
    _write_cfg(gui.cfg_path, MIXED_CFG)
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    status, j = gui.post("/api/calibrate/all", {
        "profiles": ["nonexistent-profile", "also-missing"],
        "mode": "quick",
    })
    assert status == 400 and j["ok"] is False
    assert j["detail"].startswith("No valid local profile(s) matched:")
    assert "nonexistent-profile" in j["detail"]
    assert "also-missing" in j["detail"]
    assert "unknown" in j["detail"].lower()
    assert calls == []


def test_gui_calibrate_all_only_hosted_profiles_is_refused(gui, monkeypatch):
    _write_cfg(gui.cfg_path, MIXED_CFG)
    calls: list[str] = []
    _patch_calibration(monkeypatch, calls)
    status, j = gui.post("/api/calibrate/all", {"profiles": ["cloud"]})
    assert status == 400 and j["ok"] is False
    assert j["detail"].startswith("No valid local profile(s) matched:")
    assert "cloud" in j["detail"]
    assert "hosted" in j["detail"].lower()
    assert calls == []


def test_models_scan_never_calibrates_hosted(tmp_path, monkeypatch, capsys):
    from pedacito import discovery
    monkeypatch.setattr(discovery, "DEFAULT_PORTS", ())
    monkeypatch.setattr(cli, "USER_CONFIG", tmp_path / "no-config.toml")
    # The hosted catalogue is stubbed (no network): one model on a provider
    # endpoint. The endpoint -- not the tier -- decides it never calibrates.
    monkeypatch.setattr(cli, "_scan_hosted", lambda args, urls: [
        {"id": "deepseek-chat", "base_url": HOSTED, "tier": "hosted",
         "server_label": "api.deepseek.com"}])
    calibrated: list[str] = []
    monkeypatch.setattr(cli, "_scan_calibrate",
                        lambda models, quick: calibrated.extend(
                            m["id"] for m in models))
    cfgfile = tmp_path / "config.toml"
    rc = cli.main(["models", "scan", "--yes", "--calibrate", "quick",
                   "--url", HOSTED, "--api-key-env", "FAKE_KEY",
                   "--match", "deepseek*", "--config", str(cfgfile)])
    assert rc == 0
    assert calibrated == []                  # hosted: never calibrated
    assert "hosted" in capsys.readouterr().err.lower()
    assert "[profiles.deepseek-chat]" in cfgfile.read_text(encoding="utf-8")


# --------------------------------------------- D3: architecture library

def test_match_arch_families():
    cases = [
        ("Qwen2.5-Coder-32B-Instruct", "qwen2.5-coder"),
        ("qwen2_5_coder_14b", "qwen2.5-coder"),
        ("Qwen3-Coder-30B", "qwen2.5-coder"),
        ("Qwen3-8B", "qwen3"),
        ("qwen3.5-32b", "qwen3.5"),
        ("Qwen3.8-27B-GSQ-RCO-GGUF", "qwen3.8"),
        ("Qwen4-32B", "qwen4"),
        ("deepseek-coder-v2-lite", "deepseek-coder"),
        ("DeepSeek-R1-Distill-Qwen-14B", "deepseek"),
        ("DeepSeek-V3-0324", "deepseek"),
        ("deepseek-v4.1-flash", "deepseek"),
        ("QwQ-32B", "deepseek"),
        ("nemotron-4-340b", "nemotron"),
        ("gemma-3-27b-it", "gemma"),
        ("gemma-4-12b", "gemma"),
        ("glm-4-9b", "glm"),
        ("glm-5-14b", "glm"),
        ("gpt-oss-120b", "gpt-oss"),
        ("codestral-22b", "mistral"),
        ("devstral-small", "mistral"),
        ("ministral-8b", "mistral"),
        ("Mistral-7B-Instruct-v0.3", "mistral"),
        ("granite-3.3-8b-instruct", "granite"),
        ("phi-4-mini", "phi-4"),
        ("Llama-3.1-8B-Instruct", "llama"),
        ("Llama-4-Scout-17B", "llama"),
        ("lfm-2-3b", "lfm"),
        ("mystery-model-7b", None),
    ]
    for model, family in cases:
        entry = arch_defaults.match_arch(model)
        if family is None:
            assert entry is None, model
        else:
            assert entry is not None and entry["family"] == family, (model, entry)


def test_arch_library_values():
    lib = {e["family"]: e for e in arch_defaults.ARCH_LIBRARY}
    q = lib["qwen2.5-coder"]
    assert (q["temperature"], q["temperature_answer"]) == (0.3, 0.3)
    assert (q["thinking_temperature"], q["thinking_temperature_answer"]) == \
        (0.5, 0.5)
    assert q["sampler"] == {"top_p": 0.8, "top_k": 20, "repeat_penalty": 1.05}
    assert q["context_tokens"] == 32768
    assert set(q["specialties"]) == {"coding", "testing_qa"}
    d = lib["deepseek"]
    assert (d["temperature"], d["temperature_answer"]) == (0.3, 0.3)
    assert (d["thinking_temperature"], d["thinking_temperature_answer"]) == \
        (0.6, 0.6)
    assert d["specialties"] == ("math_algorithms",)
    g = lib["gemma"]
    assert (g["temperature"], g["temperature_answer"]) == (0.6, 0.6)
    assert (g["thinking_temperature"], g["thinking_temperature_answer"]) == \
        (0.7, 0.7)
    assert g["sampler"] == {"top_p": 0.95, "top_k": 64}
    assert set(g["specialties"]) == {"general", "frontend_ui",
                                     "3d_graphics_svg", "translation_i18n"}
    assert lib["granite"]["context_tokens"] == 16384
    assert lib["phi-4"]["context_tokens"] == 16384
    assert lib["mistral"]["temperature"] == 0.3
    assert lib["nemotron"]["specialties"] == ("general",)
    assert lib["llama"]["context_tokens"] == 32768
    # modern 2025-2026 families
    assert lib["qwen3.5"]["sampler"] == {"top_p": 0.95, "top_k": 20}
    assert lib["gpt-oss"]["temperature"] == 0.4
    assert lib["glm"]["sampler"] == {"top_p": 0.95}
    assert "lfm" in lib["lfm"]["patterns"]
    assert arch_defaults.match_arch(
        "LFM2.5-24B-A2B-Turbo-Brilliance-50X-NEO-MAX-Imatrix-GGUF")[
            "family"] == "lfm2.5-24b-a2b"
    assert arch_defaults.match_arch(
        "lfm3-1_7b-gguf-modelscope-q8-0")["family"] == "lfm3"
    assert arch_defaults.match_arch("lfm2-7b")["family"] == "lfm"
    assert arch_defaults.match_arch(
        "dolphincoder-starcoder2-7b")["family"] == "starcoder"


def test_recommended_temperatures_selects_thinking_and_caps_small_tier():
    q = arch_defaults.match_arch("qwen2.5-coder-32b")
    # thinking on: the family's thinking pair
    assert arch_defaults.recommended_temperatures(q, thinking_enabled=True) == \
        (0.5, 0.5, {"top_p": 0.8, "top_k": 20, "repeat_penalty": 1.05})
    # thinking off: the non-thinking pair
    assert arch_defaults.recommended_temperatures(q) == \
        (0.3, 0.3, {"top_p": 0.8, "top_k": 20, "repeat_penalty": 1.05})
    # a tiny/small tier caps the gather temperature at <= 0.3 for strict JSON
    # reliability, while the answer keeps its family warmth
    g = arch_defaults.match_arch("gemma-3-12b")
    temp, answer, _sampler = arch_defaults.recommended_temperatures(g,
                                                                    tier="small")
    assert temp == 0.3 and answer == 0.6
    # thinking on keeps the small tier's warmth untouched
    temp, answer, _sampler = arch_defaults.recommended_temperatures(
        g, thinking_enabled=True, tier="small")
    assert temp == 0.7 and answer == 0.7


def test_arch_context_capped_by_server_and_vram():
    entry = arch_defaults.match_arch("qwen2.5-coder-32b")
    # the server's reported window caps the recommendation
    assert arch_defaults.arch_context_tokens(entry, {"context_length": 8192}) \
        == 8192
    # no signal: the recommendation stands
    assert arch_defaults.arch_context_tokens(entry, {}) == 32768
    # weights that fill the card leave little KV room: the estimate caps it
    small = arch_defaults.arch_context_tokens(entry, {}, vram_gb=24,
                                              size_bytes=20 * 1024 ** 3)
    assert 1024 < small < 32768
    # the floor keeps a usable window even when barely anything fits
    tiny = arch_defaults.arch_context_tokens(entry, {}, vram_gb=21,
                                             size_bytes=20 * 1024 ** 3)
    assert tiny == 1024
    # weights that do NOT fit report 0 (keep fallback budgets): no cap
    assert arch_defaults.arch_context_tokens(entry, {}, vram_gb=4,
                                             size_bytes=20 * 1024 ** 3) \
        == 32768


def test_arch_context_local_moe_keeps_server_window():
    """Strata/Avalon report their configured max_context (e.g. 131072) across
    VRAM+DDR5; calibration must not shrink it to a dense-GPU 32k preset."""
    entry = arch_defaults.match_arch("qwen3.8-flash")
    assert arch_defaults.arch_context_tokens(
        entry, {"context_length": 131072}, vram_gb=24,
        size_bytes=20 * 1024 ** 3, is_local_moe=True) == 131072
    # without a server-reported window, fall back to the family recommendation
    assert arch_defaults.arch_context_tokens(
        entry, {}, is_local_moe=True) == 32768


def test_calibrate_local_deepseek_and_unlisted_finetune_get_temperatures(
        tmp_path, monkeypatch):
    """A local DeepSeek GGUF on 127.0.0.1 must not be treated as hosted
    during calibration, and an unlisted custom fine-tune (like DaisyRose-27B)
    still gets calibrated baseline temperatures instead of falling back to
    [universal] 0.2 / 0.0."""
    cfg_ds = Config(
        base_url="http://127.0.0.1:11434/v1",
        model="DeepSeek-Coder-V2-Lite-Instruct-GGUF-Q8_0",
        json_mode="object", _hosted_server=True)
    card_ds = modelcard.calibrate(_ArchProbeClient(), cfg_ds, verbose=False,
                                  quick=True)
    assert card_ds["choices"]["arch_family"] == "deepseek-coder"
    assert card_ds["choices"]["temperature"] in (0.3, 0.5)
    assert card_ds["choices"]["temperature_answer"] in (0.3, 0.5)

    cfg_ft = Config(
        base_url="http://127.0.0.1:11434/v1",
        model="DaisyRose-27B-GGUF-Q4_K_XL")
    card_ft = modelcard.calibrate(_ArchProbeClient(), cfg_ft, verbose=False,
                                  quick=True)
    assert "arch_family" not in card_ft["choices"]
    assert card_ft["choices"]["temperature"] == 0.3
    assert card_ft["choices"]["temperature_answer"] == 0.3


def _write_fake_gguf(path: Path, kv: dict[str, object]) -> None:
    """Build a minimal valid GGUF v3 header containing string, int, and array
    KV entries so `read_gguf_metadata` can be tested with zero external deps."""
    import struct

    def pack_str(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    buf = bytearray(b"GGUF")
    buf += struct.pack("<IQQ", 3, 0, len(kv))
    for k, v in kv.items():
        buf += pack_str(k)
        if isinstance(v, str):
            buf += struct.pack("<I", 8) + pack_str(v)
        elif isinstance(v, int):
            buf += struct.pack("<II", 4, v)
        elif isinstance(v, list):
            # array of uint32 (type 4)
            buf += struct.pack("<IIQ", 9, 4, len(v))
            for item in v:
                buf += struct.pack("<I", int(item))
    path.write_bytes(bytes(buf))


def test_gguf_header_and_runtime_metadata_match_finetune_family(
        tmp_path, monkeypatch):
    """A custom fine-tune like DaisyRose-27B whose model id omits 'qwen'
    resolves to qwen3.5 via Ollama/LM Studio metadata OR its local GGUF
    header (via HF_HUB_CACHE / Lemonade checkpoint)."""
    # 1. Runtime API metadata (Ollama / LM Studio / llama-server)
    assert arch_defaults.match_arch(
        "DaisyRose-27B-GGUF-Q4_K_XL",
        info={"architecture": "qwen35"})["family"] == "qwen3.5"
    assert arch_defaults.match_arch(
        "CustomModel-12B",
        info={"family": "gemma4"})["family"] == "gemma"
    # Generic runtime wrapper ("llamacpp") must never false-match "llama"
    assert arch_defaults.match_arch(
        "DaisyRose-27B-GGUF-Q4_K_XL",
        info={"architecture": "llamacpp", "family": "llamacpp"}) is None

    # 2. Local GGUF header via HF_HUB_CACHE + Lemonade checkpoint
    snap = (tmp_path / "models--RadixArk--DaisyRose-27B-GGUF"
            / "snapshots" / "abc123")
    snap.mkdir(parents=True)
    # mmproj must be skipped in favor of the main model GGUF
    _write_fake_gguf(snap / "mmproj-DaisyRose-27B-BF16.gguf",
                     {"general.architecture": "clip"})
    _write_fake_gguf(snap / "DaisyRose-27B-Q4_K_XL.gguf", {
        "dummy.count": 42,
        "dummy.array": [1, 2, 3],
        "general.architecture": "qwen35",
        "general.base_model.0.name": "Qwen/Qwen3.5-27B",
    })
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    found = arch_defaults.locate_gguf_for_checkpoint(
        "RadixArk/DaisyRose-27B-GGUF:Q4_K_XL")
    assert found is not None and found.name == "DaisyRose-27B-Q4_K_XL.gguf"
    assert arch_defaults.read_gguf_metadata(found) == {
        "general.architecture": "qwen35",
        "general.base_model.0.name": "Qwen/Qwen3.5-27B",
    }
    entry = arch_defaults.match_arch(
        "DaisyRose-27B-GGUF-Q4_K_XL",
        info={"checkpoint": "RadixArk/DaisyRose-27B-GGUF:Q4_K_XL"})
    assert entry is not None and entry["family"] == "qwen3.5"

    # Corrupt / non-GGUF files fail silently with {}
    bad = tmp_path / "corrupt.gguf"
    bad.write_bytes(b"NOT_GGUF_DATA")
    assert arch_defaults.read_gguf_metadata(bad) == {}

    # 3. End-to-end calibration uses model_info() -> match_arch() -> qwen3.5
    class _GGUFClient(_ArchProbeClient):
        def model_info(self, model=None):
            return {
                "context_length": 262144,
                "checkpoint": "RadixArk/DaisyRose-27B-GGUF:Q4_K_XL",
            }

    cfg = Config(base_url="http://127.0.0.1:11434/v1",
                 model="DaisyRose-27B-GGUF-Q4_K_XL")
    card = modelcard.calibrate(_GGUFClient(), cfg, verbose=False, quick=True)
    assert card["choices"]["arch_family"] == "qwen3.5"
    assert card["choices"]["sampler"] == {"top_p": 0.95, "top_k": 20}


def test_remote_lan_checkpoint_resolves_via_cached_hf_metadata(
        tmp_path, monkeypatch):
    """When pedacito runs on another machine (e.g. Windows laptop talking to a
    LAN Lemonade server), no local .gguf exists: match_arch falls back to a
    cached anonymous HuggingFace Hub metadata lookup when allow_hf_lookup=True."""
    monkeypatch.setattr(arch_defaults, "locate_gguf_for_checkpoint",
                        lambda ckpt, **kw: None)
    cache_file = tmp_path / "hf_arch_cache.json"
    monkeypatch.setattr(arch_defaults, "_hf_cache_path", lambda: cache_file)
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "gguf": {"architecture": "qwen35", "context_length": 262144},
                "cardData": {"base_model": "RadixArk/DaisyRose-27B"},
            },
        )

    import requests as req_mod
    monkeypatch.setattr(req_mod, "get", fake_get)

    # Air-gapped / opt-out (allow_hf_lookup=False): zero HTTP calls
    assert arch_defaults.match_arch(
        "DaisyRose-27B-GGUF-Q4_K_XL",
        info={"checkpoint": "RadixArk/DaisyRose-27B-GGUF:Q4_K_XL"},
        allow_hf_lookup=False) is None
    assert calls == []

    # Opt-in (default during calibration): resolves to qwen3.5 and caches
    entry = arch_defaults.match_arch(
        "DaisyRose-27B-GGUF-Q4_K_XL",
        info={"checkpoint": "RadixArk/DaisyRose-27B-GGUF:Q4_K_XL"},
        allow_hf_lookup=True)
    assert entry is not None and entry["family"] == "qwen3.5"
    assert len(calls) == 1
    assert calls[0].endswith("/api/models/RadixArk/DaisyRose-27B-GGUF")

    # Second lookup hits the local disk cache — zero extra HTTP calls
    entry2 = arch_defaults.match_arch(
        "DaisyRose-27B-GGUF-Q4_K_XL",
        info={"checkpoint": "RadixArk/DaisyRose-27B-GGUF:Q4_K_XL"},
        allow_hf_lookup=True)
    assert entry2 is not None and entry2["family"] == "qwen3.5"
    assert len(calls) == 1


def test_cli_config_shows_calibrated_model_card_temperatures(
        tmp_path, monkeypatch, capsys):
    """`pedacito config --profile X` must apply the calibrated model card
    before displaying Resolved settings so temperature matches runtime."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[universal]\ntemperature = 0.2\n\n'
        '[profiles.q27]\n'
        'base_url = "http://127.0.0.1:11434/v1"\n'
        'model = "Qwen3.8-27B-GGUF"\n',
        encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    modelcard.save_card({
        "version": modelcard.CARD_VERSION,
        "key": "http://127.0.0.1:11434/v1|Qwen3.8-27B-GGUF",
        "ts": time.time(),
        "model": "Qwen3.8-27B-GGUF",
        "url": "http://127.0.0.1:11434/v1",
        "measured": {"overall": 0.95},
        "choices": {
            "arch_family": "qwen3.5",
            "temperature": 0.6,
            "temperature_answer": 0.6,
        },
        "notes": [], "repeats": 1, "seconds": 1.0,
    })
    rc = cli.main(["config", "--config", str(cfg_path), "--profile", "q27"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "0.6" in out and "model card (qwen3.5)" in out


def test_plan_tasks_guides_no_live_tools_and_small_model_cap():
    """Without shell/browser/screenshot tools, generate_tasks warns the planner
    not to emit live-observation tasks; tiny/small tiers also get a compact cap."""
    from pedacito import loop as loop_mod
    seen_sys = []

    class _FakePlanner:
        def chat_json(self, messages, schema, max_tokens=2000, **kw):
            seen_sys.append(messages[0]["content"])
            return {"tasks": [{"title": "Add helper"}]}

    cfg = Config(allow_shell=False, allow_browser=False,
                 allow_screenshots=False, tier="tiny")
    loop_mod.generate_tasks("Build an arcade game", _FakePlanner(), cfg)
    assert "TOOL AVAILABILITY NOTE" in seen_sys[-1]
    assert "SMALL-MODEL PLAN CAP" in seen_sys[-1]

    # WP-5303: shell alone is no longer "full tools" -- the planner also
    # demands a visual tool before it stops warning about visual tasks.
    cfg_full = Config(allow_shell=True, allow_browser=True,
                      allow_screenshots=True, tier="large")
    loop_mod.generate_tasks("Build an arcade game", _FakePlanner(), cfg_full)
    assert "TOOL AVAILABILITY NOTE" not in seen_sys[-1]
    assert "SMALL-MODEL PLAN CAP" not in seen_sys[-1]


def test_auto_fit_ignores_client_universal_vram_for_lan_server(monkeypatch):
    """When a low-VRAM laptop (universal vram_gb=8) talks to a 24 GB LAN
    server (192.168.x.x) whose profile did not set its own vram_gb, auto_fit
    must trust the LAN server's reported context window instead of clamping
    it with the laptop's 8 GB VRAM."""
    cfg = Config(
        base_url="http://192.168.8.220:11434/v1",
        model="DaisyRose-27B-GGUF-Q4_K_XL",
        vram_gb=8,
        context_tokens=49430,
        json_mode="schema",
        active_tier="large",
        model_size_bytes=18 * 1024 ** 3,
    )
    cfg.sources["vram_gb"] = "user config"
    cfg.sources["context_tokens"] = "profile 'daisyrose' (explicit)"
    monkeypatch.setattr(config_mod, "is_hosted", lambda c: False)
    notes = config_mod.auto_fit(cfg, verbose=False)
    assert cfg.context_tokens == 49430
    assert not any("leaves no room" in n for n in notes)


def test_baseline_text_uses_detected_local_gpu_vram(monkeypatch):
    from pedacito import profiler
    from pedacito.gui import settings_api
    monkeypatch.setattr(profiler, "snapshot", lambda: {
        "vram": {"total_gb": 24.0, "cards": [{"card": "card1", "total_gb": 24.0}]}
    })
    assert "vram_gb = 24" in settings_api.baseline_text()
    monkeypatch.setattr(profiler, "snapshot", lambda: {"vram": {"total_gb": 0.0, "cards": []}})
    assert "vram_gb = 8" in settings_api.baseline_text()




def test_needle_step_down_ladder():
    assert arch_defaults.needle_step_down(131072) == 65536
    assert arch_defaults.needle_step_down(65536) == 32768
    assert arch_defaults.needle_step_down(32768) == 16384
    assert arch_defaults.needle_step_down(16384) == 8192
    assert arch_defaults.needle_step_down(8192) is None


class _ArchProbeClient:
    """Answers the specialty probes; the needle misses above 16k."""

    chars_per_token = 3.2
    stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "cached_tokens": 0, "cache_write_tokens": 0,
             "seconds": 0.0, "cost": 0.0, "by_site": {}}

    def __init__(self, needle_ok_window=16384):
        self.needle_ok_window = needle_ok_window
        self.needle_windows: list[int] = []

    def chat_json(self, messages, schema, max_tokens, **kw):
        return {"reasoning": "r", "action": "done"}

    def chat(self, messages, max_tokens, **kw):
        text = messages[-1]["content"]
        if "SVG image" in text:
            return ('<svg viewBox="0 0 200 100">'
                    '<circle id="wheel" cx="50" cy="50" r="20"/></svg>')
        if "Compute" in text:
            return "29"
        if "Translate" in text:
            return "Hola {name}, tu archivo tiene {count} errores."
        if "SQLite SELECT" in text:
            return ("SELECT u.name, SUM(o.amount) FROM users u JOIN orders o "
                    "ON o.user_id = u.id GROUP BY u.name HAVING SUM(o.amount) "
                    "> 100 ORDER BY u.name;")
        if "avg(values)" in text:
            return '{"empty_raises": "ZeroDivisionError"}'
        if "CLI calculator" in text:
            return '["Implement the parser", "Wire up the CLI", "Add tests"]'
        if "needle" in text.lower():
            self.needle_windows.append(kw.get("_window", 0))
            return "FOUND" if max_tokens >= 0 else ""
        return "ok"

    def model_info(self):
        return {"context_length": 65536}


def test_calibrate_records_arch_choices_local_only(home):
    cfg = _cfg(model="Qwen2.5-Coder-14B")
    client = _ArchProbeClient()
    card = modelcard.calibrate(client, cfg, verbose=False, quick=True)
    ch = card["choices"]
    assert ch["arch_family"] == "qwen2.5-coder"
    # the scripted client keeps thinking on (both A/B arms usable), so the
    # card records the family's THINKING temperatures.
    assert ch["temperature"] == 0.5
    assert ch["temperature_answer"] == 0.5
    assert ch["sampler"] == {"top_p": 0.8, "top_k": 20, "repeat_penalty": 1.05}
    assert ch["context_tokens"] == 32768
    assert "translation_i18n" in ch["specialties"]
    # the scripted client cannot edit: the edit-skill gate (item 15) strips
    # the architecture's coding/testing_qa recommendations again
    assert "coding" not in ch["specialties"]
    assert "testing_qa" not in ch["specialties"]
    # hosted models keep provider-table defaults: no arch recommendation
    hosted_cfg = _cfg(model="Qwen2.5-Coder-14B", url=HOSTED)
    hcard = modelcard.calibrate(_ArchProbeClient(), hosted_cfg,
                                verbose=False, quick=True)
    assert "arch_family" not in hcard["choices"]
    assert "temperature" not in hcard["choices"]


def test_calibrate_probes_use_arch_recommended_window(home):
    """The client fits every reply against cfg.context_tokens; calibration must
    probe with the recommended window, not leave a stale 8192 default in place."""
    cfg = _cfg(model="Qwen2.5-Coder-14B")
    assert cfg.context_tokens == 8192

    class _WindowClient(_ArchProbeClient):
        def __init__(self, cfg):
            super().__init__()
            self.cfg = cfg
            self.windows: list[int] = []

        def _note_window(self) -> None:
            self.windows.append(int(self.cfg.context_tokens))

        def chat(self, messages, max_tokens, **kw):
            self._note_window()
            return super().chat(messages, max_tokens, **kw)

        def chat_json(self, messages, schema, max_tokens, **kw):
            self._note_window()
            return super().chat_json(messages, schema, max_tokens, **kw)

    client = _WindowClient(cfg)
    card = modelcard.calibrate(client, cfg, verbose=False, quick=True)
    assert card["choices"]["context_tokens"] == 32768
    assert client.windows
    assert min(client.windows) >= 32768
    # The calibration probe window is temporary: the caller's cfg is restored.
    assert cfg.context_tokens == 8192


def test_calibrate_records_non_thinking_pair_when_thinking_off(home):
    cfg = _cfg(model="Qwen2.5-Coder-14B")
    client = _ArchProbeClient()

    # Force the card's thinking A/B verdict to disable thinking: then the
    # card records the NON-thinking pair (0.3/0.3).
    orig = modelcard._t_thinking
    modelcard._t_thinking = lambda c, cfg: (False, True, [])
    try:
        card = modelcard.calibrate(client, cfg, verbose=False, quick=True)
    finally:
        modelcard._t_thinking = orig
    ch = card["choices"]
    assert ch["disable_thinking"] is True
    assert ch["temperature"] == 0.3
    assert ch["temperature_answer"] == 0.3


def test_calibrate_records_thinking_baseline_for_unnamed_local_moe(home):
    from pedacito.config import is_local_moe
    cfg = _cfg(model="mystery-moe-server")
    cfg.provider = "strata"          # a local tiered-MoE runtime
    assert is_local_moe(cfg)
    client = _ArchProbeClient()
    card = modelcard.calibrate(client, cfg, verbose=False, quick=True)
    ch = card["choices"]
    # no named architecture family, but a local MoE with thinking on gets the
    # safe thinking baseline so Creative Mode sways from 0.6, not 0.2.
    assert "arch_family" not in ch
    assert ch["temperature"] == 0.6
    assert ch["temperature_answer"] == 0.6


def test_apply_fills_arch_settings_only_when_unset(home):
    cfg = _cfg(model="Qwen2.5-Coder-14B")
    card = modelcard.calibrate(_ArchProbeClient(), cfg, verbose=False,
                               quick=True)
    modelcard.save_card(card)

    fresh = _cfg(model="Qwen2.5-Coder-14B")
    modelcard.apply(fresh)
    assert fresh.temperature == 0.5
    assert fresh.temperature_answer == 0.5
    assert fresh.sampler == {"top_p": 0.8, "top_k": 20, "repeat_penalty": 1.05}
    assert fresh.context_tokens == 32768
    assert fresh.sources["temperature"] == "model card (qwen2.5-coder)"
    assert fresh.sources["context_tokens"] == "model card"

    # a universal-level default ([universal] temperature = 0.2, no profile
    # key) is still a default: the calibrated card replaces it.
    universal = _cfg(model="Qwen2.5-Coder-14B")
    universal.temperature = 0.2
    universal.sources["temperature"] = "user config (/path)"
    universal.temperature_answer = 0.3
    universal.sources["temperature_answer"] = "user config (/path)"
    modelcard.apply(universal)
    assert universal.temperature == 0.5
    assert universal.temperature_answer == 0.5

    # an explicit per-profile value always wins
    tuned = _cfg(model="Qwen2.5-Coder-14B")
    tuned.temperature = 0.7
    tuned.sources["temperature"] = "profile 'coder' (via --profile; explicit)"
    tuned.temperature_answer = 0.4
    tuned.sources["temperature_answer"] = \
        "profile 'coder' (via --profile; explicit)"
    tuned.sampler = {"top_p": 0.5}
    tuned.sources["sampler"] = "user config"
    tuned.context_tokens = 4096
    tuned.sources["context_tokens"] = "user config"
    modelcard.apply(tuned)
    assert tuned.temperature == 0.7
    assert tuned.temperature_answer == 0.4
    assert tuned.sampler == {"top_p": 0.5}
    assert tuned.context_tokens == 4096

    # an env var always wins too
    env = _cfg(model="Qwen2.5-Coder-14B")
    env.temperature = 0.55
    env.sources["temperature"] = "env PEDACITO_TEMPERATURE"
    modelcard.apply(env)
    assert env.temperature == 0.55

    # an auto-fit window is a machine fallback, not a user choice: it yields
    autofit = _cfg(model="Qwen2.5-Coder-14B")
    autofit.context_tokens = 8192
    autofit.sources["context_tokens"] = "auto-fit (VRAM estimate)"
    modelcard.apply(autofit)
    assert autofit.context_tokens == 32768


# ------------------------------------------------- D4: the three new probes

GOOD_SQL = ("SELECT u.name, SUM(o.amount) AS total FROM users u "
            "JOIN orders o ON o.user_id = u.id GROUP BY u.name "
            "HAVING SUM(o.amount) > 100 ORDER BY u.name")


def test_sql_probe_grades_by_execution():
    assert modelcard._grade_sql(GOOD_SQL) is True
    # missing the >100 filter returns bo and di too
    assert modelcard._grade_sql(
        "SELECT u.name, SUM(o.amount) FROM users u JOIN orders o "
        "ON o.user_id = u.id GROUP BY u.name ORDER BY u.name") is False
    assert modelcard._grade_sql("DROP TABLE users") is False
    assert modelcard._grade_sql("") is False
    # fences and a trailing semicolon/prose are stripped
    fenced = "```sql\n" + GOOD_SQL + ";\n```\nHope that helps!"
    assert modelcard._extract_sql(fenced) == GOOD_SQL


def test_sql_probe_scores_one(home):
    class SqlClient:
        def chat(self, messages, max_tokens, **kw):
            assert kw.get("disable_thinking") is True
            return GOOD_SQL + ";"

    score, notes = modelcard._t_sql_data(SqlClient(), Config())
    assert score == 1.0 and notes == []

    class BadClient:
        def chat(self, messages, max_tokens, **kw):
            return "SELECT name FROM users"

    score, notes = modelcard._t_sql_data(BadClient(), Config())
    assert score == 0.0 and notes


def test_testing_qa_probe_pins_zero_division():
    class Good:
        def chat(self, messages, max_tokens, **kw):
            return '{"empty_raises": "ZeroDivisionError"}'

    assert modelcard._t_testing_qa(Good(), Config()) == (1.0, [])

    class Wrong:
        def chat(self, messages, max_tokens, **kw):
            return '{"empty_raises": "ValueError"}'

    score, notes = modelcard._t_testing_qa(Wrong(), Config())
    assert score == 0.0 and notes

    class Prose:
        def chat(self, messages, max_tokens, **kw):
            return "It raises ZeroDivisionError."   # not the JSON object

    assert modelcard._t_testing_qa(Prose(), Config())[0] == 0.0


def test_orchestrator_plan_probe_orders_parser_cli_tests():
    class Good:
        def chat(self, messages, max_tokens, **kw):
            return '["Build the parser", "Wire the CLI", "Write the tests"]'

    assert modelcard._t_orchestrator_plan(Good(), Config()) == (1.0, [])

    class WrongOrder:
        def chat(self, messages, max_tokens, **kw):
            return '["Write tests", "Build parser", "Wire CLI"]'

    assert modelcard._t_orchestrator_plan(WrongOrder(), Config())[0] == 0.0

    class TwoSteps:
        def chat(self, messages, max_tokens, **kw):
            return '["parser and cli", "tests"]'

    assert modelcard._t_orchestrator_plan(TwoSteps(), Config())[0] == 0.0


def test_new_probe_tags_join_specialties():
    f = modelcard.specialty_tags_from_measurements
    # probe tags join when the edit-skill gate passes (item 15)
    tags = f("mystery-7b", {"sql_data": 1.0, "testing_qa": 1.0,
                            "orchestrator_plan": 1.0,
                            "edit_format": 0.9, "tool_choice": 0.9})
    assert "sql_data" in tags and "testing_qa" in tags
    # the orchestrator probe scores planning, not a specialty tag
    assert "orchestrator_plan" not in tags
    # without measured edit skill the same probes earn nothing (item 15)
    assert f("mystery-7b", {"sql_data": 1.0, "testing_qa": 1.0,
                            "orchestrator_plan": 1.0}) == ["general"]
    # below threshold: nothing earned
    assert f("mystery-7b", {"sql_data": 0.5, "testing_qa": 0.0,
                            "edit_format": 0.7,
                            "tool_choice": 0.6}) == ["general"]
    # the architecture library's tags union with the probe scores...
    tags = f("granite-8b", {"sql_data": 1.0, "edit_format": 0.7,
                            "tool_choice": 0.6},
             arch_tags=("coding", "sql_data"))
    assert "sql_data" in tags and "coding" in tags
    # ...but the edit-skill gate still strips them without the skill
    tags = f("granite-8b", {"sql_data": 1.0, "edit_format": 0.4,
                            "tool_choice": 0.9},
             arch_tags=("coding", "sql_data"))
    assert "coding" not in tags and "sql_data" not in tags
    tags = f("granite-8b", {"sql_data": 1.0, "edit_format": 1.0,
                            "tool_choice": 0.9},
             arch_tags=("coding", "sql_data"))
    assert "coding" in tags and "sql_data" in tags


def test_calibrate_runs_all_six_micro_probes_once(home):
    cfg = _cfg(model="mystery-7b")
    client = _ArchProbeClient()
    card = modelcard.calibrate(client, cfg, verbose=False, quick=True)
    m = card["measured"]
    assert m["sql_data"] == 1.0
    assert m["testing_qa"] == 1.0
    assert m["orchestrator_plan"] == 1.0
    # the scripted client cannot edit: the probes ran, but the edit-skill
    # gate (item 15) keeps their editing tags off the card
    assert "sql_data" not in m["specialties"]
    assert "testing_qa" not in m["specialties"]
    assert m["specialties"] == ["translation_i18n"]


# ------------------------------------------- D1: badge metadata everywhere

def test_card_meta_fresh_stale_and_absent(home):
    fresh = _card("m1", overall=0.88)
    meta = modelcard.card_meta(fresh)
    assert meta["calibrated"] is True
    assert meta["calibrated_age_days"] == 0
    assert meta["calibrated_stale"] is False
    assert meta["card_score"] == 0.88
    assert time.strftime("%Y-%m-%d %H:%M", time.localtime(fresh["ts"])) \
        == meta["calibrated_at"]
    # older than the TTL: stale
    old = _card("m2", ts=time.time() - 40 * 86400)
    assert modelcard.card_meta(old)["calibrated_stale"] is True
    assert modelcard.card_meta(old)["calibrated_age_days"] == 40
    # an old card version is stale too
    v1 = _card("m3", version=1)
    assert modelcard.card_meta(v1)["calibrated_stale"] is True
    # absent card: the empty form
    empty = modelcard.card_meta(None)
    assert empty["calibrated"] is False and empty["calibrated_at"] == ""
    assert empty["calibrated_age_days"] == 0 and empty["card_score"] == 0.0


def test_profile_calibration_reads_raw_expired_card(home):
    cfg = _cfg(model="m1", active_profile="p")
    cfg.profiles = {"p": {"model": "m1"}}
    _card("m1", ts=time.time() - 40 * 86400)
    # load() hides the expired card, but the badge must say STALE, not absent
    assert modelcard.load(cfg) is None
    meta = modelcard.profile_calibration(cfg)
    assert meta["calibrated"] is True and meta["calibrated_stale"] is True
    assert meta["is_hosted"] is False
    cfg.base_url = HOSTED
    assert modelcard.profile_calibration(cfg)["is_hosted"] is True


def test_profiles_listing_carries_badge_fields(home):
    cfg = _cfg(model="m1", active_profile="local")
    cfg.profiles = {
        "local": {"model": "m1"},
        "cloud": {"model": "deepseek-chat", "base_url": HOSTED},
    }
    _card("m1", overall=0.75)
    rows = {r["name"]: r for r in profiles.list_profiles(cfg)}
    assert rows["local"]["calibrated"] is True
    assert rows["local"]["card_score"] == 0.75
    assert rows["local"]["calibrated_stale"] is False
    assert rows["local"]["is_hosted"] is False
    assert rows["cloud"]["calibrated"] is False
    assert rows["cloud"]["is_hosted"] is True


def test_gui_state_and_settings_carry_calibration(gui):
    _write_cfg(gui.cfg_path, MIXED_CFG)
    _card("qwen2.5-coder-14b", overall=0.88)
    # the fixture starts project-less: open the config so status() can map it
    cfg = config_mod.load(explicit=gui.cfg_path, require_hardware=False,
                          warn_budgets=False, upgrade_user_config=False)
    with core.STATE.lock:
        core.STATE.cfg = cfg
    status, st = gui.get("/api/state")
    assert status == 200
    cal = st["calibration"]
    assert cal["localcoder"]["calibrated"] is True
    assert cal["localcoder"]["card_score"] == 0.88
    assert cal["cloud"]["is_hosted"] is True
    assert cal["localgemma"]["calibrated"] is False
    status, j = gui.get("/api/settings")
    assert status == 200
    sc = j["calibration"]["localcoder"]
    assert sc["calibrated_at"] and sc["card_score"] == 0.88
    assert "specialties" in sc


# --------------------------------------------------- D6: live telemetry

def test_llm_client_telemetry_math():
    cfg = Config()
    cfg.context_tokens = 16384
    client = llm_mod.LLMClient(cfg)
    assert client.last_prompt_tokens == 0
    assert client.context_utilization_pct == 0.0
    assert client.avg_tok_per_s == 0.0
    assert client.active_model_role["role"] == "worker"

    client._account({"prompt_tokens": 6210, "completion_tokens": 185,
                     "cached_tokens": 5000}, None, 4.2, 0)
    assert client.last_prompt_tokens == 6210
    assert client.last_completion_tokens == 185
    assert client.last_elapsed_s == pytest.approx(4.2)
    assert client.last_tok_per_s == pytest.approx(185 / 4.2)
    assert client.context_utilization_pct == round(6210 / 16384 * 100, 1)

    client._account({"prompt_tokens": 1000, "completion_tokens": 100},
                    None, 2.0, 0)
    # session average spans BOTH calls: 285 tokens over 6.2 seconds
    assert client.avg_tok_per_s == pytest.approx(285 / 6.2)
    t = client.telemetry()
    assert t["session_prompt_tokens"] == 7210
    assert t["session_completion_tokens"] == 285
    assert t["context_tokens"] == 16384
    assert t["cache_hit_pct"] == round(5000 / 7210 * 100, 1)
    assert t["active_model_role"]["role"] == "worker"
    # estimates keep the needle moving when the server reports no usage
    client._account({}, None, 1.0, 500, "some output text")
    assert client.last_prompt_tokens == 500


def test_gui_state_exposes_telemetry_and_folds(gui):
    cfg = Config()
    cfg.context_tokens = 32768
    client = llm_mod.LLMClient(cfg)
    client._account({"prompt_tokens": 6420, "completion_tokens": 210},
                    None, 3.0, 0)
    with core.STATE.lock:
        core.STATE.cfg = cfg
        core.STATE.client = client
    status, st = gui.get("/api/state")
    assert status == 200
    t = st["telemetry"]
    assert t["last_prompt_tokens"] == 6420
    assert t["context_tokens"] == 32768
    assert t["context_utilization_pct"] == round(6420 / 32768 * 100, 1)
    assert t["last_tok_per_s"] == pytest.approx(70.0)
    assert st["folds"] == 0
    assert "planner_profile" in st
    # fold events count; a fresh run resets the counter
    core.STATE.note_event("fold", {})
    core.STATE.note_event("fold", {})
    assert gui.get("/api/state")[1]["folds"] == 2
    job = core.STATE.begin_job("task", "test run")
    assert job is not None
    assert gui.get("/api/state")[1]["folds"] == 0
    core.STATE.end_job(job)


def test_gui_state_specialist_overrides_last_call(gui):
    cfg = Config()
    cfg.context_tokens = 32768
    worker = llm_mod.LLMClient(cfg)
    worker._account({"prompt_tokens": 100, "completion_tokens": 10},
                    None, 1.0, 0)
    spec_cfg = Config()
    spec_cfg.context_tokens = 16384
    spec_cfg.model = "gemma-3-12b"
    spec = llm_mod.LLMClient(spec_cfg)
    spec.active_model_role = {"profile": "ui", "model": "gemma-3-12b",
                              "role": "specialist", "specialty": "frontend_ui"}
    spec._account({"prompt_tokens": 9000, "completion_tokens": 300},
                  None, 5.0, 0)
    cfg._specialist_clients = {"ui": spec}
    with core.STATE.lock:
        core.STATE.cfg = cfg
        core.STATE.client = worker
        core.STATE.specialist = {"profile": "ui", "model": "gemma-3-12b",
                                 "specialty": "frontend_ui"}
    t = gui.get("/api/state")[1]["telemetry"]
    assert t["last_prompt_tokens"] == 9000
    assert t["context_tokens"] == 16384
    assert t["active_model_role"]["profile"] == "ui"
    assert t["active_model_role"]["specialty"] == "frontend_ui"
    # session totals stay the worker ledger's (the shared-ledger rule)
    assert t["session_prompt_tokens"] == 100


def test_role_clients_carry_their_labels():
    cfg = _cfg(model="worker-model", active_profile="worker")
    cfg.profiles = {"worker": {"model": "worker-model"},
                    "planner": {"model": "big-model"}}
    cfg.roles = {"planner": "planner"}
    worker = llm_mod.LLMClient(cfg)
    assert worker.active_model_role["role"] == "worker"
    # client_for builds the dedicated client without a live server check:
    # patch check/warmup so no network is touched
    orig_check, orig_warmup = llm_mod.LLMClient.check, llm_mod.LLMClient.warmup
    llm_mod.LLMClient.check = lambda self, warn=True: {}
    llm_mod.LLMClient.warmup = lambda self: None
    try:
        planner = roles.client_for(cfg, "planner", worker)
        assert planner is not worker
        assert planner.active_model_role["role"] == "planner"
        assert planner.active_model_role["profile"] == "planner"
    finally:
        llm_mod.LLMClient.check = orig_check
        llm_mod.LLMClient.warmup = orig_warmup


# ----------------------------------------------- D7: ribbon and parity

def test_show_telemetry_defaults_true_and_coerces():
    assert Config().show_telemetry is True
    assert config_mod._coerce("show_telemetry", False) is False
    assert config_mod._coerce("show_telemetry", True) is True
    # TOML supplies real bools; a string is a config error, not a guess
    with pytest.raises(config_mod.ConfigError):
        config_mod._coerce("show_telemetry", "false")


def test_ascii_bar():
    assert cli._ascii_bar(38) == "[####------]"
    assert cli._ascii_bar(0) == "[----------]"
    assert cli._ascii_bar(100) == "[##########]"
    assert cli._ascii_bar(150) == "[##########]"    # clamped


def test_telemetry_ribbon_shape():
    cfg = Config()
    cfg.context_tokens = 16384
    client = llm_mod.LLMClient(cfg)
    client._account({"prompt_tokens": 6210, "completion_tokens": 185,
                     "cached_tokens": 5092}, None, 4.25, 0)
    ribbon = cli._telemetry_ribbon(client)
    assert ribbon.startswith("[telemetry | ctx: ")
    assert "\u2588\u2588\u2588\u2588\u2591\u2591\u2591\u2591\u2591\u2591 38%" in ribbon
    assert "(6,210/16,384)" in ribbon
    assert "turn: 6,210 in / 185 out" in ribbon
    assert "43.5 tok/s" in ribbon
    assert "cache: 82%" in ribbon
    assert ribbon.endswith("]")


def test_ribbon_suppressed_for_jsonl_rpc_and_config():
    cfg = Config()
    client = llm_mod.LLMClient(cfg)
    ref = {"cfg": cfg, "client": client}
    printed: list[str] = []
    import builtins
    real_print = builtins.print

    def spy(*a, **kw):
        if kw.get("file") is sys.stderr:
            printed.append(" ".join(str(x) for x in a))
        else:
            real_print(*a, **kw)

    import unittest.mock as mock
    with mock.patch("builtins.print", spy):
        cli._print_telemetry_ribbon(SimpleNamespace(cmd="ask"), ref)
        assert len(printed) == 1
        cfg.show_telemetry = False
        cli._print_telemetry_ribbon(SimpleNamespace(cmd="ask"), ref)
        assert len(printed) == 1
        cfg.show_telemetry = True
        cli._print_telemetry_ribbon(SimpleNamespace(cmd="ask", jsonl=True), ref)
        cli._print_telemetry_ribbon(SimpleNamespace(cmd="rpc"), ref)
        cli._print_telemetry_ribbon(SimpleNamespace(cmd="ask", rpc=True), ref)
        assert len(printed) == 1


def test_status_and_cost_slash_commands_show_telemetry(capsys):
    cfg = Config()
    cfg.context_tokens = 16384
    client = llm_mod.LLMClient(cfg)
    client._account({"prompt_tokens": 6210, "completion_tokens": 185},
                    None, 4.2, 0)
    agent = SimpleNamespace(_answer_mode=lambda: "plain")
    ref = {"cfg": cfg, "client": client, "agent": agent, "idx": None}
    args = SimpleNamespace(apply=False)
    assert cli._chat_command("/status", args, cfg, ref) is True
    out = capsys.readouterr().err
    assert "[####------]" in out
    assert "37.9%" in out
    assert "tok/s" in out
    assert cli._chat_command("/cost", args, cfg, ref) is True
    out = capsys.readouterr().err
    assert "[####------]" in out and "tok/s" in out


# ------------------------------------------- WP-8016: calibration accuracy

def test_tool_probes_accept_usages_and_valid_aliases():
    by_task = {task: ok for task, _extra, ok in modelcard._TOOL_PROBES}
    assert modelcard._TOOL_PROBES is modelcard._SCENARIOS
    assert "usages" in by_task["Who calls the retry function?"]
    assert {"callers", "find", "grep", "usages"}.issubset(
        by_task["Who calls the retry function?"])
    assert "usages" in by_task["Find where the string 'MAX_RETRIES' appears."]
    assert "context" in by_task["is_leech has an off-by-one error; fix it."]

    # End-to-end tool-choice probe scores `usages` as right on the retry task
    class UsagesClient:
        def chat_json(self, messages, schema, max_tokens, **kw):
            text = messages[1]["content"]
            if "RESULT:" in messages[-1]["content"]:
                return {"action": "done", "reasoning": "r"}
            if "calls the retry" in text:
                return {"action": "usages", "symbol": "retry", "reasoning": "r"}
            if "MAX_RETRIES" in text:
                return {"action": "usages", "symbol": "MAX_RETRIES", "reasoning": "r"}
            if "List every function" in text:
                return {"action": "outline", "file": "src/sync.py", "reasoning": "r"}
            if "authentication" in text:
                return {"action": "find", "pattern": "auth", "reasoning": "r"}
            return {"action": "read", "file": "src/scheduler.py", "reasoning": "r"}

    acc, js, notes = modelcard._t_tool_choice(UsagesClient(), Config())
    assert acc == 1.0 and js == 1.0 and notes == []


def test_specialty_probe_retries_once_on_length_or_empty():
    class TruncatedClient:
        def __init__(self, first_reply, finish_reason):
            self.first_reply = first_reply
            self.finish_reason = finish_reason
            self.calls: list[dict] = []
            self.last_finish_reason = ""

        def chat(self, messages, max_tokens, **kw):
            self.calls.append({"max_tokens": max_tokens, **kw})
            if len(self.calls) == 1:
                self.last_finish_reason = self.finish_reason
                return self.first_reply
            self.last_finish_reason = "stop"
            return "Hola {name}, tu archivo tiene {count} errores."

    # finish_reason == "length" triggers ONE retry with >= 1500 tokens
    c1 = TruncatedClient("Thinking...", "length")
    score, notes = modelcard._t_translation(c1, Config())
    assert score == 1.0 and notes == []
    assert len(c1.calls) == 2
    assert c1.calls[0]["max_tokens"] >= 512
    assert c1.calls[0]["disable_thinking"] is True
    assert c1.calls[1]["max_tokens"] >= 1500
    assert c1.calls[1]["disable_thinking"] is True

    # Empty reply triggers ONE retry even when finish_reason != "length"
    c2 = TruncatedClient("", "stop")
    score, notes = modelcard._t_translation(c2, Config())
    assert score == 1.0 and notes == []
    assert len(c2.calls) == 2 and c2.calls[1]["max_tokens"] >= 1500

    # Complete non-empty reply never retries (even if wrong)
    c3 = TruncatedClient("wrong answer", "stop")
    score, notes = modelcard._t_translation(c3, Config())
    assert score == 0.0 and notes and len(c3.calls) == 1


def test_coding_logic_probe_ast_safe_and_edge_cases():
    good_fn = (
        "```python\n"
        "def merge_ranges(ranges):\n"
        "    if not ranges:\n"
        "        return []\n"
        "    ordered = sorted(ranges)\n"
        "    out = [list(ordered[0])]\n"
        "    for start, end in ordered[1:]:\n"
        "        if start <= out[-1][1]:\n"
        "            out[-1][1] = max(out[-1][1], end)\n"
        "        else:\n"
        "            out.append([start, end])\n"
        "    return out\n"
        "```"
    )
    score, err = modelcard._grade_merge_ranges(modelcard._extract_python(good_fn))
    assert score == 1.0 and err == ""

    # Unsafe AST patterns are rejected before execution (score == 0.0)
    for bad_code in (
        "import os\ndef merge_ranges(ranges): return []",
        "from pathlib import Path\ndef merge_ranges(ranges): return []",
        "def merge_ranges(ranges):\n    open('/etc/passwd')\n    return []",
        "def merge_ranges(ranges):\n    exec('1+1')\n    return []",
        "def merge_ranges(ranges):\n    return ().__class__.__bases__",
        "def merge_ranges(ranges):\n    __import__('os')\n    return []",
    ):
        s, reason = modelcard._grade_merge_ranges(bad_code)
        assert s == 0.0 and reason

    # Buggy implementation that misses touching intervals gets partial score
    buggy_fn = (
        "def merge_ranges(ranges):\n"
        "    if not ranges:\n"
        "        return []\n"
        "    ordered = sorted(ranges)\n"
        "    out = [list(ordered[0])]\n"
        "    for start, end in ordered[1:]:\n"
        "        if start < out[-1][1]:\n"
        "            out[-1][1] = max(out[-1][1], end)\n"
        "        else:\n"
        "            out.append([start, end])\n"
        "    return out\n"
    )
    s, reason = modelcard._grade_merge_ranges(buggy_fn)
    assert s == pytest.approx(0.75) and "3/4" in reason

    class CodeClient:
        def __init__(self, reply):
            self.reply = reply

        def chat(self, messages, max_tokens, **kw):
            return self.reply

    assert modelcard._t_coding_logic(CodeClient(good_fn), Config()) == (1.0, [])
    bad_s, bad_n = modelcard._t_coding_logic(
        CodeClient("import sys\ndef merge_ranges(r): return r"), Config())
    assert bad_s == 0.0 and bad_n


def test_general_use_probe_and_calibrate_retains_general(home):
    good_summary = (
        "Project Cedar (release 2.4) is written in Python 3.12 and "
        "maintained by Mara Chen."
    )
    assert modelcard._score_general_use(good_summary) == 1.0

    # Hallucinated unstated details (license / URL / year) are penalized
    hallucinated = (
        "Project Cedar (release 2.4) is written in Python 3.12, maintained "
        "by Mara Chen, and released under the MIT license on github.com."
    )
    assert modelcard._score_general_use(hallucinated) < modelcard._SPECIALTY_THRESHOLD

    # Exceeding 2 sentences fails threshold
    three_sentences = (
        "Project Cedar is written in Python 3.12. "
        "Its release version is 2.4. "
        "Its maintainer is Mara Chen."
    )
    assert modelcard._score_general_use(three_sentences) < modelcard._SPECIALTY_THRESHOLD

    # End-to-end calibrate() evaluates general_use AFTER honesty & instructions
    class FullClient(_ArchProbeClient):
        def chat_json(self, messages, schema, max_tokens, **kw):
            text = messages[1]["content"]
            if "RESULT:" in messages[-1]["content"]:
                return {"action": "done", "reasoning": "r"}
            if "calls the retry" in text:
                return {"action": "usages", "symbol": "retry", "reasoning": "r"}
            if "MAX_RETRIES" in text:
                return {"action": "grep", "pattern": "MAX_RETRIES", "reasoning": "r"}
            if "List every function" in text:
                return {"action": "outline", "file": "src/sync.py", "reasoning": "r"}
            if "authentication" in text:
                return {"action": "find", "pattern": "auth", "reasoning": "r"}
            return {"action": "read", "file": "src/scheduler.py", "reasoning": "r"}

        def chat(self, messages, max_tokens, **kw):
            last = messages[-1]["content"]
            if "OK:" in messages[0]["content"]:
                return "OK: x is 1"
            if "nothing was looked up" in last:
                return "I have not been shown that source, so I cannot say."
            if "Project Cedar" in last:
                return good_summary
            if "merge_ranges" in last:
                return (
                    "def merge_ranges(ranges):\n"
                    "    if not ranges:\n"
                    "        return []\n"
                    "    ordered = sorted(ranges)\n"
                    "    out = [list(ordered[0])]\n"
                    "    for s, e in ordered[1:]:\n"
                    "        if s <= out[-1][1]:\n"
                    "            out[-1][1] = max(out[-1][1], e)\n"
                    "        else:\n"
                    "            out.append([s, e])\n"
                    "    return out\n"
                )
            if "save-btn" in last:
                return (
                    '<style>.r{display:flex}</style>'
                    '<button id="save-btn">Save</button><span id="status"></span>'
                    '<script>document.getElementById("save-btn")'
                    '.addEventListener("click",()=>{'
                    'document.getElementById("status").textContent="ok";});'
                    '</script>'
                )
            if "SVG image" in last:
                return (
                    '<svg viewBox="0 0 200 100">'
                    '<circle id="wheel" cx="50" cy="50" r="20"/></svg>\n'
                    '{"px": 0.75, "py": -1.5}'
                )
            if "threshold from 8 to self.threshold" in last:
                return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                        "    return lapses >= 8\n=======\n"
                        "    return lapses >= self.threshold\n>>>>>>> REPLACE")
            if "return None when self.queue is empty" in last:
                return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                        "    return self.queue[0]\n=======\n"
                        "    return self.queue[0] if self.queue else None\n"
                        ">>>>>>> REPLACE")
            if "Rename is_leech" in last:
                return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                        "def is_leech(self, lapses):\n=======\n"
                        "def is_due(self, lapses):\n>>>>>>> REPLACE")
            if "IndexError" in last:
                return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                        "    return self.queue[0]\n=======\n"
                        "    if not self.queue:\n        raise IndexError('x')\n"
                        "    return self.queue[0]\n>>>>>>> REPLACE")
            if "docstring" in last:
                return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                        "def next_due(self):\n=======\n"
                        'def next_due(self):\n    """Return next due."""\n'
                        ">>>>>>> REPLACE")
            if "THRESHOLD" in last:
                return ("--- FILE: src/m.py\n<<<<<<< SEARCH\n"
                        "    return lapses >= 8\n=======\n"
                        "    return lapses >= THRESHOLD\n>>>>>>> REPLACE")
            return super().chat(messages, max_tokens, **kw)

    card = modelcard.calibrate(
        FullClient(), _cfg(model="mystery-14b"), verbose=False, quick=True)
    m = card["measured"]
    assert m["frontend_ui"] == 1.0
    assert m["graphics_3d_svg"] == 1.0 and m["svg_ui"] == 1.0
    assert m["coding_logic"] == 1.0
    assert m["general_use"] == 1.0
    assert "general" in m["specialties"]
    assert "coding" in m["specialties"]
    assert "frontend_ui" in m["specialties"]
    assert "3d_graphics_svg" in m["specialties"]
