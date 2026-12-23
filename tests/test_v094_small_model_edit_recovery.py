"""WP-D (v0.9.4): bounded small-model edit recovery on both loop paths.

Deterministic transcript replays cover:
* malformed write steps in gather and malformed/prose-only incremental hunks;
* bounded, target-specific correction prompts;
* re-reading the current target before retrying an already-landed mutation;
* concrete verification failures (F821 / NameError, unreachable duplicate
  returns) fed into repair;
* executable CLI behavior validation when the task asks for CLI behavior;
* distinct two-phase and interleaved paths with their existing call /
  no-progress ceilings preserved.
"""
from __future__ import annotations

import ast
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from a1_support import make_project

from pedacito import index as index_mod
from pedacito import interleaved
from pedacito import loop as loop_mod
from pedacito.agent import Agent
from pedacito.config import Config


class SeqAnswer:
    """Scripted answer-phase model; each chat() reply may be a callable."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[list[dict]] = []
        self.stream_truncated = False
        self.stats = {}

    def chat(self, messages, max_tokens, **kw):
        self.calls.append([dict(m) for m in messages])
        reply = self.replies.pop(0) if self.replies else ""
        return reply(messages, self) if callable(reply) else reply

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        return {"reasoning": "r", "action": "done"}


class SeqGather:
    """Scripted gather-phase model replying with one step JSON per call."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls: list[list[dict]] = []
        self.stream_truncated = False
        self.step_truncated = False
        self.truncated_field = ""

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        self.calls.append([dict(m) for m in messages])
        return self.steps.pop(0) if self.steps else {"action": "done"}

    def chat(self, messages, max_tokens, **kw):
        return ""


