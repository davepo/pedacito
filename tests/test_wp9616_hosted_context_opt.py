"""WP-9616 acceptance tests: universal hosted token and context optimization.

All model/transport evidence in this file is OFFLINE/SIMULATED fixture data:
the pinned endpoint is a deterministic local call counter and token/cache
simulator.  No live hosted call, live key or network request is made.
"""

from __future__ import annotations

import copy
import hashlib

import pytest

from pedacito import hosted_context_opt as hco
from pedacito.context_manager import prefix_sha256, serialized_prefix_bytes
from pedacito.supervision import Event, SupervisionEngine, TimerSpec


PINNED = hco.PinnedFixedModel(
    model="deepseek-v4.1-flash",
    endpoint="https://offline.invalid/v1/chat/completions",
    provider="openai-compatible",
    key_env="PEDACITO_TEST_SINGLE_KEY",
)


def _tools():
    return [
        {"type": "function", "function": {"name": "run_tests",
                                          "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "read_file",
                                          "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "apply_patch",
                                          "parameters": {"type": "object"}}},
    ]


def _messages():
    return [
        {"role": "system", "content": "Stable system prompt. Offline fixture."},
        {"role": "user", "content": "Fix the discount bug in pricing.py."},
    ]


def _optimizer(**kwargs):
    opts = dict(
        pinned=PINNED,
        optimize=True,
        context_window=4096,
        token_estimator=hco.default_token_estimator,
        max_tool_output_chars=500,
        max_evidence_chars=600,
    )
    opts.update(kwargs)
    return hco.HostedContextOptimizer(**opts)


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Single pinned model/endpoint and single provider key
# ---------------------------------------------------------------------------

def test_offline_endpoint_requires_one_key_and_refuses_route_switch():
    with pytest.raises(ValueError):
        hco.OfflinePinnedEndpoint(PINNED, "")
    endpoint = hco.OfflinePinnedEndpoint(PINNED, "single-offline-key")
    request = {"model": PINNED.model, "endpoint": PINNED.endpoint,
               "messages": _messages(), "tools": _tools()}
    response = endpoint.dispatch(request, output_text="ok")
    assert response["usage"]["input_tokens"] > 0
    assert endpoint.metrics()["single_key"] is True
    assert endpoint.metrics()["keys_used"] == [PINNED.key_env]
    assert endpoint.metrics()["calls"] == 1

    bad = dict(request, model="some-other-model")
    with pytest.raises(hco.PinnedRouteViolation):
        endpoint.dispatch(bad, output_text="no")
    bad_ep = dict(request, endpoint="https://other.invalid/v1")
    with pytest.raises(hco.PinnedRouteViolation):
        endpoint.dispatch(bad_ep, output_text="no")
    metrics = endpoint.metrics()
    assert metrics["route_violations"] == 2
    assert metrics["model_switches"] == 1
    assert metrics["endpoint_switches"] == 1


def test_optimizer_requires_pinned_model_and_endpoint():
    with pytest.raises(ValueError):
        hco.HostedContextOptimizer(model="m", endpoint="")
    opt = hco.HostedContextOptimizer(model="m", endpoint="https://offline.invalid")
    assert opt.pinned.model == "m"
    assert opt.pinned.endpoint == "https://offline.invalid"


# ---------------------------------------------------------------------------
# Stable byte-identical prefix + deterministic tool ordering
# ---------------------------------------------------------------------------

def test_tool_ordering_is_deterministic_and_deduplicated():
    tools = _tools()
    ordered_a = hco.canonical_tool_order(tools)
    ordered_b = hco.canonical_tool_order(list(reversed(copy.deepcopy(tools))))
    assert ordered_a == ordered_b
    names = [t["function"]["name"] for t in ordered_a]
    assert names == sorted(names)
    # Identical tool definitions collapse.
    dup = tools + [copy.deepcopy(tools[0])]
    assert len(hco.canonical_tool_order(dup)) == len(tools)


