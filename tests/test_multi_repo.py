"""WP-6002: multi-repo / monorepo workspace roots, cross-repo import & symbol
resolution, per-package policy narrowing, and the `pdc workspace` CLI.

Covers:
* monorepo auto-discovery from pyproject.toml / package.json / Cargo.toml /
  go.work;
* trusted vs untrusted `.pedacito/workspace.toml` external roots;
* symlink/junction & traversal containment refusal;
* per-package policy narrowing (a package can never widen);
* cross-repo import and symbol resolution over repo-qualified `alias::rel` keys;
* clean handle release on `close()` (Windows WAL handle cleanup);
* the `pdc workspace init|list|status|index` CLI wiring.
"""

from __future__ import annotations

import json
import shutil
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.imports import (  # noqa: E402
    FileSet,
    qualify_key,
    resolve,
    split_repo_key,
)
from pedacito.multi_repo import (  # noqa: E402
    CrossRepoEdge,
    MultiRepoError,
    MultiRepoWorkspace,
    WorkspaceRoot,
)
from pedacito.policy import PolicyEngine  # noqa: E402


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text), encoding="utf-8")


def _cfg(**kw) -> Config:
    cfg = Config()
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _make_dir_link(target: Path, link: Path) -> bool:
    """Create a directory symlink, or a Windows junction as a fallback."""
    import os
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    import subprocess
    try:
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


# --------------------------------------------------------------- repo keys
def test_split_and_qualify_repo_keys():
    assert split_repo_key("core::src/a.py") == ("core", "src/a.py")
    assert split_repo_key("src/a.py") == ("", "src/a.py")
    assert split_repo_key("") == ("", "")
    assert qualify_key("core", "src/a.py") == "core::src/a.py"
    assert qualify_key("", "src/a.py") == "src/a.py"


def test_fileset_is_repo_key_aware():
    fs = FileSet(["core::src/a.ts", "app::app/b.ts"])
    assert "core::src/a.ts" in fs.files
    assert fs.bare["src/a.ts"] == ["core::src/a.ts"]
    # a bare relative resolution still lands on the qualified key
    assert resolve("core::src/a.ts", "./a", fs) == ["core::src/a.ts"]


def test_graph_supports_repo_qualified_keys():
    from pedacito.graph import Graph

    idx = index_mod.Index(Path("."), [])
    # hand-craft chunks whose `file` carries an `alias::rel` key
    idx.chunks = [
        _chunk("core::core/util.py", "helper"),
        _chunk("app::app/main.py", "main", calls=["helper"]),
    ]
    idx.replace_file("core::core/util.py", [idx.chunks[0]])
    idx.replace_file("app::app/main.py", [idx.chunks[1]])
    idx.file_imports["app::app/main.py"] = ["core.util"]
    g = Graph(idx)
    # a dotted import resolves to the repo-qualified target without crashing
    assert "core::core/util.py" in g.imports["app::app/main.py"]
    assert g.importers_of("core::core/util.py") == ["app::app/main.py"]
    # pagerank must tolerate repo-qualified keys
    pr = g.pagerank()
    assert pr


def _chunk(file: str, qualname: str, calls=()):
    from pedacito.chunker import Chunk
    return Chunk(file=file, qualname=qualname, kind="function", start=1, end=1,
                 calls=list(calls))


# --------------------------------------------------------------- discovery
def test_monorepo_discovery_python(tmp_path):
    root = tmp_path / "mono"
    _write(root, {
        "pyproject.toml": '[project]\nname="mono"\n'
                          '[tool.uv.workspace]\nmembers=["packages/*"]\n',
        "packages/core/pyproject.toml": '[project]\nname="core"\n',
        "packages/core/core/__init__.py": "",
        "packages/util/pyproject.toml": '[project]\nname="util"\n',
        "packages/util/util/__init__.py": "",
    })
    ws = MultiRepoWorkspace.discover(root, Config())
    aliases = set(ws.roots)
    assert "core" in aliases and "util" in aliases
    assert ws.roots["core"].language == "python"
    assert ws.roots["core"].package_name == "core"


def test_monorepo_discovery_js(tmp_path):
    root = tmp_path / "mono"
    _write(root, {
        "package.json": '{"name":"mono","workspaces":["packages/*"]}',
        "packages/a/package.json": '{"name":"@acme/a"}',
        "packages/a/src/index.ts": "export const a = 1;\n",
        "packages/b/package.json": '{"name":"@acme/b"}',
        "packages/b/src/index.ts": "export const b = 1;\n",
    })
    ws = MultiRepoWorkspace.discover(root, Config())
    aliases = set(ws.roots)
    assert "a" in aliases and "b" in aliases
    assert ws.roots["a"].package_name == "@acme/a"


