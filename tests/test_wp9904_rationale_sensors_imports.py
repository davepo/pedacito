"""WP-9904: rationale-preserving project recipes, rule-to-sensor promotion
and dry-run imports with offline rollback (Slice 7C).

Hermetic by construction: every test works inside ``tmp_path`` only, never
touches the network, never calls a model, and isolates the user config/state
dirs. Security negative controls (credential refusal, execution-grant refusal,
path containment, fail-closed sensors) are first-class here.
"""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checks, cli, config as config_mod  # noqa: E402
from pedacito import evidence_recipes, importers, sensor_promotion, skills
from pedacito.evidence_recipes import ProjectRecipeError  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCALES_DIR = REPO_ROOT / "pedacito" / "locales"
VIEWS_DIR = REPO_ROOT / "pedacito" / "gui" / "static" / "views"
SUPPORTED_LANGS = ("en", "es", "de", "fr", "ja", "pt-br", "zh")

DUMMY_SECRET = "sk-test-DOES-NOT-LEAK-12345"


# --------------------------------------------------------------- fixtures


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated user config AND state dirs: nothing reads the real ~/.config."""
    cfg_path = tmp_path / "home" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    return tmp_path


@pytest.fixture
def proj(tmp_path):
    """A bare project root with a src/ package directory."""
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    return root


class _Cfg:
    """Minimal offline config stand-in for tier/model-state probing."""

    def __init__(self, **kwargs):
        self.use_skills = True
        for key, value in kwargs.items():
            setattr(self, key, value)


def _run_cli(argv, capsys):
    code = cli.main(argv)
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def _open_gui(monkeypatch, root):
    from pedacito.gui import core, server
    monkeypatch.setattr(core.STATE, "root", str(root))
    monkeypatch.setattr(core.STATE, "cfg", None)
    return server


def _tui(tmp_path, stdin=""):
    from pedacito.config import Config
    from pedacito.tui import TuiSession
    return TuiSession(
        tmp_path, Config(check_for_updates=False), headless=True,
        stdin=io.StringIO(stdin), stdout=io.StringIO(), width=100, height=30)


def _tui_text(session) -> str:
    return "\n".join(line for _kind, line in session.transcript)


# ============================================ 1. rationale project recipes

def test_promote_verified_fix_carries_full_schema(proj):
    (proj / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    out = evidence_recipes.promote_project_recipe(
        proj,
        problem="pytest crashes with a UnicodeDecodeError on windows runners",
        fix="set PYTHONIOENCODING=utf-8 and read files with encoding='utf-8'",
        verification_rationale="suite passes 10/10 twice on a clean checkout",
        model_tier="small",
        model_version="1.4.0",
        prerequisites=["pytest installed"],
        scope=["src"],
        source_sha="abc1234",
        rollback_ref="v0.9.8",
        recipe_id="pytest-encoding-fix",
        target_files=["src/app.py"],
    )
    assert out["ok"] is True
    for field in ("id", "version", "problem", "fix", "verification_rationale",
                  "model_tier", "model_version", "prerequisites", "scope",
                  "source_sha", "rollback_ref", "status"):
        assert field in out, field
    assert out["id"] == "pytest-encoding-fix"
    assert out["version"] == 1
    assert out["status"] == "active"
    assert out["model_tier"] == "small"
    assert out["model_version"] == "1.4.0"
    assert out["prerequisites"] == ["pytest installed"]
    assert out["scope"] == ["src"]
    assert out["source_sha"] == "abc1234"
    assert out["rollback_ref"] == "v0.9.8"
    assert out["target_files"] == ["src/app.py"]
    assert re.fullmatch(r"[0-9a-f]{40}", out["file_hashes"]["src/app.py"])
    stored_path = (proj / ".pedacito" / "project-recipes"
                   / "pytest-encoding-fix.json")
    assert stored_path.is_file()
    stored = json.loads(stored_path.read_text(encoding="utf-8"))
    assert stored["schema"] == "pedacito/project-recipe-v1"
    assert stored["status"] == "active"
    assert stored["verification_rationale"]


@pytest.mark.parametrize("field", ["problem", "fix", "verification_rationale"])
def test_promote_refuses_empty_core_fields(proj, field):
    kwargs = {"problem": "p", "fix": "f", "verification_rationale": "v"}
    kwargs[field] = "   "
    with pytest.raises(ProjectRecipeError):
        evidence_recipes.promote_project_recipe(proj, **kwargs)


def test_repromote_increments_version_and_reactivates(proj):
    kwargs = dict(problem="flake on retry", fix="seed the tmp dir",
                  verification_rationale="suite green twice",
                  recipe_id="retry-flake-fix")
    evidence_recipes.promote_project_recipe(proj, **kwargs)
    evidence_recipes.contradict_project_recipe(
        proj, "retry-flake-fix", "fix stopped working")
    second = evidence_recipes.promote_project_recipe(proj, **kwargs)
    assert second["version"] == 2
    assert second["status"] == "active"
    third = evidence_recipes.promote_project_recipe(proj, **kwargs)
    assert third["version"] == 3


def test_list_get_and_unknown_ids_are_read_safe(proj):
    evidence_recipes.promote_project_recipe(
        proj, problem="alpha issue", fix="alpha fix",
        verification_rationale="alpha verified", recipe_id="alpha-fix")
    evidence_recipes.promote_project_recipe(
        proj, problem="beta issue", fix="beta fix",
        verification_rationale="beta verified", recipe_id="beta-fix")
    rows = evidence_recipes.list_project_recipes(proj)
    assert [r["id"] for r in rows] == ["alpha-fix", "beta-fix"]
    assert all(r["ok"] is True and "drift" in r for r in rows)
    got = evidence_recipes.get_project_recipe(proj, "alpha-fix")
    assert got is not None and got["problem"] == "alpha issue"
    assert evidence_recipes.get_project_recipe(proj, "nope-fix") is None
    assert evidence_recipes.get_project_recipe(proj, "../escape") is None
    assert evidence_recipes.get_project_recipe(proj, "") is None
    # malformed storage is skipped, never raised
    bad = proj / ".pedacito" / "project-recipes" / "broken.json"
    bad.write_text("{not json", encoding="utf-8")
    assert [r["id"] for r in evidence_recipes.list_project_recipes(proj)] \
        == ["alpha-fix", "beta-fix"]


def test_select_returns_only_active_relevant_recipes(proj):
    evidence_recipes.promote_project_recipe(
        proj, problem="pytest encoding crash on windows",
        fix="export PYTHONIOENCODING utf-8",
        verification_rationale="green twice", recipe_id="enc-fix")
    evidence_recipes.promote_project_recipe(
        proj, problem="database migration timeout",
        fix="increase lock timeout",
        verification_rationale="migration completes", recipe_id="db-fix")
    task = "fix the pytest encoding crash on windows"
    picked = evidence_recipes.select_project_recipes(proj, task)
    assert [p["id"] for p in picked] == ["enc-fix"]
    assert picked[0]["score"] > 0
    assert "problem:" in picked[0]["body"]
    rendered = evidence_recipes.render_project_recipes(proj, task)
    assert "enc-fix" in rendered and "db-fix" not in rendered
    # zero tokens when nothing matches / no task / skills disabled
    assert evidence_recipes.render_project_recipes(proj, "unrelated chores") == ""
    assert evidence_recipes.select_project_recipes(proj, "") == []
    assert evidence_recipes.select_project_recipes(
        proj, task, cfg=_Cfg(use_skills=False)) == []


def test_tier_gating_zero_tokens_when_gated(proj):
    evidence_recipes.promote_project_recipe(
        proj, problem="small model loop", fix="add a guard clause",
        verification_rationale="verified", model_tier="large",
        recipe_id="large-fix")
    task = "small model loop"
    assert [p["id"] for p in evidence_recipes.select_project_recipes(
        proj, task, cfg=_Cfg(tier="large"))] == ["large-fix"]
    # WP-9802 gating: a recipe tagged for a higher tier is invisible (0 tokens)
    # on a lower-tier run, and renders to ''.
    assert evidence_recipes.select_project_recipes(
        proj, task, cfg=_Cfg(tier="small")) == []
    assert evidence_recipes.render_project_recipes(
        proj, task, cfg=_Cfg(tier="small")) == ""


def test_reuse_across_model_configs_increments_use_count(proj):
    evidence_recipes.promote_project_recipe(
        proj, problem="encoding crash", fix="utf-8 env",
        verification_rationale="green", recipe_id="enc2")
    task = "encoding crash"
    assert len(evidence_recipes.select_project_recipes(
        proj, task, cfg=_Cfg(tier="small"))) == 1
    assert len(evidence_recipes.select_project_recipes(
        proj, task, cfg=_Cfg(tier="large"))) == 1
    stored = evidence_recipes.get_project_recipe(proj, "enc2")
    assert stored["use_count"] == 2
    assert stored["last_used_at"]


def test_stale_after_target_file_mutation_and_verify_reactivates(proj):
    target = proj / "src" / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")
    evidence_recipes.promote_project_recipe(
        proj, problem="app breaks", fix="pin the version",
        verification_rationale="suite green", recipe_id="app-fix",
        target_files=["src/app.py"])
    assert evidence_recipes.get_project_recipe(proj, "app-fix")["status"] \
        == "active"
    target.write_text("x = 2\n", encoding="utf-8")
    row = evidence_recipes.get_project_recipe(proj, "app-fix")
    assert row["status"] == "stale"
    assert "file-changed" in row["stale_reason"]
    summary = evidence_recipes.evaluate_project_recipes(proj)
    assert summary["stale"] == 1 and summary["active"] == 0
    # stale recipes contribute zero prompt tokens
    assert evidence_recipes.select_project_recipes(proj, "app breaks") == []
    assert evidence_recipes.render_project_recipes(proj, "app breaks") == ""
    # verify re-snapshots and reactivates
    verified = evidence_recipes.verify_project_recipe(proj, "app-fix")
    assert verified["status"] == "active"
    assert verified["version"] == 2
    assert verified["stale_reason"] == ""
    assert evidence_recipes.get_project_recipe(proj, "app-fix")["status"] \
        == "active"


def test_stale_after_missing_file_and_repository_sha_change(proj):
    gone = proj / "src" / "gone.py"
    gone.write_text("x = 1\n", encoding="utf-8")
    evidence_recipes.promote_project_recipe(
        proj, problem="gone", fix="restore", verification_rationale="ok",
        recipe_id="gone-fix", target_files=["src/gone.py"],
        source_sha="1111111")
    gone.unlink()
    row = evidence_recipes.get_project_recipe(proj, "gone-fix")
    assert row["status"] == "stale"
    assert "file-missing" in row["stale_reason"]
    # repository sha drift surfaces through evaluate(current_sha=...)
    evidence_recipes.promote_project_recipe(
        proj, problem="sha drift", fix="rebase", verification_rationale="ok",
        recipe_id="sha-fix", source_sha="1111111")
    summary = evidence_recipes.evaluate_project_recipes(
        proj, current_sha="2222222")
    by_id = {r["id"]: r for r in summary["recipes"]}
    assert by_id["sha-fix"]["status"] == "stale"
    assert "repository-changed" in by_id["sha-fix"]["stale_reason"]


def test_stale_on_model_upgrade_and_verify_resnapshots(proj):
    evidence_recipes.promote_project_recipe(
        proj, problem="old model quirk", fix="workaround",
        verification_rationale="verified", model_version="1.2.3",
        recipe_id="old-model-fix")
    upgraded = _Cfg(model_version="2.0.0")
    row = evidence_recipes.get_project_recipe(proj, "old-model-fix",
                                              cfg=upgraded)
    assert row["status"] == "stale"
    assert "model-upgrade" in row["stale_reason"]
    assert evidence_recipes.select_project_recipes(
        proj, "old model quirk", cfg=upgraded) == []
    verified = evidence_recipes.verify_project_recipe(
        proj, "old-model-fix", cfg=upgraded)
    assert verified["status"] == "active"
    assert verified["model_version"] == "2.0.0"
    assert evidence_recipes.get_project_recipe(
        proj, "old-model-fix", cfg=upgraded)["status"] == "active"


def test_contradict_retires_and_stays_retired(proj):
    evidence_recipes.promote_project_recipe(
        proj, problem="bug", fix="fix", verification_rationale="v",
        recipe_id="c-fix")
    out = evidence_recipes.contradict_project_recipe(
        proj, "c-fix", "the fix no longer reproduces")
    assert out["status"] == "retired"
    assert out["stale_reason"] == "the fix no longer reproduces"
    rows = evidence_recipes.list_project_recipes(proj)
    assert rows[0]["status"] == "retired"
    assert evidence_recipes.select_project_recipes(proj, "bug") == []
    assert evidence_recipes.render_project_recipes(proj, "bug") == ""
    # drift never implicitly revives a retired recipe
    summary = evidence_recipes.evaluate_project_recipes(proj,
                                                        current_sha="9999999")
    assert summary["retired"] == 1
    with pytest.raises(ProjectRecipeError):
        evidence_recipes.contradict_project_recipe(proj, "missing-id", "x")


def test_recipe_id_and_target_path_safety(proj):
    with pytest.raises(ProjectRecipeError):
        evidence_recipes.promote_project_recipe(
            proj, problem="p", fix="f", verification_rationale="v",
            recipe_id="../../etc/evil")
    with pytest.raises(ProjectRecipeError):
        evidence_recipes.promote_project_recipe(
            proj, problem="p", fix="f", verification_rationale="v",
            recipe_id="UPPER Case!")
    # traversal target files are never resolved or hashed
    (proj / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    evidence_recipes.promote_project_recipe(
        proj, problem="p", fix="f", verification_rationale="v",
        recipe_id="safe-targets",
        target_files=["../outside.py", "src/ok.py"])
    row = evidence_recipes.get_project_recipe(proj, "safe-targets")
    assert row["target_files"] == ["src/ok.py"]
    assert "src/ok.py" in row["file_hashes"]


def test_skills_render_selected_includes_active_recipes_only(proj):
    evidence_recipes.promote_project_recipe(
        proj, problem="encoding crash in tests", fix="utf-8 env var",
        verification_rationale="green", recipe_id="skill-enc")
    task = "encoding crash in tests"
    text = skills.render_selected(proj, task, _Cfg())
    assert "PROJECT RECIPES FOR THIS TASK" in text
    assert "skill-enc" in text
    assert skills.project_recipe_suggestions(proj, task, _Cfg())
    # retired -> quietly excluded from the first-turn block
    evidence_recipes.contradict_project_recipe(proj, "skill-enc", "contradicted")
    text2 = skills.render_selected(proj, task, _Cfg())
    assert "PROJECT RECIPES FOR THIS TASK" not in text2
    assert skills.project_recipe_suggestions(proj, task, _Cfg()) == []
    assert skills.render_project_recipes(proj, task, _Cfg()) == ""


# ============================================ 2. rule-to-sensor promotion

def test_rule_candidates_from_rules_md_agents_md_and_memory(proj):
    (proj / ".pedacito").mkdir()
    (proj / ".pedacito" / "rules.md").write_text(
        "# Style\n"
        "- Never use bare except: handlers\n"
        "- Keep line length under 100 (ruff E501)\n", encoding="utf-8")
    (proj / "AGENTS.md").write_text(
        "# Rules\n- Annotate all public functions with type hints\n",
        encoding="utf-8")
    (proj / ".pedacito" / "memory.md").write_text(
        "## Conventions\n- Avoid print statements in library code\n",
        encoding="utf-8")
    rows = sensor_promotion.list_rule_candidates(proj)
    by_rule = {r["rule"]: r for r in rows}
    assert "Never use bare except: handlers" in by_rule
    assert by_rule["Never use bare except: handlers"]["source"] \
        == ".pedacito/rules.md"
    assert by_rule["Never use bare except: handlers"]["suggested_kind"] \
        == "pytest"
    assert by_rule["Keep line length under 100 (ruff E501)"]["suggested_kind"] \
        == "ruff"
    assert by_rule["Annotate all public functions with type hints"]["source"] \
        == "AGENTS.md"
    assert by_rule["Annotate all public functions with type hints"]["suggested_kind"] \
        == "typecheck"
    assert by_rule["Avoid print statements in library code"]["source"] \
        == ".pedacito/memory.md"
    # read-only: candidates never write anything
    assert not (proj / ".pedacito" / "sensors").exists()


def test_promote_bare_except_rule_to_deterministic_pytest_sensor(proj):
    (proj / "src" / "clean.py").write_text(
        "def f():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n", encoding="utf-8")
    out = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use bare except: handlers", kind="pytest", scope=["src"])
    assert out["ok"] is True
    assert out["dry_run"] is False
    assert out["fail_closed"] is True
    sensor_id = out["id"]
    assert out["test_file"].startswith(".pedacito/sensors/test_sensor_")
    assert (proj / out["test_file"]).is_file()
    assert (proj / ".pedacito" / "sensors" / "registry.json").is_file()
    sensors = sensor_promotion.list_sensors(proj)
    assert [s["id"] for s in sensors] == [sensor_id]
    assert sensors[0]["fail_closed"] is True
    assert sensors[0]["test_file_exists"] is True
    # compliant code -> the deterministic sensor passes
    result = sensor_promotion.run_sensor(proj, sensor_id, timeout=120)
    assert result["ok"] is True and result["passed"] is True, result
    # violating code -> fail-closed failure, never a silent pass
    (proj / "src" / "bad.py").write_text(
        "def g():\n"
        "    try:\n"
        "        pass\n"
        "    except:\n"
        "        pass\n", encoding="utf-8")
    bad = sensor_promotion.run_sensor(proj, sensor_id, timeout=120)
    assert bad["ok"] is False
    assert bad["passed"] is False
    assert bad["status"] == "failed"
    assert "bare except" in bad["output"]
    # run_sensors aggregates every registered sensor
    summary = sensor_promotion.run_sensors(proj)
    assert summary["total"] == 1 and summary["failed_count"] == 1
    assert summary["passed"] is False


def test_sensor_fail_closed_when_generated_test_missing(proj):
    (proj / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    out = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use bare except", kind="pytest", scope=["src"])
    sensor_id = out["id"]
    (proj / out["test_file"]).unlink()
    result = sensor_promotion.run_sensor(proj, sensor_id, timeout=60)
    assert result["passed"] is False
    assert result["status"] == "failed"
    assert "missing" in result["reason"]


def test_sensor_fail_closed_when_tool_missing(proj, monkeypatch):
    out = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use bare except", kind="pytest")
    sensor_id = out["id"]
    import importlib.util
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name, *args, **kwargs):
        if name == "pytest":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = sensor_promotion.run_sensor(proj, sensor_id, timeout=60)
    assert result["passed"] is False
    assert "pytest is not installed" in result["reason"]


def test_ruff_sensor_fail_closed_on_missing_config_and_unknown_command(proj):
    (proj / "src").mkdir(exist_ok=True)
    (proj / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    out = sensor_promotion.promote_rule_to_sensor(
        proj, "Keep line length under 88 (ruff E501)", kind="ruff",
        scope=["src"])
    sensor_id = out["id"]
    assert out["config_file"] == ".pedacito/sensors/ruff.toml"
    assert (proj / out["config_file"]).is_file()
    (proj / out["config_file"]).unlink()
    result = sensor_promotion.run_sensor(proj, sensor_id, timeout=60)
    assert result["passed"] is False
    assert "config file is missing" in result["reason"]
    # a sensor whose command tool does not exist fails closed too
    out2 = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use eval(", kind="ruff", scope=["src"],
        rule_id="no-eval", command="definitely-missing-tool-xyz --check")
    result2 = sensor_promotion.run_sensor(proj, out2["id"], timeout=60)
    assert result2["passed"] is False
    assert "command not found" in result2["reason"]


def test_dry_run_promotion_writes_nothing(proj):
    out = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use bare except", kind="pytest", dry_run=True)
    assert out["ok"] is True
    assert out["dry_run"] is True
    assert out["files"]  # full artifact preview is carried
    assert not (proj / ".pedacito" / "sensors").exists()
    assert sensor_promotion.list_sensors(proj) == []


def test_agents_md_never_rewritten_unless_remove_requested(proj):
    agents = proj / "AGENTS.md"
    agents.write_text(
        "# Rules\n"
        "- Never use bare except: handlers\n"
        "- Keep tests hermetic\n", encoding="utf-8")
    before = agents.read_text(encoding="utf-8")
    out = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use bare except: handlers", kind="pytest")
    assert out["ok"] is True
    assert out["agents_md_removal_offered"] is True
    assert out["removed_from_source"] is False
    assert agents.read_text(encoding="utf-8") == before  # untouched
    assert any("duplicated in AGENTS.md" in w for w in out["warnings"])
    out2 = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use bare except: handlers", kind="pytest",
        remove_from_source=True)
    assert out2["removed_from_source"] is True
    after = agents.read_text(encoding="utf-8")
    assert "Never use bare except" not in after
    assert "Keep tests hermetic" in after  # other content preserved


def test_agents_md_brevity_warning_and_content_never_lost(proj):
    long_text = ("# Rules\n" + "\n".join(
        f"- Rule number {i}: keep the build fast and green"
        for i in range(120)) + "\n")
    (proj / "AGENTS.md").write_text(long_text, encoding="utf-8")
    out = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use bare except", kind="pytest")
    assert out["agents_md"]["long"] is True
    assert any("AGENTS.md is long" in w for w in out["warnings"])
    # the brevity advice never silently deletes prose
    assert (proj / "AGENTS.md").read_text(encoding="utf-8") == long_text


def test_checks_integration_exposes_registered_sensors(proj):
    (proj / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    out = sensor_promotion.promote_rule_to_sensor(
        proj, "Never use bare except", kind="pytest", scope=["src"],
        rule_id="no-bare-except")
    sensor_id = out["id"]
    rows = checks.sensor_checks(proj)
    assert any(r["name"] == f"sensor:{sensor_id}" and r["kind"] == "sensor"
               and r["fail_closed"] and r["available"] for r in rows)
    all_checks = checks.project_checks(proj)
    assert any(r.get("sensor_id") == sensor_id for r in all_checks)
    detected = checks.detect_project_checks(proj)
    assert any(r.get("sensor_id") == sensor_id for r in detected)


# ============================================ 3. dry-run imports & rollback

def test_preview_agents_claude_skill_prompt_and_mcp_kinds(proj):
    src = proj / "sources"
    (src / "nested").mkdir(parents=True)
    (src / "commands").mkdir()
    (src / "CLAUDE.md").write_text("# Claude rules\n- Be concise\n",
                                   encoding="utf-8")
    (src / "nested" / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
    (src / "commands" / "deploy.md").write_text("Deploy steps\n",
                                                encoding="utf-8")
    (src / "mcp.json").write_text(json.dumps(
        {"mcpServers": {"github": {"command": "npx",
                                   "args": ["-y", "server-github"]}}}),
        encoding="utf-8")
    (src / "mcp_servers.toml").write_text(
        '[mcp_servers.github]\ncommand = "npx"\n'
        'args = ["-y", "server-github"]\n', encoding="utf-8")

    preview = importers.preview_import(proj, str(src / "CLAUDE.md"))
    assert preview["ok"] is True and preview["dry_run"] is True
    item = preview["items"][0]
    assert item["kind"] == "instruction"
    assert item["target"] == ".pedacito/instructions.md"
    assert item["status"] == "new"
    assert not (proj / ".pedacito" / "instructions.md").exists()

    skill = importers.preview_import(proj, str(src / "nested" / "SKILL.md"))
    assert skill["items"][0]["kind"] == "skill"
    assert skill["items"][0]["target"] == ".pedacito/skills/nested/SKILL.md"

    prompt = importers.preview_import(proj, str(src / "commands" / "deploy.md"))
    assert prompt["items"][0]["kind"] == "command"
    assert prompt["items"][0]["target"] == ".pedacito/commands/deploy.md"

    mcp = importers.preview_import(proj, str(src / "mcp.json"))
    assert mcp["items"][0]["kind"] == "mcp"
    assert mcp["items"][0]["target"] == ".pedacito/mcp_servers.toml.example"
    assert mcp["items"][0]["status"] == "new"

    toml = importers.preview_import(proj, str(src / "mcp_servers.toml"))
    assert toml["items"][0]["kind"] == "mcp"

    mapping = importers.preview_import(
        proj, {"mcpServers": {"fs": {"command": "npx", "args": ["server-fs"]}}})
    assert mapping["items"][0]["kind"] == "mcp"
    # preview never writes anything anywhere
    assert not (proj / ".pedacito").exists()


def test_preview_shows_conflict_when_target_exists(proj):
    (proj / ".pedacito").mkdir()
    (proj / ".pedacito" / "instructions.md").write_text("existing\n",
                                                        encoding="utf-8")
    src = proj / "in" / "CLAUDE.md"
    src.parent.mkdir(parents=True)
    src.write_text("# new rules\n", encoding="utf-8")
    preview = importers.preview_import(proj, str(src))
    item = preview["items"][0]
    assert item["status"] == "conflict"
    assert item["conflicts"]
    assert preview["summary"]["conflict"] == 1
    assert "unchanged" not in item  # differing content is a real conflict


def test_preview_flags_unsupported_settings(proj):
    src = proj / "settings.json"
    src.write_text(json.dumps({"theme": "dark", "verbose": True}),
                   encoding="utf-8")
    preview = importers.preview_import(proj, str(src))
    item = preview["items"][0]
    assert item["kind"] == "settings"
    assert item["status"] == "unsupported"
    assert preview["unsupported"]
    assert preview["summary"]["unsupported"] == 1


def test_credential_refusal_masks_preview_and_never_writes_secret(proj):
    # the source lives OUTSIDE the project root so "zero secret bytes under
    # root" is an unambiguous negative control
    external = proj.parent / "external-sources"
    external.mkdir()
    mcp_path = external / "mcp.json"
    mcp_path.write_text(json.dumps({
        "mcpServers": {"github": {
            "command": "npx",
            "env": {"GITHUB_TOKEN": DUMMY_SECRET}}}}), encoding="utf-8")
    preview = importers.preview_import(proj, str(mcp_path))
    assert preview["refused_secrets"], preview
    record = preview["refused_secrets"][0]
    assert record["preview"] == "[REDACTED]"
    assert DUMMY_SECRET not in json.dumps(preview)
    result = importers.apply_import(proj, preview)
    assert result["ok"] is True
    assert result["refused_secrets"]
    for path in proj.rglob("*"):
        if path.is_file():
            assert DUMMY_SECRET.encode("utf-8") not in path.read_bytes(), path


def test_execution_grant_refusal_never_imported(proj):
    grants = {"allow_shell": True, "allow_write": True,
              "auto_route_allow_hosted": True}
    preview = importers.preview_import(proj, grants)
    assert preview["refused_grants"]
    fields = {r["field"] for r in preview["refused_grants"]}
    assert {"allow_shell", "allow_write", "auto_route_allow_hosted"} <= fields
    result = importers.apply_import(proj, grants)
    assert result["ok"] is True
    assert result["refused_grants"]
    for path in proj.rglob("*"):
        if path.is_file():
            assert b"allow_shell" not in path.read_bytes(), path
            assert b"auto_route_allow_hosted" not in path.read_bytes(), path
    # grants embedded in instruction text are refused and stripped too
    text_preview = importers.preview_import(
        proj, "project rules\nallow_shell = true\nkeep this line\n")
    assert text_preview["refused_grants"]
    kept = "\n".join(it.get("content", "") for it in text_preview["items"])
    assert "allow_shell" not in kept
    assert "keep this line" in kept


def test_apply_creates_snapshot_rollback_restores_and_is_idempotent(proj):
    (proj / ".pedacito").mkdir()
    instructions = proj / ".pedacito" / "instructions.md"
    instructions.write_text("ORIGINAL\n", encoding="utf-8")
    src = proj / "in" / "CLAUDE.md"
    src.parent.mkdir(parents=True)
    src.write_text("# imported rules\n", encoding="utf-8")
    result = importers.apply_import(proj, str(src), on_conflict="overwrite")
    assert result["ok"] is True
    rollback_id = result["rollback_id"]
    assert rollback_id
    # sanitized content is stripped of trailing whitespace on apply
    assert instructions.read_text(encoding="utf-8") == "# imported rules"
    manifest = (proj / ".pedacito" / "import-backups" / rollback_id
                / "manifest.json")
    assert manifest.is_file()
    back = importers.rollback_import(proj, rollback_id)
    assert back["ok"] is True
    assert ".pedacito/instructions.md" in back["restored"]
    # rollback restores the exact prior bytes
    assert instructions.read_text(encoding="utf-8") == "ORIGINAL\n"
    # repeated rollback of the same snapshot is a clean idempotent no-op
    again = importers.rollback_import(proj, rollback_id)
    assert again["ok"] is True
    assert again.get("already_rolled_back") is True
    assert instructions.read_text(encoding="utf-8") == "ORIGINAL\n"


def test_rollback_removes_files_created_by_the_import(proj):
    src = proj / "in" / "commands" / "deploy.md"
    src.parent.mkdir(parents=True)
    src.write_text("Deploy steps\n", encoding="utf-8")
    result = importers.apply_import(proj, str(src))
    assert result["ok"] is True and result["rollback_id"]
    created = proj / ".pedacito" / "commands" / "deploy.md"
    assert created.is_file()
    back = importers.rollback_import(proj, result["rollback_id"])
    assert back["ok"] is True
    assert any(p.endswith("deploy.md") for p in back["removed"])
    assert not created.exists()


def test_import_path_containment(proj):
    # a tampered preview cannot escape the project root
    tampered = {"ok": True, "items": [
        {"status": "new", "source": "evil", "target": "../../outside.md",
         "content": "escaped\n"}]}
    result = importers.apply_import(proj, tampered)
    assert result["refused"]
    assert not (proj.parent / "outside.md").exists()
    # rollback ids are validated (no traversal)
    bad = importers.rollback_import(proj, "../etc")
    assert bad["ok"] is False
    assert "invalid rollback id" in bad.get("error", "")
    # target_root escapes are refused at preview time
    src = proj / "in" / "CLAUDE.md"
    src.parent.mkdir(parents=True)
    src.write_text("# rules\n", encoding="utf-8")
    esc = importers.preview_import(proj, str(src), target_root="../../escape")
    assert esc["ok"] is False
    assert esc["refused"]
    assert not (proj.parent / "escape").exists()


# ============================================ 4. CLI wiring

def test_cli_recipes_promote_list_show_suggest_retire_verify(home, tmp_path,
                                                             capsys):
    root = tmp_path / "p"
    root.mkdir()
    code, out, _ = _run_cli([
        "recipes", "promote", "--problem", "encoding crash",
        "--fix", "utf-8 env", "--verification-rationale", "green twice",
        "--recipe-id", "enc-cli", "--root", str(root), "--json"], capsys)
    assert code == 0
    promoted = json.loads(out)
    assert promoted["ok"] is True and promoted["id"] == "enc-cli"
    assert promoted["version"] == 1
    code, out, _ = _run_cli(
        ["recipes", "list", "--root", str(root), "--json"], capsys)
    assert code == 0
    summary = json.loads(out)
    assert summary["ok"] is True and summary["active"] == 1
    code, out, _ = _run_cli(
        ["recipes", "show", "enc-cli", "--root", str(root), "--json"], capsys)
    assert code == 0
    assert json.loads(out)["problem"] == "encoding crash"
    code, out, _ = _run_cli([
        "recipes", "suggest", "--task", "encoding crash",
        "--root", str(root), "--json"], capsys)
    assert code == 0
    sugg = json.loads(out)
    assert sugg["ok"] is True and sugg["selected"]
    assert "PROJECT RECIPES FOR THIS TASK" in sugg["rendered"]
    code, out, _ = _run_cli([
        "recipes", "retire", "enc-cli", "--reason", "no longer reproduces",
        "--root", str(root), "--json"], capsys)
    assert code == 0
    assert json.loads(out)["status"] == "retired"
    code, out, _ = _run_cli(
        ["recipes", "verify", "enc-cli", "--root", str(root), "--json"],
        capsys)
    assert code == 0
    assert json.loads(out)["status"] == "active"
    # unknown recipe ids exit 2 with a clear message
    code, _, err = _run_cli(
        ["recipes", "show", "missing-id", "--root", str(root)], capsys)
    assert code == 2 and "unknown project recipe" in err


def test_cli_rules_list_promote_sensor_run(home, tmp_path, capsys):
    root = tmp_path / "p"
    (root / ".pedacito").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text(
        "def f():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n", encoding="utf-8")
    (root / ".pedacito" / "rules.md").write_text(
        "- Never use bare except: handlers\n", encoding="utf-8")
    code, out, _ = _run_cli(
        ["rules", "list", "--root", str(root), "--json"], capsys)
    assert code == 0
    candidates = json.loads(out)["candidates"]
    assert candidates
    code, out, _ = _run_cli([
        "rules", "promote-sensor", "Never use bare except: handlers",
        "--kind", "pytest", "--scope", "src", "--root", str(root),
        "--json"], capsys)
    assert code == 0
    promoted = json.loads(out)
    assert promoted["ok"] is True and promoted["kind"] == "pytest"
    sensor_id = promoted["id"]
    code, out, _ = _run_cli(
        ["rules", "sensors", "--root", str(root), "--json"], capsys)
    assert code == 0
    assert any(s["id"] == sensor_id for s in json.loads(out)["sensors"])
    code, out, _ = _run_cli(
        ["rules", "run", sensor_id, "--root", str(root), "--json"], capsys)
    report = json.loads(out)
    assert report["passed"] is True
    assert code == 0
    # violating code makes `rules run` exit non-zero (fail-closed)
    (root / "src" / "bad.py").write_text(
        "def g():\n    try:\n        pass\n    except:\n        pass\n",
        encoding="utf-8")
    code, out, _ = _run_cli(
        ["rules", "run", sensor_id, "--root", str(root), "--json"], capsys)
    assert code == 1
    assert json.loads(out)["passed"] is False


def test_cli_import_dry_run_apply_rollback(home, tmp_path, capsys):
    root = tmp_path / "p"
    root.mkdir()
    src = root / "in" / "CLAUDE.md"
    src.parent.mkdir(parents=True)
    src.write_text("# imported\n- rule one\n", encoding="utf-8")
    code, out, _ = _run_cli(
        ["import", str(src), str(root), "--dry-run", "--json"], capsys)
    assert code == 0
    preview = json.loads(out)
    assert preview["dry_run"] is True
    assert preview["summary"]["new"] == 1
    assert not (root / ".pedacito" / "instructions.md").exists()
    code, out, _ = _run_cli(
        ["import", str(src), str(root), "--apply", "--json"], capsys)
    assert code == 0
    payload = json.loads(out)
    assert payload["ok"] is True and payload["rollback_id"]
    assert ".pedacito/instructions.md" in payload["applied"]
    assert (root / ".pedacito" / "instructions.md").is_file()
    code, out, _ = _run_cli(
        ["import", "--rollback", "--root", str(root), "--json"], capsys)
    assert code == 0
    back = json.loads(out)
    assert back["ok"] is True
    assert ".pedacito/instructions.md" in back["removed"]
    assert not (root / ".pedacito" / "instructions.md").exists()


def test_cli_legacy_import_claude_preserved(home, tmp_path, capsys):
    root = tmp_path / "legacy-proj"
    root.mkdir()
    (root / "CLAUDE.md").write_text("# Claude\n", encoding="utf-8")
    code, out, _ = _run_cli(
        ["import", "claude", str(root), "--apply", "--json"], capsys)
    assert code == 0
    payload = json.loads(out)
    assert payload["dry_run"] is False
    assert ".pedacito/instructions.md" in payload["result"]["created"]
    assert (root / ".pedacito" / "instructions.md").is_file()


# ============================================ 5. GUI route wiring

def test_gui_recipe_routes(monkeypatch, home, tmp_path):
    from pedacito.gui import core
    server = _open_gui(monkeypatch, tmp_path)
    code, body = server.GET_ROUTES["/api/recipes"]({})
    assert code == 200 and body["ok"] is True and body["recipes"] == []
    code, body = server.POST_ROUTES["/api/recipes"]({}, {
        "action": "promote", "problem": "gui encoding crash",
        "fix": "utf-8 env", "verification_rationale": "green",
        "recipe_id": "gui-enc"})
    assert code == 200 and body["ok"], body
    assert body["recipe"]["id"] == "gui-enc"
    code, body = server.GET_ROUTES["/api/recipes"]({"task": ["gui encoding crash"]})
    assert code == 200
    assert any(r["id"] == "gui-enc" for r in body["recipes"])
    assert body.get("suggestions")
    code, body = server.POST_ROUTES["/api/recipes"]({}, {
        "action": "retire", "recipe_id": "gui-enc", "reason": "gui test"})
    assert code == 200 and body["ok"]
    assert body["recipe"]["status"] == "retired"
    code, body = server.POST_ROUTES["/api/recipes"]({}, {
        "action": "retire", "recipe_id": "gui-enc"})
    assert code == 400  # a reason is required
    # without an open project the routes answer 400, never crash
    monkeypatch.setattr(core.STATE, "root", "")
    code, body = server.GET_ROUTES["/api/recipes"]({})
    assert code == 400 and body["ok"] is False


def test_gui_sensor_routes(monkeypatch, home, tmp_path):
    server = _open_gui(monkeypatch, tmp_path)
    (tmp_path / ".pedacito").mkdir()
    (tmp_path / ".pedacito" / "rules.md").write_text(
        "- Never use bare except: handlers\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        "def f():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n", encoding="utf-8")
    code, body = server.GET_ROUTES["/api/rules/sensor-candidates"]({})
    assert code == 200 and body["ok"]
    assert body["candidates"]
    code, body = server.POST_ROUTES["/api/rules/promote-sensor"](
        {}, {"rule": "Never use bare except: handlers", "kind": "pytest",
             "scope": "src"})
    assert code == 200 and body["ok"], body
    sensor_id = body["sensor"]["id"]
    code, body = server.GET_ROUTES["/api/sensors"]({})
    assert code == 200
    assert any(s["id"] == sensor_id for s in body["sensors"])
    code, body = server.POST_ROUTES["/api/sensors/run"]({}, {"id": sensor_id})
    assert code == 200 and body["ok"]
    assert body["report"]["passed"] is True
    # bad kind is refused
    code, body = server.POST_ROUTES["/api/rules/promote-sensor"](
        {}, {"rule": "x", "kind": "bogus"})
    assert code == 400


def test_gui_import_routes(monkeypatch, home, tmp_path):
    server = _open_gui(monkeypatch, tmp_path)
    src = tmp_path / "in" / "CLAUDE.md"
    src.parent.mkdir(parents=True)
    src.write_text("# gui import\n- one\n", encoding="utf-8")
    code, body = server.GET_ROUTES["/api/import/preview"]({"path": [str(src)]})
    assert code == 200 and body["ok"] is True and body["dry_run"] is True
    assert body["summary"]["new"] == 1
    assert not (tmp_path / ".pedacito" / "instructions.md").exists()
    code, body = server.POST_ROUTES["/api/import/preview"](
        {}, {"text": "# raw text rules\n", "kind": "auto"})
    assert code == 200 and body["ok"]
    code, body = server.POST_ROUTES["/api/import/apply"](
        {}, {"path": str(src), "on_conflict": "skip"})
    assert code == 200 and body["ok"]
    assert body["rollback_id"]
    assert ".pedacito/instructions.md" in body["applied"]
    assert (tmp_path / ".pedacito" / "instructions.md").is_file()
    code, body = server.GET_ROUTES["/api/import/rollbacks"]({})
    assert code == 200
    code, body = server.POST_ROUTES["/api/import/rollback"]({}, {})
    assert code == 200 and body["ok"]
    assert ".pedacito/instructions.md" in body["removed"]
    assert not (tmp_path / ".pedacito" / "instructions.md").exists()
    code, body = server.POST_ROUTES["/api/import/apply"](
        {}, {"path": str(src), "on_conflict": "bogus"})
    assert code == 400


# ============================================ 6. TUI slash-command wiring

def test_tui_recipes_and_sensor_commands(tmp_path, home):
    session = _tui(tmp_path)
    session.handle_line("/recipes list")
    assert "No project recipes yet" in _tui_text(session)
    session.handle_line(
        '/recipes promote problem="tui encoding crash" fix="utf-8 env" '
        'verification="green twice" recipe_id=tui-enc')
    text = _tui_text(session)
    assert "tui-enc" in text
    session.handle_line("/recipes list")
    assert "tui-enc" in _tui_text(session)
    session.handle_line("/recipes show tui-enc")
    assert "problem" in _tui_text(session)
    session.handle_line(
        "/rules promote-sensor Never use bare except: handlers --kind pytest")
    assert "Rule promoted to a deterministic sensor" in _tui_text(session)
    assert (tmp_path / ".pedacito" / "sensors" / "registry.json").is_file()
    session.handle_line("/rules promote-sensor")
    assert "Usage: /rules promote-sensor" in _tui_text(session)


def test_tui_import_dry_run_apply_and_rollback(tmp_path, home):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "CLAUDE.md").write_text("# tui import\n",
                                               encoding="utf-8")
    session = _tui(tmp_path, stdin="y\ny\n")
    session.handle_line("/import --dry-run in/CLAUDE.md")
    text = _tui_text(session)
    assert "Import preview" in text
    assert "nothing was written" in text
    assert not (tmp_path / ".pedacito" / "instructions.md").exists()
    session.handle_line("/import --apply in/CLAUDE.md")
    text = _tui_text(session)
    assert "Import applied." in text
    assert (tmp_path / ".pedacito" / "instructions.md").is_file()
    session.handle_line("/import --rollback")
    assert "Import rolled back." in _tui_text(session)
    assert not (tmp_path / ".pedacito" / "instructions.md").exists()
    session.handle_line("/import")
    assert "Usage: /import" in _tui_text(session)


# ============================================ 7. seven-locale parity

def _catalog(code: str) -> dict:
    data = json.loads((LOCALES_DIR / f"{code}.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict), code
    return data


def test_seven_locale_key_parity_and_non_empty_values():
    catalogs = {code: _catalog(code) for code in SUPPORTED_LANGS}
    base = set(catalogs["en"])
    for code in SUPPORTED_LANGS[1:]:
        assert set(catalogs[code]) == base, f"{code} key-set drift vs en"
    for code, data in catalogs.items():
        for key, value in data.items():
            assert isinstance(value, str) and value.strip(), (code, key)


def test_wp9904_keys_present_and_placeholders_preserved():
    catalogs = {code: _catalog(code) for code in SUPPORTED_LANGS}
    prefixes = ("gui.recipes.", "gui.sensors.", "gui.import.")
    exact = {"gui.palette.recipes", "gui.palette.sensors", "gui.palette.import",
             "gui.copy.done", "gui.alerts.job_cancelled",
             "gui.alerts.job_partial", "gui.alerts.job_blocked"}
    expected = {k for k in catalogs["en"]
                if k.startswith(prefixes) or k in exact}
    assert len(expected) >= 124
    for code in SUPPORTED_LANGS:
        missing = expected - set(catalogs[code])
        assert not missing, (code, sorted(missing)[:10])
        for key in expected:
            assert catalogs[code][key].strip(), (code, key)
    parameterised = ("gui.recipes.retire_toast", "gui.recipes.verify_toast",
                     "gui.recipes.truncated", "gui.sensors.fail_toast",
                     "gui.sensors.brevity", "gui.import.applied_n",
                     "gui.import.refused_n", "gui.import.skipped_n",
                     "gui.import.more_refused", "gui.import.rollback_done",
                     "gui.import.rollback_toast")
    for key in parameterised:
        for code in SUPPORTED_LANGS:
            assert "{" in catalogs[code][key], (code, key, catalogs[code][key])


def test_every_literal_pdc_t_key_in_dialogs_and_palette_exists():
    en = _catalog("en")
    used = set()
    for name in ("dialogs.js", "palette.js"):
        src = (VIEWS_DIR / name).read_text(encoding="utf-8")
        used.update(re.findall(r"PDC\.t\(\s*'([A-Za-z0-9_.]+)'", src))
    # dynamic concatenations like PDC.t('gui.tools.' + mode) are not literal
    # keys; the bare 'gui.tools.' prefix token is dropped, real gui.tools.X
    # literals still must exist.
    used.discard("gui.tools.")
    missing = sorted(k for k in used if k not in en)
    assert not missing, missing