def test_byte_identical_prefix_across_turns_and_tool_order_changes():
    opt = _optimizer()
    messages = _messages()
    tools = _tools()
    original_messages = copy.deepcopy(messages)
    original_tools = copy.deepcopy(tools)
    source = "def apply_discount(total, percent):\n    return total\n"
    sha = _sha(source)
    evidence = [{"source": "pricing.py", "path": "pricing.py",
                 "text": source, "content_sha": sha,
                 "workspace_revision": "git:aaa"}]

    req1 = opt.build_request(
        messages, task="Fix discount in pricing.py", tools=tools,
        evidence=evidence, current_content_shas={"pricing.py": sha},
        current_workspace_revision="git:aaa",
        requirements=["Keep public discount API"])
    # Reversed tool input must normalize to the same deterministic order.
    req2 = opt.build_request(
        messages, task="Fix discount in pricing.py",
        tools=list(reversed(copy.deepcopy(tools))),
        evidence=evidence, current_content_shas={"pricing.py": sha},
        current_workspace_revision="git:aaa",
        requirements=["Keep public discount API"])

    canonical_tools = hco.canonical_tool_order(tools)
    assert req1["tools"] == req2["tools"] == canonical_tools
    assert req1["messages"][:2] == req2["messages"][:2] == original_messages
    assert req1["optimizer"]["prefix"]["byte_identical"] is True
    assert req1["optimizer"]["prefix"]["sha256"] == \
        req2["optimizer"]["prefix"]["sha256"]
    expected_prefix = serialized_prefix_bytes(messages, tools=canonical_tools)
    actual_prefix = serialized_prefix_bytes(
        req1["messages"], tools=req1["tools"])
    assert actual_prefix == expected_prefix
    assert req1["optimizer"]["prefix"]["sha256"] == hashlib.sha256(
        expected_prefix).hexdigest()
    assert prefix_sha256(req1["messages"], tools=req1["tools"]) == \
        prefix_sha256(messages, tools=canonical_tools)
    # Inputs are never mutated by request building.
    assert messages == original_messages
    assert tools == original_tools
    # G2 adaptive diagnostics are present in the request diagnostics.
    assert req1["optimizer"]["adaptive"]["occupancy"]["context_window"] == 4096
    assert req1["optimizer"]["task_profile"] in ("edit", "debug")


# ---------------------------------------------------------------------------
# Evidence dedup by revision+content hash and immediate stale refresh
# ---------------------------------------------------------------------------

