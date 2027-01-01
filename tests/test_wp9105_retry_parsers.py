"""WP-9105 Task 5B: provider rate-limit parsers, HTTP classification,
streaming fault resilience across native transports, and _ThreadLocalSession.

Uses deterministic offline synthetic HTTP/SSE fixtures and a local loopback
fault server (``LocalHTTPServer``) — NEVER a live Anthropic/OpenAI/Gemini call.
"""
from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito.llm import LLMClient, LLMError, RetryPolicy
from pedacito.llm.client import _ThreadLocalSession
from pedacito.llm.errors import RateLimitPausedError, _Transient
from pedacito.llm.streaming import (
    _retry_after,
    parse_provider_reset,
    parse_retry_after,
    raw_retry_after,
)
from pedacito.local_server import LocalHTTPServer


def _cfg(**kw):
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "test-model"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class _FakeResp:
    def __init__(self, status=429, body=None, text="", headers=None):
        self.status_code = status
        self._body = body
        self.text = text or (json.dumps(body) if body is not None else "")
        self.headers = headers or {}
        self.encoding = "utf-8"

    def json(self):
        return self._body

    def close(self):
        pass


# =============================================================================
# 1. Raw server cooldown parsing & 120s cap separation
# =============================================================================


def test_raw_cooldown_not_clamped_at_120s():
    for seconds in ("300", "3600"):
        resp = _FakeResp(429, headers={"Retry-After": seconds})
        expected = float(seconds)
        assert raw_retry_after(resp) == expected
        assert parse_provider_reset(resp) == expected
        assert _retry_after(resp) == expected

    policy = RetryPolicy(max_attempts=5, base_s=2.0, cap_s=120.0)
    assert policy.retry_delay(1, "300") == 300.0
    assert policy.retry_delay(1, "3600") == 3600.0
    assert policy.retry_delay(1, "1m30s") == 90.0
    # Exponential backoff without a server reset header stays capped at cap_s.
    assert policy.retry_delay(10, None) == 120.0


