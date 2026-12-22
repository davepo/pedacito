"""Regression for R13-F1/R05: setup must use the detected live endpoint.

A fresh `pdc setup --runtime lemonade --model <id>` used to ignore the live
Lemonade server its own probe found at 127.0.0.1:11434/v1 and instead write the
static runtime default (127.0.0.1:8000/api/v1), then fail its own calibration
against that dead port. The detected live endpoint must be persisted and handed
to calibration, while an explicit reachable endpoint override still wins.
"""
from __future__ import annotations

from types import SimpleNamespace

from pedacito import modelcard, setup_wizard as setup


def test_setup_explicit_model_uses_live_lemonade_endpoint_and_keeps_override(
        monkeypatch, tmp_path):
    model_id = "Qwen3.5-4B-3D-Coder-Q8_0"
    live_url = "http://127.0.0.1:11434/v1"
    override_url = "http://127.0.0.1:11435/v1"
    hw = setup.HardwareProbe(
        "linux", "x86_64", 16.0, None, "unknown", 100.0, (),
        ({"label": "Lemonade", "runtime": "lemonade",
          "base_url": live_url, "models": [model_id]},),
    )

    plan = setup.recommend_configuration(
        hw, runtime="lemonade", model=model_id)
    assert plan["recommended"]["runtime"] == "lemonade"
    assert plan["recommended"]["base_url"] == live_url
    assert "127.0.0.1:8000" not in plan["recommended"]["base_url"]

    # An explicitly supplied reachable endpoint is not replaced by the
    # detected default-port server.
    override_plan = setup.recommend_configuration(
        hw, runtime="lemonade", model=model_id,
        reachable_servers=[{
            "label": "Lemonade", "runtime": "lemonade",
            "base_url": override_url, "models": [model_id],
        }],
    )
    assert override_plan["recommended"]["base_url"] == override_url

    seen_urls: list[str] = []

    def fake_client(cfg):
        seen_urls.append(cfg.base_url)
        return SimpleNamespace(check=lambda **kw: None, warmup=lambda: None)

    monkeypatch.setattr(setup, "probe_hardware", lambda **kw: hw)
    monkeypatch.setattr(setup, "detect_installed_models", lambda: ())
    monkeypatch.setattr(setup, "router_cache_status", lambda: {})
    monkeypatch.setattr(setup, "LLMClient", fake_client)
    monkeypatch.setattr(modelcard, "calibrate", lambda *a, **kw: {
        "version": modelcard.CARD_VERSION,
        "measured": {"overall": 1.0},
        "choices": {"temperature": 0.2, "temperature_answer": 0.1},
        "provenance": {"status": "partial", "measured": ["context_length"],
                       "deferred": [], "unavailable": []},
    })
    monkeypatch.setattr(modelcard, "save_card",
                        lambda card: tmp_path / "card.json")

    cfg_path = tmp_path / "config.toml"
    res = setup.run_setup(
        non_interactive=True, yes=True, runtime="lemonade", model=model_id,
        skip_smoke=True, practice=False, config_path=cfg_path)

    assert res["ok"] is True
    assert res["selected"]["base_url"] == live_url
    assert res["recommendation"]["base_url"] == live_url
    assert res["calibration"]["ok"] is True
    assert seen_urls == [live_url]
    written = cfg_path.read_text(encoding="utf-8")
    assert f'base_url = "{live_url}"' in written
    assert "127.0.0.1:8000" not in written