def test_evidence_dedup_unchanged_and_refresh_on_hash_or_revision_change():
    opt = _optimizer()
    v1 = "def apply_discount(total):\n    return total  # version_one\n"
    sha1 = _sha(v1)
    rev1 = "git:aaa"
    first = opt.resolve_evidence(
        [{"source": "pricing.py", "path": "pricing.py", "text": v1,
          "content_sha": sha1, "workspace_revision": rev1}],
        current_content_shas={"pricing.py": sha1},
        current_workspace_revision=rev1)
    assert len(first["fresh"]) == 1
    assert first["fresh"][0]["refresh_status"] == "new"

    # Same revision AND same content hash => deduplicated, no re-read.
    unchanged = opt.resolve_evidence(
        [{"source": "pricing.py", "path": "pricing.py", "text": v1,
          "content_sha": sha1, "workspace_revision": rev1}],
        current_content_shas={"pricing.py": sha1},
        current_workspace_revision=rev1)
    assert unchanged["fresh"] == []
    assert len(unchanged["deduplicated"]) == 1
    assert "unchanged" in unchanged["deduplicated"][0]["reason"]

    # Content hash changed (same revision value) => refresh immediately.
    v2 = "def apply_discount(total):\n    return max(0, total)  # version_two\n"
    sha2 = _sha(v2)
    changed_sha = opt.resolve_evidence(
        [{"source": "pricing.py", "path": "pricing.py", "text": v2,
          "content_sha": sha2, "workspace_revision": rev1}],
        current_content_shas={"pricing.py": sha2},
        current_workspace_revision=rev1)
    assert len(changed_sha["refreshed"]) == 1
    assert changed_sha["refreshed"][0]["refresh_status"] == "refreshed"

    # Revision changed with same content hash => refresh immediately too.
    changed_rev = opt.resolve_evidence(
        [{"source": "pricing.py", "path": "pricing.py", "text": v2,
          "content_sha": sha2, "workspace_revision": "git:bbb"}],
        current_content_shas={"pricing.py": sha2},
        current_workspace_revision="git:bbb")
    assert len(changed_rev["refreshed"]) == 1
    assert changed_rev["refreshed"][0]["workspace_revision"] == "git:bbb"

    # Explicit stale candidate WITH fresh content refreshes immediately and
    # request context carries the new content, not the old stale content.
    v3 = "def apply_discount(total):\n    return total  # version_three\n"
    sha3 = _sha(v3)
    req = opt.build_request(
        _messages(), task="Fix discount in pricing.py", tools=_tools(),
        evidence=[{"source": "pricing.py", "path": "pricing.py", "text": v2,
                   "stale": True, "fresh_text": v3,
                   "content_sha": sha2, "workspace_revision": "git:ccc"}],
        current_content_shas={"pricing.py": sha3},
        current_workspace_revision="git:ccc")
    wire = "\n".join(str(m.get("content") or "") for m in req["messages"])
    assert "version_three" in wire
    assert "version_two" not in wire
    assert req["optimizer"]["evidence"]["refreshed"] == ["pricing.py"]
    assert req["optimizer"]["evidence"]["stale_served"] is False
    metrics = opt.metrics()
    assert metrics["evidence_deduplicated"] >= 1
    assert metrics["evidence_refreshed"] >= 1
    assert metrics["stale_served"] == 0


def test_stale_evidence_without_fresh_content_is_never_served():
    opt = _optimizer()
    v1 = "def apply_discount(total):\n    return total  # stale_body\n"
    sha1 = _sha(v1)
    req1 = opt.build_request(
        _messages(), task="Fix discount in pricing.py", tools=_tools(),
        evidence=[{"source": "pricing.py", "path": "pricing.py", "text": v1,
                   "content_sha": sha1, "workspace_revision": "git:r1"}],
        current_content_shas={"pricing.py": sha1},
        current_workspace_revision="git:r1")
    assert "stale_body" in "\n".join(
        str(m.get("content") or "") for m in req1["messages"])

    # Current hash changed but caller only marked stale without refreshed text.
    new_sha = _sha("new content not provided")
    req2 = opt.build_request(
        _messages(), task="Fix discount in pricing.py", tools=_tools(),
        evidence=[{"source": "pricing.py", "path": "pricing.py", "text": v1,
                   "content_sha": sha1, "workspace_revision": "git:r2"}],
        current_content_shas={"pricing.py": new_sha},
        current_workspace_revision="git:r2")
    wire2 = "\n".join(str(m.get("content") or "") for m in req2["messages"])
    assert "stale_body" not in wire2
    assert "NEEDS REFRESH" in wire2
    assert req2["optimizer"]["evidence"]["needs_refresh"]
    assert req2["optimizer"]["evidence"]["stale_served"] is False
    assert opt.metrics()["evidence_needs_refresh"] >= 1
    assert opt.metrics()["stale_served"] == 0


# ---------------------------------------------------------------------------
# Relevant symbols and changed evidence with source locations
# ---------------------------------------------------------------------------

