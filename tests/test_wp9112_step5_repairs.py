"""WP-9112 Step 5 repairs:
1. Qwen4 `<tool_call>arguments": ...` token glitch recovery & consecutive
   schema nudge reset on valid tool progress (with total per-run cap).
2. Pytest `-x` / `--exitfirst` / `--maxfail` in `_ToolRunner._pytest_args`
   plus shared automatic missing-plugin (`xdist` / `addopts`) retry in
   `tools.tool_run` and `tools.tool_run_test`.
3. Gating `_code_shaped_prose` on write-capable sessions (`edit_file` or
   `write_file` in `self.valid`) so read-only `explore`/`verifier` subagents
   can quote code in reports without crashing.
4. Flexible `task` tool `tasks` normalization (non-empty string items and
   `goal`/`prompt`/`task`/`description` aliases) while preserving strict
   validation for invalid types and disjoint-scope rules.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito import interleaved
from pedacito import subagent as subagent_mod
from pedacito import tools
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.interleaved import (
    STOP_ERROR,
    STOP_FINISH,
    STOP_TEXT,
    ToolOutcome,
    _ToolRunner,
    build_tool_schemas,
    parse_text_tool_calls,
    run_interleaved,
    xml_tool_call_error,
)
from pedacito.tools import execution as execution_mod
from pedacito.tools import schema as schema_mod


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


# ===================================================================== 1 ====
# Qwen4 <tool_call>arguments": ... glitch recovery + schema nudge reset


def test_parse_text_tool_calls_recovers_qwen4_glitched_tool_call_json():
    valid = frozenset({"run", "grep", "read", "finish"})

    # Real Qwen4-35B-A3B failures observed in dogfooding:
    raw1 = '<tool_call>arguments": {"command": "python -c \\"import xdist\\""}, "tool": "run"}'
    calls1 = parse_text_tool_calls(raw1, valid)
    assert len(calls1) == 1
    assert calls1[0].name == "run"
    assert calls1[0].arguments == {"command": 'python -c "import xdist"'}
    assert xml_tool_call_error(raw1, valid) == ""

    raw2 = '<tool_call>arguments": {"pattern": "xdist|addopts", "path": "pyproject.toml"}, "tool": "grep"}'
    calls2 = parse_text_tool_calls(raw2, valid)
    assert len(calls2) == 1
    assert calls2[0].name == "grep"
    assert calls2[0].arguments == {"pattern": "xdist|addopts", "path": "pyproject.toml"}
    assert xml_tool_call_error(raw2, valid) == ""

    # Variants: <|tool_call|>, whitespace, closing tags, other keys, leading prose
    raw3 = 'Let me check.\n<|tool_call|> tool": "read", "arguments": {"file": "a.py"}}</|tool_call|>'
    calls3 = parse_text_tool_calls(raw3, valid)
    assert len(calls3) == 1
    assert calls3[0].name == "read"
    assert calls3[0].arguments == {"file": "a.py"}

    raw4 = '<tool_call>name": "read", "arguments": {"file": "a.py"}}</tool_call>'
    calls4 = parse_text_tool_calls(raw4, valid)
    assert len(calls4) == 1 and calls4[0].name == "read"

    raw5 = '<tool_call>action": "read", "file": "a.py"}'
    calls5 = parse_text_tool_calls(raw5, valid)
    assert len(calls5) == 1 and calls5[0].name == "read"
    assert calls5[0].arguments == {"file": "a.py"}

    raw6 = '<tool_call>tool_calls": [{"name": "read", "arguments": {"file": "a.py"}}]}</tool_call>'
    calls6 = parse_text_tool_calls(raw6, valid)
    assert len(calls6) == 1 and calls6[0].name == "read"
    assert calls6[0].arguments == {"file": "a.py"}

    # Valid XML and normal JSON remain completely untouched:
    xml_ok = "<tool_call><function=read><parameter=file>a.py</parameter></function></tool_call>"
    calls_xml = parse_text_tool_calls(xml_ok, valid)
    assert len(calls_xml) == 1 and calls_xml[0].name == "read"
    assert calls_xml[0].arguments == {"file": "a.py"}

    json_ok = '{"tool": "read", "arguments": {"file": "a.py"}}'
    calls_json = parse_text_tool_calls(json_ok, valid)
    assert len(calls_json) == 1 and calls_json[0].name == "read"

    # Unparseable glitched tag still triggers xml_tool_call_error
    bad_glitch = '<tool_call>arguments": {"file": "a.py"}}'
    assert parse_text_tool_calls(bad_glitch, valid) == []
    assert xml_tool_call_error(bad_glitch, valid) != ""


def test_run_interleaved_executes_glitched_tool_call_without_nudge(tmp_path):
    client = _ScriptedClient([
        {"content": '<tool_call>arguments": {"file": "a.py"}, "tool": "read"}'},
        [("finish", {"summary": "read a.py cleanly"})],
    ])
    _root, agent = _make_agent(tmp_path, client)
    res = run_interleaved(agent, "inspect a.py", apply=False)
    assert res.ok and res.stop_reason == STOP_FINISH
    assert res.tool_calls == 2
    assert len(client.requests) == 2


def test_schema_nudges_reset_on_progress_but_respect_total_run_cap(tmp_path):
    bad_xml = "<tool_call><function=unknown_tool><parameter=x>1</parameter></function></tool_call>"

    # Occasional glitches separated by valid tool calls recover cleanly:
    client_ok = _ScriptedClient([
        {"content": bad_xml},               # total nudge 1
        [("read", {"file": "a.py"})],       # resets consecutive xml_nudges -> 0
        {"content": bad_xml},               # total nudge 2 (allowed!)
        [("outline", {"file": "a.py"})],    # resets consecutive xml_nudges -> 0
        [("finish", {"summary": "completed despite occasional glitches"})],
    ])
    _root, agent_ok = _make_agent(tmp_path, client_ok)
    res_ok = run_interleaved(agent_ok, "inspect a.py", apply=False)
    assert res_ok.ok and res_ok.stop_reason == STOP_FINISH
    assert res_ok.error == ""

    # Endless glitch/read alternation stops cleanly once total cap (4) is hit:
    client_cap = _ScriptedClient([
        {"content": bad_xml},               # nudge 1
        [("read", {"file": "a.py"})],
        {"content": bad_xml},               # nudge 2
        [("outline", {"file": "a.py"})],
        {"content": bad_xml},               # nudge 3
        [("grep", {"pattern": "def a"})],
        {"content": bad_xml},               # nudge 4
        [("find", {"pattern": "a"})],
        {"content": bad_xml},               # 5th glitch -> exceeds cap -> STOP_ERROR
        [("finish", {"summary": "never reached"})],
    ])
    _root2, agent_cap = _make_agent(tmp_path / "cap", client_cap, max_turns=20)
    res_cap = run_interleaved(agent_cap, "inspect a.py", apply=False)
    assert not res_cap.ok
    assert res_cap.stop_reason == STOP_ERROR
    assert len(client_cap.requests) == 9


# ===================================================================== 2 ====
# Pytest -x/-q/--maxfail in _pytest_args + shared missing-plugin retry in tool_run


def test_pytest_args_accepts_x_exitfirst_quiet_tb_short_maxfail_and_rejects_overrides():
    assert _ToolRunner._pytest_args(
        "python -m pytest tests/test_diagnostics.py -x -q"
    ) == ("tests/test_diagnostics.py", "")
    assert _ToolRunner._pytest_args(
        "pytest --exitfirst --quiet --tb=short --maxfail=2 tests/test_a.py -k smoke"
    ) == ("tests/test_a.py", "smoke")
    assert _ToolRunner._pytest_args(
        "python3 -m pytest -xq --maxfail 3 tests/test_a.py"
    ) == ("tests/test_a.py", "")

    # Custom overrides still return None so `_t_run` executes them verbatim:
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


def test_t_run_test_routes_x_q_command_through_tool_run_test(tmp_path, monkeypatch):
    root, agent = _make_agent(tmp_path, _ScriptedClient([]), allow_shell=True)
    ws = interleaved.VirtualWorkspace(root, apply=False)
    schemas = build_tool_schemas(agent.cfg, apply=False)
    runner = _ToolRunner(agent, ws, schemas, lambda *a, **kw: None,
                         interleaved._Gates(ws, agent.cfg))

    ran_via_run: list[str] = []
    ran_via_run_test: list[tuple[str, str]] = []

    monkeypatch.setattr(
        runner, "_t_run",
        lambda args: (ran_via_run.append(args["command"]), ToolOutcome("EXIT: 0 (OK)"))[1],
    )
    monkeypatch.setattr(
        runner, "_exec",
        lambda fn, cfg, target, filt: (
            ran_via_run_test.append((target, filt)),
            "RUN TEST: pytest\nEXIT: 0 (OK)\n1 passed",
        )[1],
    )

    out = runner._t_run_test({
        "target": "tests/test_diagnostics.py",
        "command": "python -m pytest tests/test_diagnostics.py -x -q",
    })
    assert out.ok
    assert ran_via_run == []
    assert ran_via_run_test == [("tests/test_diagnostics.py", "")]


def test_tool_run_auto_retries_pytest_missing_plugin_and_respects_overrides(
    tmp_path, monkeypatch,
):
    (tmp_path / "test_demo.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8",
    )
    cfg = Config()
    cfg.allow_shell = True
    cfg.log_events = False
    cfg.log_sessions = False
    idx = SimpleNamespace(root=tmp_path, files={}, stale=lambda: ([], []))

    calls: list[tuple[list[str], dict]] = []

    def fake_run_xdist(argv, **kw):
        calls.append((list(argv), dict(kw.get("env") or {})))
        if len(calls) == 1:
            return (
                4,
                "ERROR: usage: pytest [options]\n"
                "pytest: error: unrecognized arguments: -n auto\n",
                "",
                0.01,
            )
        return (0, "1 passed in 0.01s\n", "", 0.01)

    monkeypatch.setattr(execution_mod.proc, "run", fake_run_xdist)
    out = tools.tool_run(idx, cfg, "python -m pytest test_demo.py -x -q")
    assert len(calls) == 2
    assert "-o" in calls[1][0] and "addopts=" in calls[1][0]
    assert "EXIT: 0 (OK)" in out
    assert "automatically retried" in out
    assert "-o addopts=" in out

    # Plugin import error sets PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 on retry:
    calls.clear()

    def fake_run_import_err(argv, **kw):
        calls.append((list(argv), dict(kw.get("env") or {})))
        if len(calls) == 1:
            return (3, "INTERNALERROR> Error importing plugin 'xdist'\n", "", 0.01)
        return (0, "1 passed in 0.01s\n", "", 0.01)

    monkeypatch.setattr(execution_mod.proc, "run", fake_run_import_err)
    out_imp = tools.tool_run(idx, cfg, "pytest test_demo.py")
    assert len(calls) == 2
    assert calls[1][1].get("PYTEST_DISABLE_PLUGIN_AUTOLOAD") == "1"
    assert "EXIT: 0 (OK)" in out_imp
    assert "automatically retried" in out_imp

    # Already has -o / --override-ini / -p -> must NOT retry:
    for override_cmd in (
        "python -m pytest -o addopts= test_demo.py",
        "pytest --override-ini=addopts= test_demo.py",
        "pytest -p no:xdist test_demo.py",
    ):
        calls.clear()
        out_ovr = tools.tool_run(idx, cfg, override_cmd)
        assert len(calls) == 1, f"should not retry: {override_cmd}"
        assert "automatically retried" not in out_ovr

    # Normal test assertion failure (exit 1) -> must NOT retry:
    calls.clear()
    monkeypatch.setattr(
        execution_mod.proc, "run",
        lambda argv, **kw: (
            calls.append((list(argv), {})),
            (1, "FAILED test_demo.py::test_ok - AssertionError\n", "", 0.01),
        )[1],
    )
    out_fail = tools.tool_run(idx, cfg, "pytest test_demo.py")
    assert len(calls) == 1
    assert "EXIT: 1 (FAILED)" in out_fail
    assert "automatically retried" not in out_fail


def test_tool_run_auto_retries_real_pytest_on_missing_plugin_addopts(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "--cov=nonexistent_pkg"\n',
        encoding="utf-8",
    )
    (tmp_path / "test_demo.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8",
    )
    cfg = Config()
    cfg.allow_shell = True
    cfg.log_events = False
    cfg.log_sessions = False
    idx = SimpleNamespace(root=tmp_path, files={}, stale=lambda: ([], []))

    out = tools.tool_run(idx, cfg, f"{sys.executable} -m pytest test_demo.py -x -q")
    assert "EXIT: 0 (OK)" in out, out
    assert "automatically retried" in out, out
    assert "-o addopts=" in out, out


# ===================================================================== 3 ====
# Gate _code_shaped_prose on write-capable sessions


def test_readonly_subagent_allows_code_blocks_in_audit_report(tmp_path):
    audit_report = (
        "Audit findings in `a.py`:\n"
        "```python\n"
        "def a():\n"
        "    return 1\n"
        "```\n"
        "No broad except blocks found."
    )
    events: list[tuple[str, dict]] = []
    client = _ScriptedClient([
        [("read", {"file": "a.py"})],
        {"content": audit_report},
        {"content": audit_report},
    ])
    _root, agent = _make_agent(tmp_path, client, _subagent_readonly=True)
    res = run_interleaved(
        agent, "audit a.py", apply=False,
        on_event=lambda k, f: events.append((k, f)),
    )
    assert res.stop_reason == STOP_TEXT
    assert res.error == ""
    assert "Audit findings" in res.summary
    assert not any(
        k == "schema_error" and f.get("protocol") == "code_prose"
        for k, f in events
    )


def test_write_capable_session_still_rejects_code_shaped_prose(tmp_path):
    events: list[tuple[str, dict]] = []
    client = _ScriptedClient([
        {"content": "```python\ndef a():\n    return 2\n```"},
    ])
    _root, agent = _make_agent(tmp_path, client)
    res = run_interleaved(
        agent, "update a.py", apply=False,
        on_event=lambda k, f: events.append((k, f)),
    )
    assert not res.ok
    assert res.stop_reason == STOP_ERROR
    assert "edit_file/write_file" in res.error
    assert any(
        k == "schema_error" and f.get("protocol") == "code_prose"
        for k, f in events
    )


# ===================================================================== 4 ====
# Flexible task tool `tasks` normalization


def test_normalize_task_step_args_accepts_string_items_and_content_aliases():
    # String entry in `tasks` (real Qwen4-35B failure) inherits role/profile/scope for single task:
    norm_str = schema_mod.normalize_task_step_args({
        "role": "explore",
        "profile": "qwen9_local",
        "evidence_scope": ["pedacito/interleaved.py"],
        "content": "top-level overview",
        "tasks": ["List every broad except block in pedacito/interleaved.py"],
    })
    assert len(norm_str["tasks"]) == 1
    assert norm_str["tasks"][0] == {
        "role": "explore",
        "content": "List every broad except block in pedacito/interleaved.py",
        "profile": "qwen9_local",
        # WP-91103A: normalized task dicts always carry the (possibly empty)
        # per-item thinking level; no override was set here, so it stays "".
        "thinking_level": "",
        "evidence_scope": ("pedacito/interleaved.py",),
        "session_id": "",
    }
    assert norm_str["thinking_level"] == ""

    # Alias keys in `tasks` dicts and top-level `step`:
    for alias in ("goal", "prompt", "task", "description"):
        norm_top = schema_mod.normalize_task_step_args({alias: f"via {alias}"})
        assert norm_top["content"] == f"via {alias}"

        norm_item = schema_mod.normalize_task_step_args({
            "role": "explore",
            "tasks": [{alias: f"item via {alias}"}],
        })
        assert norm_item["tasks"][0]["content"] == f"item via {alias}"

    # Canonical `content` / `brief` take precedence over aliases:
    norm_prec = schema_mod.normalize_task_step_args({
        "content": "canonical",
        "goal": "fallback",
        "tasks": [{"brief": "brief wins", "goal": "ignored"}],
    })
    assert norm_prec["content"] == "canonical"
    assert norm_prec["tasks"][0]["content"] == "brief wins"


def test_normalize_task_step_args_preserves_disjoint_scope_and_type_validation():
    # Multiple string tasks do NOT duplicate top-level evidence_scope,
    # so validate_disjoint_scopes still enforces explicit disjoint scopes:
    norm_multi = schema_mod.normalize_task_step_args({
        "role": "explore",
        "evidence_scope": ["pedacito/"],
        "tasks": ["inspect a", "inspect b"],
    })
    assert [t["evidence_scope"] for t in norm_multi["tasks"]] == [(), ()]
    specs = [
        subagent_mod.SubagentSpec(
            role=t["role"], brief=t["content"], evidence_scope=t["evidence_scope"],
        )
        for t in norm_multi["tasks"]
    ]
    with pytest.raises(ValueError, match="disjoint evidence_scope"):
        subagent_mod.validate_disjoint_scopes(specs)

    # Non-dict / non-str items and blank strings are still rejected:
    for bad in (123, None, ["nested"], "", "   "):
        with pytest.raises(ValueError, match="each entry in `tasks`"):
            schema_mod.normalize_task_step_args({"tasks": [bad]})
