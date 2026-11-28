"""WP-4205A: redacted session export, `pdc context` and `pdc history`."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, export, sessions  # noqa: E402

SECRET = "ghp_1a2B3c4D5e6F7g8H9i0J1k2L3m4N5o6P7q8R"
LOG = f"""# 20260101-120000

**Task:** fix login <script>alert('x')</script> with token {SECRET}

## Lookups

- read `app.py`
- grep `token`

## Response

Use the token {SECRET} and see [docs](https://example.com/x).

## Edits

- applied `app.py`: changed login
- FAILED `notes.md`: could not apply
"""


def _write_log(root: Path, name: str = "20260101-120000.md", text: str = LOG) -> Path:
    d = sessions.session_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("def login():\n    return True\n", encoding="utf-8")
    _write_log(root)
    return root


def test_scrub_masks_secret_and_leaves_plain_text_alone():
    stats: dict = {}
    out = export.scrub(f"token {SECRET} and hello", stats)
    assert SECRET not in out
    assert "hello" in out
    assert stats.get("redacted", 0) + stats.get("masked", 0) >= 1


@pytest.mark.parametrize("fmt", ["md", "json", "html"])
def test_every_format_is_redacted(project, fmt):
    body, meta = export.export_session(project, "last", fmt=fmt)
    assert SECRET not in body
    assert meta["format"] == fmt
    assert meta["path"] is None


def test_json_is_structured_and_scrubbed(project):
    body, _ = export.export_session(project, "last", fmt="json")
    doc = json.loads(body)
    assert doc["schema"] == export.SCHEMA
    assert doc["lookups"] == ["read `app.py`", "grep `token`"]
    assert doc["edits"][0] == {"status": "applied", "file": "app.py",
                               "message": "changed login"}
    assert doc["edits"][1]["status"] == "FAILED"
    assert SECRET not in doc["task"]


def test_html_is_self_contained_and_escaped(project):
    body, _ = export.export_session(project, "last", fmt="html")
    assert "<script" not in body.lower()
    assert "&lt;script&gt;" in body
    assert not re.search(r"(src|href)\s*=\s*['\"]?https?:", body, re.I)
    assert "url(" not in body and "@import" not in body
    assert "Content-Security-Policy" in body


def test_md_is_the_redacted_log(project):
    body, _ = export.export_session(project, "last", fmt="md")
    assert body.startswith("# 20260101-120000")
    assert "## Lookups" in body


def test_unknown_format_and_missing_session_are_refused(project):
    with pytest.raises(export.ExportError):
        export.export_session(project, "last", fmt="pdf")
    with pytest.raises(export.ExportError):
        export.export_session(project, "nope-123")


def test_last_is_the_newest_log(project):
    _write_log(project, "20260202-090000.md",
               "# 20260202-090000\n\n**Task:** newer\n")
    body, meta = export.export_session(project, "last", fmt="md")
    assert meta["session"] == "20260202-090000.md"
    assert "newer" in body


def test_out_file_inside_project_is_written(project):
    body, meta = export.export_session(project, "last", fmt="html",
                                       out_path=Path("out") / "session.html")
    written = (project / "out" / "session.html").read_text(encoding="utf-8")
    assert written == body
    assert meta["path"] == "out/session.html"
    assert SECRET not in written


@pytest.mark.parametrize("target", ["../escape.md", "sub/../../escape.md"])
def test_out_path_traversal_is_refused(project, target):
    with pytest.raises(export.ExportError):
        export.export_session(project, "last", fmt="md", out_path=Path(target))
    assert not (project.parent / "escape.md").exists()


def test_out_path_to_sensitive_file_is_refused(project):
    with pytest.raises(export.ExportError):
        export.export_session(project, "last", fmt="md", out_path=Path(".env"))
    assert not (project / ".env").exists()


def test_out_path_into_pedacito_state_is_refused(project):
    with pytest.raises(export.ExportError):
        export.export_session(project, "last", fmt="md",
                              out_path=Path(".pedacito") / "x.md")


def test_timeline_and_totals_are_redacted(project):
    events_dir = project / ".pedacito" / "events"
    events_dir.mkdir(parents=True)
    rec = {"t": 1.0, "kind": "call", "site": "gather", "prompt_tokens": 120,
           "completion_tokens": 30, "cost": 0.0012,
           "model": f"model-{SECRET}"}
    (events_dir / "a.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    totals = sessions.usage_totals(project)
    assert totals["calls"] == 1
    assert totals["prompt_tokens"] == 120
    assert totals["completion_tokens"] == 30
    assert totals["cost"] == pytest.approx(0.0012)
    assert all(SECRET not in m for m in totals["models"])

    rows = sessions.timeline(project)
    assert rows and rows[0]["kind"] == "session"
    assert all(SECRET not in str(v) for r in rows for v in r.values())


def test_timeline_search_and_limit(project):
    _write_log(project, "20260202-090000.md",
               "# 20260202-090000\n\n**Task:** rename widget\n")
    rows = sessions.timeline(project, limit=1)
    assert len(rows) == 1 and rows[0]["time"].startswith("20260202")
    found = sessions.timeline(project, query="widget")
    assert [r["id"] for r in found] == ["20260202-090000.md"]
    assert sessions.timeline(project, query="no-such-thing") == []


def test_context_is_offline_and_reports_sections(project, capsys, monkeypatch):
    from pedacito import llm

    def _forbidden(*a, **k):
        raise AssertionError("pdc context must not contact a model")

    monkeypatch.setattr(llm, "LLMClient", _forbidden)
    rc = cli.main(["context", str(project), "--task", "fix the login", "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["prompt_profile"] in ("standard", "lean")
    assert report["map"]["tier"]
    assert "tokens_total" in report
    assert report["project"] == project.as_posix()


def test_history_cli_renders_timeline_and_totals(project, capsys):
    rc = cli.main(["history", str(project), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["timeline"][0]["kind"] == "session"
    assert set(payload["totals"]) >= {"calls", "prompt_tokens", "cost"}
    assert SECRET not in json.dumps(payload)


def test_text_output_for_context_and_history(project, capsys):
    assert cli.main(["context", str(project)]) == 0
    text = capsys.readouterr().out
    assert "Prompt profile:" in text and "Map tier:" in text
    assert "Skills: pass --task" in text
    assert cli.main(["history", str(project), "--search", "login"]) == 0
    text = capsys.readouterr().out
    assert "20260101-120000.md" in text and "LLM usage: 0 call(s)" in text
    assert SECRET not in text


def test_export_cli_prints_redacted_html(project, capsys):
    rc = cli.main(["export", "last", str(project), "--format", "html"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "<!doctype html>" in out
    assert SECRET not in out


def test_export_cli_out_flag_writes_file(project, capsys):
    rc = cli.main(["export", "last", str(project), "--format", "json",
                   "--out", "dump.json"])
    assert rc == 0
    doc = json.loads((project / "dump.json").read_text(encoding="utf-8"))
    assert doc["schema"] == export.SCHEMA


def test_new_subcommands_are_registered_and_have_how_cards():
    from pedacito import how_index
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert {"export", "context", "history"} <= set(sub.choices)
    cards = {c["name"] for c in how_index.CLI_COMMANDS}
    assert {"export", "context", "history"} <= cards


def test_tui_exposes_export_slash_command():
    from pedacito import tui
    assert "/export" in tui._SLASH_COMMANDS
