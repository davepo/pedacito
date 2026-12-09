"""R-405: dogfood round 4 misc fixes.

Pins four findings so a regression stays traceable:

* H5 -- the `how` synthesis gate accepts Markdown/translated headings instead
  of discarding a valid DeepSeek three-section answer.
* M2 -- `pdc ask --task-file prompt.md` no longer needs a positional path.
* M3 -- an allowlist refusal on the OPTIONAL coverage follow-up is a non-fatal
  skip when the primary batch already landed its edits.
* L2 -- `call` event records carry the resolved `thinking_level`.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli  # noqa: E402
from pedacito import events as events_mod  # noqa: E402
from pedacito import how  # noqa: E402
from pedacito import llm as llm_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.edits import Result  # noqa: E402
from pedacito.loop import answer as answer_mod  # noqa: E402


# --------------------------------------------------------------------------- #
# H5 -- valid heading variants pass the how synthesis gate
# --------------------------------------------------------------------------- #

SYNTH_ANSWERS = {
    "markdown-headings": (
        "## In the GUI\nOpen Settings.\n\n"
        "## In the Terminal (CLI)\nRun `pedacito models scan`.\n\n"
        "## Relevant Settings (`config.toml`)\n`model`."
    ),
    "bold-headings": (
        "**In the GUI**\nOpen Settings.\n\n"
        "**In the Terminal (CLI)**\nRun `pedacito models scan`.\n\n"
        "**Relevant Settings (`config.toml`)**\n`model`."
    ),
    "spanish-headings": (
        "### En la GUI\nAbre ⚙ Ajustes.\n\n"
        "### En la terminal (CLI)\nEjecuta `pedacito models scan`.\n\n"
        "### Ajustes relevantes (`config.toml`)\n`model`."
    ),
    "own-structured-headings": (
        "### What to configure\nPick the model id.\n\n"
        "### Step by step\n1. Open the app.\n2. Save.\n\n"
        "### Notes\nThe default is fine."
    ),
}


class _SynthClient:
    def __init__(self, answer: str):
        self.answer = answer
        self.calls: list[dict] = []

    def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        return self.answer


@pytest.mark.parametrize("style", sorted(SYNTH_ANSWERS))
def test_h5_how_accepts_valid_heading_variants(style):
    cfg = Config()
    answer = SYNTH_ANSWERS[style]
    result = how.answer_structured(
        "how do I import models?", cfg=cfg, use_model=True,
        client=_SynthClient(answer))
    assert result["used_model"] is True
    assert result["mode"] == "model"
    assert result["model_error"] == ""
    assert result["answer"] == answer


def test_h5_how_still_rejects_unstructured_prose():
    cfg = Config()
    result = how.answer_structured(
        "how do I import models?", cfg=cfg, use_model=True,
        client=_SynthClient("Open the application and run it."))
    assert result["used_model"] is False
    assert result["mode"] == "deterministic"
    assert result["answer"] == result["reference_answer"]
    assert "three-section format" in result["model_error"]


# --------------------------------------------------------------------------- #
# M2 -- ask --task-file does not require a positional path
# --------------------------------------------------------------------------- #

def test_m2_ask_task_file_parses_without_a_positional_path(tmp_path):
    task_file = tmp_path / "prompt.md"
    task_file.write_text("create tests/audio.test.js", encoding="utf-8")
    args = cli.build_parser().parse_args(
        ["ask", "--task-file", str(task_file)])
    assert args.cmd == "ask"
    assert args.task_file == str(task_file)
    # An omitted project target defaults to the current directory; `_main`
    # still resolves it against `--root` when one is given (R2-BUG-02).
    assert args.paths == ["."]


def test_m2_ask_explicit_paths_are_preserved(tmp_path):
    task_file = tmp_path / "prompt.md"
    task_file.write_text("create tests/audio.test.js", encoding="utf-8")
    args = cli.build_parser().parse_args(
        ["ask", "--task-file", str(task_file), "src"])
    assert args.paths == ["src"]


# --------------------------------------------------------------------------- #
# M3 -- an allowlist refusal on the optional coverage follow-up is non-fatal
# --------------------------------------------------------------------------- #

class _CoverageAgent:
    def __init__(self, more_results):
        self.cfg = SimpleNamespace(max_task_seconds=0, _task_mutations=[])
        self.index = SimpleNamespace(root=Path("."))
        self.more_results = more_results
        self.emitted: list[tuple[str, dict]] = []

    def _task_budget_exceeded(self, phase):
        return False

    def _coverage_intents(self, seeds):
        return [{"file": "src/audio.js", "symbol": "", "intended_change": ""}]

    def apply_edit_intents(self, task, gathered, intents, **kwargs):
        return self.more_results, "Symbol-anchored incremental edits:\n[x]", []

    def _emit(self, kind, **fields):
        self.emitted.append((kind, fields))


def _stub_coverage(monkeypatch, seeds):
    verify = __import__("pedacito.verify", fromlist=["verify"])
    monkeypatch.setattr(verify, "clean_task_for_coverage", lambda task: task)
    monkeypatch.setattr(verify, "gather_edit_evidence", lambda *a, **k: [])
    monkeypatch.setattr(verify, "check_coverage", lambda *a, **k: [])
    monkeypatch.setattr(verify, "coverage_seeds", lambda *a, **k: list(seeds))
    monkeypatch.setattr(verify, "merge_unmet", lambda found, unmet: found)
    monkeypatch.setattr(verify, "unmet_requirements", lambda *a, **k: [])
    monkeypatch.setattr(verify, "dedupe_findings", lambda findings: findings)


def test_m3_primary_success_survives_an_allowlist_refused_followup(
        monkeypatch):
    seeds = [SimpleNamespace(text="add audio filters")]
    _stub_coverage(monkeypatch, seeds)
    refusal = Result(
        False, "src/audio.js",
        "refused: task forbids modifying existing files (src/audio.js)")
    agent = _CoverageAgent([refusal])
    primary = [Result(True, "tests/audio.test.js", "applied")]

    results, reply, findings = answer_mod.coverage_pass(
        agent, "Create tests/audio.test.js. Do not modify any existing file.",
        "", primary, "created the test", [])

    assert results == primary
    assert reply == "created the test"
    assert findings == []
    assert any(kind == "coverage_followup_skipped"
               for kind, _fields in agent.emitted)


def test_m3_refused_followup_still_fails_without_primary_success(
        monkeypatch):
    seeds = [SimpleNamespace(text="add audio filters")]
    _stub_coverage(monkeypatch, seeds)
    refusal = Result(
        False, "src/audio.js",
        "blocked by the write allowlist (auto_allowlist): this run has not "
        "read `src/audio.js`")
    agent = _CoverageAgent([refusal])
    primary = [Result(False, "tests/audio.test.js", "write failed")]

    results, _reply, _findings = answer_mod.coverage_pass(
        agent, "Create tests/audio.test.js.", "", primary, "failed", [])

    assert len(results) == 2
    assert results[-1] is refusal


def test_m3_genuine_followup_failure_is_not_swallowed(monkeypatch):
    seeds = [SimpleNamespace(text="add audio filters")]
    _stub_coverage(monkeypatch, seeds)
    bad_hunk = Result(False, "src/audio.js", "search text does not match")
    agent = _CoverageAgent([bad_hunk])
    primary = [Result(True, "tests/audio.test.js", "applied")]

    results, _reply, _findings = answer_mod.coverage_pass(
        agent, "Create tests/audio.test.js.", "", primary, "created", [])

    assert len(results) == 2
    assert results[-1] is bad_hunk


# --------------------------------------------------------------------------- #
# L2 -- call events carry the resolved thinking level
# --------------------------------------------------------------------------- #

def test_l2_call_event_records_the_resolved_thinking_level(tmp_path):
    cfg = Config()
    cfg.thinking_level = "high"
    cfg.max_thinking_level = "high"
    client = llm_mod.LLMClient(cfg)
    log = events_mod.EventLog(tmp_path, enabled=True)
    events_mod.attach(client, log)

    rec = client._account({"prompt_tokens": 10, "completion_tokens": 5},
                          None, 1.0, 0)

    assert rec["thinking_level"] == "high"
    calls = [
        json.loads(line)
        for path in (tmp_path / ".pedacito" / "events").glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("kind") == "call"
    ]
    assert calls and calls[-1]["thinking_level"] == "high"


def test_l2_per_call_disable_thinking_is_audited():
    cfg = Config()
    client = llm_mod.LLMClient(cfg)
    client._call_disable_thinking = True
    rec = client._account({"prompt_tokens": 1, "completion_tokens": 1},
                          None, 0.1, 0)
    assert rec["thinking_level"] == "off"

    events_mod.begin_run()
    try:
        events_mod.note_call(rec)
    finally:
        summary = events_mod.end_run()
    assert summary["thinking_level"] == "off"
