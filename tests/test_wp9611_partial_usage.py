"""WP-9611 repair 3 regressions: partial/absent provider usage provenance.

Exercises the real loopback OpenAI-compatible adapter -> LLMClient ->
compute_actual_cost -> strict/advisory BillingLedger path, plus provider
normalization presence for Anthropic, Gemini and OpenAI Responses.
"""
from __future__ import annotations

import contextlib
import http.server
import json
import socketserver
import threading

import pytest

from pedacito import billing, transport_anthropic, transport_gemini, transport_openai
from pedacito.config import Config
from pedacito.llm import BudgetExceeded, LLMClient
from pedacito.llm.tokens import estimate_tokens


def _usage_body(usage, *, include_usage: bool = True):
    body = {
        "id": "x",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-mock",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }],
    }
    if include_usage:
        body["usage"] = usage
    return body


def _sse_body(usage):
    def chunk(payload):
        return "data: " + json.dumps(payload)
    lines = [
        chunk({
            "id": "x", "object": "chat.completion.chunk", "created": 1,
            "model": "gpt-mock",
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": "ok"},
                "finish_reason": None,
            }],
        }),
        chunk({
            "id": "x", "object": "chat.completion.chunk", "created": 1,
            "model": "gpt-mock",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }),
        chunk({
            "id": "x", "object": "chat.completion.chunk", "created": 1,
            "model": "gpt-mock", "choices": [], "usage": usage,
        }),
        "data: [DONE]",
    ]
    return {"_sse": True, "lines": lines}


