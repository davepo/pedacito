"""Self-tests for the v0.9.2 reusable loopback test harnesses.

Every HTTP interaction here goes over real TCP loopback sockets using only the
stdlib ``http.client``; no mocks of sockets or requests are used.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.helpers.v092_harnesses import (  # noqa: E402
    DEFAULT_TEXT,
    TINY_PNG_BYTES,
    LoopbackMultiProviderServer,
    isolated_xdg_env,
)


# ---------------------------------------------------------------- HTTP helpers


def _raw_request(server, method, path, payload=None, headers=None,
                 timeout=5.0):
    conn = http.client.HTTPConnection(server.host, server.port, timeout=timeout)
    request_headers = dict(headers or {})
    body = None
    if payload is not None:
        if isinstance(payload, (bytes, bytearray)):
            body = bytes(payload)
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        else:
            body = json.dumps(payload).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
    try:
        conn.request(method, path, body=body, headers=request_headers)
        response = conn.getresponse()
        raw = response.read()
        status = response.status
        response_headers = {
            key.lower(): value for key, value in response.getheaders()
        }
    finally:
        conn.close()
    return status, response_headers, raw


def _json_body(raw):
    return json.loads(raw.decode("utf-8"))


def _sse_data_objects(raw):
    """Return the complete JSON data frames from an SSE body."""
    objects = []
    done = False
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if body == "[DONE]":
            done = True
            continue
        try:
            objects.append(json.loads(body))
        except ValueError:
            continue
    return objects, done


def _openai_call(server, payload, headers=None):
    return _raw_request(server, "POST", "/v1/chat/completions",
                        payload, headers=headers)


def _anthropic_call(server, payload, headers=None):
    return _raw_request(server, "POST", "/v1/messages", payload,
                        headers=headers)


def _gemini_call(server, model, payload, stream=False, headers=None):
    suffix = ":streamGenerateContent?alt=sse" if stream \
        else ":generateContent"
    path = f"/v1beta/models/{model}{suffix}"
    return _raw_request(server, "POST", path, payload, headers=headers)


# ------------------------------------------------------------------- basic API


def test_context_manager_ephemeral_port_and_models_metadata():
    models = [
        {"id": "Qwen-Image-2512-GGUF", "labels": ["image"],
         "recipe": "sd-cpp"},
        {"id": "FLUX-3-Image-Klein-pup-Uncensored-GGUF-Q8_0",
         "labels": ["chat", "custom", "vision", "tool-calling"],
         "recipe": "llamacpp"},
        "plain-model",
    ]
    server = LoopbackMultiProviderServer(models=models)
    with server:
        assert server.host == "127.0.0.1"
        assert server.port > 0
        assert server.base_url == f"http://127.0.0.1:{server.port}"
        assert server.openai_base_url == server.base_url + "/v1"
        assert server.anthropic_base_url == server.base_url + "/v1"
        assert server.gemini_base_url == server.base_url + "/v1beta"
        assert server.url("/v1/models") == server.base_url + "/v1/models"

        status, headers, raw = _raw_request(server, "GET", "/v1/models")
        assert status == 200
        assert headers["content-type"].startswith("application/json")
        body = _json_body(raw)
        assert body["object"] == "list"
        entries = {item["id"]: item for item in body["data"]}
        assert entries["Qwen-Image-2512-GGUF"]["labels"] == ["image"]
        assert entries["Qwen-Image-2512-GGUF"]["recipe"] == "sd-cpp"
        assert entries["FLUX-3-Image-Klein-pup-Uncensored-GGUF-Q8_0"][
            "recipe"] == "llamacpp"
        assert entries["plain-model"]["object"] == "model"
        assert entries["plain-model"]["owned_by"] == "lemonade"
        assert all("created" in item for item in body["data"])

        requests = server.requests
        assert len(requests) == 1
        rec = requests[0]
        assert rec["method"] == "GET"
        assert rec["path"] == "/v1/models"
        assert rec["query"] == ""
        assert rec["provider"] == "models"
        assert rec["json"] is None
        assert isinstance(rec["timestamp"], float)
        assert rec["headers"]["host"] == f"127.0.0.1:{server.port}"

    # Stopped server is no longer usable through the address helpers.
    try:
        _ = server.base_url
    except RuntimeError:
        pass
    else:
        raise AssertionError("stopped server should refuse base_url access")


def test_isolated_xdg_env_has_no_user_config_or_key_leakage(tmp_path,
                                                            monkeypatch):
    secrets = ("sk-CANARY-OPENAI-111", "sk-CANARY-ANTHROPIC-222",
               "AIza-CANARY-GEMINI-333", "CANARY-TOKEN-444",
               "CANARY-SECRET-555", "CANARY-PEDACITO-666")
    monkeypatch.setenv("OPENAI_API_KEY", secrets[0])
    monkeypatch.setenv("ANTHROPIC_API_KEY", secrets[1])
    monkeypatch.setenv("GEMINI_API_KEY", secrets[2])
    monkeypatch.setenv("SOME_SERVICE_TOKEN", secrets[3])
    monkeypatch.setenv("MY_SECRET", secrets[4])
    monkeypatch.setenv("PEDACITO_REAL_FLAG", secrets[5])
    monkeypatch.setenv("XDG_CONFIG_HOME", "/real/user/config")
    monkeypatch.setenv("XDG_STATE_HOME", "/real/user/state")
    monkeypatch.setenv("HOME", "/real/user/home")

    env = isolated_xdg_env(tmp_path)
    assert env["XDG_CONFIG_HOME"] == str(tmp_path / "xdg" / "config")
    assert env["XDG_STATE_HOME"] == str(tmp_path / "xdg" / "state")
    assert env["HOME"] == str(tmp_path / "home")
    assert env["PEDACITO_CHECK_FOR_UPDATES"] == "0"
    assert env["PEDACITO_AUTO_REFRESH_MODEL_CATALOG"] == "0"
    assert Path(env["XDG_CONFIG_HOME"]).is_dir()
    assert Path(env["XDG_STATE_HOME"]).is_dir()
    assert Path(env["HOME"]).is_dir()
    assert list(Path(env["XDG_CONFIG_HOME"]).iterdir()) == []
    assert "PATH" in env
    assert "/real/user" not in json.dumps(env)
    for forbidden in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                      "GEMINI_API_KEY", "SOME_SERVICE_TOKEN", "MY_SECRET",
                      "PEDACITO_REAL_FLAG"):
        assert forbidden not in env
    for key, value in env.items():
        assert not key.startswith("PEDACITO_") or key in {
            "PEDACITO_CHECK_FOR_UPDATES",
            "PEDACITO_AUTO_REFRESH_MODEL_CATALOG",
        }
        for secret in secrets:
            assert secret not in str(value)
    # The mapping is complete enough to pass directly as a subprocess env.
    assert env.get("XDG_CONFIG_HOME") != os.environ.get("XDG_CONFIG_HOME")


# --------------------------------------------------------------- OpenAI shape


def test_openai_non_stream_text_usage_and_request_logging():
    scenario = {
        "text": "Hello OpenAI",
        "usage": {"prompt_tokens": 321, "completion_tokens": 45,
                  "cached_tokens": 10, "reasoning_tokens": 4},
    }
    payload = {"model": "mock-openai", "stream": False,
               "messages": [{"role": "user", "content": "hi"}]}
    secret = "sk-canary-openai-secret-123"
    with LoopbackMultiProviderServer([scenario]) as server:
        status, headers, raw = _openai_call(
            server, payload,
            headers={"Authorization": f"Bearer {secret}",
                     "X-Custom-Header": "Kept"})
        assert status == 200
        assert headers["content-type"].startswith("application/json")
        body = _json_body(raw)
        assert body["object"] == "chat.completion"
        assert body["model"] == "mock-openai"
        choice = body["choices"][0]
        assert choice["message"]["content"] == "Hello OpenAI"
        assert choice["finish_reason"] == "stop"
        usage = body["usage"]
        assert usage["prompt_tokens"] == 321
        assert usage["completion_tokens"] == 45
        assert usage["total_tokens"] == 366
        assert usage["prompt_tokens_details"]["cached_tokens"] == 10
        assert usage["completion_tokens_details"]["reasoning_tokens"] == 4

        rec = server.requests[-1]
        assert rec["method"] == "POST"
        assert rec["path"] == "/v1/chat/completions"
        assert rec["query"] == ""
        assert rec["provider"] == "openai"
        assert rec["model"] == "mock-openai"
        assert rec["stream"] is False
        assert rec["json"] == payload
        assert rec["body"] == payload
        assert isinstance(rec["timestamp"], float)
        assert rec["headers"]["x-custom-header"] == "Kept"
        assert rec["headers"]["authorization"].startswith("synthetic:")
        assert len(rec["headers"]["authorization"].split(":", 1)[1]) == 8
        assert secret not in raw.decode("utf-8", "replace")
        assert secret not in json.dumps(rec)
        assert rec["auth_present"] is True


def test_openai_streaming_sse_text_reasoning_usage():
    scenario = {
        "text": "Hello streaming world!",
        "reasoning": "think first",
        "usage": {"prompt_tokens": 120, "completion_tokens": 12,
                  "cached_tokens": 10, "reasoning_tokens": 4},
        "chunks": 4,
    }
    payload = {"model": "mock-stream", "stream": True,
               "stream_options": {"include_usage": True},
               "messages": [{"role": "user", "content": "hi"}]}
    with LoopbackMultiProviderServer([scenario]) as server:
        status, headers, raw = _openai_call(server, payload)
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        objects, done = _sse_data_objects(raw)
        assert done is True
        content = []
        reasoning = []
        content_frames = 0
        finish_reasons = []
        usage_frames = []
        for obj in objects:
            if obj.get("usage"):
                usage_frames.append(obj["usage"])
            for choice in obj.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content.append(delta["content"])
                    content_frames += 1
                if delta.get("reasoning_content"):
                    reasoning.append(delta["reasoning_content"])
                if choice.get("finish_reason"):
                    finish_reasons.append(choice["finish_reason"])
        assert "".join(content) == "Hello streaming world!"
        assert content_frames == 4
        assert "".join(reasoning) == "think first"
        assert finish_reasons == ["stop"]
        assert len(usage_frames) == 1
        assert usage_frames[0]["prompt_tokens"] == 120
        assert usage_frames[0]["completion_tokens"] == 12
        assert usage_frames[0]["prompt_tokens_details"]["cached_tokens"] == 10
        assert usage_frames[0]["completion_tokens_details"][
            "reasoning_tokens"] == 4
        assert server.requests[-1]["stream"] is True


def test_openai_tool_calls_json_and_streaming_with_malformed_args():
    malformed = '{"file": "app.py"'
    scenario = {
        "tool_calls": [
            {"id": "call_1", "name": "read",
             "arguments": {"file": "app.py"}},
            {"id": "call_bad", "name": "read",
             "arguments_json": malformed},
        ],
    }
    payload = {"model": "mock-tools",
               "messages": [{"role": "user", "content": "read"}]}
    with LoopbackMultiProviderServer([scenario, {
            "tool_calls": [{"id": "call_s", "name": "read",
                            "arguments": {"file": "s.py"}}],
        }]) as server:
        status, _headers, raw = _openai_call(server, payload)
        assert status == 200
        body = _json_body(raw)
        choice = body["choices"][0]
        assert choice["message"]["content"] is None
        assert choice["finish_reason"] == "tool_calls"
        calls = choice["message"]["tool_calls"]
        assert calls[0]["id"] == "call_1"
        assert calls[0]["function"] == {
            "name": "read", "arguments": '{"file":"app.py"}'}
        assert calls[1]["function"]["arguments"] == malformed

        stream_payload = dict(payload)
        stream_payload["stream"] = True
        status, _headers, raw = _openai_call(server, stream_payload)
        assert status == 200
        objects, done = _sse_data_objects(raw)
        assert done is True
        streamed_args = []
        streamed_names = []
        finish = []
        for obj in objects:
            for choice in obj.get("choices") or []:
                for tc in (choice.get("delta") or {}).get("tool_calls") or []:
                    streamed_names.append(tc["function"]["name"])
                    streamed_args.append(tc["function"]["arguments"])
                if choice.get("finish_reason"):
                    finish.append(choice["finish_reason"])
        assert streamed_names == ["read"]
        assert streamed_args == ['{"file":"s.py"}']
        assert finish == ["tool_calls"]


# ------------------------------------------------------------- Anthropic shape


def test_anthropic_json_and_streaming_text_reasoning_usage():
    scenario = {
        "text": "Hello Anthropic",
        "reasoning": "ponder",
        "usage": {"prompt_tokens": 120, "completion_tokens": 12,
                  "cached_tokens": 10, "cache_write_tokens": 5},
    }
    payload = {"model": "claude-mock", "max_tokens": 100, "stream": False,
               "messages": [{"role": "user", "content": "hi"}]}
    secret = "sk-ant-canary-456"
    with LoopbackMultiProviderServer([scenario, {
            "text": "Hello streaming anthropic",
            "reasoning": "ponder stream",
            "chunks": 4,
            "usage": {"prompt_tokens": 120, "completion_tokens": 12,
                      "cached_tokens": 10, "cache_write_tokens": 5},
        }]) as server:
        status, _headers, raw = _anthropic_call(
            server, payload, headers={"x-api-key": secret})
        assert status == 200
        body = _json_body(raw)
        assert body["type"] == "message"
        types = [block["type"] for block in body["content"]]
        assert types == ["thinking", "text"]
        assert body["content"][1]["text"] == "Hello Anthropic"
        assert body["content"][0]["thinking"] == "ponder"
        assert body["stop_reason"] == "end_turn"
        assert body["usage"] == {
            "input_tokens": 105,
            "output_tokens": 12,
            "cache_read_input_tokens": 10,
            "cache_creation_input_tokens": 5,
        }
        rec = server.requests[-1]
        assert rec["path"] == "/v1/messages"
        assert rec["provider"] == "anthropic"
        assert rec["model"] == "claude-mock"
        assert rec["headers"]["x-api-key"].startswith("synthetic:")
        assert secret not in json.dumps(rec)
        assert rec["auth_present"] is True
        assert rec["json"] == payload

        stream_payload = dict(payload)
        stream_payload["stream"] = True
        status, headers, raw = _anthropic_call(
            server, stream_payload, headers={"x-api-key": secret})
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        objects, _done = _sse_data_objects(raw)
        types = [obj.get("type") for obj in objects]
        assert types[0] == "message_start"
        assert types[-1] == "message_stop"
        start = objects[0]["message"]
        assert start["usage"]["input_tokens"] == 105
        assert start["usage"]["cache_read_input_tokens"] == 10
        assert start["usage"]["cache_creation_input_tokens"] == 5
        text_parts = []
        reasoning_parts = []
        for obj in objects:
            if obj.get("type") == "content_block_delta":
                delta = obj.get("delta") or {}
                if delta.get("type") == "text_delta":
                    text_parts.append(delta["text"])
                elif delta.get("type") == "thinking_delta":
                    reasoning_parts.append(delta["thinking"])
        assert "".join(text_parts) == "Hello streaming anthropic"
        assert "".join(reasoning_parts) == "ponder stream"
        delta_event = [obj for obj in objects
                       if obj.get("type") == "message_delta"][0]
        assert delta_event["delta"]["stop_reason"] == "end_turn"
        assert delta_event["usage"]["output_tokens"] == 12
        assert server.requests[-1]["stream"] is True


def test_anthropic_tool_use_json_and_streaming():
    malformed = '{"file":'
    with LoopbackMultiProviderServer([
            {"tool_calls": [{"id": "toolu_1", "name": "read",
                             "arguments": {"file": "app.py"}}]},
            {"tool_calls": [{"id": "toolu_bad", "name": "read",
                             "arguments_json": malformed}]},
    ]) as server:
        payload = {"model": "claude-mock", "max_tokens": 100,
                   "messages": [{"role": "user", "content": "go"}]}
        status, _headers, raw = _anthropic_call(server, payload)
        assert status == 200
        body = _json_body(raw)
        assert body["stop_reason"] == "tool_use"
        tool = body["content"][0]
        assert tool["type"] == "tool_use"
        assert tool["id"] == "toolu_1"
        assert tool["name"] == "read"
        assert tool["input"] == {"file": "app.py"}

        stream_payload = dict(payload)
        stream_payload["stream"] = True
        status, _headers, raw = _anthropic_call(server, stream_payload)
        assert status == 200
        objects, _done = _sse_data_objects(raw)
        starts = [obj for obj in objects
                  if obj.get("type") == "content_block_start"]
        assert starts[0]["content_block"]["type"] == "tool_use"
        assert starts[0]["content_block"]["id"] == "toolu_bad"
        partials = []
        for obj in objects:
            if obj.get("type") == "content_block_delta":
                delta = obj.get("delta") or {}
                if delta.get("type") == "input_json_delta":
                    partials.append(delta["partial_json"])
        assert "".join(partials) == malformed
        delta_event = [obj for obj in objects
                       if obj.get("type") == "message_delta"][0]
        assert delta_event["delta"]["stop_reason"] == "tool_use"


# ---------------------------------------------------------------- Gemini shape


def test_gemini_json_and_streaming_text_reasoning_usage():
    scenario = {
        "text": "Hello Gemini",
        "reasoning": "gemini thought",
        "usage": {"prompt_tokens": 120, "completion_tokens": 12,
                  "cached_tokens": 10, "reasoning_tokens": 4},
        "chunks": 4,
    }
    payload = {"contents": [{"role": "user",
                             "parts": [{"text": "hi"}]}]}
    secret = "AIza-canary-789"
    with LoopbackMultiProviderServer([scenario, dict(scenario)]) as server:
        status, _headers, raw = _gemini_call(
            server, "gemini-2.5-flash-mock", payload, stream=False,
            headers={"x-goog-api-key": secret})
        assert status == 200
        body = _json_body(raw)
        cand = body["candidates"][0]
        assert cand["finishReason"] == "STOP"
        parts = cand["content"]["parts"]
        assert parts[0] == {"text": "gemini thought", "thought": True}
        assert parts[1] == {"text": "Hello Gemini"}
        usage = body["usageMetadata"]
        assert usage["promptTokenCount"] == 120
        assert usage["candidatesTokenCount"] == 12
        assert usage["thoughtsTokenCount"] == 4
        assert usage["cachedContentTokenCount"] == 10
        assert usage["totalTokenCount"] == 136
        rec = server.requests[-1]
        assert rec["provider"] == "gemini"
        assert rec["model"] == "gemini-2.5-flash-mock"
        assert rec["stream"] is False
        assert rec["query"] == ""
        assert rec["headers"]["x-goog-api-key"].startswith("synthetic:")
        assert secret not in json.dumps(rec)

        status, headers, raw = _gemini_call(
            server, "gemini-2.5-flash-mock", payload, stream=True,
            headers={"x-goog-api-key": secret})
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        objects, _done = _sse_data_objects(raw)
        text_parts = []
        reasoning_parts = []
        raw_finish = ""
        last_usage = None
        for obj in objects:
            if obj.get("usageMetadata"):
                last_usage = obj["usageMetadata"]
            for cand in obj.get("candidates") or []:
                if cand.get("finishReason"):
                    raw_finish = cand["finishReason"]
                for part in (cand.get("content") or {}).get("parts") or []:
                    if part.get("thought"):
                        reasoning_parts.append(part["text"])
                    elif "text" in part:
                        text_parts.append(part["text"])
        assert "".join(text_parts) == "Hello Gemini"
        assert "".join(reasoning_parts) == "gemini thought"
        assert raw_finish == "STOP"
        assert last_usage["promptTokenCount"] == 120
        assert last_usage["candidatesTokenCount"] == 12
        assert last_usage["thoughtsTokenCount"] == 4
        assert last_usage["cachedContentTokenCount"] == 10
        rec = server.requests[-1]
        assert rec["query"] == "alt=sse"
        assert rec["stream"] is True
        assert rec["provider"] == "gemini"


def test_gemini_tool_calls_json_and_streaming():
    malformed = '{"file":'
    with LoopbackMultiProviderServer([
            {"tool_calls": [
                {"id": "call_1", "name": "read",
                 "arguments": {"file": "app.py"}},
                {"id": "call_bad", "name": "read",
                 "arguments_json": malformed},
            ]},
            {"tool_calls": [{"id": "call_s", "name": "read",
                             "arguments": {"file": "s.py"}}]},
    ]) as server:
        payload = {"contents": [{"role": "user",
                                 "parts": [{"text": "read"}]}]}
        status, _headers, raw = _gemini_call(
            server, "gemini-mock", payload, stream=False)
        assert status == 200
        parts = _json_body(raw)["candidates"][0]["content"]["parts"]
        assert parts[0]["functionCall"]["name"] == "read"
        assert parts[0]["functionCall"]["args"] == {"file": "app.py"}
        assert parts[1]["functionCall"]["args"] == malformed

        status, _headers, raw = _gemini_call(
            server, "gemini-mock", payload, stream=True)
        assert status == 200
        objects, _done = _sse_data_objects(raw)
        calls = []
        for obj in objects:
            for cand in obj.get("candidates") or []:
                for part in (cand.get("content") or {}).get("parts") or []:
                    if "functionCall" in part:
                        calls.append(part["functionCall"])
        assert calls == [{"id": "call_s", "name": "read",
                          "args": {"file": "s.py"}}]


def test_missing_usage_omitted_across_providers():
    with LoopbackMultiProviderServer([
            {"provider": "openai", "text": "no usage", "missing_usage": True},
            {"provider": "anthropic", "text": "no usage",
             "missing_usage": True},
            {"provider": "gemini", "text": "no usage", "missing_usage": True},
            {"provider": "openai", "stream": True, "text": "no stream usage",
             "missing_usage": True},
    ]) as server:
        payload = {"model": "m", "messages": [{"role": "user",
                                               "content": "hi"}]}
        status, _headers, raw = _openai_call(server, payload)
        assert status == 200
        assert "usage" not in _json_body(raw)

        payload_a = {"model": "claude-mock", "max_tokens": 10,
                     "messages": [{"role": "user", "content": "hi"}]}
        status, _headers, raw = _anthropic_call(server, payload_a)
        assert status == 200
        assert "usage" not in _json_body(raw)

        payload_g = {"contents": [{"role": "user",
                                   "parts": [{"text": "hi"}]}]}
        status, _headers, raw = _gemini_call(
            server, "gemini-mock", payload_g, stream=False)
        assert status == 200
        assert "usageMetadata" not in _json_body(raw)

        stream_payload = dict(payload)
        stream_payload["stream"] = True
        status, _headers, raw = _openai_call(server, stream_payload)
        assert status == 200
        objects, done = _sse_data_objects(raw)
        assert done is True
        assert not any(obj.get("usage") for obj in objects)


# ----------------------------------------------------------------- fault modes


def test_http_error_statuses_custom_retry_after_and_body():
    with LoopbackMultiProviderServer([
            {"status": 401},
            {"status": 403},
            {"status": 429, "retry_after": 2,
             "headers": {"X-Mock-Extra": "yes"},
             "body": {"error": {"message": "slow down",
                                "type": "rate_limit_error"}}},
            {"status": 500},
            {"status": 502},
            {"status": 503, "body": "upstream down",
             "content_type": "text/plain"},
    ]) as server:
        payload = {"model": "m", "messages": [{"role": "user",
                                               "content": "hi"}]}
        for expected in (401, 403):
            status, _headers, raw = _openai_call(server, payload)
            assert status == expected
            body = _json_body(raw)
            assert body["error"]["type"] == "authentication_error"

        status, headers, raw = _openai_call(server, payload)
        assert status == 429
        assert headers["retry-after"] == "2"
        assert headers["x-mock-extra"] == "yes"
        body = _json_body(raw)
        assert body["error"]["message"] == "slow down"

        for expected in (500, 502):
            status, _headers, raw = _openai_call(server, payload)
            assert status == expected
            assert _json_body(raw)["error"]["type"] == "server_error"

        status, headers, raw = _openai_call(server, payload)
        assert status == 503
        assert headers["content-type"] == "text/plain"
        assert raw == b"upstream down"
        assert len(server.requests) == 6


def test_malformed_and_truncated_json_200():
    with LoopbackMultiProviderServer([
            {"malformed_json": True},
            {"truncated_json": True, "text": "will be cut"},
            {"mode": "truncated_json", "text": "cut again",
             "truncate_bytes": 20},
    ]) as server:
        payload = {"model": "m", "messages": [{"role": "user",
                                               "content": "hi"}]}
        for _ in range(3):
            status, headers, raw = _openai_call(server, payload)
            assert status == 200
            assert headers["content-type"].startswith("application/json")
            assert raw
            try:
                json.loads(raw.decode("utf-8"))
            except ValueError:
                pass
            else:
                raise AssertionError("body should not be valid JSON")


def test_truncated_sse_mid_stream_cut_all_providers():
    text = "0123456789abcdef"
    with LoopbackMultiProviderServer([
            {"provider": "openai", "sse_cut": True, "text": text,
             "chunks": 4},
            {"provider": "anthropic", "sse_cut": True, "text": text,
             "chunks": 4, "cut_after": 2},
            {"provider": "gemini", "sse_cut": True, "text": text,
             "chunks": 4, "cut_after": 2},
    ]) as server:
        payload_o = {"model": "m", "stream": True,
                     "messages": [{"role": "user", "content": "hi"}]}
        status, headers, raw = _openai_call(server, payload_o)
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        objects, done = _sse_data_objects(raw)
        assert done is False
        assert b"[DONE]" not in raw
        pieces = []
        for obj in objects:
            for choice in obj.get("choices") or []:
                piece = (choice.get("delta") or {}).get("content")
                if piece:
                    pieces.append(piece)
        partial = "".join(pieces)
        assert 0 < len(partial) < len(text)
        assert text.startswith(partial)

        payload_a = {"model": "claude-mock", "max_tokens": 10,
                     "stream": True,
                     "messages": [{"role": "user", "content": "hi"}]}
        status, headers, raw = _anthropic_call(server, payload_a)
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        assert b'"message_stop"' not in raw
        objects, _done = _sse_data_objects(raw)
        pieces = []
        for obj in objects:
            if obj.get("type") == "content_block_delta":
                delta = obj.get("delta") or {}
                if delta.get("type") == "text_delta":
                    pieces.append(delta["text"])
        partial = "".join(pieces)
        assert 0 < len(partial) < len(text)
        assert text.startswith(partial)

        payload_g = {"contents": [{"role": "user",
                                   "parts": [{"text": "hi"}]}]}
        status, headers, raw = _gemini_call(
            server, "gemini-mock", payload_g, stream=True)
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        objects, _done = _sse_data_objects(raw)
        pieces = []
        saw_finish = False
        for obj in objects:
            for cand in obj.get("candidates") or []:
                if cand.get("finishReason"):
                    saw_finish = True
                for part in (cand.get("content") or {}).get("parts") or []:
                    if "text" in part and not part.get("thought"):
                        pieces.append(part["text"])
        partial = "".join(pieces)
        assert saw_finish is False
        assert 0 < len(partial) < len(text)
        assert text.startswith(partial)


def test_delayed_response_completes_and_is_cancellable_on_shutdown():
    with LoopbackMultiProviderServer([
            {"delay": 0.12, "text": "delayed reply"},
    ]) as server:
        payload = {"model": "m", "messages": [{"role": "user",
                                               "content": "hi"}]}
        started = time.monotonic()
        status, _headers, raw = _openai_call(server, payload)
        elapsed = time.monotonic() - started
        assert status == 200
        assert _json_body(raw)["choices"][0]["message"]["content"] \
            == "delayed reply"
        assert elapsed >= 0.10

    results = []
    started = time.monotonic()
    with LoopbackMultiProviderServer([{"delay": 30}]) as server:
        def _client():
            try:
                _openai_call(server, {"model": "m", "messages": []})
            except Exception as exc:        # noqa: BLE001
                results.append(exc)

        worker = threading.Thread(target=_client, daemon=True)
        worker.start()
        assert len(server.wait_for_requests(1, timeout=2)) == 1
        cancel_started = time.monotonic()
    cancel_elapsed = time.monotonic() - cancel_started
    worker.join(timeout=2)
    assert cancel_elapsed < 1.5
    assert time.monotonic() - started < 5
    assert not worker.is_alive()
    assert results and isinstance(results[0], Exception)
    assert len(server.requests) == 1


def test_tcp_drop_after_full_request_body_is_recorded():
    with LoopbackMultiProviderServer([{"tcp_drop": True}]) as server:
        marker = "END-OF-FULL-BODY-MARKER"
        payload = {"model": "m", "messages": [{
            "role": "user", "content": ("x" * 4096) + marker,
        }]}
        failed = False
        try:
            _openai_call(server, payload)
        except (http.client.HTTPException, OSError):
            failed = True
        assert failed, "TCP drop should prevent a normal HTTP response"
        records = server.wait_for_requests(1, timeout=2)
        assert len(records) == 1
        rec = records[0]
        assert rec["path"] == "/v1/chat/completions"
        assert rec["json"] == payload
        assert marker in rec["raw_body"]
        assert rec["method"] == "POST"
        assert rec["model"] == "m"


def test_wire_shapes_parse_through_pedacito_transports():
    from pedacito import config as config_mod
    from pedacito.llm import LLMClient

    usage = {"prompt_tokens": 120, "completion_tokens": 12,
             "cached_tokens": 10, "cache_write_tokens": 5,
             "reasoning_tokens": 4}
    scenarios = [
        {"provider": "openai", "text": "openai ok", "usage": usage},
        {"provider": "openai", "text": "openai stream", "usage": usage},
        {"provider": "anthropic", "text": "anthropic ok", "usage": usage},
        {"provider": "anthropic", "text": "anthropic stream", "usage": usage},
        {"provider": "gemini", "text": "gemini ok", "usage": usage},
        {"provider": "gemini", "text": "gemini stream", "usage": usage},
    ]
    with LoopbackMultiProviderServer(scenarios) as server:
        cases = [
            (server.openai_base_url, "mock-model", "", False,
             "openai ok", 120, 12, 10, 0, 4),
            (server.openai_base_url, "mock-model", "", True,
             "openai stream", 120, 12, 10, 0, 4),
            (server.anthropic_base_url, "claude-mock", "anthropic", False,
             "anthropic ok", 120, 12, 10, 5, 0),
            (server.anthropic_base_url, "claude-mock", "anthropic", True,
             "anthropic stream", 120, 12, 10, 5, 0),
            (server.gemini_base_url, "gemini-mock", "gemini", False,
             "gemini ok", 120, 16, 10, 0, 4),
            (server.gemini_base_url, "gemini-mock", "gemini", True,
             "gemini stream", 120, 16, 10, 0, 4),
        ]
        for (base_url, model, provider, stream, expected_text,
             prompt, completion, cached, written, reasoning) in cases:
            cfg = config_mod.Config()
            cfg.base_url = base_url
            cfg.model = model
            cfg.provider = provider
            cfg.api_key = "sk-mock-test"
            cfg.api_key_env = ""
            cfg.prompt_cache = "implicit"
            client = LLMClient(cfg)
            deltas = []
            client.stream_callback = deltas.append
            text = client.chat([{"role": "user", "content": "hi"}], 64,
                               stream=stream)
            assert text == expected_text
            if stream:
                assert "".join(deltas) == expected_text
            stats = client.stats
            assert stats["prompt_tokens"] == prompt
            assert stats["completion_tokens"] == completion
            assert stats["cached_tokens"] == cached
            assert stats["cache_write_tokens"] == written
            assert stats["reasoning_tokens"] == reasoning


# -------------------------------------------------------------- ImageGen mock


def test_images_generations_success_and_lemonade_error_payloads():
    with LoopbackMultiProviderServer() as server:
        status, _headers, raw = _raw_request(
            server, "POST", "/v1/images/generations",
            {"model": "qwen-image-2512", "prompt": "a cat",
             "size": "512x512", "steps": 1})
        assert status == 200
        body = _json_body(raw)
        assert base64.b64decode(body["data"][0]["b64_json"]) \
            == TINY_PNG_BYTES
        rec = server.requests[-1]
        assert rec["provider"] == "images"
        assert rec["path"] == "/v1/images/generations"
        assert rec["model"] == "qwen-image-2512"
        assert rec["json"]["prompt"] == "a cat"

        server.enqueue_image(
            {"error_kind": "unsupported_operation"},
            {"error_kind": "model_load_error"},
            {"error_kind": "oom_contention"},
            {"error_kind": "unsupported_operation"},
            {"image_bytes": b"custom-image-bytes"},
        )
        status, _headers, raw = _raw_request(
            server, "POST", "/v1/images/generations",
            {"model": "flux-3-image-klein-pup-uncensored",
             "prompt": "cat"})
        assert status == 500
        first_unsupported_raw = raw
        body = _json_body(raw)
        assert body["error"]["type"] == "unsupported_operation"
        assert body["error"]["message"] \
            == "Image generation not supported by gpu"

        status, _headers, raw = _raw_request(
            server, "POST", "/v1/images/generations",
            {"model": "qwen-image-2_1-turbo-gguf-models",
             "prompt": "cat"})
        assert status == 500
        body = _json_body(raw)
        assert body["error"]["code"] == "model_load_error"
        assert "Failed to load model" in body["error"]["message"]
        assert "llama-server failed to start" in body["error"]["message"]

        status, _headers, raw = _raw_request(
            server, "POST", "/v1/images/generations",
            {"model": "qwen-image-2512", "prompt": "cat"})
        assert status == 500
        body = _json_body(raw)
        lowered = body["error"]["message"].lower()
        assert "out of memory" in lowered
        assert "vram" in lowered
        assert body["error"]["code"] == "out_of_memory"

        status, _headers, raw2 = _raw_request(
            server, "POST", "/v1/images/generations",
            {"model": "flux-3-image-klein-pup-uncensored",
             "prompt": "cat"})
        assert status == 500
        # Deterministic payload shape: same error_kind -> identical body.
        assert raw2 == first_unsupported_raw

        status, _headers, raw = _raw_request(
            server, "POST", "/v1/images/generations",
            {"model": "qwen-image-2512", "prompt": "cat"})
        assert status == 200
        body = _json_body(raw)
        assert base64.b64decode(body["data"][0]["b64_json"]) \
            == b"custom-image-bytes"

        images = server.requests_for(provider="images")
        assert len(images) == 6


def test_image_slow_load_delay_is_cancellable_on_shutdown():
    results = []
    with LoopbackMultiProviderServer(
            image_scenarios=[{"delay": 30, "model": "qwen-image-2512"}]
    ) as server:
        def _client():
            try:
                _raw_request(server, "POST", "/v1/images/generations",
                             {"model": "qwen-image-2512", "prompt": "cat"})
            except Exception as exc:        # noqa: BLE001
                results.append(exc)

        worker = threading.Thread(target=_client, daemon=True)
        worker.start()
        records = server.wait_for_requests(1, timeout=2)
        assert len(records) == 1
        assert records[0]["provider"] == "images"
        assert records[0]["json"]["model"] == "qwen-image-2512"
        started = time.monotonic()
    elapsed = time.monotonic() - started
    worker.join(timeout=2)
    assert elapsed < 1.5
    assert not worker.is_alive()
    assert results and isinstance(results[0], Exception)


# ---------------------------------------------------- scenarios/queue/reset


def test_scenario_queue_provider_filters_reset_and_unknown_probe():
    with LoopbackMultiProviderServer() as server:
        server.enqueue(
            {"provider": "anthropic", "text": "from anthropic"},
            {"provider": "openai", "text": "from openai 1"},
            {"provider": "openai", "text": "from openai 2"},
            {"text": "any provider"},
        )
        server.enqueue_image({"error_kind": "unsupported_operation"})
        payload_o = {"model": "m", "messages": []}
        payload_a = {"model": "c", "max_tokens": 10, "messages": []}

        assert _json_body(_openai_call(server, payload_o)[2])[
            "choices"][0]["message"]["content"] == "from openai 1"
        assert _json_body(_anthropic_call(server, payload_a)[2])[
            "content"][0]["text"] == "from anthropic"
        assert _json_body(_openai_call(server, payload_o)[2])[
            "choices"][0]["message"]["content"] == "from openai 2"
        assert _json_body(_openai_call(server, payload_o)[2])[
            "choices"][0]["message"]["content"] == "any provider"
        assert _json_body(_openai_call(server, payload_o)[2])[
            "choices"][0]["message"]["content"] == DEFAULT_TEXT
        # Image scenario queue was untouched by chat traffic.
        assert len(server.pending_image_scenarios) == 1

        server.reset(scenarios=[{"text": "after reset"}])
        assert server.requests == []
        assert server.pending_image_scenarios == []
        status, _headers, raw = _raw_request(
            server, "POST", "/api/v0/tokenize", {"text": "hi"})
        assert status == 404
        assert _json_body(raw)["error"]["type"] == "not_found_error"
        assert len(server.requests) == 1
        assert server.requests[0]["provider"] == "unknown"
        # The unknown endpoint probe must not consume the queued scenario.
        assert len(server.pending_scenarios) == 1
        status, _headers, raw = _openai_call(server, payload_o)
        assert status == 200
        assert _json_body(raw)["choices"][0]["message"]["content"] \
            == "after reset"
        # Streaming body custom override and enqueue_many/list form.
        server.enqueue([{"provider": "openai", "stream": True,
                         "text": "streamed after reset"}])
        stream_payload = dict(payload_o)
        stream_payload["stream"] = True
        status, _headers, raw = _openai_call(server, stream_payload)
        assert status == 200
        objects, done = _sse_data_objects(raw)
        assert done is True
        text = "".join(
            (choice.get("delta") or {}).get("content", "")
            for obj in objects
            for choice in obj.get("choices") or []
            if (choice.get("delta") or {}).get("content")
        )
        assert text == "streamed after reset"
