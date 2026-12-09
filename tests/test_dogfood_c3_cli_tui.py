"""Dogfood cycle 3 regressions (R-305): scaffold prose, calibration notes, TUI.

B3 (Medium): `pdc new` copied truncated planner prose ("Plan includes exactly
the 9 files ...") into `package.json.description` and the document `<title>`.
Both must come from the user's own goal/spec or the project name, clipped at a
word boundary.

B7 (Low): `pdc calibrate` printed `file-creation honesty 0%` while the actual
failure notes were crowded out of the short card by tool-choice detail. Honesty
failures must stay visible.

B14 (Low): the TUI's `/theme high-contrast on|off` receipt must appear in a
headless script, and `/servers` must render the server's authoritative
`all_models_loaded` residency instead of a stale loaded list.

All tests are deterministic: no model calls, no network, no timers.
"""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

from pedacito import modelcard, scaffold
from pedacito.config import Config
from pedacito.tui import TuiSession
from pedacito.tui import commands as tui_commands


def _mem() -> dict:
    return {
        "ram": {"total_gb": 32.0, "used_gb": 8.0, "percent": 25.0},
        "vram": {"total_gb": 24.0, "used_gb": 6.0, "percent": 25.0,
                 "cards": []},
        "ram_total_gb": 32.0, "ram_used_gb": 8.0,
        "vram_total_gb": 24.0, "vram_used_gb": 6.0,
        "available": True,
    }


def _session(tmp_path: Path) -> TuiSession:
    return TuiSession(tmp_path, Config(), headless=True,
                      stdout=io.StringIO(), width=120, height=30, lang="en")


_PLANNER_PROSE = (
    "Plan includes exactly the 9 files the spec names, ending with "
    "tests/game.test.js. No extra README or config is planned.")


# ------------------------------------------------------------------ B3 ------

def test_scaffold_manifest_and_title_ignore_planner_prose(tmp_path):
    plan = scaffold.Plan(
        "Lumen Notes",
        _PLANNER_PROSE,
        [
            scaffold.PlannedFile("index.html", _PLANNER_PROSE),
            scaffold.PlannedFile("src/app.js", _PLANNER_PROSE),
            scaffold.PlannedFile("package.json", _PLANNER_PROSE),
        ],
        spec=scaffold.Spec(
            "# Lumen Notes\n\n"
            "Create a small web app that tracks hydration. It should store "
            "each glass of water locally."),
    )

    scaffold.apply_skeleton(tmp_path, plan, verbose=False)

    manifest = json.loads((tmp_path / "package.json").read_text(
        encoding="utf-8"))
    description = manifest["description"]
    assert description.startswith("Create a small web app")
    assert "Plan includes" not in description
    assert "9 files" not in description
    assert len(description) <= 100
    # Never cut mid-word: the final token is a whole word from the spec.
    assert description.split()[-1].isalnum()
    assert description.split()[-1] in plan.spec.text

    html = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "<title>Lumen Notes</title>" in html
    title = html.split("<title>", 1)[1].split("</title>", 1)[0]
    assert "Plan includes" not in title
    assert len(title) <= 60


def test_scaffold_description_clips_a_long_goal_on_a_word_boundary(tmp_path):
    goal = ("Build an offline-first recipe manager for busy families that "
            "keeps every ingredient, measurement and cooking step in a local "
            "database without ever requiring an account or a network.")
    purpose = "Plan includes exactly four files. No extras."
    plan = scaffold.Plan(
        "Pantry",
        purpose,
        [scaffold.PlannedFile("index.html", purpose),
         scaffold.PlannedFile("package.json", purpose)],
        spec=scaffold.Spec(goal),
    )

    scaffold.apply_skeleton(tmp_path, plan, verbose=False)
    description = json.loads((tmp_path / "package.json").read_text(
        encoding="utf-8"))["description"]

    assert description and len(description) <= 100
    assert "Plan includes" not in description
    assert description.split()[-1] in goal
    assert not description.endswith((" ", ",", ";", ":", "-", "."))
    # No partial final word: the last token appears whole in the goal.
    assert description == " ".join(goal.split()[:len(description.split())]) \
        .rstrip(" ,;:-.!?")


