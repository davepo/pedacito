"""WP-9306 workstream B: execution reductions (plan §3/§7 matrix).

Covers the opt-in economy execution reductions wired onto the frozen
``EconomyExecutionState`` interface: admission before spawn/send, durable
root identity, descendant/scheduled/campaign inheritance, shared bounded
read dedup (unchanged vs changed same-size reads, overlays, ranges, denied
reads, compaction restore, retained assertion/range), stable prefixes,
simple task without planning, bounded no-progress, concurrent child limits,
exactly-once effects, escalation gating and counter exposure.

Every test is offline and deterministic; no model calls, no network.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import index as index_mod
from pedacito import interleaved
from pedacito.agent import Agent
from pedacito.config import Config
from pedacito.interleaved import (ToolCall, _Gates, _ToolRunner,
                                  build_tool_schemas, run_interleaved)
from pedacito.session_ctx import (EconomyExecutionLimits,
                                  EconomyExecutionState, economy_state_for_cfg)
from pedacito.tools import navigation as nav

PRICING = (
    "def bulk_discount(quantity):\n"
    "    if quantity > 10:\n"
    "        return 0.1\n"
    "    return 0.0\n"
    "\n"
    "\n"
    "def total(price, quantity):\n"
    "    return price * quantity * (1 - bulk_discount(quantity))\n"
)
BASE_FILES = {
    "pricing.py": PRICING,
    "conftest.py": "",
    "tests/test_pricing.py": (
        "from pricing import bulk_discount\n"
        "\n"
        "def test_threshold():\n"
        "    assert bulk_discount(10) == 0.1\n"),
}


class ScriptedTools:
    """A native `chat_tools` model double; records every request."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests: list[tuple[list, list]] = []

    def chat_tools(self, messages, tools, max_tokens, **kw):
        import copy as _copy
        self.requests.append((_copy.deepcopy(messages), _copy.deepcopy(tools)))
        n = len(self.requests) - 1
        step = self.steps[n] if n < len(self.steps) \
            else [("finish", {"summary": "script exhausted"})]
        return {"content": "", "usage": {"completion_tokens": 20},
                "tool_calls": [
                    {"id": f"call_{n}_{i}", "type": "function",
                     "function": {"name": name,
                                  "arguments": json.dumps(args)}}
                    for i, (name, args) in enumerate(step)]}


def make_env(tmp_path, steps, *, limits=None, economy=True, **cfg_attrs):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in BASE_FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.sources = {}
    for k, v in cfg_attrs.items():
        setattr(cfg, k, v)
    if economy:
        cfg._economy_execution_state = EconomyExecutionState(
            limits=limits or EconomyExecutionLimits())
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    client = ScriptedTools(steps)
    return root, cfg, client, Agent(idx, client, cfg)


def read_call(file="pricing.py", **kw):
    return ToolCall(id="c1", name="read",
                    arguments={"file": file, **kw})


# ---------------------------------------------------------------------------
# Opt-in inertness + economy on/off semantics unaffected
# ---------------------------------------------------------------------------

def test_helpers_inert_without_economy_state(tmp_path):
    cfg = Config()
    cfg._root = str(tmp_path)
    assert nav.economy_state(cfg) is None
    assert nav.economy_read_cache(cfg) is None
    assert nav.failure_log_for(cfg) is None
    state, allowed = nav.economy_child_gate(cfg)
    assert state is None and allowed
    state, allowed = nav.economy_fan_out_gate(cfg)
    assert state is None and allowed
    assert nav.economy_escalation_gate(cfg)[0] is True
    assert nav.economy_spill_note(cfg, "FAILED x") == ""


def test_economy_on_off_same_semantics(tmp_path):
    steps = [[("read", {"file": "pricing.py"})],
             [("finish", {"summary": "done"})]]
    off_root, off_cfg, off_client, off_agent = make_env(
        tmp_path / "off", steps, economy=False)
    on_root, on_cfg, on_client, on_agent = make_env(
        tmp_path / "on", steps, economy=True,
        limits=EconomyExecutionLimits(max_tool_calls=50,
                                      max_provider_attempts=50,
                                      max_repeated_identical_calls=20))
    r_off = run_interleaved(off_agent, "inspect", apply=False)
    r_on = run_interleaved(on_agent, "inspect", apply=False)
    assert r_off.stop_reason == r_on.stop_reason == "finish"
    assert r_off.changed_files == r_on.changed_files == []
    # read + finish: identical tool-call accounting with economy on/off.
    assert r_off.tool_calls == r_on.tool_calls == 2
    # The on-run still exposed its objective counters (observations only).
    assert on_cfg._economy_execution_state.tool_calls == 1


