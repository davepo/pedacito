from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito.context_manager import ContextManager
from pedacito import fold
from pedacito import config as config_mod


def _messages(turns=0):
    out = [
        {"role": "system", "content": "stable system prompt"},
        {"role": "user", "content": "stable map and task"},
    ]
    for index in range(turns):
        out.extend([
            {"role": "assistant", "content":
             '{"action":"read","file":"src/module.py"}'},
            {"role": "user", "content":
             f"RESULT:\nlookup {index}: " + ("source detail " * 80)},
        ])
    return out


def test_prefix_hash_and_50_turn_compaction_preserve_cache_prefix():
    cfg = SimpleNamespace(context_compaction_ratio=0.78, fold_tail_steps=4)
    manager = ContextManager(cfg, provider_kind="openai")
    messages = _messages()
    expected = manager.prefix_hash(messages)
    prefix_hits = 0
    compacted_turns = 0

    for turn in range(50):
        messages.extend([
            {"role": "assistant", "content":
             f'{{"action":"read","file":"src/file_{turn}.py"}}'},
            {"role": "user", "content":
             f"RESULT:\nturn {turn}: " + ("repeated result text " * 60)},
        ])
        result = manager.compact(
            messages, mode="fold_middle", keep_pairs=4, max_chars=1000)
        assert result.prefix_hash_before == expected
        assert result.prefix_hash_after == expected
        assert result.prefix_preserved
        compacted_turns += int(result.compacted)
        prefix_hits += int(manager.prefix_hash(messages) == expected)
        manager.record_cache_metrics({
            "prompt_tokens": 1000,
            "prompt_tokens_details": {"cached_tokens": 900},
        })

    assert compacted_turns >= 40
    assert prefix_hits / 50 >= 0.85
    metrics = manager.record_cache_metrics({
        "prompt_tokens": 1000, "cached_tokens": 900,
    })
    assert metrics["cache_hit_ratio"] >= 0.85
    assert metrics["cache_hit_tokens"] == 45900.0
    assert fold.STATE_HEAD in "\n".join(
        str(message.get("content") or "") for message in messages)


def test_should_compact_uses_configured_pressure_ratio():
    manager = ContextManager(SimpleNamespace(context_compaction_ratio=0.5))
    messages = [{"role": "user", "content": "x" * 250}]
    assert manager.should_compact(messages, window_tokens=100)
    assert not manager.should_compact(messages, window_tokens=100,
                                      pressure_ratio=0.9)


def test_anthropic_breakpoints_are_bounded_and_do_not_mutate_messages():
    messages = _messages(12)
    original = [dict(message) for message in messages]
    tagged = ContextManager(SimpleNamespace(), provider_kind="anthropic") \
        .apply_cache_breakpoints(messages, ttl="1h")
    indices = [i for i, message in enumerate(tagged)
               if "cache_control" in message]
    assert 1 <= len(indices) <= 4
    assert tagged[indices[0]]["cache_control"]["ttl"] == "1h"
    assert messages == original
    assert all("cache_control" not in message for message in messages)


def test_openai_prompt_cache_key_is_stable_for_the_same_prefix():
    manager = ContextManager(SimpleNamespace(project_root=Path("project")),
                             provider_kind="openai")
    messages = _messages(2)
    first = manager.apply_cache_breakpoints(messages, provider="openai")
    second = manager.apply_cache_breakpoints(messages, provider="openai")
    key = first[0]["_pedacito_cache"]["prompt_cache_key"]
    assert key == second[0]["_pedacito_cache"]["prompt_cache_key"]
    assert len(key) == 64
    assert "_pedacito_cache" not in messages[0]


def test_gemini_prefix_tags_and_local_cache_prompt_keep_bodies_unchanged():
    messages = _messages(1)
    original = [dict(message) for message in messages]
    gemini = ContextManager(SimpleNamespace(), provider_kind="gemini") \
        .apply_cache_breakpoints(messages)
    assert gemini[0]["_pedacito_cache"]["prefix_segment"]
    assert gemini[1]["_pedacito_cache"]["segment_index"] == 1

    local = ContextManager(SimpleNamespace(), provider_kind="ollama") \
        .apply_cache_breakpoints(messages)
    assert local[0]["_pedacito_cache"]["cache_prompt"] is True
    assert local[0]["content"] == original[0]["content"]
    assert messages == original


def test_compaction_result_has_complete_accounting_and_noop_strategy():
    manager = ContextManager(SimpleNamespace())
    messages = _messages(2)
    result = manager.compact(messages, mode="none")
    assert not result.compacted
    assert result.strategy == "none"
    assert result.messages_before == result.messages_after == len(messages)
    assert result.tokens_before == result.tokens_after
    assert result.tokens_reclaimed == 0
    assert result.prefix_preserved
    assert isinstance(result.cache_breakpoints, tuple)


def test_new_config_defaults_and_worker_bounds():
    cfg = config_mod.Config()
    assert cfg.max_read_batch_workers == 4
    assert cfg.context_compaction_ratio == 0.78
    assert config_mod._coerce("max_read_batch_workers", 0) == 1
    assert config_mod._coerce("max_read_batch_workers", 12) == 8
    assert config_mod._coerce("context_compaction_ratio", 0.5) == 0.5
    with pytest.raises(config_mod.ConfigError):
        config_mod._coerce("context_compaction_ratio", 0)
