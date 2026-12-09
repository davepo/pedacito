"""Deferred polish package D-01 (v0.8.6).

Regression tests for the config/CLI surface:
* C1-F16  model-card calibration warnings beside `pdc profiles` rows
* C2-B12  discovered local profiles never pin an oversized context window
* C2-B13  "stale" is reserved for the legacy tiny pin, not a deliberate cap
* C5-M1   a VRAM spill caused by an explicit pin points at config.toml
* C5-M2   a non-thinking model's max_thinking_level reads N/A
* C4-L1   `config --check --profile <hosted>` probes only its endpoint
* C4-L3   `pdc checkpoints` pages the last 10 and honours --all

Hermetic: no network, no real user config/cards.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, config_editor, modelcard, profiles, servers
from pedacito import config as config_mod
from pedacito.config import Config

LOCAL = "http://127.0.0.1:11434/v1"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated model-card storage."""
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _cfg(model="mystery-7b", url=LOCAL, **kw):
    cfg = Config()
    cfg.base_url = url
    cfg.model = model
    cfg.vram_gb = 24
    cfg.sources = {}
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _profile_pin(cfg, tokens, *, reserve=1024):
    cfg.context_tokens = tokens
    cfg.reserve_tokens = reserve
    cfg.sources["context_tokens"] = "profile 'p' (via --profile; explicit)"
    return cfg


# --------------------------------------------------------------------------- #
# C1-F16: card calibration warnings beside the profile row
# --------------------------------------------------------------------------- #

def test_profile_row_surfaces_card_warnings(home):
    card = {
        "version": modelcard.CARD_VERSION,
        "key": f"{LOCAL.rstrip('/')}|mystery-7b",
        "ts": time.time(),
        "model": "mystery-7b",
        "url": LOCAL,
        "measured": {"overall": 0.5},
        "choices": {"context_tokens": 32768},
        "notes": ["WARNING: server context_length (4096) is too small for a "
                  "thinking/large model; raise server n_ctx to >=16384"],
        "repeats": 1,
        "seconds": 1.0,
    }
    modelcard.save_card(card)
    cfg = _cfg()
    cfg.profiles = {"p": {"model": "mystery-7b", "base_url": LOCAL}}
    cfg.active_profile = "p"

    rec = next(r for r in profiles.list_profiles(cfg) if r["name"] == "p")
    assert rec["warnings"]
    assert rec["warnings"][0].startswith("WARNING:")

    out = profiles.render([rec])
    assert "!" in out
    assert "server context_length (4096) is too small" in out


# --------------------------------------------------------------------------- #
# C2-B12: generated local profiles keep auto-fit in charge
# --------------------------------------------------------------------------- #

def test_discovered_local_profile_never_pins_a_context_window():
    text = "[universal]\nvram_gb = 8\n"
    entry = {
        "base_url": LOCAL,
        "model": "local-model",
        "provider": "lemonade",
        "context_tokens": 131072,
    }
    out = config_editor.upsert_profiles(text, [entry])
    body = config_editor.profile_body(out, "local-model")
    assert body["model"] == "local-model"
    assert "context_tokens" not in body


def test_discovered_hosted_profile_keeps_its_catalog_window():
    text = "[universal]\nvram_gb = 8\n"
    entry = {
        "base_url": "https://api.example.com/v1",
        "model": "hosted-model",
        "context_tokens": 200000,
    }
    out = config_editor.upsert_profiles(text, [entry])
    body = config_editor.profile_body(out, "hosted-model")
    assert body["context_tokens"] == 200000


# --------------------------------------------------------------------------- #
# C2-B13: stale vs deliberate smaller cap
# --------------------------------------------------------------------------- #

def test_legacy_tiny_pin_is_still_called_stale():
    cfg = _profile_pin(_cfg(), 4096)
    cfg._card = {"choices": {"context_tokens": 32768}}
    warns = config_mod.budget_warnings(cfg)
    assert any("below the calibrated model-card window" in w for w in warns)
    assert any("stale" in w for w in warns)


def test_deliberate_smaller_cap_is_neutral_not_stale():
    cfg = _profile_pin(_cfg(), 8192)
    cfg._card = {"choices": {"context_tokens": 32768}}
    warns = config_mod.budget_warnings(cfg)
    hit = next(w for w in warns if "smaller than the calibrated" in w)
    assert "explicit context_tokens (8192)" in hit
    assert "deliberate smaller cap" in hit
    assert "stale" not in hit


