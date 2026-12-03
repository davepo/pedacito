"""WP-7108: Dogfood Round 3 fixes.

Pins three findings so a regression stays traceable:

* DF-026 -- `pdc map`, `pdc files` and `pdc cost` run offline in a fresh
  sandbox (no config.toml, no vram_gb, no running server).
* DF-018 -- `pdc tune --from-traces` recognises "SEARCH/REPLACE mismatch",
  "search_mismatch" and structured trace `events`.
* DF-031 -- the `/theme` receipt follows the active TUI language.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import adaptation  # noqa: E402
from pedacito import cli  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import themes  # noqa: E402

# A port that no test server listens on: any eager probe would fail fast.
DEAD_URL = "http://127.0.0.1:9/v1"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """A fresh user environment: no config.toml, no PEDACITO_* overrides."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "USER_CONFIG", home / "config.toml")
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(themes, "THEMES_FILE", tmp_path / "themes.json")
    monkeypatch.delenv("PEDACITO_THEMES_FILE", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    for key in list(__import__("os").environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)
    return tmp_path


# --------------------------------------------------------------------------- #
# DF-026 -- index inspection commands are offline and need no vram_gb
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("command", ["map", "files", "cost"])
def test_df026_index_inspection_runs_offline_in_fresh_sandbox(
        sandbox, monkeypatch, capsys, command):
    project = sandbox / "project"
    project.mkdir()
    (project / "app.py").write_text(
        "def run():\n    return 1\n", encoding="utf-8")
    (project / "lib.py").write_text(
        "def helper():\n    return 2\n", encoding="utf-8")
    monkeypatch.chdir(project)

    code = cli.main(["index", str(project), "--no-summaries",
                     "--url", DEAD_URL, "--model", "offline-stub"])
    assert code == 0
    capsys.readouterr()

    code = cli.main([command, str(project), "--url", DEAD_URL,
                     "--model", "offline-stub"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert captured.out.strip()
    assert "vram_gb" not in captured.err


def test_df026_map_and_cost_render_without_any_index(sandbox, monkeypatch,
                                                     capsys):
    project = sandbox / "fresh"
    project.mkdir()
    (project / "notes.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.chdir(project)

    assert cli.main(["map", str(project)]) == 0
    assert "notes.py" in capsys.readouterr().out
    assert cli.main(["cost", str(project)]) == 0
    assert "units across" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# DF-018 -- tune --from-traces reads new mismatch wording and events
# --------------------------------------------------------------------------- #

@pytest.fixture
def tune_proj(sandbox, monkeypatch):
    root = sandbox / "tuned"
    root.mkdir()
    traces = root / ".pedacito" / "trajectories"
    traces.mkdir(parents=True)
    payload = {
        "metadata": {"started_at": "2026-01-01T00:00:00+00:00"},
        "messages": [
            {"role": "user", "content": "fix the greeting in app.py"},
            {"role": "tool", "content": "SEARCH/REPLACE mismatch in app.py"},
        ],
        "events": [{"kind": "edit_failed", "reason": "search_mismatch"}],
    }
    (traces / "20260101T000000Z_a.json").write_text(
        json.dumps(payload), encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def test_df018_analyze_traces_counts_mismatch_wording_and_events(tune_proj):
    insights = adaptation.analyze_traces(tune_proj)
    edit = [i for i in insights if i.category == "edit_mismatch"]
    assert len(edit) == 1
    assert edit[0].count >= 2
    assert "app.py" in edit[0].sample_files


def test_df018_events_alone_trigger_edit_mismatch(sandbox):
    root = sandbox / "events_only"
    traces = root / ".pedacito" / "trajectories"
    traces.mkdir(parents=True)
    payload = {
        "metadata": {"started_at": "2026-01-02T00:00:00+00:00"},
        "events": [{"kind": "edit_failed", "reason": "search_mismatch"}],
    }
    (traces / "20260102T000000Z_b.json").write_text(
        json.dumps(payload), encoding="utf-8")
    insights = adaptation.analyze_traces(root)
    assert [i.category for i in insights] == ["edit_mismatch"]


def test_df018_tune_json_emits_insight_and_skill_diff(tune_proj, capsys):
    code = cli.main(["tune", ".", "--from-traces", "--tier", "small", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    categories = [row["category"] for row in payload["insights"]]
    assert "edit_mismatch" in categories
    candidate = payload["candidate"]
    assert candidate["target_path"] == ".pedacito/skills/tier_small.md"
    assert candidate["unified_diff"].strip()
    assert payload["applied"] is False
    assert not (tune_proj / ".pedacito" / "skills" / "tier_small.md").exists()


# --------------------------------------------------------------------------- #
# DF-031 -- the /theme receipt follows the TUI language
# --------------------------------------------------------------------------- #

def _run_theme_switch(sandbox, monkeypatch, capsys, lang):
    project = sandbox / "tui_project"
    project.mkdir(exist_ok=True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(
        "/theme high_contrast_dark\n/quit\n"))
    code = cli.main(["--lang", lang, "tui", str(project),
                     "--screen-reader", "--headless"])
    assert code == 0
    return capsys.readouterr().out


def test_df031_theme_receipt_is_localized_for_pt_br(sandbox, monkeypatch,
                                                    capsys):
    out = _run_theme_switch(sandbox, monkeypatch, capsys, "pt-br")
    assert "Tema: high_contrast_dark (salvo)" in out
    assert "Theme: high_contrast_dark (saved)" not in out
    assert themes.get_active_theme_name() == "high_contrast_dark"


def test_df031_theme_receipt_stays_english_for_en(sandbox, monkeypatch,
                                                  capsys):
    out = _run_theme_switch(sandbox, monkeypatch, capsys, "en")
    assert "Theme: high_contrast_dark (saved)" in out