class ScriptedInterleaved:
    """Native tool-channel double recording every request."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests: list[list] = []
        self.stats = {
            "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0,
            "cache_write_tokens": 0, "seconds": 0.0, "cost": 0.0,
            "by_site": {},
        }

    def chat_tools(self, messages, tools, max_tokens, **kw):
        self.requests.append(copy.deepcopy(messages))
        step = self.steps.pop(0) if self.steps else [
            ("finish", {"summary": "done"})]
        if isinstance(step, dict):
            return {"content": step.get("content", ""),
                    "usage": {"completion_tokens": 20}, "tool_calls": []}
        return {
            "content": "",
            "usage": {"completion_tokens": 20},
            "tool_calls": [
                {"id": f"call_{len(self.requests)}_{i}",
                 "type": "function",
                 "function": {"name": name,
                              "arguments": json.dumps(args)}}
                for i, (name, args) in enumerate(step)
            ],
        }


def _hunk(rel: str, symbol: str, body: str) -> str:
    head = f"--- FILE: {rel}"
    if symbol:
        head += f" SYMBOL {symbol}"
    return (f"{head}\n<<<<<<< SEARCH\n=======\n{body}\n"
            ">>>>>>> REPLACE\n")


def _two_file_agent(tmp_path, replies, *, cart_body="    return sum(items)\n",
                    **cfg_kw):
    root, idx, cfg = make_project(tmp_path, allow_write=True, **cfg_kw)
    (root / "cart.py").write_text(
        f"def total(items):\n{cart_body}", encoding="utf-8")
    idx = index_mod.reindex_file(idx, "cart.py", cfg, save=False)
    client = SeqAnswer(replies)
    agent = Agent(idx, client, cfg)
    return root, agent, client


TOTAL_INTENT = [{"file": "cart.py", "symbol": "total",
                 "intended_change": "add one to the total"}]
GOOD_TOTAL = _hunk("cart.py", "total",
                   "def total(items):\n    return sum(items) + 1")


# ---------------------------------------------------------------------------
# 1. Deterministic replay of malformed write / prose-only transcripts
# ---------------------------------------------------------------------------

def test_replay_malformed_write_gather_transcript_is_deterministic(tmp_path):
    def run_once(sub: str):
        root, idx, cfg = make_project(tmp_path / sub, allow_write=True)
        client = SeqGather([
            {"action": "write", "file": "notes.py"},           # no content
            {"action": "write", "file": "N/A", "content": "x = 1\n"},
            {"action": "write", "file": "notes.py", "content": "VALUE = 1\n"},
            {"action": "done"},
        ])
        agent = Agent(idx, client, cfg)
        agent.gather("Create notes.py with VALUE = 1", verbose=False)
        return (root, agent, client)

    root1, agent1, client1 = run_once("a")
    root2, agent2, client2 = run_once("b")
    assert len(client1.calls) == len(client2.calls)
    assert (root1 / "notes.py").read_text(encoding="utf-8") == \
        (root2 / "notes.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (root1 / "N").exists()
    assert [s.split("  (")[0] for s in agent1.steps_log] == \
        [s.split("  (")[0] for s in agent2.steps_log]
    # The correction prompt is target-specific and shows the concrete shape.
    prompt = client1.calls[1][-1]["content"]
    assert "malformed `write`" in prompt
    assert "notes.py" in prompt
    assert '"action": "write"' in prompt
    assert '"content"' in prompt


def test_malformed_write_gather_rejections_stay_bounded(tmp_path):
    root, idx, cfg = make_project(tmp_path, allow_write=True)
    client = SeqGather([{"action": "write", "file": "notes.py"}
                        for _ in range(8)])
    agent = Agent(idx, client, cfg)
    agent.gather("Create notes.py", verbose=False)
    assert len(client.calls) == 3          # existing malformed ceiling
    assert sum("rejected: malformed write" in s
               for s in agent.steps_log) == 3
    assert not (root / "notes.py").exists()


def test_replay_prose_only_and_malformed_incremental_transcript(tmp_path):
    malformed = (
        "--- FILE: cart.py\n<<<<<<< SEARCH\n"
        "def total(items):\n    return sum(items)\n=======\n"
        "def total(items):\n    return sum(items) + 1\n")
    replies = ["I will update total now.", malformed, GOOD_TOTAL]

    def run_once(sub: str):
        root, agent, client = _two_file_agent(tmp_path / sub, list(replies),
                                              repair_rounds=2)
        results, reply, _findings = agent.apply_edit_intents(
            "Update total in cart.py", "", TOTAL_INTENT, verbose=False)
        return root, results, reply, client

    root1, res1, reply1, client1 = run_once("a")
    root2, res2, reply2, client2 = run_once("b")
    assert [r.ok for r in res1] == [True]
    assert [r.ok for r in res2] == [True]
    assert len(client1.calls) == len(client2.calls) == 3
    assert (root1 / "cart.py").read_text(encoding="utf-8") == \
        (root2 / "cart.py").read_text(encoding="utf-8")
    assert "sum(items) + 1" in (root1 / "cart.py").read_text(encoding="utf-8")
    assert reply1 == reply2 and "repaired 2x" in reply1
    # Missing representation -> prose-specific, target-specific correction.
    prose_prompt = client1.calls[1][-1]["content"]
    assert "prose-only" in prose_prompt
    assert "cart.py" in prose_prompt and "total" in prose_prompt
    assert "--- FILE: cart.py SYMBOL total" in prose_prompt
    # Malformed block -> deterministic malformed diagnostic for the target.
    malformed_prompt = client1.calls[2][-1]["content"]
    assert "malformed edit block" in malformed_prompt
    assert "cart.py" in malformed_prompt


def test_prose_only_incremental_retries_are_bounded(tmp_path):
    root, agent, client = _two_file_agent(
        tmp_path, ["prose without blocks"] * 10, repair_rounds=1)
    results, reply, _findings = agent.apply_edit_intents(
        "Update total in cart.py", "", TOTAL_INTENT, verbose=False)
    assert len(client.calls) == 2          # 1 + repair_rounds, never more
    assert [r.ok for r in results] == [False]
    assert "FAILED cart.py:total" in reply
    assert (root / "cart.py").read_text(encoding="utf-8") == \
        "def total(items):\n    return sum(items)\n"


# ---------------------------------------------------------------------------
# 2. Re-read current target content before retrying landed mutations
# ---------------------------------------------------------------------------

def test_incremental_rereads_target_content_before_retry(tmp_path):
    seen: dict = {}

    def first_mutates_then_prose(messages, client):
        # Simulate a mutation that already landed before this target's
        # retry (e.g. a gather/shell write between attempts).
        (root / "cart.py").write_text(
            "def total(items):\n    return sum(items) + 1\n",
            encoding="utf-8")
        return "prose instead of a block"

    def retry_uses_fresh_source(messages, client):
        seen["prompt"] = messages[-1]["content"]
        return _hunk("cart.py", "total",
                     "def total(items):\n    return sum(items) + 2")

    root, agent, client = _two_file_agent(
        tmp_path, [first_mutates_then_prose, retry_uses_fresh_source],
        repair_rounds=2)
    results, _reply, _findings = agent.apply_edit_intents(
        "Update total in cart.py", "", TOTAL_INTENT, verbose=False)
    assert [r.ok for r in results] == [True]
    assert "return sum(items) + 1" in seen["prompt"]   # fresh, not stale
    assert "CURRENT TARGET CONTENT" in seen["prompt"]
    assert "return sum(items) + 2" in (
        root / "cart.py").read_text(encoding="utf-8")


def test_interleaved_already_applied_edit_returns_fresh_current_content(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir(parents=True)
    (root / "calc.py").write_text(
        "def add(a, b):\n    total = a - b\n    return total\n",
        encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.allow_write = True
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    block = ("edit_file", {
        "file": "calc.py",
        "search": "    total = a - b\n    return total",
        "replace": "    total = a + b\n    return total",
    })
    client = ScriptedInterleaved([
        [block],
        # Re-emit the exact same block: it already landed.
        [block],
        [("finish", {"summary": "fixed"})],
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "fix calc.py", apply=True)
    msgs = [m["content"] for m in res.transcript
            if m["role"] == "tool" and m.get("name") == "edit_file"]
    assert msgs[1].startswith(("STAGED", "APPLIED", "no change:"))
    assert "already applied" in msgs[1]
    assert "CURRENT CONTENT of calc.py" in msgs[1]
    assert "total = a + b" in msgs[1]
    assert (root / "calc.py").read_text(encoding="utf-8") == (
        "def add(a, b):\n    total = a + b\n    return total\n")


# ---------------------------------------------------------------------------
# 3. Concrete verification failures feed repair
# ---------------------------------------------------------------------------

def test_incremental_repair_feeds_f821_nameerror_and_unreachable_return(
        tmp_path):
    root, idx, cfg = make_project(tmp_path, allow_write=True)
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")
    idx = index_mod.reindex_file(idx, "calc.py", cfg, save=False)
    missing_import = _hunk(
        "calc.py", "add",
        "def add(a, b):\n    return missing_transformer(a + b)")
    unreachable = _hunk(
        "calc.py", "add",
        "def add(a, b):\n    return a + b\n    return a - b")
    good = _hunk("calc.py", "add",
                 "def add(a, b):\n    return a + b")
    client = SeqAnswer([missing_import, unreachable, good])
    agent = Agent(idx, client, cfg)
    results, _reply, _findings = agent.apply_edit_intents(
        "Fix add in calc.py", "",
        [{"file": "calc.py", "symbol": "add",
          "intended_change": "return a + b"}], verbose=False)
    assert [r.ok for r in results] == [True]
    assert len(client.calls) == 3
    first_prompt = client.calls[1][-1]["content"]
    assert "F821" in first_prompt and "undefined name" in first_prompt.lower()
    assert "NameError" in first_prompt
    second_prompt = client.calls[2][-1]["content"]
    assert "unreachable" in second_prompt.lower()
    assert "duplicate return" in second_prompt.lower()
    assert (root / "calc.py").read_text(encoding="utf-8") == (
        "def add(a, b):\n    return a + b\n")


def test_interleaved_unreachable_duplicate_return_is_gated_and_repaired(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir(parents=True)
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.allow_write = True
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    client = ScriptedInterleaved([
        [("edit_file", {"file": "calc.py", "search": "return a - b",
                        "replace": "return a + b\n    return a - b"})],
        [("edit_file", {"file": "calc.py",
                        "search": "return a + b\n    return a - b",
                        "replace": "return a + b"})],
        [("finish", {"summary": "fixed"})],
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "fix add in calc.py", apply=True)
    msgs = [m["content"] for m in res.transcript
            if m["role"] == "tool" and m.get("name") == "edit_file"]
    assert "GATE ERROR" in msgs[0]
    assert "unreachable statement after return" in msgs[0]
    assert "GATE ERROR" not in msgs[1]
    assert res.ok and res.stop_reason == interleaved.STOP_FINISH
    assert (root / "calc.py").read_text(encoding="utf-8") == (
        "def add(a, b):\n    return a + b\n")


# ---------------------------------------------------------------------------
# 4. Requested executable CLI behavior validation
# ---------------------------------------------------------------------------

def _cli_project(tmp_path, main_body: str):
    root, idx, cfg = make_project(tmp_path, allow_write=True)
    (root / "cli.py").write_text(
        "import argparse\n\n\ndef main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--name')\n"
        "    a = p.parse_args()\n"
        f"{main_body}\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n", encoding="utf-8")
    idx = index_mod.reindex_file(idx, "cli.py", cfg, save=False)
    return root, idx, cfg


def test_cli_prose_placeholder_commands_are_not_executed(tmp_path):
    from pedacito.loop.answer import (_cli_commands_from_task,
                                      validate_requested_cli_behavior)
    root, idx, cfg = _cli_project(tmp_path, "    print('Hi, ' + a.name)")
    task = ("Create cli.py. When run as python cli.py FILE, print each row. "
            "Support add TEXT and done ID.")
    assert _cli_commands_from_task(task) == []
    assert _cli_commands_from_task("Run `python cli.py FILE_PATH`") == []
    assert _cli_commands_from_task("Run `./cli.py FILE`") == []
    parsed = _cli_commands_from_task("Run `python cli.py --name Ada`")
    assert parsed and parsed[0][1] == "cli.py"
    assert validate_requested_cli_behavior(
        root, task, ["cli.py"], cfg=cfg) == []


def test_incremental_validates_requested_cli_behavior_and_repairs(tmp_path):
    root, idx, cfg = _cli_project(
        tmp_path, "    print('Hi, ' + a.name)")
    bad = _hunk("cli.py", "main", (
        "def main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--name')\n"
        "    a = p.parse_args()\n"
        "    print('Hello, ' + a.nam)"))
    good = _hunk("cli.py", "main", (
        "def main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--name')\n"
        "    a = p.parse_args()\n"
        "    print('Hello, ' + a.name)"))
    task = ("Fix cli.py so the CLI works: `python cli.py --name Ada` "
            "prints `Hello, Ada`.")
    client = SeqAnswer([bad, good])
    agent = Agent(idx, client, cfg)
    results, _reply, _findings = agent.apply_edit_intents(
        task, "", [{"file": "cli.py", "symbol": "main",
                    "intended_change": "fix the greeting"}],
        verbose=False)
    assert [r.ok for r in results] == [True]
    assert len(client.calls) == 2
    prompt = client.calls[1][-1]["content"]
    assert "requested CLI behavior failed" in prompt
    assert "cli.py" in prompt
    # The failed verification was rolled back before the corrected retry.
    assert "a.nam" in prompt
    final = (root / "cli.py").read_text(encoding="utf-8")
    assert "print('Hello, ' + a.name)" in final
    assert "a.nam)" not in final


def test_interleaved_cli_output_validation_blocks_finish_until_fixed(
        tmp_path):
    root, idx, cfg = _cli_project(
        tmp_path, "    print('Hi, ' + a.name)")
    broken_cli = (root / "cli.py").read_text(encoding="utf-8").replace(
        "print('Hi, ' + a.name)", "print('Hello there, ' + a.name)")
    fixed_cli = broken_cli.replace("print('Hello there, ' + a.name)",
                                   "print('Hello, ' + a.name)")
    client = ScriptedInterleaved([
        [("write_file", {"file": "cli.py", "content": broken_cli})],
        [("finish", {"summary": "done"})],
        [("write_file", {"file": "cli.py", "content": fixed_cli})],
        [("finish", {"summary": "fixed"})],
    ])
    task = ("Fix the CLI in cli.py: `python cli.py --name Ada` "
            "prints `Hello, Ada`.")
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, task, apply=True)
    tool_msgs = [m["content"] for m in res.transcript if m["role"] == "tool"]
    assert "requested CLI behavior failed" in tool_msgs[0]
    assert "did not contain the requested text" in tool_msgs[0]
    assert tool_msgs[1].startswith("NOT FINISHED")
    assert res.ok and res.stop_reason == interleaved.STOP_FINISH
    assert "print('Hello, ' + a.name)" in (
        root / "cli.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. Distinct paths and existing call / no-progress ceilings
# ---------------------------------------------------------------------------

def test_interleaved_malformed_write_replay_respects_no_progress_ceiling(
        tmp_path):
    root = tmp_path / "proj"
    root.mkdir(parents=True)
    (root / "a.py").write_text("X = 1\n", encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.allow_write = True
    cfg.max_no_progress_steps = 2
    cfg.max_total_model_calls = 20
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    client = ScriptedInterleaved([
        [("write_file", {"file": "a.py"})],       # malformed: no content
        [("write_file", {"file": "a.py"})],
        [("write_file", {"file": "a.py", "content": "X = 2\n"})],
        [("finish", {"summary": "should not reach"})],
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "update a.py", apply=True)
    assert res.stop_reason == interleaved.STOP_NO_PROGRESS
    assert len(client.requests) == 2        # bounded, no extra correction run
    assert (root / "a.py").read_text(encoding="utf-8") == "X = 1\n"


def test_interleaved_call_ceiling_preserved_for_prose_corrections(tmp_path):
    root = tmp_path / "proj"
    root.mkdir(parents=True)
    (root / "a.py").write_text("X = 1\n", encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    cfg.allow_write = True
    cfg.max_total_model_calls = 2
    cfg.max_no_progress_steps = 0
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    client = ScriptedInterleaved([
        {"content": f"Prose reply number {i} about updating a.py."}
        for i in range(5)
    ])
    agent = Agent(idx, client, cfg)
    res = interleaved.run_interleaved(agent, "update a.py", apply=True)
    assert res.stop_reason == interleaved.STOP_CALLS
    assert len(client.requests) == 2
    assert "max_total_model_calls" in res.error


# ---------------------------------------------------------------------------
# 6. R05/R02: bounded recovery for malformed/incomplete generated tests and
#    literal escaped newlines in the two-phase path
# ---------------------------------------------------------------------------

class _HybridClient:
    """Gather step script + answer/repair reply script for one two-phase run."""

    def __init__(self, steps=(), replies=()):
        self.steps = list(steps)
        self.replies = list(replies)
        self.chat_calls: list[list[dict]] = []
        self.stats = {}
        self.stream_truncated = False
        self.step_truncated = False
        self.truncated_field = ""

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        return self.steps.pop(0) if self.steps else {"action": "done"}

    def chat(self, messages, max_tokens=0, **kw):
        self.chat_calls.append([dict(m) for m in messages])
        if not self.replies:
            return "No changes: done."
        if len(self.replies) > 1:
            return self.replies.pop(0)
        return self.replies[0]


def _recovery_project(tmp_path, **cfg_kw):
    root, idx, cfg = make_project(
        tmp_path, allow_write=True, allow_shell=True, verify_tests=False,
        backup=False, incremental_edit_loop=False, **cfg_kw)
    (root / "palindrome.py").write_text(
        "def is_palindrome(text):\n"
        "    return text == text[::-1]\n", encoding="utf-8")
    idx = index_mod.reindex_file(idx, "palindrome.py", cfg, save=False)
    return root, idx, cfg


def test_gather_generated_literal_escaped_newlines_recovered(tmp_path):
    """R05 attempt 3: a one-line `\\n`-escaped generated test blob is decoded
    deterministically and its missing sibling import is healed."""
    root, idx, cfg = _recovery_project(tmp_path)
    raw = ("def test_racecar():\\n    assert is_palindrome('racecar')\\n"
           "\\ndef test_hello():\\n"
           "    assert not is_palindrome('hello')\\n")
    client = _HybridClient(
        steps=[{"action": "write", "file": "test_palindrome.py",
                "content": raw},
               {"action": "done"}],
        replies=["No changes: created the test file."])
    agent = Agent(idx, client, cfg)
    tr = loop_mod.run_task(
        root, cfg, client, agent, idx,
        "Create test_palindrome.py with pytest tests for palindrome",
        apply=True)
    text = (root / "test_palindrome.py").read_text(encoding="utf-8")
    assert "\\n" not in text
    ast.parse(text)
    assert "def test_racecar():" in text
    assert "from palindrome import is_palindrome" in text
    assert tr.settled is True


def test_malformed_generated_test_is_regenerated_with_bounded_rounds(
        tmp_path):
    root, idx, cfg = _recovery_project(tmp_path, repair_rounds=1)
    bad = ("from palindrome import is_palindrome\n\n"
           "def test_racecar():\n    assert is_palindrome('racecar'\n")
    good_block = (
        "--- FILE: test_palindrome.py\n<<<<<<< SEARCH\n=======\n"
        "from palindrome import is_palindrome\n\n"
        "def test_racecar():\n"
        "    assert is_palindrome('racecar')\n>>>>>>> REPLACE\n")
    client = _HybridClient(
        steps=[{"action": "write", "file": "test_palindrome.py",
                "content": bad},
               {"action": "done"}],
        replies=["No changes: created.", good_block])
    agent = Agent(idx, client, cfg)
    loop_mod.run_task(
        root, cfg, client, agent, idx,
        "Create test_palindrome.py with pytest tests", apply=True)
    text = (root / "test_palindrome.py").read_text(encoding="utf-8")
    ast.parse(text)
    assert "def test_racecar():" in text
    assert "assert is_palindrome('racecar')" in text
    # One answer call + one bounded repair call (cfg.repair_rounds=1).
    assert len(client.chat_calls) <= 3


def test_malformed_generated_test_recovery_stays_bounded_on_bad_reply(
        tmp_path):
    root, idx, cfg = _recovery_project(tmp_path, repair_rounds=1)
    bad = ("from palindrome import is_palindrome\n\n"
           "def test_racecar():\n    assert is_palindrome('racecar'\n")
    client = _HybridClient(
        steps=[{"action": "write", "file": "test_palindrome.py",
                "content": bad},
               {"action": "done"}],
        replies=["No changes: created."])
    agent = Agent(idx, client, cfg)
    loop_mod.run_task(
        root, cfg, client, agent, idx,
        "Create test_palindrome.py with pytest tests", apply=True)
    # Answer + at most one targeted repair (plus one gate repair): bounded.
    assert len(client.chat_calls) <= 4
    assert "def test_racecar(:" not in (
        root / "test_palindrome.py").read_text(encoding="utf-8")


def test_incomplete_generated_test_missing_import_and_placeholder_recovered(
        tmp_path):
    """R02: a generated unittest file missing `import cfgcheck` and carrying
    a placeholder pass test is healed/repaired within the bounded loop."""
    root, idx, cfg = _recovery_project(tmp_path, repair_rounds=1)
    (root / "cfgcheck.py").write_text(
        "def valid(s):\n    return '=' in s\n", encoding="utf-8")
    idx = index_mod.reindex_file(idx, "cfgcheck.py", cfg, save=False)
    incomplete = (
        "import unittest\n\n\n"
        "class TestCfgcheck(unittest.TestCase):\n\n"
        "    def test_function_returns_true(self):\n"
        "        self.assertTrue(cfgcheck.valid('a=b'))\n\n"
        "    def test_cli_prints_ok(self):\n"
        "        pass\n")
    fixed_block = (
        "--- FILE: test_cfgcheck.py\n<<<<<<< SEARCH\n=======\n"
        "import unittest\nimport cfgcheck\n\n\n"
        "class TestCfgcheck(unittest.TestCase):\n\n"
        "    def test_function_returns_true(self):\n"
        "        self.assertTrue(cfgcheck.valid('a=b'))\n\n"
        "    def test_cli_prints_ok(self):\n"
        "        self.assertTrue(cfgcheck.valid('x=y'))\n"
        ">>>>>>> REPLACE\n")
    client = _HybridClient(
        steps=[{"action": "write", "file": "test_cfgcheck.py",
                "content": incomplete},
               {"action": "done"}],
        replies=["No changes: created the tests.", fixed_block])
    agent = Agent(idx, client, cfg)
    loop_mod.run_task(
        root, cfg, client, agent, idx,
        "Create test_cfgcheck.py with two unittest cases", apply=True)
    text = (root / "test_cfgcheck.py").read_text(encoding="utf-8")
    ast.parse(text)
    assert "import cfgcheck" in text
    assert "def test_cli_prints_ok" in text
    assert "pass" not in text
    # Bounded: answer/coverage/gate rounds never loop unboundedly.
    assert len(client.chat_calls) <= 6


def test_line_numbered_edit_reply_recovered_on_fix_task(tmp_path):
    """R02 repair: `22 | text` bodies copied from numbered SOURCE must not be
    written as code; the normalized reply applies the intended assertion."""
    root, idx, cfg = _recovery_project(tmp_path)
    (root / "cfgcheck.py").write_text(
        "def valid(s):\n    return '=' in s\n", encoding="utf-8")
    test_path = root / "test_cfgcheck.py"
    test_path.write_text(
        "import unittest, cfgcheck\n"
        "class Red(unittest.TestCase):\n"
        "    def test_wrong(self):\n"
        "        self.assertFalse(cfgcheck.valid(\"x=y\"))\n",
        encoding="utf-8")
    idx = index_mod.reindex_files(idx, ["cfgcheck.py", "test_cfgcheck.py"],
                                  cfg, save=False)
    numbered = (
        "--- FILE: test_cfgcheck.py LINES 4\n<<<<<<< SEARCH\n"
        "4 |         self.assertFalse(cfgcheck.valid(\"x=y\"))\n"
        "=======\n"
        "4 |         self.assertTrue(cfgcheck.valid(\"x=y\"))\n"
        ">>>>>>> REPLACE\n")
    client = _HybridClient(
        steps=[{"action": "read", "file": "test_cfgcheck.py",
                "start": 1, "end": 20},
               {"action": "done"}],
        replies=[numbered])
    agent = Agent(idx, client, cfg)
    tr = loop_mod.run_task(
        root, cfg, client, agent, idx,
        "Fix only test_wrong in test_cfgcheck.py: x=y is valid, so change "
        "assertFalse to assertTrue.", apply=True)
    text = test_path.read_text(encoding="utf-8")
    ast.parse(text)
    assert "4 |" not in text
    assert "self.assertTrue(cfgcheck.valid(\"x=y\"))" in text
    assert tr.applied is True


def test_numbered_mixed_replace_preserves_existing_line_and_appends(tmp_path):
    """FUNC-2: a numbered SEARCH with a mixed numbered+new REPLACE must strip
    the read prefix from BOTH sides, preserving the existing line byte-exact."""
    from pedacito.edits import apply_edits, parse_edits
    from pedacito.loop.phases.verify import _normalize_numbered_edit_reply
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("PRE_EXISTING_DIRT_A\n", encoding="utf-8")
    reply = (
        "--- FILE: a.txt\n<<<<<<< SEARCH\n"
        "1 | PRE_EXISTING_DIRT_A\n=======\n"
        "1 | PRE_EXISTING_DIRT_A\nSTOP_MARKER_51C9\n>>>>>>> REPLACE\n")
    fixed = _normalize_numbered_edit_reply(reply)
    edits = parse_edits(fixed)
    assert len(edits) == 1
    results = apply_edits(root, edits, backup=False, dry_run=False)
    assert [r.ok for r in results] == [True], [r.message for r in results]
    assert (root / "a.txt").read_text(encoding="utf-8") == (
        "PRE_EXISTING_DIRT_A\nSTOP_MARKER_51C9\n")
