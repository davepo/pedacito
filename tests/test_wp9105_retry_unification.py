"""WP-9105 Task 5A: one call-level retry owner for ``chat()`` / ``chat_turn()``.

Verifies that rate-limit & transient-HTTP retries live in a single
``LLMClient._execute_with_retry()`` (shared by both ``chat()`` and
``chat_turn()``), with the pause-vs-inline decision made on the raw unclamped
server delay, the shared per-(provider, credential_id) cooldown registry, and
cancellable in-place waits. Everything is offline: a local loopback fault
server and a fake clock -- NEVER a live Anthropic/OpenAI/Gemini call.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito.llm import LLMClient, LLMError
from pedacito.llm import cooldowns as _cooldowns
from pedacito.llm.errors import RateLimitPausedError, RunCancelledError, _Transient
from pedacito.llm.streaming import RetryPolicy
from pedacito.local_server import LocalHTTPServer
from pedacito.session_ctx import RunBudget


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


class FakeClock:
    """A lock-protected fake wall/monotonic clock that only advances on sleep."""

    def __init__(self, start=0.0, *, owner_tid=None, real_sleep=None):
        self._t = float(start)
        self._lock = threading.Lock()
        self._owner_tid = (
            threading.get_ident() if owner_tid is None else owner_tid
        )
        self._real_sleep = real_sleep or time.sleep

    def time(self):
        with self._lock:
            return self._t

    def monotonic(self):
        return self.time()

    def sleep(self, seconds):
        # Background daemon threads from earlier tests in the same xdist
        # worker can still call time.sleep(); never let them spin or advance
        # this test's virtual clock.
        if threading.get_ident() != self._owner_tid:
            self._real_sleep(seconds)
            return
        with self._lock:
            self._t += max(0.0, float(seconds))


@pytest.fixture
def fake_clock(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(time, "time", clock.time)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    return clock


@pytest.fixture(autouse=True)
def _clear_cooldowns():
    _cooldowns._entries.clear()
    yield
    _cooldowns._entries.clear()


# =============================================================================
# Deterministic local HTTP/SSE fault server (records calls, times, auth)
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
        self.server.times.append(time.time())
        self.server.auths.append(self.headers.get("Authorization", ""))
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
    srv.times = []
    srv.auths = []
    srv.plan = [{"kind": "http", "status": 200, "body": {}}]
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="wp9105-5a-fault")
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)


def _ok_body(text="ok", tool_calls=None):
    msg = {"content": text, "finish_reason": "stop"}
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    return {
        "choices": [{"message": msg}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }


# =============================================================================
# 1. Single retry owner: chat() and chat_turn() both retry once, no nesting
# =============================================================================


def test_chat_single_retry_owner_exact_request_count(fault_server, monkeypatch, fake_clock):
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {"kind": "http", "status": 429,
         "headers": {"Retry-After": "2"},
         "body": {"error": {"message": "slow", "code": "rate_limit_exceeded"}}},
        {"kind": "http", "status": 200, "body": _ok_body("ok after 429")},
    ]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="openai", api_key="sk-test")
    out = LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 20)
    assert out == "ok after 429"
    assert fault_server.calls == 2           # exactly one retry, zero nesting
    assert fault_server.times[1] - fault_server.times[0] == pytest.approx(2.0, abs=0.01)


def test_chat_turn_single_retry_owner_exact_request_count(fault_server, monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {"kind": "http", "status": 429,
         "headers": {"Retry-After": "1"},
         "body": {"error": {"message": "slow", "code": "rate_limit_exceeded"}}},
        {"kind": "http", "status": 200,
         "body": _ok_body("", tool_calls=[
             {"id": "call_1", "type": "function",
              "function": {"name": "step", "arguments": "{}"}}])},
    ]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="openai", api_key="sk-test", tool_mode="native")
    data = LLMClient(cfg).chat_turn(
        [{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "step", "parameters": {}}}],
        max_tokens=20)
    assert data["tool_calls"], "tool call should parse after the retry"
    assert fault_server.calls == 2           # one retry owner, no nested loop


# =============================================================================
# 2. Pause vs inline: 300s reset (auto_resume=False raises; True waits in place)
# =============================================================================


def test_300s_reset_auto_resume_false_raises_true_reset(monkeypatch):
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(
            429,
            text='{"error": {"message": "slow", "code": "rate_limit_exceeded"}}',
            headers={"Retry-After": "300"}),
    )
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test", auto_resume_rate_limits=False)
    with pytest.raises(RateLimitPausedError) as exc:
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 10)
    assert exc.value.retry_after_s == pytest.approx(300.0)
    assert exc.value.reset_at > 0
    assert exc.value.provider == "openai"


def test_300s_reset_auto_resume_true_waits_in_place(fake_clock, monkeypatch):
    calls = []

    def post(url, **kw):
        calls.append(1)
        if len(calls) == 1:
            return _FakeResp(
                429,
                text='{"error": {"message": "slow", "code": "rate_limit_exceeded"}}',
                headers={"Retry-After": "300"})
        return _FakeResp(200, body=_ok_body("ok after long wait"))

    monkeypatch.setattr("pedacito.llm.requests.post", post)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test", auto_resume_rate_limits=True)
    # Bind a wall-clock deadline far enough out to authorize the in-place wait.
    cfg._run_budget = RunBudget(deadline_monotonic=1000.0)
    client = LLMClient(cfg)
    events = []
    client._emit_event = lambda kind, **fields: events.append((kind, fields))

    out = client.chat([{"role": "user", "content": "hi"}], 10)

    assert out == "ok after long wait"
    assert len(calls) == 2                     # waited in place, then one retry
    assert fake_clock.time() == pytest.approx(300.0, abs=1.0)
    rate_events = [f for k, f in events if k == "rate_limit"]
    assert rate_events, "live rate_limit countdown events expected"
    assert any(f.get("phase") == "waiting" for f in rate_events)


def test_http_date_reset_auto_resume_false_raises(monkeypatch):
    future = (datetime.now(timezone.utc) + timedelta(seconds=300)).strftime(
        "%a, %d %b %Y %H:%M:%S GMT")
    monkeypatch.setattr(
        "pedacito.llm.requests.post",
        lambda *a, **k: _FakeResp(
            429,
            text='{"error": {"message": "slow", "code": "rate_limit_exceeded"}}',
            headers={"Retry-After": future}),
    )
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test", auto_resume_rate_limits=False)
    with pytest.raises(RateLimitPausedError) as exc:
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 10)
    # HTTP-date resolves to ~300s against the real clock.
    assert exc.value.retry_after_s == pytest.approx(300.0, abs=2.0)


# =============================================================================
# 3. Finite attempt cap, hard-quota & auth fail-fast
# =============================================================================


def test_persistent_503_respects_finite_attempt_cap(fault_server, monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [{"kind": "http", "status": 503,
                          "body": {"error": "overloaded"}}]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="openai", api_key="sk-test")
    with pytest.raises(LLMError) as exc:
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 20)
    # _MAX_RATE_LIMIT_RETRIES (5) rate-limited transients + the initial attempt.
    assert fault_server.calls == 6
    assert "rate-limiting" in str(exc.value)


def test_hard_quota_429_fails_fast_one_request(monkeypatch):
    calls = []

    def post(*a, **k):
        calls.append(1)
        return _FakeResp(
            429,
            body={"error": {"type": "insufficient_quota",
                            "code": "insufficient_quota",
                            "message": "You exceeded your current quota."}},
        )

    monkeypatch.setattr("pedacito.llm.requests.post", post)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test")
    with pytest.raises(LLMError) as exc:
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 10)
    assert not isinstance(exc.value, _Transient)
    assert getattr(exc.value, "hard_quota", False) is True
    assert len(calls) == 1


def test_401_fails_fast_one_request(monkeypatch):
    calls = []

    def post(*a, **k):
        calls.append(1)
        return _FakeResp(401, text="unauthorized")

    monkeypatch.setattr("pedacito.llm.requests.post", post)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test")
    with pytest.raises(LLMError):
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 10)
    assert len(calls) == 1


# =============================================================================
# 4. Disconnect before output retries cleanly; after output never retries
# =============================================================================


def test_transient_error_before_output_retries_cleanly(fault_server, monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {"kind": "http", "status": 503, "body": {"error": "bad gateway"}},
        {"kind": "http", "status": 200, "body": _ok_body("ok after transient")},
    ]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="openai", api_key="sk-test")
    out = LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 20)
    assert out == "ok after transient"
    assert fault_server.calls == 2


def test_disconnect_after_output_never_retries(fault_server):
    fault_server.plan = [
        {"kind": "sse_drop", "chunks": [
            'data: {"choices":[{"delta":{"content":"Partial"},"finish_reason":null}]}\n\n',
        ]},
        {"kind": "http", "status": 200, "body": _ok_body("SHOULD NOT BE SENT")},
    ]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="openai", api_key="sk-test")
    client = LLMClient(cfg)
    client.echo_stream = False
    got = client.chat([{"role": "user", "content": "hi"}], 50, stream=True)
    assert got.startswith("Partial")          # partial output preserved
    assert client.stream_tokens_committed is True
    assert fault_server.calls == 1            # never silently replayed


# =============================================================================
# 5. Shared credential-slot cooldown + unaffected credential (W019)
# =============================================================================


def test_cooldown_registry_shared_staggered_and_unaffected(fake_clock):
    _cooldowns._entries.clear()
    now = fake_clock.time()
    wake0 = _cooldowns.register("openai", "cred-A", now + 30.0)
    wake1 = _cooldowns.join("openai", "cred-A")      # sibling, staggered later
    assert wake1 is not None
    assert wake1 > wake0
    assert _cooldowns.join("openai", "cred-B") is None   # unaffected: no wait
    fake_clock.sleep(31.0)
    assert _cooldowns.join("openai", "cred-A") is None   # expired: free
    _cooldowns._entries.clear()


class _CredentialHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        key = (self.headers.get("Authorization", "") or "").replace("Bearer ", "")
        t = time.time()
        self.server.records.append((t, key))
        if key == "key-A" and not self.server.a429_served:
            self.server.a429_served = True
            self.server.a429_at = t
            self.server.first_429.set()
            self._send(429, {"error": {"message": "slow", "code": "rate_limit_exceeded"}},
                       {"Retry-After": "1"})
            return
        self._send(200, _ok_body("ok"))

    def _send(self, status, body, headers=None):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()


@pytest.fixture
def credential_server():
    srv = LocalHTTPServer(("127.0.0.1", 0), _CredentialHandler)
    srv.records = []
    srv.a429_served = False
    srv.a429_at = 0.0
    srv.first_429 = threading.Event()
    t = threading.Thread(target=srv.serve_forever, daemon=True,
                         name="wp9105-5a-cred")
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)


def test_two_workers_share_slot_third_unaffected(credential_server, monkeypatch):
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    _cooldowns._entries.clear()
    base = f"http://127.0.0.1:{credential_server.server_address[1]}/v1"

    def client_for(key):
        c = LLMClient(_cfg(base_url=base, provider="openai", api_key=key))
        return c

    errors = []

    def run(c):
        try:
            c.chat([{"role": "user", "content": "hi"}], 20)
        except Exception as e:  # pragma: no cover - nothing should raise
            errors.append(e)

    cA1 = client_for("key-A")
    t1 = threading.Thread(target=run, args=(cA1,))
    t1.start()
    assert credential_server.first_429.wait(timeout=10), "worker 1 must 429 first"
    # Wait until worker 1 has REGISTERED the shared cooldown, then start the rest.
    deadline = time.time() + 5.0
    while _cooldowns._entries.get(_cooldowns._key("openai", cA1._credential_identity()[1])) is None \
            and time.time() < deadline:
        time.sleep(0.001)

    cA2 = client_for("key-A")
    cB = client_for("key-B")
    t2 = threading.Thread(target=run, args=(cA2,))
    t3 = threading.Thread(target=run, args=(cB,))
    t2.start()
    t3.start()
    for t in (t1, t2, t3):
        t.join(20)

    assert not errors
    records = credential_server.records
    key_a = [r for r in records if r[1] == "key-A"]
    key_b = [r for r in records if r[1] == "key-B"]
    assert len(key_a) == 3      # one 429 + two successes (workers 1 and 2)
    assert len(key_b) == 1      # unaffected credential: exactly one request

    # Worker 3 (unaffected) proceeded immediately -- well before the 1s
    # cooldown -- while the two slot-sharers only (re)sent after it elapsed.
    a_429_at = credential_server.a429_at
    assert key_b[0][0] <= a_429_at + 0.5
    retry_times = [t for t, _k in key_a if t > a_429_at]
    assert retry_times and min(retry_times) >= a_429_at + 0.9


# =============================================================================
# 6. Cancellation during an in-place wait aborts with zero further requests
# =============================================================================


def test_cancellation_during_in_place_wait_aborts(fake_clock, monkeypatch):
    calls = []
    cancel_event = threading.Event()

    def post(url, **kw):
        calls.append(1)
        return _FakeResp(
            429,
            text='{"error": {"message": "slow", "code": "rate_limit_exceeded"}}',
            headers={"Retry-After": "300"})

    monkeypatch.setattr("pedacito.llm.requests.post", post)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    # Set the cancel token on the first sleep of the in-place wait.
    owner_tid = threading.get_ident()
    real_sleep = time.sleep

    def sleep_then_cancel(seconds):
        real_sleep(seconds)
        if threading.get_ident() == owner_tid:
            cancel_event.set()

    monkeypatch.setattr(time, "sleep", sleep_then_cancel)

    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test", auto_resume_rate_limits=True)
    cfg._run_budget = RunBudget(deadline_monotonic=1000.0)
    client = LLMClient(cfg)
    with pytest.raises(RunCancelledError):
        client.chat([{"role": "user", "content": "hi"}], 10,
                    cancel_event=cancel_event)
    assert len(calls) == 1                     # zero further requests after Stop
    assert cancel_event.is_set()


# =============================================================================
# 7. RetryPolicy backoff is bounded and raw server delays are unclamped
# =============================================================================


def test_retry_policy_bounded_backoff_unclamped_server_delay():
    class _ZeroRng:
        def uniform(self, a, b):
            return 0.0

    policy = RetryPolicy(max_attempts=5, base_s=2.0, cap_s=120.0)
    assert policy.retry_delay(1, "300") == 300.0      # raw, unclamped
    assert policy.retry_delay(1, "3600") == 3600.0    # raw, unclamped
    assert policy.retry_delay(1, None, rng=_ZeroRng()) == 2.0
    assert policy.retry_delay(10, None, rng=_ZeroRng()) == 120.0  # capped


# =============================================================================
# 8. Gate G regression: 0-token drop retry, SSE StreamError after partial
#    output, and the finite attempt cap on repeated long cooldowns
# =============================================================================


def _drop_error() -> LLMError:
    """A 0-token mid-stream drop: retryable, nothing committed, not hard quota."""
    err = LLMError("The connection dropped mid-reply (ChunkedEncodingError).")
    err.retryable = True
    err.tokens_committed = False
    err.hard_quota = False
    return err


def test_zero_token_drop_retries_then_recovers(monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test")
    client = LLMClient(cfg)
    calls = []

    def _once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise _drop_error()
        return "ok after drop"

    out = client._execute_with_retry(_once)
    assert out == "ok after drop"
    assert len(calls) == 2               # retried cleanly, recovered on attempt 2


def test_zero_token_drop_respects_finite_attempt_budget(monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test")
    client = LLMClient(cfg)
    calls = []

    def _drop(*a, **k):
        calls.append(1)
        raise _drop_error()

    with pytest.raises(LLMError):
        client._execute_with_retry(_drop)
    # 1 initial attempt + _MAX_RATE_LIMIT_RETRIES retries, never unbounded.
    assert len(calls) == 6


def test_zero_token_drop_after_output_fails_fast_zero_retries(monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test")
    client = LLMClient(cfg)
    calls = []

    def _partial(*a, **k):
        calls.append(1)
        err = LLMError("connection dropped after partial output")
        err.retryable = True
        err.tokens_committed = True
        err.hard_quota = False
        raise err

    with pytest.raises(LLMError):
        client._execute_with_retry(_partial)
    assert len(calls) == 1               # tokens_committed=True never retries


def test_anthropic_stream_error_after_partial_output_never_retries(
        fault_server, monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {"kind": "sse_ok", "chunks": [
            'event: content_block_delta\ndata: {"type":"content_block_delta",'
            '"index":0,"delta":{"type":"text_delta","text":"Partial answer"}}\n\n',
            'event: error\ndata: {"type":"error","error":'
            '{"type":"overloaded_error","message":"overloaded"}}\n\n',
        ]},
        {"kind": "http", "status": 200, "body": _ok_body("SHOULD NOT BE SENT")},
    ]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="anthropic", api_key="sk-test")
    client = LLMClient(cfg)
    client.echo_stream = False
    with pytest.raises(LLMError) as exc:
        client.chat([{"role": "user", "content": "hi"}], 50, stream=True)
    assert getattr(exc.value, "tokens_committed", None) is True
    assert getattr(exc.value, "retryable", None) is False
    assert client.stream_tokens_committed is True
    assert client.partial_text == "Partial answer"
    assert fault_server.calls == 1        # never retried / re-emitted


def test_responses_stream_error_after_partial_output_never_retries(
        fault_server, monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {"kind": "sse_ok", "chunks": [
            'data: {"type":"response.output_text.delta","delta":"Partial resp"}\n\n',
            'data: {"type":"error","error":'
            '{"code":"rate_limit_exceeded","message":"slow"}}\n\n',
        ]},
        {"kind": "http", "status": 200, "body": _ok_body("SHOULD NOT BE SENT")},
    ]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="openai-responses", api_key="sk-test",
               openai_responses=True)
    client = LLMClient(cfg)
    client.echo_stream = False
    with pytest.raises(LLMError) as exc:
        client.chat([{"role": "user", "content": "hi"}], 50, stream=True)
    assert getattr(exc.value, "tokens_committed", None) is True
    assert getattr(exc.value, "retryable", None) is False
    assert client.stream_tokens_committed is True
    assert fault_server.calls == 1        # never retried / re-emitted


def test_gemini_stream_error_after_partial_output_never_retries(
        fault_server, monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {"kind": "sse_ok", "chunks": [
            'data: {"candidates":[{"content":{"parts":[{"text":"Partial gemini"}]}}]}\n\n',
            'data: {"error":{"code":429,"status":"RESOURCE_EXHAUSTED","message":"quota"}}\n\n',
        ]},
        {"kind": "http", "status": 200, "body": _ok_body("SHOULD NOT BE SENT")},
    ]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="gemini", api_key="sk-test")
    client = LLMClient(cfg)
    client.echo_stream = False
    with pytest.raises(LLMError) as exc:
        client.chat([{"role": "user", "content": "hi"}], 50, stream=True)
    assert getattr(exc.value, "tokens_committed", None) is True
    assert getattr(exc.value, "retryable", None) is False
    assert client.stream_tokens_committed is True
    assert client.partial_text == "Partial gemini"
    assert fault_server.calls == 1        # never retried / re-emitted 6x


def test_responses_stream_error_after_partial_tool_call_never_retries(
        fault_server, monkeypatch):
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    fault_server.plan = [
        {"kind": "sse_ok", "chunks": [
            'data: {"type":"response.output_item.added","output_index":0,'
            '"item":{"id":"fc_1","type":"function_call","name":"step"}}\n\n',
            'data: {"type":"response.function_call_arguments.delta",'
            '"output_index":0,"delta":"{\\"action\\":\\"x\\"}"}\n\n',
            'data: {"type":"error","error":'
            '{"code":"rate_limit_exceeded","message":"slow"}}\n\n',
        ]},
        {"kind": "http", "status": 200, "body": _ok_body("SHOULD NOT BE SENT")},
    ]
    cfg = _cfg(base_url=f"http://127.0.0.1:{fault_server.server_address[1]}/v1",
               provider="openai-responses", api_key="sk-test",
               openai_responses=True)
    client = LLMClient(cfg)
    client.echo_stream = False
    with pytest.raises(LLMError) as exc:
        client.chat([{"role": "user", "content": "hi"}], 50, stream=True)
    assert getattr(exc.value, "tokens_committed", None) is True
    assert getattr(exc.value, "retryable", None) is False
    assert client.stream_tokens_committed is True
    assert fault_server.calls == 1        # never retried / re-emitted


def test_inline_short_rate_limit_wait_emits_rate_limit_resume(monkeypatch):
    calls = []

    def post(url, **kw):
        calls.append(1)
        if len(calls) == 1:
            return _FakeResp(
                429,
                text='{"error": {"message": "slow", "code": "rate_limit_exceeded"}}',
                headers={"Retry-After": "5"})
        return _FakeResp(200, body=_ok_body("ok after short wait"))

    monkeypatch.setattr("pedacito.llm.requests.post", post)
    monkeypatch.setattr("pedacito.llm.time.sleep", lambda s: None)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test", auto_resume_rate_limits=True)
    client = LLMClient(cfg)
    events = []
    client._emit_event = lambda kind, **fields: events.append(kind)
    out = client.chat([{"role": "user", "content": "hi"}], 10)
    assert out == "ok after short wait"
    assert "rate_limit" in events
    # The inline (<=120s) cooldown finished and the call resumed: the surface's
    # rate-limit indicator must clear too, not only on the long in-place path.
    assert "rate_limit_resume" in events


def test_repeated_long_429_respects_finite_attempt_cap(fake_clock, monkeypatch):
    calls = []

    def post(url, **kw):
        calls.append(1)
        return _FakeResp(
            429,
            text='{"error": {"message": "slow", "code": "rate_limit_exceeded"}}',
            headers={"Retry-After": "300"})

    monkeypatch.setattr("pedacito.llm.requests.post", post)
    monkeypatch.setattr("pedacito.llm.random.uniform", lambda a, b: 0.0)
    cfg = _cfg(base_url="https://api.openai.com/v1", provider="openai",
               api_key="sk-test", auto_resume_rate_limits=True)
    cfg._run_budget = RunBudget(deadline_monotonic=100000.0)
    with pytest.raises(RateLimitPausedError):
        LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 10)
    # Finite cap: 1 initial attempt + _MAX_RATE_LIMIT_RETRIES, never unbounded.
    assert len(calls) == 6
