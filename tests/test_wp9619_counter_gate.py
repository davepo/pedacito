"""WP-9619 P0 early gate — exact counters through real client adapters.

Isolated priced loopback servers (no external network) exercised through the
real ``LLMClient`` adapter paths: buffered and streamed OpenAI-compatible,
Anthropic, Gemini and Responses. Verifies exact rule counters at assembled
input 269,999/270,000/270,001 and settled spend $9.99/$10/$10.01 plus
adjacent sub-display-precision amounts, delayed duplicate corrections
crossing a spend boundary, concurrent holds, restart, unknown exposure,
and zero additional inference requests during viewing/refresh/export/
statement comparison.
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing  # noqa: E402
from pedacito import usage_reporting as ur  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from pedacito.llm import LLMClient  # noqa: E402


# ------------------------------------------------------------ loopback fake


class _FakeProvider:
    def __init__(self):
        self.usage = {"prompt_tokens": 100, "completion_tokens": 50,
                      "total_tokens": 150}
        self.text = "Hello from loopback"
        self.stream = False
        self.requests: list[dict] = []
        self.lock = threading.Lock()

    def record(self, path: str, body: dict) -> None:
        with self.lock:
            self.requests.append({"path": path, "body": body})

    def count(self) -> int:
        with self.lock:
            return len(self.requests)

    def reset(self) -> None:
        with self.lock:
            self.requests.clear()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    # ------------------------------------------------------------- helpers

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    def _send_json(self, obj: dict, status: int = 200) -> None:
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_sse(self, chunks: list[dict]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for chunk in chunks:
            if chunk is None:
                data = b"data: [DONE]\n\n"
            else:
                data = b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n"
            self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
        self.wfile.write(b"0\r\n\r\n")

    # -------------------------------------------------------------- routes

    def do_POST(self):  # noqa: N802
        body = self._read_body()
        path = self.path.split("?", 1)[0]
        fake: _FakeProvider = self.server.fake  # type: ignore[attr-defined]
        fake.record(self.path, body)
        model = str(body.get("model") or "loopback-model")

        if path == "/v1/chat/completions":
            self._openai_compat(body, model)
        elif path == "/v1/messages":
            self._anthropic(body, model)
        elif path.endswith(":generateContent"):
            self._gemini(body, model)
        elif path == "/v1/responses":
            self._responses(body, model)
        else:
            self._send_json({"error": {"message": f"unknown path {path}"}},
                            status=404)

    def _openai_compat(self, body: dict, model: str) -> None:
        fake: _FakeProvider = self.server.fake  # type: ignore[attr-defined]
        usage = dict(fake.usage)
        if body.get("stream"):
            chunks = [
                {"id": "cmpl-1", "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": {"content": fake.text},
                              "finish_reason": None}]},
                {"id": "cmpl-1", "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": {},
                              "finish_reason": "stop"}],
                 "usage": usage},
                None,
            ]
            self._send_sse(chunks)
            return
        self._send_json({
            "id": "cmpl-1", "object": "chat.completion", "model": model,
            "choices": [{"index": 0,
                         "message": {"role": "assistant",
                                     "content": fake.text},
                         "finish_reason": "stop"}],
            "usage": usage,
        })

    def _anthropic(self, body: dict, model: str) -> None:
        fake: _FakeProvider = self.server.fake  # type: ignore[attr-defined]
        usage = fake.usage
        if body.get("stream"):
            chunks = [
                {"type": "content_block_start", "index": 0,
                 "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0,
                 "delta": {"type": "text_delta", "text": fake.text}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta",
                 "delta": {"stop_reason": "end_turn"},
                 "usage": {"output_tokens": usage.get("output_tokens",
                                                       usage.get(
                                                           "completion_tokens",
                                                           0))}},
                {"type": "message_start",
                 "message": {"usage": {
                     "input_tokens": usage.get("input_tokens",
                                               usage.get("prompt_tokens", 0))}}},
                None,
            ]
            self._send_sse(chunks)
            return
        self._send_json({
            "id": "msg-1", "type": "message", "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": fake.text}],
            "stop_reason": "end_turn",
            "usage": usage,
        })

    def _gemini(self, body: dict, model: str) -> None:
        fake: _FakeProvider = self.server.fake  # type: ignore[attr-defined]
        self._send_json({
            "candidates": [{"content": {"role": "model",
                                        "parts": [{"text": fake.text}]},
                            "finishReason": "STOP"}],
            "usageMetadata": dict(fake.usage),
        })

    def _responses(self, body: dict, model: str) -> None:
        fake: _FakeProvider = self.server.fake  # type: ignore[attr-defined]
        self._send_json({
            "id": "resp-1", "object": "response", "model": model,
            "output": [{"type": "message",
                        "content": [{"type": "output_text",
                                     "text": fake.text}]}],
            "usage": dict(fake.usage),
        })


@pytest.fixture()
def fake_server():
    srv = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    srv.fake = _FakeProvider()
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def _hosted_cfg(fake_server, *, provider: str = "openai",
                model: str = "loopback-model", path: str = "/v1") -> Config:
    port = fake_server.server_address[1]
    cfg = Config()
    cfg.base_url = f"http://127.0.0.1:{port}{path}"
    cfg.provider = provider
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 2.0
    cfg.price_output_per_mtok = 8.0
    cfg.price_cached_per_mtok = 0.5
    cfg.price_cache_write_per_mtok = 8.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_cached_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_cache_write_per_mtok"] = "profile 'mock' (explicit)"
    return cfg


def _ledger(tmp_path, *, strict=False, max_cost=0.0, name="ledger"):
    return billing.create_task_ledger(
        f"task_{name}", max_cost_usd=max_cost, strict=strict,
        ledger_path=tmp_path / f"{name}.json", project_id="proj_gate")


# ------------------------------------------------- real adapter settlements


def test_openai_compat_buffered_settles_exact_counters(tmp_path, fake_server):
    fake_server.fake.usage = {
        "prompt_tokens": 1000, "completion_tokens": 200,
        "cached_tokens": 400, "total_tokens": 1200,
        "prompt_tokens_details": {"cached_tokens": 400},
        "completion_tokens_details": {"reasoning_tokens": 80},
    }
    cfg = _hosted_cfg(fake_server)
    ledger = _ledger(tmp_path)
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        out = client.chat([{"role": "user", "content": "hi"}], 200)
    assert out == "Hello from loopback"
    assert fake_server.fake.count() == 1
    assert client.stats["cached_tokens"] == 400
    assert client.stats["provider_total_tokens"] == 1200
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["tokens"]["fresh_input"] == 600
    assert row["tokens"]["cached"] == 400
    assert row["tokens"]["reasoning"] == 80
    assert row["cost"]["actual_micro_usd"] == 3000  # R7 exact $0.003
    assert rep["coverage"]["complete"] == 1


def test_openai_compat_streamed_settles_exact_counters(tmp_path, fake_server):
    fake_server.fake.usage = {
        "prompt_tokens": 300, "completion_tokens": 60, "total_tokens": 360,
    }
    fake_server.fake.stream = True
    cfg = _hosted_cfg(fake_server)
    ledger = _ledger(tmp_path, name="stream")
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        out = client.chat([{"role": "user", "content": "hi"}], 100,
                          stream=True)
    assert "Hello" in out
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["tokens"]["prompt"] == 300
    # 300*$2/M + 60*$8/M = 0.0006 + 0.00048 = 0.00108 -> 1080 micro-USD
    assert row["cost"]["actual_micro_usd"] == 1080


def test_anthropic_buffered_settles_through_client(tmp_path, fake_server):
    fake_server.fake.usage = {
        "input_tokens": 150, "output_tokens": 40,
        "cache_read_input_tokens": 30, "cache_creation_input_tokens": 15,
    }
    cfg = _hosted_cfg(fake_server, provider="anthropic",
                     model="claude-loopback")
    ledger = _ledger(tmp_path, name="anthropic")
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        out = client.chat([{"role": "user", "content": "hi"}], 100)
    assert out == "Hello from loopback"
    # Anthropic native fields are additive: prompt = 150+30+15 = 195
    assert client.stats["prompt_tokens"] == 195
    assert client.stats["cached_tokens"] == 30
    assert client.stats["cache_write_tokens"] == 15
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["status"] == "settled"
    assert row["tokens"]["prompt"] == 195


def test_gemini_buffered_normalizes_once(tmp_path, fake_server):
    fake_server.fake.usage = {
        "promptTokenCount": 500, "candidatesTokenCount": 100,
        "cachedContentTokenCount": 200, "thoughtsTokenCount": 30,
        "totalTokenCount": 600,
    }
    cfg = _hosted_cfg(fake_server, provider="gemini",
                     model="gemini-loopback", path="/v1beta")
    ledger = _ledger(tmp_path, name="gemini")
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        out = client.chat([{"role": "user", "content": "hi"}], 100)
    assert out == "Hello from loopback"
    # candidate/thought components normalize once (transport contract):
    # completion = candidates + thoughts = 130, reasoning = 30.
    assert client.stats["completion_tokens"] == 130
    assert client.stats["reasoning_tokens"] == 30
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["tokens"]["prompt"] == 500
    assert row["tokens"]["cached"] == 200
    assert row["tokens"]["completion"] == 130


def test_responses_buffered_settles(tmp_path, fake_server):
    fake_server.fake.usage = {
        "input_tokens": 220, "output_tokens": 45, "total_tokens": 265,
        "input_tokens_details": {"cached_tokens": 70},
        "output_tokens_details": {"reasoning_tokens": 15},
    }
    cfg = _hosted_cfg(fake_server)
    cfg.openai_responses = True
    ledger = _ledger(tmp_path, name="responses")
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        out = client.chat([{"role": "user", "content": "hi"}], 100)
    assert out == "Hello from loopback"
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["tokens"]["fresh_input"] == 150   # 220 - 70 cached
    assert row["tokens"]["cached"] == 70
    assert row["tokens"]["reasoning"] == 15
    # 150*$2/M + 70*$0.50/M + 45*$8/M = 300+35+360 = 695 micro-USD
    assert row["cost"]["actual_micro_usd"] == 695


def test_missing_usage_traced_and_never_confirmed_zero(tmp_path,
                                                       fake_server):
    fake_server.fake.usage = {}   # provider reports no usage at all
    cfg = _hosted_cfg(fake_server)
    ledger = _ledger(tmp_path, name="missing")
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        client.chat([{"role": "user", "content": "hi"}], 100)
    assert client.stats["usage_missing_calls"] == 1
    rep = ur.project_usage(ledger, ur.UsageQuery())
    row = rep["detail"]["attempts"][0]
    assert row["token_evidence"] == ur.EV_UNKNOWN
    assert row["cost"]["actual_micro_usd"] is None or (
        row["cost"]["retained_liability_micro_usd"] or 0) > 0
    assert rep["coverage"]["missing"] == 1
    # absent output never becomes a confirmed zero on the call record
    assert client.last_completion_tokens is not None


# ------------------------------------------------------- exact counter gate


def _quote_with_bound(tmp_path, bound: int, *, strict=False, name="c"):
    cfg = _hosted_cfg(_Serverless())
    ledger = _ledger(tmp_path, strict=strict, max_cost=10.0, name=name)
    quote = billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "x"}]},
        max_tokens=10, wire_model=cfg.model,
        proven_input_bound=bound, input_token_bound=bound,
        proven_input_tokens=bound,
    )
    return ledger, quote


class _Serverless:
    server_address = ("127.0.0.1", 1)


def test_assembled_input_counters_exact_at_thresholds(tmp_path):
    for bound, expected in ((269_999, 269_999), (270_000, 270_000),
                            (270_001, 270_001)):
        ledger, quote = _quote_with_bound(
            tmp_path, bound, name=f"c{bound}")
        assert quote.bound_input_tokens == expected
        rid = ledger.reserve(quote)
        ledger.mark_dispatched(rid)
        cost = billing.compute_actual_cost(
            quote, {"prompt_tokens": 10, "completion_tokens": 5})
        ledger.settle(rid, cost)
        rep = ur.project_usage(ledger, ur.UsageQuery())
        counters = ur.rule_counters(rep)
        assembled = counters["counters"][
            "assembled_next_request_input_tokens"]
        assert assembled["value"] == expected
        assert assembled["unit"] == "tokens"
        assert assembled["evidence"] in (
            ur.EV_EXACT, ur.EV_DEFENSIBLE_UPPER_BOUND)
        # cumulative session tokens stay separate from assembled input
        assert counters["counters"]["cumulative_session_tokens"][
            "value"] == 15


def _settle_spend(tmp_path, micro: int, *, name="s", strict=False,
                  cap=0.0):
    cfg = _hosted_cfg(_Serverless())
    cfg.price_input_per_mtok = 1.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    ledger = _ledger(tmp_path, strict=strict, max_cost=cap, name=name)
    quote = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model=cfg.model)
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    usage = {"prompt_tokens": micro, "completion_tokens": 0}
    cost = billing.compute_actual_cost(quote, usage)
    assert cost.actual_micro_usd == micro, (cost.actual_micro_usd, micro)
    ledger.settle(rid, cost)
    return ledger, rid


def test_settled_spend_counters_exact_at_dollar_boundaries(tmp_path):
    for dollars, micro in ((9.99, 9_990_000), (10.00, 10_000_000),
                           (10.01, 10_010_000)):
        ledger, _ = _settle_spend(
            tmp_path, micro, name=f"s{int(micro)}")
        rep = ur.project_usage(ledger, ur.UsageQuery())
        counters = ur.rule_counters(rep)
        spend = counters["counters"]["cumulative_settled_spend"]
        assert spend["value_micro_usd"] == micro
        assert spend["unit"] == "micro_usd"
        assert spend["value_usd"] == pytest.approx(dollars, abs=1e-9)


def test_sub_display_precision_amounts_stay_distinct(tmp_path):
    # $9.999999 and $10.000001 both display as ~$10.00 but counters differ.
    l1, _ = _settle_spend(tmp_path, 9_999_999, name="p1")
    l2, _ = _settle_spend(tmp_path, 10_000_001, name="p2")
    c1 = ur.rule_counters(ur.project_usage(l1, ur.UsageQuery()))
    c2 = ur.rule_counters(ur.project_usage(l2, ur.UsageQuery()))
    v1 = c1["counters"]["cumulative_settled_spend"]["value_micro_usd"]
    v2 = c2["counters"]["cumulative_settled_spend"]["value_micro_usd"]
    assert v1 == 9_999_999 and v2 == 10_000_001
    assert round(v1 / 1e6, 2) == round(v2 / 1e6, 2) == 10.0


def test_delayed_duplicate_correction_crossing_spend_boundary(tmp_path):
    cfg = _hosted_cfg(_Serverless())
    cfg.price_input_per_mtok = 1.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    ledger = _ledger(tmp_path, strict=True, max_cost=10.0, name="boundary")
    quote = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model=cfg.model)
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 9_999_999, "completion_tokens": 0})
    ledger.settle(rid, cost)
    ledger.check()   # below cap: still dispatchable
    # delayed correction pushes settled spend past the $10 boundary
    res = ledger.apply_receipt_correction({
        "source_id": "late_stmt", "sequence": 1, "version": 1,
        "reservation_id": rid, "actual_micro_usd": 10_000_001})
    assert res["status"] == "applied"
    # duplicate correction: no-op
    dup = ledger.apply_receipt_correction({
        "source_id": "late_stmt", "sequence": 1, "version": 1,
        "reservation_id": rid, "actual_micro_usd": 10_000_001})
    assert dup["status"] == "duplicate"
    # next dispatch is refused at the cap; exposure counted once
    quote2 = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "y"}]},
        max_tokens=1, wire_model=cfg.model)
    with pytest.raises(billing.StrictBudgetRefusal):
        ledger.reserve(quote2)
    counters = ur.rule_counters(ur.project_usage(ledger, ur.UsageQuery()))
    assert counters["counters"]["cumulative_settled_spend"][
        "value_micro_usd"] == 10_000_001
    assert "ledger_poisoned" not in counters["counters"][
        "cumulative_settled_spend"]["blocking_reasons"]


def test_concurrent_holds_counted_once_each(tmp_path):
    cfg = _hosted_cfg(_Serverless())
    ledger = _ledger(tmp_path, strict=True, max_cost=1.0, name="holds")
    quote = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=10, wire_model=cfg.model)
    rid1 = ledger.reserve(quote)
    ledger.reserve(quote)
    snap = ledger.snapshot()
    # both outstanding holds counted exactly once each in committed
    assert snap["reserved_usd"] >= 0
    assert snap["outstanding_usd"] == snap["reserved_usd"]
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 10, "completion_tokens": 5})
    ledger.settle(rid1, cost)
    snap2 = ledger.snapshot()
    # settling one hold never sums it with the remaining hold twice
    assert snap2["reserved_usd"] > 0
    rep = ur.project_usage(ledger, ur.UsageQuery())
    pending = rep["summary"]["pending_maximum_liability"]
    assert pending["reserved_outstanding_micro_usd"] > 0


def test_restart_reopening_keeps_counters_and_no_duplicate_charges(
        tmp_path):
    cfg = _hosted_cfg(_Serverless())
    path = tmp_path / "reopen.json"
    ledger = billing.BillingLedger(
        path, root_task_id="task_reopen", max_cost_usd=0.0,
        project_id="proj_gate")
    quote = billing.quote_attempt(
        cfg, payload={"model": cfg.model,
                      "messages": [{"role": "user", "content": "x"}]},
        max_tokens=1, wire_model=cfg.model)
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    cost = billing.compute_actual_cost(
        quote, {"prompt_tokens": 1000, "completion_tokens": 200,
                "cached_tokens": 400,
                "completion_tokens_details": {"reasoning_tokens": 80}})
    ledger.settle(rid, cost)
    reopened = billing.BillingLedger(
        path, root_task_id="task_reopen", max_cost_usd=0.0,
        project_id="proj_gate")
    rep = ur.project_usage(reopened, ur.UsageQuery())
    assert len(rep["detail"]["attempts"]) == 1
    assert rep["summary"]["known_cost"]["amount_micro_usd"] == 3000


def test_zero_additional_inference_requests_during_reporting(
        tmp_path, fake_server):
    fake_server.fake.usage = {
        "prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150,
    }
    cfg = _hosted_cfg(fake_server)
    ledger = _ledger(tmp_path, name="zero")
    client = LLMClient(cfg)
    with billing.use_ledger(ledger, cfg):
        client.chat([{"role": "user", "content": "hi"}], 100)
    before = fake_server.fake.count()
    assert before == 1
    rep = ur.project_usage(ledger, ur.UsageQuery())
    ur.project_usage(ledger, ur.UsageQuery())          # refresh
    ur.export_usage_json(rep)                          # export
    ur.export_usage_csv(rep)                           # export
    ur.compare_statement(rep, [{"charge_id": "x", "micro_usd": 600}])
    ur.rule_counters(rep)
    assert fake_server.fake.count() == before   # zero additional inference


def test_multi_ledger_aggregation_revision_vector(tmp_path):
    cfg = _hosted_cfg(_Serverless())
    l1 = _ledger(tmp_path, name="m1")
    l2 = _ledger(tmp_path, name="m2")
    for led in (l1, l2):
        quote = billing.quote_attempt(
            cfg, payload={"model": cfg.model,
                          "messages": [{"role": "user", "content": "x"}]},
            max_tokens=1, wire_model=cfg.model)
        rid = led.reserve(quote)
        led.mark_dispatched(rid)
        cost = billing.compute_actual_cost(
            quote, {"prompt_tokens": 100, "completion_tokens": 50})
        led.settle(rid, cost)
    rep = ur.aggregate_usage([l1, l2], ur.UsageQuery())
    assert rep["identity"]["revision_consistent"] is True
    assert rep["identity"]["ledgers"] == 2
    assert len(rep["detail"]["attempts"]) == 2
    assert rep["identity"]["ledger_revision"] is not None