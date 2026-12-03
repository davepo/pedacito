from __future__ import annotations

import json
import io
from pathlib import Path

from pedacito import packages, pkg_manifest, skills
from pedacito.cli.parser import _normalize_package_alias, build_parser
from pedacito.cli.dispatch import _main
from pedacito.config.schema import Config
from pedacito.tui.session import TuiSession


def _skill(path: Path, name: str, body: str, triggers: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: test skill\n"
        f"triggers: {triggers}\n---\n{body}\n",
        encoding="utf-8")


def test_skill_doctor_reports_tokens_usage_and_bloat(tmp_path):
    root = tmp_path
    _skill(root / ".pedacito" / "skills" / "large.md", "large",
           "x" * 2600, "test, pytest")
    skills.record_skill_triggers(root, ["large"])

    report = skills.skill_doctor(root)
    row = next(item for item in report.entries if item.name == "large")
    assert row.scope == "project"
    assert row.tokens > 600
    assert row.trigger_count == 1
    assert row.last_triggered_at.endswith("Z")
    assert "high_token_cost (>600)" in row.warnings
    assert report.total_tokens >= row.tokens
    assert json.loads((root / ".pedacito" / skills.SKILL_STATS_FILE).read_text(encoding="utf-8"))["large"]["trigger_count"] == 1


def test_skills_doctor_cli_json_and_tui_command(tmp_path, capsys):
    _skill(tmp_path / ".pedacito" / "skills" / "quick.md",
           "quick", "use a narrow test", "pytest")
    assert _main(["skills", "doctor", "--root", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert any(row["name"] == "quick" for row in payload["entries"])

    session = TuiSession(tmp_path, Config(), headless=True, stdout=io.StringIO())
    try:
        session.handle_line("/skill-doctor")
        transcript = "\n".join(line for _kind, line in session.transcript)
        assert "Skill doctor:" in transcript
        assert "quick [project]" in transcript
    finally:
        session.close()


def test_select_and_load_record_skill_trigger(tmp_path):
    _skill(tmp_path / ".pedacito" / "skills" / "one.md",
           "one", "check the tests", "pytest")
    skills.select_skills(tmp_path, "please run pytest")
    skills.load(tmp_path, None, "one")
    data = json.loads((tmp_path / ".pedacito" / skills.SKILL_STATS_FILE).read_text(encoding="utf-8"))
    assert data["one"]["trigger_count"] == 2


def test_skill_stats_cap_and_malformed_trigger_counts(tmp_path):
    path = tmp_path / ".pedacito" / skills.SKILL_STATS_FILE
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        f"old-{i}": {"trigger_count": "not-an-int", "last_triggered_at": f"2020-01-{i % 28 + 1:02d}T00:00:00Z"}
        for i in range(skills.MAX_SKILL_STATS_ENTRIES + 1)
    }), encoding="utf-8")
    skills.record_skill_triggers(tmp_path, ["new"])
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data) == skills.MAX_SKILL_STATS_ENTRIES
    assert data["new"]["trigger_count"] == 1
    assert skills._safe_trigger_count("malformed") == 0


def test_package_eval_offline_and_cli_aliases(tmp_path, capsys):
    package = tmp_path / "sample"
    package.mkdir()
    (package / pkg_manifest.MANIFEST_FILENAME).write_text(
        'schema_version = 1\nname = "sample"\nversion = "1.0.0"\n'
        'kind = "skill"\ncapabilities = ["prompts"]\n',
        encoding="utf-8")
    _skill(package / "skills" / "review.md",
           "review", "review the change", "review, inspect")
    report = packages.eval_package(str(package))
    assert report.mode == "offline"
    assert report.package_name == "sample"
    assert report.package_prompt_tokens > report.baseline_prompt_tokens
    assert report.trigger_hits == report.trigger_total == 2
    assert report.verdict == "pass"
    assert _main(["pkg", "eval", str(package), "--offline", "--json"]) == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["package_name"] == "sample"

    parser = build_parser()
    args = parser.parse_args(["pkg", "eval", str(package), "--offline", "--json"])
    assert args.cmd == "pkg"
    assert args.action == "eval"
    assert args.offline is True
    alias_args = parser.parse_args(_normalize_package_alias(
        ["package", "eval", str(package), "--offline", "--json"]))
    assert alias_args.cmd == "pkg" and alias_args.action == "eval"


def test_invalid_package_eval_fails_without_raising(tmp_path):
    report = packages.eval_package(str(tmp_path / "missing"))
    assert report.verdict == "fail"
    assert "manifest" in report.notes[0]