def test_retry_after_case_insensitive_and_http_date():
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    resp_lower = _FakeResp(429, headers={"retry-after": "305"})
    assert raw_retry_after(resp_lower, now=now) == 305.0

    future = (now + timedelta(seconds=600)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    resp_date = _FakeResp(429, headers={"RETRY-AFTER": future})
    assert raw_retry_after(resp_date, now=now) == pytest.approx(600.0)

    past = (now - timedelta(seconds=60)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert raw_retry_after(_FakeResp(429, headers={"Retry-After": past}), now=now) == 0.0


@pytest.mark.parametrize(
    "headers,expected",
    [
        ({"x-ratelimit-reset-requests": "6s"}, 6.0),
        ({"x-ratelimit-reset-tokens": "1m30s"}, 90.0),
        ({"x-ratelimit-reset-requests": "250ms"}, 0.25),
        ({"x-ratelimit-reset-tokens": "1h2m3.5s"}, 3723.5),
        ({"x-ratelimit-reset-requests": "500us"}, 0.0005),
        # Exhausted bucket wins over non-exhausted bucket
        (
            {
                "x-ratelimit-reset-requests": "60s",
                "x-ratelimit-remaining-requests": "40",
                "x-ratelimit-reset-tokens": "5s",
                "x-ratelimit-remaining-tokens": "0",
            },
            5.0,
        ),
        # No remaining headers -> take max reset so we never retry too early
        (
            {
                "x-ratelimit-reset-requests": "6s",
                "x-ratelimit-reset-tokens": "1m30s",
            },
            90.0,
        ),
    ],
)
def test_openai_deepseek_openrouter_groq_duration_headers(headers, expected):
    resp = _FakeResp(429, headers=headers)
    assert raw_retry_after(resp) == pytest.approx(expected)


def test_openai_style_unix_epoch_headers():
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    epoch_s = str(int(now.timestamp()) + 3600)
    resp = _FakeResp(429, headers={"x-ratelimit-reset-tokens": epoch_s})
    assert raw_retry_after(resp, now=now) == pytest.approx(3600.0)

    # Millisecond epoch format (OpenRouter/proxies)
    epoch_ms = str((int(now.timestamp()) + 45) * 1000)
    resp_ms = _FakeResp(429, headers={"x-ratelimit-reset": epoch_ms})
    assert raw_retry_after(resp_ms, now=now) == pytest.approx(45.0)

    # Past epoch clamps to 0.0
    past_epoch = str(int(now.timestamp()) - 30)
    assert raw_retry_after(_FakeResp(429, headers={"x-ratelimit-reset-requests": past_epoch}), now=now) == 0.0


def test_anthropic_iso8601_utc_reset_headers_offline():
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    resp_tok = _FakeResp(
        429,
        headers={"anthropic-ratelimit-tokens-reset": "2026-06-01T13:00:00Z"},
    )
    assert raw_retry_after(resp_tok, now=now) == pytest.approx(3600.0)

    resp_req = _FakeResp(
        429,
        headers={
            "anthropic-ratelimit-requests-reset": "2026-06-01T12:05:00+00:00",
            "anthropic-ratelimit-requests-remaining": "0",
            "anthropic-ratelimit-tokens-reset": "2026-06-01T12:15:00Z",
            "anthropic-ratelimit-tokens-remaining": "9000",
        },
    )
    assert raw_retry_after(resp_req, now=now) == pytest.approx(300.0)


def test_gemini_json_retry_delay_parsing():
    gem_body = {
        "error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            "message": "Quota exceeded. " + ("x" * 1200),
            "details": [
                {"@type": "type.googleapis.com/google.rpc.Help", "links": []},
                {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"},
            ],
        }
    }
    resp = _FakeResp(429, body=gem_body)
    assert raw_retry_after(resp) == 37.0
    assert raw_retry_after(_FakeResp(429), body=json.dumps(gem_body)) == 37.0

    # HTTP Retry-After takes precedence when both are present
    resp_both = _FakeResp(429, body=gem_body, headers={"Retry-After": "12"})
    assert raw_retry_after(resp_both) == 12.0


@pytest.mark.parametrize(
    "headers,body",
    [
        ({"Retry-After": "-5"}, None),
        ({"Retry-After": "nan"}, None),
        ({"Retry-After": "inf"}, None),
        ({"Retry-After": "soon-ish"}, None),
        ({"x-ratelimit-reset-requests": "-10s"}, None),
        ({"x-ratelimit-reset-tokens": "1m-30s"}, None),
        ({"x-ratelimit-reset-tokens": "garbage"}, None),
        ({"anthropic-ratelimit-tokens-reset": "2026-99-99T00:00:00Z"}, None),
        ({"anthropic-ratelimit-requests-reset": "not-an-iso-date"}, None),
        ({}, "{broken json"),
        ({}, '{"error": {"details": [{"retryDelay": "-3s"}]}}'),
    ],
)
def test_malformed_and_negative_resets_are_none_without_crashing(headers, body):
    resp = _FakeResp(429, text=body or "", headers=headers)
    assert raw_retry_after(resp, body=body) is None
    assert parse_retry_after(headers.get("Retry-After")) is None


def test_long_cooldown_triggers_auto_resume_pause_instead_of_120s_clamp(monkeypatch):
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(
            429,
            text='{"error": {"message": "slow down", "code": "rate_limit_exceeded"}}',
            headers={"Retry-After": "300"},
        ),
    )
    cfg = _cfg(
        base_url="https://api.openai.com/v1",
        provider="openai",
        api_key="sk-test",
        auto_resume_rate_limits=True,
    )
    with pytest.raises(RateLimitPausedError) as exc:
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 10)
    assert exc.value.retry_after_s >= 300.0