@contextlib.contextmanager
def _loopback(responses: dict, seen: list | None = None):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            if seen is not None:
                seen.append(req)
            entry = responses.get(req.get("model", ""), responses["complete"])
            if isinstance(entry, dict) and entry.get("_sse"):
                data = "".join(line + "\n\n" for line in entry["lines"]).encode()
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            data = json.dumps(entry).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = Server(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def _cfg(base_url: str, model: str) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.provider = "openai"
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-partial-usage"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 2.0
    cfg.price_output_per_mtok = 8.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    return cfg


def _last_reservation_entry(ledger: billing.BillingLedger) -> dict:
    entries = [
        e for e in ledger.export_receipt()["entries"]
        if e.get("reservation_id")
    ]
    assert entries
    return entries[-1]


def test_strict_ledger_refuses_partial_absent_and_malformed_usage(tmp_path):
    responses = {
        "complete": _usage_body({"prompt_tokens": 1000, "completion_tokens": 200}),
        "prompt_only": _usage_body({"prompt_tokens": 1000}),
        "completion_only": _usage_body({"completion_tokens": 200}),
        "total_only": _usage_body({"total_tokens": 1200}),
        "empty_usage": _usage_body({}),
        "missing_usage": _usage_body(None, include_usage=False),
        "malformed_prompt": _usage_body({"prompt_tokens": "bad", "completion_tokens": 200}),
        "negative_prompt": _usage_body({"prompt_tokens": -1, "completion_tokens": 200}),
    }
    cases = [
        ("prompt_only", "partial", ["completion_tokens"], False, True, "partial_usage_strict"),
        ("completion_only", "partial", ["prompt_tokens"], True, False, "partial_usage_strict"),
        ("total_only", "missing", ["prompt_tokens", "completion_tokens"], True, True, "missing_usage_strict"),
        ("empty_usage", "missing", ["prompt_tokens", "completion_tokens"], True, True, "missing_usage_strict"),
        ("missing_usage", "missing", ["prompt_tokens", "completion_tokens"], True, True, "missing_usage_strict"),
        ("malformed_prompt", "partial", ["prompt_tokens"], True, False, "partial_usage_strict"),
        ("negative_prompt", "partial", ["prompt_tokens"], True, False, "partial_usage_strict"),
    ]
    with _loopback(responses) as base:
        for i, (model, status, missing, pt_est, ct_est, reason) in enumerate(cases):
            ledger = billing.BillingLedger(
                tmp_path / f"strict_{i}.json",
                root_task_id="root",
                max_cost_usd=10.0,
                strict=True,
            )
            cfg = _cfg(base, model)
            with billing.use_ledger(ledger, cfg):
                client = LLMClient(cfg)
                client.echo_stream = False
                with pytest.raises(BudgetExceeded):
                    client.chat([{"role": "user", "content": "hi"}], 100, stream=False)
            entry = _last_reservation_entry(ledger)
            assert entry["status"] == "ambiguous_retained"
            assert entry["reason"] == reason
            assert entry["actual_usd"] is None
            assert entry["usage_reported"] is False
            assert entry["is_estimated"] is True
            assert entry["usage_count_confidence"] == billing.COUNT_UNKNOWN
            assert entry["usage_complete"] is False
            assert entry["usage_status"] == status
            assert entry["missing_usage_components"] == missing
            assert entry["prompt_tokens_estimated"] is pt_est
            assert entry["completion_tokens_estimated"] is ct_est
            assert entry["retained_liability_usd"] > 0.0
            # Missing components are never presented as confirmed zero exact.
            if pt_est:
                assert entry["prompt_tokens_estimated"] is True
            if ct_est:
                assert entry["completion_tokens_estimated"] is True
            snap = ledger.snapshot()
            assert snap["poisoned"] is True
            assert snap["unknown_usd"] > 0.0


def test_complete_usage_with_explicit_zero_is_exact(tmp_path):
    responses = {
        "complete": _usage_body({"prompt_tokens": 1000, "completion_tokens": 200}),
        "prompt_zero": _usage_body({"prompt_tokens": 0, "completion_tokens": 200}),
        "completion_zero": _usage_body({"prompt_tokens": 1000, "completion_tokens": 0}),
        "both_zero": _usage_body({"prompt_tokens": 0, "completion_tokens": 0}),
    }
    expected = [
        ("complete", 0.0036, 1000, 200),
        ("prompt_zero", 0.0016, 0, 200),
        ("completion_zero", 0.002, 1000, 0),
        ("both_zero", 0.0, 0, 0),
    ]
    with _loopback(responses) as base:
        for i, (model, usd, prompt, completion) in enumerate(expected):
            ledger = billing.BillingLedger(
                tmp_path / f"complete_{i}.json",
                root_task_id="root",
                max_cost_usd=10.0,
                strict=True,
            )
            cfg = _cfg(base, model)
            records = []
            with billing.use_ledger(ledger, cfg):
                client = LLMClient(cfg)
                client.echo_stream = False
                client.on_call = records.append
                assert client.chat(
                    [{"role": "user", "content": "hi"}], 100, stream=False) == "ok"
            entry = _last_reservation_entry(ledger)
            assert entry["status"] == "settled"
            assert entry["actual_usd"] == pytest.approx(usd)
            assert entry["usage_reported"] is True
            assert entry["is_estimated"] is False
            assert entry["usage_count_confidence"] == billing.COUNT_EXACT
            assert entry["usage_complete"] is True
            assert entry["usage_status"] == "complete"
            assert entry["missing_usage_components"] == []
            assert entry["prompt_tokens"] == prompt
            assert entry["completion_tokens"] == completion
            assert entry["prompt_tokens_estimated"] is False
            assert entry["completion_tokens_estimated"] is False
            record = records[-1]
            assert record["usage_reported"] is True
            assert record["estimated"] is False
            assert record["usage_complete"] is True
            assert record["usage_status"] == "complete"
            assert record["missing_usage_components"] == []
            assert record["prompt_tokens_estimated"] is False
            assert record["completion_tokens_estimated"] is False
            assert client.stats["usage_complete_calls"] == 1
            assert client.stats["usage_partial_calls"] == 0
            assert client.stats["usage_missing_calls"] == 0


def test_advisory_ledger_marks_partial_and_absent_usage_non_exact(tmp_path):
    responses = {
        "complete": _usage_body({"prompt_tokens": 1000, "completion_tokens": 200}),
        "prompt_only": _usage_body({"prompt_tokens": 1000}),
        "completion_only": _usage_body({"completion_tokens": 200}),
        "total_only": _usage_body({"total_tokens": 1200}),
        "missing_usage": _usage_body(None, include_usage=False),
    }
    cases = [
        ("prompt_only", "partial", ["completion_tokens"], False, True),
        ("completion_only", "partial", ["prompt_tokens"], True, False),
        ("total_only", "missing", ["prompt_tokens", "completion_tokens"], True, True),
        ("missing_usage", "missing", ["prompt_tokens", "completion_tokens"], True, True),
    ]
    with _loopback(responses) as base:
        for i, (model, status, missing, pt_est, ct_est) in enumerate(cases):
            ledger = billing.BillingLedger(
                tmp_path / f"adv_{i}.json",
                root_task_id="root",
                max_cost_usd=10.0,
                strict=False,
            )
            cfg = _cfg(base, model)
            records = []
            with billing.use_ledger(ledger, cfg):
                client = LLMClient(cfg)
                client.echo_stream = False
                client.on_call = records.append
                assert client.chat(
                    [{"role": "user", "content": "hi"}], 100, stream=False) == "ok"
            entry = _last_reservation_entry(ledger)
            assert entry["status"] == "settled"
            assert entry["actual_usd"] is None
            assert entry["usage_reported"] is False
            assert entry["is_estimated"] is True
            assert entry["usage_count_confidence"] != billing.COUNT_EXACT
            assert entry["usage_count_confidence"] in (
                billing.COUNT_ADVISORY_ESTIMATE, billing.COUNT_UNKNOWN)
            assert entry["usage_complete"] is False
            assert entry["usage_status"] == status
            assert entry["missing_usage_components"] == missing
            assert entry["prompt_tokens_estimated"] is pt_est
            assert entry["completion_tokens_estimated"] is ct_est
            assert entry["retained_liability_usd"] > 0.0
            assert entry["estimated_usd"] >= 0.0
            record = records[-1]
            assert record["usage_reported"] is False
            assert record["estimated"] is True
            assert record["usage_status"] == status
            assert record["missing_usage_components"] == missing
            assert record["prompt_tokens_estimated"] is pt_est
            assert record["completion_tokens_estimated"] is ct_est
            if status == "partial":
                assert client.stats["usage_partial_calls"] == 1
            else:
                assert client.stats["usage_missing_calls"] == 1
            assert client.stats["usage_complete_calls"] == 0
            if pt_est:
                assert client.stats["prompt_tokens_estimated"] == 1
            if ct_est:
                assert client.stats["completion_tokens_estimated"] == 1


def test_streaming_partial_usage_is_not_promoted_to_exact(tmp_path):
    responses = {
        "complete": _usage_body({"prompt_tokens": 100, "completion_tokens": 50}),
        "prompt_only": _sse_body({"prompt_tokens": 1000}),
        "completion_only": _sse_body({"completion_tokens": 200}),
    }
    with _loopback(responses) as base:
        # Complete SSE usage still settles exactly under a strict ledger.
        strict = billing.BillingLedger(
            tmp_path / "stream_strict_ok.json",
            root_task_id="root", max_cost_usd=10.0, strict=True,
        )
        cfg = _cfg(base, "complete")
        with billing.use_ledger(strict, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert client.chat(
                [{"role": "user", "content": "hi"}], 100, stream=True) == "ok"
        entry = _last_reservation_entry(strict)
        assert entry["status"] == "settled"
        assert entry["usage_count_confidence"] == billing.COUNT_EXACT
        assert entry["actual_usd"] == pytest.approx(0.0006)

        for i, (model, missing, pt_est, ct_est) in enumerate([
            ("prompt_only", ["completion_tokens"], False, True),
            ("completion_only", ["prompt_tokens"], True, False),
        ]):
            ledger = billing.BillingLedger(
                tmp_path / f"stream_adv_{i}.json",
                root_task_id="root", max_cost_usd=10.0, strict=False,
            )
            cfg = _cfg(base, model)
            records = []
            with billing.use_ledger(ledger, cfg):
                client = LLMClient(cfg)
                client.echo_stream = False
                client.on_call = records.append
                assert client.chat(
                    [{"role": "user", "content": "hi"}], 100, stream=True) == "ok"
            entry = _last_reservation_entry(ledger)
            assert entry["status"] == "settled"
            assert entry["actual_usd"] is None
            assert entry["usage_reported"] is False
            assert entry["usage_count_confidence"] != billing.COUNT_EXACT
            assert entry["usage_status"] == "partial"
            assert entry["missing_usage_components"] == missing
            assert entry["prompt_tokens_estimated"] is pt_est
            assert entry["completion_tokens_estimated"] is ct_est
            # Provider-reported component is preserved, not overwritten/zeroed.
            if model == "prompt_only":
                assert entry["prompt_tokens"] == 1000
            else:
                assert entry["completion_tokens"] == 200
            record = records[-1]
            assert record["usage_reported"] is False
            assert record["estimated"] is True
            assert record["usage_status"] == "partial"
            assert record["missing_usage_components"] == missing


def test_provider_normalisation_preserves_prompt_completion_presence():
    # Anthropic buffered + SSE.
    a_prompt = transport_anthropic.parse_json_response({
        "content": [{"type": "text", "text": "x"}],
        "usage": {"input_tokens": 100},
    })
    assert a_prompt["usage"]["prompt_tokens"] == 100
    assert "completion_tokens" not in a_prompt["usage"]
    a_out = transport_anthropic.parse_json_response({
        "content": [], "usage": {"output_tokens": 20},
    })
    assert "prompt_tokens" not in a_out["usage"]
    assert a_out["usage"]["completion_tokens"] == 20
    a_zero = transport_anthropic.parse_json_response({
        "content": [], "usage": {"input_tokens": 0, "output_tokens": 0},
    })
    assert a_zero["usage"]["prompt_tokens"] == 0
    assert a_zero["usage"]["completion_tokens"] == 0

    class Resp:
        def __init__(self, lines):
            self._lines = lines

        def iter_lines(self, decode_unicode=False):
            yield from self._lines

    a_sse = transport_anthropic.parse_sse_stream(Resp([
        'data: {"type":"message_start","message":{"usage":{"input_tokens":100}}}',
        'data: {"type":"message_stop"}',
    ]))
    assert a_sse["usage"]["prompt_tokens"] == 100
    assert "completion_tokens" not in a_sse["usage"]

    # Gemini buffered.
    g_prompt = transport_gemini.parse_response({
        "candidates": [], "usageMetadata": {"promptTokenCount": 100},
    })
    assert g_prompt["usage"]["prompt_tokens"] == 100
    assert "completion_tokens" not in g_prompt["usage"]
    g_out = transport_gemini.parse_response({
        "candidates": [], "usageMetadata": {"candidatesTokenCount": 20},
    })
    assert "prompt_tokens" not in g_out["usage"]
    assert g_out["usage"]["completion_tokens"] == 20
    g_zero = transport_gemini.parse_response({
        "candidates": [],
        "usageMetadata": {"promptTokenCount": 0, "candidatesTokenCount": 0},
    })
    assert g_zero["usage"]["prompt_tokens"] == 0
    assert g_zero["usage"]["completion_tokens"] == 0
    g_total = transport_gemini.parse_response({
        "candidates": [], "usageMetadata": {"totalTokenCount": 1200},
    })
    assert "prompt_tokens" not in g_total["usage"]
    assert "completion_tokens" not in g_total["usage"]

    # OpenAI Responses buffered.
    r_prompt = transport_openai.parse_response({
        "id": "r", "output": [], "status": "completed",
        "usage": {"input_tokens": 100},
    })
    assert r_prompt["usage"]["prompt_tokens"] == 100
    assert "completion_tokens" not in r_prompt["usage"]
    r_out = transport_openai.parse_response({
        "id": "r", "output": [], "status": "completed",
        "usage": {"output_tokens": 20},
    })
    assert "prompt_tokens" not in r_out["usage"]
    assert r_out["usage"]["completion_tokens"] == 20
    r_zero = transport_openai.parse_response({
        "id": "r", "output": [], "status": "completed",
        "usage": {"input_tokens": 0, "output_tokens": 0},
    })
    assert r_zero["usage"]["prompt_tokens"] == 0
    assert r_zero["usage"]["completion_tokens"] == 0


def test_compute_actual_cost_direct_partial_provenance():
    cfg = _cfg("http://127.0.0.1:1/v1", "gpt-mock")
    quote = billing.quote_attempt(
        cfg,
        payload={
            "model": "gpt-mock",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 100,
        },
        max_tokens=100,
        estimate_fn=estimate_tokens,
    )
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 1000},
        prompt_est=10, out_tokens_est=20,
    )
    assert cost.usage_reported is False
    assert cost.actual_usd is None
    assert cost.is_estimated is True
    assert cost.usage_complete is False
    assert cost.usage_status == "partial"
    assert cost.missing_usage_components == ("completion_tokens",)
    assert cost.prompt_tokens == 1000
    assert cost.prompt_tokens_estimated is False
    assert cost.completion_tokens == 20
    assert cost.completion_tokens_estimated is True
    assert cost.estimated_usd > 0.0