def test_monorepo_discovery_rust(tmp_path):
    root = tmp_path / "mono"
    _write(root, {
        "Cargo.toml": '[workspace]\nmembers=["crates/a","crates/b"]\n',
        "crates/a/Cargo.toml": '[package]\nname="a"\n',
        "crates/a/src/lib.rs": "",
        "crates/b/Cargo.toml": '[package]\nname="b"\n',
        "crates/b/src/lib.rs": "",
    })
    ws = MultiRepoWorkspace.discover(root, Config())
    aliases = set(ws.roots)
    assert "a" in aliases and "b" in aliases
    assert ws.roots["a"].language == "rust"


def test_monorepo_discovery_go(tmp_path):
    root = tmp_path / "mono"
    _write(root, {
        "go.work": "go 1.21\n\nuse (\n\t./svc/a\n\t./svc/b\n)\n",
        "svc/a/go.mod": "module example.com/a\n\ngo 1.21\n",
        "svc/a/a.go": "package a\n",
        "svc/b/go.mod": "module example.com/b\n\ngo 1.21\n",
        "svc/b/b.go": "package b\n",
    })
    ws = MultiRepoWorkspace.discover(root, Config())
    aliases = set(ws.roots)
    assert "a" in aliases and "b" in aliases
    assert ws.roots["a"].language == "go"


def test_primary_root_always_present(tmp_path):
    root = tmp_path / "solo"
    _write(root, {"pyproject.toml": '[project]\nname="solo"\n'})
    ws = MultiRepoWorkspace.discover(root, Config())
    assert len(ws.roots) == 1
    (alias,) = ws.roots
    assert ws.roots[alias].path == root.resolve()


# -------------------------------------------------- external roots & trust
def test_external_roots_require_trust(tmp_path, monkeypatch):
    primary = tmp_path / "primary"
    other = tmp_path / "other"
    _write(primary, {"pyproject.toml": '[project]\nname="primary"\n'})
    _write(other, {"pyproject.toml": '[project]\nname="other"\n',
                   "other/__init__.py": ""})
    _write(primary, {
        ".pedacito/workspace.toml":
            '[[roots]]\nalias="other"\npath="../other"\npackage_name="other"\n',
    })

    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: False)
    ws = MultiRepoWorkspace.discover(primary, Config())
    assert "other" not in ws.roots

    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    ws = MultiRepoWorkspace.discover(primary, Config())
    assert "other" in ws.roots
    assert ws.roots["other"].path == other.resolve()
    assert ws.roots["other"].package_name == "other"


def test_untrusted_workspace_manifest_warns_with_trust_hint(
        tmp_path, monkeypatch, capsys):
    primary = tmp_path / "primary"
    _write(primary, {
        ".pedacito/workspace.toml":
            '[[roots]]\nalias="other"\npath="../other"\n',
    })
    monkeypatch.setattr("pedacito.config.is_trusted", lambda _path: False)

    ws = MultiRepoWorkspace.discover(primary, Config())

    assert "other" not in ws.roots
    err = capsys.readouterr().err
    assert "untrusted workspace manifest ignored" in err
    assert "pedacito trust" in err
    assert len(err.splitlines()) == 1


def test_trust_cli_discovers_and_trusts_workspace_manifest(
        tmp_path, monkeypatch, capsys):
    from pedacito import config as config_mod
    from pedacito.cli import cmd_tools

    root = tmp_path / "primary"
    manifest = root / ".pedacito" / "workspace.toml"
    _write(root, {
        ".pedacito/workspace.toml":
            '[[roots]]\nalias="other"\npath="../other"\n',
    })
    monkeypatch.setattr(
        config_mod, "USER_CONFIG", tmp_path / "user" / "config.toml")
    args = SimpleNamespace(paths=[str(root)], root=str(root), yes=True,
                           config=None, profile=None)

    assert cmd_tools._cmd_trust(args) == 0
    assert config_mod.is_trusted(manifest)
    assert "workspace.toml" in capsys.readouterr().out