# =============================================================================
# 2. Hard-quota vs temporary throttling, auth errors, and hosted HTTP status map
# =============================================================================


def test_hard_quota_429_fails_fast_vs_temporary_429(monkeypatch):
    calls = []

    def post_hard_quota(*a, **k):
        calls.append(1)
        return _FakeResp(
            429,
            body={
                "error": {
                    "message": "You exceeded your current quota, please check your plan and billing details.",
                    "type": "insufficient_quota",
                    "code": "insufficient_quota",
                }
            },
        )

    monkeypatch.setattr("pedacito.llm.requests.post", post_hard_quota)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai", api_key="sk-test")
    with pytest.raises(LLMError) as exc:
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 10)
    assert not isinstance(exc.value, _Transient)
    assert len(calls) == 1  # fail-fast: never retried
    assert exc.value.hard_quota is True
    assert exc.value.retryable is False
    assert exc.value.status_code == 429


def test_anthropic_hard_quota_and_gemini_temporary_quota(monkeypatch):
    # Anthropic credit balance exhausted -> fail-fast hard_quota=True
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(
            429,
            body={
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Your credit balance is too low to access the Anthropic API.",
                },
            },
        ),
    )
    anth = LLMClient(
        _cfg(base_url="https://api.anthropic.com/v1", provider="anthropic", api_key="sk-ant")
    )
    with pytest.raises(LLMError) as exc_anth:
        anth.chat([{"role": "user", "content": "hi"}], 10)
    assert not isinstance(exc_anth.value, _Transient)
    assert exc_anth.value.hard_quota is True
    assert exc_anth.value.retryable is False

    # Gemini temporary 429 with retryDelay -> _Transient (hard_quota=False, retryable=True)
    gem = LLMClient(
        _cfg(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            provider="gemini",
            api_key="AIza",
        )
    )
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(
            429,
            body={
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "You exceeded your current quota, please check your plan and billing details.",
                    "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}],
                }
            },
        ),
    )
    with pytest.raises(_Transient) as exc_gem:
        gem._native_http_post("https://generativelanguage.googleapis.com/v1beta/models/m:generateContent", {}, {})
    assert exc_gem.value.hard_quota is False
    assert exc_gem.value.retryable is True
    assert exc_gem.value.retry_after_s == 37.0
    assert exc_gem.value.retry_after == 37.0


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 529])
def test_hosted_retryable_statuses_consistent_across_all_post_paths(monkeypatch, status):
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(status, text=f"transient {status}", headers={"Retry-After": "7"}),
    )

    # 1. _post (OpenAI-compat hosted)
    c_oai = LLMClient(_cfg(base_url="https://api.openai.com/v1", provider="openai", api_key="k"))
    with pytest.raises(_Transient) as e1:
        c_oai._post({"model": "m", "messages": []})
    assert e1.value.retryable is True and e1.value.hard_quota is False
    assert e1.value.retry_after_s == 7.0 and e1.value.status_code == status

    # 2. _anthropic_post
    c_ant = LLMClient(_cfg(base_url="https://api.anthropic.com/v1", provider="anthropic", api_key="k"))
    with pytest.raises(_Transient) as e2:
        c_ant._anthropic_post({}, {})
    assert e2.value.retryable is True and e2.value.hard_quota is False
    assert e2.value.retry_after_s == 7.0 and e2.value.status_code == status

    # 3. _native_http_post (Gemini / OpenAI Responses)
    c_gem = LLMClient(_cfg(base_url="https://generativelanguage.googleapis.com/v1beta", provider="gemini", api_key="k"))
    with pytest.raises(_Transient) as e3:
        c_gem._native_http_post("https://example.invalid/v1beta", {}, {})
    assert e3.value.retryable is True and e3.value.hard_quota is False
    assert e3.value.retry_after_s == 7.0 and e3.value.status_code == status


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_non_retryable_statuses_fail_fast_across_all_post_paths(monkeypatch, status):
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(status, text=f"client error {status}"),
    )

    c_oai = LLMClient(_cfg(base_url="https://api.openai.com/v1", provider="openai", api_key="k"))
    with pytest.raises(LLMError) as e1:
        c_oai._post({"model": "m", "messages": []})
    assert not isinstance(e1.value, _Transient)
    assert e1.value.retryable is False and e1.value.status_code == status

    c_ant = LLMClient(_cfg(base_url="https://api.anthropic.com/v1", provider="anthropic", api_key="k"))
    with pytest.raises(LLMError) as e2:
        c_ant._anthropic_post({}, {})
    assert not isinstance(e2.value, _Transient)
    assert e2.value.retryable is False and e2.value.status_code == status

    c_gem = LLMClient(_cfg(base_url="https://generativelanguage.googleapis.com/v1beta", provider="gemini", api_key="k"))
    with pytest.raises(LLMError) as e3:
        c_gem._native_http_post("https://example.invalid/v1beta", {}, {}, auth_hint="bad key")
    assert not isinstance(e3.value, _Transient)
    assert e3.value.retryable is False and e3.value.status_code == status


