"""WP-8002: Chat-driven Creator Mode (pdc create-skill / /create-skill)."""

from __future__ import annotations

import json
import os

import pytest

from pedacito import creator, packages, personas, pkg_manifest, security, skills
from pedacito.cli.dispatch import _main
from pedacito.cli.parser import _normalize_package_alias, build_parser
from pedacito.config import Config
from pedacito.memory import _frontmatter


def _isolate_user_store(monkeypatch, tmp_path):
    """Keep user-scope writes away from the real %APPDATA%/home store."""
    original = packages._packages_root

    def fake(scope, root=None):
        if scope == "user":
            return tmp_path / "user-store"
        return original(scope, root)

    monkeypatch.setattr(packages, "_packages_root", fake)
    monkeypatch.setattr(pkg_manifest, "_trust_store",
                        lambda: tmp_path / "trusted_packages.json")
    return tmp_path / "user-store"


def _package(path, name="sample"):
    path.mkdir(parents=True, exist_ok=True)
    (path / pkg_manifest.MANIFEST_FILENAME).write_text(
        f'schema_version = 1\nname = "{name}"\nversion = "1.0.0"\n'
        'kind = "skill"\ncapabilities = ["prompts"]\n',
        encoding="utf-8")
    skill = path / "skills" / "review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: review the change\n"
        "triggers: [review, inspect]\n---\nReview it.\n",
        encoding="utf-8")
    return path


def test_creator_persona_is_bundled_and_narrowed():
    assert "creator" in personas.BUNDLED_PERSONAS
    item = creator.creator_persona()
    assert item.source == "bundled"
    assert item.read_only is True
    assert item.permission_mode == "plan"
    assert "write" not in item.allowed_tools
    assert {"read", "grep", "find", "outline"} <= set(item.allowed_tools)
    assert {"write", "append", "move", "delete", "run", "mcp", "fetch",
            "browser", "screenshot", "shell"} <= set(item.denied_tools)

    cfg = Config()
    cfg.permission_mode = "workspace-write"
    cfg.allow_write = True
    cfg.allow_shell = True
    narrowed = personas.apply_persona_to_config(cfg, item)
    assert narrowed.permission_mode == "plan"
    assert narrowed.allow_write is False
    assert narrowed.allow_shell is False
    assert narrowed.policy is not None
    assert narrowed.policy.mode == "plan"


def test_scaffold_skill_runs_audit_eval_and_reloads(tmp_path, monkeypatch):
    _isolate_user_store(monkeypatch, tmp_path)
    reload_calls = []

    def fake_reload(**kwargs):
        reload_calls.append(kwargs)
        return []

    monkeypatch.setattr(packages, "reload_packages", fake_reload)
    artifact = creator.scaffold_artifact(
        tmp_path,
        kind="skill",
        name="demo",
        description="Run focused pytest checks.",
        body="1. Read the failure.\n2. Run pytest.",
        triggers=("pytest", "test"),
        scope="project",
    )
    package_dir = (tmp_path / ".pedacito" / "packages" / "demo").resolve()
    assert artifact.target_path == package_dir
    assert artifact.package_dir == package_dir
    assert (package_dir / pkg_manifest.MANIFEST_FILENAME).is_file()
    skill_path = package_dir / "skills" / "demo" / "SKILL.md"
    assert skill_path.is_file()
    skill_text = skill_path.read_text(encoding="utf-8")
    assert "triggers: pytest, test" in skill_text
    meta, _body = _frontmatter(skill_text)
    assert skills._parse_triggers(meta.get("triggers", "")) == [
        "pytest", "test"]
    assert artifact.audit_report["name"] == "demo"
    assert artifact.audit_report["trusted"] is False
    assert artifact.eval_report["verdict"] == "pass"
    assert artifact.reloaded is True
    assert artifact.requires_trust is False
    assert reload_calls and reload_calls[0]["scope"] == "project"

    installed = packages.list_packages(root=tmp_path, scope="project")
    assert any(item.name == "demo" for item in installed)


def test_scaffold_hook_marks_requires_trust_and_never_auto_trusts(
        tmp_path, monkeypatch):
    _isolate_user_store(monkeypatch, tmp_path)
    reload_calls = []
    monkeypatch.setattr(
        packages, "reload_packages",
        lambda **kwargs: reload_calls.append(kwargs) or [])
    artifact = creator.scaffold_artifact(
        tmp_path,
        kind="hook",
        name="guarded",
        description="Example guarded hook.",
        body="Never run this automatically.",
        scope="project",
    )
    assert artifact.requires_trust is True
    assert artifact.reloaded is False
    assert reload_calls == []
    assert artifact.audit_report["risk_level"] == "high"
    assert any("pdc trust --package guarded" in warning
               for warning in artifact.warnings)
    assert pkg_manifest.is_manifest_trusted(artifact.package_dir) is False
    assert (artifact.package_dir / "hooks.toml.example").is_file()


