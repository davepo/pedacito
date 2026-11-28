from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pedacito import packages, pkg_manifest, security


def _package(path: Path, *, name: str = "sample") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / pkg_manifest.MANIFEST_FILENAME).write_text(
        f'''schema_version = 1
name = "{name}"
version = "1.0.0"
kind = "command"
capabilities = ["prompts"]

[assets]
commands = ["commands"]
''',
        encoding="utf-8",
    )
    commands = path / "commands"
    commands.mkdir()
    (commands / "greet.md").write_text(
        "Hello $1\\n$ARGUMENTS\\n", encoding="utf-8")
    return path


def test_local_install_lockfile_checksum_and_clean_uninstall(tmp_path):
    source = _package(tmp_path / "source")
    store = tmp_path / "store"
    installed = packages.install_package(source, root=store)
    assert installed.path == store / "sample"
    assert len(installed.sha256) == 64
    assert not installed.trusted

    lock = json.loads((store / packages.LOCK_FILENAME).read_text(
        encoding="utf-8"))
    assert lock["schema_version"] == 1
    assert lock["packages"]["sample"]["sha256"] == installed.sha256
    assert packages.list_packages(root=store)[0].name == "sample"

    assert packages.uninstall_package("sample", root=store)
    assert not installed.path.exists()
    assert packages.list_packages(root=store) == []


def test_dry_run_does_not_write_package_store(tmp_path):
    source = _package(tmp_path / "source")
    store = tmp_path / "not-created"
    result = packages.install_package(source, root=store, dry_run=True)
    assert result.name == "sample"
    assert not store.exists()


def test_project_scope_uses_contained_pedacito_store(tmp_path):
    source = _package(tmp_path / "source")
    project = tmp_path / "project"
    project.mkdir()
    installed = packages.install_package(
        source, scope="project", root=project)
    assert installed.path == project / ".pedacito" / "packages" / "sample"


@pytest.mark.skipif(os.name == "nt",
                    reason="symlink permissions are platform-dependent")
def test_project_scope_rejects_pedacito_symlink_escape(tmp_path):
    source = _package(tmp_path / "source")
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / ".pedacito").symlink_to(outside, target_is_directory=True)
    with pytest.raises(security.SecurityError):
        packages.install_package(source, scope="project", root=project)


def test_manifest_trust_pins_asset_content(tmp_path, monkeypatch):
    source = _package(tmp_path / "source")
    store = tmp_path / "store"
    monkeypatch.setattr(
        "pedacito.config.USER_STATE_DIR", tmp_path / "state")
    installed = packages.install_package(source, root=store, trust=True)
    assert installed.trusted
    command = installed.path / "commands" / "greet.md"
    command.write_text("changed", encoding="utf-8")
    assert not pkg_manifest.is_manifest_trusted(installed.path)
    assert packages.audit_package(installed.path).trusted is False


def test_expand_command_arguments_and_safe_at_file(tmp_path):
    (tmp_path / "brief.md").write_text("Project detail", encoding="utf-8")
    result = packages.expand_command(
        "First: $1\\nAll: $ARGUMENTS", ["alpha", "@brief.md"], tmp_path)
    assert "First: alpha" in result
    assert "Project detail" in result
    assert "All: alpha Project detail" in result
    with pytest.raises(Exception):
        packages.expand_command("x", ["@../outside"], tmp_path)


def test_package_hook_assets_require_trust_and_explicit_flag(tmp_path, monkeypatch):
    source = tmp_path / "hooks"
    source.mkdir()
    (source / pkg_manifest.MANIFEST_FILENAME).write_text(
        '''schema_version = 1
name = "safe-hook"
version = "1"
kind = "hook"
capabilities = ["hooks"]

[assets]
hooks = ["hooks.json"]
''', encoding="utf-8")
    (source / "hooks.json").write_text(
        json.dumps({"pre_task": ["echo inert"]}), encoding="utf-8")
    store = tmp_path / "store"
    monkeypatch.setattr(
        "pedacito.config.USER_STATE_DIR", tmp_path / "state")
    installed = packages.install_package(source, root=store, trust=True)
    cfg = type("Cfg", (), {
        "packages_enabled": True,
        "allow_package_hooks": False,
        "allow_package_codemods": False,
    })()
    assert packages.package_asset_paths(
        "hooks", root=store, cfg=cfg) == []
    cfg.allow_package_hooks = True
    assert packages.package_asset_paths("hooks", root=store, cfg=cfg) == [
        installed.path / "hooks.json"]
