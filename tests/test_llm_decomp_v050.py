"""Import and compatibility checks for the modular LLM package."""

from __future__ import annotations

import subprocess
import sys

import pedacito.llm as llm


def test_llm_submodules_import_in_fresh_processes_without_cycles():
    scripts = (
        "import pedacito.llm",
        "import pedacito.llm.errors",
        "import pedacito.llm.tokens",
        "import pedacito.llm.streaming",
        "import pedacito.llm.caching",
        "import pedacito.llm.routing",
        "import pedacito.llm.client",
        (
            "import importlib; "
            "[importlib.import_module('pedacito.llm.' + name) for name in "
            "('client', 'routing', 'caching', 'streaming', 'tokens', 'errors')]; "
            "import pedacito.llm"
        ),
    )
    for script in scripts:
        result = subprocess.run(
            [sys.executable, "-c", script],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stderr


def test_llm_package_reexports_legacy_symbols_and_shared_cache_locks():
    from pedacito.llm import caching, client, errors, routing, streaming, tokens

    expected = {
        "LLMClient": client.LLMClient,
        "LLMError": errors.LLMError,
        "RunCancelledError": errors.RunCancelledError,
        "estimate_tokens": tokens.estimate_tokens,
        "estimate_messages": tokens.estimate_messages,
        "repair_truncated_json": tokens.repair_truncated_json,
        "RetryPolicy": streaming.RetryPolicy,
        "dedupe_stream_chunks": streaming.dedupe_stream_chunks,
        "_StreamThinkSplitter": streaming._StreamThinkSplitter,
        "_JSON_CAPS_LOCK": caching._JSON_CAPS_LOCK,
        "_ACCEL_CAPS_LOCK": caching._ACCEL_CAPS_LOCK,
        "_api_key": routing._api_key,
        "_server_root": routing._server_root,
    }
    for name, value in expected.items():
        assert getattr(llm, name) is value

    assert llm.requests is not client.requests
    assert client.requests.post is llm.requests.post


def test_client_resolves_requests_from_live_package_namespace(monkeypatch):
    class FakeRequests:
        marker = object()

    monkeypatch.setattr(llm, "requests", FakeRequests)
    from pedacito.llm.client import requests as live_requests

    assert live_requests.marker is FakeRequests.marker