def test_relevant_symbols_and_changed_diff_include_locations():
    source = "\n".join([
        "def helper_alpha(value):",
        "    return value + 1",
        "",
        "def helper_beta(value):",
        "    return value + 2",
        "",
        "def apply_discount(total, percent):",
        "    if percent > 100:",
        "        return 0",
        "    return total - total * percent / 100",
        "",
        "def helper_gamma(value):",
        "    return value + 3",
    ])
    symbols = hco.extract_symbols(source, "pricing.py")
    assert [s["name"] for s in symbols] == [
        "helper_alpha", "helper_beta", "apply_discount", "helper_gamma"]
    assert symbols[2]["location"] == "pricing.py:7"
    selection = hco.select_relevant_symbols(
        source, "pricing.py", task="Fix discount calculation in pricing.py",
        max_chars=400)
    assert selection["symbols"]
    assert "pricing.py:" in selection["text"]
    assert "apply_discount" in selection["text"]
    assert len(selection["text"]) <= 400

    noise = "".join(
        f"diff --git a/legacy/m{i}.py b/legacy/m{i}.py\n"
        f"--- a/legacy/m{i}.py\n+++ b/legacy/m{i}.py\n"
        f"@@ -1,2 +1,2 @@\n-old_{i} = 1\n+new_{i} = 1\n"
        for i in range(40))
    diff = (
        "diff --git a/pricing.py b/pricing.py\n"
        "--- a/pricing.py\n+++ b/pricing.py\n"
        "@@ -40,4 +40,5 @@ def apply_discount(total, percent):\n"
        " def apply_discount(total, percent):\n"
        "-    return round(total * 0.9, 2)\n"
        "+    return round(total * 0.9 + 0.001, 2)\n"
        + noise)
    changed = hco.extract_changed_evidence(
        diff, path="changes.diff", task="Fix discount in pricing.py",
        targets=["pricing.py"], max_chars=500)
    assert changed["hunks"]
    assert changed["hunks"][0]["location"] == "pricing.py:40"
    assert "0.001" in changed["text"]
    assert len(changed["text"]) <= 500

    opt = _optimizer()
    req = opt.build_request(
        _messages(), task="Fix discount in pricing.py", tools=_tools(),
        evidence=[{"source": "changes.diff", "path": "changes.diff",
                   "text": diff, "changed": True,
                   "content_sha": _sha(diff),
                   "workspace_revision": "git:ddd"}],
        changed_evidence=["pricing.py"],
        current_content_shas={"changes.diff": _sha(diff)},
        current_workspace_revision="git:ddd")
    wire = "\n".join(str(m.get("content") or "") for m in req["messages"])
    assert "pricing.py:40" in wire
    assert "0.001" in wire
    assert len(wire) < len(diff) // 4
    assert "changes.diff" in req["optimizer"]["evidence"]["changed_paths"]
    assert "pricing.py:40" in req["optimizer"]["evidence"]["symbol_locations"]


# ---------------------------------------------------------------------------
# Bounded tool output preserves failure assertions, locations, requirements
# ---------------------------------------------------------------------------

def test_bound_tool_output_preserves_failure_location_and_requirements():
    lines = [f"noise line {i}: " + ("padding " * 12) for i in range(120)]
    lines[50] = "FAILED tests/test_pricing.py::test_bulk - AssertionError: expected 10 got 9"
    lines[51] = "tests/test_pricing.py:42: AssertionError: expected 10 got 9"
    lines[52] = "E   assert bulk_discount(100, 10) == 100"
    lines[100] = "UNRESOLVED REQUIREMENT: preserve public discount API"
    output = "\n".join(lines)
    detailed = hco.bound_tool_output_detailed(
        output, max_chars=420,
        requirements=["Preserve public discount API"])
    text = detailed["text"]
    assert detailed["truncated"] is True
    assert detailed["essential_overflow"] is False
    assert len(text) <= 420
    assert "AssertionError: expected 10 got 9" in text
    assert "tests/test_pricing.py:42" in text
    assert "E   assert bulk_discount(100, 10) == 100" in text
    assert "Preserve public discount API" in text
    assert "UNRESOLVED REQUIREMENTS" in text
    assert detailed["preserved_failures"]
    assert detailed["preserved_locations"]
    assert detailed["preserved_requirements"]
    assert "padding" not in text or len(text) < len(output) // 10
    # Wrapper returns the same bounded text.
    assert hco.bound_tool_output(
        output, max_chars=420,
        requirements=["Preserve public discount API"]) == text


