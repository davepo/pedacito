"""WP-4204B: bundled starter packs and path-scoped nested instructions.

Starter packs are ordinary ``schema_version = 1`` packages shipped inside
``pedacito/starter_packs`` and installable by name with no network. Nested
instructions (``AGENTS.md`` / ``CLAUDE.md`` / ``GEMINI.md``) are resolved
root-to-leaf for the files a task names; the root file stays in the cached
system prompt, so a run with no nested file grows no prompt token.
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

from pedacito import config as config_mod
from pedacito import index as index_mod
from pedacito import instructions, packages, pkg_manifest
from pedacito.agent import Agent

ROOT = Path(__file__).resolve().parents[1]
STARTER_NAMES = (
    "pedacito-git",
    "pedacito-python",
    "pedacito-security-audit",
    "pedacito-small-model-pack",
    "pedacito-web",
)


def _project(tmp_path: Path, files: dict[str, str]):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    cfg = config_mod.Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    return root, idx, cfg


class _DoneClient:
    def chat_json(self, messages, schema, max_tokens, **kw):
        return {"action": "done"}

    def chat(self, messages, max_tokens, **kw):
        return "done"


# ----------------------------------------------------------- starter packs
def test_all_four_starter_packs_are_discovered_and_valid():
    packs = packages.list_starter_packs()
    assert [str(pack) for pack in packs] == sorted(STARTER_NAMES)
    assert set(STARTER_NAMES) <= set(packs)
    for pack in packs:
        manifest = pkg_manifest.load_manifest(pack)
        assert manifest.schema_version == 1
        assert manifest.kind == "bundle"
        assert manifest.assets
        assert manifest.assets.get("skills") == ("skills",)
        assert manifest.assets.get("commands") == ("commands",)
        assert Path(pack).is_dir()


def test_starter_pack_skills_are_concise_and_commands_are_prompts():
    for pack in packages.list_starter_packs():
        for skill in sorted((pack.path / "skills").rglob("SKILL.md")):
            text = skill.read_text(encoding="utf-8")
            assert text.startswith("---\n")
            body = text.split("---", 2)[2].strip()
            assert body, skill
            assert len(body) <= 550, (skill, len(body))
        commands = sorted((pack.path / "commands").glob("*.md"))
        assert commands, pack
        for command in commands:
            template = command.read_text(encoding="utf-8")
            assert "$ARGUMENTS" in template, command


def test_install_bundled_starter_pack_by_name_offline(tmp_path):
    store = tmp_path / "store"
    installed = packages.install_package("pedacito-python", root=store)
    assert installed.name == "pedacito-python"
    assert installed.source == "bundled:pedacito-python"
    assert installed.path == store / "pedacito-python"
    assert (installed.path / "skills").is_dir()
    assert packages.audit_package("pedacito-python").name == "pedacito-python"
    assert packages.list_packages(root=store)[0].name == "pedacito-python"
    assert packages.uninstall_package("pedacito-python", root=store)


def test_starter_pack_discovery_rejects_unknown_names():
    assert packages.starter_pack_path("nope-not-a-pack") is None
    assert packages.starter_pack_path("../pedacito-python") is None
    assert packages.starter_pack_path("pedacito-python/..") is None


def test_pyproject_ships_starter_packs_in_package_data():
    with (ROOT / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)
    package_data = data["tool"]["setuptools"]["package-data"]["pedacito"]
    assert "starter_packs/**/*" in package_data
    assert "locales/*.json" in package_data


# ------------------------------------------------------ nested instructions
def test_gemini_is_a_candidate_after_claude():
    names = list(instructions.CANDIDATE_FILES)
    assert "GEMINI.md" in names
    assert names.index("GEMINI.md") == names.index("CLAUDE.md") + 1


def test_find_for_path_returns_ancestors_root_to_leaf(tmp_path):
    root, _idx, _cfg = _project(tmp_path, {
        "AGENTS.md": "ROOT RULE",
        "src/CLAUDE.md": "SRC RULE",
        "src/pkg/GEMINI.md": "PKG RULE",
        "src/pkg/app.py": "x = 1\n",
    })
    found = instructions.find_for_path(root, "src/pkg/app.py")
    assert [rel for rel, _text in found] == [
        "AGENTS.md", "src/CLAUDE.md", "src/pkg/GEMINI.md"]
    assert [text.strip() for _rel, text in found] == [
        "ROOT RULE", "SRC RULE", "PKG RULE"]


def test_find_for_path_rejects_traversal_and_degenerate_targets(tmp_path):
    root, _idx, _cfg = _project(tmp_path, {"AGENTS.md": "ROOT RULE"})
    assert instructions.find_for_path(root, "../outside.py") == ()
    assert instructions.find_for_path(root, "/etc/passwd") == ()
    assert instructions.find_for_path(root, "") == ()
    assert instructions.find_for_path(root, "C:/Windows/app.py") == ()


@pytest.mark.skipif(os.name == "nt",
                    reason="symlink permissions are platform-dependent")
def test_find_for_path_skips_escaping_symlink_directory(tmp_path):
    root, _idx, _cfg = _project(tmp_path, {
        "AGENTS.md": "ROOT RULE",
        "src/app.py": "x = 1\n",
    })
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "AGENTS.md").write_text("OUTSIDE RULE", encoding="utf-8")
    (root / "src" / "linked").symlink_to(outside, target_is_directory=True)
    found = instructions.find_for_path(root, "src/linked/app.py")
    assert [rel for rel, _text in found] == ["AGENTS.md"]


def test_render_for_paths_dedupes_caps_and_honours_the_opt_out(tmp_path):
    root, _idx, cfg = _project(tmp_path, {
        "AGENTS.md": "ROOT RULE",
        "src/AGENTS.md": "SRC " + "x" * 300,
        "tests/AGENTS.md": "TESTS RULE",
    })
    rendered = instructions.render_for_paths(
        root, ["src/a.py", "src/b.py", "tests/t.py"], cfg)
    assert rendered.count("NESTED PROJECT INSTRUCTIONS") == 3
    assert rendered.count("from src/AGENTS.md") == 1
    assert "ROOT RULE" in rendered and "TESTS RULE" in rendered

    cfg.max_instruction_chars = 90
    capped = instructions.render_for_paths(root, ["src/a.py"], cfg)
    assert len(capped) <= 90
    assert "truncated" in capped

    cfg.use_project_instructions = False
    assert instructions.render_for_paths(root, ["src/a.py"], cfg) == ""


def test_render_for_paths_excludes_the_root_file_already_in_the_prompt(
        tmp_path):
    root, _idx, cfg = _project(tmp_path, {
        "AGENTS.md": "ROOT RULE",
        "src/AGENTS.md": "SRC RULE",
    })
    assert instructions.render_for_paths(
        root, ["src/app.py"], cfg, exclude=("AGENTS.md",)) == (
            "NESTED PROJECT INSTRUCTIONS (from src/AGENTS.md):\nSRC RULE")


def test_a_root_only_instruction_file_adds_no_prompt_tokens(tmp_path):
    root, idx, cfg = _project(tmp_path, {
        "AGENTS.md": "ROOT RULE",
        "src/pkg/app.py": "x = 1\n",
    })
    agent = Agent(idx, _DoneClient(), cfg)
    task = "Fix src/pkg/app.py"
    agent.gather(task, verbose=False)
    user0 = agent._messages[1]["content"]
    assert "ROOT RULE" in agent._messages[0]["content"]   # existing system block
    assert "NESTED PROJECT INSTRUCTIONS" not in user0
    assert "### Path-Scoped Instructions" not in user0
    assert agent._path_scoped_notes(task) == ""


def test_nested_instruction_is_injected_at_the_task_boundary(tmp_path):
    root, idx, cfg = _project(tmp_path, {
        "AGENTS.md": "ROOT RULE",
        "src/pkg/AGENTS.md": "NESTED PKG RULE",
        "src/pkg/app.py": "x = 1\n",
    })
    agent = Agent(idx, _DoneClient(), cfg)
    task = "Fix src/pkg/app.py"
    agent.gather(task, verbose=False)
    user0 = agent._messages[1]["content"]
    assert "### Path-Scoped Instructions" in user0
    assert "NESTED PKG RULE" in user0
    assert "src/pkg/AGENTS.md" in user0
    # The root file is not duplicated: it already rides the system prompt.
    assert "NESTED PROJECT INSTRUCTIONS (from AGENTS.md)" not in user0
    assert "ROOT RULE" in agent._messages[0]["content"]