def test_openrouter_stream_usage_only_chunk_settles_strict_without_poison(
        tmp_path):
    """Positive control: OpenRouter sends stream_options.include_usage, the
    final usage-only SSE frame lands with choices=[] (and reasoning_tokens can
    exceed completion_tokens on some upstreams). A strict ledger settles the
    exact prompt+completion cost and stays unpoisoned."""
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "prompt_tokens_details": {"cached_tokens": 400},
        "completion_tokens_details": {"reasoning_tokens": 250},
    }
    seen: list[dict] = []
    with _loopback({"complete": _sse_body(usage),
                    "glm-openrouter": _sse_body(usage)}, seen) as base:
        ledger = billing.BillingLedger(
            tmp_path / "or_strict_ok.json", root_task_id="root",
            max_cost_usd=10.0, strict=True)
        cfg = _cfg(base, "glm-openrouter")
        cfg.provider = "openrouter"
        cfg.price_cached_per_mtok = 0.5
        cfg.sources["price_cached_per_mtok"] = "profile 'mock' (explicit)"
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert client.chat(
                [{"role": "user", "content": "hi"}], 100, stream=True) == "ok"
        assert seen and seen[0].get("stream_options") == {
            "include_usage": True}
        entry = _last_reservation_entry(ledger)
        assert entry["status"] == "settled"
        assert entry.get("reason", "") == ""
        assert entry["usage_reported"] is True
        assert entry["usage_complete"] is True
        assert entry["usage_status"] == "complete"
        assert entry["prompt_tokens"] == 1000
        assert entry["completion_tokens"] == 200
        # 600 fresh*$2 + 400 cached*$0.5 + 200 out*$8 = $0.0030
        assert entry["actual_usd"] == pytest.approx(0.0030)
        snap = ledger.snapshot()
        assert snap["poisoned"] is False
        assert snap["unknown_usd"] == 0.0


