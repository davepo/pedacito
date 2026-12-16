"""Deterministic, stdlib-only real-boundary harnesses for v0.9.2 WPs.

This module deliberately imports nothing from :mod:`pedacito` and nothing
outside the Python standard library.  It provides:

* :class:`LoopbackMultiProviderServer` -- a threaded HTTP server bound to an
  ephemeral ``127.0.0.1:0`` port that speaks OpenAI-compatible
  ``/v1/chat/completions``, native Anthropic ``/v1/messages``, native Gemini
  ``/v1beta/models/{model}:generateContent`` and
  ``:streamGenerateContent?alt=sse`` in JSON and SSE forms, plus
  ``GET /v1/models`` and ``POST /v1/images/generations`` (Lemonade metadata
  and deterministic 500 payloads).  Every request is recorded thread-safely.
* :func:`isolated_xdg_env` -- a clean environment mapping with isolated
  ``XDG_CONFIG_HOME`` / ``XDG_STATE_HOME`` / ``HOME``, update/refresh checks
  disabled and no ambient user credentials or ``PEDACITO_*`` settings leaked.

Scenario dictionaries
---------------------
A scenario is a plain ``dict`` (mapping).  Recognised keys:

``text``
    Assistant text.  Default ``"Hello from the loopback mock provider."``;
    when ``tool_calls`` is present and ``text`` is omitted the default text is
    empty so the reply is a pure tool call.
``reasoning``
    Optional hidden reasoning text.
``tool_calls``
    List of tool calls.  Each call may be
    ``{"id": ..., "name": ..., "arguments": {...}}`` or
    ``{"id": ..., "name": ..., "arguments_json": "..."}`` (also accepts
    OpenAI-shaped ``{"function": {"name": ..., "arguments": ...}}``).  A
    string ``arguments_json`` is sent verbatim, including malformed JSON.
``usage``
    Mapping merged over the defaults ``prompt_tokens=120``,
    ``completion_tokens=12``, ``cached_tokens=0``, ``cache_write_tokens=0``,
    ``reasoning_tokens=0``.  Provider wire mappings:

    * OpenAI: ``prompt_tokens`` / ``completion_tokens`` plus
      ``prompt_tokens_details.cached_tokens`` and
      ``completion_tokens_details.reasoning_tokens``.
    * Anthropic: ``prompt_tokens`` is the *total* prompt
      (``input_tokens + cache_read_input_tokens +
      cache_creation_input_tokens``); ``input_tokens`` is the fresh remainder.
    * Gemini: ``promptTokenCount``, ``candidatesTokenCount``,
      ``thoughtsTokenCount`` (reasoning), ``cachedContentTokenCount``.

``missing_usage``
    ``True`` omits the usage object/frame entirely.
``status`` / ``body`` / ``headers`` / ``retry_after``
    HTTP status (default 200), an optional custom body (dict/list/str/bytes),
    extra response headers, and the ``Retry-After`` header value.
``delay``
    Seconds to wait before responding; the wait is cancellable by server
    shutdown (the connection is closed promptly).
``chunk_delay``
    Optional seconds between SSE frames; also cancellable.
``mode`` / ``fault`` (or the boolean shorthands)
    ``"malformed_json"``, ``"truncated_json"``, ``"sse_cut"``, or
    ``"tcp_drop"``.  Equivalent booleans: ``malformed_json``,
    ``truncated_json``, ``sse_cut``, ``tcp_drop`` / ``drop_after_body``.
``chunks`` / ``cut_after``
    Number of SSE text chunks (default 4) and how many progress frames the
    truncated SSE cut sends before writing half a frame and closing
    (default 2, clamped to the number of progress frames).
``provider`` / ``path`` / ``method`` / ``model``
    Optional filters for queued scenarios.  A non-matching scenario remains
    queued for a later request, so providers can be scripted interleaved.
``error_kind`` (image endpoint)
    ``"unsupported_operation"``, ``"model_load_error"`` or
    ``"oom_contention"`` (aliases ``oom``/``vram_contention``); produces
    Lemonade-style deterministic HTTP 500 payloads.  Image success scenarios
    accept ``image_b64``, ``image_bytes``, ``data``, ``empty_data`` or
    ``body``.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import socket
import socketserver
import struct
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import unquote, urlsplit

DEFAULT_TEXT = "Hello from the loopback mock provider."
DEFAULT_USAGE = {
    "prompt_tokens": 120,
    "completion_tokens": 12,
    "cached_tokens": 0,
    "cache_write_tokens": 0,
    "reasoning_tokens": 0,
}
_CREATED = 1700000000
_SENSITIVE_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "x-auth-token",
    "cookie",
    "set-cookie",
})
_IMAGE_ERROR_ALIASES = {
    "unsupported_operation": "unsupported_operation",
    "unsupported": "unsupported_operation",
    "model_load_error": "model_load_error",
    "load_error": "model_load_error",
    "oom": "oom_contention",
    "oom_contention": "oom_contention",
    "out_of_memory": "oom_contention",
    "vram": "oom_contention",
    "vram_contention": "oom_contention",
}


def _tiny_png_bytes() -> bytes:
    """A valid deterministic 1x1 RGB PNG built with the stdlib."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw = b"\x00\x00\x00\x00"       # filter byte + one black RGB pixel
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


TINY_PNG_BYTES = _tiny_png_bytes()
TINY_PNG_B64 = base64.b64encode(TINY_PNG_BYTES).decode("ascii")


