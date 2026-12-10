"""WP-9013: sane built-in index exclusions, .pedacitoignore management,
`.git/info/exclude` registration on passive open (E-07), and the Pedacito
artifact staging/commit/PR guards.

Everything is offline: throwaway `git init` repos under tmp_path, no model,
no network, no push. The GUI route handlers are exercised directly with a
stub STATE so no server is started.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import gitops, select, workspace  # noqa: E402
from pedacito.cli import cmd_state  # noqa: E402
from pedacito.config import ConfigError  # noqa: E402


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", shell=False)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(root),
                   check=True, capture_output=True, text=True,
                   encoding="utf-8", errors="replace")
    assert _git(root, "config", "user.email", "t@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Test").returncode == 0
    return root


def _write(root: Path, rel: str, text: str = "x = 1\n") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _project(tmp_path: Path) -> Path:
    """A small project with one file in each interesting directory."""
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, "src/app.py")
    _write(root, "src/deep/deeper/mod.py")
    _write(root, ".github/workflows/ci.yml", "on: push\n")
    _write(root, ".github/ISSUE_TEMPLATE/bug.md", "# bug\n")
    _write(root, ".gitlab/ci.yml", "stages: []\n")
    _write(root, ".git/config", "[core]\n")
    _write(root, "node_modules/lib/index.js")
    _write(root, "__pycache__/app.cpython-311.pyc", "junk")
    _write(root, "dist/bundle.js")
    _write(root, "build/out.py")
    _write(root, ".pedacito/sessions/s.json", "{}")
    _write(root, ".venv/lib/mod.py")
    _write(root, "venv/lib/mod.py")
    _write(root, "README.md", "# readme\n")
    return root


def _selected_rels(root: Path) -> set[str]:
    matcher = select.Matcher.from_files(root)
    files = select.select([str(root)], root, matcher,
                          select.CODE_EXTS | select.REFERENCE_EXTS)
    return {f.relative_to(root).as_posix() for f in files}


# --- built-in defaults ---------------------------------------------------------

def test_defaults_exclude_required_dirs_without_ignore_file(tmp_path):
    root = _project(tmp_path)
    assert not (root / ".pedacitoignore").exists()
    rels = _selected_rels(root)
    assert "src/app.py" in rels
    assert "src/deep/deeper/mod.py" in rels
    for bad in rels:
        top = bad.split("/", 1)[0]
        assert top not in {".git", ".github", ".gitlab", ".venv", "venv",
                           "node_modules", "__pycache__", "dist", "build",
                           ".pedacito"}, bad


def test_defaults_apply_with_empty_pedacitoignore(tmp_path):
    root = _project(tmp_path)
    (root / ".pedacitoignore").write_text("", encoding="utf-8")
    rels = _selected_rels(root)
    assert "src/app.py" in rels
    assert not any(r.startswith((".github/", ".git/", "node_modules/"))
                   for r in rels)


def test_negation_reincludes_github(tmp_path):
    root = _project(tmp_path)
    (root / ".pedacitoignore").write_text("!.github/\n", encoding="utf-8")
    rels = _selected_rels(root)
    assert ".github/workflows/ci.yml" in rels
    assert ".github/ISSUE_TEMPLATE/bug.md" in rels
    assert not any(r.startswith(".gitlab/") for r in rels)


def test_negation_workflows_only(tmp_path):
    root = _project(tmp_path)
    (root / ".pedacitoignore").write_text("!.github/workflows/\n",
                                          encoding="utf-8")
    rels = _selected_rels(root)
    assert ".github/workflows/ci.yml" in rels
    assert ".github/ISSUE_TEMPLATE/bug.md" not in rels


# --- index_scope_tree ----------------------------------------------------------

def _node(tree: dict, path: str) -> dict:
    if tree["path"] == path:
        return tree
    for child in tree["children"]:
        hit = _node(child, path)
        if hit is not None:
            return hit
    return None


def test_scope_tree_counts_reasons_and_tokens(tmp_path):
    root = _project(tmp_path)
    data = select.index_scope_tree(root)
    tree = data["tree"]
    assert data["totals"]["included_files"] >= 2
    src = _node(tree, "src")
    assert src is not None and not src["ignored"]
    assert src["included_files"] == 2 and src["files"] == 2
    assert src["tokens"] > 0
    gh = _node(tree, ".github")
    assert gh["ignored"] and gh["reason"] == "default"
    assert gh["files"] == 0 and gh["children"] == []
    assert data["rules"][".pedacitoignore"] == []
    assert ".git/" in data["defaults"] and ".github/" in data["defaults"]


def test_scope_tree_hard_prunes_git_and_node_modules(tmp_path):
    root = _project(tmp_path)
    data = select.index_scope_tree(root)
    for name in (".git", "node_modules"):
        node = _node(data["tree"], name)
        assert node is not None and node["ignored"] and node["pruned"]
        assert node["files"] == 0


def test_scope_tree_reason_pedacitoignore_and_gitignore(tmp_path):
    root = _project(tmp_path)
    _write(root, "docs/guide.md", "# guide\n")
    (root / ".pedacitoignore").write_text("docs/\n", encoding="utf-8")
    _write(root, "vendor/lib.py")
    (root / ".gitignore").write_text("vendor/\n", encoding="utf-8")
    data = select.index_scope_tree(root)
    assert _node(data["tree"], "docs")["reason"] == ".pedacitoignore"
    assert _node(data["tree"], "vendor")["reason"] == ".gitignore"


def test_scope_tree_max_depth_truncates_but_counts(tmp_path):
    root = _project(tmp_path)
    data = select.index_scope_tree(root, max_depth=1)
    src = _node(data["tree"], "src")
    assert src["truncated"]
    assert src["included_files"] == 2      # deeper files still counted
    assert all(c["depth"] <= 1 for c in src["children"])
    assert _node(data["tree"], "src/deep/deeper") is None


def test_scope_tree_never_follows_symlinks(tmp_path):
    root = _project(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _write(outside, "secret_mod.py", "SECRET = 1\n")
    (root / "link").symlink_to(outside, target_is_directory=True)
    data = select.index_scope_tree(root)
    assert _node(data["tree"], "link") is None
    # src/app.py, src/deep/deeper/mod.py, README.md -- nothing from outside.
    assert data["totals"]["included_files"] == 3


def test_scope_tree_opt_in_negation_walks_github(tmp_path):
    root = _project(tmp_path)
    (root / ".pedacitoignore").write_text("!.github/workflows/\n",
                                          encoding="utf-8")
    data = select.index_scope_tree(root)
    wf = _node(data["tree"], ".github/workflows")
    assert wf is not None and not wf["ignored"]
    assert wf["included_files"] == 1


# --- update_pedacitoignore -----------------------------------------------------

def test_update_add_dedup_idempotent(tmp_path):
    root = _project(tmp_path)
    r1 = select.update_pedacitoignore(root, add_ignores=["dist/", "dist/"])
    assert r1["ok"] and r1["changed"] and r1["added"] == ["dist/"]
    r2 = select.update_pedacitoignore(root, add_ignores=["dist/"])
    assert not r2["changed"] and r2["added"] == []
    text = (root / ".pedacitoignore").read_text(encoding="utf-8")
    assert text.splitlines().count("dist/") == 1


def test_update_remove_and_include(tmp_path):
    root = _project(tmp_path)
    select.update_pedacitoignore(root, add_ignores=["docs/"])
    r = select.update_pedacitoignore(root, include_paths=[".github/workflows/"])
    assert r["included"] == ["!.github/workflows/"]
    r2 = select.update_pedacitoignore(root, remove_ignores=["docs/"])
    assert r2["removed"] == ["docs/"]
    rules = (root / ".pedacitoignore").read_text(encoding="utf-8")
    assert "docs/" not in rules.splitlines()
    assert "!.github/workflows/" in rules.splitlines()


def test_update_presets(tmp_path):
    root = _project(tmp_path)
    r = select.update_pedacitoignore(root, preset="defaults")
    assert ".github/" in r["added"] and ".pedacito/" in r["added"]
    r_ci = select.update_pedacitoignore(root, preset="ignore_ci")
    assert ".gitlab/" in r_ci["added"] or ".gitlab/" in r_ci["rules"]
    r_t = select.update_pedacitoignore(root, preset="ignore_tests")
    assert "tests/" in r_t["rules"]


def test_update_preset_beats_earlier_negation(tmp_path):
    root = _project(tmp_path)
    select.update_pedacitoignore(root, include_paths=[".github/"])
    r = select.update_pedacitoignore(root, preset="ignore_ci")
    assert "!.github/" not in r["rules"]
    rels = _selected_rels(root)
    assert not any(x.startswith(".github/") for x in rels)


def test_update_sync_gitignore(tmp_path):
    root = _project(tmp_path)
    (root / ".gitignore").write_text("# comment\nvendor/\n*.log\n",
                                     encoding="utf-8")
    r = select.update_pedacitoignore(root, preset="sync_gitignore")
    assert "vendor/" in r["rules"] and "*.log" in r["rules"]
    assert "# comment" not in r["rules"]


def test_update_rejects_path_escapes_without_writing(tmp_path):
    root = _project(tmp_path)
    for bad in ("../outside/", "C:/Windows/x", "..", "a/../../b",
                "\\\\server\\share\\x"):
        with pytest.raises(ValueError):
            select.update_pedacitoignore(root, add_ignores=[bad])
    assert not (root / ".pedacitoignore").exists()
    # A bad pattern late in a batch must not leave a half-applied update.
    with pytest.raises(ValueError):
        select.update_pedacitoignore(root, add_ignores=["ok/", "../evil/"])
    assert not (root / ".pedacitoignore").exists()
    # A leading '/' is the gitignore ROOT ANCHOR, not an absolute path:
    # '/docs/' only ever matches <root>/docs, never the filesystem root.
    r = select.update_pedacitoignore(root, add_ignores=["/docs/"])
    assert "/docs/" in r["rules"]
    m = select.Matcher.from_files(root)
    assert m.excluded("docs/guide.md")
    assert not m.excluded("sub/docs/guide.md")


def test_update_rejects_unknown_preset(tmp_path):
    root = _project(tmp_path)
    with pytest.raises(ValueError):
        select.update_pedacitoignore(root, preset="nope")


def test_update_preserves_comments_and_order(tmp_path):
    root = _project(tmp_path)
    (root / ".pedacitoignore").write_text("# keep me\nlogs/\n",
                                          encoding="utf-8")
    select.update_pedacitoignore(root, add_ignores=["tmp/"])
    lines = (root / ".pedacitoignore").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# keep me"
    assert lines.index("logs/") < lines.index("tmp/")


# --- workspace.ensure / .git/info/exclude (E-07) -------------------------------

def test_ensure_real_repo_uses_exclude_not_gitignore(tmp_path):
    root = _repo(tmp_path)
    workspace.ensure(root)
    exclude = (root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    for entry in (".pedacito/", "*.pedacito-tmp", "PLAN.md", "pytest-of-*/"):
        assert entry in exclude
    assert not (root / ".gitignore").exists()


def test_ensure_never_dirties_tracked_gitignore(tmp_path):
    root = _repo(tmp_path)
    original = "# project rules\n*.log\n"
    _write(root, ".gitignore", original)
    _git(root, "add", ".gitignore")
    _git(root, "commit", "-m", "track gitignore")
    workspace.ensure(root)
    assert (root / ".gitignore").read_text(encoding="utf-8") == original
    status = _git(root, "status", "--porcelain")
    assert ".gitignore" not in status.stdout


def test_ensure_exclude_idempotent(tmp_path):
    root = _repo(tmp_path)
    workspace.ensure(root)
    first = (root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    workspace.ensure(root)
    second = (root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert first == second


def test_ensure_opt_in_update_gitignore(tmp_path):
    root = _repo(tmp_path)
    workspace.ensure(root, update_gitignore=True)
    gi = (root / ".gitignore").read_text(encoding="utf-8")
    assert ".pedacito/" in gi


def test_ensure_empty_git_dir_legacy_fallback(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".git").mkdir()          # not a functioning repo: no HEAD
    workspace.ensure(root)
    assert (root / ".gitignore").exists()
    assert ".pedacito/" in (root / ".gitignore").read_text(encoding="utf-8")


def test_ensure_manage_gitignore_false(tmp_path):
    root = _repo(tmp_path)
    workspace.ensure(root, manage_gitignore=False)
    exclude = root / ".git" / "info" / "exclude"
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    assert ".pedacito/" not in text
    assert not (root / ".gitignore").exists()


def test_ensure_worktree_pointer_writes_common_gitdir(tmp_path):
    root = _repo(tmp_path)
    _write(root, "a.py")
    _git(root, "add", "a.py")
    _git(root, "commit", "-m", "init")
    wt = tmp_path / "wt"
    proc = _git(root, "worktree", "add", str(wt), "-b", "wt-branch")
    assert proc.returncode == 0, proc.stderr
    assert (wt / ".git").is_file()   # gitdir: pointer, not a directory
    workspace.ensure(wt)
    exclude = (root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".pedacito/" in exclude and "PLAN.md" in exclude
    assert not (wt / ".gitignore").exists()


# --- gitops artifact guards ----------------------------------------------------

def test_find_pedacito_artifacts():
    hits = gitops.find_pedacito_artifacts([
        ".pedacito/sessions/s.json", ".pedacito/index.db",
        "nested/.pedacito/checkpoints/c.json", "x.pedacito-tmp",
        "pytest-of-user/pytest-1/test_x.py", ".pedacito\\sessions\\s.json",
        "src/app.py", "PLAN.md", "README.md", ".pedacito",
    ])
    assert ".pedacito/sessions/s.json" in hits
    assert ".pedacito/index.db" in hits
    assert "nested/.pedacito/checkpoints/c.json" in hits
    assert "x.pedacito-tmp" in hits
    assert "pytest-of-user/pytest-1/test_x.py" in hits
    assert ".pedacito" in hits
    assert "src/app.py" not in hits
    assert "PLAN.md" not in hits     # plans may be committed deliberately
    assert gitops.find_pedacito_artifacts(".pedacito/journal.jsonl") == \
        [".pedacito/journal.jsonl"]
    assert gitops.find_pedacito_artifacts([]) == []


def test_stage_files_refuses_artifacts(tmp_path):
    root = _repo(tmp_path)
    _write(root, ".pedacito/sessions/s.json", "{}")
    _write(root, "src/app.py")
    with pytest.raises(gitops.GitOpsError, match="artifact"):
        gitops.stage_files(root, [".pedacito/sessions/s.json"])
    status = _git(root, "diff", "--cached", "--name-only")
    assert status.stdout.strip() == ""
    # Normal files still stage fine.
    assert gitops.stage_files(root, ["src/app.py"])["ok"]


def test_stage_all_files_refuses_untracked_artifacts(tmp_path):
    root = _repo(tmp_path)
    _write(root, ".pedacito/events/e.jsonl", "{}")
    _write(root, "src/app.py")
    with pytest.raises(gitops.GitOpsError, match="artifact"):
        gitops.stage_all_files(root)
    assert _git(root, "diff", "--cached", "--name-only").stdout.strip() == ""


def test_create_commit_refuses_force_staged_artifacts(tmp_path):
    root = _repo(tmp_path)
    _write(root, ".pedacito/traces/t.json", "{}")
    assert _git(root, "add", "-f", ".pedacito/traces/t.json").returncode == 0
    with pytest.raises(gitops.GitOpsError, match="artifact"):
        gitops.create_commit(root, "sneak artifacts in")
    assert _git(root, "rev-parse", "--verify", "HEAD").returncode != 0


def test_create_pr_refuses_committed_artifacts(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _write(root, "a.py")
    _git(root, "add", "a.py")
    _git(root, "commit", "-m", "init")
    _git(root, "checkout", "-b", "feature")
    _write(root, ".pedacito/sessions.db", "binary-ish")
    _git(root, "add", "-f", ".pedacito/sessions.db")
    _git(root, "commit", "-m", "sneak")
    monkeypatch.setattr(gitops, "_require_gh", lambda: None)

    def _no_gh(*a, **k):
        raise AssertionError("gh must never run when artifacts are present")
    monkeypatch.setattr(gitops, "_gh", _no_gh)
    with pytest.raises(gitops.GitOpsError, match="artifact"):
        gitops.create_pr(root, "title", "body", base="main")


def test_normal_commit_flow_unaffected(tmp_path):
    root = _repo(tmp_path)
    workspace.ensure(root)           # registers exclude entries
    _write(root, ".pedacito/sessions/s.json", "{}")
    _write(root, "src/app.py")
    result = gitops.create_commit(root, "feat: add app", stage_all=True)
    assert result["ok"] and result["commit"]
    files = _git(root, "show", "--name-only", "--pretty=format:", "HEAD")
    assert "src/app.py" in files.stdout
    assert ".pedacito/" not in files.stdout


# --- CLI: pdc index scope ------------------------------------------------------

def _args(action, patterns=(), as_json=False, depth=3):
    return SimpleNamespace(scope_action=action, patterns=list(patterns),
                           json=as_json, depth=depth)


def test_cli_index_scope_list_json(tmp_path, capsys):
    root = _project(tmp_path)
    assert cmd_state._cmd_index_scope(_args("list", as_json=True), root) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["totals"]["included_files"] >= 2
    assert _node(data["tree"], ".github")["ignored"]


def test_cli_index_scope_list_text(tmp_path, capsys):
    root = _project(tmp_path)
    assert cmd_state._cmd_index_scope(_args("list"), root) == 0
    out = capsys.readouterr().out
    assert "Index scope" in out and "[x]" in out and "src/" in out


def test_cli_index_scope_add_remove_init_defaults(tmp_path, capsys):
    root = _project(tmp_path)
    assert cmd_state._cmd_index_scope(_args("add", ["logs/"]), root) == 0
    assert "logs/" in (root / ".pedacitoignore").read_text(encoding="utf-8")
    assert cmd_state._cmd_index_scope(_args("remove", ["logs/"]), root) == 0
    assert "logs/" not in (root / ".pedacitoignore").read_text(encoding="utf-8")
    assert cmd_state._cmd_index_scope(_args("init-defaults"), root) == 0
    rules = (root / ".pedacitoignore").read_text(encoding="utf-8")
    assert ".github/" in rules and ".pedacito/" in rules
    capsys.readouterr()
    assert cmd_state._cmd_index_scope(_args("add"), root) == 2      # no patterns
    assert cmd_state._cmd_index_scope(_args("bogus"), root) == 2


# --- GUI routes (direct handler calls, stub STATE) -----------------------------

@pytest.fixture()
def files_routes(tmp_path, monkeypatch):
    from pedacito.gui.routes import files as files_mod
    root = _project(tmp_path)
    # bind_routes() may have rebound the handlers into server.py's namespace;
    # patch STATE wherever the handler actually reads it from.
    monkeypatch.setitem(files_mod._index_scope_get.__globals__, "STATE",
                        SimpleNamespace(root=root, idx=None, lock=None))
    return files_mod, root


def test_gui_index_scope_get(files_routes):
    files_mod, root = files_routes
    status, payload = files_mod._index_scope_get({"depth": ["2"]})
    assert status == 200 and payload["ok"]
    assert payload["root"] == str(root.resolve())
    assert payload["max_depth"] == 2
    assert _node(payload["tree"], ".github")["ignored"]


def test_gui_index_scope_post_update(files_routes):
    files_mod, root = files_routes
    status, payload = files_mod._index_scope_post(
        {}, {"add_ignores": ["logs/"], "include_paths": [".github/workflows/"]})
    assert status == 200 and payload["ok"] and payload["changed"]
    text = (root / ".pedacitoignore").read_text(encoding="utf-8")
    assert "logs/" in text and "!.github/workflows/" in text
    assert "reindex" not in payload


def test_gui_index_scope_post_bad_pattern(files_routes):
    files_mod, root = files_routes
    status, payload = files_mod._index_scope_post(
        {}, {"add_ignores": ["../escape/"]})
    assert status == 400 and not payload["ok"]
    assert not (root / ".pedacitoignore").exists()


def test_gui_index_scope_post_reindex_empty_sync(files_routes, monkeypatch):
    files_mod, _root = files_routes
    monkeypatch.setattr(files_mod.jobs, "empty_workspace_index",
                        lambda: {"ok": True, "indexed": 0})
    status, payload = files_mod._index_scope_post(
        {}, {"preset": "defaults", "reindex": True})
    assert status == 200 and payload["ok"]
    assert payload["reindex"]["started"] and payload["reindex"]["synchronous"]


def test_gui_index_scope_no_project(tmp_path, monkeypatch):
    from pedacito.gui.routes import files as files_mod
    monkeypatch.setitem(files_mod._index_scope_get.__globals__, "STATE",
                        SimpleNamespace(root=None, idx=None, lock=None))
    with pytest.raises(ConfigError):
        files_mod._index_scope_get({})
    with pytest.raises(ConfigError):
        files_mod._index_scope_post({}, {"add_ignores": ["x/"]})
