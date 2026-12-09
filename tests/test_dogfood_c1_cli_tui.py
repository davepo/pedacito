"""Dogfood C1 regressions: goal existence checks, /status routing, /btw
reasoning leaks and the interleaved `move` tool.

Deterministic: no model calls, no network, no timing-sensitive assertions.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import config as config_mod
from pedacito import diagnostics, goal_loop, testsel
from pedacito.btw import ask_btw
from pedacito.cli.cmd_run import _cmd_goal
from pedacito.config import Config
from pedacito.interleaved import build_tool_schemas, run_interleaved
from pedacito.tui import TuiSession
from test_interleaved import ScriptedTools, make_agent, tool_msgs


class FakeBtwClient:
    def __init__(self, reply):
        self.reply = reply

    def chat(self, messages, max_tokens, **kwargs):
        return self.reply

    def timing_record(self):
        return SimpleNamespace(prompt_tokens=0, completion_tokens=0)


def _session(tmp_path: Path, cfg: Config | None = None) -> TuiSession:
    return TuiSession(tmp_path, cfg or Config(), headless=True,
                      stdout=io.StringIO(), width=120, height=30, lang="en")


# ------------------------------------------------------------------ F-10 ---

def test_goal_absolute_missing_path_is_not_green(tmp_path):
    missing = tmp_path / "does-not-exist.txt"
    met, reason = goal_loop.verify_goal_paths(
        tmp_path, f"the file {missing} exists")
    assert met is False
    assert str(missing) in reason and "does not exist" in reason


def test_goal_absolute_existing_path_is_green(tmp_path):
    present = tmp_path / "present.txt"
    present.write_text("here\n", encoding="utf-8")
    met, reason = goal_loop.verify_goal_paths(
        tmp_path, f"the file {present} exists")
    assert met is True and reason == ""


def test_goal_gates_are_red_for_a_declarative_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "run_changed",
                        lambda *a, **k: (True, ""))
    monkeypatch.setattr(testsel, "run_impacted",
                        lambda *a, **k: (True, "", "no test command detected"))
    missing = tmp_path / "missing.txt"
    spec = goal_loop.GoalSpec(
        condition=f"the file {missing} exists", max_iterations=1,
        use_scout_verifier=False)
    green, report, _fingerprint = goal_loop._run_deterministic_gates(
        tmp_path, config_mod.Config(), None, spec, [])
    assert green is False
    assert "does not exist" in report


# Windows CI used to fail here: `str(tmp_path / "missing.txt")` is
# `C:\Users\...\missing.txt`, which the POSIX-only extractor never matched, so
# the gate looked green. These use literal Windows paths so the regression is
# caught on every platform, not only on windows-latest.
_WINDOWS_MISSING = [
    r"C:\Users\runneradmin\AppData\Local\Temp\pedacito-missing\missing.txt",
    "C:/Users/runneradmin/AppData/Local/Temp/pedacito-missing/missing.txt",
]


def test_goal_path_extractor_reads_each_path_flavour():
    tokens = goal_loop.extract_goal_paths(
        r"write src/app.js, C:\Users\me\proj\report.txt and "
        "C:/Users/me/proj/data.csv, then check /tmp/out/log.txt")
    assert tokens == [
        "src/app.js",
        r"C:\Users\me\proj\report.txt",
        "C:/Users/me/proj/data.csv",
        "/tmp/out/log.txt",
    ]


def test_goal_path_extractor_ignores_urls_and_unrelated_colons():
    assert goal_loop.extract_goal_paths(
        "see https://example.com/docs/readme.txt") == []
    # A colon that is not a drive letter must not start a path token.
    assert goal_loop.extract_goal_paths(
        "retry: 3 times, then write src/a.py") == ["src/a.py"]


@pytest.mark.parametrize("missing", _WINDOWS_MISSING)
def test_goal_windows_absolute_missing_path_is_not_green(tmp_path, missing):
    met, reason = goal_loop.verify_goal_paths(
        tmp_path, f"the file {missing} exists")
    assert met is False
    assert missing in reason and "does not exist" in reason


@pytest.mark.parametrize("missing", _WINDOWS_MISSING)
def test_goal_gates_are_red_for_a_windows_style_missing_file(
        tmp_path, monkeypatch, missing):
    monkeypatch.setattr(diagnostics, "run_changed", lambda *a, **k: (True, ""))
    monkeypatch.setattr(testsel, "run_impacted",
                        lambda *a, **k: (True, "", "no test command detected"))
    spec = goal_loop.GoalSpec(
        condition=f"the file {missing} exists", max_iterations=1,
        use_scout_verifier=False)
    green, report, _fingerprint = goal_loop._run_deterministic_gates(
        tmp_path, config_mod.Config(), None, spec, [])
    assert green is False
    assert missing in report and "does not exist" in report


def test_goal_relative_backslash_path_resolves_under_root(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.js").write_text("x()\n", encoding="utf-8")
    met, reason = goal_loop.verify_goal_paths(tmp_path, r"fix src\app.js")
    assert met is True and reason == ""


def test_cmd_goal_reports_the_missing_file_reason(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "does-not-exist.txt"
    iteration = goal_loop.GoalIteration(
        iteration=1, task_ok=False, deterministic_green=False,
        verifier_met=None, verifier_reason="",
        changed_files=(), cost_usd=0.0, elapsed_s=0.0,
        gate_report=f"path: {missing}: does not exist")
    result = goal_loop.GoalResult(
        met=False, stop_reason="max_iterations", iterations=(iteration,))

    monkeypatch.setattr(goal_loop, "run_goal_loop",
                        lambda *a, **k: result)
    args = SimpleNamespace(
        condition=f"the file {missing} exists", verify="",
        max_iterations=1, max_cost=0.0, max_minutes=1.0,
        no_verifier=True, json=False)
    code = _cmd_goal(args, config_mod.Config(), None, None, tmp_path)
    err = capsys.readouterr().err
    assert code == 1
    assert "gates red" in err and "does not exist" in err
    assert "gates green" not in err


# ------------------------------------------------------------------ F-09 ---

def test_status_with_prompt_shows_route_specialty_confidence_backend_cpu(
        tmp_path):
    session = _session(tmp_path)
    try:
        session.handle_line(
            "/status Agrega una tecla de silencio en el HUD")
        text = "\n".join(line for _kind, line in session.transcript)
        assert "no routing decision yet" not in text
        assert "route task" in text
        assert "specialty" in text
        assert "confidence 0.80" in text
        assert "backend heuristic" in text
        assert "0.0 ms" in text
    finally:
        session.close()


def test_status_with_read_only_prompt_keeps_the_deterministic_route(tmp_path):
    session = _session(tmp_path)
    try:
        session.handle_line(
            "/status Explica cómo funciona el sistema de oleadas")
        text = "\n".join(line for _kind, line in session.transcript)
        assert "route ask" in text
        assert "backend deterministic" in text
        assert "confidence 1.00" in text
    finally:
        session.close()


def test_status_without_a_prompt_keeps_the_existing_no_decision_view(tmp_path):
    session = _session(tmp_path)
    try:
        session.handle_line("/status")
        text = "\n".join(line for _kind, line in session.transcript)
        assert "no routing decision yet" in text
    finally:
        session.close()


# ------------------------------------------------------------------ F-12 ---

def test_btw_strips_think_blocks_before_returning_the_answer():
    client = FakeBtwClient(
        "<think>Let's provide a slightly more complete sentence... "
        "No, keep it shorter...</think>Use the save button.")
    ans = ask_btw(None, config_mod.Config(), "what should I do?",
                  client=client)
    assert ans.ok is True
    assert ans.answer == "Use the save button."
    assert "think>" not in ans.answer
    assert "slightly more complete" not in ans.answer


def test_btw_strips_harmony_and_unclosed_reasoning_channels():
    harmony = FakeBtwClient(
        "<|channel|>analysis<|message|>hidden<|end|>"
        "<|channel|>final<|message|>Visible answer")
    ans = ask_btw(None, config_mod.Config(), "q", client=harmony)
    assert ans.answer == "Visible answer"

    unclosed = FakeBtwClient("<think>still thinking")
    ans = ask_btw(None, config_mod.Config(), "q", client=unclosed)
    assert ans.answer == ""


# ------------------------------------------------------------------ F-15 ---

def test_interleaved_move_tool_is_dispatched_not_unknown(tmp_path):
    client = ScriptedTools([
        [("move", {"file": "pricing.py", "to": "src/pricing.py"})],
        [("finish", {"summary": "moved"})],
    ])
    root, agent = make_agent(tmp_path, client)
    res = run_interleaved(agent, "move pricing.py to src/pricing.py",
                          apply=False)
    out = tool_msgs(res, "move")[0]
    assert "unknown tool" not in out
    assert "MOVED pricing.py -> src/pricing.py" in out
    assert "pricing.py" in res.changed_files
    assert "src/pricing.py" in res.changed_files
    # A dry run stages the move in the overlay, never on disk.
    assert (root / "pricing.py").exists()
    assert not (root / "src" / "pricing.py").exists()


def test_interleaved_advertises_move_when_writes_are_enabled():
    schemas = build_tool_schemas(Config(allow_write=True), apply=True)
    names = [row["function"]["name"] for row in schemas]
    assert "move" in names
    parameters = next(row["function"]["parameters"] for row in schemas
                      if row["function"]["name"] == "move")
    assert parameters["required"] == ["file", "to"]
