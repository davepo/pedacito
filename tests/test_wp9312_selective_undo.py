"""WP-9312: selective `pedacito undo` preserves unrelated external edits."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, cli  # noqa: E402


def _setup_agent_run(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text("app before\n", encoding="utf-8")
    checkpoints.ensure_baseline(root, "baseline")
    (root / "app.py").write_text("app after\n", encoding="utf-8")
    (root / "created.py").write_text("created by agent\n", encoding="utf-8")
    return checkpoints.create_checkpoint(root, "the run")


def test_selective_undo_restores_agent_files_and_preserves_external(tmp_path):
    root = tmp_path / "proj"
    _setup_agent_run(root)
    unrelated_bytes = b"user external edit\n"
    (root / "unrelated.py").write_bytes(unrelated_bytes)

    refused = checkpoints.undo_last_run(root)
    assert refused["ok"] is False
    assert refused.get("clobber") is True
    assert "--selective" in refused.get("hint", "")
    assert (root / "app.py").read_text(encoding="utf-8") == "app after\n"
    assert (root / "created.py").exists()
    assert (root / "unrelated.py").read_bytes() == unrelated_bytes

    result = checkpoints.undo_last_run(root, selective=True)
    assert result["ok"] is True
    assert result["selective"] is True
    assert result["preserved_external"] == ["unrelated.py"]
    assert (root / "app.py").read_text(encoding="utf-8") == "app before\n"
    assert not (root / "created.py").exists()
    assert (root / "unrelated.py").read_bytes() == unrelated_bytes


def test_cli_undo_selective_flag_preserves_external(tmp_path, capsys):
    root = tmp_path / "proj"
    _setup_agent_run(root)
    unrelated_bytes = b"user external edit\n"
    (root / "unrelated.py").write_bytes(unrelated_bytes)

    code = cli.main(["undo", "--root", str(root), "--selective"])
    assert code == 0
    err = capsys.readouterr().err
    assert "preserved external" in err
    assert "unrelated.py" in err
    assert (root / "app.py").read_text(encoding="utf-8") == "app before\n"
    assert not (root / "created.py").exists()
    assert (root / "unrelated.py").read_bytes() == unrelated_bytes


def test_selective_undo_refuses_own_drift_unless_forced(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("before\n", encoding="utf-8")
    checkpoints.ensure_baseline(root, "baseline")
    (root / "app.py").write_text("agent\n", encoding="utf-8")
    checkpoints.create_checkpoint(root, "the run")
    (root / "app.py").write_text("manual\n", encoding="utf-8")

    refused = checkpoints.undo_last_run(root, selective=True)
    assert refused["ok"] is False
    assert refused.get("clobber") is True
    assert "app.py" in refused.get("detail", "")
    assert (root / "app.py").read_text(encoding="utf-8") == "manual\n"

    forced = checkpoints.undo_last_run(root, force=True, selective=True)
    assert forced["ok"] is True
    assert (root / "app.py").read_text(encoding="utf-8") == "before\n"


@pytest.mark.skipif(not shutil.which("git"), reason="git required")
def test_selective_undo_still_refuses_moved_git_head(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    git = ["git"]
    subprocess.run([*git, "init", "-q"], cwd=str(root), check=True,
                   capture_output=True, text=True, encoding="utf-8")
    subprocess.run([*git, "config", "user.email", "a@b.c"], cwd=str(root),
                   check=True, capture_output=True, text=True, encoding="utf-8")
    subprocess.run([*git, "config", "user.name", "test"], cwd=str(root),
                   check=True, capture_output=True, text=True, encoding="utf-8")
    (root / "app.py").write_text("a1\n", encoding="utf-8")
    subprocess.run([*git, "add", "app.py"], cwd=str(root), check=True,
                   capture_output=True, text=True, encoding="utf-8")
    subprocess.run([*git, "commit", "-qm", "init"], cwd=str(root), check=True,
                   capture_output=True, text=True, encoding="utf-8")

    checkpoints.create_checkpoint(root, "before")
    (root / "app.py").write_text("a2\n", encoding="utf-8")
    checkpoints.create_checkpoint(root, "the run")
    subprocess.run([*git, "add", "app.py"], cwd=str(root), check=True,
                   capture_output=True, text=True, encoding="utf-8")
    subprocess.run([*git, "commit", "-qm", "later"], cwd=str(root), check=True,
                   capture_output=True, text=True, encoding="utf-8")

    result = checkpoints.undo_last_run(root, selective=True)
    assert result["ok"] is False
    assert result.get("clobber") is True
    assert result.get("git_head_moved") is True
    assert (root / "app.py").read_text(encoding="utf-8") == "a2\n"
