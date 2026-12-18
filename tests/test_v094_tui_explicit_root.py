"""R02: explicit TUI workspaces must not inherit an ancestor's state."""
from __future__ import annotations

import pytest

from pedacito import cli, config, index, tui


def test_explicit_workspace_contains_config_history_and_index(tmp_path, monkeypatch):
    state = tmp_path / ".pedacito"
    state.mkdir()
    (state / "config.toml").write_text("invalid = [", encoding="utf-8")
    history = state / "tui_history"
    history.write_text("/ancestor\n", encoding="utf-8")
    (tmp_path / "outside.py").write_text("outside = True\n", encoding="utf-8")
    project = tmp_path / "standalone"
    project.mkdir()
    (project / "app.py").write_text("value = 1\n", encoding="utf-8")
    assert index.infer_root([str(project)]) == tmp_path.resolve()

    def exercise_session(session):
        assert session.cfg._root == str(project.resolve())
        assert session.command_history == []
        session.command_history.append("/status")
        session._ensure_backend()
        return 0

    monkeypatch.setattr(config, "auto_fit", lambda *a, **kw: None)
    monkeypatch.setattr(tui.TuiSession, "_run_headless", exercise_session)
    assert cli.main(["tui", str(project), "--headless"]) == 0

    assert history.read_text(encoding="utf-8") == "/ancestor\n"
    assert (project / ".pedacito" / "tui_history").read_text(encoding="utf-8") == "/status\n"
    assert not (state / "index.db").exists()
    idx = index.Index.load(project)
    assert idx is not None
    assert "app.py" in idx.files
    assert "outside.py" not in idx.files


@pytest.mark.parametrize(("args", "expected"), [
    ([], ".."),
    (["."], "."),
    (["nested"], "nested"),
    (["nested", "--root", "."], "."),
    (["--root", "."], "."),
])
def test_tui_root_precedence(tmp_path, monkeypatch, args, expected):
    (tmp_path / ".pedacito").mkdir()
    cwd = tmp_path / "workspace"
    (cwd / "nested").mkdir(parents=True)
    monkeypatch.chdir(cwd)
    roots = []

    def capture(root, cfg, **kwargs):
        roots.append((root, cfg._root))
        return 0

    monkeypatch.setattr(tui, "run_tui", capture)
    assert cli.main(["tui", *args, "--headless", "--no-apply"]) == 0
    target = (cwd / expected).resolve()
    assert roots == [(target, str(target))]