def test_bound_tool_output_never_drops_actual_failure_even_when_tight():
    assertion = "AssertionError: expected 10 got 9 " + ("detail " * 20)
    output = ("noise\n" * 50) + assertion + "\ntests/test_pricing.py:42\n" + (
        "trailing " * 80)
    detailed = hco.bound_tool_output_detailed(
        output, max_chars=80, requirements=["Preserve public discount API"])
    assert assertion in detailed["text"]
    assert detailed["truncated"] is True
    # The failure is kept verbatim even though it exceeds the tiny budget.
    assert detailed["essential_overflow"] is True
    # With no failures ordinary output is still bounded with a marker.
    plain = hco.bound_tool_output("ordinary line\n" * 300, max_chars=200)
    assert len(plain) <= 200
    assert "bounded" in plain


def test_build_request_bounds_tool_message_and_preserves_history():
    opt = _optimizer(max_tool_output_chars=420)
    long_log = "\n".join(
        ["debug padding " * 10] * 80
        + ["FAILED tests/test_pricing.py - AssertionError: expected 10 got 9",
           "tests/test_pricing.py:42: AssertionError: expected 10 got 9"])
    history = _messages() + [
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "run_tests", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "name": "run_tests",
         "content": long_log},
    ]
    req = opt.build_request(
        history, task="Fix failing discount test", tools=_tools(),
        requirements=["Preserve public discount API"])
    assert req["optimizer"]["bounded_tool_outputs"] == 1
    assert req["optimizer"]["provider_history"]["valid"] is True
    assert hco.provider_history_valid(req["messages"])["valid"] is True
    tool_msg = [m for m in req["messages"] if m.get("role") == "tool"][0]
    assert tool_msg["tool_call_id"] == "call_1"
    assert len(tool_msg["content"]) <= 420
    assert "AssertionError: expected 10 got 9" in tool_msg["content"]
    assert "tests/test_pricing.py:42" in tool_msg["content"]
    wire = "\n".join(str(m.get("content") or "") for m in req["messages"])
    assert "Preserve public discount API" in wire
    assert req["messages"][:2] == _messages()
    # Provider history validator catches an orphan tool result.
    broken = [{"role": "tool", "tool_call_id": "missing", "content": "x"}]
    assert hco.provider_history_valid(broken)["valid"] is False


# ---------------------------------------------------------------------------
# Repeated no-progress actions compact to the required state fields
# ---------------------------------------------------------------------------

