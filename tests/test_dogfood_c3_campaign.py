"""R-302 regression tests for the campaign dogfood fixes (B5).

Deterministic, offline coverage for the numbered-goal planner defects fixed in
Repair Work Package R-302:

* A numbered-goal list (``1. index.html`` / ``2. src/game.js`` ...) was
  decomposed into work packages with no ``target_files``, so dependency
  inference produced no edges at all (every WP had ``depends_on=[]``). The fix
  assigns each bare file item a target and infers acyclic ``depends_on`` edges
  from imports, test->source relationships, HTML entry->script references and
  explicit file references in descriptions.
* With a ``routine=off, architecture=high`` thinking directive the keyword
  scorer assigned ``off`` to core game/pathing/tower WPs and ``high`` to
  manifest/README WPs. The fix classifies manifest/config/boilerplate files as
  ``routine`` and core architecture/algorithm/game modules as ``architecture``,
  and records a concise ``thinking_decision`` on each WP.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from pedacito.campaign import (  # noqa: E402
    WorkPackage,
    plan_campaign,
    topological_order,
)
from pedacito.config import Config  # noqa: E402


def _cfg(**overrides) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:11434/v1"
    cfg.model = "gemini-3-pro"
    cfg.provider = "gemini"
    cfg.semantic_router_enabled = False
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


# --------------------------------------------------------------------------- #
# B5a: numbered-goal plans get non-empty, acyclic depends_on edges
# --------------------------------------------------------------------------- #

def test_numbered_goal_file_plan_gets_acyclic_dependencies(tmp_path):
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "tests").mkdir(parents=True)
    (tmp_path / "src" / "game.js").write_text(
        "export const game = {};\n", encoding="utf-8")
    (tmp_path / "src" / "main.js").write_text(
        "import { game } from './game.js';\n"
        "export function run() { return game; }\n", encoding="utf-8")
    (tmp_path / "tests" / "game.test.js").write_text(
        "import { game } from '../src/game.js';\n", encoding="utf-8")
    (tmp_path / "index.html").write_text(
        '<script src="src/main.js"></script>\n', encoding="utf-8")
    (tmp_path / "package.json").write_text('{"name": "game"}\n',
                                           encoding="utf-8")

    goal = ("1. index.html\n"
            "2. src/game.js\n"
            "3. src/main.js\n"
            "4. tests/game.test.js\n"
            "5. package.json")
    plan = plan_campaign(goal, [], project_root=tmp_path, is_git=False)

    by_target: dict[str, WorkPackage] = {}
    for wp in plan.work_packages:
        for f in wp.target_files:
            by_target[f] = wp

    # Every numbered item became a file-scoped WP.
    assert "src/game.js" in by_target
    assert "src/main.js" in by_target
    assert "tests/game.test.js" in by_target
    assert "package.json" in by_target

    game_wp = by_target["src/game.js"]
    main_wp = by_target["src/main.js"]
    test_wp = by_target["tests/game.test.js"]

    # main.js imports game.js; tests/game.test.js tests game.js.
    assert game_wp.wp_id in main_wp.dependencies
    assert game_wp.wp_id in test_wp.dependencies

    # Some edges exist, and the graph is acyclic.
    assert any(wp.dependencies for wp in plan.work_packages)
    order = topological_order(plan.work_packages)
    assert len(order) == len(plan.work_packages)
    # game.js is ordered before its importers.
    assert order.index(game_wp.wp_id) < order.index(main_wp.wp_id)
    assert order.index(game_wp.wp_id) < order.index(test_wp.wp_id)


def test_numbered_goal_description_reference_infers_dependency(tmp_path):
    plan = plan_campaign(
        "g",
        [
            WorkPackage("A", title="game", target_files=["src/game.js"]),
            WorkPackage("B", title="renderer",
                        description="Render the board using src/game.js",
                        target_files=["src/render.js"]),
        ],
        project_root=tmp_path, is_git=False)
    by_id = {w.wp_id: w for w in plan.work_packages}
    assert "A" in by_id["B"].dependencies
    topological_order(plan.work_packages)


# --------------------------------------------------------------------------- #
# B5b: per-WP thinking category scoring under a routine/architecture directive
# --------------------------------------------------------------------------- #

def test_thinking_directive_scores_core_and_manifest_wps(tmp_path):
    cfg = _cfg(max_thinking_level="high")
    plan = plan_campaign(
        "turn off thinking for routine WPs and use high thinking for architecture",
        [
            WorkPackage("WP-1", title="Core game logic",
                        description="pathing and tower logic",
                        target_files=["src/game.js"]),
            WorkPackage("WP-2", title="Package manifest",
                        description="package.json build pipeline scripts",
                        target_files=["package.json"]),
            WorkPackage("WP-3", title="Readme", target_files=["README.md"]),
        ],
        project_root=tmp_path, is_git=False, cfg=cfg)

    by_id = {w.wp_id: w for w in plan.work_packages}
    # Core game/pathing/tower logic is complex -> high (or clamped on).
    assert by_id["WP-1"].thinking_level in ("high", "on")
    # Manifest / README are routine -> off, never high.
    assert by_id["WP-2"].thinking_level == "off"
    assert by_id["WP-3"].thinking_level == "off"

    # The decision is persisted and observable for debugging.
    decisions = plan.metadata["thinking_decisions"]
    d1 = decisions["WP-1"]
    d2 = decisions["WP-2"]
    assert d1["category"] == "architecture"
    assert d1["effective_level"] in ("high", "on")
    assert d2["category"] == "routine"
    assert d2["effective_level"] == "off"
    assert d2["reason"]
    assert d1["source"] == "user_directive"
