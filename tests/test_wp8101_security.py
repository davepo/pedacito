"""WP-8101: Security & Policy Centralization.

Covers the single canonical execution-approval gate, the `proc.split_command` /
`proc.join_command` tokenizer consolidation, the `is_install_command` and
`suggest_shell_pattern` fixes, the `mode_escalation` broker category, the union
`scrub()` secret scrubber, `DELETE_FILE` policy enforcement, junction/reparse
containment, `worktree._safe_name` + branch-ref validation, and shell one-liner
file-write detection.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import (  # noqa: E402
    proc,
    processes,
    safety,
    security,
    tools,
    watcher,
    workspace,
    worktree,
)
from pedacito.config import Config  # noqa: E402
from pedacito.edits import apply_edits, parse_edits  # noqa: E402
from pedacito.index import Index, state_dir  # noqa: E402


# --------------------------------------------------------------------------- #
# proc.split_command / proc.join_command                                      #
# --------------------------------------------------------------------------- #

def test_split_command_posix_quoting():
    assert proc.split_command("pytest -q") == ["pytest", "-q"]
    assert proc.split_command('echo "a b"') == ["echo", "a b"]
    assert proc.split_command("") == []
    assert proc.split_command("   ") == []
    assert proc.split_command("a b c") == ["a", "b", "c"]


def test_split_command_windows_keeps_backslashes(monkeypatch):
    monkeypatch.setattr(proc.os, "name", "nt")
    assert proc.split_command(
        '"C:\\Program Files\\python.exe" "a b.py"'
    ) == ["C:\\Program Files\\python.exe", "a b.py"]


def test_split_command_unterminated_quote_raises(monkeypatch):
    monkeypatch.setattr(proc.os, "name", "posix")
    with pytest.raises(ValueError):
        proc.split_command('echo "unterminated')
    monkeypatch.setattr(proc.os, "name", "nt")
    with pytest.raises(ValueError):
        proc.split_command('echo "unterminated')


def test_join_command_posix_and_windows(monkeypatch):
    monkeypatch.setattr(proc.os, "name", "posix")
    assert proc.join_command(["python", "my app.py"]) == "python 'my app.py'"
    monkeypatch.setattr(proc.os, "name", "nt")
    assert proc.join_command(["python", "my app.py"]) == 'python "my app.py"'


def test_join_split_round_trip(monkeypatch):
    monkeypatch.setattr(proc.os, "name", "posix")
    argv = ["pytest", "tests/test_a.py", "-k", "save or retry"]
    assert proc.split_command(proc.join_command(argv)) == argv
    monkeypatch.setattr(proc.os, "name", "nt")
    assert proc.split_command(proc.join_command(argv)) == argv


# --------------------------------------------------------------------------- #
# is_install_command / suggest_shell_pattern                                  #
# --------------------------------------------------------------------------- #

def test_install_command_detects_flags_after_dash_m():
    yes = [
        "python -m pip --quiet install requests",
        "python -m pip -q install requests",
        "python -m uv -v pip install ruff",
        "python -m uv pip install ruff",
        "python3 -m pip install x",
        "py -m pip install x",
        "pip install requests",
        "pip3 -q install pkg",
        "uv pip install ruff",
        "npm i left-pad",
        "yarn add react",
        "poetry add black",
        "cargo add serde",
        "go get example.com/mod",
        "conda install numpy",
    ]
    for cmd in yes:
        assert security.is_install_command(cmd.split()), cmd
    no = [
        "pytest -q", "python app.py", "pip list", "ruff check .",
        "git status", "python -m venv .venv", "ls -la",
        "python -m pytest -q", "python -m pip",
    ]
    for cmd in no:
        assert not security.is_install_command(cmd.split()), cmd


def test_suggest_shell_pattern_refuses_interpreter_installers():
    for cmd in (
        "python -m pip --quiet install x",
        "python -m uv -v pip install x",
        "python -m pip install x",
        "py -m pip install x",
        "python -m venv .venv",
    ):
        assert security.suggest_shell_pattern(cmd) == "", cmd
    assert security.suggest_shell_pattern("python -m black .") == "python -m black *"


# --------------------------------------------------------------------------- #
# mode_escalation broker category                                             #
# --------------------------------------------------------------------------- #

def test_mode_escalation_category_is_registered():
    assert security.CAT_MODE_ESCALATION == "mode_escalation"
    assert security.CATEGORY_LABELS["mode_escalation"] == "Mode Escalation"
    assert security._CATEGORY_CAPABILITY["mode_escalation"] == "write"
    assert "CAT_MODE_ESCALATION" in security.__all__


# --------------------------------------------------------------------------- #
# union scrub()                                                               #
# --------------------------------------------------------------------------- #

def test_scrub_is_the_union_of_both_scanners():
    assert security.scrub is safety.scrub
    # PyPI, GitLab, Hugging Face, JWT, AWS, GitHub -- all six token families.
    secrets = [
        "pypi-" + "A" * 40,
        "glpat-" + "a" * 30,
        "hf_" + "B" * 40,
        "eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 12,
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_" + "C" * 40,
    ]
    for tok in secrets:
        assert tok not in safety.scrub(f"token={tok}"), tok
        assert tok not in security.scrub(f"token={tok}"), tok


def test_scrub_preserves_ordinary_text():
    assert safety.scrub("hello world") == "hello world"
    assert safety.scrub("") == ""


# --------------------------------------------------------------------------- #
# STEP_SCHEMA async job fields                                                #
# --------------------------------------------------------------------------- #

def test_step_schema_declares_async_job_fields():
    props = tools.STEP_SCHEMA["properties"]
    for field in ("background", "job_id", "job_action"):
        assert field in props, field
        assert field not in tools.STEP_SCHEMA["required"], field


# --------------------------------------------------------------------------- #
# async approval gate (no bypass)                                             #
# --------------------------------------------------------------------------- #

def test_tool_run_async_start_is_policy_gated(tmp_path):
    idx = Index(tmp_path, [])
    cfg = Config()
    cfg.allow_shell = True
    cfg.permission_mode = "plan"
    out = tools.tool_run(idx, cfg, "pytest -q", job_action="start")
    assert "denied by policy" in out and "mode:plan" in out


def test_start_async_job_refuses_when_shell_off(tmp_path):
    cfg = Config()                 # allow_shell = False
    with pytest.raises(ValueError) as exc:
        processes.start_async_job(tmp_path, [sys.executable, "-c", "pass"], cfg=cfg)
    assert "allow_shell" in str(exc.value)


def test_start_async_job_refuses_when_policy_denies(tmp_path):
    cfg = Config()
    cfg.allow_shell = True
    cfg.permission_mode = "plan"
    with pytest.raises(ValueError) as exc:
        processes.start_async_job(tmp_path, [sys.executable, "-c", "pass"], cfg=cfg)
    assert "denied by policy" in str(exc.value)


# --------------------------------------------------------------------------- #
# DELETE_FILE policy enforcement                                              #
# --------------------------------------------------------------------------- #

def test_delete_file_is_gated_by_delete_policy(tmp_path):
    (tmp_path / "gone.py").write_text("x = 1\n", encoding="utf-8")
    cfg = Config()
    cfg.permission_mode = "plan"       # denies the `delete` capability
    edits_list = parse_edits("DELETE_FILE: gone.py\n")
    results = apply_edits(tmp_path, edits_list, backup=False, cfg=cfg)
    assert len(results) == 1
    assert not results[0].ok
    assert "denied by policy" in results[0].message
    assert (tmp_path / "gone.py").exists()          # not deleted


def test_delete_file_allowed_in_workspace_write_mode(tmp_path):
    (tmp_path / "gone.py").write_text("x = 1\n", encoding="utf-8")
    cfg = Config()
    cfg.permission_mode = "workspace-write"
    edits_list = parse_edits("DELETE_FILE: gone.py\n")
    results = apply_edits(tmp_path, edits_list, backup=False, cfg=cfg)
    assert len(results) == 1 and results[0].ok and results[0].deleted
    assert not (tmp_path / "gone.py").exists()


# --------------------------------------------------------------------------- #
# junction / reparse containment                                              #
# --------------------------------------------------------------------------- #

def test_watcher_snapshot_skips_junctions(tmp_path, monkeypatch):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "junk").mkdir()
    (tmp_path / "junk" / "b.py").write_text("y = 2\n", encoding="utf-8")
    real = security.is_junction_or_reparse
    monkeypatch.setattr(
        security, "is_junction_or_reparse",
        lambda p: Path(p) == tmp_path / "junk")
    snap = watcher.snapshot(tmp_path)
    assert "real/a.py" in snap
    assert "junk/b.py" not in snap
    monkeypatch.setattr(security, "is_junction_or_reparse", real)


def test_iter_workspace_files_skips_junctions(tmp_path, monkeypatch):
    (tmp_path / "junk").mkdir()
    (tmp_path / "junk" / "secret.txt").write_text("s", encoding="utf-8")
    real = security.is_junction_or_reparse
    monkeypatch.setattr(
        security, "is_junction_or_reparse",
        lambda p: Path(p) == tmp_path / "junk")
    found = [p for p in security._iter_workspace_files(tmp_path)]
    assert all("junk" not in p.parts for p in found)
    monkeypatch.setattr(security, "is_junction_or_reparse", real)


def test_workspace_reset_refuses_junction(tmp_path, monkeypatch):
    d = state_dir(tmp_path)
    d.mkdir(parents=True)
    monkeypatch.setattr(workspace.security, "is_junction_or_reparse",
                        lambda p: True)
    with pytest.raises(OSError):
        workspace.reset(tmp_path)


def test_workspace_reset_refuses_nested_junction(tmp_path, monkeypatch):
    # A junction nested inside a directory scheduled for removal must be
    # detected BEFORE any deletion: `shutil.rmtree` follows Windows junctions
    # (is_dir()==True, is_symlink()==False) and would delete outside the project.
    d = state_dir(tmp_path)
    nested = d / "sessions" / "nested"
    nested.mkdir(parents=True)
    inside = nested / "inside.txt"
    inside.write_text("keep me", encoding="utf-8")
    junction = nested / "link"
    junction.mkdir()
    real = security.is_junction_or_reparse
    monkeypatch.setattr(
        security, "is_junction_or_reparse",
        lambda p: Path(p) == junction)
    try:
        with pytest.raises(OSError) as exc:
            workspace.reset(tmp_path)
        msg = str(exc.value).lower()
        assert "junction" in msg or "reparse" in msg
        # The pre-scan refuses before deleting anything.
        assert inside.exists()
    finally:
        monkeypatch.setattr(security, "is_junction_or_reparse", real)


# --------------------------------------------------------------------------- #
# worktree._safe_name / branch-ref validation                                 #
# --------------------------------------------------------------------------- #

def test_worktree_safe_name_rejects_dot_only():
    assert worktree._safe_name(".") == ""
    assert worktree._safe_name("..") == ""
    assert worktree._safe_name("...") == ""
    assert worktree._safe_name("foo") == "foo"
    assert worktree._safe_name("foo.bar") == "foo.bar"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")
def test_worktree_check_branch_ref_rejects_invalid(tmp_path):
    with pytest.raises(worktree.WorktreeError):
        worktree._check_branch_ref("pedacito/foo..bar", tmp_path)
    with pytest.raises(worktree.WorktreeError):
        worktree._check_branch_ref("pedacito/foo.", tmp_path)
    # A valid branch passes.
    worktree._check_branch_ref("pedacito/foo", tmp_path)


# --------------------------------------------------------------------------- #
# shell one-liner file-write detection + Windows unsandboxed notice           #
# --------------------------------------------------------------------------- #

def test_detect_file_write_oneliner_python_c():
    assert tools._detect_file_write_oneliner(
        "python -c \"open('x','w')\"",
        ["python", "-c", "open('x','w').write('hi')"]) is not None


def test_detect_file_write_oneliner_node_e():
    assert tools._detect_file_write_oneliner(
        "node -e \"fs.writeFileSync('x','y')\"",
        ["node", "-e", "fs.writeFileSync('x','y')"]) is not None


def test_detect_file_write_oneliner_shell_redirect():
    assert tools._detect_file_write_oneliner(
        "bash -c \"echo hi > out.txt\"",
        ["bash", "-c", "echo hi > out.txt"]) is not None


def test_detect_file_write_oneliner_plain_command_is_none():
    assert tools._detect_file_write_oneliner("pytest -q", ["pytest", "-q"]) is None


def test_windows_unsandboxed_notice(monkeypatch):
    cfg = Config()
    monkeypatch.setattr(tools.os, "name", "nt")
    monkeypatch.setattr(tools.sandbox, "windows_sandbox_active",
                        lambda cfg=None, root=None: False)
    assert tools._windows_unsandboxed_notice(cfg, None) != ""
    monkeypatch.setattr(tools.sandbox, "windows_sandbox_active",
                        lambda cfg=None, root=None: True)
    assert tools._windows_unsandboxed_notice(cfg, None) == ""


# --------------------------------------------------------------------------- #
# write_session scrubbing                                                     #
# --------------------------------------------------------------------------- #

def test_write_session_scrubs_secrets(tmp_path):
    task = "fix pypi-" + "A" * 40
    reply = "use token ghp_" + "B" * 40
    path = workspace.write_session(
        tmp_path, task, ["read x"], reply, [], None, when="20260101-000000")
    text = path.read_text(encoding="utf-8")
    assert "pypi-" not in text
    assert "ghp_" not in text
    assert "[REDACTED" in text or "REDACTED" in text


# --------------------------------------------------------------------------- #
# tokenizer consolidation: every site delegates to proc.split_command         #
# --------------------------------------------------------------------------- #

def test_tokenizer_sites_delegate_to_proc(monkeypatch):
    # tools._split_command, processes._argv, mcp/lsp/runner/hooks/testsel
    # all route through proc.split_command.
    assert tools._split_command("a b") == ["a", "b"]
    assert processes._argv("a b") == ["a", "b"]
    from pedacito import hooks, lsp, mcp, runner, testsel  # noqa: E402
    assert mcp._split_command("a b") == ["a", "b"]
    assert lsp._split("a b") == ["a", "b"]
    assert runner._split_command("a b") == ["a", "b"]
    assert testsel._argv("a b") == ["a", "b"]
    assert hooks._argv("a b", {}) == ["a", "b"]