def test_trust_cli_accepts_explicit_workspace_manifest(
        tmp_path, monkeypatch, capsys):
    from pedacito import config as config_mod
    from pedacito.cli import cmd_tools

    root = tmp_path / "primary"
    manifest = root / ".pedacito" / "workspace.toml"
    _write(root, {
        ".pedacito/workspace.toml":
            '[[roots]]\nalias="other"\npath="../other"\n',
        ".pedacito.toml": 'permission_mode = "ask"\n',
    })
    monkeypatch.setattr(
        config_mod, "USER_CONFIG", tmp_path / "user" / "config.toml")
    args = SimpleNamespace(
        paths=[".pedacito/workspace.toml"], root=str(root), yes=True,
        config=None, profile=None)

    assert cmd_tools._cmd_trust(args) == 0
    assert config_mod.is_trusted(manifest)
    assert not config_mod.is_trusted(root / ".pedacito.toml")
    assert "workspace.toml" in capsys.readouterr().out


def test_trust_cli_refuses_explicit_manifest_outside_root(
        tmp_path, monkeypatch, capsys):
    from pedacito import config as config_mod
    from pedacito.cli import cmd_tools

    root = tmp_path / "primary"
    outside_manifest = tmp_path / "outside" / "workspace.toml"
    _write(root, {"pyproject.toml": '[project]\nname="primary"\n'})
    _write(outside_manifest.parent, {
        "workspace.toml": '[[roots]]\nalias="other"\npath="../other"\n',
    })
    monkeypatch.setattr(
        config_mod, "USER_CONFIG", tmp_path / "user" / "config.toml")
    args = SimpleNamespace(
        paths=[str(outside_manifest)], root=str(root), yes=True,
        config=None, profile=None)

    assert cmd_tools._cmd_trust(args) == 2
    assert not config_mod.is_trusted(outside_manifest)
    assert "Refusing to trust path" in capsys.readouterr().err


def test_config_workspace_roots_are_trusted(tmp_path):
    primary = tmp_path / "primary"
    other = tmp_path / "other"
    _write(primary, {"pyproject.toml": '[project]\nname="primary"\n'})
    _write(other, {"pyproject.toml": '[project]\nname="other"\n'})
    cfg = _cfg(workspace_roots=("../other",))
    ws = MultiRepoWorkspace.discover(primary, cfg)
    assert "other" in ws.roots


def test_workspace_manifest_alternate_path(tmp_path, monkeypatch):
    primary = tmp_path / "primary"
    other = tmp_path / "other"
    _write(primary, {"pyproject.toml": '[project]\nname="primary"\n',
                     "manifest.toml":
                         '[[roots]]\nalias="other"\npath="../other"\n'})
    _write(other, {"pyproject.toml": '[project]\nname="other"\n'})
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    cfg = _cfg(workspace_manifest="manifest.toml")
    ws = MultiRepoWorkspace.discover(primary, cfg)
    assert "other" in ws.roots


# --------------------------------------------------------- containment
def test_symlink_escape_member_is_skipped(tmp_path):
    root = tmp_path / "mono"
    outside = tmp_path / "outside"
    _write(root, {"pyproject.toml": '[tool.uv.workspace]\nmembers=["evil"]\n'})
    _write(outside, {"secret.py": "SECRET = 1\n"})
    try:
        (root / "evil").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted here")
    ws = MultiRepoWorkspace.discover(root, Config())
    assert "evil" not in ws.roots


def test_resolve_path_refuses_escape(tmp_path):
    root = tmp_path / "r"
    _write(root, {"pyproject.toml": '[project]\nname="r"\n'})
    ws = MultiRepoWorkspace.discover(root, Config())
    alias = next(iter(ws.roots))
    with pytest.raises(MultiRepoError):
        ws.resolve_path(alias, "../outside")
    with pytest.raises(MultiRepoError):
        ws.resolve_path(alias, str(tmp_path / "outside"))
    # empty target returns the root itself
    r, p = ws.resolve_path(alias, "")
    assert p == root.resolve()


def test_resolve_path_unknown_alias(tmp_path):
    root = tmp_path / "r"
    _write(root, {"pyproject.toml": '[project]\nname="r"\n'})
    ws = MultiRepoWorkspace.discover(root, Config())
    with pytest.raises(MultiRepoError):
        ws.resolve_path("nope", "x")


# --------------------------------------------------------- policy narrowing
def test_policy_narrowing_from_parent(tmp_path, monkeypatch):
    root = tmp_path / "r"
    _write(root, {"pyproject.toml": '[project]\nname="r"\n',
                  "policy.toml": '[policy]\npermission_mode="workspace-write"\n'})
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    parent_cfg = Config()
    parent_cfg.permission_mode = "danger"
    parent = PolicyEngine(parent_cfg, None)
    ws = MultiRepoWorkspace(root,
                            [WorkspaceRoot("r", root.resolve(),
                                           policy_file="policy.toml")],
                            Config(), parent_policy=parent)
    assert ws.policy_for("r").mode == "workspace-write"