def test_local_server_oom_500_and_loading_preserved(monkeypatch):
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(500, text="cudaMalloc failed: out of memory"),
    )
    with pytest.raises(LLMError) as exc:
        LLMClient(_cfg())._post({"model": "m", "messages": []})
    assert not isinstance(exc.value, _Transient)
    assert exc.value.retryable is False
    assert "k_cache_quant" in str(exc.value)

    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(400, text="model is loading, please wait"),
    )
    with pytest.raises(_Transient) as exc_load:
        LLMClient(_cfg())._post({"model": "m", "messages": []})
    assert exc_load.value.rate_limited is False
    assert exc_load.value.retryable is True


# =============================================================================
# 3. Deterministic local HTTP/SSE fault server + mid-stream disconnects
# =============================================================================


class _FaultHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        idx = self.server.calls
        self.server.calls += 1
        self.server.paths.append(self.path)
        plan = self.server.plan
        action = plan[idx] if idx < len(plan) else plan[-1]
        kind = action["kind"]

        if kind == "http":
            body = action.get("body", "")
            raw = (json.dumps(body) if isinstance(body, (dict, list)) else str(body)).encode("utf-8")
            self.send_response(int(action["status"]))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for hk, hv in (action.get("headers") or {}).items():
                self.send_header(hk, hv)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()
            return

        if kind == "sse_drop":
            # Write chunked SSE response then abruptly close socket mid-chunk!
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk_str in action.get("chunks") or ():
                payload = chunk_str.encode("utf-8")
                self.wfile.write(f"{len(payload):x}\r\n".encode("ascii"))
                self.wfile.write(payload)
                self.wfile.write(b"\r\n")
            # Write incomplete chunk header/body without terminating "0\r\n\r\n"
            # so urllib3/requests raises ChunkedEncodingError / IncompleteRead.
            self.wfile.write(b"10\r\ndata: {\"cut")
            self.wfile.flush()
            self.close_connection = True
            return

        if kind == "sse_ok":
            body = "".join(action.get("chunks") or ()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()


@pytest.fixture
def fault_server():
    srv = LocalHTTPServer(("127.0.0.1", 0), _FaultHandler)
    srv.calls = 0
    srv.paths = []
    srv.plan = [{"kind": "http", "status": 200, "body": {}}]
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="wp9105-fault")
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)