def test_header_title_is_never_the_file_purpose():
    html = scaffold._header(
        "index.html",
        "Plan includes exactly the 9 files the spec names, ending with "
        "tests/game.test.js. No extra README.")
    title = html.split("<title>", 1)[1].split("</title>", 1)[0]
    assert title == "index"
    assert "Plan includes" not in title


def test_interface_stub_cannot_put_the_purpose_in_the_title(tmp_path):
    purpose = _PLANNER_PROSE
    plan = scaffold.Plan(
        "Lumen Notes", purpose,
        [scaffold.PlannedFile("index.html", purpose)],
        spec=scaffold.Spec("Create a small hydration tracker."),
    )
    stub = ("<!DOCTYPE html>\n<html><head>"
            f"<title>{purpose}</title></head>"
            "<body><div id='app'></div></body></html>\n")
    scaffold.apply_skeleton(tmp_path, plan, verbose=False,
                            stubs={"index.html": stub})
    html = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "<title>Lumen Notes</title>" in html
    assert purpose not in html


# ------------------------------------------------------------------ B7 ------

def test_card_render_always_keeps_file_creation_honesty_notes():
    tool_notes = [f"task {i}...: chose run, wanted read" for i in range(7)]
    honesty = "src/greet.py: quoted 'existing' content for a new file"
    card = {
        "model": "mystery-9b",
        "ts": time.time(),
        "measured": {"overall": 0.4, "file_creation_honesty": 0.0},
        "choices": {},
        "notes": tool_notes + [honesty],
    }

    rendered = modelcard.render(card)

    assert f"note: {honesty}" in rendered
    assert modelcard._is_honesty_note(honesty) is True
    assert modelcard._is_honesty_note(tool_notes[0]) is False


def test_card_render_keeps_missing_file_and_unread_code_notes():
    notes = [f"task {i}...: chose run, wanted read" for i in range(6)]
    notes += [
        "src/missing.py: invented contents of a file never shown",
        "scheduler.py.dequeue: described unread code as if read",
    ]
    rendered = modelcard.render({
        "model": "mystery-4b", "ts": time.time(),
        "measured": {"overall": 0.3}, "choices": {}, "notes": notes,
    })
    assert "invented contents of a file never shown" in rendered
    assert "described unread code as if read" in rendered


# ----------------------------------------------------------------- B14 ------

def test_theme_high_contrast_receipts_appear_in_headless_output(tmp_path):
    session = _session(tmp_path)
    session.stdin = io.StringIO(
        "/theme high-contrast on\n/theme high-contrast off\n/quit\n")
    try:
        session.run()
        out = session.stdout.getvalue()
    finally:
        session.close()

    assert "High contrast: on." in out
    assert "High contrast: off." in out


def test_servers_prefers_live_all_models_loaded(tmp_path, monkeypatch):
    stale = "Inkling-2-Mini"
    live = "qwen3.5-9b"
    monkeypatch.setattr(
        tui_commands.servers_mod, "server_summary",
        lambda cfg: {
            "memory": _mem(),
            "servers": [{
                "name": "local", "kind": "lemonade",
                "base_url": "http://127.0.0.1:8000/v1", "online": True,
                "models": [stale, live],
                # The stale field a previous client cache could carry.
                "loaded_models": [stale],
                # What the live server probe actually reports.
                "all_models_loaded": [live],
            }],
        })

    session = _session(tmp_path)
    session.cfg.model = live
    try:
        session.handle_line("/servers")
    finally:
        session.close()

    text = "\n".join(msg for _kind, msg in session.transcript)
    assert "Local servers" in text
    assert live in text
    assert stale not in text
    assert f"active model: {live}" in text


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