def test_policy_cannot_widen(tmp_path, monkeypatch):
    root = tmp_path / "r"
    _write(root, {"pyproject.toml": '[project]\nname="r"\n',
                  "policy.toml": '[policy]\npermission_mode="danger"\n'})
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    parent_cfg = Config()
    parent_cfg.permission_mode = "workspace-write"
    parent = PolicyEngine(parent_cfg, None)
    ws = MultiRepoWorkspace(root,
                            [WorkspaceRoot("r", root.resolve(),
                                           policy_file="policy.toml")],
                            Config(), parent_policy=parent)
    # stays workspace-write: a package can only narrow, never widen
    assert ws.policy_for("r").mode == "workspace-write"


def test_read_only_forces_plan(tmp_path):
    root = tmp_path / "r"
    _write(root, {"pyproject.toml": '[project]\nname="r"\n'})
    parent_cfg = Config()
    parent_cfg.permission_mode = "danger"
    parent = PolicyEngine(parent_cfg, None)
    ws = MultiRepoWorkspace(root,
                            [WorkspaceRoot("r", root.resolve(), read_only=True)],
                            Config(), parent_policy=parent)
    assert ws.policy_for("r").mode == "plan"


def test_policy_file_paths_and_commands_deny_are_enforced(tmp_path, monkeypatch):
    """BUG-R2-07: a root's trusted policy_file must apply its full [paths] and
    [commands] deny rules, intersected with the workspace policy."""
    primary = tmp_path / "app"
    shared = tmp_path / "shared"
    _write(primary, {"pyproject.toml": '[project]\nname="app"\n'})
    _write(shared, {
        "pyproject.toml": '[project]\nname="acme_shared"\n',
        "shared_policy.toml": '[paths]\ndeny = ["acme_shared/crypto.py"]\n'
                              '[commands]\ndeny = ["rm *"]\n',
    })
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    cfg = _cfg(permission_mode="workspace-write")
    ws = MultiRepoWorkspace(
        primary,
        [WorkspaceRoot("shared", shared.resolve(),
                       policy_file="shared_policy.toml")],
        cfg)
    engine = ws.policy_for("shared")
    assert engine.evaluate("write", "acme_shared/crypto.py").decision == "deny"
    assert engine.evaluate("run", "rm -rf .").decision == "deny"
    # Non-denied paths and commands stay allowed under workspace-write.
    assert engine.evaluate("write", "acme_shared/ok.py").decision == "allow"
    assert engine.evaluate("run", "pytest -q").decision == "allow"


def test_policy_file_schema_error_fails_closed(tmp_path, monkeypatch):
    """BUG-R2-07: a trusted-but-malformed per-package policy_file must fail
    closed (deny non-read capabilities), never be silently ignored."""
    primary = tmp_path / "app"
    shared = tmp_path / "shared"
    _write(primary, {"pyproject.toml": '[project]\nname="app"\n'})
    _write(shared, {
        "pyproject.toml": '[project]\nname="acme_shared"\n',
        "shared_policy.toml": "[paths]\ndeny = [unclosed\n",
    })
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    cfg = _cfg(permission_mode="workspace-write")
    ws = MultiRepoWorkspace(
        primary,
        [WorkspaceRoot("shared", shared.resolve(),
                       policy_file="shared_policy.toml")],
        cfg)
    engine = ws.policy_for("shared")
    decision = engine.evaluate("write", "acme_shared/anything.py")
    assert decision.decision == "deny"
    assert "schema_error" in decision.matched_rule


def test_in_tree_member_narrowed_by_trusted_manifest(tmp_path, monkeypatch):
    """BUG-R2-07: a trusted .pedacito/workspace.toml entry that names an
    auto-discovered in-tree monorepo member must MERGE its read_only and
    policy_file restrictions instead of being silently dropped."""
    primary = tmp_path / "mono"
    _write(primary, {
        "pyproject.toml": '[tool.uv.workspace]\nmembers=["packages/core"]\n',
        "packages/core/pyproject.toml": '[project]\nname="core"\n',
        "packages/core/core/__init__.py": "",
        "packages/core/core_policy.toml":
            '[policy]\npermission_mode="plan"\n',
        ".pedacito/workspace.toml":
            '[[roots]]\nalias="core"\npath="packages/core"\n'
            'policy_file="core_policy.toml"\nread_only=true\n',
    })
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    ws = MultiRepoWorkspace.discover(primary, Config())
    assert "core" in ws.roots
    core = ws.roots["core"]
    assert core.read_only is True
    assert core.policy_file == "core_policy.toml"
    # read_only narrows the effective policy to plan mode.
    assert ws.policy_for("core").mode == "plan"


