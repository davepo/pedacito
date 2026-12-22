"""WP-9502: cold setup, completion truth and compact calibration display."""
import json
from pathlib import Path
import shlex
from types import SimpleNamespace

import pytest
from test_v094_gui_execution_controls import _open, page  # noqa: F401
from test_wp9104_composer_drafts import mock_gui as server  # noqa: F401

from pedacito import cli, domcheck, modelcard, setup_wizard as setup


@pytest.fixture
def local(monkeypatch, tmp_path):
    hw = setup.HardwareProbe(
        "linux", "x86_64", 16, None, "unknown", 100, ("ollama",),
        ({"label": "Ollama", "runtime": "ollama", "base_url": "http://127.0.0.1:11434/v1",
          "models": ("qwen3:4b",)},))
    monkeypatch.setattr(setup, "probe_hardware", lambda **kw: hw)
    monkeypatch.setattr(setup, "router_cache_status", lambda: {})
    client = SimpleNamespace(check=lambda **kw: None, warmup=lambda: None)
    monkeypatch.setattr(setup, "LLMClient", lambda cfg: client)
    monkeypatch.setattr(modelcard, "calibrate", lambda *a, **kw: _card())
    monkeypatch.setattr(modelcard, "save_card", lambda card: tmp_path / "card.json")
    return client, ["setup", "--runtime", "ollama", "--model", "qwen3:4b",
                    "--yes", "--non-interactive", "--config", str(tmp_path / "user.toml")]


def _card():
    return {"version": modelcard.CARD_VERSION, "measured": {},
            "choices": {"temperature": 0.2, "temperature_answer": 0.1},
            "provenance": {"status": "partial", "measured": ["context_length"],
                           "deferred": ["needle"], "unavailable": ["edit_format"]}}


@pytest.mark.parametrize("stage", ["warmup", "calibration", "smoke"])
def test_failed_local_setup_preserves_config_and_reports_recovery(
        local, stage, monkeypatch, capsys, tmp_path):
    client, args = local

    def fail(*a, **kw):
        raise OSError("disk full" if stage == "calibration" else "load failed")

    if stage == "warmup":
        client.warmup = fail
    elif stage == "calibration":
        monkeypatch.setattr(modelcard, "save_card", fail)
    monkeypatch.setattr(setup, "one_shot_completion",
                        lambda *a, **kw: "Not OK" if stage == "smoke" else "OK")
    assert cli.main([*args, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["failure"]["stage"] == stage
    config = tmp_path / "user.toml"
    assert config.is_file() and result["config"]["written"]
    report = setup.format_setup_report(result)
    assert config.as_posix() in report
    recovery = result["recovery"]
    assert result["next_action"] == recovery
    assert f"Next: {recovery}" in report
    if stage == "calibration":
        assert "disk full" in report and "Smoke task passed" in report
        assert "Start the local server" not in result["next_action"]
        assert result["practice"]["next_action"] == recovery
        assert f"`pdc calibrate --recalibrate --config {shlex.quote(config.as_posix())}`" in recovery
    else:
        for command in ("doctor", "setup"):
            assert f"`pdc {command} --config {shlex.quote(config.as_posix())}`" in recovery
    assert "Smoke task passed" not in report or stage == "calibration"


def test_partial_setup_reports_coverage_and_accepts_4b_ack(local, monkeypatch, capsys, tmp_path):
    _, args = local
    args[-1] = str(tmp_path / "custom config.toml")
    monkeypatch.setattr(setup, "one_shot_completion", lambda *a, **kw: " ok.\n")
    assert cli.main(args) == 0
    report = capsys.readouterr().out
    assert "1 measured, 1 deferred, 1 unavailable" in report
    assert f"`pdc calibrate --recalibrate --config {shlex.quote(Path(args[-1]).as_posix())}`" in report
    assert "Smoke task passed" in report


def test_broken_config_returns_structured_recovery_without_overwrite(
        monkeypatch, capsys, tmp_path):
    cfg = tmp_path / "broken config.toml"
    original = (
        "# truncated pre-existing config\n"
        "[profiles.default\n"
        'base_url = "http://127.0.0.1:11434/v1"\n'
    )
    cfg.write_text(original, encoding="utf-8")
    hw = setup.HardwareProbe(
        "linux", "x86_64", 16.0, None, "unknown", 100.0, (), ())
    monkeypatch.setattr(setup, "probe_hardware", lambda **kw: hw)
    monkeypatch.setattr(setup, "detect_installed_models", lambda: ())
    monkeypatch.setattr(setup, "router_cache_status", lambda: {})
    base = ["setup", "--config", str(cfg), "--yes", "--non-interactive",
            "--manual", "--skip-smoke", "--no-practice"]

    rc = cli.main([*base, "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Traceback" not in captured.err
    data = json.loads(captured.out)
    assert data["ok"] is False
    assert data["failed_stage"] == "config_write"
    assert data["config"]["written"] is False
    assert data["config"]["path"] == cfg.as_posix()
    assert "invalid TOML" in data["error"]
    assert data["recovery"] == data["next_action"]
    assert "pdc config --setup" in data["recovery"]
    assert "--config" in data["recovery"]
    assert cfg.read_text(encoding="utf-8") == original
    assert not cfg.with_name(cfg.name + ".bak").exists()

    rc = cli.main(base)
    captured = capsys.readouterr()
    assert rc == 1
    assert "Traceback" not in captured.err + captured.out
    assert "invalid TOML" in captured.err
    assert "pdc config --setup" in captured.err
    assert cfg.read_text(encoding="utf-8") == original
    assert not cfg.with_name(cfg.name + ".bak").exists()


def test_expired_budget_keeps_saved_profile_and_first_failure(local, monkeypatch, capsys):
    _, args = local
    check = setup._SetupTimer._check_budget

    def expire_after_write(timer, stage):
        if stage in ("calibration", "router"):
            raise setup._SetupBudgetExceeded(stage)
        check(timer, stage)

    monkeypatch.setattr(setup._SetupTimer, "_check_budget", expire_after_write)
    assert cli.main([*args, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["config"]["written"] and result["failed_stage"] == "calibration"
    assert result["stage_timings"]["stages"]["calibration"]["status"] == "timeout"


@pytest.mark.skipif(not domcheck.available()[0], reason="Requires Chromium + Playwright")
def test_compact_partial_card_distinguishes_unmeasured_and_zero(page, server):  # noqa: F811
    page.set_viewport_size({"width": 720, "height": 480})
    _open(page, server)
    card = _card()
    missing = modelcard.card_meta(card)
    card["measured"]["overall"] = 0.0
    zero = modelcard.card_meta(card)
    lines = page.evaluate("""async cards => {
        const {calLine, calTitle} = await import('/static/views/settings_providers.js');
        return cards.map(c => [calLine(c), calTitle(c)].join('\\n'));
    }""", [missing, zero])
    assert "Partial" in lines[0] and "0.00" not in lines[0]
    assert "1 deferred" in lines[0] and "1 unavailable" in lines[0]
    assert "0.00" in lines[1]