# ------------------------------------------------------------------ helpers


def _as_scenario(raw) -> dict:
    """Return a shallow dict copy of a scenario mapping."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raw = dict(raw)
    out = dict(raw)
    match = out.pop("match", None)
    if isinstance(match, dict):
        for key in ("provider", "path", "method", "model"):
            if key in match and key not in out:
                out[key] = match[key]
    return out


def _int_value(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _missing_usage(scenario: dict) -> bool:
    return bool(scenario.get("missing_usage")) or scenario.get("usage") == "missing"


def _usage_values(scenario: dict) -> dict:
    raw = scenario.get("usage")
    if not isinstance(raw, dict):
        raw = {}
    values = dict(DEFAULT_USAGE)
    for key in list(values):
        if key in raw:
            values[key] = _int_value(raw[key])
    for key, value in raw.items():
        if key not in values:
            values[key] = value
    return values


def _raw_tool_calls(scenario: dict) -> list:
    raw = scenario.get("tool_calls")
    if raw is None and scenario.get("tool_call") is not None:
        raw = [scenario["tool_call"]]
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    return list(raw)


def _tool_calls(scenario: dict) -> list[dict]:
    calls = []
    for index, item in enumerate(_raw_tool_calls(scenario)):
        if isinstance(item, dict):
            entry = dict(item)
        else:
            entry = {"name": str(item)}
        fn = entry.get("function")
        fn = fn if isinstance(fn, dict) else {}
        name = fn.get("name") or entry.get("name") or f"tool_{index + 1}"
        if "arguments_json" in entry:
            raw_args = entry["arguments_json"]
        elif "arguments" in fn:
            raw_args = fn["arguments"]
        elif "arguments" in entry:
            raw_args = entry["arguments"]
        elif "input" in entry:
            raw_args = entry["input"]
        else:
            raw_args = {}
        if isinstance(raw_args, (dict, list)):
            args_json = json.dumps(raw_args, separators=(",", ":"))
        elif raw_args is None:
            args_json = "{}"
        elif isinstance(raw_args, bytes):
            args_json = raw_args.decode("utf-8", "replace")
        else:
            args_json = str(raw_args)
        calls.append({
            "id": str(entry.get("id") or f"call_{index + 1}"),
            "name": str(name),
            "arguments_json": args_json,
        })
    return calls


def _args_for_native(arguments_json: str):
    """Anthropic/Gemini expect an object; malformed strings stay verbatim."""
    try:
        parsed = json.loads(arguments_json)
    except (TypeError, ValueError):
        return arguments_json
    return parsed if isinstance(parsed, dict) else arguments_json


def _scenario_text(scenario: dict) -> str:
    if "text" in scenario:
        value = scenario.get("text")
        return "" if value is None else str(value)
    if _raw_tool_calls(scenario):
        return ""
    return DEFAULT_TEXT


def _scenario_reasoning(scenario: dict) -> str:
    value = scenario.get("reasoning")
    return "" if value is None else str(value)


def _split_text(text: str, count) -> list[str]:
    if not text:
        return []
    try:
        wanted = max(1, int(count))
    except (TypeError, ValueError):
        wanted = 4
    wanted = min(wanted, len(text))
    base, extra = divmod(len(text), wanted)
    pieces = []
    offset = 0
    for index in range(wanted):
        size = base + (1 if index < extra else 0)
        pieces.append(text[offset:offset + size])
        offset += size
    return pieces


def _sse_frame(event: str | None, payload) -> bytes:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    if event:
        return f"event: {event}\ndata: {body}\n\n".encode("utf-8")
    return f"data: {body}\n\n".encode("utf-8")


def _error_body(status: int):
    if status == 401 or status == 403:
        return {"error": {"message": "mock authentication failed",
                          "type": "authentication_error",
                          "code": "invalid_api_key"}}
    if status == 429:
        return {"error": {"message": "mock rate limit exceeded",
                          "type": "rate_limit_error",
                          "code": "rate_limit_exceeded"}}
    if status >= 500:
        return {"error": {"message": f"mock server error ({status})",
                          "type": "server_error", "code": "server_error"}}
    return {"error": {"message": f"mock HTTP {status}",
                      "type": "mock_error", "code": f"mock_{status}"}}


def _body_bytes(body, default=None) -> bytes:
    if body is None:
        body = default
    if body is None:
        return b""
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _format_header_value(value) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return f"{value:g}"
    return str(value)


# ------------------------------------------------------- wire response builders


def _openai_usage(scenario: dict) -> dict:
    values = _usage_values(scenario)
    usage = {
        "prompt_tokens": values["prompt_tokens"],
        "completion_tokens": values["completion_tokens"],
        "total_tokens": values["prompt_tokens"] + values["completion_tokens"],
        "prompt_tokens_details": {"cached_tokens": values["cached_tokens"]},
        "completion_tokens_details": {
            "reasoning_tokens": values["reasoning_tokens"],
        },
    }
    return usage


def _openai_json_payload(scenario: dict, model: str) -> dict:
    text = _scenario_text(scenario)
    reasoning = _scenario_reasoning(scenario)
    calls = _tool_calls(scenario)
    message = {"role": "assistant"}
    if calls:
        message["content"] = text or None
        message["tool_calls"] = [{
            "id": call["id"],
            "type": "function",
            "function": {"name": call["name"],
                         "arguments": call["arguments_json"]},
        } for call in calls]
    else:
        message["content"] = text
    if reasoning:
        message["reasoning_content"] = reasoning
    payload = {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": _CREATED,
        "model": model or "mock-model",
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": "tool_calls" if calls else "stop",
        }],
    }
    if not _missing_usage(scenario):
        payload["usage"] = _openai_usage(scenario)
    return payload


def _openai_sse_frames(scenario: dict, model: str) -> list[tuple[bytes, bool]]:
    frames: list[tuple[bytes, bool]] = []
    text = _scenario_text(scenario)
    reasoning = _scenario_reasoning(scenario)
    calls = _tool_calls(scenario)
    common = {
        "id": "chatcmpl-mock",
        "object": "chat.completion.chunk",
        "created": _CREATED,
        "model": model or "mock-model",
    }
    if reasoning:
        chunk = dict(common)
        chunk["choices"] = [{
            "index": 0,
            "delta": {"role": "assistant", "reasoning_content": reasoning},
            "finish_reason": None,
        }]
        frames.append((_sse_frame(None, chunk), True))
    chunks = _split_text(text, scenario.get("chunks", 4))
    for index, piece in enumerate(chunks):
        delta = {"content": piece}
        if index == 0 and not reasoning:
            delta["role"] = "assistant"
        chunk = dict(common)
        chunk["choices"] = [{
            "index": 0,
            "delta": delta,
            "finish_reason": None,
        }]
        frames.append((_sse_frame(None, chunk), True))
    for index, call in enumerate(calls):
        chunk = dict(common)
        chunk["choices"] = [{
            "index": 0,
            "delta": {"tool_calls": [{
                "index": index,
                "id": call["id"],
                "type": "function",
                "function": {"name": call["name"],
                             "arguments": call["arguments_json"]},
            }]},
            "finish_reason": None,
        }]
        frames.append((_sse_frame(None, chunk), True))
    finish = dict(common)
    finish["choices"] = [{
        "index": 0,
        "delta": {},
        "finish_reason": "tool_calls" if calls else "stop",
    }]
    frames.append((_sse_frame(None, finish), False))
    if not _missing_usage(scenario):
        usage_chunk = dict(common)
        usage_chunk["choices"] = []
        usage_chunk["usage"] = _openai_usage(scenario)
        frames.append((_sse_frame(None, usage_chunk), False))
    frames.append((b"data: [DONE]\n\n", False))
    return frames


def _anthropic_usage(scenario: dict) -> dict:
    values = _usage_values(scenario)
    total_prompt = values["prompt_tokens"]
    cached = values["cached_tokens"]
    written = values["cache_write_tokens"]
    fresh = max(0, total_prompt - cached - written)
    return {
        "input_tokens": fresh,
        "output_tokens": values["completion_tokens"],
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": written,
    }


def _anthropic_json_payload(scenario: dict, model: str) -> dict:
    text = _scenario_text(scenario)
    reasoning = _scenario_reasoning(scenario)
    calls = _tool_calls(scenario)
    content = []
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning,
                        "signature": ""})
    if text:
        content.append({"type": "text", "text": text})
    for call in calls:
        content.append({
            "type": "tool_use",
            "id": call["id"],
            "name": call["name"],
            "input": _args_for_native(call["arguments_json"]),
        })
    payload = {
        "id": "msg_mock",
        "type": "message",
        "role": "assistant",
        "model": model or "claude-mock",
        "content": content,
        "stop_reason": "tool_use" if calls else "end_turn",
        "stop_sequence": None,
    }
    if not _missing_usage(scenario):
        payload["usage"] = _anthropic_usage(scenario)
    return payload


def _anthropic_sse_frames(scenario: dict, model: str) -> list[tuple[bytes, bool]]:
    frames: list[tuple[bytes, bool]] = []
    text = _scenario_text(scenario)
    reasoning = _scenario_reasoning(scenario)
    calls = _tool_calls(scenario)
    missing = _missing_usage(scenario)
    usage = _anthropic_usage(scenario)
    start_message = {
        "id": "msg_mock",
        "type": "message",
        "role": "assistant",
        "model": model or "claude-mock",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
    }
    if not missing:
        start_message["usage"] = {
            "input_tokens": usage["input_tokens"],
            "output_tokens": 0,
            "cache_read_input_tokens": usage["cache_read_input_tokens"],
            "cache_creation_input_tokens":
                usage["cache_creation_input_tokens"],
        }
    frames.append((_sse_frame("message_start", {
        "type": "message_start", "message": start_message,
    }), False))
    block_index = 0
    if reasoning:
        frames.append((_sse_frame("content_block_start", {
            "type": "content_block_start",
            "index": block_index,
            "content_block": {"type": "thinking", "thinking": ""},
        }), False))
        frames.append((_sse_frame("content_block_delta", {
            "type": "content_block_delta",
            "index": block_index,
            "delta": {"type": "thinking_delta", "thinking": reasoning},
        }), True))
        frames.append((_sse_frame("content_block_stop", {
            "type": "content_block_stop", "index": block_index,
        }), False))
        block_index += 1
    if text:
        frames.append((_sse_frame("content_block_start", {
            "type": "content_block_start",
            "index": block_index,
            "content_block": {"type": "text", "text": ""},
        }), False))
        for piece in _split_text(text, scenario.get("chunks", 4)):
            frames.append((_sse_frame("content_block_delta", {
                "type": "content_block_delta",
                "index": block_index,
                "delta": {"type": "text_delta", "text": piece},
            }), True))
        frames.append((_sse_frame("content_block_stop", {
            "type": "content_block_stop", "index": block_index,
        }), False))
        block_index += 1
    for call in calls:
        frames.append((_sse_frame("content_block_start", {
            "type": "content_block_start",
            "index": block_index,
            "content_block": {"type": "tool_use", "id": call["id"],
                              "name": call["name"], "input": {}},
        }), False))
        frames.append((_sse_frame("content_block_delta", {
            "type": "content_block_delta",
            "index": block_index,
            "delta": {"type": "input_json_delta",
                      "partial_json": call["arguments_json"]},
        }), True))
        frames.append((_sse_frame("content_block_stop", {
            "type": "content_block_stop", "index": block_index,
        }), False))
        block_index += 1
    delta_message = {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use" if calls else "end_turn",
                  "stop_sequence": None},
    }
    if not missing:
        delta_message["usage"] = {
            "output_tokens": usage["output_tokens"],
            "cache_read_input_tokens": usage["cache_read_input_tokens"],
            "cache_creation_input_tokens":
                usage["cache_creation_input_tokens"],
        }
    frames.append((_sse_frame("message_delta", delta_message), False))
    frames.append((_sse_frame("message_stop", {"type": "message_stop"}), False))
    return frames


def _gemini_usage(scenario: dict) -> dict:
    values = _usage_values(scenario)
    prompt = values["prompt_tokens"]
    completion = values["completion_tokens"]
    reasoning = values["reasoning_tokens"]
    return {
        "promptTokenCount": prompt,
        "candidatesTokenCount": completion,
        "thoughtsTokenCount": reasoning,
        "cachedContentTokenCount": values["cached_tokens"],
        "totalTokenCount": prompt + completion + reasoning,
    }


def _gemini_parts(scenario: dict) -> list[dict]:
    text = _scenario_text(scenario)
    reasoning = _scenario_reasoning(scenario)
    calls = _tool_calls(scenario)
    parts = []
    if reasoning:
        parts.append({"text": reasoning, "thought": True})
    if text:
        parts.append({"text": text})
    for call in calls:
        parts.append({"functionCall": {
            "id": call["id"],
            "name": call["name"],
            "args": _args_for_native(call["arguments_json"]),
        }})
    return parts


def _gemini_json_payload(scenario: dict, model: str) -> dict:
    payload = {
        "candidates": [{
            "content": {"role": "model", "parts": _gemini_parts(scenario)},
            "finishReason": "STOP",
            "index": 0,
        }],
        "modelVersion": model or "gemini-mock",
    }
    if not _missing_usage(scenario):
        payload["usageMetadata"] = _gemini_usage(scenario)
    return payload


def _gemini_sse_frames(scenario: dict, model: str) -> list[tuple[bytes, bool]]:
    frames: list[tuple[bytes, bool]] = []
    text = _scenario_text(scenario)
    reasoning = _scenario_reasoning(scenario)
    calls = _tool_calls(scenario)
    if reasoning:
        frames.append((_sse_frame(None, {
            "candidates": [{
                "content": {"role": "model",
                            "parts": [{"text": reasoning, "thought": True}]},
                "index": 0,
            }],
            "modelVersion": model or "gemini-mock",
        }), True))
    for piece in _split_text(text, scenario.get("chunks", 4)):
        frames.append((_sse_frame(None, {
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": piece}]},
                "index": 0,
            }],
            "modelVersion": model or "gemini-mock",
        }), True))
    for call in calls:
        frames.append((_sse_frame(None, {
            "candidates": [{
                "content": {"role": "model", "parts": [{"functionCall": {
                    "id": call["id"],
                    "name": call["name"],
                    "args": _args_for_native(call["arguments_json"]),
                }}]},
                "index": 0,
            }],
            "modelVersion": model or "gemini-mock",
        }), True))
    final = {
        "candidates": [{
            "content": {"role": "model", "parts": []},
            "finishReason": "STOP",
            "index": 0,
        }],
        "modelVersion": model or "gemini-mock",
    }
    if not _missing_usage(scenario):
        final["usageMetadata"] = _gemini_usage(scenario)
    frames.append((_sse_frame(None, final), False))
    return frames


# --------------------------------------------------------------- HTTP server


class _LoopbackServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Threaded HTTPServer with DNS-free bind and grep-safe shutdown."""

    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls):
        self.stop_event = threading.Event()
        self._conn_lock = threading.Lock()
        self._connections: set = set()
        self.harness = None
        super().__init__(server_address, handler_cls)

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def process_request(self, request, client_address):
        with self._conn_lock:
            self._connections.add(request)
        return super().process_request(request, client_address)

    def shutdown_request(self, request):
        with self._conn_lock:
            self._connections.discard(request)
        return super().shutdown_request(request)

    def abort_active_connections(self) -> None:
        self.stop_event.set()
        with self._conn_lock:
            connections = list(self._connections)
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass


class _MockHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def log_error(self, *args):
        pass

    # -------------------------------------------------------------- reading

    def _read_body(self) -> bytes:
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in encoding:
            chunks = []
            try:
                while True:
                    line = self.rfile.readline().strip()
                    if not line:
                        break
                    size = int(line.split(b";", 1)[0], 16)
                    if size == 0:
                        while True:
                            trailer = self.rfile.readline()
                            if trailer in (b"\r\n", b"\n", b""):
                                break
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.read(2)
            except (ValueError, OSError):
                pass
            return b"".join(chunks)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return b""
        try:
            return self.rfile.read(length)
        except OSError:
            return b""

    # -------------------------------------------------------------- sending

    def _wait(self, seconds: float) -> bool:
        if seconds <= 0:
            return True
        try:
            if self.server.stop_event.wait(seconds):
                return False
        except AttributeError:
            time.sleep(seconds)
        return True

    def _drop_connection(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def _send_bytes(self, status: int, body: bytes, scenario: dict,
                    content_type: str = "application/json") -> None:
        headers = {}
        raw_headers = scenario.get("headers")
        if isinstance(raw_headers, dict):
            headers = {str(k): str(v) for k, v in raw_headers.items()
                       if k is not None and v is not None}
        if scenario.get("retry_after") is not None and not any(
                key.lower() == "retry-after" for key in headers):
            headers["Retry-After"] = _format_header_value(
                scenario["retry_after"])
        lower = {key.lower() for key in headers}
        declared_type = scenario.get("content_type")
        if "content-type" not in lower:
            content_type = declared_type or content_type
        try:
            self.send_response(status)
            if "content-type" not in lower:
                self.send_header("Content-Type", content_type)
            if "content-length" not in lower:
                self.send_header("Content-Length", str(len(body)))
            if "connection" not in lower:
                self.send_header("Connection", "close")
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        self.close_connection = True

    def _send_scenario_body(self, status: int, body, scenario: dict,
                            content_type: str = "application/json") -> None:
        payload = _body_bytes(body)
        if not payload and body is None:
            payload = _body_bytes(_error_body(status))
        self._send_bytes(status, payload, scenario, content_type=content_type)

    def _send_sse_frames(self, frames: list[tuple[bytes, bool]],
                         scenario: dict) -> None:
        sse_cut = self._sse_cut_requested(scenario)
        progress_frames = sum(1 for _raw, progress in frames if progress)
        cut_at = 0
        if sse_cut:
            raw_cut = scenario.get("cut_after",
                                   scenario.get("cut_after_chunks"))
            if raw_cut is None:
                cut_at = min(2, progress_frames) if progress_frames else 0
            else:
                cut_at = max(0, _int_value(raw_cut))
            cut_at = min(cut_at, progress_frames)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                chunk_delay = float(scenario.get("chunk_delay") or 0)
            except (TypeError, ValueError):
                chunk_delay = 0.0
            sent_progress = 0
            cut_done = False
            for raw, progress in frames:
                if sse_cut and sent_progress >= cut_at:
                    partial = raw[:max(1, len(raw) // 2)]
                    self.wfile.write(partial)
                    self.wfile.flush()
                    cut_done = True
                    break
                if chunk_delay > 0 and not self._wait(chunk_delay):
                    return
                self.wfile.write(raw)
                self.wfile.flush()
                if progress:
                    sent_progress += 1
            if sse_cut and not cut_done:
                self.wfile.write(b'data: {"')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # -------------------------------------------------------------- faults

    @staticmethod
    def _mode(scenario: dict) -> str:
        return str(scenario.get("mode") or scenario.get("fault") or "").lower()

    @classmethod
    def _tcp_drop_requested(cls, scenario: dict) -> bool:
        return bool(
            scenario.get("tcp_drop")
            or scenario.get("drop_after_body")
            or scenario.get("disconnect") is True
            or cls._mode(scenario) in (
                "tcp_drop", "disconnect", "drop", "post_accept_disconnect")
        )

    @classmethod
    def _malformed_json_requested(cls, scenario: dict) -> bool:
        return bool(
            scenario.get("malformed_json")
            or cls._mode(scenario) in ("malformed_json", "malformed")
        )

    @classmethod
    def _truncated_json_requested(cls, scenario: dict) -> bool:
        return bool(
            scenario.get("truncated_json")
            or cls._mode(scenario) in (
                "truncated_json", "truncated_non_stream")
        )

    @classmethod
    def _sse_cut_requested(cls, scenario: dict) -> bool:
        return bool(
            scenario.get("sse_cut")
            or scenario.get("truncated_sse")
            or cls._mode(scenario) in ("sse_cut", "truncated_sse", "cut_sse")
        )

    # -------------------------------------------------------------- routing

    def do_GET(self):
        self._handle("GET")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method: str) -> None:
        harness: LoopbackMultiProviderServer = self.server.harness
        parsed = urlsplit(self.path)
        path = parsed.path or "/"
        query = parsed.query
        body_bytes = self._read_body() if method == "POST" else b""
        body = None
        if body_bytes:
            try:
                body = json.loads(body_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                body = None
        headers, auth_present = _normalize_headers(self.headers)
        kind, stream, model = _classify_request(method, path, query, body)
        record = {
            "path": path,
            "query": query,
            "method": method,
            "headers": headers,
            "raw_headers_present": raw_header_names(self.headers),
            "json": body,
            "body": body,
            "raw_body": body_bytes.decode("utf-8", "replace"),
            "timestamp": time.time(),
            "provider": kind,
            "model": model,
            "stream": stream,
            "auth_present": auth_present,
        }
        harness._record_request(record)
        if kind == "models":
            self._handle_models()
            return
        if kind == "unknown":
            scenario = {"status": 404, "body": {
                "error": {"message": f"unknown mock endpoint {path}",
                          "type": "not_found_error"}}}
            self._send_scenario_body(404, scenario["body"], scenario)
            return
        if kind == "images":
            scenario = harness._take_image_scenario(record)
        else:
            scenario = harness._take_scenario(record)
        try:
            delay = float(scenario.get("delay") or 0)
        except (TypeError, ValueError):
            delay = 0.0
        if delay > 0 and not self._wait(delay):
            self._drop_connection()
            return
        if self._tcp_drop_requested(scenario):
            self._drop_connection()
            return
        if kind == "images":
            self._respond_image(scenario, model)
            return
        self._respond_chat(kind, stream, scenario, model)

    def _handle_models(self) -> None:
        harness: LoopbackMultiProviderServer = self.server.harness
        payload = {"object": "list", "data": harness._models_payload()}
        self._send_bytes(200, _body_bytes(payload), {})

    def _respond_chat(self, kind: str, stream: bool, scenario: dict,
                      model: str) -> None:
        status = _int_value(scenario.get("status") or 200)
        if status < 100:
            status = 200
        if self._malformed_json_requested(scenario):
            if scenario.get("body") is not None:
                raw = _body_bytes(scenario.get("body"))
            else:
                raw = b'{"malformed": true'
            self._send_bytes(200, raw, scenario)
            return
        if self._truncated_json_requested(scenario):
            if scenario.get("body") is not None:
                raw = _body_bytes(scenario.get("body"))
            else:
                raw = self._full_json_body(kind, scenario, model)
            cut = _int_value(scenario.get("truncate_bytes") or 8)
            truncated = raw[:-cut] if len(raw) > cut else raw[:1]
            self._send_bytes(200, truncated, scenario)
            return
        if status != 200:
            body = (scenario.get("body") if scenario.get("body") is not None
                    else _error_body(status))
            self._send_scenario_body(status, body, scenario)
            return
        if scenario.get("body") is not None and not stream:
            self._send_scenario_body(200, scenario.get("body"), scenario)
            return
        if stream:
            if kind == "openai":
                frames = _openai_sse_frames(scenario, model)
            elif kind == "anthropic":
                frames = _anthropic_sse_frames(scenario, model)
            else:
                frames = _gemini_sse_frames(scenario, model)
            self._send_sse_frames(frames, scenario)
            return
        raw = self._full_json_body(kind, scenario, model)
        self._send_bytes(200, raw, scenario)

    def _full_json_body(self, kind: str, scenario: dict, model: str) -> bytes:
        if kind == "openai":
            payload = _openai_json_payload(scenario, model)
        elif kind == "anthropic":
            payload = _anthropic_json_payload(scenario, model)
        else:
            payload = _gemini_json_payload(scenario, model)
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _respond_image(self, scenario: dict, model: str) -> None:
        status = _int_value(scenario.get("status") or 200)
        if status < 100:
            status = 200
        if self._malformed_json_requested(scenario):
            raw = _body_bytes(scenario.get("body")) if scenario.get(
                "body") is not None else b'{"malformed": true'
            self._send_bytes(200, raw, scenario)
            return
        if self._truncated_json_requested(scenario):
            raw = _body_bytes(scenario.get("body")) if scenario.get(
                "body") is not None else _body_bytes(_image_success_body(
                    scenario, model))
            cut = _int_value(scenario.get("truncate_bytes") or 8)
            truncated = raw[:-cut] if len(raw) > cut else raw[:1]
            self._send_bytes(200, truncated, scenario)
            return
        error_kind = None
        raw_error = scenario.get("error_kind") or scenario.get("image_error")
        if isinstance(raw_error, str):
            error_kind = _IMAGE_ERROR_ALIASES.get(raw_error.strip().lower())
        if error_kind is None:
            mode = self._mode(scenario)
            error_kind = _IMAGE_ERROR_ALIASES.get(mode)
        if error_kind is not None:
            image_status = _int_value(scenario.get("status") or 500)
            if image_status < 400:
                image_status = 500
            body = (scenario.get("body") if scenario.get("body") is not None
                    else _image_error_body(error_kind, model))
            self._send_scenario_body(image_status, body, scenario)
            return
        if status != 200:
            body = (scenario.get("body") if scenario.get("body") is not None
                    else _error_body(status))
            self._send_scenario_body(status, body, scenario)
            return
        if scenario.get("body") is not None:
            self._send_scenario_body(200, scenario.get("body"), scenario)
            return
        payload = _image_success_body(scenario, model)
        self._send_bytes(200, _body_bytes(payload), scenario)


def _image_error_body(kind: str, model: str):
    if kind == "unsupported_operation":
        return {"error": {
            "message": "Image generation not supported by gpu",
            "type": "unsupported_operation",
        }}
    if kind == "model_load_error":
        name = model or "image-model"
        return {"error": {
            "code": "model_load_error",
            "type": "model_load_error",
            "message": (f"Failed to load model {name}: "
                        "llama-server failed to start"),
        }}
    return {"error": {
        "code": "out_of_memory",
        "type": "server_error",
        "message": ("CUDA out of memory (OOM) while allocating VRAM for "
                    "image generation"),
    }}


def _image_success_body(scenario: dict, model: str):
    if scenario.get("empty_data"):
        return {"created": _CREATED, "data": []}
    if "image_bytes" in scenario:
        image_bytes = scenario.get("image_bytes")
        if not isinstance(image_bytes, (bytes, bytearray)):
            image_bytes = str(image_bytes).encode("utf-8")
        b64 = base64.b64encode(bytes(image_bytes)).decode("ascii")
    else:
        b64 = str(scenario.get("image_b64") or TINY_PNG_B64)
    data = scenario.get("data")
    if not isinstance(data, list):
        item = {"b64_json": b64}
        if scenario.get("revised_prompt") is not None:
            item["revised_prompt"] = str(scenario["revised_prompt"])
        data = [item]
    return {"created": _CREATED, "data": data}


def _normalize_headers(raw_headers) -> tuple[dict, bool]:
    normalized: dict[str, str] = {}
    auth_present = False
    for key, value in raw_headers.items():
        name = str(key).lower()
        if name in _SENSITIVE_HEADERS:
            auth_present = True
            digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()
            normalized[name] = f"synthetic:{digest[:8]}"
        else:
            normalized[name] = str(value)
    return normalized, auth_present


def raw_header_names(raw_headers) -> list[str]:
    return sorted({str(key).lower() for key in raw_headers.keys()})


def _classify_request(method: str, path: str, query: str, body):
    """Return ``(kind, is_stream, model)`` for one incoming request."""
    model = ""
    if isinstance(body, dict) and isinstance(body.get("model"), str):
        model = body["model"]
    match = re.search(r"/models/([^/:]+)", path)
    if not model and match and (
            ":generateContent" in path or ":streamGenerateContent" in path):
        model = unquote(match.group(1))
    if method in ("GET", "HEAD"):
        if path in ("/v1/models", "/models", "/api/v1/models") \
                or path.endswith("/models"):
            return "models", False, model
        return "unknown", False, model
    if method != "POST":
        return "unknown", False, model
    if path.endswith("/images/generations"):
        return "images", False, model
    if path.endswith("/chat/completions"):
        stream = bool(body.get("stream")) if isinstance(body, dict) else False
        return "openai", stream, model
    if path.endswith("/messages"):
        stream = bool(body.get("stream")) if isinstance(body, dict) else False
        return "anthropic", stream, model
    if ":streamGenerateContent" in path:
        return "gemini", True, model
    if ":generateContent" in path:
        return "gemini", False, model
    return "unknown", False, model


def _scenario_matches(scenario: dict, record: dict) -> bool:
    provider = scenario.get("provider")
    if provider:
        allowed = provider if isinstance(provider, (list, tuple, set)) \
            else [provider]
        if record.get("provider") not in allowed:
            return False
    method = scenario.get("method")
    if method and str(method).upper() != str(record.get("method") or "").upper():
        return False
    path = scenario.get("path")
    if path and str(path) != record.get("path"):
        return False
    model = scenario.get("model")
    if model and str(model) != record.get("model"):
        return False
    return True


class LoopbackMultiProviderServer:
    """Threaded loopback multi-provider mock server with scripted scenarios."""

    def __init__(
        self,
        scenarios=None,
        *,
        image_scenarios=None,
        models=None,
        default_scenario=None,
        default_image_scenario=None,
        host: str = "127.0.0.1",
        port: int = 0,
    ):
        self._host = host
        self._port = port
        self._scenarios = [_as_scenario(item) for item in (scenarios or [])]
        self._image_scenarios = [
            _as_scenario(item) for item in (image_scenarios or [])
        ]
        self._default_scenario = _as_scenario(default_scenario)
        self._default_image_scenario = _as_scenario(default_image_scenario)
        self._models = models
        self._requests: list[dict] = []
        self._cond = threading.Condition()
        self._scenario_lock = threading.Lock()
        self._server = None
        self._thread = None

    # ---------------------------------------------------------- lifecycle

    def start(self):
        if self._server is not None:
            return self
        server = _LoopbackServer((self._host, self._port), _MockHandler)
        server.harness = self
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="v092-mock-provider",
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        server = self._server
        if server is None:
            return
        server.abort_active_connections()
        try:
            server.shutdown()
        finally:
            server.server_close()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)
        self._server = None
        self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    # ---------------------------------------------------------- addresses

    def _require_server(self):
        if self._server is None:
            raise RuntimeError("LoopbackMultiProviderServer is not started; "
                               "use it as a context manager or call start()")
        return self._server

    @property
    def host(self) -> str:
        server = self._require_server()
        return str(server.server_address[0])

    @property
    def port(self) -> int:
        server = self._require_server()
        return int(server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def openai_base_url(self) -> str:
        return self.base_url + "/v1"

    @property
    def anthropic_base_url(self) -> str:
        return self.base_url + "/v1"

    @property
    def gemini_base_url(self) -> str:
        return self.base_url + "/v1beta"

    def url(self, path: str = "") -> str:
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    # ---------------------------------------------------------- scripts

    def enqueue(self, *scenarios) -> None:
        with self._scenario_lock:
            for item in scenarios:
                if isinstance(item, (list, tuple)):
                    self._scenarios.extend(_as_scenario(entry) for entry in item)
                else:
                    self._scenarios.append(_as_scenario(item))

    def enqueue_image(self, *scenarios) -> None:
        with self._scenario_lock:
            for item in scenarios:
                if isinstance(item, (list, tuple)):
                    self._image_scenarios.extend(
                        _as_scenario(entry) for entry in item)
                else:
                    self._image_scenarios.append(_as_scenario(item))

    def set_scenarios(self, scenarios) -> None:
        with self._scenario_lock:
            self._scenarios = [_as_scenario(item) for item in (scenarios or [])]

    def set_image_scenarios(self, scenarios) -> None:
        with self._scenario_lock:
            self._image_scenarios = [
                _as_scenario(item) for item in (scenarios or [])
            ]

    @property
    def pending_scenarios(self) -> list[dict]:
        with self._scenario_lock:
            return [dict(item) for item in self._scenarios]

    @property
    def pending_image_scenarios(self) -> list[dict]:
        with self._scenario_lock:
            return [dict(item) for item in self._image_scenarios]

    def reset(self, *, scenarios=None, image_scenarios=None, models=None,
              clear_requests: bool = True) -> None:
        with self._scenario_lock:
            if scenarios is not None:
                self._scenarios = [_as_scenario(item) for item in scenarios]
            else:
                self._scenarios = []
            if image_scenarios is not None:
                self._image_scenarios = [
                    _as_scenario(item) for item in image_scenarios
                ]
            else:
                self._image_scenarios = []
        if models is not None:
            self._models = models
        if clear_requests:
            self.clear_requests()

    def _take_scenario(self, record: dict) -> dict:
        with self._scenario_lock:
            for index, scenario in enumerate(self._scenarios):
                if _scenario_matches(scenario, record):
                    return dict(self._scenarios.pop(index))
        return dict(self._default_scenario)

    def _take_image_scenario(self, record: dict) -> dict:
        with self._scenario_lock:
            for index, scenario in enumerate(self._image_scenarios):
                if _scenario_matches(scenario, record):
                    return dict(self._image_scenarios.pop(index))
        return dict(self._default_image_scenario)

    # ---------------------------------------------------------- models

    def _models_payload(self) -> list[dict]:
        raw = self._models
        if raw is None:
            raw = [{"id": "mock-model"}]
        if isinstance(raw, dict):
            entries = []
            for model_id, meta in raw.items():
                if isinstance(meta, dict):
                    entry = dict(meta)
                    entry.setdefault("id", model_id)
                else:
                    entry = {"id": str(model_id)}
                entries.append(entry)
            raw = entries
        out = []
        for item in raw:
            if isinstance(item, str):
                entry = {"id": item}
            elif isinstance(item, dict):
                entry = dict(item)
            else:
                entry = {"id": str(item)}
            entry.setdefault("id", "mock-model")
            entry.setdefault("object", "model")
            entry.setdefault("created", _CREATED)
            entry.setdefault("owned_by", "lemonade")
            out.append(entry)
        return out

    # ---------------------------------------------------------- request log

    def _record_request(self, record: dict) -> None:
        with self._cond:
            self._requests.append(record)
            self._cond.notify_all()

    @property
    def requests(self) -> list[dict]:
        with self._cond:
            return list(self._requests)

    def requests_for(self, provider=None, path=None) -> list[dict]:
        out = self.requests
        if provider is not None:
            out = [r for r in out if r.get("provider") == provider]
        if path is not None:
            out = [r for r in out if r.get("path") == path]
        return out

    def clear_requests(self) -> None:
        with self._cond:
            self._requests.clear()

    def wait_for_requests(self, count: int = 1,
                          timeout: float = 5.0) -> list[dict]:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while len(self._requests) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return list(self._requests)


# --------------------------------------------------------------- environment


def _is_credential_env_name(name: str) -> bool:
    upper = name.upper()
    if upper.startswith("PEDACITO_"):
        return True
    if upper in {
        "GOOGLE_APPLICATION_CREDENTIALS",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_SECURITY_TOKEN",
        "NETRC",
        "SSH_AUTH_SOCK",
    }:
        return True
    if upper.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_PASSWD",
                       "_CREDENTIAL", "_CREDENTIALS", "_AUTH")):
        return True
    return any(token in upper for token in (
        "API_KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL"))


def isolated_xdg_env(tmp_path) -> dict[str, str]:
    """Return a clean environment mapping isolated under ``tmp_path``.

    The returned dict starts from a sanitized copy of the current environment
    (ambient ``PEDACITO_*`` settings and credential-looking variables are
    dropped) and adds isolated XDG/HOME directories plus the two deterministic
    offline switches.  Pass it directly as ``env=...`` to a subprocess or merge
    it into ``os.environ``/``monkeypatch`` for in-process tests.
    """
    base = Path(tmp_path)
    xdg_config = base / "xdg" / "config"
    xdg_state = base / "xdg" / "state"
    xdg_data = base / "xdg" / "data"
    xdg_cache = base / "xdg" / "cache"
    home = base / "home"
    for directory in (xdg_config, xdg_state, xdg_data, xdg_cache, home):
        directory.mkdir(parents=True, exist_ok=True)
    env = {
        key: value
        for key, value in os.environ.items()
        if not _is_credential_env_name(key)
    }
    env.update({
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_STATE_HOME": str(xdg_state),
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_CACHE_HOME": str(xdg_cache),
        "HOME": str(home),
        # Windows ignores XDG_*; align %APPDATA%/%LOCALAPPDATA% with the
        # isolated config/state roots so config.toml and state stay sandboxed
        # at the same place tests already write them.
        "APPDATA": str(xdg_config),
        "LOCALAPPDATA": str(xdg_state),
        "PEDACITO_CHECK_FOR_UPDATES": "0",
        "PEDACITO_AUTO_REFRESH_MODEL_CATALOG": "0",
    })
    return env