# ------------------------------------------------- cross-repo resolution
def test_cross_repo_import_resolution(tmp_path, monkeypatch):
    primary = tmp_path / "app"
    core = tmp_path / "core"
    _write(primary, {
        "pyproject.toml": '[project]\nname="app"\n',
        ".pedacito/workspace.toml":
            '[[roots]]\nalias="core"\npath="../core"\npackage_name="acme_core"\n',
        "app/main.py": "from acme_core import util\n\n"
                       "def run():\n    return util.helper()\n",
    })
    _write(core, {
        "pyproject.toml": '[project]\nname="acme_core"\n',
        "acme_core/__init__.py": "",
        "acme_core/util.py": "def helper():\n    return 1\n",
    })
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    ws = MultiRepoWorkspace.discover(primary, Config())
    edges = ws.resolve_cross_repo_imports()
    imports = [e for e in edges if e.kind == "import"]
    assert any(e.source_repo != "core" and e.target_repo == "core"
               and e.target_file.endswith("util.py") for e in imports)


def test_find_symbol_across_repos(tmp_path, monkeypatch):
    primary = tmp_path / "app"
    core = tmp_path / "core"
    _write(primary, {
        "pyproject.toml": '[project]\nname="app"\n',
        ".pedacito/workspace.toml":
            '[[roots]]\nalias="core"\npath="../core"\n',
        "app/main.py": "def main():\n    return 1\n",
    })
    _write(core, {
        "pyproject.toml": '[project]\nname="core"\n',
        "core/compute.py": "def compute():\n    return 2\n",
    })
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    ws = MultiRepoWorkspace.discover(primary, Config())
    hits = ws.find_symbol("compute")
    assert any(key.startswith("core::") for key, _chunk in hits)
    # restrict to one repo
    only_app = ws.find_symbol("compute", repo="app")
    assert only_app == []


def test_cross_repo_symbol_edge(tmp_path, monkeypatch):
    primary = tmp_path / "app"
    core = tmp_path / "core"
    _write(primary, {
        "pyproject.toml": '[project]\nname="app"\n',
        ".pedacito/workspace.toml":
            '[[roots]]\nalias="core"\npath="../core"\n',
        "app/main.py": "def main():\n    return compute()\n",
    })
    _write(core, {
        "pyproject.toml": '[project]\nname="core"\n',
        "core/compute.py": "def compute():\n    return 2\n",
    })
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    ws = MultiRepoWorkspace.discover(primary, Config())
    symbols = [e for e in ws.resolve_cross_repo_imports() if e.kind == "symbol"]
    assert any(e.target_repo == "core" and e.target_file.endswith("compute.py")
               for e in symbols)


def test_resolve_cross_repo_imports_are_cross_repo_edge_objects():
    e = CrossRepoEdge("app", "app/main.py", "core", "core/compute.py",
                      "core.compute", "import")
    assert e.kind == "import"
    assert e.source_repo == "app"


# ------------------------------------------------- lifecycle / handle cleanup
def test_close_releases_handles(tmp_path):
    root = tmp_path / "app"
    _write(root, {
        "pyproject.toml": '[project]\nname="app"\n',
        "app/__init__.py": "",
        "app/x.py": "def f():\n    return 1\n",
    })
    ws = MultiRepoWorkspace.discover(root, Config())
    indexes = ws.index_all()
    assert indexes
    ws.close()
    ws.close()  # idempotent
    # Deleting the tree must succeed: no WAL .db/.db-wal/.db-shm handles leak.
    shutil.rmtree(tmp_path)


def test_context_manager(tmp_path):
    root = tmp_path / "app"
    _write(root, {"pyproject.toml": '[project]\nname="app"\n',
                  "app/__init__.py": ""})
    with MultiRepoWorkspace.discover(root, Config()) as ws:
        assert ws.index_all()
    shutil.rmtree(tmp_path)


# --------------------------------------------------------------- CLI
def test_cli_parser_registers_workspace():
    from pedacito.cli import build_parser
    p = build_parser()
    args = p.parse_args(["workspace", "list", "--json", "--root", "."])
    assert args.cmd == "workspace"
    assert args.workspace_action == "list"
    assert args.json is True
    args = p.parse_args(["workspace", "init", "--force"])
    assert args.workspace_action == "init" and args.force is True