def test_no_progress_actions_compact_to_objective_constraints_permissions():
    opt = _optimizer(no_progress_threshold=2)
    opt.set_state(
        objective="Fix discount bug in pricing.py",
        constraints=["Keep public discount API"],
        permissions=["edit workspace files", "run local tests"],
        verified_changes=[],
        outstanding_work=["verify bulk_discount threshold"])
    action = {"tool": "read_file", "path": "pricing.py"}
    first = opt.note_action(action, outcome="same stale snippet",
                            progress=False)
    second = opt.note_action(action, outcome="same stale snippet",
                             progress=False)
    assert first["no_progress"] is False
    assert second["no_progress"] is True
    assert opt.progress.streak == 2

    history = _messages() + [
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_a", "type": "function",
            "function": {"name": "read_file", "arguments": "{pricing.py}"}}]},
        {"role": "tool", "tool_call_id": "call_a", "name": "read_file",
         "content": "old repeated read output"},
        {"role": "assistant", "content": "OLD_CHATTER_SHOULD_COMPACT"},
        {"role": "user", "content": "more old chatter"},
    ]
    req = opt.build_request(
        history, task="Fix discount bug in pricing.py", tools=_tools(),
        requirements=["Keep public discount API"])
    assert req["optimizer"]["compacted"] is True
    assert req["optimizer"]["progress_compacted"] is True
    assert req["messages"][:2] == _messages()
    assert hco.provider_history_valid(req["messages"])["valid"] is True
    compact_msgs = [
        m for m in req["messages"]
        if str(m.get("content") or "").startswith(hco._DYNAMIC_COMPACT_HEADER)]
    assert compact_msgs
    body = compact_msgs[0]["content"]
    for field in ("active_objective", "constraints", "permissions",
                  "verified_changes", "outstanding_work"):
        assert f'"{field}"' in body
    assert "Fix discount bug in pricing.py" in body
    assert "Keep public discount API" in body
    assert "edit workspace files" in body
    assert "verify bulk_discount threshold" in body
    wire = "\n".join(str(m.get("content") or "") for m in req["messages"])
    assert "OLD_CHATTER_SHOULD_COMPACT" not in wire
    assert opt.metrics()["compactions"] == 1
    assert opt.metrics()["progress_compactions"] == 1
    # A progressing action resets the no-progress streak.
    opt.note_action({"tool": "apply_patch"}, progress=True)
    assert opt.progress.streak == 0


def test_progress_tracker_detects_repeated_same_action_only():
    tracker = hco.ProgressTracker(threshold=2)
    assert tracker.observe({"tool": "read", "path": "a.py"})["no_progress"] is False
    assert tracker.observe({"tool": "read", "path": "a.py"})["no_progress"] is True
    # Different action resets.
    assert tracker.observe({"tool": "edit", "path": "a.py"})["streak"] == 1
    assert tracker.observe({"tool": "edit", "path": "a.py"})["no_progress"] is True
    # Verified progress resets even for the same action.
    assert tracker.observe({"tool": "edit", "path": "a.py"},
                           progress=True)["streak"] == 0


# ---------------------------------------------------------------------------
# Deterministic diagnostics and avoiding unnecessary calls
# ---------------------------------------------------------------------------

def test_avoid_unnecessary_planning_and_delegation_calls():
    plan = hco.should_skip_model_call(
        "planning", task_kind="edit", deterministic_available=True)
    assert plan["skip"] is True
    assert "deterministic" in plan["reason"]
    delegation = hco.should_skip_model_call(
        "delegation", task_kind="edit", deterministic_available=False)
    assert delegation["skip"] is True
    explicit = hco.should_skip_model_call(
        "delegation", task_kind="edit", explicit=True)
    assert explicit["skip"] is False
    multi = hco.should_skip_model_call(
        "delegation", task_kind="refactor", multi_agent=True)
    assert multi["skip"] is False
    assert hco.should_skip_model_call("edit")["skip"] is False

    checks = hco.choose_deterministic_diagnostics(
        ["read_file", "run_tests", "lint", "delegate"],
        failed_targets=["tests/test_pricing.py"], task_kind="debug")
    assert checks[0]["deterministic"] is True
    assert all(c["kind"] != "delegation" for c in checks)
    assert any(c["kind"] in ("unit_test", "test") for c in checks)

    opt = _optimizer()
    assert opt.should_skip_call(
        "planning", task_kind="edit", deterministic_available=True)["skip"] is True
    assert opt.should_skip_call(
        "delegation", task_kind="edit", deterministic_available=True)["skip"] is True
    metrics = opt.metrics()
    assert metrics["planning_calls_avoided"] == 1
    assert metrics["delegation_calls_avoided"] == 1


# ---------------------------------------------------------------------------
# Coordinator wakes reuse WP-9612 compact WakeState
# ---------------------------------------------------------------------------

