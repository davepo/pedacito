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