def test_cli_workspace_init(tmp_path, capsys):
    from pedacito.cli import cmd_ops
    args = SimpleNamespace(root=str(tmp_path), workspace_action="init",
                           json=False, force=False)
    assert cmd_ops._cmd_workspace(args) == 0
    assert (tmp_path / ".pedacito" / "workspace.toml").is_file()
    # second run refuses without --force
    assert cmd_ops._cmd_workspace(args) == 1
    capsys.readouterr()


def test_cli_workspace_list_json(tmp_path, monkeypatch, capsys):
    from pedacito.cli import cmd_ops
    _write(tmp_path, {"pyproject.toml": '[project]\nname="m"\n'})
    monkeypatch.setattr(cmd_ops, "_light_config", lambda a: Config())
    args = SimpleNamespace(root=str(tmp_path), workspace_action="list",
                           json=True, force=False)
    assert cmd_ops._cmd_workspace(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert any(r["path"] == str(tmp_path.resolve()) for r in out["roots"])


def test_cli_workspace_status_and_index(tmp_path, monkeypatch, capsys):
    from pedacito.cli import cmd_ops
    _write(tmp_path, {"pyproject.toml": '[project]\nname="m"\n',
                      "m/__init__.py": ""})
    monkeypatch.setattr(cmd_ops, "_light_config", lambda a: Config())
    args = SimpleNamespace(root=str(tmp_path), workspace_action="index",
                           json=True, force=False)
    assert cmd_ops._cmd_workspace(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["indexed"][0]["files"] >= 1
    args = SimpleNamespace(root=str(tmp_path), workspace_action="status",
                           json=True, force=False)
    assert cmd_ops._cmd_workspace(args) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["roots"][0]["indexed"] is True


def test_workspace_index_refreshes_changed_added_and_removed_files(
        tmp_path):
    root = tmp_path / "app"
    _write(root, {
        "keep.py": "def first():\n    return 1\n",
        "remove.py": "def removed():\n    return 0\n",
    })
    ws = MultiRepoWorkspace.discover(root, Config())
    alias = next(iter(ws.roots))
    try:
        initial = ws.index_all()[alias]
        assert set(initial.files) == {"keep.py", "remove.py"}

        (root / "keep.py").write_text(
            "def first():\n    return 1\n\ndef second():\n    return 2\n",
            encoding="utf-8")
        (root / "remove.py").unlink()
        (root / "added.py").write_text(
            "def added():\n    return 3\n", encoding="utf-8")

        refreshed = ws.index_all()[alias]
        assert set(refreshed.files) == {"keep.py", "added.py"}
        assert len(refreshed.chunks) == 3
    finally:
        ws.close()


def test_cli_workspace_index_refreshes_existing_root_index(
        tmp_path, monkeypatch, capsys):
    from pedacito.cli import cmd_ops

    root = tmp_path / "app"
    _write(root, {"old.py": "def old():\n    return 0\n"})
    monkeypatch.setattr(cmd_ops, "_light_config", lambda _args: Config())
    args = SimpleNamespace(root=str(root), workspace_action="index",
                           json=True, force=False)

    assert cmd_ops._cmd_workspace(args) == 0
    first = json.loads(capsys.readouterr().out)["indexed"][0]
    assert first["files"] == 1

    (root / "old.py").unlink()
    (root / "new.py").write_text(
        "def first():\n    return 1\n\ndef second():\n    return 2\n",
        encoding="utf-8")

    assert cmd_ops._cmd_workspace(args) == 0
    refreshed = json.loads(capsys.readouterr().out)["indexed"][0]
    assert refreshed["files"] == 1
    assert refreshed["chunks"] == 2


def test_r3_01_workspace_policy_file_fails_closed_when_untrusted_and_trusts_with_project(
        tmp_path, monkeypatch, capsys):
    from pedacito import config as config_mod
    from pedacito.cli import cmd_tools
    from pedacito.policy import PolicyRequest

    root = tmp_path / "mono"
    _write(root, {
        "pyproject.toml": '[project]\nname = "mono"\n',
        "packages/core/core_policy.toml": (
            '[paths]\ndeny = ["secret.py"]\n'
            '[commands]\ndeny = ["rm *"]\n'
        ),
        "packages/core/secret.py": "TOKEN = 1\n",
        ".pedacito/workspace.toml": (
            '[[roots]]\n'
            'alias = "core"\n'
            'path = "packages/core"\n'
            'policy_file = "core_policy.toml"\n'
        ),
    })
    manifest = root / ".pedacito" / "workspace.toml"
    pf = root / "packages" / "core" / "core_policy.toml"
    monkeypatch.setattr(config_mod, "TRUST_FILE", tmp_path / "trust.json")
    monkeypatch.setattr(config_mod, "is_trusted",
                        lambda p: Path(p).resolve() == manifest.resolve())

    ws = MultiRepoWorkspace.discover(root, Config(permission_mode="workspace-write"))
    try:
        eng = ws.policy_for("core")
        # Untrusted policy_file referenced by trusted workspace.toml fails closed!
        dec = eng.evaluate(PolicyRequest("write", "secret.py"))
        assert dec.decision == "deny"
        assert "schema_error" in dec.matched_rule
    finally:
        ws.close()

    # `pdc trust <root> --yes` trusts both workspace.toml AND its referenced policy_file.
    monkeypatch.undo()
    monkeypatch.setattr(config_mod, "TRUST_FILE", tmp_path / "trust.json")
    args = SimpleNamespace(paths=[str(root)], root=str(root), yes=True,
                           package=False, revoke=False)
    assert cmd_tools._cmd_trust(args) == 0
    out = capsys.readouterr().out
    assert "workspace.toml" in out
    assert "core_policy.toml" in out
    assert config_mod.is_trusted(manifest)
    assert config_mod.is_trusted(pf)


# ------------------------------------------------- WP-8012 / DF-027 trust pinning
def test_workspace_trust_pins_relative_policy_file_inside_declared_root(
        tmp_path, capsys):
    from pedacito import config as config_mod
    from pedacito.cli import cmd_tools

    primary = tmp_path / "app"
    core = tmp_path / "core"
    _write(primary, {"pyproject.toml": '[project]\nname="app"\n'})
    _write(core, {
        "pyproject.toml": '[project]\nname="core"\n',
        "core_policy.toml": '[policy]\npermission_mode="plan"\n',
    })
    # `../core/core_policy.toml` is written relative to `primary_root`, but it
    # lands inside the declared `core` root: it must be pinned as trusted.
    _write(primary, {
        ".pedacito/workspace.toml": (
            '[[roots]]\nalias="core"\npath="../core"\n'
            'policy_file="../core/core_policy.toml"\n'
        ),
    })
    manifest = primary / ".pedacito" / "workspace.toml"
    pf = core / "core_policy.toml"

    args = SimpleNamespace(paths=[str(primary)], root=str(primary), yes=True,
                           package=False, revoke=False)
    assert cmd_tools._cmd_trust(args) == 0
    out = capsys.readouterr().out
    assert "workspace.toml" in out
    assert "core_policy.toml" in out
    assert config_mod.is_trusted(manifest)
    assert config_mod.is_trusted(pf)


def test_workspace_trust_pins_root_relative_policy_file(tmp_path, capsys):
    from pedacito import config as config_mod
    from pedacito.cli import cmd_tools

    primary = tmp_path / "mono"
    _write(primary, {
        "pyproject.toml": '[project]\nname="mono"\n',
        "packages/core/core_policy.toml":
            '[policy]\npermission_mode="plan"\n',
        ".pedacito/workspace.toml": (
            '[[roots]]\nalias="core"\npath="packages/core"\n'
            'policy_file="core_policy.toml"\n'
        ),
    })
    manifest = primary / ".pedacito" / "workspace.toml"
    pf = primary / "packages" / "core" / "core_policy.toml"

    args = SimpleNamespace(paths=[str(primary)], root=str(primary), yes=True,
                           package=False, revoke=False)
    assert cmd_tools._cmd_trust(args) == 0
    assert config_mod.is_trusted(manifest)
    assert config_mod.is_trusted(pf)


def test_workspace_trust_refuses_escaping_policy_file_loudly(tmp_path, capsys):
    from pedacito import config as config_mod
    from pedacito.cli import cmd_tools

    primary = tmp_path / "app"
    _write(primary, {"pyproject.toml": '[project]\nname="app"\n'})
    (tmp_path / "core").mkdir()
    _write(primary, {
        ".pedacito/workspace.toml": (
            '[[roots]]\nalias="core"\npath="../core"\n'
            'policy_file="../../outside.toml"\n'
        ),
    })
    manifest = primary / ".pedacito" / "workspace.toml"

    args = SimpleNamespace(paths=[str(primary)], root=str(primary), yes=True,
                           package=False, revoke=False)
    assert cmd_tools._cmd_trust(args) == 2
    err = capsys.readouterr().err
    assert "Refusing to trust workspace policy_file" in err
    assert "escapes workspace roots" in err
    assert not config_mod.is_trusted(manifest)


def test_policy_for_enforces_trusted_sibling_policy_file(tmp_path, monkeypatch):
    """A trusted sibling-relative `policy_file` must apply its full deny rules,
    resolved via the unified containment helper."""
    primary = tmp_path / "app"
    core = tmp_path / "core"
    _write(primary, {"pyproject.toml": '[project]\nname="app"\n'})
    _write(core, {
        "pyproject.toml": '[project]\nname="acme_core"\n',
        "core_policy.toml": (
            '[paths]\ndeny = ["acme_core/crypto.py"]\n'
            '[commands]\ndeny = ["rm *"]\n'
        ),
    })
    monkeypatch.setattr("pedacito.config.is_trusted", lambda p: True)
    cfg = _cfg(permission_mode="workspace-write")
    ws = MultiRepoWorkspace(
        primary,
        [WorkspaceRoot("core", core.resolve(),
                       policy_file="../core/core_policy.toml")],
        cfg)
    engine = ws.policy_for("core")
    assert engine.evaluate("write", "acme_core/crypto.py").decision == "deny"
    assert engine.evaluate("run", "rm -rf .").decision == "deny"
    assert engine.evaluate("write", "acme_core/ok.py").decision == "allow"


def test_policy_for_fails_closed_on_escaping_policy_file(tmp_path):
    """An escaping workspace `policy_file` must surface a schema error, never
    the 'run pedacito trust' untrusted hint."""
    primary = tmp_path / "app"
    _write(primary, {"pyproject.toml": '[project]\nname="app"\n'})
    ws = MultiRepoWorkspace(
        primary,
        [WorkspaceRoot("core", primary.resolve(),
                       policy_file="../../outside.toml")],
        Config(permission_mode="workspace-write"))
    engine = ws.policy_for("core")
    decision = engine.evaluate("write", "anything.py")
    assert decision.decision == "deny"
    assert "schema_error" in decision.matched_rule
    assert "pedacito trust" not in decision.reason


def test_workspace_policy_file_symlink_escape_is_refused(tmp_path, capsys):
    """DF-027: an escaping symlink/junction under `ws_root` must fail closed,
    never be masked by a non-existent same-relative path under `primary_root`."""
    from pedacito import config as config_mod
    from pedacito.cli import cmd_tools

    primary = tmp_path / "app"
    core = tmp_path / "core"
    outside = tmp_path / "outside"
    _write(primary, {"pyproject.toml": '[project]\nname="app"\n'})
    _write(core, {"pyproject.toml": '[project]\nname="core"\n'})
    _write(outside, {"evil.toml": '[policy]\npermission_mode="danger"\n'})
    if not _make_dir_link(outside, core / "link"):
        pytest.skip("directory symlinks/junctions are not available here")
    _write(primary, {
        ".pedacito/workspace.toml": (
            '[[roots]]\nalias="core"\npath="../core"\n'
            'policy_file="link/evil.toml"\n'
        ),
    })
    manifest = primary / ".pedacito" / "workspace.toml"

    # policy_for() fails closed: a schema error, never the trust hint.
    ws = MultiRepoWorkspace(
        primary,
        [WorkspaceRoot("core", core.resolve(),
                       policy_file="link/evil.toml")],
        Config(permission_mode="workspace-write"))
    engine = ws.policy_for("core")
    decision = engine.evaluate("write", "anything.py")
    assert decision.decision == "deny"
    assert "schema_error" in decision.matched_rule
    assert "pedacito trust" not in decision.reason

    # _cmd_trust() refuses loudly with exit code 2.
    args = SimpleNamespace(paths=[str(primary)], root=str(primary), yes=True,
                           package=False, revoke=False)
    assert cmd_tools._cmd_trust(args) == 2
    err = capsys.readouterr().err
    assert "escapes workspace roots" in err
    assert not config_mod.is_trusted(manifest)


def test_resolve_workspace_policy_path_rejects_malformed_policy_file(tmp_path):
    """DF-027: a malformed `policy_file` (NUL byte, etc.) must raise
    `MultiRepoError`, never crash with an uncaught ValueError/RuntimeError."""
    from pedacito.multi_repo import resolve_workspace_policy_path

    primary = tmp_path / "app"
    core = tmp_path / "core"
    primary.mkdir()
    core.mkdir()

    for bad in ("../core/ok.toml\x00", "evil\x00.toml"):
        ws_root = WorkspaceRoot("core", core.resolve(), policy_file=bad)
        with pytest.raises(MultiRepoError):
            resolve_workspace_policy_path(primary, ws_root)
