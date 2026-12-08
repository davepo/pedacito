"""WP-8410: v0.8.4 plumbing regressions from the overnight dogfood report.

CLI-07 -- a SIGTERM/SIGINT'd run left `.pedacito/run.lock` naming a dead pid;
          when the parent has not reaped it (container PID 1, IDE terminal,
          shell job) the pid is a *zombie*: `os.kill(pid, 0)` succeeds and the
          recorded start time still matches, so the next run reported BUSY
          forever. The lock must self-heal.
CFG-01 -- a non-`*B*` profile (`Inkling-2-Mini`) showed tier `-` because the
          card's `size_bytes` never reached the tier lookup.
CFG-02 -- an explicit `context_tokens` pin got no actionable hardware-VRAM
          warning, and a large reserve could eat the whole usable window.

ROUTE-01 lives in `tests/test_intent_router.py`.

Hermetic: no network, no real model server.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import modelcard, profiles, tiers, workspace
from pedacito.config import Config

LOCAL = "http://127.0.0.1:11434/v1"


def _cfg(model: str = "m", **kw) -> Config:
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = model
    cfg.vram_gb = 24
    cfg.sources = {}
    cfg.auto_detect_context = False
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# --------------------------------------------------------------------------- #
# CLI-07: a zombie holder (dead pid that still answers kill(pid, 0)) is stale.
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(os.name != "posix", reason="zombie detection is procfs")
def test_zombie_run_lock_self_heals_on_next_run(tmp_path):
    if not Path("/proc").is_dir():
        pytest.skip("zombie detection needs procfs")

    import subprocess
    # A child that exits while its Popen is still alive stays a zombie (no
    # wait/reap yet): exactly the state a SIGTERM'd run leaves in a container
    # whose PID 1 never reaps.
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(0)"])
    try:
        for _ in range(200):
            if workspace._pid_state(child.pid) == "Z":
                break
            time.sleep(0.01)
        assert workspace._pid_state(child.pid) == "Z"
        assert workspace._pid_alive(child.pid) is False
        assert workspace._process_start_time(child.pid) > 0.0

        lock = workspace._lock_path(tmp_path)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps({
            "version": 2, "pid": child.pid,
            "start_time": workspace._process_start_time(child.pid),
            "owner_token": "sigterm-victim", "session_id": "",
            "mode": "exclusive", "created_at": 0.0,
        }), encoding="utf-8")

        workspace.acquire_lock(tmp_path)            # dead holder: takeover
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
        workspace.release_lock(tmp_path)
        assert not lock.exists()
    finally:
        child.wait()


def test_zombie_check_never_marks_unknown_state_dead(tmp_path):
    # A normal live process (this one) is alive, and a missing pid has no state.
    assert workspace._pid_alive(os.getpid()) is True
    assert workspace._pid_state(999_999_999) == ""


# --------------------------------------------------------------------------- #
# CFG-01: a card's size_bytes populates a non-`*B*` profile's tier.
# --------------------------------------------------------------------------- #

@pytest.fixture
def card_home(tmp_path, monkeypatch):
    monkeypatch.setattr(modelcard, "_path",
                        lambda: tmp_path / "home" / "model_cards.json")
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def test_profile_tier_from_card_size_bytes(card_home):
    model = "Inkling-2-Mini"
    cfg = _cfg(model)
    cfg.profiles = {"inkling": {"model": model, "base_url": LOCAL,
                                "vram_gb": 24}}
    cfg.active_profile = "inkling"
    modelcard.save_card({
        "version": modelcard.CARD_VERSION,
        "key": f"{LOCAL.rstrip('/')}|{model}", "ts": time.time(),
        "model": model, "url": LOCAL,
        "measured": {"overall": 0.9, "size_bytes": 17_000_000_000},
        "choices": {}, "notes": [], "repeats": 1, "seconds": 1.0,
    })
    rec = next(r for r in profiles.list_profiles(cfg) if r["name"] == "inkling")
    assert rec["tier"] not in ("", "-")
    assert rec["tier"] == tiers.tier_from_size_bytes(17_000_000_000)
    assert rec["size_bytes"] == 17_000_000_000
    assert rec["context_fits"] == config_mod.hardware_context_tokens(
        24, 17_000_000_000)


def test_profile_tier_from_card_inferred_tier(card_home):
    model = "Inkling-2-Mini"
    cfg = _cfg(model)
    cfg.profiles = {"inkling": {"model": model, "base_url": LOCAL}}
    cfg.active_profile = "inkling"
    modelcard.save_card({
        "version": modelcard.CARD_VERSION,
        "key": f"{LOCAL.rstrip('/')}|{model}", "ts": time.time(),
        "model": model, "url": LOCAL,
        "measured": {"overall": 0.9, "size_bytes": 17_000_000_000,
                     "inferred_tier": "medium"},
        "choices": {}, "notes": [], "repeats": 1, "seconds": 1.0,
    })
    rec = next(r for r in profiles.list_profiles(cfg) if r["name"] == "inkling")
    assert rec["tier"] == "medium"


def test_profile_model_size_bytes_key_is_a_valid_profile_setting(tmp_path):
    """CFG-04: a scan persists `model_size_bytes` in the profile block; the
    loader must accept it (it is bookkeeping, not a top-level setting) and the
    tier resolves before the first calibration."""
    path = tmp_path / "config.toml"
    path.write_text(
        '[universal]\nvram_gb = 24\ndefault_profile = "inkling"\n\n'
        '[profiles.inkling]\nmodel = "Inkling-2-Mini"\n'
        f'base_url = "{LOCAL}"\nmodel_size_bytes = 19542101197\n',
        encoding="utf-8")
    cfg = config_mod.load(explicit=path, use_env=False,
                          require_hardware=False, warn_budgets=False)
    assert cfg.model_size_bytes == 19_542_101_197
    rec = next(r for r in profiles.list_profiles(cfg)
               if r["name"] == "inkling")
    assert rec["tier"] not in ("", "-")
    assert rec["size_bytes"] == 19_542_101_197


def test_profile_body_size_bytes_populates_tier():
    model = "Inkling-2-Mini"
    cfg = _cfg(model)
    cfg.profiles = {"inkling": {"model": model, "base_url": LOCAL,
                                "model_size_bytes": 4_000_000_000}}
    cfg.active_profile = "inkling"
    rec = next(r for r in profiles.list_profiles(cfg) if r["name"] == "inkling")
    assert rec["tier"] == "small"        # ~4B <= 10B
    assert rec["size_bytes"] == 4_000_000_000


# --------------------------------------------------------------------------- #
# CFG-02: small context pins clamp cleanly; oversized pins are flagged.
# --------------------------------------------------------------------------- #

def test_explicit_reserve_cannot_eat_the_usable_window():
    cfg = _cfg()
    cfg.context_tokens = 8192
    cfg.sources["context_tokens"] = "config file (x)"
    cfg.reserve_tokens = 8192
    cfg.sources["reserve_tokens"] = "config file (x)"

    config_mod.auto_fit(cfg, verbose=False)

    usable = cfg.context_tokens - cfg.reserve_tokens
    assert usable > 0
    assert cfg.reserve_tokens <= cfg.context_tokens // 2
    assert cfg.max_tokens_answer <= usable
    assert cfg.max_tokens_step <= usable
    assert config_mod.budget_warnings(cfg) == []


def test_explicit_context_pin_above_vram_is_flagged(capsys):
    cfg = _cfg(model="Inkling-2-Mini", active_profile="inkling")
    cfg.context_tokens = 153_709
    cfg.sources["context_tokens"] = "config file (x)"
    cfg.model_size_bytes = 17_000_000_000
    cfg.sources["model_size_bytes"] = "profile 'inkling' (explicit)"
    fits = config_mod.hardware_context_tokens(24, 17_000_000_000)
    assert 0 < fits < cfg.context_tokens

    warns = config_mod.budget_warnings(cfg)
    assert any("pinned to 153,709" in w and "VRAM" in w for w in warns)
    assert any("pdc calibrate --profile inkling" in w for w in warns)

    # --resolved runs auto_fit(verbose=False): the mismatch still surfaces.
    config_mod.auto_fit(cfg, verbose=False)
    err = capsys.readouterr().err
    assert "[config warning]" in err and "153,709" in err
    assert cfg.context_tokens == 153_709       # explicit pin still wins


def test_auto_fit_records_size_inferred_active_tier():
    cfg = _cfg(model="Inkling-2-Mini")
    cfg.model_size_bytes = 17_000_000_000
    cfg.sources["model_size_bytes"] = "profile (explicit)"
    cfg.auto_detect_context = False
    assert cfg.active_tier == ""

    config_mod.auto_fit(cfg, verbose=False)

    assert cfg.active_tier == tiers.tier_from_size_bytes(cfg.model_size_bytes)
