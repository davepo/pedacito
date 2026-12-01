"""Opt-in, scrubbed OTLP/HTTP JSON trace exporter.

Export is always asynchronous and best-effort. The queue is bounded and events
are dropped when it is full so telemetry cannot stall the agent loop.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit
from typing import Any

from . import safety, security

MAX_QUEUE = 256
MAX_ATTRIBUTES = 64
MAX_ATTRIBUTE_CHARS = 4_000
MAX_SPAN_BYTES = 64 * 1024
MAX_CLOSE_SECONDS = 2.0
_PROMPT_KEYS = ("prompt", "message", "content", "source", "task",
                "response", "text", "input", "output")


@dataclass(frozen=True)
class OtelConfig:
    enabled: bool = False
    endpoint: str = ""
    headers_env: str = ""
    service_name: str = "pedacito"
    include_prompts: bool = False
    timeout_s: float = 3.0


def _scrub(value: Any) -> str | None:
    """Return a redacted string, or None if a secret still scans after scrub."""
    text = safety.redact(str(value or ""))
    text = security.redact_secrets_in_text(text, redact_acknowledged=True)
    if security.scan_text_for_secrets(text):
        return None
    return text[:MAX_ATTRIBUTE_CHARS]


def _attribute_value(value: Any) -> dict[str, Any] | None:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int) and not isinstance(value, bool):
        return {"intValue": str(value)}
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return {"doubleValue": value}
    if value is None:
        return None
    if isinstance(value, (list, tuple, dict)):
        try:
            value = json.dumps(value, ensure_ascii=False, sort_keys=True,
                               default=str)
        except (TypeError, ValueError):
            value = str(value)
    clean = _scrub(value)
    return {"stringValue": clean} if clean is not None else None


class OtelExporter:
    """A bounded background OTLP/HTTP JSON exporter."""

    def __init__(self, cfg: OtelConfig) -> None:
        self.cfg = cfg
        self._endpoint = self._validate_endpoint(cfg.endpoint) if cfg.enabled else ""
        timeout = float(cfg.timeout_s or 3.0)
        self._timeout = min(10.0, max(0.1, timeout))
        self._headers = self._load_headers(cfg.headers_env) if cfg.enabled else {}
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
            maxsize=MAX_QUEUE)
        self._condition = threading.Condition()
        self._pending = 0
        self._closed = False
        self._worker: threading.Thread | None = None
        if cfg.enabled:
            self._worker = threading.Thread(
                target=self._run, daemon=True, name="pedacito-otel")
            self._worker.start()

    @staticmethod
    def _validate_endpoint(endpoint: str) -> str:
        value = str(endpoint or "").strip()
        try:
            parsed = urlsplit(value)
            valid = (parsed.scheme.lower() in ("http", "https")
                     and bool(parsed.hostname)
                     and parsed.username is None
                     and parsed.password is None)
            if parsed.port is not None:
                valid = valid and 1 <= parsed.port <= 65535
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("OTel endpoint must be an http(s) URL without credentials")
        return value

    @staticmethod
    def _load_headers(env_name: str) -> dict[str, str]:
        name = str(env_name or "").strip()
        if not name:
            return {}
        raw = os.environ.get(name, "")
        headers: dict[str, str] = {}
        for part in raw.split(","):
            if not part.strip():
                continue
            key, sep, value = part.partition("=")
            key, value = key.strip(), value.strip()
            if not sep or not key or "\r" in key or "\n" in key \
                    or "\r" in value or "\n" in value:
                continue
            headers[key] = value
        return headers

    def build_genai_span(self, event: Any) -> dict[str, Any] | None:
        """Build one OTLP span from an ``EventEnvelope``-like event."""
        if not self.cfg.enabled or event is None:
            return None
        kind = _scrub(getattr(event, "kind", "event"))
        if not kind:
            return None
        payload = getattr(event, "payload", {})
        if not isinstance(payload, dict):
            payload = {}
        attrs: list[dict[str, Any]] = []
        fixed = {
            "gen_ai.operation.name": kind,
            "gen_ai.system": "pedacito",
            "pedacito.event.kind": kind,
        }
        session_id = str(getattr(event, "session_id", "") or "")
        if session_id:
            fixed["pedacito.session.hash"] = hashlib.sha256(
                session_id.encode("utf-8", errors="replace")).hexdigest()[:16]
        for key, value in fixed.items():
            clean_key = _scrub(key)
            clean_value = _attribute_value(value)
            if clean_key and clean_value is not None:
                attrs.append({"key": clean_key, "value": clean_value})
        for raw_key, value in list(payload.items())[:MAX_ATTRIBUTES]:
            key = _scrub(raw_key)
            if not key:
                continue
            lowered = key.casefold()
            if not self.cfg.include_prompts and any(
                    token in lowered for token in _PROMPT_KEYS):
                # Keep token counters and model metadata, but never send prompt,
                # response, source, or message text by default.
                if not any(counter in lowered for counter in
                           ("token", "model", "provider")):
                    continue
            attr_value = _attribute_value(value)
            if attr_value is not None:
                semantic_key = {
                    "model": "gen_ai.request.model",
                    "provider": "gen_ai.provider.name",
                    "prompt_tokens": "gen_ai.usage.input_tokens",
                    "input_tokens": "gen_ai.usage.input_tokens",
                    "completion_tokens": "gen_ai.usage.output_tokens",
                    "output_tokens": "gen_ai.usage.output_tokens",
                }.get(lowered, key[:256])
                attrs.append({"key": semantic_key, "value": attr_value})
        attrs = attrs[:MAX_ATTRIBUTES]
        now = time.time_ns()
        span_id = uuid.uuid4().hex[:16]
        trace_id = uuid.uuid4().hex
        if kind in ("call", "llm_start", "model_call"):
            operation = "gen_ai.client"
        else:
            operation = f"pedacito.{kind}"
        span = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": operation,
            "kind": 1,
            "startTimeUnixNano": str(max(0, now - 1)),
            "endTimeUnixNano": str(now),
            "attributes": attrs,
            "status": {"code": 2 if payload.get("ok") is False else 1},
        }
        try:
            encoded = json.dumps(span, ensure_ascii=False,
                                 separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            return None
        if len(encoded) > MAX_SPAN_BYTES:
            return None
        return span

    def enqueue(self, event: Any) -> None:
        """Queue a scrubbed span without blocking the caller."""
        if not self.cfg.enabled or self._closed:
            return
        span = self.build_genai_span(event)
        if span is None:
            return
        with self._condition:
            self._pending += 1
        try:
            self._queue.put_nowait(span)
        except queue.Full:
            with self._condition:
                self._pending -= 1
                self._condition.notify_all()

    def _run(self) -> None:
        while True:
            try:
                span = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._closed:
                    return
                continue
            try:
                if span is None:
                    return
                resource_spans = {
                    "resourceSpans": [{
                        "resource": {"attributes": [{
                            "key": "service.name",
                            "value": {"stringValue": _scrub(
                                self.cfg.service_name) or "pedacito"},
                        }]},
                        "scopeSpans": [{
                            "scope": {"name": "pedacito"},
                            "spans": [span],
                        }],
                    }]
                }
                try:
                    import requests
                    requests.post(
                        self._endpoint,
                        json=resource_spans,
                        headers=self._headers,
                        timeout=self._timeout,
                    )
                except Exception:
                    # Telemetry is best-effort and may never affect a run.
                    pass
            finally:
                self._queue.task_done()
                with self._condition:
                    self._pending = max(0, self._pending - 1)
                    self._condition.notify_all()

    def flush(self, timeout_s: float = 2.0) -> bool:
        """Wait for queued spans up to a bounded timeout."""
        deadline = time.monotonic() + min(MAX_CLOSE_SECONDS, max(0.0, timeout_s))
        with self._condition:
            while self._pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(min(remaining, 0.05))
        return True

    def close(self) -> None:
        if self._closed:
            return
        self.flush(MAX_CLOSE_SECONDS)
        self._closed = True
        if self._worker is not None:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            self._worker.join(timeout=MAX_CLOSE_SECONDS)


__all__ = ["OtelConfig", "OtelExporter"]