# ---------------------------------------------------------------------------
# Admission before spawn/send
# ---------------------------------------------------------------------------

def test_provider_attempt_admission_enforced_before_send(tmp_path):
    steps = [[("read", {"file": "pricing.py"})],
             [("finish", {"summary": "done"})]]
    root, cfg, client, agent = make_env(
        tmp_path, steps,
        limits=EconomyExecutionLimits(max_provider_attempts=1))
    res = run_interleaved(agent, "inspect", apply=False)
    state = cfg._economy_execution_state
    assert state.attempts_used == 1
    assert len(client.requests) == 1        # the bound stopped the second send
    assert res.stop_reason == interleaved.STOP_ECONOMY_LIMIT
    assert "economy" in res.error


def test_tool_call_admission_enforced_before_run(tmp_path):
    steps = [[("read", {"file": "pricing.py"})],
             [("grep", {"pattern": "total"})],
             [("finish", {"summary": "done"})]]
    root, cfg, client, agent = make_env(
        tmp_path, steps,
        limits=EconomyExecutionLimits(max_tool_calls=1))
    events = []
    res = run_interleaved(agent, "inspect", apply=False,
                          on_event=lambda kind, **f: events.append(kind))
    state = cfg._economy_execution_state
    assert state.tool_calls == 1            # only the admitted call consumed
    # The refused call produced the economy bound observation, not a success.
    transcript_text = json.dumps(res.transcript, default=str)
    assert "economy execution bound reached" in transcript_text


def test_repeated_identical_calls_bounded_no_progress(tmp_path):
    steps = [[("read", {"file": "pricing.py"})],
             [("read", {"file": "pricing.py"})],
             [("read", {"file": "pricing.py"})],
             [("finish", {"summary": "done"})]]
    root, cfg, client, agent = make_env(
        tmp_path, steps,
        limits=EconomyExecutionLimits(max_repeated_identical_calls=1))
    res = run_interleaved(agent, "inspect", apply=False)
    state = cfg._economy_execution_state
    assert state.repeated_identical_calls >= 2
    assert res.stop_reason == interleaved.STOP_ECONOMY_LIMIT
    assert "economy repeated-identical-call" in res.error


# ---------------------------------------------------------------------------
# Read dedup (shared bounded cache)
# ---------------------------------------------------------------------------

def _runner(tmp_path, cfg, root):
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    client = ScriptedTools([])
    agent = Agent(idx, client, cfg)
    ws = interleaved.VirtualWorkspace(root, cfg=cfg, apply=False)
    schemas = build_tool_schemas(cfg, apply=False)
    return _ToolRunner(agent, ws, schemas, lambda *a, **k: None,
                       _Gates(ws, cfg), attempt_id=1)


