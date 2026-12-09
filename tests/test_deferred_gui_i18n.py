"""Regression tests for Deferred Polish D-06 (C4-M8 & C4-L4/C5-L4)."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "pedacito" / "gui" / "static" / "app.js"
CAMPAIGN_JS = ROOT / "pedacito" / "gui" / "static" / "views" / "campaign.js"
LOCALES_DIR = ROOT / "pedacito" / "locales"
LOCALE_FILES = ["en.json", "es.json", "de.json", "fr.json", "ja.json", "pt-br.json", "zh.json"]


def test_thinking_select_annotates_clamped_options():
    src = APP_JS.read_text(encoding="utf-8")
    assert "THINKING_RANK" in src
    assert "gui.thinking.clamped_option" in src
    assert "gui.thinking.clamped_option_title" in src
    assert "value=${lvl} title=${optTitle}" in src


def test_campaign_picker_localizes_status():
    src = CAMPAIGN_JS.read_text(encoding="utf-8")
    assert "tt('st_' + c.status, null, c.status)" in src


def test_d06_i18n_keys_present_in_all_locales():
    required_keys = [
        "gui.thinking.clamped_option",
        "gui.thinking.clamped_option_title",
        "gui.campaign.st_done",
        "gui.campaign.st_running",
        "gui.campaign.st_pending",
        "gui.campaign.st_gated",
        "gui.campaign.st_failed",
        "gui.campaign.st_paused",
        "gui.campaign.st_applied",
        "gui.route.ask",
        "gui.route.task",
    ]
    for fname in LOCALE_FILES:
        data = json.loads((LOCALES_DIR / fname).read_text(encoding="utf-8"))
        for key in required_keys:
            assert key in data, f"Missing {key} in {fname}"
            assert isinstance(data[key], str) and data[key].strip(), f"Empty {key} in {fname}"
