"""WP-5303: capability-aware evidence hints and planner visual-tool gating.

`_evidence_hint` must never promise a live tool this run disables, and the
planner must not emit visual/browser-observation tasks when neither `browser`
nor `screenshot` is enabled (even if `run`/`run_test` are).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import loop
from pedacito.config import Config


# ------------------------------------------------------------ _evidence_hint
def test_evidence_hint_without_cfg_keeps_the_legacy_promise():
    hint = loop._evidence_hint(
        "Run the game in the browser and verify the page renders with a "
        "diamond head")
    assert "lookup" in hint.lower()
    for name in ("run", "screenshot", "browser"):
        assert f"`{name}`" in hint
    # The legacy three-tool hint also carries the visual-observation note.
    assert "page/canvas SHOWED" in hint
    # Non-evidence tasks still get nothing.
    assert loop._evidence_hint("Double the snake's body height") == ""


def test_evidence_hint_shell_only_never_names_visual_tools():
    cfg = Config(allow_shell=True, allow_browser=False,
                 allow_screenshots=False, enable_run_test_in_gather=False)
    hint = loop._evidence_hint(
        "Verify the canvas layout in browser", cfg)
    assert hint
    assert "`run`" in hint
    assert "browser" not in hint
    assert "screenshot" not in hint


def test_evidence_hint_empty_when_no_live_tool_is_enabled():
    cfg = Config(allow_shell=False, allow_browser=False,
                 allow_screenshots=False, enable_run_test_in_gather=False)
    assert loop._evidence_hint("Run the game and verify it starts", cfg) == ""


def test_evidence_hint_browser_only_names_browser_not_screenshot():
    cfg = Config(allow_shell=False, allow_browser=True,
                 allow_screenshots=False, enable_run_test_in_gather=False)
    hint = loop._evidence_hint(
        "Open the page in browser and verify the layout", cfg)
    assert "browser" in hint
    assert "screenshot" not in hint


def test_enabled_live_tools_without_cfg_is_the_legacy_tuple():
    assert loop._enabled_live_tools(None) == ("run", "screenshot", "browser")


# ------------------------------------------------------- planner gating note
class _RecordingPlanner:
    def __init__(self):
        self.systems: list[str] = []

    def chat_json(self, messages, schema, max_tokens=2000, **kw):
        self.systems.append(messages[0]["content"])
        return {"tasks": [{"title": "Add the helper function"}]}


def test_planner_warns_against_visual_tasks_when_no_visual_tool():
    planner = _RecordingPlanner()
    cfg = Config(allow_shell=True, allow_browser=False,
                 allow_screenshots=False, tier="large")
    loop.generate_tasks("Build an arcade game", planner, cfg)
    system = planner.systems[-1]
    assert "VISUAL TOOL AVAILABILITY NOTE" in system
    assert "browser-observation" in system
    assert "run_test" in system


def test_planner_omits_visual_note_when_browser_is_enabled():
    planner = _RecordingPlanner()
    cfg = Config(allow_shell=True, allow_browser=True,
                 allow_screenshots=False, tier="large")
    loop.generate_tasks("Build an arcade game", planner, cfg)
    assert "VISUAL TOOL AVAILABILITY NOTE" not in planner.systems[-1]