# --------------------------------------------------------------------------- #
# C5-M1: a VRAM spill from an explicit pin points at config.toml
# --------------------------------------------------------------------------- #

def test_vram_spill_warning_points_at_the_file_that_holds_the_pin():
    cfg = _profile_pin(_cfg(model_size_bytes=8_000_000_000), 262144)
    warns = config_mod.budget_warnings(cfg)
    spill = next(w for w in warns if "KV cache will spill" in w)
    assert "config.toml" in spill
    assert "Remove the context_tokens pin" in spill
    # `pdc calibrate` never rewrites config.toml, so it is not the fix.
    assert "calibrate" not in spill.lower()


# --------------------------------------------------------------------------- #
# C5-M2: non-thinking models do not advertise a bogus max level
# --------------------------------------------------------------------------- #

def test_resolved_non_thinking_max_level_reads_na(tmp_path, home, capsys):
    from pedacito import cli

    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text(
        "vram_gb = 8\n"
        "auto_detect_context = false\n"
        "[profiles.p]\n"
        f'base_url = "{LOCAL}"\n'
        'model = "qwen2.5-coder-14b"\n',
        encoding="utf-8",
    )
    rc = cli.main(["config", "--config", str(cfgfile), "--profile", "p",
                   "--resolved", "--root", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "max_thinking_level         N/A (non-thinking)" in out
    assert "thinking_mode              none" in out


# --------------------------------------------------------------------------- #
# C4-L1: a hosted --profile check never touches local daemons
# --------------------------------------------------------------------------- #

class _FakeClient:
    def __init__(self, cfg):
        self.cfg = cfg

    def check(self, warn=False):
        return "hosted-model"

    def loaded_models(self):
        return {}

    def warmup(self):
        return None

    def probe_json_modes(self):     # pragma: no cover - --doctor is not used
        return []


def test_config_check_hosted_profile_skips_local_server_probes(
        tmp_path, home, monkeypatch, capsys):
    from pedacito.cli import cmd_tools

    cfgfile = tmp_path / "c.toml"
    cfgfile.write_text(
        "[profiles.hosted]\n"
        'base_url = "https://api.example.com/v1"\n'
        'model = "hosted-model"\n'
        'api_key = "sk-test"\n'
        "[profiles.local]\n"
        f'base_url = "{LOCAL}"\n'
        'model = "local-model"\n'
        "vram_gb = 8\n",
        encoding="utf-8",
    )
    probed: list[object] = []

    def _record(*args, **kwargs):
        probed.append((args, kwargs))
        return []

    monkeypatch.setattr(servers, "list_server_states", _record)
    monkeypatch.setattr(cmd_tools, "LLMClient", _FakeClient)
    monkeypatch.setattr(modelcard, "load", lambda cfg: None)

    rc = cmd_tools._cmd_config(SimpleNamespace(
        bundle=None, upgrade=False, reference=False, init=False, force=False,
        path=None, config=str(cfgfile), resolved=False, check=True,
        doctor=False, root=str(tmp_path), paths=[str(tmp_path)],
        profile="hosted"), config_mod.load(explicit=cfgfile, profile="hosted",
                                           require_hardware=False,
                                           warn_budgets=False))

    assert rc == 0
    assert probed == []
    out = capsys.readouterr().out
    assert "Connecting to https://api.example.com/v1" in out


# --------------------------------------------------------------------------- #
# C4-L3: `pdc checkpoints` pages like the TUI and accepts --all
# --------------------------------------------------------------------------- #

def test_checkpoints_default_shows_last_ten_with_all_hint(tmp_path, capsys):
    from pedacito import cli

    for i in range(12):
        checkpoints.create_checkpoint(tmp_path, f"cp{i}", mode="task")

    rc = cli.main(["checkpoints", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Showing the last 10 of 12 checkpoints" in out
    assert "--all" in out
    assert "cp0" not in out

    rc = cli.main(["checkpoints", str(tmp_path), "--all"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Showing the last" not in out
    assert "cp0" in out and "cp11" in out
