"""WP-9311 (11B): 8K/16K context budgeting, byte-identical prefix invariant,
diagnostic ref compression/invalidation/rehydration, and redacted context
inspector (N0-C4, N0-C5).
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import events, trace_store  # noqa: E402
from pedacito.context_manager import (  # noqa: E402
    ContextAllocation,
    ContextManager,
    DiagnosticRefStore,
    allocate_context_budget,
    build_context_inspector,
    compress_diagnostic_ref,
    invalidate_diagnostic_ref,
    is_diagnostic_ref_valid,
    prefix_hash,
    prefix_sha256,
    rehydrate_diagnostic_refs,
    serialized_prefix_bytes,
)


# ---------------------------------------------------------------------------
# 1. 8K / 16K context budget allocation, pins, and infeasibility reporting
# ---------------------------------------------------------------------------

def test_allocate_context_budget_8k_and_16k_compartments():
    alloc_8k = allocate_context_budget(
        8192,
        stable_prefix_tokens=1600,
        tool_tokens=900,
        task_tokens=500,
        generation_reserve=1500,
    )
    assert isinstance(alloc_8k, ContextAllocation)
    assert alloc_8k.feasible is True
    assert alloc_8k.stable_prefix == 1600
    assert alloc_8k.tools == 900
    assert alloc_8k.task == 500
    assert alloc_8k.generation_headroom == 1500
    assert alloc_8k.source > 0
    assert alloc_8k.checks > 0
    assert (
        alloc_8k.stable_prefix
        + alloc_8k.tools
        + alloc_8k.task
        + alloc_8k.source
        + alloc_8k.checks
        + alloc_8k.generation_headroom
        == 8192
    )

    alloc_16k = allocate_context_budget(
        16384,
        stable_prefix_tokens=1600,
        tool_tokens=900,
        task_tokens=500,
        generation_reserve=2500,
    )
    assert alloc_16k.feasible is True
    assert alloc_16k.source > alloc_8k.source
    assert alloc_16k.checks > alloc_8k.checks
    assert (
        alloc_16k.stable_prefix
        + alloc_16k.tools
        + alloc_16k.task
        + alloc_16k.source
        + alloc_16k.checks
        + alloc_16k.generation_headroom
        == 16384
    )


def test_allocate_context_budget_preserves_pins_and_balances_source_and_checks():
    pins = [
        {"source": "pedacito/auth.py", "tokens": 1100, "bucket": "source", "reason": "pinned @auth.py"},
        {"source": "pytest:auth", "tokens": 350, "bucket": "checks", "reason": "failing test"},
    ]
    candidates = [
        {"source": "pedacito/db.py", "tokens": 1200, "bucket": "source", "priority": 10, "reason": "caller"},
        {"source": "pedacito/extra.py", "tokens": 1400, "bucket": "source", "priority": 1, "reason": "distant"},
        {"source": "ruff:lint", "tokens": 450, "bucket": "checks", "priority": 5, "reason": "lint check"},
    ]
    alloc = allocate_context_budget(
        8192,
        stable_prefix_tokens=1600,
        tool_tokens=900,
        task_tokens=500,
        generation_reserve=1500,
        pins=pins,
        candidates=candidates,
    )
    assert alloc.feasible is True
    assert alloc.infeasible_pins == ()

    included_sources = {item["source"]: item for item in alloc.included}
    omitted_sources = {item["source"]: item for item in alloc.omitted}

    assert "pedacito/auth.py" in included_sources
    assert included_sources["pedacito/auth.py"]["pinned"] is True
    assert "pytest:auth" in included_sources
    assert included_sources["pytest:auth"]["pinned"] is True
    assert "pedacito/db.py" in included_sources
    assert "ruff:lint" in included_sources
    assert "pedacito/extra.py" in omitted_sources
    assert alloc.total_allocated <= 8192
    assert alloc.source >= alloc.source_used
    assert alloc.checks >= alloc.checks_used


def test_allocate_context_budget_reports_infeasible_pins_explicitly():
    # Remaining dynamic budget: 8192 - (2000 + 1000 + 1000 + 2500) = 1692
    alloc = allocate_context_budget(
        8192,
        stable_prefix_tokens=2000,
        tool_tokens=1000,
        task_tokens=1000,
        generation_reserve=2500,
        pins=[
            {"source": "small_pin.py", "tokens": 500, "bucket": "source"},
            {"source": "giant_pin.py", "tokens": 1800, "bucket": "source"},
        ],
    )
    assert alloc.feasible is False
    assert alloc.infeasible_pins
    assert alloc.infeasible_pins[0]["source"] == "giant_pin.py"
    assert "1800" in alloc.infeasible_pins[0]["reason"]
    assert "1192" in alloc.infeasible_pins[0]["reason"]
    assert "giant_pin.py" in alloc.infeasible_reason
    assert any(item["source"] == "small_pin.py" and item["pinned"] for item in alloc.included)
    assert any(item["source"] == "giant_pin.py" and "infeasible_pin" in item["reason"] for item in alloc.omitted)

    # Fixed overhead exceeding window also reports explicit infeasibility for pins.
    over_fixed = allocate_context_budget(
        8192,
        stable_prefix_tokens=5000,
        tool_tokens=2000,
        task_tokens=1000,
        generation_reserve=1000,
        pins=[{"source": "a.py", "tokens": 100}],
    )
    assert over_fixed.feasible is False
    assert "exceed context_window" in over_fixed.infeasible_reason
    assert len(over_fixed.infeasible_pins) == 1
    assert over_fixed.infeasible_pins[0]["source"] == "a.py"


# ---------------------------------------------------------------------------
# 2. Byte-identical serialized prefix invariant (N0-C5)
# ---------------------------------------------------------------------------

def test_serialized_prefix_bytes_and_sha256_parity_across_turns_and_flag_off():
    tools = [
        {"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "edit", "parameters": {"type": "object"}}},
    ]
    messages = [
        {"role": "system", "content": "Stable system prompt\nRules: offline only."},
        {"role": "user", "content": "Fix bug in module.py"},
    ]

    base_bytes = serialized_prefix_bytes(messages, tools=tools)
    base_sha = prefix_sha256(messages, tools=tools)
    assert isinstance(base_bytes, bytes)
    assert len(base_sha) == 64
    assert base_sha == hashlib.sha256(base_bytes).hexdigest()
    assert prefix_sha256(messages) == prefix_hash(messages)

    # Default config keeps context_budget_v2=False and preserves prefix parity.
    cfg_off = config_mod.Config()
    assert cfg_off.context_budget_v2 is False
    cm_off = ContextManager(cfg_off)
    assert cm_off.budget_v2_enabled() is False

    # Simulate multi-turn growth + EoCC/fold_middle/SAC compaction + tail rehydration.
    for turn in range(6):
        messages.extend([
            {"role": "assistant", "content": f'{{"action":"read","step":{turn}}}'},
            {"role": "user", "content": f"RESULT {turn}:\n" + ("code line\n" * 60)},
        ])
        assert serialized_prefix_bytes(messages, tools=tools) == base_bytes
        assert prefix_sha256(messages, tools=tools) == base_sha

    res_fold = cm_off.compact(messages, mode="fold_middle", keep_pairs=2, max_chars=800)
    assert res_fold.prefix_preserved is True
    assert serialized_prefix_bytes(messages, tools=tools) == base_bytes
    assert prefix_sha256(messages, tools=tools) == base_sha

    res_eocc = cm_off.compact(messages, mode="eocc", anchors={"user_goal": "Fix bug"})
    assert res_eocc.prefix_preserved is True
    assert serialized_prefix_bytes(messages, tools=tools) == base_bytes
    assert prefix_sha256(messages, tools=tools) == base_sha

    # Parity holds equally when context_budget_v2=True.
    cfg_on = config_mod.Config()
    cfg_on.context_budget_v2 = True
    cm_on = ContextManager(cfg_on)
    assert cm_on.budget_v2_enabled() is True
    assert cm_on.serialized_prefix_bytes(messages, tools=tools) == base_bytes
    assert cm_on.prefix_sha256(messages, tools=tools) == base_sha

    # Injecting volatile IDs/timestamps/diagnostics into messages[0:2] or mutating
    # tool schemas MUST immediately change serialized_prefix_bytes / prefix_sha256.
    volatile_msgs = [
        {"role": "system", "content": messages[0]["content"] + "\nrequest_id=req_123"},
        messages[1],
    ]
    assert serialized_prefix_bytes(volatile_msgs, tools=tools) != base_bytes
    assert prefix_sha256(volatile_msgs, tools=tools) != base_sha

    mutated_tools = [tools[0]]
    assert serialized_prefix_bytes(messages, tools=mutated_tools) != base_bytes
    assert prefix_sha256(messages, tools=mutated_tools) != base_sha


# ---------------------------------------------------------------------------
# 3. Diagnostic compression, invalidation & rehydration
# ---------------------------------------------------------------------------

def test_diagnostic_compression_invalidation_and_rehydration(tmp_path):
    src_file = tmp_path / "app.py"
    src_text = "line1\nline2\nresult = compute(x)\nline4\n"
    src_file.write_text(src_text, encoding="utf-8")
    content_sha = hashlib.sha256(src_text.encode("utf-8")).hexdigest()

    raw_diag = (
        "app.py:3:10: error: Name 'compute' is not defined\n"
        + ("traceback detail frame\n" * 40)
        + "sk-proj-SECRET1234567890ABCDEFGHIJKL\n"
    )
    ref = compress_diagnostic_ref(
        raw_diag,
        path="./app.py",
        line_start=3,
        line_end=3,
        content_sha=content_sha,
        workspace_revision={"index_generation": 1, "git_head": "abc123", "mutation_seq": 0},
    )
    assert ref["path"] == "app.py"
    assert (ref["line_start"], ref["line_end"]) == (3, 3)
    assert ref["content_sha"] == content_sha
    assert ref["diagnostic_sha"] == hashlib.sha256(raw_diag.encode("utf-8")).hexdigest()
    assert ref["valid"] is True
    assert "traceback detail frame" not in json.dumps(ref)
    assert "sk-proj-SECRET" not in json.dumps(ref)

    # Store round-trip simulates compaction / restart / profile switch.
    store = DiagnosticRefStore()
    store.add(
        raw_diag,
        path="app.py",
        line_start=2,
        line_end=4,
        content_sha=content_sha,
        workspace_revision={"index_generation": 1, "git_head": "abc123", "mutation_seq": 0},
    )
    reloaded = DiagnosticRefStore.from_json(store.to_json())

    rehydrated = reloaded.rehydrate(
        root=tmp_path,
        current_workspace_revision={"index_generation": 1, "git_head": "abc123", "mutation_seq": 0},
    )
    assert len(rehydrated) == 1
    assert rehydrated[0]["rehydrated"] is True
    assert "result = compute(x)" in rehydrated[0]["rehydrated_text"]

    # Mutating workspace revision invalidates the compressed ref.
    assert is_diagnostic_ref_valid(
        ref,
        current_content_sha=content_sha,
        current_workspace_revision={"index_generation": 1, "git_head": "abc123", "mutation_seq": 1},
    ) is False
    stale_by_rev = rehydrate_diagnostic_refs(
        [ref],
        root=tmp_path,
        current_workspace_revision={"index_generation": 1, "git_head": "abc123", "mutation_seq": 1},
    )
    assert stale_by_rev == []

    # Mutating file content on disk invalidates content_sha and blocks rehydration.
    src_file.write_text("line1\nline2\nresult = fixed(x)\nline4\n", encoding="utf-8")
    stale_by_file = reloaded.rehydrate(
        root=tmp_path,
        current_workspace_revision={"index_generation": 1, "git_head": "abc123", "mutation_seq": 0},
    )
    assert stale_by_file == []
    assert reloaded.refs[0]["valid"] is False
    assert reloaded.refs[0]["invalidated_reason"] == "content_sha_mutated"

    manual_invalid = invalidate_diagnostic_ref(ref, reason="manual_edit")
    assert manual_invalid["valid"] is False
    assert manual_invalid["invalidated_reason"] == "manual_edit"


# ---------------------------------------------------------------------------
# 4. Redacted context inspector & trace_store wiring (N0-C4)
# ---------------------------------------------------------------------------

def test_build_context_inspector_unconditionally_scrubs_secrets_and_reasoning():
    secret_openai = "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1L2"
    secret_pypi = "pypi-" + "Z" * 24
    secret_gh = "ghp_" + "X" * 36

    alloc = allocate_context_budget(
        8192,
        stable_prefix_tokens=1500,
        tool_tokens=800,
        task_tokens=400,
        generation_reserve=1500,
        pins=[
            {
                "source": f"config_{secret_openai}.py",
                "tokens": 400,
                "reason": f"<think>internal secret plan</think> key={secret_pypi}",
                "reasoning": "HIDDEN_CHAIN_OF_THOUGHT",
                "content": "RAW_SOURCE_MUST_NOT_LEAK",
            },
        ],
        candidates=[
            {
                "source": "big_file.py",
                "tokens": 6000,
                "reason": f"<reasoning>secret step</reasoning> token={secret_gh}",
                "thinking": "HIDDEN_THINKING_BLOCK",
            },
        ],
    )

    # Even with redact=False, scrubbing is unconditional per N0-C4.
    inspector = build_context_inspector(alloc, redact=False)
    assert inspector["redacted"] is True
    assert len(inspector["included"]) == 1
    assert len(inspector["omitted"]) == 1
    assert set(inspector["included"][0]) == {"source", "reason", "tokens", "pinned"}
    assert set(inspector["omitted"][0]) == {"source", "reason", "tokens"}

    blob = json.dumps(inspector)
    for forbidden in (
        secret_openai,
        secret_pypi,
        secret_gh,
        "internal secret plan",
        "secret step",
        "HIDDEN_CHAIN_OF_THOUGHT",
        "HIDDEN_THINKING_BLOCK",
        "RAW_SOURCE_MUST_NOT_LEAK",
    ):
        assert forbidden not in blob


def test_trace_store_exposes_redacted_context_inspector_and_loads_legacy(tmp_path):
    secret = "pypi-" + "Q" * 24
    ev_dir = tmp_path / ".pedacito" / events.EVENT_DIR
    ev_dir.mkdir(parents=True, exist_ok=True)

    alloc = allocate_context_budget(
        8192,
        stable_prefix_tokens=1500,
        tool_tokens=800,
        task_tokens=400,
        generation_reserve=1500,
        pins=[{"source": "src/main.py", "tokens": 300, "reason": f"token={secret}"}],
        candidates=[{"source": "src/dropped.py", "tokens": 9000, "reason": "<think>hidden</think> too big"}],
    )
    inspector_payload = {
        **alloc.to_dict(),
        "included": [
            {**dict(alloc.included[0]), "reasoning": "SECRET_REASONING"},
        ],
        "omitted": [
            {**dict(alloc.omitted[0]), "thinking": "SECRET_THINKING"},
        ],
    }

    log_path = ev_dir / "20260101-000000-1.jsonl"
    records = [
        {"t": 1.0, "seq": 1, "kind": "step", "session_id": "s_ctx", "action": "read", "file": "src/main.py"},
        {
            "t": 2.0,
            "seq": 2,
            "kind": "context_inspector",
            "session_id": "s_ctx",
            "context_inspector": inspector_payload,
        },
        {"t": 3.0, "seq": 3, "kind": "exit", "session_id": "s_ctx", "code": 0},
    ]
    log_path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    trace = trace_store.build_execution_trace(tmp_path)
    assert trace.context_inspector
    assert trace.context_inspector["included"][0]["source"] == "src/main.py"
    assert trace.context_inspector["included"][0]["pinned"] is True
    assert trace.context_inspector["omitted"][0]["source"] == "src/dropped.py"

    trace_dict = trace_store.trace_to_dict(trace)
    blob = json.dumps(trace_dict)
    assert secret not in blob
    assert "SECRET_REASONING" not in blob
    assert "SECRET_THINKING" not in blob
    assert "hidden" not in blob
    assert trace_dict["context_inspector"]["redacted"] is True

    # Pre-v0.9.3 trace without context_inspector still loads cleanly.
    legacy_path = ev_dir / "20260102-000000-1.jsonl"
    legacy_records = [
        {"t": 1.0, "seq": 1, "kind": "step", "session_id": "s_old", "action": "read", "file": "old.py"},
        {"t": 2.0, "seq": 2, "kind": "exit", "session_id": "s_old", "code": 0},
    ]
    legacy_path.write_text("".join(json.dumps(r) + "\n" for r in legacy_records), encoding="utf-8")

    legacy_trace = trace_store.build_execution_trace(tmp_path, run_id="s_old")
    assert legacy_trace.context_inspector == {}
    legacy_dict = trace_store.trace_to_dict(legacy_trace)
    assert legacy_dict["context_inspector"] == {}


def test_context_manager_compact_wires_v2_budget_and_diagnostic_refs_only_when_enabled(tmp_path):
    src = tmp_path / "mod.py"
    src_text = "def fn():\n    return 1 / 0\n"
    src.write_text(src_text, encoding="utf-8")
    csha = hashlib.sha256(src_text.encode("utf-8")).hexdigest()

    base_msgs = [
        {"role": "system", "content": "Immutable system prompt"},
        {"role": "user", "content": "Fix mod.py"},
    ]
    for i in range(4):
        base_msgs.extend([
            {"role": "assistant", "content": f'{{"action":"run_test","step":{i}}}'},
            {"role": "user", "content": "FAILED tests/test_mod.py::test_fn - ZeroDivisionError\n" + ("trace\n" * 30)},
        ])

    # Flag off: exact v0.9.2 parity (no v2 allocation or diagnostic ref store population)
    msgs_off = [dict(m) for m in base_msgs]
    cfg_off = config_mod.Config()
    cfg_off.context_budget_v2 = False
    cfg_off.log_events = False
    cm_off = ContextManager(cfg_off)
    res_off = cm_off.compact(msgs_off, mode="eocc", anchors={"user_goal": "Fix mod.py"})
    assert res_off.prefix_preserved is True
    assert cm_off._last_allocation is None
    assert cm_off._diagnostic_store.refs == []

    # Flag on: allocate_context_budget + DiagnosticRefStore + context_inspector event wired
    msgs_on = [dict(m) for m in base_msgs]
    cfg_on = config_mod.Config()
    cfg_on.context_budget_v2 = True
    cfg_on.context_tokens = 8192
    cfg_on.log_events = True
    cfg_on._root = str(tmp_path)
    cm_on = ContextManager(cfg_on)
    rec = cm_on.record_diagnostic(
        "mod.py:2: ZeroDivisionError",
        path="mod.py",
        line_start=1,
        line_end=2,
        content_sha=csha,
        workspace_revision={"index_generation": 1, "git_head": "abc", "mutation_seq": 0},
    )
    assert rec["valid"] is True
    res_on = cm_on.compact(
        msgs_on,
        mode="eocc",
        anchors={
            "user_goal": "Fix mod.py",
            "workspace_revision": {"index_generation": 1, "git_head": "abc", "mutation_seq": 0},
            "content_shas": {"mod.py": csha},
        },
    )
    assert res_on.prefix_preserved is True
    assert serialized_prefix_bytes(msgs_on) == serialized_prefix_bytes(base_msgs)
    assert cm_on._last_allocation is not None
    assert cm_on._last_allocation.context_window == 8192
    assert len(cm_on._diagnostic_store.refs) >= 1
    rehydrated = cm_on.rehydrate_diagnostics(
        root=tmp_path,
        content_shas={"mod.py": csha},
        current_workspace_revision={"index_generation": 1, "git_head": "abc", "mutation_seq": 0},
    )
    assert any("return 1 / 0" in r.get("rehydrated_text", "") or r["path"] == "" for r in rehydrated)

    # Trace inspector receives redacted context_inspector event from live compaction
    trace = trace_store.build_execution_trace(tmp_path)
    assert trace.context_inspector
    assert trace.context_inspector["redacted"] is True
    assert trace.context_inspector["context_window"] == 8192

    # Mutating mod.py invalidates compressed diagnostic ref for mod.py
    inv_count = cm_on.invalidate_diagnostics(path="mod.py", reason="edited")
    assert inv_count >= 1
    assert all(r["path"] != "mod.py" for r in cm_on.rehydrate_diagnostics(root=tmp_path))
    assert any(r["path"] == "mod.py" and r["valid"] is False for r in cm_on._diagnostic_store.refs)