def test_read_dedup_unchanged_repeat_returns_reference(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pricing.py").write_text(PRICING, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg._economy_execution_state = EconomyExecutionState()
    runner = _runner(tmp_path, cfg, root)
    state = cfg._economy_execution_state
    first = runner.run(read_call())
    assert "economy read-dedup" not in first.text
    key = first.economy_read_key
    assert key
    nav.register_read_in_context(state.state_id, key)
    second = runner.run(read_call())
    assert "economy read-dedup" in second.text
    assert "not re-sent" in second.text
    assert state.dedup_read_bytes > 0
    assert state.duplicated_read_bytes > 0


def test_read_dedup_changed_same_size_is_a_miss(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    path = root / "pricing.py"
    path.write_text(PRICING, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg._economy_execution_state = EconomyExecutionState()
    runner = _runner(tmp_path, cfg, root)
    state = cfg._economy_execution_state
    first = runner.run(read_call())
    nav.register_read_in_context(state.state_id, first.economy_read_key)
    # External edit with the SAME byte size: content hash changes -> miss.
    assert len(PRICING) == len(PRICING.replace("0.1", "0.2"))
    path.write_text(PRICING.replace("0.1", "0.2"), encoding="utf-8")
    second = runner.run(read_call())
    assert "economy read-dedup" not in second.text
    assert "0.2" in second.text             # actual changed text restored
    assert first.economy_read_key != second.economy_read_key


def test_read_dedup_range_change_is_a_miss(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pricing.py").write_text(PRICING, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg._economy_execution_state = EconomyExecutionState()
    runner = _runner(tmp_path, cfg, root)
    state = cfg._economy_execution_state
    first = runner.run(read_call(start_line=1, end_line=3))
    nav.register_read_in_context(state.state_id, first.economy_read_key)
    second = runner.run(read_call(start_line=2, end_line=4))
    assert "economy read-dedup" not in second.text
    assert first.economy_read_key != second.economy_read_key


def test_read_dedup_staged_overlay_changes_content(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pricing.py").write_text(PRICING, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg._economy_execution_state = EconomyExecutionState()
    runner = _runner(tmp_path, cfg, root)
    state = cfg._economy_execution_state
    first = runner.run(read_call())
    nav.register_read_in_context(state.state_id, first.economy_read_key)
    # A staged edit (overlay) changes the read content at the same revision
    # family: the content hash carries the change -> miss, actual text shown.
    edit = runner.run(ToolCall(
        id="e1", name="edit_file",
        arguments={"file": "pricing.py", "search": "return 0.1",
                   "replace": "return 0.25"}))
    assert edit.ok, edit.text
    third = runner.run(read_call())
    assert "economy read-dedup" not in third.text
    assert "0.25" in third.text


def test_read_dedup_denied_read_never_cached(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pricing.py").write_text(PRICING, encoding="utf-8")
    (root / ".env").write_text("SECRET=1", encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg._economy_execution_state = EconomyExecutionState()
    runner = _runner(tmp_path, cfg, root)
    state = cfg._economy_execution_state
    denied = runner.run(read_call(file=".env"))
    assert not denied.ok
    assert state.dedup_read_bytes == 0      # no dedup benefit claimed
    assert denied.economy_read_key == ()


def test_read_dedup_compaction_restores_actual_text(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pricing.py").write_text(PRICING, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg._economy_execution_state = EconomyExecutionState()
    runner = _runner(tmp_path, cfg, root)
    state = cfg._economy_execution_state
    first = runner.run(read_call())
    nav.register_read_in_context(state.state_id, first.economy_read_key)
    assert "economy read-dedup" in runner.run(read_call()).text
    # Compaction invalidates the in-context registry: the next identical read
    # restores the actual text (and re-registers it).
    nav.clear_read_context(state.state_id)
    restored = runner.run(read_call())
    assert "economy read-dedup" not in restored.text
    assert "def bulk_discount" in restored.text
    nav.register_read_in_context(state.state_id, restored.economy_read_key)
    assert "economy read-dedup" in runner.run(read_call()).text


def test_read_dedup_shared_between_tool_read_and_runner(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pricing.py").write_text(PRICING, encoding="utf-8")
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg._economy_execution_state = EconomyExecutionState()
    idx = index_mod.build([str(root)], cfg, client=None, summarise=False,
                          root=root, verbose=False)
    # `tool_read` serves first and registers the key in context.
    text = nav.tool_read(idx, cfg, "pricing.py", 1, 0)
    assert "economy read-dedup" not in text
    # The interleaved runner path shares the same bounded cache.
    runner = _runner(tmp_path, cfg, root)
    state = cfg._economy_execution_state
    again = runner.run(read_call())
    assert "economy read-dedup" in again.text
    assert state.dedup_read_bytes > 0


def test_read_dedup_integration_reference_in_run(tmp_path):
    steps = [[("read", {"file": "pricing.py"})],
             [("read", {"file": "pricing.py"})],
             [("finish", {"summary": "done"})]]
    root, cfg, client, agent = make_env(tmp_path, steps)
    res = run_interleaved(agent, "inspect", apply=False)
    assert res.stop_reason == "finish"
    texts = [json.dumps(r, default=str) for r in res.transcript]
    assert any("economy read-dedup" in t for t in texts)
    assert cfg._economy_execution_state.dedup_read_bytes > 0


# ---------------------------------------------------------------------------
# Stable prefixes (deterministic schema ordering, no request diagnostics)
# ---------------------------------------------------------------------------

def test_prefix_stability_byte_identical(tmp_path):
    steps = [[("read", {"file": "pricing.py"})],
             [("finish", {"summary": "done"})]]
    root, cfg, client, agent = make_env(tmp_path, steps)
    run_interleaved(agent, "inspect", apply=False)
    assert len(client.requests) == 2
    first_msgs, first_tools = client.requests[0]
    second_msgs, second_tools = client.requests[1]
    # System prompt + tool schema are the reusable prefix: byte-identical
    # across turns of the run (stable cacheable prefix).
    assert first_msgs[0] == second_msgs[0]
    assert json.dumps(first_tools, sort_keys=True) == \
        json.dumps(second_tools, sort_keys=True)
    # Deterministic ordering: the same config yields the same schema bytes.
    again = build_tool_schemas(cfg, apply=False)
    assert json.dumps(again, sort_keys=True) == \
        json.dumps(first_tools, sort_keys=True)
    # The system prompt is deterministic (no clock, no counters): two builds
    # from the same config are byte-identical.
    from pedacito.interleaved import build_system_prompt
    s1 = build_system_prompt(cfg, again, native=True, root=root)
    s2 = build_system_prompt(cfg, build_tool_schemas(cfg, apply=False),
                             native=True, root=root)
    assert s1 == s2


# ---------------------------------------------------------------------------
# Deterministic first: no extra paid planner/fan-out for simple tasks
# ---------------------------------------------------------------------------

def test_simple_task_never_calls_planner(tmp_path):
    steps = [[("finish", {"summary": "done"})]]
    root, cfg, client, agent = make_env(tmp_path, steps)
    run_interleaved(agent, "inspect", apply=False)
    state = cfg._economy_execution_state
    assert state.planner_calls == 0
    assert len(client.requests) == 1        # no planning/fan-out request


def test_planner_gate_admission_and_avoided_counter():
    cfg = Config()
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(max_provider_attempts=0))
    state, allowed = nav.economy_planner_gate(cfg)
    assert not allowed
    assert state.avoided_planner_calls == 1
    state, allowed = nav.economy_planner_gate(cfg)
    assert not allowed
    assert state.avoided_planner_calls == 2


def test_planner_gate_inert_without_economy():
    cfg = Config()
    state, allowed = nav.economy_planner_gate(cfg)
    assert state is None and allowed


# ---------------------------------------------------------------------------
# Descendants / scheduled retries / campaign phases inherit the same root
# ---------------------------------------------------------------------------

def test_descendants_inherit_same_root_allowances(tmp_path):
    from pedacito import subagent
    from pedacito.tools import execution as exec_mod
    root = tmp_path / "proj"
    root.mkdir()
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    state = EconomyExecutionState(
        limits=EconomyExecutionLimits(max_children=2), root_id="root-x")
    cfg._economy_execution_state = state
    # subagent.child_config (helper `task` path)
    child_cfg = subagent.child_config(cfg)
    assert child_cfg._economy_execution_state is state
    assert child_cfg._economy_execution_state.root_id == "root-x"
    # tools/execution._build_child_cfg (dispatched task path)
    built = exec_mod._build_child_cfg(cfg, "explore", None, "",
                                      root=root, parent_cfg=cfg)
    assert built._economy_execution_state is state
    # derive_child never grants fresh allowances
    derived = state.derive_child()
    assert derived is state
    assert derived.children_spawned == state.children_spawned


def test_scheduled_retry_and_campaign_phase_inherit(tmp_path):
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    state = EconomyExecutionState(root_id="root-sched")
    cfg._economy_execution_state = state
    # The scheduler inheritance helper is a no-op on the same root object:
    # a scheduled retry keeps the same allowances, never a fresh budget.
    nav.inherit_economy_state(cfg, cfg)
    assert cfg._economy_execution_state is state
    # A campaign phase cfg built with copy.copy aliases the same live state.
    phase_cfg = copy.copy(cfg)
    assert phase_cfg._economy_execution_state is state
    nav.inherit_economy_state(cfg, phase_cfg)
    assert phase_cfg._economy_execution_state.root_id == "root-sched"
    # Durable identity survives restart: the dict snapshot restores the same
    # root identity and counters.
    state.tool_calls = 7
    snapshot = state.to_dict()
    restored_cfg = Config()
    restored_cfg._economy_execution_state = snapshot
    restored = economy_state_for_cfg(restored_cfg)
    assert restored is not None
    assert restored.root_id == "root-sched"
    assert restored.tool_calls == 7


def test_durable_root_identity_roundtrip():
    state = EconomyExecutionState(root_id="root-dur")
    state.record_provider_request()
    state.record_provider_request()
    state.tool_calls = 3
    restored = EconomyExecutionState.from_dict(state.to_dict())
    assert restored.root_id == "root-dur"
    assert restored.provider_requests == 2
    assert restored.tool_calls == 3
    assert restored.limits == state.limits


# ---------------------------------------------------------------------------
# Concurrent child limits + exactly-once effects
# ---------------------------------------------------------------------------

def test_concurrent_child_and_fan_out_limits():
    cfg = Config()
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(max_children=1,
                                      max_concurrent_fan_out=1))
    state, ok1 = nav.economy_child_gate(cfg)
    assert ok1
    _state, ok2 = nav.economy_child_gate(cfg)
    assert not ok2                       # second child refused
    _s, fok1 = nav.economy_fan_out_gate(cfg)
    assert fok1
    _s, fok2 = nav.economy_fan_out_gate(cfg)
    assert not fok2                      # concurrent fan-out bound
    state.release_fan_out()
    _s, fok3 = nav.economy_fan_out_gate(cfg)
    assert fok3                          # slot released -> admitted


def test_tool_task_refused_over_child_bound(tmp_path):
    from pedacito import subagent
    root = tmp_path / "proj"
    root.mkdir()
    cfg = Config()
    cfg.log_events = False
    cfg.sources = {}
    cfg._root = str(root)
    cfg.allow_subagents = True
    cfg.fork_subagents = True
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(max_children=0))
    out = subagent.tool_task(None, cfg, object(), "look at pricing.py")
    assert out.startswith("ERROR: economy execution bound reached")
    assert "child budget" in out


def test_exactly_once_effects_preserved_with_economy(tmp_path):
    # The committed-effect ledger keys on (request key, call id, name,
    # arguments): one replayed identity must commit its effect exactly once.
    edit = {"file": "pricing.py", "search": "return 0.1",
            "replace": "return 0.2"}
    steps = [[("edit_file", edit)], [("edit_file", edit)],
             [("finish", {"summary": "done"})]]

    class FixedIdTools:
        """Native double whose edit turns replay ONE call identity."""

        def __init__(self):
            self.steps = steps
            self.requests = []

        def chat_tools(self, messages, tools, max_tokens, **kw):
            import copy as _copy
            self.requests.append((_copy.deepcopy(messages),
                                  _copy.deepcopy(tools)))
            n = len(self.requests) - 1
            step = self.steps[n] if n < len(self.steps) \
                else [("finish", {"summary": "done"})]
            call_id = "effect-call-1" if step and step[0][0] == "edit_file" \
                else f"call_{n}_0"
            return {"content": "", "usage": {"completion_tokens": 20},
                    "tool_calls": [
                        {"id": call_id, "type": "function",
                         "function": {"name": name,
                                      "arguments": json.dumps(args)}}
                        for name, args in step]}

    root, cfg, client, agent = make_env(
        tmp_path, [], economy=True,
        limits=EconomyExecutionLimits(max_repeated_identical_calls=5))
    client = FixedIdTools()
    agent.client = client
    cfg._effect_ledger_path = str(tmp_path / "effects.json")
    cfg._root_task_id = "root-effect"
    res = run_interleaved(agent, "fix", apply=False)
    state = cfg._economy_execution_state
    assert res.stop_reason == "finish"
    assert res.changed_files == ["pricing.py"]
    # The effect ledger kept the effect exactly-once: the replayed identity
    # returns the ORIGINAL staged result. A re-run would fail ("return 0.1"
    # no longer exists after the first edit staged "return 0.2").
    edit_results = [str(m.get("content") or "") for m in res.transcript
                    if m.get("role") == "tool"
                    and m.get("name") == "edit_file"]
    assert len(edit_results) == 2
    assert edit_results[0] == edit_results[1]
    assert "STAGED" in edit_results[0]
    assert "ERROR" not in edit_results[1]
    # Economy admission observes execution: the replayed identity never
    # re-executes, so only the first call consumed the tool-call budget.
    assert state.tool_calls == 1


# ---------------------------------------------------------------------------
# Escalation gating + compact failure history + output bounds
# ---------------------------------------------------------------------------

def test_escalation_gate_requires_concrete_evidence():
    cfg = Config()
    cfg._economy_execution_state = EconomyExecutionState(
        limits=EconomyExecutionLimits(max_escalations=1))
    allowed, reason, record = nav.economy_escalation_gate(cfg)
    assert not allowed
    assert "concrete failed check" in reason
    allowed, reason, record = nav.economy_escalation_gate(
        cfg, failed_check="tests/test_pricing.py::test_threshold FAILED")
    assert allowed and reason == "failed_check"
    allowed, reason, record = nav.economy_escalation_gate(
        cfg, failed_check="another check")
    assert not allowed and "budget exhausted" in reason
    assert record.get("root_id") == cfg._economy_execution_state.root_id
    assert "remaining_limits" in record


def test_failure_log_bounded_and_redacted():
    cfg = Config()
    cfg._economy_execution_state = EconomyExecutionState(root_id="root-log")
    log = nav.failure_log_for(cfg)
    for i in range(30):
        log.record("run_test", f"failure number {i} " + "x" * 500,
                   source_range=f"pricing.py:{i}")
    entries = log.entries()
    assert len(entries) <= nav._ECONOMY_FAILURE_HISTORY_MAX
    assert all(len(e["detail"]) <= 240 for e in entries)
    record = log.redacted_record(cfg._economy_execution_state)
    assert record["root_id"] == "root-log"
    assert set(record["remaining_limits"]) == {
        "provider_attempts", "tool_calls", "escalations"}


def test_output_bounds_keep_failure_evidence(tmp_path):
    cfg = Config()
    cfg._root = str(tmp_path)
    cfg.sources = {}
    cfg._economy_execution_state = EconomyExecutionState()
    failure = (
        "=========================== FAILURES ===========================\n"
        "_________________________ test_threshold _________________________\n"
        "\n    def test_threshold():\n"
        ">       assert bulk_discount(10) == 0.1\n"
        "E       assert 0.0 == 0.1\n"
        "\nFAILED tests/test_pricing.py::test_threshold - assert 0.0 == 0.1\n"
        + "x" * 20000)
    stub = nav.spill_observation(cfg, failure, "run_test", 12000)
    assert ".pedacito/scratch/" in stub        # oversized log in scratch
    note = nav.economy_spill_note(cfg, failure)
    assert "FAILED tests/test_pricing.py::test_threshold" in note
    assert "assert" in note
    # The failing assertion survives the truncation boundary.
    assert "assert" in stub or "FAILED" in stub
    # Inert without the economy state.
    plain = Config()
    plain._root = str(tmp_path)
    plain.sources = {}
    assert nav.economy_spill_note(plain, failure) == ""


def test_extract_failure_identifiers():
    ids = nav.extract_failure_identifiers(
        "FAILED tests/test_a.py::test_b - assert 1 == 2\n"
        "E   assert 1 == 2\n"
        "ValueError: bad\n"
        "passed, 1 failed", limit=8)
    assert any("FAILED tests/test_a.py::test_b" in i for i in ids)
    assert any("assert 1 == 2" in i for i in ids)


# ---------------------------------------------------------------------------
# Counter exposure
# ---------------------------------------------------------------------------

def test_counters_exposed_as_events(tmp_path):
    steps = [[("read", {"file": "pricing.py"})],
             [("finish", {"summary": "done"})]]
    root, cfg, client, agent = make_env(tmp_path, steps)
    seen = []
    run_interleaved(agent, "inspect", apply=False,
                    on_event=lambda kind, fields=None: seen.append(
                        (kind, dict(fields or {}))))
    kinds = [k for k, _ in seen]
    assert "economy_counters" in kinds
    payload = [f for k, f in seen if k == "economy_counters"][-1]
    for key in ("provider_requests", "tool_calls", "duplicated_read_bytes",
                "tool_output_bytes", "planner_calls", "retries",
                "reasoning_tokens_used", "fan_out_active"):
        assert key in payload