def test_openrouter_missing_usage_and_unknown_pricing_strict_still_refuse(
        tmp_path):
    """Negative controls: a genuinely usage-less billable stream and unknown
    pricing must both stay fail-closed under strict_cost_budget."""
    missing = {
        "_sse": True,
        "lines": [
            "data: " + json.dumps({
                "id": "x", "object": "chat.completion.chunk",
                "choices": [{"index": 0,
                             "delta": {"content": "ok"},
                             "finish_reason": None}]}),
            "data: " + json.dumps({
                "id": "x", "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {},
                             "finish_reason": "stop"}]}),
            "data: [DONE]",
        ],
    }
    with _loopback({"complete": missing, "glm-missing": missing}) as base:
        ledger = billing.BillingLedger(
            tmp_path / "or_strict_missing.json", root_task_id="root",
            max_cost_usd=10.0, strict=True)
        cfg = _cfg(base, "glm-missing")
        cfg.provider = "openrouter"
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            with pytest.raises(BudgetExceeded):
                client.chat(
                    [{"role": "user", "content": "hi"}], 100, stream=True)
        entry = _last_reservation_entry(ledger)
        assert entry["status"] == "ambiguous_retained"
        assert entry["reason"] == "missing_usage_strict"
        snap = ledger.snapshot()
        assert snap["poisoned"] is True

        # Unknown pricing also refuses before dispatch (no poisoned zero cost).
        unpriced = billing.BillingLedger(
            tmp_path / "or_strict_unpriced.json", root_task_id="root",
            max_cost_usd=10.0, strict=True)
        cfg_unknown = _cfg(base, "glm-missing")
        cfg_unknown.provider = "openrouter"
        cfg_unknown.price_input_per_mtok = None
        cfg_unknown.price_output_per_mtok = None
        cfg_unknown.sources.pop("price_input_per_mtok", None)
        cfg_unknown.sources.pop("price_output_per_mtok", None)
        quote = billing.quote_attempt(
            cfg_unknown,
            payload={"model": "glm-missing",
                     "messages": [{"role": "user", "content": "hi"}]},
            max_tokens=100, wire_model="glm-missing",
            endpoint=cfg_unknown.base_url)
        assert quote.price_status == billing.PRICE_STATUS_UNKNOWN
        with pytest.raises(billing.StrictBudgetRefusal) as exc:
            unpriced.reserve(quote)
        assert exc.value.reason_code == "unknown_pricing"

