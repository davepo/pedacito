"""LLMClient diagnostics: accurate context-window reasoning-exhaustion errors.

Hermetic and offline: `_reasoning_exhausted_error` is a pure string builder over
the last call's recorded prompt/completion tokens, so no network is touched.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito.llm import LLMClient


def _cfg(**kw):
    cfg = config_mod.Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.model = "qwen3-35b-a3b"
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


def _client(**kw):
    return LLMClient(_cfg(**kw))


def test_reasoning_exhausted_error_names_context_tokens_when_window_hit():
    client = _client(context_tokens=8192)
    client.last_prompt_tokens = 8000
    client.last_completion_tokens = 200
    client.last_reasoning_chars = 5000
    msg = client._reasoning_exhausted_error(1024)
    assert "context_tokens" in msg
    assert "8,192" in msg
    assert "8,000" in msg      # prompt tokens, formatted
    assert "200" in msg        # completion tokens
    assert "n_ctx" in msg
    assert "16,384" in msg
    assert "max_tokens_answer alone cannot fix" in msg


def test_reasoning_exhausted_error_keeps_budget_message_when_below_window():
    # Prompt + completion is far under the window: this was a reply-budget
    # runaway, not a window exhaustion, so the context_tokens advice must not
    # appear.
    client = _client(context_tokens=32768)
    client.last_prompt_tokens = 1000
    client.last_completion_tokens = 500
    client.last_reasoning_chars = 5000
    msg = client._reasoning_exhausted_error(1024)
    assert "max_tokens_answer" in msg
    assert "disable_thinking" in msg
    assert "context_tokens" not in msg


def test_reasoning_exhausted_error_requires_positive_context_window():
    # context_tokens == 0 (unknown window) must not trip the window branch.
    client = _client(context_tokens=0)
    client.last_prompt_tokens = 8000
    client.last_completion_tokens = 200
    client.last_reasoning_chars = 5000
    msg = client._reasoning_exhausted_error(1024)
    assert "context_tokens" not in msg
    assert "max_tokens_answer" in msg


def test_inkling_and_tailscale_lan_thinking_off_fields():
    from pedacito.llm.client import (
        _always_thinks,
        _supports_reasoning_effort,
        effort_transport_fields,
        thinking_off_fields,
    )
    cfg = _cfg(
        base_url="http://100.107.251.107:11434/v1",
        provider="lemonade",
        model="Inkling-2-Mini-GGUF-IQ4_NL",
    )
    assert _always_thinks(cfg.model.lower()) is True
    assert _supports_reasoning_effort(cfg) is True
    kwargs, top = thinking_off_fields(cfg)
    assert kwargs == {"reasoning_effort": "low"}
    assert top == {}
    eff_kwargs, eff_top = effort_transport_fields(cfg, "low")
    assert eff_top.get("reasoning_effort") == "low"
    assert eff_kwargs.get("reasoning_effort") == "low"


def test_tailscale_lan_local_server_fits_reply_budget_to_context_window(monkeypatch):
    """A Tailscale/LAN self-hosted server (100.64.0.0/10) must fit max_tokens
    to context_tokens just like localhost, never skipped as a cloud endpoint."""
    cfg = _cfg(
        base_url="http://100.107.251.107:11434/v1",
        provider="lemonade",
        model="Qwen4-35B-A3B-GGUF-UD-IQ4_NL",
        context_tokens=4096,
    )
    client = LLMClient(cfg)
    seen_max: list[int] = []

    def fake_chat_once(messages, max_tokens, *args, **kwargs):
        seen_max.append(max_tokens)
        return "ok"

    monkeypatch.setattr(client, "_chat_once", fake_chat_once)
    # ~2000 tokens of prompt inside a 4096 window with max_tokens=12000 asked:
    msgs = [{"role": "user", "content": "word " * 1400}]
    assert client.chat(msgs, max_tokens=12000) == "ok"
    assert seen_max and seen_max[0] < 4096 and seen_max[0] >= 256