def test_medium_risk_audit_finding_requires_trust(tmp_path, monkeypatch):
    _isolate_user_store(monkeypatch, tmp_path)
    reload_calls = []
    monkeypatch.setattr(
        packages, "reload_packages",
        lambda **kwargs: reload_calls.append(kwargs) or [])

    def fake_audit(*_args, **_kwargs):
        return {
            "name": "flagged",
            "version": "0.1.0",
            "capabilities": ["prompts"],
            "risk_level": "medium",
            "warnings": [
                "manifest and assets are not trusted",
                "Run 'pdc trust --package flagged' to trust it.",
                "entry point references a shell command",
            ],
            "trusted": False,
        }

    monkeypatch.setattr(packages, "audit_package", fake_audit)
    artifact = creator.scaffold_artifact(
        tmp_path, kind="skill", name="flagged", description="Flagged skill.",
        body="Body.")
    assert artifact.requires_trust is True
    assert artifact.reloaded is False
    assert reload_calls == []


def test_creator_rejects_path_traversal_and_windows_reserved_names(
        tmp_path, monkeypatch):
    bad_names = (
        "../escape", "..\\escape", "a/b", "a\\b", "..", "",
        "CON", "con", "con.txt", "PRN", "AUX", "NUL",
        "COM1", "COM9", "LPT1", "LPT9", "trail.", "trail ", ".hidden",
    )
    for bad in bad_names:
        with pytest.raises((creator.CreatorError, security.SecurityError,
                            ValueError)):
            creator.scaffold_artifact(
                tmp_path, kind="skill", name=bad, description="x", body="x")
    secret_name = "ghp_" + "a" * 36
    with pytest.raises(creator.CreatorError):
        creator.scaffold_artifact(
            tmp_path, kind="skill", name=secret_name,
            description="x", body="x", dry_run=True)
    assert not (tmp_path / ".pedacito").exists()

    user_store = _isolate_user_store(monkeypatch, tmp_path)
    artifact = creator.scaffold_artifact(
        tmp_path, kind="command", name="user-demo", description="user command",
        body="Do the thing.", scope="user", auto_reload=False)
    assert artifact.target_path.is_relative_to(user_store.resolve())
    assert (user_store / "user-demo" / "commands" / "user-demo.md").is_file()


def test_creator_rejects_intra_root_package_symlink(tmp_path):
    redirect = tmp_path / "redirect"
    redirect.mkdir()
    link = tmp_path / ".pedacito"
    try:
        os.symlink(redirect, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    with pytest.raises((creator.CreatorError, security.SecurityError)):
        creator.scaffold_artifact(
            tmp_path, kind="skill", name="demo", description="x", body="x")
    assert list(redirect.rglob("*")) == []


def test_cli_create_skill_dry_run_and_json(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert _main([
        "create-skill", "demo", "--kind", "skill",
        "--prompt", "A focused demo skill.", "--dry-run", "--json",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "skill"
    assert payload["name"] == "demo"
    assert payload["reloaded"] is False
    assert payload["audit_report"]["simulated"] is True
    assert "pedacito-package.toml" in payload["files_written"]
    assert sorted(tmp_path.rglob("*")) == []

    assert _main(["create-skill", "demo", "--dry-run"]) == 0
    assert "Would create skill demo" in capsys.readouterr().out
    assert sorted(tmp_path.rglob("*")) == []

    assert _main(["create-skill", "CON", "--json"]) == 2


def test_cli_package_eval_alias_works(tmp_path, capsys):
    package = _package(tmp_path / "sample")
    parser = build_parser()
    direct = parser.parse_args(
        ["package", "eval", str(package), "--offline", "--json"])
    # argparse reports the alias token it received; the preprocessor below
    # canonicalizes it to "pkg" before dispatch.
    assert direct.cmd in ("pkg", "package")
    assert direct.action == "eval"
    normalized = parser.parse_args(_normalize_package_alias(
        ["package", "eval", str(package), "--offline", "--json"]))
    assert normalized.cmd == "pkg"
    assert normalized.action == "eval"

    assert _main([
        "package", "eval", str(package), "--offline", "--json",
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["package_name"] == "sample"
