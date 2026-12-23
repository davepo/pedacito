"""WP-5207c: v0.5.2 dogfood Batch C CLI UX regressions.

Covers BUG-001 (`models list` is a valid alias for `models show`), BUG-005
(`tree` shows legacy `.pedacito/sessions/*.md` logs and checkpoints before the
SessionStore database exists) and BUG-015 (`export --fmt` is a valid alias for
`--format`).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, cli, sessions  # noqa: E402

LOG = """# 20260101-120000

**Task:** add login helper

## Lookups

- read `app.py`

## Response

Done.

## Edits

- applied `app.py`: changed login
- FAILED `web.py`: no match
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _write(root / "app.py", "def login():\n    return True\n")
    return root


def _session_log(root: Path, name: str, task: str) -> None:
    _write(sessions.session_dir(root) / name,
           LOG.replace("add login helper", task))


# ------------------------------------------------------------------ BUG-001 --
def test_models_list_is_accepted_and_dispatches_like_show(monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(["models", "list"])
    assert args.cmd == "models"
    assert args.action == "list"

    seen: list[str] = []
    from pedacito.cli import dispatch
    dispatch._load_runtime()
    with monkeypatch.context() as patch:
        patch.setitem(
            vars(cli), "_cmd_models_show",
            lambda parsed: (seen.append(parsed.action), 0)[1])
        assert cli.main(["models", "list"]) == 0
    dispatch._sync_runtime_overrides()
    assert seen == ["list"]
    assert "invalid choice" not in capsys.readouterr().err


def test_models_list_keeps_show_and_other_actions():
    parser = cli.build_parser()
    assert parser.parse_args(["models"]).action == "show"
    assert parser.parse_args(["models", "show"]).action == "show"
    assert parser.parse_args(["models", "scan"]).action == "scan"
    models_help = parser._subparsers._group_actions[0].choices[
        "models"].format_help()
    assert "list" in models_help


# ------------------------------------------------------------------ BUG-005 --
def test_tree_lists_legacy_session_logs_before_sessionstore(tmp_path, capsys):
    project = _project(tmp_path)
    _session_log(project, "20260101-120000.md", "first legacy task")
    _session_log(project, "20260102-030405.md", "second legacy task")
    checkpoints.create_checkpoint(project, "scaffold")

    assert not (project / ".pedacito" / "sessions.db").exists()
    assert cli.main(["tree", str(project)]) == 0
    captured = capsys.readouterr()

    assert "no sessions recorded yet" not in captured.err.lower()
    assert "20260101-120000.md" in captured.out
    assert "20260102-030405.md" in captured.out
    assert "first legacy task" in captured.out
    assert "second legacy task" in captured.out
    assert "branching history starts" in captured.out.lower()
    assert "checkpoint" in captured.out.lower()


def test_tree_json_fallback_adds_legacy_sessions_and_checkpoints(
        tmp_path, capsys):
    project = _project(tmp_path)
    _session_log(project, "20260101-120000.md", "first legacy task")
    _session_log(project, "20260102-030405.md", "second legacy task")
    checkpoints.create_checkpoint(project, "scaffold")
    checkpoints.create_checkpoint(project, "second step")

    assert cli.main(["tree", str(project), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    # The SessionStore shape stays stable; the legacy keys are additive.
    assert payload["sessions"] == []
    assert payload["count"] == 0
    assert payload["session_id"] == ""
    assert payload["tree"] == ""
    assert payload["checkpoints"] == 2
    files = [row["file"] for row in payload["legacy_sessions"]]
    assert files == ["20260102-030405.md", "20260101-120000.md"]
    assert payload["legacy_sessions"][0]["task"] == "second legacy task"
    assert payload["legacy_sessions"][0]["time"] == "20260102-030405"
    assert "2 edit(s)" in payload["legacy_sessions"][0]["detail"]


def test_tree_json_keeps_sessionstore_shape_without_legacy_key(
        tmp_path, capsys):
    from pedacito import session_store

    project = _project(tmp_path)
    with session_store.SessionStore(project) as store:
        rec = store.create_session(mode="ask", title="real session")
        store.append_turn(rec.session_id, role="user", content="hello")

    assert cli.main(["tree", str(project), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["session_id"] == rec.session_id
    assert payload["count"] == 1
    assert payload["sessions"][0]["title"] == "real session"
    assert rec.session_id in payload["tree"]
    assert "legacy_sessions" not in payload


def test_tree_without_any_history_keeps_the_empty_message(tmp_path, capsys):
    project = _project(tmp_path)
    assert cli.main(["tree", str(project)]) == 0
    assert "no sessions recorded yet" in capsys.readouterr().err.lower()


def test_tree_legacy_fallback_is_localized_in_spanish(tmp_path, capsys):
    project = _project(tmp_path)
    _session_log(project, "20260101-120000.md", "tarea heredada")

    assert cli.main(["--lang", "es", "tree", str(project)]) == 0
    out = capsys.readouterr().out

    assert "historial" in out.lower()
    assert "puntos de control" not in out.lower()  # no checkpoints recorded
    assert "No SessionStore history yet" not in out
    assert "tarea heredada" in out


# ------------------------------------------------------------------ BUG-015 --
def test_export_fmt_alias_parses_and_exports_json(tmp_path, capsys):
    project = _project(tmp_path)
    _session_log(project, "20260101-120000.md", "add login helper")

    assert cli.build_parser().parse_args(
        ["export", "last", ".", "--fmt", "html"]).format == "html"

    assert cli.main(["export", "last", str(project), "--fmt", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session"] == "20260101-120000.md"
    assert "add login helper" in json.dumps(payload)


def test_export_format_long_option_still_works(tmp_path, capsys):
    project = _project(tmp_path)
    _session_log(project, "20260101-120000.md", "add login helper")

    assert cli.main(["export", "last", str(project), "--format", "md"]) == 0
    body = capsys.readouterr().out
    assert "add login helper" in body
    assert not body.lstrip().startswith("{")