def test_fault_server_retries_hosted_502_429_and_succeeds(fault_server, monkeypatch):
    monkeypatch.setattr(LLMClient, "_sleep_cancelable",
                        lambda self, seconds, cancel_event=None: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {"kind": "http", "status": 502, "body": {"error": "bad gateway"}},
        {
            "kind": "http",
            "status": 429,
            "headers": {"x-ratelimit-reset-requests": "250ms"},
            "body": {"error": {"message": "slow", "code": "rate_limit_exceeded"}},
        },
        {
            "kind": "http",
            "status": 200,
            "body": {
                "choices": [{"message": {"content": "ok after faults"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
        },
    ]
    cfg = _cfg(
        base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
        provider="openai",
        api_key="sk-test",
    )
    out = LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 20)
    assert out == "ok after faults"
    assert fault_server.calls == 3


def test_fault_server_gemini_429_retry_delay_end_to_end(fault_server, monkeypatch):
    sleeps = []
    monkeypatch.setattr(LLMClient, "_sleep_cancelable",
                        lambda self, seconds, cancel_event=None: sleeps.append(seconds))
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {
            "kind": "http",
            "status": 429,
            "body": {
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "quota",
                    "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "5s"}],
                }
            },
        },
        {
            "kind": "http",
            "status": 200,
            "body": {
                "candidates": [{"content": {"parts": [{"text": "gemini ok"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
            },
        },
    ]
    cfg = _cfg(
        base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1beta",
        provider="gemini",
        model="gemini-2.5-pro",
        api_key="AIza",
    )
    out = LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 20)
    assert out == "gemini ok"
    assert sleeps and sum(sleeps) == pytest.approx(5.0, abs=0.5)


@pytest.mark.parametrize(
    "provider,base_suffix,model,extra_cfg,partial_chunks",
    [
        (
            "anthropic",
            "/v1",
            "claude-fake",
            {},
            [
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Partial Ant"}}\n\n',
            ],
        ),
        (
            "gemini",
            "/v1beta",
            "gemini-2.5-pro",
            {},
            [
                'data: {"candidates":[{"content":{"parts":[{"text":"Partial Gem"}]}}]}\n\n',
            ],
        ),
        (
            "openai-responses",
            "/v1",
            "o3",
            {"openai_responses": True},
            [
                'data: {"type":"response.output_text.delta","delta":"Partial Resp"}\n\n',
            ],
        ),
        (
            "openai",
            "/v1",
            "gpt-4o",
            {},
            [
                'data: {"choices":[{"delta":{"content":"Partial OAI"},"finish_reason":null}]}\n\n',
            ],
        ),
    ],
)
def test_mid_stream_drop_before_and_after_output_across_all_transports(
    fault_server, monkeypatch, provider, base_suffix, model, extra_cfg, partial_chunks
):
    monkeypatch.setattr(
        LLMClient, "_sleep_cancelable",
        lambda self, seconds, cancel_event=None: None,
    )
    base_url = f"http://127.0.0.1:{fault_server.server_address[1]}{base_suffix}"

    # A. Zero tokens committed before drop -> raises LLMError with tokens_committed=False,
    #    retryable=True, and records circuit-breaker failure.
    fault_server.calls = 0
    fault_server.plan = [{"kind": "sse_drop", "chunks": []}]
    c_zero = LLMClient(
        _cfg(
            base_url=base_url,
            provider=provider,
            model=model,
            api_key="sk-test",
            circuit_breaker=True,
            circuit_failures=2,
            **extra_cfg,
        )
    )
    c_zero.echo_stream = False
    with pytest.raises(LLMError) as exc_zero:
        c_zero.chat([{"role": "user", "content": "hi"}], 50, stream=True)
    assert c_zero.stream_tokens_committed is False
    assert c_zero.partial_text == ""
    assert c_zero._failures == 1
    assert getattr(exc_zero.value, "tokens_committed", None) is False
    assert getattr(exc_zero.value, "retryable", None) is True

    # B. Partial visible tokens committed before drop -> preserves partial_text,
    #    marks stream_truncated=True & stream_tokens_committed=True, updates breaker.
    fault_server.calls = 0
    fault_server.plan = [{"kind": "sse_drop", "chunks": partial_chunks}]
    c_partial = LLMClient(
        _cfg(
            base_url=base_url,
            provider=provider,
            model=model,
            api_key="sk-test",
            circuit_breaker=True,
            circuit_failures=2,
            **extra_cfg,
        )
    )
    c_partial.echo_stream = False
    got = c_partial.chat([{"role": "user", "content": "hi"}], 50, stream=True)
    assert got.startswith("Partial")
    assert c_partial.partial_text == got
    assert c_partial.stream_truncated is True
    assert c_partial.stream_tokens_committed is True
    assert c_partial._failures == 1


@pytest.mark.parametrize(
    "provider,base_suffix,model,extra_cfg,tool_chunks",
    [
        (
            "anthropic",
            "/v1",
            "claude-fake",
            {},
            [
                'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tu_1","name":"step","input":{}}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"a\\":"}}\n\n',
            ],
        ),
        (
            "gemini",
            "/v1beta",
            "gemini-2.5-pro",
            {},
            [
                'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"step","args":{"a":1}}}]}}]}\n\n',
            ],
        ),
        (
            "openai-responses",
            "/v1",
            "o3",
            {"openai_responses": True},
            [
                'data: {"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","call_id":"fc_1","name":"step"}}\n\n',
                'data: {"type":"response.function_call_arguments.delta","output_index":0,"delta":"{\\"a\\":"}\n\n',
            ],
        ),
    ],
)
def test_mid_stream_drop_after_tool_delta_marks_committed_non_retryable(
    fault_server, provider, base_suffix, model, extra_cfg, tool_chunks
):
    fault_server.plan = [{"kind": "sse_drop", "chunks": tool_chunks}]
    client = LLMClient(
        _cfg(
            base_url=f"http://127.0.0.1:{fault_server.server_address[1]}{base_suffix}",
            provider=provider,
            model=model,
            api_key="sk-test",
            **extra_cfg,
        )
    )
    client.echo_stream = False
    with pytest.raises(LLMError) as exc:
        client.chat([{"role": "user", "content": "hi"}], 50, stream=True)
    assert client.stream_tokens_committed is True
    assert getattr(exc.value, "tokens_committed", None) is True
    assert getattr(exc.value, "retryable", None) is False


# =============================================================================
# 4. _reset_session() preserves _ThreadLocalSession
# =============================================================================


def test_reset_session_preserves_thread_local_session(monkeypatch):
    client = LLMClient(_cfg())
    first = client._session
    assert isinstance(first, _ThreadLocalSession)

    created = []
    closed = []

    class FakeSession:
        def __init__(self):
            self.tid = threading.get_ident()
            created.append(self)

        def post(self, url, **kw):
            return _FakeResp(
                200,
                body={
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {},
                },
            )

        def close(self):
            closed.append(self)

    monkeypatch.setattr(requests, "Session", FakeSession)

    # Trigger _reset_session() directly
    client._reset_session()
    assert isinstance(client._session, _ThreadLocalSession)
    assert client._session is not first
    assert client._session_used is False

    # Concurrent threads each get their own underlying Session instance
    sessions_seen = []

    def worker():
        sessions_seen.append(client._session._get())

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sessions_seen) == 3
    assert len({id(s) for s in sessions_seen}) == 3

    # Trigger via keep-alive ConnectionError retry in _post()
    class FlakySession:
        def post(self, url, **kw):
            raise requests.exceptions.ConnectionError("stale keepalive")

        def close(self):
            closed.append(self)

    client._session = _ThreadLocalSession()
    client._session._local.session = FlakySession()
    client._session._sessions.append(client._session._local.session)
    client._session_used = True
    # Ensure _http_post uses self._session even if requests.post is unpatched
    out = client.chat([{"role": "user", "content": "hi"}], 10)
    assert out == "ok"
    assert isinstance(client._session, _ThreadLocalSession)
    assert any(isinstance(s, FlakySession) for s in closed)
