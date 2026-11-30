"""WP-5305: standardized, shareable `pdc debug-report`.

Covers the multi-layer redactor, symlink/junction containment, the offline
deterministic export, the schema-constrained 4B diagnosis pass and its graceful
fallbacks, and the CLI end-to-end paths.
"""
from __future__ import annotations

import getpass
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy, cli  # noqa: E402
from pedacito.config import Config  # noqa: E402

SECTIONS = (
    "## Environment & Config",
    "## Failure Timeline",
    "## Classified Findings",
    "## Suspected Harness vs. Environment Causes",
    "## Redacted Evidence Excerpts",
)


def _write_event_log(root: Path, records: list[dict],
                     name: str = "20260101-000000-1.jsonl") -> Path:
    d = root / ".pedacito" / "events"
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text("".join(json.dumps(rec) + "\n" for rec in records),
                    encoding="utf-8")
    return path


def _ev(kind: str, seq: int, **fields) -> dict:
    return {"t": float(seq), "kind": kind, "session_id": "s1", "seq": seq,
            **fields}


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    _write_event_log(root, [
        _ev("gate_error", 1, gate="syntax", file="a.py"),
        _ev("exit", 2, code=1),
    ])
    (root / ".pedacito" / "log.txt").write_text(
        "start\nERROR: token sk-" + "a" * 30 + " in a.py\n"
        "WARNING: retrying\nall done\n",
        encoding="utf-8")
    (root / "PLAN.md").write_text(
        "# Plan\n- [x] done task\n- [!] failed task\n- [ ] open task\n",
        encoding="utf-8")
    return root


