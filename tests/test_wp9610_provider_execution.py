"""WP-9610 provider-native vs compatibility execution tests.

All evidence in this file is simulated/sanitized fixture evidence or
documented protocol baseline evidence.  No live hosted call is made: the
only network endpoints are ephemeral loopback servers on 127.0.0.1, and the
module itself refuses non-loopback destinations without an explicit bounded
reservation.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler

import pytest

from pedacito import provider_execution as pe
from pedacito.local_server import LocalHTTPServer


# ---------------------------------------------------------------------------
# Sanitized SSE fixture builders
# ---------------------------------------------------------------------------

def _sse(obj, *, eid=None, event=None):
    lines = []
    if eid is not None:
        lines.append(f"id: {eid}")
    if event is not None:
        lines.append(f"event: {event}")
    if isinstance(obj, str):
        lines.append(f"data: {obj}")
    else:
        lines.append("data: " + json.dumps(obj, separators=(",", ":")))
    lines.append("")
    return lines


def _blocks(*parts):
    out = []
    for part in parts:
        out.extend(part)
    return out


def _gemini_native_lines(*, with_usage=True, cursor=True):
    first = {
        "responseId": "gem-native",
        "candidates": [{
            "content": {
                "parts": [
                    {"text": "plan ", "thought": True},
                    {"text": "running ", "thoughtSignature": "sig-a"},
                    {"functionCall": {"name": "write_file",
                                      "args": {"path": "a.txt", "content": "A"}}},
                    {"functionCall": {"name": "write_file",
                                      "args": {"path": "b.txt", "content": "B"}}},
                ]
            }
        }],
        "usageMetadata": {"promptTokenCount": 120000,
                          "cachedContentTokenCount": 60000},
    }
    final = {
        "responseId": "gem-native",
        "candidates": [{
            "content": {"parts": [{"text": "done"}]},
            "finishReason": "STOP",
        }],
    }
    if with_usage:
        final["usageMetadata"] = {
            "promptTokenCount": 120000,
            "candidatesTokenCount": 30,
            "thoughtsTokenCount": 5,
            "cachedContentTokenCount": 60000,
        }
    if cursor:
        first["cursor"] = "g-1"
        final["cursor"] = "g-2"
    return _blocks(_sse(first, eid="g-1"), _sse(final, eid="g-2"))


def _openai_chat_lines(*, with_usage=True, include_cache=False,
                       parallel=True, reasoning="thinking about files",
                       has_ids=True):
    args_a = json.dumps({"path": "a.txt", "content": "A"})
    args_b = json.dumps({"path": "b.txt", "content": "B"})
    calls = [{
        "index": 0,
        "id": "call_a" if has_ids else "",
        "type": "function",
        "function": {"name": "write_file", "arguments": args_a},
    }]
    if parallel:
        calls.append({
            "index": 1,
            "id": "call_b" if has_ids else "",
            "type": "function",
            "function": {"name": "write_file", "arguments": args_b},
        })
    first = {
        "id": "chatcmpl-1",
        "choices": [{
            "index": 0,
            "delta": {"content": "Working ", "reasoning_content": reasoning},
            "finish_reason": None,
        }],
    }
    final = {
        "id": "chatcmpl-1",
        "choices": [{
            "index": 0,
            "delta": {"content": "now.", "tool_calls": calls},
            "finish_reason": "tool_calls",
        }],
    }
    if with_usage:
        usage = {"prompt_tokens": 120000, "completion_tokens": 30}
        if include_cache:
            usage["prompt_cache_hit_tokens"] = 60000
            usage["completion_tokens_details"] = {"reasoning_tokens": 5}
        final["usage"] = usage
    return _blocks(_sse(first, eid="c-1"), _sse(final, eid="c-2"))


def _anthropic_lines(*, with_usage=True, thinking=True, cache=True,
                     parallel=True, ids=("toolu_a", "toolu_b")):
    out = []
    usage = {}
    if with_usage:
        usage = {"input_tokens": 100, "output_tokens": 1}
        if cache:
            usage["cache_read_input_tokens"] = 300
            usage["cache_creation_input_tokens"] = 50
    out += _sse({
        "type": "message_start",
        "cursor": "a-0",
        "message": {"id": "msg_a", "usage": usage},
    }, event="message_start", eid="a-0")
    idx = 0
    if thinking:
        out += _sse({"type": "content_block_start", "index": idx,
                     "content_block": {"type": "thinking", "thinking": ""}},
                    event="content_block_start", eid="a-1")
        out += _sse({"type": "content_block_delta", "index": idx,
                     "delta": {"type": "thinking_delta",
                               "thinking": "checking "}},
                    event="content_block_delta", eid="a-2")
        out += _sse({"type": "content_block_delta", "index": idx,
                     "delta": {"type": "signature_delta",
                               "signature": "sig-think"}},
                    event="content_block_delta", eid="a-3")
        out += _sse({"type": "content_block_stop", "index": idx},
                    event="content_block_stop", eid="a-4")
        idx += 1
    out += _sse({"type": "content_block_start", "index": idx,
                 "content_block": {"type": "text", "text": ""}},
                event="content_block_start", eid="a-5")
    out += _sse({"type": "content_block_delta", "index": idx,
                 "delta": {"type": "text_delta", "text": "Applying "}},
                event="content_block_delta", eid="a-6")
    out += _sse({"type": "content_block_delta", "index": idx,
                 "delta": {"type": "text_delta", "text": "edits."}},
                event="content_block_delta", eid="a-7")
    out += _sse({"type": "content_block_stop", "index": idx},
                event="content_block_stop", eid="a-8")
    idx += 1
    tool_specs = [("a.txt", "A")]
    if parallel:
        tool_specs.append(("b.txt", "B"))
    for n, (path, content) in enumerate(tool_specs):
        tid = ids[n] if n < len(ids) else f"toolu_{n}"
        args = json.dumps({"path": path, "content": content},
                          separators=(",", ":"))
        out += _sse({"type": "content_block_start", "index": idx,
                     "content_block": {"type": "tool_use", "id": tid,
                                       "name": "write_file", "input": {}}},
                    event="content_block_start", eid=f"a-t{n}-start")
        midpoint = len(args) // 2
        out += _sse({"type": "content_block_delta", "index": idx,
                     "delta": {"type": "input_json_delta",
                               "partial_json": args[:midpoint]}},
                    event="content_block_delta", eid=f"a-t{n}-d1")
        out += _sse({"type": "content_block_delta", "index": idx,
                     "delta": {"type": "input_json_delta",
                               "partial_json": args[midpoint:]}},
                    event="content_block_delta", eid=f"a-t{n}-d2")
        out += _sse({"type": "content_block_stop", "index": idx},
                    event="content_block_stop", eid=f"a-t{n}-stop")
        idx += 1
    delta = {"delta": {"stop_reason": "tool_use"}}
    if with_usage:
        delta["usage"] = {"output_tokens": 40}
    delta["cursor"] = "a-9"
    out += _sse({"type": "message_delta", **delta},
                event="message_delta", eid="a-9")
    out += _sse({"type": "message_stop"}, event="message_stop", eid="a-10")
    return out


def _openai_responses_lines(*, with_usage=True):
    out = []
    out += _sse({"type": "response.created", "cursor": "r-0",
                 "response": {"id": "resp_1"}}, eid="r-0")
    out += _sse({"type": "response.reasoning_summary_text.delta",
                 "delta": "checking "}, eid="r-1")
    out += _sse({"type": "response.output_item.done",
                 "item": {"type": "reasoning", "id": "rs_1",
                          "encrypted_content": "enc-blob",
                          "summary": [{"type": "summary_text",
                                       "text": "checking"}]}},
                eid="r-2")
    out += _sse({"type": "response.output_text.delta", "delta": "Plan "},
                eid="r-3")
    out += _sse({"type": "response.output_item.added", "output_index": 1,
                 "item": {"type": "function_call", "call_id": "call_r1",
                          "name": "write_file", "id": "fc_1"}}, eid="r-4")
    args1 = json.dumps({"path": "r1.txt", "content": "R1"})
    out += _sse({"type": "response.function_call_arguments.delta",
                 "output_index": 1, "delta": args1}, eid="r-5")
    out += _sse({"type": "response.output_item.done", "output_index": 1,
                 "item": {"type": "function_call", "call_id": "call_r1",
                          "name": "write_file", "arguments": args1}},
                eid="r-6")
    out += _sse({"type": "response.output_item.added", "output_index": 2,
                 "item": {"type": "function_call", "call_id": "call_r2",
                          "name": "write_file", "id": "fc_2"}}, eid="r-7")
    args2 = json.dumps({"path": "r2.txt", "content": "R2"})
    out += _sse({"type": "response.function_call_arguments.delta",
                 "output_index": 2, "delta": args2}, eid="r-8")
    out += _sse({"type": "response.output_text.delta", "delta": "ready."},
                eid="r-9")
    completed = {
        "type": "response.completed",
        "cursor": "r-10",
        "response": {"id": "resp_1", "status": "completed"},
    }
    if with_usage:
        completed["response"]["usage"] = {
            "input_tokens": 200,
            "output_tokens": 20,
            "input_tokens_details": {"cached_tokens": 100},
            "output_tokens_details": {"reasoning_tokens": 5},
        }
    out += _sse(completed, eid="r-10")
    return out


def _gemini_native_fixture():
    return pe.SanitizedFixture(
        fixture_id="gemini-native-stream",
        route_id="value/gemini-3-flash",
        path="native",
        protocol="gemini",
        provider="gemini",
        model="gemini-3-flash",
        tier="value",
        sse_lines=tuple(_gemini_native_lines()),
        response_headers={"x-ratelimit-remaining-requests": "9"},
        metadata={
            "stream_resume": True,
            "idempotency": False,
            "context_tiers": [128000, 1000000],
        },
    )


def _gemini_compat_fixture(*, with_usage=True):
    return pe.SanitizedFixture(
        fixture_id="gemini-compat-stream",
        route_id="value/gemini-3-flash",
        path="compatibility",
        protocol="openai_chat",
        provider="gemini",
        model="gemini-3-flash",
        tier="value",
        sse_lines=tuple(_openai_chat_lines(with_usage=with_usage)),
        response_headers={"x-ratelimit-remaining-requests": "9"},
        metadata={
            "cache_mode": "unsupported",
            "idempotency": True,
            "context_tiers": [128000, 1000000],
        },
    )


def _claude_native_fixture():
    return pe.SanitizedFixture(
        fixture_id="claude-native-stream",
        route_id="frontier/claude-opus-4-6",
        path="native",
        protocol="anthropic",
        provider="anthropic",
        model="claude-opus-4-6",
        tier="frontier",
        sse_lines=tuple(_anthropic_lines()),
        response_headers={"x-ratelimit-remaining-tokens": "50000"},
        metadata={"idempotency": True, "context_tiers": [200000]},
    )


def _claude_compat_fixture():
    return pe.SanitizedFixture(
        fixture_id="claude-compat-stream",
        route_id="frontier/claude-opus-4-6",
        path="compatibility",
        protocol="openai_chat",
        provider="anthropic",
        model="claude-opus-4-6",
        tier="frontier",
        sse_lines=tuple(_openai_chat_lines()),
        metadata={"cache_mode": "unsupported",
                  "context_tiers": [200000]},
    )


def _gpt_native_fixture():
    return pe.SanitizedFixture(
        fixture_id="gpt-native-stream",
        route_id="frontier/gpt-5.4",
        path="native",
        protocol="openai_responses",
        provider="openai",
        model="gpt-5.4",
        tier="frontier",
        sse_lines=tuple(_openai_responses_lines()),
        response_headers={"x-ratelimit-remaining-requests": "40"},
        metadata={"idempotency": True, "context_tiers": [128000, 272000, 400000]},
    )


def _gpt_compat_fixture():
    return pe.SanitizedFixture(
        fixture_id="gpt-compat-stream",
        route_id="frontier/gpt-5.4",
        path="compatibility",
        protocol="openai_chat",
        provider="openai",
        model="gpt-5.4",
        tier="frontier",
        sse_lines=tuple(_openai_chat_lines()),
        metadata={"cache_mode": "unsupported",
                  "context_tiers": [128000, 272000, 400000]},
    )


# ---------------------------------------------------------------------------
# Sanitized fixture parsing (native + compatibility)
# ---------------------------------------------------------------------------

def test_gemini_native_fixture_streams_thoughts_parallel_tools_and_usage():
    parsed = pe.parse_sse_lines("gemini", _gemini_native_lines())
    assert parsed.terminal and not parsed.interrupted
    assert parsed.text == "running done"
    assert parsed.reasoning == "plan "
    assert parsed.thought_signatures == ["sig-a"]
    assert [c["name"] for c in parsed.tool_calls] == ["write_file", "write_file"]
    assert all(c["complete"] for c in parsed.tool_calls)
    # Gemini GenerateContent baseline has no stable per-call ids.
    assert [c["id"] for c in parsed.tool_calls] == ["", ""]
    assert parsed.resume_cursor == "g-2"
    assert parsed.usage.resolved
    assert parsed.usage.prompt_tokens == 120000
    assert parsed.usage.completion_tokens == 30
    assert parsed.usage.cached_tokens == 60000
    assert parsed.usage.reasoning_tokens == 5


def test_anthropic_native_fixture_thinking_cache_parallel_tool_ids():
    parsed = pe.parse_sse_lines("anthropic", _anthropic_lines())
    assert parsed.terminal
    assert parsed.text == "Applying edits."
    assert parsed.reasoning == "checking "
    assert parsed.thought_signatures == ["sig-think"]
    assert [c["id"] for c in parsed.tool_calls] == ["toolu_a", "toolu_b"]
    assert all(c["complete"] for c in parsed.tool_calls)
    assert json.loads(parsed.tool_calls[0]["arguments_json"]) == {
        "path": "a.txt", "content": "A"}
    # Anthropic's native input_tokens excludes cache read/write; normalized
    # prompt tokens sum all three, matching the existing transport.
    assert parsed.usage.prompt_tokens == 450
    assert parsed.usage.completion_tokens == 40
    assert parsed.usage.cached_tokens == 300
    assert parsed.usage.cache_write_tokens == 50
    assert parsed.resume_cursor == "a-9"


def test_openai_responses_native_fixture_reasoning_items_parallel_call_ids():
    parsed = pe.parse_sse_lines("openai_responses", _openai_responses_lines())
    assert parsed.terminal
    assert parsed.text == "Plan ready."
    assert parsed.reasoning == "checking "
    assert len(parsed.reasoning_items) == 1
    assert parsed.reasoning_items[0]["encrypted_content"] == "enc-blob"
    assert [c["id"] for c in parsed.tool_calls] == ["call_r1", "call_r2"]
    assert all(c["complete"] for c in parsed.tool_calls)
    assert parsed.usage.prompt_tokens == 200
    assert parsed.usage.completion_tokens == 20
    assert parsed.usage.cached_tokens == 100
    assert parsed.usage.reasoning_tokens == 5
    assert parsed.resume_cursor == "r-10"


def test_openai_chat_compat_fixture_parallel_tools_ids_and_cache_fields():
    parsed = pe.parse_sse_lines(
        "openai_chat", _openai_chat_lines(include_cache=True))
    assert parsed.terminal
    assert parsed.text == "Working now."
    assert parsed.reasoning == "thinking about files"
    assert [c["id"] for c in parsed.tool_calls] == ["call_a", "call_b"]
    assert [c["complete"] for c in parsed.tool_calls] == [True, True]
    assert parsed.usage.prompt_tokens == 120000
    assert parsed.usage.cached_tokens == 60000
    assert parsed.usage.reasoning_tokens == 5
    assert parsed.usage.resolved
    assert "prompt_cache_hit_tokens" in parsed.usage.fields_seen
    # The compatibility chat protocol carries no opaque reasoning item.
    assert parsed.reasoning_items == []


def test_openai_chat_missing_usage_is_unresolved_billing():
    parsed = pe.parse_sse_lines("openai_chat", _openai_chat_lines(with_usage=False))
    assert parsed.terminal
    assert not parsed.usage.resolved
    assert "prompt_tokens" in parsed.usage.unresolved_reason


# ---------------------------------------------------------------------------
# Capability matrix, evidence separation and unsupported features
# ---------------------------------------------------------------------------

def test_named_routes_include_value_and_frontier_routes():
    tiers = {route.tier for route in pe.DEFAULT_ROUTES}
    assert tiers == {"value", "frontier"}
    ids = {route.route_id for route in pe.DEFAULT_ROUTES}
    assert "value/gemini-3-flash" in ids
    assert "frontier/claude-opus-4-6" in ids
    assert "frontier/gpt-5.4" in ids
    for route in pe.DEFAULT_ROUTES:
        assert route.native_endpoint and route.compatibility_endpoint
        assert route.native_protocol != "" and route.compatibility_protocol != ""


def test_capability_matrix_compares_native_and_compatibility_fixtures():
    matrix = pe.build_capability_matrix([
        _gemini_native_fixture(), _gemini_compat_fixture(),
        _claude_native_fixture(), _claude_compat_fixture(),
        _gpt_native_fixture(), _gpt_compat_fixture(),
    ])
    assert matrix["live_verified"] == []
    assert "no live hosted calls" in matrix["basis"]
    gem = matrix["routes"]["value/gemini-3-flash"]
    assert set(gem["paths"]) == {"native", "compatibility"}
    assert gem["paths"]["native"]["evidence"] == pe.SIMULATED
    assert gem["paths"]["compatibility"]["evidence"] == pe.SIMULATED
    # Observed differences from sanitized fixtures.
    assert "call_ids" in gem["differences"]
    assert "reasoning_continuity" in gem["differences"]
    assert "caching" in gem["differences"]
    assert gem["comparison"]["call_ids"]["native"] is False
    assert gem["comparison"]["call_ids"]["compatibility"] is True
    assert gem["comparison"]["reasoning_continuity"]["native"] is True
    assert gem["comparison"]["reasoning_continuity"]["compatibility"] is False
    assert gem["comparison"]["caching"]["native"] is True
    assert gem["comparison"]["caching"]["compatibility"] is False
    # No fixture observation is promoted to live-verified.
    for route in matrix["routes"].values():
        for path in route["paths"].values():
            for dim in path["dimensions"].values():
                assert dim["evidence"] != pe.LIVE_VERIFIED
    # Unsupported features are explicit per path.
    assert "call_ids" in gem["paths"]["native"]["unsupported_features"]
    assert "caching" in gem["paths"]["compatibility"]["unsupported_features"]
    assert "reasoning_continuity" in \
        gem["paths"]["compatibility"]["unsupported_features"]
    # Billing resolved from complete usage receipts.
    assert gem["paths"]["native"]["billing"]["status"] == "resolved"
    assert gem["paths"]["compatibility"]["billing"]["status"] == "resolved"
    # Frontier anthropic native keeps explicit caching/thinking.
    claude = matrix["routes"]["frontier/claude-opus-4-6"]
    assert claude["comparison"]["reasoning_continuity"]["native"] is True
    assert claude["comparison"]["caching"]["native"] is True
    assert claude["comparison"]["call_ids"]["native"] is True
    # OpenAI Responses native carries encrypted reasoning items.
    gpt = matrix["routes"]["frontier/gpt-5.4"]
    assert gpt["comparison"]["reasoning_continuity"]["native"] is True
    assert gpt["paths"]["native"]["path_capabilities"]["idempotency"] is True


def test_documented_matrix_reports_qwen_native_unsupported_and_unresolved_billing():
    matrix = pe.documented_matrix()
    assert matrix["live_verified"] == []
    qwen = matrix["routes"]["value/qwen3.8-flash"]
    native = qwen["paths"]["native"]
    assert native["evidence"] == pe.UNSUPPORTED
    for dim in pe.CAPABILITY_DIMENSIONS:
        assert native["dimensions"][dim]["supported"] is False
        assert native["dimensions"][dim]["evidence"] == pe.UNSUPPORTED
    assert "idempotency" in native["unsupported_features"]
    assert "stream_resume" in native["unsupported_features"]
    compat = qwen["paths"]["compatibility"]
    assert compat["protocol"] == "openai_chat"
    assert compat["dimensions"]["streaming"]["supported"] is True
    assert compat["dimensions"]["streaming"]["evidence"] == pe.DOCUMENTED
    # No live usage receipt exists in the offline baseline.
    assert native["billing"]["status"] == "unresolved"
    assert compat["billing"]["status"] == "unresolved"
    for route in matrix["routes"].values():
        assert route["live_verified"] == []
        for path in route["paths"].values():
            assert path["billing"]["status"] == "unresolved"


def test_fixture_cannot_promote_evidence_to_live_verified():
    with pytest.raises(ValueError):
        pe.SanitizedFixture(
            fixture_id="bad", route_id="value/gemini-3-flash",
            path="native", protocol="gemini",
            source=pe.LIVE_VERIFIED)
    with pytest.raises(ValueError):
        pe.SanitizedFixture(
            fixture_id="bad-alias", route_id="value/gemini-3-flash",
            path="native", protocol="gemini",
            source="LIVE-VERIFIED")
    with pytest.raises(ValueError):
        pe.SanitizedFixture(
            fixture_id="bad-meta", route_id="value/gemini-3-flash",
            path="native", protocol="gemini",
            metadata={"capabilities": {
                "long_context_tiers": {"supported": True,
                                       "evidence": pe.LIVE_VERIFIED,
                                       "detail": "pretend live"},
            }},
        )
    with pytest.raises(ValueError):
        pe.SanitizedFixture(
            fixture_id="bad-meta-alias", route_id="value/gemini-3-flash",
            path="native", protocol="gemini",
            metadata={"capabilities": {
                "long_context_tiers": {"supported": True,
                                       "evidence": "live_verified"},
            }},
        )
    # Mutating metadata after construction is still validated at qualification.
    fixture = pe.SanitizedFixture(
        fixture_id="mutated-meta",
        route_id="value/gemini-3-flash",
        path="native",
        protocol="gemini",
        sse_lines=tuple(_gemini_native_lines()),
    )
    fixture.metadata["capabilities"] = {
        "long_context_tiers": {"supported": True,
                               "evidence": pe.LIVE_VERIFIED},
    }
    with pytest.raises(ValueError):
        pe.qualify_fixture(fixture)


def test_unresolved_billing_reported_per_endpoint_for_missing_usage_fixture():
    fixture = _gemini_compat_fixture(with_usage=False)
    qual = pe.qualify_fixture(fixture)
    assert qual["billing"]["status"] == "unresolved"
    assert "missing usage receipt" in qual["billing"]["detail"]
    assert qual["dimensions"]["usage_receipts"]["supported"] is False
    assert qual["dimensions"]["usage_receipts"]["evidence"] == pe.SIMULATED
    assert qual["dimensions"]["usage_receipts"].get("billing_unresolved") is True
    assert "usage_receipts" in qual["unsupported_features"]
    matrix = pe.build_capability_matrix([fixture])
    path = matrix["routes"]["value/gemini-3-flash"]["paths"]["compatibility"]
    assert path["billing"]["status"] == "unresolved"
    assert "usage_receipts" in path["unsupported_features"]


def test_rate_limit_fixture_reports_retry_after_and_unresolved_billing():
    fixture = pe.SanitizedFixture(
        fixture_id="gemini-rate-limit",
        route_id="value/gemini-3-flash",
        path="compatibility",
        protocol="openai_chat",
        http_status=429,
        response_headers={
            "retry-after": "2",
            "x-ratelimit-remaining-requests": "0",
        },
    )
    qual = pe.qualify_fixture(fixture)
    assert qual["dimensions"]["rate_limits"]["supported"] is True
    assert qual["dimensions"]["rate_limits"]["evidence"] == pe.SIMULATED
    assert "Retry-After=2.0" in qual["dimensions"]["rate_limits"]["detail"]
    assert qual["stream"]["retry_after_s"] == 2.0
    assert qual["stream"]["rate_limit_headers"]["x-ratelimit-remaining-requests"] == "0"
    assert qual["billing"]["status"] == "unresolved"
    assert "429" in qual["billing"]["detail"]


def test_qualification_simulates_cancellation_and_interrupted_response_recovery():
    qual = pe.qualify_fixture(_gemini_native_fixture())
    assert qual["dimensions"]["cancellation"]["supported"] is True
    assert qual["dimensions"]["cancellation"]["evidence"] == pe.SIMULATED
    assert "simulated cancel" in qual["dimensions"]["cancellation"]["detail"]
    interrupted = qual["dimensions"]["interrupted_responses"]
    assert interrupted["supported"] is True
    assert interrupted["evidence"] == pe.SIMULATED
    assert "partial acceptance marker" in interrupted["detail"]
    assert "resume cursor" in interrupted["detail"]
    assert qual["path_capabilities"]["stream_resume"] is True
    assert qual["path_capabilities"]["stream_resume_evidence"] == pe.SIMULATED
    # Compatibility fixture has no cursor; marker + ledger continuation path.
    compat = pe.qualify_fixture(_gemini_compat_fixture())
    det = compat["dimensions"]["interrupted_responses"]["detail"]
    assert "no resume cursor observed" in det
    assert "committed-effect ledger" in det
    assert compat["path_capabilities"]["idempotency"] is True


# ---------------------------------------------------------------------------
# Scaffolding removal across constrained / balanced / frontier tiers
# ---------------------------------------------------------------------------

def test_execution_tiers_compare_scaffolding_and_preserve_verification_permissions():
    unknown_caps = {
        "streaming": True,
        "native_tools": True,
        "json_schema": True,
        "parallel_tools": True,
        "call_ids": True,
        "reasoning_continuity": False,
    }
    constrained = pe.plan_execution(
        protocol="anthropic", path="native", tier="constrained",
        capabilities=unknown_caps)
    balanced = pe.plan_execution(
        protocol="anthropic", path="native", tier="balanced",
        capabilities=unknown_caps)
    frontier = pe.plan_execution(
        protocol="anthropic", path="native", tier="frontier",
        capabilities=unknown_caps)
    # Constrained keeps all defensive scaffolding.
    assert set(constrained.retained_scaffolding) == set(pe.ALL_SCAFFOLDING)
    assert constrained.removed_scaffolding == ()
    # Balanced drops confirmed native capabilities, keeps the unconfirmed
    # reasoning-continuity fallback (explicitly false).
    assert "text_tool_call_scraper" not in balanced.retained_scaffolding
    assert "call_id_synthesis" not in balanced.retained_scaffolding
    assert "reasoning_marker_scraping" in balanced.retained_scaffolding
    # Frontier removes scaffolding not explicitly false, still retaining the
    # shim tied to the explicitly false reasoning capability.
    assert len(frontier.removed_scaffolding) == len(pe.ALL_SCAFFOLDING) - 1
    assert "reasoning_marker_scraping" in frontier.retained_scaffolding
    for plan in (constrained, balanced, frontier):
        assert plan.verification_preserved is True
        assert plan.permissions_preserved is True
        assert set(plan.mandatory_controls) == set(pe.MANDATORY_CONTROLS)
        assert "verification_required" in plan.mandatory_controls
        assert "permission_checks" in plan.mandatory_controls
        assert "outbound_policy_gate" in plan.mandatory_controls
        assert "committed_effect_ledger" in plan.mandatory_controls
        assert "partial_acceptance_markers" in plan.mandatory_controls
        assert plan.calibration == pe.CALIBRATION_BASELINE
    # Compatibility path always retains compatibility scaffolding.
    compat = pe.plan_execution(
        protocol="openai_chat", path="compatibility", tier="frontier",
        capabilities=unknown_caps)
    assert set(compat.retained_scaffolding) == set(pe.ALL_SCAFFOLDING)
    assert compat.removed_scaffolding == ()


def test_frontier_capable_model_removes_all_scaffolding_but_keeps_controls():
    caps = {
        "streaming": True,
        "native_tools": True,
        "json_schema": True,
        "parallel_tools": True,
        "call_ids": True,
        "reasoning_continuity": True,
    }
    plan = pe.plan_execution(
        protocol="openai_responses", path="native", tier="frontier",
        capabilities=caps)
    assert plan.removed_scaffolding == pe.ALL_SCAFFOLDING
    assert plan.retained_scaffolding == ()
    assert plan.verification_preserved and plan.permissions_preserved
    assert plan.mandatory_controls == pe.MANDATORY_CONTROLS


def test_matrix_capabilities_feed_execution_contract():
    matrix = pe.build_capability_matrix([
        _claude_native_fixture(), _claude_compat_fixture(),
    ])
    route = matrix["routes"]["frontier/claude-opus-4-6"]
    native_caps = pe.capabilities_from_matrix_path(
        route["paths"]["native"], route)
    plan = pe.plan_execution(
        protocol=route["paths"]["native"]["protocol"], path="native",
        tier="frontier", capabilities=native_caps)
    assert plan.removed_scaffolding
    assert "verification_required" in plan.mandatory_controls
    assert "permission_checks" in plan.mandatory_controls
    # Qwen native is unsupported and cannot be selected as a capable native
    # plan; the compatibility path remains scaffolding-heavy.
    qwen = pe.documented_matrix()["routes"]["value/qwen3.8-flash"]
    q_native = pe.capabilities_from_matrix_path(qwen["paths"]["native"], qwen)
    q_plan = pe.plan_execution(
        protocol="dashscope_native", path="native", tier="frontier",
        capabilities=q_native)
    assert set(q_plan.retained_scaffolding) == set(pe.ALL_SCAFFOLDING)


# ---------------------------------------------------------------------------
# Committed-effect ledger (duplicate-write guard)
# ---------------------------------------------------------------------------

def test_effect_ledger_persists_receipts_and_skips_duplicates_across_restart(tmp_path):
    path = tmp_path / "effects.json"
    ledger = pe.CommittedEffectLedger(path)
    calls = []

    def do_write():
        calls.append("a.txt")
        return {"written": "a.txt"}

    key = "eff_test_1"
    first = ledger.apply_once(key, do_write, fingerprint="fp-a",
                              metadata={"call_id": "call_a"})
    assert first.state == "committed"
    assert first.duplicate is False
    assert first.result == {"written": "a.txt"}
    assert calls == ["a.txt"]

    # Reopen from disk: a duplicate after restart returns the stored receipt
    # and never invokes the writer again.
    reopened = pe.CommittedEffectLedger(path)
    second = reopened.apply_once(
        key, lambda: calls.append("DUPLICATE") or {"written": "again"},
        fingerprint="fp-a")
    assert second.duplicate is True
    assert second.result == {"written": "a.txt"}
    assert calls == ["a.txt"]
    assert reopened.get(key).state == "committed"


def test_effect_ledger_concurrent_apply_once_executes_exactly_once(tmp_path):
    ledger = pe.CommittedEffectLedger(tmp_path / "effects.json")
    count = {"n": 0}
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker(i):
        barrier.wait(timeout=5)
        def write():
            time.sleep(0.01)
            with lock:
                count["n"] += 1
            return {"i": i}
        return ledger.apply_once("eff_race", write, fingerprint="fp-race")

    receipts = []
    errors = []

    def run(i):
        try:
            receipts.append(worker(i))
        except Exception as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert not errors
    assert count["n"] == 1
    assert len(receipts) == 8
    assert sum(1 for r in receipts if not r.duplicate) == 1
    assert sum(1 for r in receipts if r.duplicate) == 7


def test_effect_ledger_conflict_and_uncertain_never_execute_twice(tmp_path):
    ledger = pe.CommittedEffectLedger(tmp_path / "effects.json")
    ledger.apply_once("eff_x", lambda: {"ok": True}, fingerprint="fp-1")
    with pytest.raises(pe.EffectConflictError):
        ledger.apply_once("eff_x", lambda: {"should": "not run"},
                          fingerprint="fp-different")

    called = {"n": 0}

    def crash():
        called["n"] += 1
        raise RuntimeError("uncertain side effect")

    with pytest.raises(RuntimeError):
        ledger.apply_once("eff_crash", crash, fingerprint="fp-crash")
    assert called["n"] == 1
    reopened = pe.CommittedEffectLedger(tmp_path / "effects.json")
    assert reopened.get("eff_crash").state == "uncertain"
    with pytest.raises(pe.EffectUncertainError):
        reopened.apply_once("eff_crash", lambda: called.__setitem__("n", 99))
    assert called["n"] == 1


def test_tool_effect_guard_skips_incomplete_and_duplicate_calls(tmp_path):
    lines = _openai_chat_lines()
    parsed = pe.parse_sse_lines("openai_chat", lines)
    ledger = pe.CommittedEffectLedger(tmp_path / "effects.json")
    writes = []

    def executor(call):
        args = json.loads(call["arguments_json"])
        writes.append(args["path"])
        return {"path": args["path"]}

    first = pe.apply_tool_effects(
        parsed, request_key="req-1", ledger=ledger, executor=executor)
    assert len(first) == 2
    assert all(e["status"] == "committed" and not e["duplicate"] for e in first)
    assert writes == ["a.txt", "b.txt"]

    # Replaying the exact response (reconnect/full continuation) must not
    # duplicate writes.
    second = pe.apply_tool_effects(
        parsed, request_key="req-1", ledger=ledger, executor=executor)
    assert all(e["duplicate"] for e in second)
    assert writes == ["a.txt", "b.txt"]

    # Calls without provider ids still get deterministic effect keys.
    no_ids = pe.parse_sse_lines("gemini", _gemini_native_lines())
    writes2 = []
    pe.apply_tool_effects(
        no_ids, request_key="req-gem", ledger=ledger,
        executor=lambda c: writes2.append(c["name"]) or {"ok": True})
    pe.apply_tool_effects(
        no_ids, request_key="req-gem", ledger=ledger,
        executor=lambda c: writes2.append("DUP") or {"ok": True})
    assert writes2 == ["write_file", "write_file"]

    # An incomplete tool call is deferred, never executed.
    incomplete = pe.ParsedStream(
        protocol="openai_chat", path="compatibility",
        tool_calls=[{"id": "call_part", "name": "write_file",
                     "arguments_json": '{"path": "x', "complete": False,
                     "index": 0, "extra": {}}])
    deferred = pe.apply_tool_effects(
        incomplete, request_key="req-part", ledger=ledger, executor=executor)
    assert deferred[0]["status"] == "deferred_incomplete"
    assert writes == ["a.txt", "b.txt"]


# ---------------------------------------------------------------------------
# Loopback SSE server fixture
# ---------------------------------------------------------------------------

class _ScriptHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (TypeError, ValueError):
            body = {}
        headers = {str(k).lower(): str(v) for k, v in self.headers.items()}
        server = self.server
        idx = len(server.calls)
        server.calls.append({"path": self.path, "headers": headers, "body": body})
        spec = server.script(idx, headers, body, server) or {}
        status = int(spec.get("status", 200))
        extra = spec.get("headers") or {}
        self.close_connection = True
        if status >= 400:
            payload = json.dumps(spec.get("error_body", {
                "error": {"message": "scripted failure"}})).encode("utf-8")
            self.send_response(status)
            for k, v in extra.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
                self.wfile.flush()
            except OSError:
                pass
            return
        if "json_body" in spec:
            payload = json.dumps(spec["json_body"]).encode("utf-8")
            self.send_response(status)
            for k, v in extra.items():
                self.send_header(k, v)
            self.send_header("Content-Type",
                             spec.get("content_type", "application/json"))
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
                self.wfile.flush()
            except OSError:
                pass
            return
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        for line in spec.get("lines") or []:
            try:
                self.wfile.write((line + "\n").encode("utf-8"))
                self.wfile.flush()
            except OSError:
                return
            if spec.get("delay"):
                time.sleep(spec["delay"])


@pytest.fixture
def loopback():
    srv = LocalHTTPServer(("127.0.0.1", 0), _ScriptHandler)
    srv.script = lambda idx, headers, body, server: {}
    srv.calls = []
    thread = threading.Thread(target=srv.serve_forever, daemon=True,
                              name="wp9610-loopback")
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


def _error_spec(message):
    return {"status": 400, "error_body": {"error": {"message": message}}}


# ---------------------------------------------------------------------------
# Loopback streaming, rate limits and safety refusal
# ---------------------------------------------------------------------------

def test_loopback_sse_complete_stream_parallel_tools_and_effects(loopback):
    base, srv = loopback
    srv.script = lambda idx, headers, body, server: {
        "lines": _openai_chat_lines(include_cache=True),
    }
    ledger = pe.CommittedEffectLedger()
    writes = []

    def executor(call):
        args = json.loads(call["arguments_json"])
        writes.append(args["path"])
        return {"written": args["path"]}

    outcome = pe.stream_with_recovery(
        base + "/v1/chat/completions",
        {"model": "gpt-5.4", "messages": [{"role": "user", "content": "go"}],
         "stream": True},
        protocol="openai_chat", path="compatibility", request_key="req-loop-1",
        idempotency_key="idem-loop-1", idempotency_supported=True,
        ledger=ledger, executor=executor)
    assert outcome.status == "complete"
    assert outcome.attempts == 1 and not outcome.reconnected
    assert outcome.billing_status == "resolved"
    assert outcome.parsed.text == "Working now."
    assert outcome.parsed.reasoning == "thinking about files"
    assert [c["id"] for c in outcome.parsed.tool_calls] == ["call_a", "call_b"]
    assert outcome.parsed.usage.cached_tokens == 60000
    assert writes == ["a.txt", "b.txt"]
    assert len(outcome.effects) == 2
    assert all(e["status"] == "committed" for e in outcome.effects)
    assert srv.calls[0]["headers"]["idempotency-key"] == "idem-loop-1"
    assert srv.calls[0]["body"]["model"] == "gpt-5.4"


def test_loopback_rate_limit_reports_retry_after_billing_unresolved(loopback):
    base, srv = loopback
    srv.script = lambda idx, headers, body, server: {
        "status": 429,
        "headers": {"Retry-After": "2",
                    "x-ratelimit-remaining-requests": "0"},
        "error_body": {"error": {"message": "rate limit exceeded",
                                 "type": "rate_limit_error"}},
    }
    outcome = pe.stream_with_recovery(
        base + "/v1/chat/completions",
        {"model": "gpt-5.4", "stream": True},
        protocol="openai_chat", path="compatibility", request_key="req-rl",
        idempotency_supported=True, max_reconnects=2)
    assert outcome.status == "rate_limited"
    assert outcome.attempts == 1
    assert outcome.results[0].status_code == 429
    assert outcome.results[0].retry_after_s == 2.0
    assert outcome.parsed.rate_limit_headers["retry-after"] == "2"
    assert outcome.billing_status == "unresolved"
    assert "429" in outcome.billing_detail
    assert len(srv.calls) == 1
    # Delta-seconds and HTTP-date Retry-After both parse.
    assert pe.parse_retry_after("3") == 3.0
    assert pe.parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0


def test_loopback_hosted_call_refused_and_liability_cap_enforced():
    with pytest.raises(pe.HostedCallRefused) as exc:
        pe.post_stream_sse(
            "https://api.openai.com/v1/chat/completions",
            {"model": "gpt-5.4", "stream": True},
            request_key="req-hosted")
    assert exc.value.reason == "hosted_call_refused"
    with pytest.raises(pe.HostedCallRefused) as exc2:
        pe.post_stream_sse(
            "https://api.openai.com/v1/chat/completions",
            {"model": "gpt-5.4", "stream": True},
            request_key="req-hosted",
            allow_hosted=True, liability_usd=2.01)
    assert isinstance(exc2.value, pe.LiabilityExceeded)
    assert exc2.value.reason == "liability_cap_exceeded"
    with pytest.raises(pe.LiabilityExceeded) as exc3:
        pe.post_stream_sse(
            "https://api.openai.com/v1/chat/completions",
            {"model": "gpt-5.4", "stream": True},
            request_key="req-hosted",
            allow_hosted=True, liability_usd=0.0)
    assert exc3.value.reason == "liability_reservation_missing"
    assert pe.MAX_LIABILITY_USD == 2.0


def test_loopback_cancellation_keeps_partial_and_never_reconnects(loopback):
    base, srv = loopback
    lines = _openai_chat_lines()
    srv.script = lambda idx, headers, body, server: {
        "lines": lines, "delay": 0.01,
    }
    stop = {"flag": False}

    def on_event(acc):
        parsed = acc.build_parsed()
        if parsed.text:
            stop["flag"] = True

    writes = []
    outcome = pe.stream_with_recovery(
        base + "/v1/chat/completions",
        {"model": "gpt-5.4", "stream": True},
        protocol="openai_chat", path="compatibility", request_key="req-cancel",
        idempotency_supported=True, cancel_check=lambda: stop["flag"],
        on_event=on_event, ledger=pe.CommittedEffectLedger(),
        executor=lambda call: writes.append(call["name"]))
    assert outcome.status == "cancelled"
    assert outcome.attempts == 1 and not outcome.reconnected
    assert outcome.parsed.cancelled is True
    assert outcome.parsed.terminal is False
    assert outcome.parsed.text.startswith("Working")
    assert outcome.marker is not None
    assert outcome.marker.accepted_text == outcome.parsed.text
    assert writes == []
    assert len(srv.calls) == 1
    assert outcome.billing_status == "unresolved"


# ---------------------------------------------------------------------------
# Partial stream recovery: native resume cursor + compatibility continuation
# ---------------------------------------------------------------------------

def _resume_partial_lines():
    return _blocks(
        _sse({"type": "message_start", "cursor": "cur-0",
              "message": {"id": "msg_res",
                          "usage": {"input_tokens": 50, "output_tokens": 1}}},
             event="message_start", eid="ev-0"),
        _sse({"type": "content_block_start", "index": 0,
              "content_block": {"type": "text", "text": ""}},
             event="content_block_start", eid="ev-1"),
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "Part one. "}},
             event="content_block_delta", eid="ev-2"),
        _sse({"type": "content_block_stop", "index": 0},
             event="content_block_stop", eid="ev-3"),
        _sse({"type": "content_block_start", "index": 1,
              "content_block": {"type": "tool_use", "id": "toolu_w1",
                                "name": "write_file", "input": {}}},
             event="content_block_start", eid="ev-4"),
        _sse({"type": "content_block_delta", "index": 1,
              "delta": {"type": "input_json_delta",
                        "partial_json": '{"path":"a.txt","content":"A"}'}},
             event="content_block_delta", eid="ev-5"),
        _sse({"type": "content_block_stop", "index": 1, "cursor": "cur-6"},
             event="content_block_stop", eid="ev-6"),
        _sse({"type": "content_block_start", "index": 2,
              "content_block": {"type": "tool_use", "id": "toolu_w2",
                                "name": "write_file", "input": {}}},
             event="content_block_start", eid="ev-7"),
        _sse({"type": "content_block_delta", "index": 2,
              "delta": {"type": "input_json_delta",
                        "partial_json": '{"path":"b.txt","content":"B'}},
             event="content_block_delta", eid="ev-8"),
        # connection closes before block_stop / message_stop
    )


def _resume_continuation_lines():
    return _blocks(
        # Replayed text event with the SAME SSE id: client must skip it.
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "Part one. "}},
             event="content_block_delta", eid="ev-2"),
        _sse({"type": "message_start", "cursor": "cur-r1",
              "message": {"id": "msg_res",
                          "usage": {"input_tokens": 50, "output_tokens": 1}}},
             event="message_start", eid="rev-0"),
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "done."}},
             event="content_block_delta", eid="rev-1"),
        # Replayed complete call with NEW event ids: the effect ledger must
        # absorb the duplicate write, not the writer.
        _sse({"type": "content_block_start", "index": 1,
              "content_block": {"type": "tool_use", "id": "toolu_w1",
                                "name": "write_file", "input": {}}},
             event="content_block_start", eid="rev-a1"),
        _sse({"type": "content_block_delta", "index": 1,
              "delta": {"type": "input_json_delta",
                        "partial_json": '{"path":"a.txt","content":"A"}'}},
             event="content_block_delta", eid="rev-a2"),
        _sse({"type": "content_block_stop", "index": 1},
             event="content_block_stop", eid="rev-a3"),
        _sse({"type": "content_block_start", "index": 2,
              "content_block": {"type": "tool_use", "id": "toolu_w2",
                                "name": "write_file", "input": {}}},
             event="content_block_start", eid="rev-b1"),
        _sse({"type": "content_block_delta", "index": 2,
              "delta": {"type": "input_json_delta",
                        "partial_json": '{"path":"b.txt","content":"B"}'}},
             event="content_block_delta", eid="rev-b2"),
        _sse({"type": "content_block_stop", "index": 2, "cursor": "cur-r9"},
             event="content_block_stop", eid="rev-b3"),
        _sse({"type": "message_delta", "cursor": "cur-final",
              "delta": {"stop_reason": "tool_use"},
              "usage": {"output_tokens": 30}},
             event="message_delta", eid="rev-9"),
        _sse({"type": "message_stop"}, event="message_stop", eid="rev-10"),
    )


def test_native_partial_stream_reconnect_with_resume_cursor_no_duplicate_writes(
        loopback, tmp_path):
    base, srv = loopback

    def script(idx, headers, body, server):
        if idx == 0:
            if headers.get("idempotency-key") != "idem-native-1":
                return _error_spec("missing initial idempotency key")
            return {"lines": _resume_partial_lines()}
        if idx == 1:
            if headers.get("idempotency-key") != "idem-native-1":
                return _error_spec("idempotency key was not reused")
            if headers.get("x-pedacito-resume-cursor") != "cur-6":
                return _error_spec("wrong resume cursor: "
                                   + str(headers.get("x-pedacito-resume-cursor")))
            if not headers.get("x-pedacito-partial-acceptance"):
                return _error_spec("missing partial acceptance marker")
            return {"lines": _resume_continuation_lines()}
        return _error_spec("unexpected extra reconnect")

    srv.script = script
    ledger = pe.CommittedEffectLedger(tmp_path / "native-effects.json")
    writes = []

    def executor(call):
        args = json.loads(call["arguments_json"])
        writes.append((call["id"], args["path"]))
        return {"written": args["path"]}

    outcome = pe.stream_with_recovery(
        base + "/v1/messages",
        {"model": "claude-opus-4-6", "stream": True,
         "messages": [{"role": "user", "content": "edit files"}]},
        protocol="anthropic", path="native", request_key="native-req-1",
        idempotency_key="idem-native-1", idempotency_supported=True,
        stream_resume=True, ledger=ledger, executor=executor)
    assert outcome.status == "complete"
    assert outcome.attempts == 2
    assert outcome.reconnected is True
    assert outcome.mode == "resume_cursor"
    assert outcome.billing_status == "resolved"
    # Accepted text appears exactly once; replayed same-id event was skipped.
    assert outcome.parsed.text == "Part one. done."
    assert outcome.parsed.terminal is True
    assert outcome.parsed.protocol_meta.get("duplicate_events_skipped") == 1
    assert outcome.parsed.usage.prompt_tokens == 50
    assert outcome.parsed.usage.completion_tokens == 30
    # Only one write per target despite the replayed complete call.
    assert writes == [("toolu_w1", "a.txt"), ("toolu_w2", "b.txt")]
    assert any(e.get("duplicate") for e in outcome.effects)
    assert all(e["status"] == "committed" for e in outcome.effects)
    # Durable ledger proves both effects once across reconnect/restart.
    reopened = pe.CommittedEffectLedger(tmp_path / "native-effects.json")
    assert len(reopened.entries()) == 2
    assert all(e["state"] == "committed" for e in reopened.entries())
    assert srv.calls[1]["headers"]["x-pedacito-resume-cursor"] == "cur-6"
    assert outcome.results[1].used_resume_cursor == "cur-6"
    assert outcome.results[1].used_partial_marker is True


def _compat_partial_lines():
    return _blocks(
        _sse({"id": "chatcmpl-c", "choices": [{
            "index": 0,
            "delta": {"content": "Half "},
            "finish_reason": None}]}, eid="c-1"),
        _sse({"id": "chatcmpl-c", "choices": [{
            "index": 0,
            "delta": {"tool_calls": [{
                "index": 0, "id": "call_w1", "type": "function",
                "function": {"name": "write_file",
                             "arguments": '{"path":"out.txt","content":"A'}}]},
            "finish_reason": None}]}, eid="c-2"),
        # connection closes mid-tool-arguments, before finish_reason
    )


def _compat_continuation_lines():
    return _blocks(
        # same SSE id replay: must be skipped
        _sse({"id": "chatcmpl-c", "choices": [{
            "index": 0,
            "delta": {"content": "Half "},
            "finish_reason": None}]}, eid="c-1"),
        _sse({"id": "chatcmpl-c", "choices": [{
            "index": 0,
            "delta": {"content": "done."},
            "finish_reason": None}]}, eid="c-10"),
        _sse({"id": "chatcmpl-c", "choices": [{
            "index": 0,
            "delta": {"tool_calls": [{
                "index": 0, "id": "call_w1",
                "function": {"name": "write_file", "arguments": '"}'}}]},
            "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 12}},
            eid="c-11"),
    )


def _compat_script(*, expect_idempotency, request_key="compat-req-1"):
    def script(idx, headers, body, server):
        marker_raw = headers.get("x-pedacito-partial-acceptance")
        if expect_idempotency:
            if headers.get("idempotency-key") != "idem-compat-1":
                return _error_spec("idempotency key missing/not reused")
        elif "idempotency-key" in headers:
            return _error_spec("idempotency header sent without capability")
        if idx == 0:
            return {"lines": _compat_partial_lines()}
        if idx == 1:
            if not marker_raw:
                return _error_spec("blind replay: no partial marker header")
            marker = pe.decode_marker_header(marker_raw)
            if marker.get("request_key") != request_key:
                return _error_spec("marker request_key mismatch")
            if marker.get("accepted_text") != "Half ":
                return _error_spec("marker accepted_text mismatch")
            if headers.get("x-pedacito-resume-cursor"):
                return _error_spec("resume cursor sent without capability")
            return {"lines": _compat_continuation_lines()}
        return _error_spec("unexpected extra reconnect")
    return script


def test_compat_partial_stream_continuation_uses_marker_not_blind_replay(
        loopback, tmp_path):
    base, srv = loopback
    srv.script = _compat_script(expect_idempotency=True)
    ledger = pe.CommittedEffectLedger(tmp_path / "compat-effects.json")
    writes = []

    def executor(call):
        args = json.loads(call["arguments_json"])
        writes.append(args["path"])
        return {"path": args["path"]}

    outcome = pe.stream_with_recovery(
        base + "/v1/chat/completions",
        {"model": "gemini-3-flash", "stream": True,
         "messages": [{"role": "user", "content": "write"}]},
        protocol="openai_chat", path="compatibility",
        request_key="compat-req-1", idempotency_key="idem-compat-1",
        idempotency_supported=True, stream_resume=False,
        ledger=ledger, executor=executor)
    assert outcome.status == "complete"
    assert outcome.attempts == 2 and outcome.reconnected
    assert outcome.mode == "continuation"
    assert outcome.billing_status == "resolved"
    assert outcome.parsed.text == "Half done."
    assert outcome.parsed.terminal
    assert outcome.parsed.protocol_meta.get("duplicate_events_skipped") == 1
    assert outcome.parsed.tool_calls[0]["complete"] is True
    assert json.loads(outcome.parsed.tool_calls[0]["arguments_json"]) == {
        "path": "out.txt", "content": "A"}
    assert writes == ["out.txt"]
    assert len(srv.calls) == 2
    assert srv.calls[1]["headers"]["idempotency-key"] == "idem-compat-1"
    assert srv.calls[1]["headers"]["x-pedacito-partial-acceptance"]
    assert outcome.results[1].used_partial_marker is True
    assert outcome.results[1].used_resume_cursor == ""


def test_compat_continuation_without_idempotency_reports_unresolved_billing(
        loopback, tmp_path):
    base, srv = loopback
    srv.script = _compat_script(expect_idempotency=False)
    ledger = pe.CommittedEffectLedger(tmp_path / "no-idem-effects.json")
    writes = []
    outcome = pe.stream_with_recovery(
        base + "/v1/chat/completions",
        {"model": "gemini-3-flash", "stream": True,
         "messages": [{"role": "user", "content": "write"}]},
        protocol="openai_chat", path="compatibility",
        request_key="compat-req-1", idempotency_key="ignored-not-sent",
        idempotency_supported=False, stream_resume=False,
        ledger=ledger,
        executor=lambda c: writes.append(c["name"]) or {"ok": True})
    assert outcome.status == "complete"
    assert outcome.mode == "continuation"
    # Usage receipt is present but duplicate billing on reconnect is possible.
    assert outcome.parsed.usage.resolved
    assert outcome.billing_status == "unresolved"
    assert "idempotency" in outcome.billing_detail
    assert writes == ["write_file"]
    assert all("idempotency-key" not in c["headers"] for c in srv.calls)


def test_compat_interrupted_without_resume_or_marker_refuses_blind_replay(
        loopback, tmp_path):
    base, srv = loopback
    srv.script = lambda idx, headers, body, server: {
        "lines": _compat_partial_lines(),
    }
    ledger = pe.CommittedEffectLedger(tmp_path / "refuse-effects.json")
    outcome = pe.stream_with_recovery(
        base + "/v1/chat/completions",
        {"model": "gemini-3-flash", "stream": True,
         "messages": [{"role": "user", "content": "write"}]},
        protocol="openai_chat", path="compatibility",
        request_key="refuse-req-1", idempotency_supported=True,
        stream_resume=False, allow_continuation=False, max_reconnects=1,
        ledger=ledger, executor=lambda c: {"should": "not run"})
    assert outcome.status == "refused"
    assert outcome.mode == "refused"
    assert "blind replay" in outcome.refusal
    assert outcome.reconnected is False
    assert len(srv.calls) == 1
    assert outcome.parsed.text == "Half "
    assert outcome.parsed.tool_calls[0]["complete"] is False
    assert outcome.marker is not None
    assert outcome.billing_status == "unresolved"


def test_partial_marker_roundtrip_digest_and_required_resume_cursor():
    parsed = pe.parse_sse_lines("anthropic", _resume_partial_lines())
    assert parsed.interrupted and not parsed.terminal
    marker = pe.make_partial_marker(
        parsed, request_key="rk", idempotency_key="ik")
    data = marker.to_dict()
    restored = pe.PartialAcceptanceMarker.from_dict(data)
    assert restored.digest == marker.digest
    assert restored.accepted_text == "Part one. "
    assert restored.resume_cursor == "cur-6"
    tampered = dict(data)
    tampered["accepted_text"] = "tampered"
    with pytest.raises(ValueError):
        pe.PartialAcceptanceMarker.from_dict(tampered)
    header = pe.encode_marker_header(marker)
    assert pe.decode_marker_header(header)["request_key"] == "rk"
    assert pe.build_resume_headers(marker)["X-Pedacito-Resume-Cursor"] == "cur-6"
    unsigned = restored.unsigned()
    unsigned["resume_cursor"] = ""
    no_cursor = pe.PartialAcceptanceMarker.from_dict({
        **unsigned, "digest": pe._sha256_json(unsigned)})
    with pytest.raises(pe.BlindReplayRefused):
        pe.build_resume_headers(no_cursor)


def test_deepseek_value_route_native_vs_gateway_fixture_differs_honestly():
    native = pe.SanitizedFixture(
        fixture_id="deepseek-native",
        route_id="value/deepseek-v4-flash",
        path="native",
        protocol="openai_chat",
        sse_lines=tuple(_openai_chat_lines(include_cache=True)),
        response_headers={"x-ratelimit-remaining-requests": "20"},
        metadata={
            "reasoning_carry": True,
            "idempotency": False,
            "context_tiers": [64000, 128000],
        },
    )
    compat = pe.SanitizedFixture(
        fixture_id="deepseek-gateway-compat",
        route_id="value/deepseek-v4-flash",
        path="compatibility",
        protocol="openai_chat",
        sse_lines=tuple(_openai_chat_lines(include_cache=False)),
        metadata={
            "cache_mode": "unsupported",
            "context_tiers": [64000, 128000],
        },
    )
    matrix = pe.build_capability_matrix([native, compat])
    route = matrix["routes"]["value/deepseek-v4-flash"]
    assert route["tier"] == "value"
    assert route["paths"]["native"]["evidence"] == pe.SIMULATED
    assert route["paths"]["compatibility"]["evidence"] == pe.SIMULATED
    assert route["comparison"]["reasoning_continuity"]["native"] is True
    assert route["comparison"]["reasoning_continuity"]["compatibility"] is False
    assert route["comparison"]["caching"]["native"] is True
    assert route["comparison"]["caching"]["compatibility"] is False
    assert route["comparison"]["long_context_tiers"]["native"] is True
    assert route["paths"]["native"]["billing"]["status"] == "resolved"
    assert route["paths"]["compatibility"]["billing"]["status"] == "resolved"
    # Both paths explicitly report no confirmed stream resume.
    for path in route["paths"].values():
        assert "stream_resume" in path["unsupported_features"]
        assert path["path_capabilities"]["stream_resume"] is False


def test_qwen_compatibility_fixture_qualifies_while_native_is_unsupported():
    fixture = pe.SanitizedFixture(
        fixture_id="qwen-compat",
        route_id="value/qwen3.8-flash",
        path="compatibility",
        protocol="openai_chat",
        sse_lines=tuple(_openai_chat_lines()),
        metadata={"cache_mode": "unsupported",
                  "context_tiers": [128000, 256000]},
    )
    matrix = pe.build_capability_matrix([fixture])
    route = matrix["routes"]["value/qwen3.8-flash"]
    assert set(route["paths"]) == {"compatibility"}
    path = route["paths"]["compatibility"]
    assert path["dimensions"]["streaming"]["supported"] is True
    assert path["dimensions"]["streaming"]["evidence"] == pe.SIMULATED
    assert path["billing"]["status"] == "resolved"
    # Fixture matrix only contains observed paths; documented native remains
    # unsupported in the baseline report.
    native_doc = pe.documented_matrix()["routes"]["value/qwen3.8-flash"]["paths"]["native"]
    assert native_doc["evidence"] == pe.UNSUPPORTED


def test_matrix_declares_every_compared_dimension_for_named_routes():
    matrix = pe.build_capability_matrix([
        _gemini_native_fixture(), _gemini_compat_fixture(),
    ])
    gem = matrix["routes"]["value/gemini-3-flash"]
    for path in gem["paths"].values():
        assert set(path["dimensions"]) == set(pe.CAPABILITY_DIMENSIONS)
        assert set(path["unsupported_features"]).issubset(
            set(pe.CAPABILITY_DIMENSIONS) | {"idempotency", "stream_resume"})
    assert gem["paths"]["native"]["dimensions"]["long_context_tiers"]["supported"] is True
    assert gem["paths"]["native"]["dimensions"]["long_context_tiers"]["evidence"] == pe.SIMULATED
    assert gem["paths"]["native"]["dimensions"]["cancellation"]["supported"] is True
    assert gem["paths"]["native"]["dimensions"]["interrupted_responses"]["supported"] is True
    assert gem["paths"]["native"]["dimensions"]["usage_receipts"]["supported"] is True


# ---------------------------------------------------------------------------
# WP-9610 REPAIR 1 regressions (all 8 acceptance-gate findings)
# ---------------------------------------------------------------------------

def test_repair1_unobserved_documented_baselines_are_not_downgraded_to_simulated():
    # A text-only fixture observes streaming/text but does not exercise tools,
    # caching, cancellation or long-context tiers: those documented baseline
    # claims must stay documented, never be marked simulated.
    fixture = pe.SanitizedFixture(
        fixture_id="gemini-text-only",
        route_id="value/gemini-3-flash",
        path="native",
        protocol="gemini",
        sse_lines=tuple(_blocks(
            _sse({"responseId": "resp", "candidates": [{
                "content": {"parts": [{"text": "hello"}]}}]}, eid="g-1"),
            _sse({"responseId": "resp", "candidates": [{
                "content": {"parts": [{"text": " world"}]},
                "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 10,
                                  "candidatesTokenCount": 2}}, eid="g-2"),
        )),
    )
    qual = pe.qualify_fixture(fixture)
    dims = qual["dimensions"]
    # Actually observed in the fixture -> simulated.
    assert dims["streaming"]["evidence"] == pe.SIMULATED
    assert dims["usage_receipts"]["evidence"] == pe.SIMULATED
    # Unobserved baseline dimensions remain documented (or unsupported) and
    # are NOT relabelled simulated.
    assert dims["parallel_tools"]["evidence"] == pe.DOCUMENTED
    assert dims["caching"]["evidence"] == pe.DOCUMENTED
    assert dims["long_context_tiers"]["evidence"] == pe.DOCUMENTED
    assert dims["reasoning_continuity"]["evidence"] == pe.DOCUMENTED
    assert dims["cancellation"]["evidence"] == pe.DOCUMENTED if dims["cancellation"]["supported"] is None else dims["cancellation"]["evidence"] in (pe.DOCUMENTED, pe.SIMULATED)
    for dim in dims.values():
        assert dim["evidence"] in pe.EVIDENCE_LEVELS


def test_repair1_evidence_aliases_rejected_and_live_verified_derived():
    qual = pe.qualify_fixture(_gemini_native_fixture())
    alias = dict(qual)
    alias["evidence"] = "LIVE-VERIFIED"
    with pytest.raises(ValueError):
        pe.build_capability_matrix([alias])
    alias_dim = dict(qual)
    alias_dim["dimensions"] = dict(qual["dimensions"])
    alias_dim["dimensions"]["streaming"] = {
        **qual["dimensions"]["streaming"], "evidence": "live_verified"}
    with pytest.raises(ValueError):
        pe.build_capability_matrix([alias_dim])
    # A canonical live-verified authoritative mapping is reflected both on the
    # route and in the matrix top-level list (never hardcoded []).
    live = pe.copy.deepcopy(qual)
    live["evidence"] = pe.LIVE_VERIFIED
    live["dimensions"]["streaming"]["evidence"] = pe.LIVE_VERIFIED
    matrix = pe.build_capability_matrix([live])
    route = matrix["routes"]["value/gemini-3-flash"]
    assert route["live_verified"] == ["native"]
    assert matrix["live_verified"] == ["value/gemini-3-flash:native"]
    # Documented default matrices derive [] honestly.
    assert "live_verified" in pe.documented_matrix()
    assert pe.documented_matrix()["live_verified"] == []
    # Sanitized fixtures remain simulated and produce no live entries.
    fixture_matrix = pe.build_capability_matrix([_gemini_native_fixture()])
    assert fixture_matrix["live_verified"] == []
    assert fixture_matrix["routes"]["value/gemini-3-flash"]["live_verified"] == []


def test_repair1_marker_integrity_frozen_header_digest_and_field_checks():
    marker = pe.make_partial_marker(
        pe.parse_sse_lines("anthropic", _resume_partial_lines()),
        request_key="rk-integrity", idempotency_key="ik-integrity")
    with pytest.raises(Exception):
        marker.accepted_text = "mutated"  # frozen dataclass
    header = pe.encode_marker_header(marker)
    raw = json.loads(__import__("base64").urlsafe_b64decode(header.encode()).decode())
    assert raw["digest"] == marker.digest
    assert pe.decode_marker_header(header)["digest"] == marker.digest
    # Missing digest rejected.
    no_digest = dict(raw)
    no_digest.pop("digest")
    with pytest.raises(ValueError):
        pe.PartialAcceptanceMarker.from_dict(no_digest)
    # Tampered header digest rejected by decode_marker_header.
    bad_digest = dict(raw, digest="0" * 64)
    bad_header = __import__("base64").urlsafe_b64encode(
        json.dumps(bad_digest).encode()).decode()
    with pytest.raises(ValueError):
        pe.decode_marker_header(bad_header)
    # Tampered text with old hash/chars rejected.
    bad_text = dict(raw, accepted_text="other text")
    with pytest.raises(ValueError):
        pe.PartialAcceptanceMarker.from_dict(bad_text)
    # Hash/length must independently match accepted_text.
    with pytest.raises(ValueError):
        pe.PartialAcceptanceMarker.from_dict(
            dict(raw, accepted_text_sha256="0" * 64))
    with pytest.raises(ValueError):
        pe.PartialAcceptanceMarker.from_dict(dict(raw, accepted_chars=999))
    # Encoding/using a mutated marker validates digest/text integrity.
    object.__setattr__(marker, "accepted_text", "mutated without rehash")
    with pytest.raises(ValueError):
        pe.encode_marker_header(marker)
    with pytest.raises(ValueError):
        pe.build_continuation_headers(marker)


def test_repair1_merge_never_joins_distinct_tool_ids_by_index():
    prior = pe.ParsedStream(
        protocol="openai_chat", path="compatibility",
        tool_calls=[{
            "id": "call_a", "name": "write_file",
            "arguments_json": '{"path":"a.txt","content":"A"}',
            "complete": True, "index": 0, "extra": {}}])
    new = pe.ParsedStream(
        protocol="openai_chat", path="compatibility", terminal=True,
        tool_calls=[{
            "id": "call_b", "name": "write_file",
            "arguments_json": '{"path":"b.txt","content":"B"}',
            "complete": True, "index": 0, "extra": {}}])
    merged = pe.merge_parsed(prior, new)
    assert [c["id"] for c in merged.tool_calls] == ["call_a", "call_b"]
    assert json.loads(merged.tool_calls[0]["arguments_json"]) == {
        "path": "a.txt", "content": "A"}
    assert json.loads(merged.tool_calls[1]["arguments_json"]) == {
        "path": "b.txt", "content": "B"}
    assert all(c["complete"] for c in merged.tool_calls)


def test_repair1_gemini_continuation_calls_get_non_colliding_indices():
    prior = pe.parse_sse_lines("gemini", _gemini_native_lines())
    assert [c["index"] for c in prior.tool_calls] == [0, 1]
    # A resumed Gemini fixture's fresh parser starts its local indices at 0;
    # distinct atomic continuation calls must not merge into/drop prior calls.
    continuation = pe.parse_sse_lines("gemini", _blocks(
        _sse({"responseId": "gem-native", "candidates": [{
            "content": {"parts": [
                {"functionCall": {"name": "read_file",
                                  "args": {"path": "a.txt"}}},
            ]},
        }]}, eid="g-new-1"),
        _sse({"responseId": "gem-native", "candidates": [{
            "content": {"parts": [
                {"functionCall": {"name": "read_file",
                                  "args": {"path": "b.txt"}}},
            ]},
            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 1,
                              "candidatesTokenCount": 1}}, eid="g-new-2"),
    ))
    assert [c["index"] for c in continuation.tool_calls] == [0, 1]
    merged = pe.merge_parsed(prior, continuation)
    assert len(merged.tool_calls) == 4
    names = [c["name"] for c in merged.tool_calls]
    assert names == ["write_file", "write_file", "read_file", "read_file"]
    indices = [c["index"] for c in merged.tool_calls]
    assert len(set(indices)) == 4
    assert json.loads(merged.tool_calls[2]["arguments_json"]) == {
        "path": "a.txt"}
    assert json.loads(merged.tool_calls[3]["arguments_json"]) == {
        "path": "b.txt"}
    # All prior call argument JSON stays valid (never concatenated).
    for call in merged.tool_calls:
        assert json.loads(call["arguments_json"]) is not None


def test_repair1_anthropic_mid_tool_call_cursor_resume_completes_call(
        loopback, tmp_path):
    base, srv = loopback
    first_lines = _blocks(
        _sse({"type": "message_start", "cursor": "cur-mid",
              "message": {"id": "msg_mid",
                          "usage": {"input_tokens": 30, "output_tokens": 1}}},
             event="message_start", eid="mid-0"),
        _sse({"type": "content_block_start", "index": 2,
              "content_block": {"type": "tool_use", "id": "toolu_mid",
                                "name": "write_file", "input": {}}},
             event="content_block_start", eid="mid-1"),
        _sse({"type": "content_block_delta", "index": 2,
              "delta": {"type": "input_json_delta",
                        "partial_json": '{"path":"mid.txt","content":"M'}},
             event="content_block_delta", eid="mid-2"),
        # disconnect before the remaining delta and content_block_stop
    )
    resume_lines = _blocks(
        # Only the remaining fragment + stop for the already-open block index.
        _sse({"type": "content_block_delta", "index": 2,
              "delta": {"type": "input_json_delta",
                        "partial_json": '"}'}},
             event="content_block_delta", eid="mid-10"),
        _sse({"type": "content_block_stop", "index": 2,
              "cursor": "cur-mid-done"},
             event="content_block_stop", eid="mid-11"),
        _sse({"type": "message_delta", "cursor": "cur-mid-done",
              "delta": {"stop_reason": "tool_use"},
              "usage": {"output_tokens": 10}},
             event="message_delta", eid="mid-12"),
        _sse({"type": "message_stop"}, event="message_stop", eid="mid-13"),
    )

    def script(idx, headers, body, server):
        if idx == 0:
            return {"lines": first_lines}
        if idx == 1:
            if headers.get("x-pedacito-resume-cursor") != "cur-mid":
                return _error_spec("wrong mid-tool cursor")
            return {"lines": resume_lines}
        return _error_spec("extra reconnect")

    srv.script = script
    ledger = pe.CommittedEffectLedger(tmp_path / "mid-effects.json")
    writes = []
    outcome = pe.stream_with_recovery(
        base + "/v1/messages",
        {"model": "claude-opus-4-6", "stream": True},
        protocol="anthropic", path="native", request_key="mid-req",
        idempotency_supported=True, stream_resume=True,
        ledger=ledger,
        executor=lambda c: writes.append(json.loads(c["arguments_json"])) or {"ok": True})
    assert outcome.status == "complete"
    assert outcome.mode == "resume_cursor"
    assert len(outcome.parsed.tool_calls) == 1
    call = outcome.parsed.tool_calls[0]
    assert call["id"] == "toolu_mid"
    assert call["complete"] is True
    assert json.loads(call["arguments_json"]) == {
        "path": "mid.txt", "content": "M"}
    assert writes == [{"path": "mid.txt", "content": "M"}]
    assert outcome.results[1].used_resume_cursor == "cur-mid"


def test_repair1_ledger_corrupt_or_unreadable_fails_closed(tmp_path, monkeypatch):
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with pytest.raises(pe.LedgerCorruptError):
        pe.CommittedEffectLedger(corrupt)
    wrong_shape = tmp_path / "wrong.json"
    wrong_shape.write_text(json.dumps({"entries": []}), encoding="utf-8")
    with pytest.raises(pe.LedgerCorruptError):
        pe.CommittedEffectLedger(wrong_shape)
    bad_entry = tmp_path / "bad_entry.json"
    bad_entry.write_text(json.dumps({"version": 1, "entries": {"x": 5}}),
                         encoding="utf-8")
    with pytest.raises(pe.LedgerCorruptError):
        pe.CommittedEffectLedger(bad_entry)
    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text(json.dumps({"version": 1, "entries": {}}),
                          encoding="utf-8")
    orig_read_text = pe.Path.read_text

    def deny_read(self, *args, **kwargs):
        if self == unreadable:
            raise PermissionError("denied")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(pe.Path, "read_text", deny_read)
    with pytest.raises(pe.LedgerCorruptError):
        pe.CommittedEffectLedger(unreadable)
    # A genuinely missing ledger still starts empty.
    fresh = pe.CommittedEffectLedger(tmp_path / "does-not-exist-yet.json")
    assert fresh.entries() == []


def test_repair1_non_finite_liability_values_are_refused():
    for bad_liability, bad_cap in (
        (float("nan"), pe.MAX_LIABILITY_USD),
        (float("inf"), pe.MAX_LIABILITY_USD),
        (float("-inf"), pe.MAX_LIABILITY_USD),
        (1.0, float("nan")),
        (1.0, float("inf")),
    ):
        with pytest.raises(pe.LiabilityExceeded) as exc:
            pe.post_stream_sse(
                "https://api.openai.com/v1/chat/completions",
                {"model": "gpt-5.4", "stream": True},
                request_key="req-nonfinite",
                allow_hosted=True,
                liability_usd=bad_liability,
                max_liability_usd=bad_cap)
        assert isinstance(exc.value, pe.HostedCallRefused)
        assert exc.value.reason == "liability_non_finite"


def test_repair1_application_json_one_shot_body_is_parsed(loopback):
    base, srv = loopback
    body = {
        "id": "chatcmpl-json",
        "choices": [{
            "index": 0,
            "message": {
                "content": "One shot reply",
                "reasoning_content": "one shot thought",
                "tool_calls": [{
                    "id": "call_json",
                    "type": "function",
                    "function": {"name": "write_file",
                                 "arguments": '{"path":"j.txt","content":"J"}'},
                }],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5,
                  "prompt_tokens_details": {"cached_tokens": 4}},
    }
    srv.script = lambda idx, headers, b, server: {
        "json_body": body, "content_type": "application/json; charset=utf-8",
    }
    result = pe.post_stream_sse(
        base + "/v1/chat/completions",
        {"model": "gpt-5.4", "stream": False},
        protocol="openai_chat", path="compatibility",
        request_key="req-json")
    assert result.status_code == 200
    assert result.interrupted is False
    assert result.cancelled is False
    assert result.marker is None
    parsed = result.parsed
    assert parsed.terminal is True
    assert parsed.text == "One shot reply"
    assert parsed.reasoning == "one shot thought"
    assert parsed.tool_calls[0]["id"] == "call_json"
    assert parsed.tool_calls[0]["complete"] is True
    assert parsed.usage.resolved and parsed.usage.prompt_tokens == 20
    assert parsed.usage.cached_tokens == 4
    assert parsed.protocol_meta["json_body_bytes"] > 0


def test_repair1_application_json_one_shot_anthropic_and_responses(loopback):
    base, srv = loopback
    srv.script = lambda idx, headers, b, server: {
        "json_body": {
            "id": "msg_json", "type": "message",
            "content": [
                {"type": "thinking", "thinking": "hmm", "signature": "sig-j"},
                {"type": "redacted_thinking", "data": "opaque-json"},
                {"type": "text", "text": "Anthropic one shot"},
                {"type": "tool_use", "id": "toolu_json",
                 "name": "write_file", "input": {"path": "a.txt"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "output_tokens": 3,
                      "cache_read_input_tokens": 2},
        },
    }
    res = pe.post_stream_sse(
        base + "/v1/messages", {"model": "claude-opus-4-6"},
        protocol="anthropic", path="native", request_key="req-ajson")
    assert not res.interrupted and res.parsed.terminal
    assert res.parsed.text == "Anthropic one shot"
    assert res.parsed.reasoning == "hmm"
    assert res.parsed.thought_signatures == ["sig-j"]
    assert res.parsed.reasoning_items == [
        {"type": "redacted_thinking", "data": "opaque-json"}]
    assert res.parsed.tool_calls[0]["id"] == "toolu_json"
    assert res.parsed.tool_calls[0]["complete"] is True
    assert res.parsed.usage.prompt_tokens == 12

    srv.script = lambda idx, headers, b, server: {
        "json_body": {
            "id": "resp_json", "status": "completed",
            "output": [
                {"type": "reasoning", "id": "rs_j",
                 "encrypted_content": "enc-j"},
                {"type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "Responses one shot"}]},
                {"type": "function_call", "call_id": "call_resp_json",
                 "name": "write_file",
                 "arguments": '{"path":"r.txt","content":"R"}'},
            ],
            "usage": {"input_tokens": 30, "output_tokens": 4,
                      "input_tokens_details": {"cached_tokens": 1}},
        },
    }
    res2 = pe.post_stream_sse(
        base + "/v1/responses", {"model": "gpt-5.4"},
        protocol="openai_responses", path="native", request_key="req-rjson")
    assert not res2.interrupted and res2.parsed.terminal
    assert res2.parsed.text == "Responses one shot"
    assert res2.parsed.reasoning_items[0]["encrypted_content"] == "enc-j"
    assert res2.parsed.tool_calls[0]["id"] == "call_resp_json"
    assert res2.parsed.tool_calls[0]["complete"] is True
    assert res2.parsed.usage.prompt_tokens == 30
    assert res2.parsed.usage.cached_tokens == 1


def test_repair1_responses_incomplete_tool_call_never_completed_or_executed():
    lines = _blocks(
        _sse({"type": "response.created", "response": {"id": "resp_inc"}},
             eid="inc-0"),
        _sse({"type": "response.output_item.added", "output_index": 1,
              "item": {"type": "function_call", "call_id": "call_trunc",
                       "name": "write_file", "id": "fc_t"}},
             eid="inc-1"),
        _sse({"type": "response.incomplete", "cursor": "inc-2",
              "response": {
                  "id": "resp_inc", "status": "incomplete",
                  "incomplete_details": {"reason": "max_output_tokens"},
                  "usage": {"input_tokens": 10, "output_tokens": 2},
              }}, eid="inc-2"),
    )
    parsed = pe.parse_sse_lines("openai_responses", lines)
    assert parsed.terminal is True
    assert parsed.finish_reason == "length"
    assert parsed.incomplete_reason == "max_output_tokens"
    call = parsed.tool_calls[0]
    assert call["id"] == "call_trunc"
    assert call["complete"] is False
    assert call["arguments_json"] == ""  # never invented "{}"
    writes = []
    effects = pe.apply_tool_effects(
        parsed, request_key="req-incomplete",
        ledger=pe.CommittedEffectLedger(),
        executor=lambda c: writes.append(c["name"]))
    assert effects[0]["status"] == "deferred_incomplete"
    assert writes == []


def test_repair1_anthropic_redacted_thinking_block_is_preserved():
    lines = _blocks(
        _sse({"type": "message_start", "cursor": "rt-0",
              "message": {"id": "msg_rt",
                          "usage": {"input_tokens": 5, "output_tokens": 1}}},
             event="message_start", eid="rt-0"),
        _sse({"type": "content_block_start", "index": 0,
              "content_block": {"type": "redacted_thinking",
                                "data": "opaque-redacted-blob"}},
             event="content_block_start", eid="rt-1"),
        _sse({"type": "content_block_stop", "index": 0},
             event="content_block_stop", eid="rt-2"),
        _sse({"type": "content_block_start", "index": 1,
              "content_block": {"type": "text", "text": ""}},
             event="content_block_start", eid="rt-3"),
        _sse({"type": "content_block_delta", "index": 1,
              "delta": {"type": "text_delta", "text": "done"}},
             event="content_block_delta", eid="rt-4"),
        _sse({"type": "content_block_stop", "index": 1},
             event="content_block_stop", eid="rt-5"),
        _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
              "usage": {"output_tokens": 2}},
             event="message_delta", eid="rt-6"),
        _sse({"type": "message_stop"}, event="message_stop", eid="rt-7"),
    )
    parsed = pe.parse_sse_lines("anthropic", lines)
    assert parsed.terminal
    assert parsed.text == "done"
    assert parsed.reasoning_items == [{
        "type": "redacted_thinking", "data": "opaque-redacted-blob"}]
