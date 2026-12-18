"""WP-9111: Interleaved protocol recovery, run_test command/plugin recovery,
and subagent delegation prompt guidance.

Covers:
1. `run_test` honoring `command` overrides (even when `target` is also passed)
   and routing custom pytest flags through `_t_run`, plus `tool_run_test`
   auto-retrying once with `-o addopts=` when pytest fails due to missing
   plugins (e.g. `xdist` / `addopts`).
2. Clearing stale `result.error` on valid tool execution / progress and
   ensuring `STOP_NO_PROGRESS` reports the no-progress stop rather than an
   earlier parse error.
3. Giving `arguments_wrapper` 1 corrective nudge in interleaved mode with the
   interleaved JSON format hint while keeping `normalize_arguments_wrapper`
   backwards-compatible.
4. Detecting leaked/unparsed XML `<tool_call>` / `<function=...>` blocks in
   `_text_only` as `schema_error(protocol="xml_tool_call")` with 1 nudge and
   `STOP_ERROR` on 2nd failure (never `STOP_TEXT` returning raw XML).
5. Subagent delegation guidance in `build_system_prompt` (gated on
   `allow_subagents` + `task` in schemas; byte-identical when off) and
   preserving delegation instructions in `planner.py`.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito import interleaved
from pedacito import loop as loop_mod
from pedacito import tools
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.interleaved import (
    STOP_ERROR,
    STOP_FINISH,
    STOP_NO_PROGRESS,
    SYSTEM_PROMPT,
    ToolOutcome,
    _ToolRunner,
    arguments_wrapper_error,
    build_system_prompt,
    build_tool_schemas,
    normalize_arguments_wrapper,
    run_interleaved,
    xml_tool_call_error,
)
from pedacito.loop import planner as planner_mod
from pedacito.tools import execution as execution_mod


# ---------------------------------------------------------------- helpers ---
class _ScriptedClient:
    """Native-channel test double supporting scripted tool calls or raw text."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests: list[list] = []
        self.stats = {
            "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "reasoning_tokens": 0,
            "cached_tokens": 0, "cache_write_tokens": 0,
            "seconds": 0.0, "cost": 0.0, "by_site": {},
        }

    def chat_tools(self, messages, tools_, max_tokens, **kw):
        self.requests.append(copy.deepcopy(messages))
        step = self.steps.pop(0) if self.steps else [("finish", {"summary": "done"})]
        if isinstance(step, dict):
            return {
                "content": step.get("content", ""),
                "usage": {"completion_tokens": 20},
                "tool_calls": [],
            }
        return {
            "content": "",
            "usage": {"completion_tokens": 20},
            "tool_calls": [
                {
                    "id": f"call_{len(self.requests)}_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                for i, (name, args) in enumerate(step)
            ],
        }


def _make_agent(tmp_path: Path, client, *, files=None, **cfg_kw):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in (files or {"a.py": "def a():\n    return 1\n"}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_project_rules = False
    cfg.sources = {}
    for k, v in cfg_kw.items():
        setattr(cfg, k, v)
    idx = index_mod.build(
        [str(root)], cfg, client=None, summarise=False,
        root=root, verbose=False,
    )
    return root, Agent(idx, client, cfg)


# ===================================================================== 1A ===
# run_test command handling and _pytest_args losslessness


def test_pytest_args_accepts_lossless_and_rejects_custom_flags():
    assert _ToolRunner._pytest_args("pytest -q tests/test_a.py") == (
        "tests/test_a.py", "")
    assert _ToolRunner._pytest_args("python -m pytest tests/test_a.py -k foo") == (
        "tests/test_a.py", "foo")
    assert _ToolRunner._pytest_args("python3 -m pytest -v tests/test_a.py -k=bar") == (
        "tests/test_a.py", "bar")
    assert _ToolRunner._pytest_args("pytest -x tests/test_a.py") == (
        "tests/test_a.py", "")

    # Custom flags must NOT be silently stripped -> return None so `_t_run` runs them.
    for cmd in (
        'pytest -o addopts="" tests/test_a.py',
        "pytest --override-ini=addopts= tests/test_a.py",
        "python -m pytest -p no:xdist tests/test_a.py",
        "pytest -m 'not slow' tests/test_a.py",
        "pytest -c custom.ini tests/test_a.py",
        "pytest --disable-plugin-autoload tests/test_a.py",
        "pytest --addopts='' tests/test_a.py",
        "pytest tests/test_a.py tests/test_b.py",
    ):
        assert _ToolRunner._pytest_args(cmd) is None, f"should reject: {cmd}"


def test_t_run_test_routes_command_with_custom_flags_even_when_target_is_set(
    tmp_path, monkeypatch,
):
    root, agent = _make_agent(tmp_path, _ScriptedClient([]), allow_shell=True)
    ws = interleaved.VirtualWorkspace(root, apply=False)
    schemas = build_tool_schemas(agent.cfg, apply=False)
    runner = _ToolRunner(agent, ws, schemas, lambda *a, **kw: None,
                         interleaved._Gates(ws, agent.cfg))

    ran_via_run: list[str] = []
    ran_via_run_test: list[tuple[str, str]] = []

    def fake_t_run(args):
        ran_via_run.append(args["command"])
        return ToolOutcome("EXIT: 0 (OK)\n1 passed")

    def fake_exec(fn, cfg, target, filt):
        ran_via_run_test.append((target, filt))
        return "RUN TEST: pytest\nEXIT: 0 (OK)\n1 passed"

    monkeypatch.setattr(runner, "_t_run", fake_t_run)
    monkeypatch.setattr(runner, "_exec", fake_exec)

    # Both target AND command with -o addopts="" -> must execute command via _t_run!
    cmd_override = 'pytest -o addopts="" tests/test_a.py'
    out1 = runner._t_run_test({"target": "tests/test_a.py", "command": cmd_override})
    assert out1.ok
    assert ran_via_run == [cmd_override]
    assert ran_via_run_test == []

    # Command alone with -p no:xdist -> must execute command via _t_run!
    cmd_xdist = "python -m pytest -p no:xdist tests/test_a.py"
    out2 = runner._t_run_test({"command": cmd_xdist})
    assert out2.ok
    assert ran_via_run == [cmd_override, cmd_xdist]
    assert ran_via_run_test == []

    # Lossless command without custom flags still routes through tool_run_test.
    out3 = runner._t_run_test({"command": "pytest -q tests/test_a.py -k smoke"})
    assert out3.ok
    assert ran_via_run_test == [("tests/test_a.py", "smoke")]


# ===================================================================== 1B ===
# tool_run_test missing pytest plugin automatic recovery


def test_tool_run_test_auto_retries_on_addopts_unrecognized_arg_real_pytest(
    tmp_path,
):
    """Real pytest run: pyproject.toml addopts carries an unavailable plugin
    flag (`--cov=pkg` -> exit 4 unrecognized arguments). tool_run_test retries
    once with `-o addopts=` and succeeds."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "--cov=nonexistent_pkg"\n',
        encoding="utf-8",
    )
    (tmp_path / "test_demo.py").write_text(
        "def test_ok():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    out = tools.tool_run_test(SimpleNamespace(root=tmp_path), cfg, "test_demo.py")
    assert "EXIT: 0 (OK)" in out, out
    assert "automatically retried" in out, out
    assert "-o addopts=" in out, out


def test_tool_run_test_auto_retries_on_missing_plugin_import_error_real_pytest(
    tmp_path,
):
    """Real pytest run: pyproject.toml addopts loads a missing plugin
    (`-p missing_xdist_fake` -> Error importing plugin). tool_run_test retries
    once with `-o addopts=` and succeeds."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "-p missing_xdist_fake"\n',
        encoding="utf-8",
    )
    (tmp_path / "test_demo.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    out = tools.tool_run_test(SimpleNamespace(root=tmp_path), cfg, "test_demo.py")
    assert "EXIT: 0 (OK)" in out, out
    assert "automatically retried" in out, out


def test_tool_run_test_retries_once_on_exit4_xdist_and_skips_normal_failures(
    tmp_path, monkeypatch,
):
    (tmp_path / "test_demo.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False

    calls: list[list[str]] = []

    def fake_run_xdist(argv, **kw):
        if "--version" in argv:
            return (0, "pytest 9.1.1\n", "", 0.01)
        calls.append(list(argv))
        if len(calls) == 1:
            return (
                4,
                "ERROR: usage: pytest [options]\n"
                "pytest: error: unrecognized arguments: -n auto\n",
                "",
                0.01,
            )
        return (0, ".\n1 passed in 0.01s\n", "", 0.01)

    monkeypatch.setattr(execution_mod.proc, "run", fake_run_xdist)
    out = tools.tool_run_test(SimpleNamespace(root=tmp_path), cfg, "test_demo.py")
    assert len(calls) == 2
    assert "-o" in calls[1] and "addopts=" in calls[1]
    assert "EXIT: 0 (OK)" in out
    assert "automatically retried" in out

    # A normal test failure (exit 1 AssertionError) must NOT retry.
    calls.clear()

    def fake_run_fail(argv, **kw):
        if "--version" in argv:
            return (0, "pytest 9.1.1\n", "", 0.01)
        calls.append(list(argv))
        return (1, "FAILED test_demo.py::test_ok - AssertionError: 1 == 2\n", "", 0.01)

    monkeypatch.setattr(execution_mod.proc, "run", fake_run_fail)
    out2 = tools.tool_run_test(SimpleNamespace(root=tmp_path), cfg, "test_demo.py")
    assert len(calls) == 1
    assert "EXIT: 1 (FAILED)" in out2
    assert "automatically retried" not in out2


# ===================================================================== 2 ====
# Stale error cleared on progress and STOP_NO_PROGRESS


def test_stale_parse_error_is_cleared_before_stop_no_progress(tmp_path):
    """Turn 1 emits a malformed tool_calls envelope (nudged), turn 2 executes
    a valid read, then turns 3-4 repeat the same read until STOP_NO_PROGRESS.
    result.error must report max_no_progress_steps, NOT the turn-1 error."""
    client = _ScriptedClient([
        {"content": '{"tool_calls": [{"arguments": {"file": "a.py"}}]}'},
        [("read", {"file": "a.py"})],
        [("read", {"file": "a.py"})],
        [("read", {"file": "a.py"})],
        [("read", {"file": "a.py"})],
    ])
    _root, agent = _make_agent(tmp_path, client, max_no_progress_steps=2)

    res = run_interleaved(agent, "inspect a.py", apply=False)

    assert not res.ok
    assert res.stop_reason == STOP_NO_PROGRESS
    assert "max_no_progress_steps" in res.error
    assert "tool_calls" not in res.error


def test_stale_parse_error_cleared_on_successful_finish(tmp_path):
    client = _ScriptedClient([
        {"content": '{"tool_calls": [{"arguments": {"file": "a.py"}}]}'},
        [("read", {"file": "a.py"})],
        [("finish", {"summary": "inspected a.py"})],
    ])
    _root, agent = _make_agent(tmp_path, client)

    res = run_interleaved(agent, "inspect a.py", apply=False)

    assert res.ok
    assert res.stop_reason == STOP_FINISH
    assert res.error == ""


# ===================================================================== 3 ====
# arguments_wrapper 1-nudge retry & interleaved format hint


def test_arguments_wrapper_backwards_compat_and_one_nudge_recovery(tmp_path):
    # Backwards-compatibility of normalize_arguments_wrapper & arguments_wrapper_error
    wrapped = {"arguments": {"file": "a.py"}}
    step, err = normalize_arguments_wrapper(wrapped)
    assert step is None
    assert "without a tool name" in err
    assert "action" in err
    assert arguments_wrapper_error(json.dumps(wrapped)) == err

    # Interleaved mode gives 1 nudge with interleaved format, then recovers!
    events: list[tuple[str, dict]] = []
    client = _ScriptedClient([
        {"content": '{"arguments": {"file": "a.py"}}'},
        [("read", {"file": "a.py"})],
        [("finish", {"summary": "read a.py"})],
    ])
    _root, agent = _make_agent(tmp_path, client)
    res = run_interleaved(
        agent, "inspect a.py", apply=False,
        on_event=lambda k, f: events.append((k, f)),
    )

    assert res.ok and res.stop_reason == STOP_FINISH
    assert res.error == ""
    nudge = client.requests[1][-1]
    assert nudge["role"] == "user"
    assert '{"tool": "read", "arguments": {"file": "a.py"}}' in nudge["content"]
    assert '"action":' not in nudge["content"]
    assert any(
        k == "schema_error" and f.get("protocol") == "arguments_wrapper"
        for k, f in events
    )


def test_arguments_wrapper_aborts_on_second_occurrence(tmp_path):
    bad = '{"arguments": {"file": "a.py"}}'
    client = _ScriptedClient([
        {"content": bad},
        {"content": bad},
        [("finish", {"summary": "never"})],
    ])
    _root, agent = _make_agent(tmp_path, client)

    res = run_interleaved(agent, "inspect a.py", apply=False)

    assert not res.ok
    assert res.stop_reason == STOP_ERROR
    assert '{"tool": "read", "arguments": {"file": "a.py"}}' in res.error
    assert len(client.requests) == 2


# ===================================================================== 4 ====
# Leaked XML <tool_call> / <function=...> detection & recovery


def test_xml_tool_call_error_diagnostics():
    valid = frozenset({"read", "edit_file", "finish"})
    assert xml_tool_call_error("Plain prose summary.", valid) == ""
    assert xml_tool_call_error(
        "<tool_call><function=read><parameter=file>a.py</parameter>"
        "</function></tool_call>",
        valid,
    ) == ""
    err_unknown = xml_tool_call_error(
        "<tool_call><function=arguments><parameter=file>a.py</parameter>"
        "</function></tool_call>",
        valid,
    )
    assert "arguments" in err_unknown and "unknown tool" in err_unknown
    err_trunc = xml_tool_call_error("<tool_call><function=read><parameter=file>a.py", valid)
    assert "could not be parsed" in err_trunc


def test_leaked_xml_tool_call_nudges_once_and_recovers(tmp_path):
    events: list[tuple[str, dict]] = []
    client = _ScriptedClient([
        {"content": "<tool_call><function=arguments><parameter=file>a.py"
                    "</parameter></function></tool_call>"},
        {"content": "<tool_call><function=read><parameter=file>a.py"
                    "</parameter></function></tool_call>"},
        [("finish", {"summary": "done reading"})],
    ])
    _root, agent = _make_agent(tmp_path, client)

    res = run_interleaved(
        agent, "inspect a.py", apply=False,
        on_event=lambda k, f: events.append((k, f)),
    )

    assert res.ok and res.stop_reason == STOP_FINISH
    assert res.error == ""
    nudge = client.requests[1][-1]
    assert nudge["role"] == "user"
    assert "Valid tool names:" in nudge["content"]
    assert "arguments" in nudge["content"]
    assert any(
        k == "schema_error" and f.get("protocol") == "xml_tool_call"
        for k, f in events
    )


def test_leaked_xml_tool_call_returns_stop_error_on_second_failure_never_stop_text(
    tmp_path,
):
    bad_xml = (
        "<tool_call>\n<function=arguments>\n"
        "<parameter=file>a.py</parameter>\n</function>\n</tool_call>"
    )
    client = _ScriptedClient([
        {"content": bad_xml},
        {"content": bad_xml},
        [("finish", {"summary": "never"})],
    ])
    _root, agent = _make_agent(tmp_path, client)

    res = run_interleaved(agent, "inspect a.py", apply=False)

    assert not res.ok
    assert res.stop_reason == STOP_ERROR
    assert "<tool_call>" not in res.summary
    assert "arguments" in res.error
    assert len(client.requests) == 2


# ===================================================================== 5 ====
# Subagent delegation prompt guidance & planner preservation


def test_build_system_prompt_delegation_guidance_gated_and_byte_identical_when_off():
    cfg_off = Config()
    cfg_off.allow_subagents = False
    cfg_off.use_project_rules = False
    schemas_off = build_tool_schemas(cfg_off, apply=False)
    prompt_off = build_system_prompt(cfg_off, schemas_off, native=True)
    assert prompt_off == SYSTEM_PROMPT

    # allow_subagents=True with `task` offered -> concise delegation guidance appended
    cfg_on = Config()
    cfg_on.allow_subagents = True
    cfg_on.use_project_rules = False
    schemas_on = build_tool_schemas(cfg_on, apply=False)
    assert any(s["function"]["name"] == "task" for s in schemas_on)
    prompt_on = build_system_prompt(cfg_on, schemas_on, native=True)
    assert prompt_on.startswith(SYSTEM_PROMPT + "\n")
    for token in ("task", "explore", "general", "verifier", "profile", "evidence_scope"):
        assert token in prompt_on

    # allow_subagents=True but `task` NOT in schemas (e.g. child subagent _depth=1)
    cfg_child = Config()
    cfg_child.allow_subagents = True
    cfg_child._depth = 1
    cfg_child.use_project_rules = False
    schemas_child = build_tool_schemas(cfg_child, apply=False)
    assert not any(s["function"]["name"] == "task" for s in schemas_child)
    assert build_system_prompt(cfg_child, schemas_child, native=True) == SYSTEM_PROMPT


def test_planner_preserves_delegation_instructions_in_prompt_and_filter():
    assert "delegate" in loop_mod.PLAN_SYSTEM.lower()
    assert "profile" in loop_mod.PLAN_SYSTEM.lower()
    assert "verifier" in loop_mod.PLAN_SYSTEM.lower()

    # Delegated verification item is preserved; plain verify-only filler still pruned.
    titles = [
        "Update parser.py via general subagent on profile qwen27_local",
        "Verify the test suite using verifier subagent on profile gemini_hydrogen",
        "Verify the changes pass tests",
    ]
    kept = planner_mod._filter_fresh_plan_titles(
        titles,
        "Delegate parser fix to qwen27_local and verification to gemini_hydrogen",
        None,
    )
    assert titles[0] in kept
    assert titles[1] in kept
    assert titles[2] not in kept


# ===================================================================== 6 ====
# WP-D: already-applied edit re-read and requested CLI behavior validation


def test_interleaved_already_applied_edit_returns_fresh_current_content(
        tmp_path):
    from pedacito.interleaved import run_interleaved

    client = _ScriptedClient([
        [("edit_file", {
            "file": "calc.py",
            "search": "    total = a - b\n    return total",
            "replace": "    total = a + b\n    return total",
        })],
        [("edit_file", {
            "file": "calc.py",
            "search": "    total = a - b\n    return total",
            "replace": "    total = a + b\n    return total",
        })],
        [("finish", {"summary": "fixed"})],
    ])
    root, agent = _make_agent(
        tmp_path, client, allow_write=True,
        files={"calc.py": "def add(a, b):\n    total = a - b\n"
                          "    return total\n"})
    res = run_interleaved(agent, "fix add in calc.py", apply=True)
    edits = [m["content"] for m in res.transcript
             if m["role"] == "tool" and m.get("name") == "edit_file"]
    assert "already applied" in edits[1]
    assert "CURRENT CONTENT of calc.py" in edits[1]
    assert "total = a + b" in edits[1]
    assert (root / "calc.py").read_text(encoding="utf-8") == (
        "def add(a, b):\n    total = a + b\n    return total\n")


def test_interleaved_requested_cli_behavior_is_validated_and_repairs(
        tmp_path):
    from pedacito.interleaved import STOP_FINISH, run_interleaved

    initial = (
        "import argparse\n\n\ndef main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--name')\n"
        "    a = p.parse_args()\n"
        "    print('Hi, ' + a.name)\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )
    fixed = initial.replace("print('Hi, ' + a.name)",
                            "print('Hello, ' + a.name)")
    broken = initial.replace("print('Hi, ' + a.name)",
                             "print('Hello there, ' + a.name)")
    client = _ScriptedClient([
        [("write_file", {"file": "cli.py", "content": broken})],
        [("finish", {"summary": "done"})],
        [("write_file", {"file": "cli.py", "content": fixed})],
        [("finish", {"summary": "fixed"})],
    ])
    root, agent = _make_agent(
        tmp_path, client, allow_write=True, files={"cli.py": initial})
    res = run_interleaved(
        agent,
        "Fix the CLI in cli.py: `python cli.py --name Ada` prints "
        "`Hello, Ada`.",
        apply=True,
    )
    msgs = [m["content"] for m in res.transcript if m["role"] == "tool"]
    assert "requested CLI behavior failed" in msgs[0]
    assert msgs[1].startswith("NOT FINISHED")
    assert res.ok and res.stop_reason == STOP_FINISH
    assert "print('Hello, ' + a.name)" in (
        root / "cli.py").read_text(encoding="utf-8")


def test_interleaved_unreachable_duplicate_return_is_gated(tmp_path):
    from pedacito.interleaved import run_interleaved

    client = _ScriptedClient([
        [("edit_file", {
            "file": "calc.py",
            "search": "return a + b",
            "replace": "return a + b\n    return a - b",
        })],
        [("edit_file", {
            "file": "calc.py",
            "search": "return a + b\n    return a - b",
            "replace": "return a + b + 1",
        })],
        [("finish", {"summary": "fixed"})],
    ])
    root, agent = _make_agent(
        tmp_path, client, allow_write=True,
        files={"calc.py": "def add(a, b):\n    return a + b\n"})
    res = run_interleaved(agent, "fix add in calc.py", apply=True)
    edits = [m["content"] for m in res.transcript
             if m["role"] == "tool" and m.get("name") == "edit_file"]
    assert "GATE ERROR" in edits[0]
    assert "unreachable statement after return" in edits[0]
    assert "GATE ERROR" not in edits[1]
    assert res.ok and res.stop_reason == STOP_FINISH
    assert "return a + b + 1" in (
        root / "calc.py").read_text(encoding="utf-8")
