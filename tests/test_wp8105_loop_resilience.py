"""WP-8105: agent-loop resilience, continuation and scaffolding.

These are deterministic unit tests: no network and no real model. They pin
the behaviours that made long runs abort or loop: chunked writes, partial
payload continuation, empty-answer recovery, protocol normalization, turn
isolation, already-applied repairs, vertical-slice planning, one wall-clock
budget and event-log retention.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config, events, plan, scaffold, session_ctx, spec, tools
from pedacito import index as index_mod
from pedacito import interleaved
from pedacito import loop
from pedacito.chunker import chunk_source
from pedacito.config import Config
from pedacito.config.budgets import resolve_execution_mode
from pedacito.gui import jobs
from pedacito.index import Index
from pedacito.llm import BudgetExhausted, LLMClient
from pedacito.loop import answer as answer_mod
from pedacito.loop import gather as gather_mod


def _index(tmp_path: Path) -> Index:
    files = {"app.py": "def helper(value):\n    return value + 1\n"}
    chunks = []
    for rel, src in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
        chunks.extend(chunk_source(rel, src, 60))
    return Index(tmp_path, chunks)


# ---------------------------------------------------------------- writes ----
def test_oversized_write_is_applied_as_harness_chunks(tmp_path):
    idx = _index(tmp_path)
    cfg = Config()
    cfg.allow_write = True
    cfg.max_write_lines = 3
    content = "\n".join(f"line_{i} = {i}" for i in range(8))

    obs = tools.dispatch(idx, cfg, {
        "action": "write", "file": "generated.py", "content": content})

    assert "Chunked write" in obs
    assert "minify" in obs
    assert (tmp_path / "generated.py").read_text(
        encoding="utf-8") == content + "\n"


def test_write_budget_and_schema_replace_the_6000_char_force_close():
    assert tools.STEP_SCHEMA["properties"]["content"]["maxLength"] == 8000
    assert config.PRESETS["large"]["max_write_lines"] >= 300
    assert "minify" in tools.STEP_SCHEMA["properties"]["content"]["description"]


def test_chunk_write_content_preserves_every_line():
    text = "a\nb\nc\nd\ne\n"
    chunks = tools.chunk_write_content(text, 2)
    assert len(chunks) == 3
    assert "".join(chunks) == text


def test_chunked_rewrite_of_an_existing_file_is_not_syntax_gated(tmp_path):
    idx = _index(tmp_path)
    (tmp_path / "existing.py").write_text(
        "def ok():\n    return 1\n", encoding="utf-8")
    cfg = Config()
    cfg.allow_write = True
    cfg.max_write_lines = 2
    content = "def ok():\n    total = 0\n    for i in range(3):\n" \
              "        total += i\n    return total\n"

    obs = tools.dispatch(idx, cfg, {
        "action": "write", "file": "existing.py", "content": content})
    assert "Chunked write" in obs
    assert (tmp_path / "existing.py").read_text(
        encoding="utf-8") == content


# ------------------------------------------------------- payload continuation -
class _CutThenSuffixClient:
    """First a write whose content was cut; then its suffix."""

    stream_truncated = False

    def __init__(self):
        self.calls = 0
        self.step_truncated = False
        self.truncated_field = ""

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.calls += 1
        if self.calls == 1:
            self.step_truncated = True
            self.truncated_field = "content"
            return {"action": "write", "file": "long.py",
                    "content": "one = 1\ntwo = 2\n",
                    "reasoning": "start"}
        self.step_truncated = False
        self.truncated_field = ""
        if self.calls == 2:
            return {"action": "write", "file": "long.py",
                    "content": "three = 3\n", "reasoning": "suffix"}
        return {"action": "done", "file": "", "content": "",
                "reasoning": "enough"}

    def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
        return ""


def test_cut_content_is_preserved_for_a_suffix_not_discarded(tmp_path):
    idx = _index(tmp_path)
    cfg = Config()
    cfg.log_sessions = False
    cfg.allow_write = True
    cut = _CutThenSuffixClient()

    from pedacito.agent import Agent
    agent = Agent(idx, cut, cfg)
    agent.gather("write long.py", verbose=False)

    # The first turn preserved the partial content instead of executing it;
    # the suffix was joined before dispatch and the whole body landed.
    assert any("partial `content` preserved" in s for s in agent.steps_log)
    assert (tmp_path / "long.py").read_text(encoding="utf-8") == (
        "one = 1\ntwo = 2\nthree = 3\n")


def test_identical_payload_cut_stops_after_one_repeat(tmp_path):
    idx = _index(tmp_path)
    cfg = Config()
    cfg.log_sessions = False

    class RepeatCut:
        stream_truncated = False
        step_truncated = True
        truncated_field = "content"

        def chat_json(self, messages, schema, max_tokens=0, **kw):
            return {"action": "write", "file": "x.py",
                    "content": "same partial\n", "reasoning": "again"}

        def chat(self, messages, max_tokens, schema=None, stream=False, **kw):
            return ""

    from pedacito.agent import Agent
    agent = Agent(idx, RepeatCut(), cfg)
    agent.gather("write x.py", verbose=False)
    # First cut preserves; the identical second cut ends the phase rather
    # than re-asking forever.
    assert sum("partial `content` preserved" in s for s in agent.steps_log) == 2
    assert not any(s.strip().startswith("done") for s in agent.steps_log)


# ------------------------------------------------------ empty answer recovery -
def test_empty_length_answer_retries_expanded_with_edit_block_only():
    emitted = []
    rebuilt = {}

    cfg = Config()
    cfg.max_tokens_answer = 1000

    class Client:
        last_finish_reason = "length"
        last_reasoning_chars = 4200

    class Agent:
        def __init__(self):
            self.cfg = cfg
            self.client = Client()

        def _emit(self, kind, **fields):
            emitted.append((kind, fields))

        def _answer_rebuild(self, task, gathered, stream, brief, max_tokens,
                            images=None):
            rebuilt.update(brief=brief, max_tokens=max_tokens)
            return "EDIT BLOCK"

    out = answer_mod.recover_empty_answer(
        Agent(), "fix it", "", True, "BRIEF", 1000, None, "")

    assert out == "EDIT BLOCK"
    assert rebuilt["max_tokens"] > 1000
    assert "edit block now" in rebuilt["brief"].lower()
    assert any(kind == "reasoning_only" for kind, _fields in emitted)


def test_edit_generation_asks_thinking_off_for_always_thinking_models():
    always = SimpleNamespace(cfg=SimpleNamespace(model="gpt-oss-120b"))
    normal = SimpleNamespace(cfg=SimpleNamespace(model="qwen2.5-coder-7b"))
    assert answer_mod.edit_generation_thinking_off(always) == {
        "disable_thinking": True}
    assert answer_mod.edit_generation_thinking_off(normal) == {}


# ------------------------------------------------------ protocol normalization
def test_grammar_arguments_wrapper_is_normalized():
    wrapped = {"arguments": {"action": "read", "file": "app.py"}}
    step, err = interleaved.normalize_arguments_wrapper(wrapped)
    assert err == ""
    assert step == {"action": "read", "file": "app.py"}
    calls = interleaved.parse_text_tool_calls(json.dumps(wrapped),
                                             frozenset({"read"}))
    assert calls and calls[0].name == "read" and calls[0].arguments["file"] == "app.py"


def test_unnamed_arguments_wrapper_gets_an_actionable_error():
    wrapped = {"arguments": {"file": "app.py"}}
    _step, err = interleaved.normalize_arguments_wrapper(wrapped)
    assert "without a tool name" in err
    assert "action" in err
    assert interleaved.arguments_wrapper_error(json.dumps(wrapped)) == err


def test_code_shaped_prose_is_detected_on_the_first_turn():
    assert interleaved._code_shaped_prose("```python\ndef f():\n    pass\n```")
    assert interleaved._code_shaped_prose(
        "def f():\n    return 1\n\ndef g():\n    return 2\n")
    assert not interleaved._code_shaped_prose(
        "I read the file and the bug is the missing guard.")


def test_grammar_only_card_prefers_two_phase_in_auto_mode():
    cfg = SimpleNamespace(
        execution_mode="auto",
        _card={"choices": {"tool_mode": "grammar"},
               "measured": {"tool_choice_native": 0.1}})
    assert resolve_execution_mode(cfg) == "two_phase"


# -------------------------------------------------------------- NEED / ask --
def test_unresolved_need_is_never_returned_as_an_ask_answer():
    replies = iter(["NEED missing.py:1-2", "NEED missing.py:1-2"])
    emitted = []

    class Cfg:
        max_rehydration_rounds = 0
        allow_write = False

    agent = SimpleNamespace(
        cfg=Cfg(), rehydration_rounds=0,
        _emit=lambda kind, **fields: emitted.append((kind, fields)))

    out = gather_mod.chat_needs(agent, lambda msgs: next(replies), [])
    assert "NEED missing.py" not in out
    assert "could not fetch" in out
    assert any(kind == "rehydrate" for kind, _fields in emitted)


# -------------------------------------------------------------- turn isolation
def test_cancelled_and_partial_transcript_rows_are_excluded():
    rows = [
        {"role": "user", "text": "do the thing"},
        {"role": "system", "text": "Stopped by user.", "kind": "cancelled"},
        {"role": "stream", "text": "half an ans"},
        {"role": "assistant", "text": "partial", "partial": True},
        {"role": "assistant", "text": "complete answer"},
    ]
    kept = jobs.model_transcript_snapshot(rows)
    assert [m["text"] for m in kept] == [
        "do the thing", "complete answer"]


# --------------------------------------------------------- already applied ---
def test_already_applied_repair_is_treated_as_success(tmp_path):
    (tmp_path / "a.py").write_text("new value\n", encoding="utf-8")
    agent = SimpleNamespace(index=SimpleNamespace(root=tmp_path))
    block = SimpleNamespace(file="a.py", search="old value",
                            replace="new value", delete=False,
                            lines=None, symbol="")
    assert answer_mod.block_already_applied(agent, block)
    failure = SimpleNamespace(ok=False, file="a.py")
    assert answer_mod.failure_already_applied(
        agent, "--- FILE: a.py\n<<<<<<< SEARCH\nold value\n=======\n"
                "new value\n>>>>>>> REPLACE\n", failure)


def test_optional_unrequested_file_is_skipped_after_one_failure():
    assert answer_mod.task_names_file("fix app.py", "app.py")
    assert not answer_mod.task_names_file("fix app.py", "extra_notes.py")


# ------------------------------------------------------- vertical scaffolding -
def test_explicit_spec_file_list_is_honoured_and_ordered():
    text = "Build `core.py`, `main.py` and `test_core.py`."
    explicit = scaffold._explicit_spec_files(text)
    assert explicit == ["core.py", "main.py", "test_core.py"]
    ordered = scaffold._vertical_order(
        [scaffold.PlannedFile("extra.py"),
         scaffold.PlannedFile("main.py"),
         scaffold.PlannedFile("core.py")], explicit)
    assert [f.path for f in ordered[:2]] == ["core.py", "main.py"]


def test_inferred_modules_are_capped_but_explicit_files_survive(tmp_path):
    cfg = Config()
    cfg.max_new_files = 60
    raw = {"project_name": "Many", "summary": "many files",
           "files": [{"path": f"m{i}.py", "purpose": "module"}
                     for i in range(30)]}

    class Client:
        def chat_json(self, messages, schema, max_tokens=0, **kw):
            return raw

        def chat(self, messages, **kw):
            return ""

    p = scaffold.build_plan(scaffold.Spec("a project with `keep.py`."),
                            Client(), cfg, tmp_path, verbose=False)
    paths = [f.path for f in p.files]
    assert "keep.py" in paths
    assert len([x for x in paths if x.startswith("m")]) <= \
        scaffold.MAX_INFERRED_MODULES


def test_completed_files_are_skipped_by_the_task_planner(tmp_path):
    (tmp_path / "done.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "todo.py").write_text(
        "def work():\n    raise NotImplementedError\n", encoding="utf-8")
    p = scaffold.Plan("p", "s", [
        scaffold.PlannedFile("done.py", "done"),
        scaffold.PlannedFile("todo.py", "todo"),
    ], spec=scaffold.Spec("p"))
    cfg = Config()
    cfg.log_sessions = False
    idx = index_mod.build([str(tmp_path)], cfg, client=None, summarise=False,
                          root=tmp_path, verbose=False)
    tasks = scaffold.plan_tasks(p, idx=idx)
    assert tasks == ["Implement todo.py -- todo"]


def test_throw_not_implemented_stubs_do_not_lock_contracts(tmp_path):
    (tmp_path / "stub.py").write_text(
        "def unfinished():\n    raise NotImplementedError\n", encoding="utf-8")
    (tmp_path / "real.py").write_text(
        "def ready(x):\n    return x\n", encoding="utf-8")
    contracts = spec.extract_project_contracts(tmp_path)
    assert "ready" in contracts
    assert "unfinished" not in contracts


def test_package_json_manifest_name_and_description_are_clean():
    long_name = "A Very Long Project " + "x" * 300
    long_summary = " ".join(["word"] * 100)
    data = json.loads(scaffold.starter_package_json(long_name, long_summary))
    assert len(data["name"]) <= 214
    assert len(data["description"]) <= 200
    assert data["description"] == data["description"].strip()
    assert not data["description"].endswith(" ")


# --------------------------------------------------------------- planning ----
def test_single_sentence_is_not_split_on_commas():
    task = ("Update app.py to add a menu, and add scoring, and fix "
            "collisions, and update tests.")
    assert plan.requirement_titles(task) == []


def test_planner_generated_titles_skip_the_bundle_warning(tmp_path, capsys):
    p = tmp_path / "PLAN.md"
    loop.write_plan(p, "goal", ["Fix the parser and update the docs"],
                    generated=True)
    loop._lint_plan_titles(tmp_path, p)
    assert "bundles" not in capsys.readouterr().err


# --------------------------------------------------------------- budgets -----
def test_max_task_seconds_is_the_resolved_budget_when_minutes_is_absent():
    cfg = Config()
    cfg.max_task_seconds = 5
    deadline, seconds = loop.resolve_wall_clock_deadline(cfg, 0,
                                                         now=1000.0)
    assert seconds == 5.0
    assert deadline == 1005.0


def test_remaining_budget_timeout_is_a_budget_exhausted_error():
    client = object.__new__(LLMClient)
    client.cfg = SimpleNamespace(timeout=60, base_url="http://localhost")
    client._emit_event = lambda *a, **k: None
    err = client._timeout_error(5.0)
    assert isinstance(err, BudgetExhausted)
    assert str(err).startswith("budget_exhausted:")
    assert "did not answer" not in str(err).lower()


def test_grace_period_is_available_to_finish_in_flight_work():
    cfg = Config()
    cfg.budget_grace_seconds = 8
    cfg._run_budget = session_ctx.RunBudget(
        deadline_monotonic=time.monotonic() - 1,
        grace_seconds=cfg.budget_grace_seconds)
    assert cfg._run_budget.remaining_seconds() == 0
    assert cfg._run_budget.remaining_with_grace() >= 5


# --------------------------------------------------------------- events ------
def test_current_day_event_files_survive_prune(tmp_path):
    d = tmp_path / ".pedacito" / "events"
    d.mkdir(parents=True)
    today = datetime.now().strftime("%Y%m%d")
    current = d / f"{today}-120000-1.jsonl"
    todays_other = d / f"{today}-090000-2.jsonl"
    old1 = d / "20200101-090000-3.jsonl"
    old2 = d / "20200102-090000-4.jsonl"
    for p in (current, todays_other, old1, old2):
        p.write_text("{}\n", encoding="utf-8")

    events.prune(tmp_path, keep=3, current=current)

    assert current.exists()
    assert todays_other.exists()      # same session/day, never rotated away
    assert old1.exists() or old2.exists()   # one old file retained by keep
    assert not (old1.exists() and old2.exists())