def test_coordinator_wake_reuses_wp9612_compact_state_and_stable_prefix(tmp_path):
    wakes = []
    engine = SupervisionEngine(
        state_dir=tmp_path / "supervision",
        clock=lambda: 1000.0,
        decide=lambda wake: wakes.append(wake) or {"outcome": "resolved"},
        task="resume campaign wp-9616",
        constraints={"local_only": False},
    )
    engine.register_timer(TimerSpec("ci-poll", 60, "poll CI"))
    engine.ingest(Event("ci_status", {"check": "lint", "status": "failure"}))
    engine.ingest(Event("worker_result", {
        "agent": "w1", "task": "patch", "result": "ok",
        "large_debug_blob": "BIG_HISTORY_BLOB " * 200}))
    assert len(wakes) == 2
    opt = _optimizer()
    req1 = hco.coordinator_wake_request(
        opt, wakes[0], tools=_tools(), requirements=["Keep API stable"])
    req2 = hco.coordinator_wake_request(
        opt, wakes[1], tools=_tools(), requirements=["Keep API stable"])
    compact = hco.coordinator_wake_payload(wakes[0])
    assert compact == wakes[0].to_compact_dict()
    assert list(compact.keys())[:3] == ["task", "constraints", "obligations"]
    # Stable coordinator prefix is byte-identical across different wakes.
    assert req1["messages"][:2] == req2["messages"][:2]
    assert req1["optimizer"]["prefix"]["sha256"] == \
        req2["optimizer"]["prefix"]["sha256"]
    assert req1["optimizer"]["prefix"]["byte_identical"] is True
    wire1 = "\n".join(str(m.get("content") or "") for m in req1["messages"])
    assert "resume campaign wp-9616" in wire1
    assert "history_ref" in wire1
    assert "changed_evidence" in wire1
    # Full event history stays retrievable from supervision, not in the wake.
    assert len(engine.history()) == 2
    assert "BIG_HISTORY_BLOB" not in wire1
    assert req1["coordinator_wake"]["wake_id"] == wakes[0].wake_id
    assert req1["coordinator_wake"]["history_ref"]["retrievable_on_demand"] is True
    # Offline transport accepts the pinned coordinator requests unchanged.
    endpoint = hco.OfflinePinnedEndpoint(PINNED, "single-key")
    endpoint.dispatch(req1, output_text="noop")
    endpoint.dispatch(req2, output_text="noop")
    metrics = endpoint.metrics()
    assert metrics["single_key"] is True
    assert metrics["route_violations"] == 0
    assert metrics["cache_read_tokens"] > 0


# ---------------------------------------------------------------------------
# Single-key pinned fixed-model OFF vs ON replay acceptance proof
# ---------------------------------------------------------------------------

