"""Opt-in scrubbed OTLP/HTTP exporter behavior."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events, otel, security  # noqa: E402


def _attrs(span):
    return {
        item["key"]: item["value"]
        for item in span["attributes"]
    }


def test_otel_is_off_by_default_and_rejects_non_http_endpoints():
    assert otel.OtelConfig().enabled is False
    with pytest.raises(ValueError, match="http\\(s\\)"):
        otel.OtelExporter(otel.OtelConfig(
            enabled=True, endpoint="file:///tmp/traces"))
    with pytest.raises(ValueError, match="credentials"):
        otel.OtelExporter(otel.OtelConfig(
            enabled=True, endpoint="https://user:pass@example.invalid/v1/traces"))


def test_span_uses_genai_attributes_and_omits_prompt_text_by_default():
    exporter = otel.OtelExporter(otel.OtelConfig(
        enabled=True, endpoint="http://127.0.0.1:4318/v1/traces"))
    try:
        span = exporter.build_genai_span(events.EventEnvelope(
            seq=3, session_id="session-123", t=1.25, kind="call",
            payload={
                "model": "example-model",
                "provider": "local",
                "prompt_tokens": 12,
                "completion_tokens": 5,
                "prompt": "private user question",
            }))
        assert span is not None
        attrs = _attrs(span)
        assert attrs["gen_ai.operation.name"]["stringValue"] == "call"
        assert attrs["gen_ai.request.model"]["stringValue"] == "example-model"
        assert attrs["gen_ai.provider.name"]["stringValue"] == "local"
        assert attrs["gen_ai.usage.input_tokens"]["intValue"] == "12"
        assert "prompt" not in attrs
        assert "private user question" not in json.dumps(span)
        assert len(span["traceId"]) == 32
        assert len(span["spanId"]) == 16
    finally:
        exporter.close()


def test_every_string_attribute_is_scrubbed_and_prompts_require_opt_in():
    exporter = otel.OtelExporter(otel.OtelConfig(
        enabled=True, endpoint="https://collector.invalid/v1/traces",
        include_prompts=True))
    try:
        secret = "sk-proj-" + "A" * 32
        span = exporter.build_genai_span(events.EventEnvelope(
            seq=1, session_id="s", t=0, kind="llm_start",
            payload={"prompt": f"send this api_key={secret}",
                     "api_key": secret}))
        assert span is not None
        serialized = json.dumps(span)
        assert secret not in serialized
        assert not security.scan_text_for_secrets(serialized)
        attrs = _attrs(span)
        assert "prompt" in attrs
        assert "<REDACTED_SECRET>" in serialized or "[REDACTED]" in serialized
    finally:
        exporter.close()


def test_exporter_sends_otlp_json_on_daemon_queue_and_flushes(monkeypatch):
    import requests

    sent = []
    done = threading.Event()

    def fake_post(url, *, json, headers, timeout):
        sent.append((url, json, headers, timeout))
        done.set()
        return object()

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setenv("PEDACITO_TEST_OTEL_HEADERS", "x-tenant=sample")
    exporter = otel.OtelExporter(otel.OtelConfig(
        enabled=True, endpoint="http://127.0.0.1:4318/v1/traces",
        headers_env="PEDACITO_TEST_OTEL_HEADERS"))
    try:
        assert exporter._worker is not None and exporter._worker.daemon
        exporter.enqueue(events.EventEnvelope(
            seq=1, session_id="s", t=0.1, kind="call",
            payload={"model": "test-model", "prompt": "not sent"}))
        assert exporter.flush(1.0)
        assert done.wait(1.0)
        url, body, headers, timeout = sent[0]
        assert url.endswith("/v1/traces")
        assert headers == {"x-tenant": "sample"}
        assert timeout > 0
        assert "resourceSpans" in body
        assert "not sent" not in json.dumps(body)
        assert not security.scan_text_for_secrets(json.dumps(body))
    finally:
        exporter.close()


def test_event_log_installs_opt_in_otel_listener(tmp_path, monkeypatch):
    import requests

    sent = []
    done = threading.Event()

    def fake_post(url, *, json, headers, timeout):
        sent.append(json)
        done.set()
        return object()

    monkeypatch.setattr(requests, "post", fake_post)
    cfg = type("Cfg", (), {
        "otel_enabled": True,
        "otel_endpoint": "http://127.0.0.1:4318/v1/traces",
        "otel_headers_env": "",
        "otel_include_prompts": False,
        "log_events": True,
        "redact_secrets": True,
        "keep_events": 0,
    })()
    log = events.get(tmp_path, cfg)
    exporter = log._otel_exporter
    assert exporter is not None
    try:
        log.emit("call", model="unit-test", prompt="private task text")
        assert exporter.flush(1.0)
        assert done.wait(1.0)
        payload = json.dumps(sent)
        assert "unit-test" in payload
        assert "private task text" not in payload
    finally:
        exporter.close()