def _link_dir(target: Path, link: Path) -> bool:
    """Create a directory symlink, or a Windows junction as a fallback."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        if os.name != "nt":
            return False
    try:
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


class _Client:
    """A minimal chat client: returns a fixed reply or raises."""

    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self.calls: list[dict] = []

    def chat(self, messages, max_tokens, json_schema=None, stream=False):
        self.calls.append({"messages": messages, "max_tokens": max_tokens,
                           "json_schema": json_schema, "stream": stream})
        if self.error is not None:
            raise self.error
        return self.reply


# --------------------------------------------------------------- redaction --

def test_redacts_provider_tokens_and_auth_headers():
    sk = "sk-" + "a" * 40
    ghp = "ghp_" + "b" * 36
    raw = (f"key {sk}\n"
           f"token {ghp}\n"
           "Authorization: Bearer abcdef123456789\n"
           "Proxy-Authorization: Basic dXNlcjpwYXNz\n"
           "x-api-key: 0123456789abcdef0123\n"
           "Cookie: session=deadbeefcafebabe\n")
    out = autopsy.redact_debug_text(raw)
    assert sk not in out
    assert ghp not in out
    assert "abcdef123456789" not in out
    assert "dXNlcjpwYXNz" not in out
    assert "0123456789abcdef0123" not in out
    assert "deadbeefcafebabe" not in out
    assert "Authorization: <REDACTED>" in out
    assert "x-api-key: <REDACTED>" in out
    assert "Cookie: <REDACTED>" in out


@pytest.mark.parametrize("path", [
    r"C:\Users\alice\projects\secret.txt",
    "C:/Users/alice/projects/secret.txt",
    "/home/alice/dev/app.py",
    "/Users/alice/Library/Application Support/app.db",
])
def test_redacts_home_paths_across_platforms(path):
    out = autopsy.redact_debug_text(path)
    assert "alice" not in out
    assert "<HOME>" in out


def test_redacts_os_username_and_counts_stats():
    name = getpass.getuser()
    stats: dict[str, int] = {}
    out = autopsy.redact_debug_text(
        f"connected as {name} on this machine", stats=stats)
    assert name not in out
    assert "<USER>" in out
    assert stats.get("usernames", 0) >= 1
    assert stats.get("headers", 0) == 0


# ------------------------------------------------- containment / symlinks --

def test_escaping_pedacito_symlink_is_skipped(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "log.txt").write_text("OUTSIDE_SECRET_LOG\n", encoding="utf-8")
    sessions = outside / "sessions"
    sessions.mkdir()
    (sessions / "20260101-000000.md").write_text(
        "**Task:** OUTSIDE_SECRET_SESSION\n", encoding="utf-8")
    root = tmp_path / "project"
    root.mkdir()
    if not _link_dir(outside, root / ".pedacito"):
        pytest.skip("directory symlinks/junctions are not available here")

    packet = autopsy.collect_debug_packet(root)
    blob = json.dumps(asdict(packet))
    assert packet.log_tail == ()
    assert packet.recent_sessions == ()
    assert "OUTSIDE_SECRET" not in blob


def test_out_path_refuses_escaping_pedacito_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "project"
    root.mkdir()
    if not _link_dir(outside, root / ".pedacito"):
        pytest.skip("directory symlinks/junctions are not available here")

    code = cli.main(["debug-report", str(root), "--no-model",
                     "--out", ".pedacito/report.md"])
    assert code == 2
    assert not (outside / "report.md").exists()


# --------------------------------------------------------- offline export --

def test_offline_export_has_all_five_sections(tmp_path):
    root = _project(tmp_path)
    packet = autopsy.collect_debug_packet(root)
    report = autopsy.synthesize_debug_report(packet, use_model=False)
    assert report.model_status == "skipped"
    assert report.schema == autopsy.DEBUG_REPORT_SCHEMA
    for heading in SECTIONS:
        assert heading in report.markdown
    assert "format_error" in report.markdown
    assert "sk-" + "a" * 30 not in report.markdown


def test_model_failure_falls_back_without_crashing(tmp_path):
    root = _project(tmp_path)
    packet = autopsy.collect_debug_packet(root)
    client = _Client(error=RuntimeError("server offline"))
    report = autopsy.synthesize_debug_report(packet, client=client)
    assert report.model_status == "fallback"
    for heading in SECTIONS:
        assert heading in report.markdown


# ---------------------------------------------------------- model diagnosis --

def _valid_reply() -> str:
    return json.dumps({
        "findings": [{
            "category": "Harness Bug",
            "summary": "A syntax gate rejected the edit.",
            "citation": "autopsy:format_error",
            "evidence": "gate=syntax file=a.py",
        }, {
            "category": "Project Code Defect",
            "summary": "The edited source did not parse.",
            "citation": "log:2",
            "evidence": "ERROR in a.py",
        }],
        "suspected_cause_bucket": "Project Code Defect",
        "next_actions": ["run the failing test scope", "fix the syntax"],
    })


def test_mocked_model_findings_are_validated_and_cited(tmp_path):
    root = _project(tmp_path)
    packet = autopsy.collect_debug_packet(root)
    client = _Client(reply=_valid_reply())
    report = autopsy.synthesize_debug_report(packet, client=client)
    assert report.model_status == "ok"
    assert [f.category for f in report.findings] == [
        "Harness Bug", "Project Code Defect"]
    assert report.findings[0].citation == "autopsy:format_error"
    assert "Project Code Defect" in report.markdown
    assert client.calls and client.calls[0]["json_schema"] == \
        autopsy.DEBUG_DIAGNOSIS_SCHEMA
    assert client.calls[0]["stream"] is False


@pytest.mark.parametrize("reply", [
    "{not valid json at all",
    "",
    json.dumps({
        "findings": [{
            "category": "Not A Real Category",
            "summary": "x",
            "citation": "log:1",
            "evidence": "y",
        }],
        "suspected_cause_bucket": "Unverified",
        "next_actions": [],
    }),
])
def test_invalid_model_output_falls_back(tmp_path, reply):
    root = _project(tmp_path)
    packet = autopsy.collect_debug_packet(root)
    report = autopsy.synthesize_debug_report(packet, client=_Client(reply=reply))
    assert report.model_status == "fallback"
    assert all(f.category in autopsy.DEBUG_CATEGORIES
               for f in report.findings)
    for heading in SECTIONS:
        assert heading in report.markdown


def test_every_collected_string_is_redacted(tmp_path):
    root = _project(tmp_path)
    secret = "sk-" + "c" * 40
    home = r"C:\Users\alice\secret" if os.name == "nt" else "/home/alice/secret"
    (root / ".pedacito" / "tool_stats.json").write_text(json.dumps({
        "tasks": 3,
        "uses": {"run": 2, "note": f"{secret} {home}"},
    }), encoding="utf-8")
    (root / ".pedacito" / "micro_facts.json").write_text(json.dumps({
        "facts": [{"fact_id": "f1", "text": f"works at {home} with {secret}"}],
    }), encoding="utf-8")
    sessions = root / ".pedacito" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "20260101-010101.md").write_text(
        f"**Task:** debug {home} {secret}\n- applied `a.py`\n",
        encoding="utf-8")
    reports = root / ".pedacito" / "prompt_reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "pr-20260101-010101-abcd1234.json").write_text(json.dumps({
        "run_id": "pr-20260101-010101-abcd1234",
        "model": f"model {secret}",
        "schema_actions": ["read", secret],
        "sections": [{"name": "x", "token_count": 7}],
        "saved_at": 1.0,
    }), encoding="utf-8")

    packet = autopsy.collect_debug_packet(root)
    blob = json.dumps(asdict(packet))
    assert secret not in blob
    assert "alice" not in blob
    assert "<HOME>" in blob or "<PROJECT>" in blob


# ------------------------------------------------------------------- CLI ----

def test_cli_debug_report_no_model_json(tmp_path, capsys):
    root = _project(tmp_path)
    assert cli.main(["debug-report", str(root), "--no-model", "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["schema"] == autopsy.DEBUG_REPORT_SCHEMA
    assert body["packet"]["schema"] == autopsy.DEBUG_REPORT_SCHEMA
    assert body["model_status"] == "skipped"
    for heading in SECTIONS:
        assert heading in body["markdown"]


def test_cli_debug_report_out_markdown(tmp_path):
    root = _project(tmp_path)
    target = root / "debug-report.md"
    assert cli.main(["debug-report", str(root), "--no-model",
                     "--out", str(target)]) == 0
    text = target.read_text(encoding="utf-8")
    for heading in SECTIONS:
        assert heading in text


def test_cli_debug_report_out_json_and_suffix_rules(tmp_path):
    root = _project(tmp_path)
    target = root / "debug-report.json"
    assert cli.main(["debug-report", str(root), "--no-model", "--json",
                     "--out", str(target)]) == 0
    body = json.loads(target.read_text(encoding="utf-8"))
    assert body["schema"] == autopsy.DEBUG_REPORT_SCHEMA
    assert cli.main(["debug-report", str(root), "--no-model",
                     "--out", str(root / "report.txt")]) == 2
    assert cli.main(["debug-report", str(root), "--no-model",
                     "--out", "../escape.md"]) == 2


def test_probe_toolchain_is_argv_only_with_two_second_timeout(monkeypatch):
    calls: list[tuple[list[str], dict]] = []

    class _Result:
        returncode = 0
        stdout = "tool 1.0\n"
        stderr = ""

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return _Result()

    monkeypatch.setattr(autopsy.subprocess, "run", fake_run)
    versions = autopsy.probe_toolchain()
    assert set(versions) == {"python", "git", "node", "npm", "playwright"}
    assert versions["git"] == "tool 1.0"
    assert len(calls) == 5
    for argv, kwargs in calls:
        assert isinstance(argv, list) and argv
        assert kwargs["shell"] is False
        assert kwargs["timeout"] == 2


def test_packet_fields_cover_required_contract(tmp_path):
    root = _project(tmp_path)
    packet = autopsy.collect_debug_packet(root, Config(), run_id="last")
    payload = asdict(packet)
    for name in ("schema", "generated_at", "pedacito_version", "run_id",
                 "autopsy", "environment", "capabilities", "log_tail",
                 "plan_progress", "recent_sessions", "prompt_reports",
                 "tool_stats", "micro_facts", "redaction_stats"):
        assert name in payload
    assert packet.plan_progress["total"] == 3
    assert packet.plan_progress["done"] == 1
    assert packet.plan_progress["failed"] == 1
    assert packet.plan_progress["open"] == 1
    assert isinstance(packet.redaction_stats, dict)
    assert all(isinstance(v, int) for v in packet.redaction_stats.values())


# ------------------------------------------------- WP-5309: polish fixes ----

def test_fallback_reason_is_recorded_redacted_and_rendered(tmp_path):
    root = _project(tmp_path)
    packet = autopsy.collect_debug_packet(root)
    secret = "sk-" + "d" * 40
    error = RuntimeError(f"authorization failed for {secret}")
    report = autopsy.synthesize_debug_report(packet, client=_Client(error=error))
    assert report.model_status == "fallback"
    assert report.model_fallback_reason
    assert report.model_fallback_reason.startswith("RuntimeError:")
    assert secret not in report.model_fallback_reason
    assert secret not in report.markdown
    assert len(report.model_fallback_reason) <= 160
    assert "- Fallback reason: " in report.markdown
    assert report.model_fallback_reason in report.markdown
    payload = autopsy.debug_report_payload(report)
    assert payload["model_fallback_reason"] == report.model_fallback_reason


def test_schema_mismatch_reason_is_named(tmp_path):
    root = _project(tmp_path)
    packet = autopsy.collect_debug_packet(root)
    report = autopsy.synthesize_debug_report(
        packet, client=_Client(reply="{not valid json"))
    assert report.model_status == "fallback"
    assert report.model_fallback_reason == (
        "model reply did not match diagnosis schema")
    assert "- Fallback reason: model reply did not match diagnosis schema" \
        in report.markdown


def test_provider_falls_back_to_the_base_url_host(tmp_path):
    root = _project(tmp_path)
    cfg = Config()
    cfg.provider = ""
    cfg.base_url = "http://127.0.0.1:1234/v1"
    packet = autopsy.collect_debug_packet(root, cfg)
    assert packet.capabilities["provider"] == "127.0.0.1"
    report = autopsy.synthesize_debug_report(packet, use_model=False)
    assert "Provider: (unset)" not in report.markdown
    assert "Provider: 127.0.0.1" in report.markdown


def test_budget_stop_is_a_capability_config_mismatch(tmp_path):
    root = _project(tmp_path)
    _write_event_log(root, [
        _ev("task_budget", 1, phase="gather"),
        _ev("exit", 2, code=1),
    ])
    packet = autopsy.collect_debug_packet(root)
    assert packet.autopsy["category"] == "budget_stop"
    report = autopsy.synthesize_debug_report(packet, use_model=False)
    buckets = {finding.category for finding in report.findings}
    assert "Capability/Config Mismatch" in buckets
    assert "Environment Blocker" not in {
        finding.category for finding in report.findings
        if finding.citation == "autopsy:budget_stop"}


def test_verification_retired_log_line_surfaces_environment_blocker(tmp_path):
    root = _project(tmp_path)
    log = root / ".pedacito" / "log.txt"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(
            "2026-01-01 12:00:00 WARN verification check retired "
            "(environment blocker): no browser driver installed\n")
    packet = autopsy.collect_debug_packet(root)
    assert any("verification check retired (environment blocker):" in line
               for line in packet.log_tail)
    report = autopsy.synthesize_debug_report(packet, use_model=False)
    cited = [finding for finding in report.findings
             if finding.category == "Environment Blocker"
             and finding.citation.startswith("log:")]
    assert cited
    assert "environment blocker" in cited[0].evidence.lower()


def test_recent_session_extracts_the_current_task_title(tmp_path):
    root = _project(tmp_path)
    sessions = root / ".pedacito" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "20260101-000000.md").write_text(
        "# 20260101-000000\n\n"
        "**Task:** ORIGINAL USER GOAL (background -- the CURRENT TASK below "
        "is the step to do now; every constraint in the goal still binds "
        "it):\n"
        "Build a small game\n\n"
        "CURRENT TASK\n"
        "[specialty: coding] Add sound effects\n\n"
        "## Lookups\n\n- none\n",
        encoding="utf-8")
    packet = autopsy.collect_debug_packet(root)
    assert packet.recent_sessions
    task = packet.recent_sessions[0]["task"]
    assert task == "[specialty: coding] Add sound effects"
    assert "ORIGINAL USER GOAL" not in task


def test_log_tail_strips_interface_contract_dumps(tmp_path):
    root = _project(tmp_path)
    (root / ".pedacito" / "log.txt").write_text(
        "[PROJECT INTERFACE CONTRACTS - DO NOT BREAK SIGNATURES]\n"
        "ERROR: def build(a, b) -> int\n"
        "many signature lines that are not run evidence\n"
        "[END INTERFACE CONTRACTS]\n"
        "Earlier notes predate these writes; their line numbers changed.\n"
        "ORIGINAL USER GOAL (background -- the CURRENT TASK below is the "
        "step to do now)\n"
        "2026-01-01 12:00:00 WARN the real timestamped log line\n",
        encoding="utf-8")
    packet = autopsy.collect_debug_packet(root)
    blob = "\n".join(packet.log_tail)
    assert "[PROJECT INTERFACE CONTRACTS" not in blob
    assert "[END INTERFACE CONTRACTS]" not in blob
    assert "many signature lines" not in blob
    assert "Earlier notes predate" not in blob
    assert "ORIGINAL USER GOAL" not in blob
    assert "the real timestamped log line" in blob