def test_replay_off_vs_on_single_key_pinned_fixed_model():
    results = hco.compare_replay_scenarios(pinned=PINNED)
    assert set(results) == set(hco.REPLAY_SCENARIOS)
    rows = []
    for name in hco.REPLAY_SCENARIOS:
        pair = results[name]
        off, on = pair["off"], pair["on"]
        rows.append((name, off["metrics"], on["metrics"]))
        for result in (off, on):
            assert result["offline"] is True
            assert "offline/simulated" in result["evidence_label"]
            assert result["pinned"]["model"] == PINNED.model
            assert result["pinned"]["endpoint"] == PINNED.endpoint
            assert result["metrics"]["pinned_model"] == PINNED.model
            assert result["metrics"]["pinned_endpoint"] == PINNED.endpoint
            assert result["metrics"]["single_key"] is True
            assert result["metrics"]["keys_used"] == [PINNED.key_env]
            assert result["metrics"]["route_violations"] == 0
            assert result["metrics"]["model_switches"] == 0
            assert result["metrics"]["endpoint_switches"] == 0
            assert result["verified"] is True
            for call in result["endpoint_calls"]:
                assert call["model"] == PINNED.model
                assert call["endpoint"] == PINNED.endpoint
                assert call["input_tokens"] == (
                    call["cache_read_tokens"] + call["cache_miss_tokens"])
        # Verified outcome is identical and ON sends fewer input tokens.
        assert off["verified"] is True and on["verified"] is True
        assert on["metrics"]["input_tokens"] < off["metrics"]["input_tokens"]
        assert on["metrics"]["calls"] <= off["metrics"]["calls"]
        # Simulated cache traffic is measured and non-zero on multi-turn runs.
        assert on["metrics"]["cache_read_tokens"] > 0
        assert off["metrics"]["cache_read_tokens"] > 0

    by_name = {row[0]: (row[1], row[2]) for row in rows}
    short_off, short_on = by_name["short_fix"]
    assert short_on["calls"] < short_off["calls"]
    assert short_on["redundant_calls"] < short_off["redundant_calls"]
    assert short_on["output_tokens"] < short_off["output_tokens"]
    assert short_on["planning_calls_avoided"] >= 1
    assert short_on["delegation_calls_avoided"] >= 1

    diff_off, diff_on = by_name["large_diff"]
    assert diff_on["input_tokens"] < diff_off["input_tokens"] // 4
    assert results["large_diff"]["on"]["details"]["location_present"] is True
    assert results["large_diff"]["on"]["details"]["pricing_hunk_present"] is True
    assert diff_on["evidence_deduplicated"] >= 1

    log_off, log_on = by_name["long_log"]
    log_on_details = results["long_log"]["on"]["details"]
    assert log_on_details["assertion_present"] is True
    assert log_on_details["location_present"] is True
    assert log_on_details["requirement_present"] is True
    assert log_on_details["last_tool_chars"] <= 700
    assert log_on_details["last_tool_chars"] < log_off["input_tokens"]
    assert log_on["tool_outputs_bounded"] >= 1
    assert log_on["tool_output_chars_saved"] > 0
    assert log_on["input_tokens"] < log_off["input_tokens"] // 4

    change_on = results["changed_file"]["on"]
    assert change_on["details"]["fresh_in_last_request"] is True
    assert change_on["details"]["stale_served_in_last_request"] is False
    assert change_on["metrics"]["stale_served"] == 0
    assert change_on["optimizer_metrics"]["evidence_deduplicated"] >= 1
    assert change_on["optimizer_metrics"]["evidence_refreshed"] >= 1
    assert by_name["changed_file"][1]["input_tokens"] < \
        by_name["changed_file"][0]["input_tokens"]

    camp_off, camp_on = by_name["resumed_campaign"]
    assert camp_on["input_tokens"] < camp_off["input_tokens"]
    assert results["resumed_campaign"]["on"]["details"]["lost_obligations"] == 0
    assert results["resumed_campaign"]["on"]["details"]["pending_after"] == 0
    assert results["resumed_campaign"]["on"]["details"]["wakes"] >= 3
    assert len(set(camp_on["prefix_hashes"])) == 1
    assert len(camp_on["prefix_hashes"]) >= 3
    # Both keep a stable prompt prefix, but OFF resends full history in the
    # volatile message while ON sends only the compact WP-9612 wake state.
    assert camp_on["input_tokens"] * 3 < camp_off["input_tokens"] * 2
    assert camp_on["output_tokens"] < camp_off["output_tokens"]


def test_replay_resumed_campaign_wake_retrieves_history_and_single_key():
    on = hco.run_replay_scenario("resumed_campaign", optimize=True, pinned=PINNED)
    assert on["wake_log"]
    for wake in on["wake_log"]:
        assert wake["history_ref"]["retrievable_on_demand"] is True
        assert wake["task"] == "Resume campaign wp-9616 across restart"
    assert on["metrics"]["single_key"] is True
    assert on["metrics"]["keys_used"] == [PINNED.key_env]
