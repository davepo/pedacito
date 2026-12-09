"""Backwards-compatible facade for the modular LLM client.

WP-8204b: the documented public contract of this facade is ``__all__`` below;
``tests/test_shim_contracts_v082.py`` enforces it. Private ``_`` re-exports,
stdlib seams (``time``, ``random``) and the submodule attributes (``client``,
``errors``, ``tokens``, ``streaming``, ``caching``, ``routing``) remain
importable for backwards compatibility but are not part of the flat public
contract. ``requests`` is public and resolved lazily through the module
``__getattr__`` so a plain ``import pedacito.llm`` never loads it.
"""
import base64 as base64
import json as json
import os as os
import random as random
import re as re
import sys as sys
import threading as threading
import time as time
import uuid as uuid
from dataclasses import dataclass as dataclass
from dataclasses import field as field
from datetime import datetime as datetime
from datetime import timezone as timezone
from email.utils import parsedate_to_datetime as parsedate_to_datetime
from pathlib import Path as Path
from urllib.parse import quote as quote
from urllib.parse import urlparse as urlparse
from .. import security as security_mod  # noqa: F401
from . import client as _client
from . import errors as _errors
from . import tokens as _tokens
from . import streaming as _streaming
from . import caching as _caching
from . import routing as _routing

BudgetExceeded = _errors.BudgetExceeded
BudgetExhausted = _errors.BudgetExhausted
CHARS_PER_TOKEN = _tokens.CHARS_PER_TOKEN
CONNECT_HELP = _client.CONNECT_HELP
CallTiming = _streaming.CallTiming
CancelledError = _errors.CancelledError
CircuitOpenError = _errors.CircuitOpenError
ContextOverflowError = _errors.ContextOverflowError
IMAGE_TOKENS_ESTIMATE = _tokens.IMAGE_TOKENS_ESTIMATE
LLMClient = _client.LLMClient
LLMError = _errors.LLMError
LOAD_HELP = _client.LOAD_HELP
MESSAGE_OVERHEAD_TOKENS = _tokens.MESSAGE_OVERHEAD_TOKENS
ModelLoadError = _errors.ModelLoadError
RetryPolicy = _streaming.RetryPolicy
RunCancelledError = _errors.RunCancelledError
SecretConfirmationRequired = _errors.SecretConfirmationRequired
TemplateError = _errors.TemplateError
_ACCEL_CACHE_KEY = _caching._ACCEL_CACHE_KEY
_ACCEL_CAPS = _caching._ACCEL_CAPS
_ACCEL_CAPS_LOCK = _caching._ACCEL_CAPS_LOCK
_ACCEL_LOOKUP_KEY = _caching._ACCEL_LOOKUP_KEY
_BRACKET_THINK_CLOSE_RE = _tokens._BRACKET_THINK_CLOSE_RE
_BRACKET_THINK_PAIR_RE = _tokens._BRACKET_THINK_PAIR_RE
_BRACKET_THINK_UNCLOSED_RE = _tokens._BRACKET_THINK_UNCLOSED_RE
_CONTEXT_OVERFLOW_RE = _client._CONTEXT_OVERFLOW_RE
_GEMMA_ROLE_RE = _tokens._GEMMA_ROLE_RE
_GEMMA_THOUGHT_OPEN_RE = _tokens._GEMMA_THOUGHT_OPEN_RE
_GEMMA_THOUGHT_RE = _tokens._GEMMA_THOUGHT_RE
_GEMMA_TOKEN_RE = _tokens._GEMMA_TOKEN_RE
_GIB = _client._GIB
_HARMONY_CHANNEL_RE = _tokens._HARMONY_CHANNEL_RE
_HARMONY_TOKEN_RE = _tokens._HARMONY_TOKEN_RE
_HOSTED_SAMPLING_KEYS = _client._HOSTED_SAMPLING_KEYS
_JSON_CAPS = _caching._JSON_CAPS
_JSON_CAPS_LOCK = _caching._JSON_CAPS_LOCK
_LOADING = _client._LOADING
_LOAD_FAILED = _client._LOAD_FAILED
_LOCAL_THINKING_OFF = _client._LOCAL_THINKING_OFF
_MAX_RATE_LIMIT_RETRIES = _client._MAX_RATE_LIMIT_RETRIES
_MAX_STREAM_DUP_BLOCKS = _streaming._MAX_STREAM_DUP_BLOCKS
_MAX_STREAM_TOOL_OPENS = _streaming._MAX_STREAM_TOOL_OPENS
_MODE_CACHE_TTL = _caching._MODE_CACHE_TTL
_NATIVE_TOOL_OPEN_RE = _streaming._NATIVE_TOOL_OPEN_RE
_OOM_MARKERS = _client._OOM_MARKERS
_PROBE_SCHEMA = _tokens._PROBE_SCHEMA
_PROTECTED_SAMPLER_KEYS = _client._PROTECTED_SAMPLER_KEYS
_REAL_POST = _client._REAL_POST
_REAL_SLEEP = _client._REAL_SLEEP
_REASONING_MESSAGE_KEYS = _tokens._REASONING_MESSAGE_KEYS
_SEED_REFLECT_CLOSE_RE = _tokens._SEED_REFLECT_CLOSE_RE
_SEED_REFLECT_PAIR_RE = _tokens._SEED_REFLECT_PAIR_RE
_SEED_THINK_PAIR_RE = _tokens._SEED_THINK_PAIR_RE
_SEED_THINK_UNCLOSED_RE = _tokens._SEED_THINK_UNCLOSED_RE
_STRAY_THINK_CLOSE_RE = _tokens._STRAY_THINK_CLOSE_RE
_STREAM_BLOCK_DONE_RE = _streaming._STREAM_BLOCK_DONE_RE
_STREAM_BLOCK_MIN_CHARS = _streaming._STREAM_BLOCK_MIN_CHARS
_STREAM_BLOCK_WINDOW = _streaming._STREAM_BLOCK_WINDOW
_STREAM_LIVE_BUFFER = _streaming._STREAM_LIVE_BUFFER
_STREAM_REPEAT_CHECK_CHARS = _streaming._STREAM_REPEAT_CHECK_CHARS
_STREAM_REPEAT_MIN_CYCLE = _streaming._STREAM_REPEAT_MIN_CYCLE
_STREAM_REPEAT_MIN_TIMES = _streaming._STREAM_REPEAT_MIN_TIMES
_STREAM_REPEAT_WINDOW = _streaming._STREAM_REPEAT_WINDOW
_STREAM_THINK_CLOSE = _streaming._STREAM_THINK_CLOSE
_STREAM_THINK_CLOSE_RE = _streaming._STREAM_THINK_CLOSE_RE
_STREAM_THINK_MAX_TAG = _streaming._STREAM_THINK_MAX_TAG
_STREAM_THINK_OPEN = _streaming._STREAM_THINK_OPEN
_STREAM_THINK_OPEN_RE = _streaming._STREAM_THINK_OPEN_RE
_STREAM_THINK_TAGS = _streaming._STREAM_THINK_TAGS
_StreamLoopGuard = _streaming._StreamLoopGuard
_StreamThinkSplitter = _streaming._StreamThinkSplitter
_TEMPLATE_HINTS = _client._TEMPLATE_HINTS
_THINK_PAIR_RE = _tokens._THINK_PAIR_RE
_THINK_UNCLOSED_RE = _tokens._THINK_UNCLOSED_RE
_TOKENIZER_SAMPLE = _tokens._TOKENIZER_SAMPLE
_TOOL_CALL_BLOCK_RE = _tokens._TOOL_CALL_BLOCK_RE
_TOOL_CALL_SENTINEL_RE = _tokens._TOOL_CALL_SENTINEL_RE
_TOOL_CALL_UNCLOSED_RE = _tokens._TOOL_CALL_UNCLOSED_RE
_Transient = _errors._Transient
_VISION_UNSUPPORTED_HINTS = _client._VISION_UNSUPPORTED_HINTS
_accel_cap_key = _caching._accel_cap_key
_accel_caps = _caching._accel_caps
_always_thinks = _client._always_thinks
_api_key = _routing._api_key
_append_message_text = _client._append_message_text
_close = _client._close
_content_parts = _tokens._content_parts
_content_plain_text = _tokens._content_plain_text
_cut_field = _tokens._cut_field
_deny_accel_cap = _caching._deny_accel_cap
_deny_json_cap = _caching._deny_json_cap
_estimate_content = _tokens._estimate_content
_has = _client._has
_host_name = _client._host_name
_hosted_sampling = _client._hosted_sampling
_hosted_thinking_off = _client._hosted_thinking_off
_is_deepseek = _client._is_deepseek
_is_effort_model = _client._is_effort_model
_is_gemma_reasoning = _client._is_gemma_reasoning
_is_glm_reasoning = _client._is_glm_reasoning
_is_gpt_oss = _client._is_gpt_oss
_is_granite_reasoning = _client._is_granite_reasoning
_is_kimi = _client._is_kimi
_is_kimi_reasoning = _client._is_kimi_reasoning
_is_liquid_reasoning = _client._is_liquid_reasoning
_is_local_moe = _routing._is_local_moe
_is_local_server = _routing._is_local_server
_is_magistral = _client._is_magistral
_is_nanbeige = _client._is_nanbeige
_is_qwen_soft = _client._is_qwen_soft
_is_remote = _routing._is_remote
_is_seed_oss = _client._is_seed_oss
_json_cap_key = _caching._json_cap_key
_json_caps = _caching._json_caps
_last_key_cut = _tokens._last_key_cut
_load_mode_cache = _caching._load_mode_cache
_local_thinking_off = _client._local_thinking_off
_merge_content = _tokens._merge_content
_mode_cache_key = _caching._mode_cache_key
_model_name = _client._model_name
_omit_hosted_temp = _client._omit_hosted_temp
_oom_hint = _client._oom_hint
_positive_int = _client._positive_int
_reasoning_payload_texts = _tokens._reasoning_payload_texts
_reasoning_text = _tokens._reasoning_text
_repeat_run = _streaming._repeat_run
_retry_after = _streaming._retry_after
_save_mode_cache = _caching._save_mode_cache
_schema_example = _tokens._schema_example
_server_root = _routing._server_root
_strip_gemma4 = _tokens._strip_gemma4
_strip_harmony = _tokens._strip_harmony
_strip_reasoning_payload = _tokens._strip_reasoning_payload
_supports_reasoning_effort = _client._supports_reasoning_effort
EFFORT_LEVELS = _client.EFFORT_LEVELS
EFFORT_ORDER = _client.EFFORT_ORDER
parse_model_effort = _client.parse_model_effort
resolve_effective_effort = _client.resolve_effective_effort
effort_transport_fields = _client.effort_transport_fields
_tool_call_arguments = _tokens._tool_call_arguments
_usage_tokens = _client._usage_tokens
dedupe_stream_chunks = _streaming.dedupe_stream_chunks
estimate_messages = _tokens.estimate_messages
estimate_tokens = _tokens.estimate_tokens
extract_content = _tokens.extract_content
fold_system = _tokens.fold_system
is_external_provider = _routing.is_external_provider
merge_consecutive = _tokens.merge_consecutive
one_shot_completion = _client.one_shot_completion
parse_retry_after = _streaming.parse_retry_after
repair_truncated_json = _tokens.repair_truncated_json
runtime_capability_evidence = _caching.runtime_capability_evidence
schema_example_with = _tokens.schema_example_with
strip_reasoning = _tokens.strip_reasoning
thinking_off_fields = _client.thinking_off_fields
thinking_suffix_for = _client.thinking_suffix_for
timing_record = _streaming.timing_record
unload_model = _client.unload_model
ThinkingWirePayload = _client.ThinkingWirePayload
build_thinking_wire = _client.build_thinking_wire
build_thinking_wire_for_cfg = _client.build_thinking_wire_for_cfg
resolve_requested_thinking_level = _client.resolve_requested_thinking_level
strip_unsupported_thinking_fields = _client.strip_unsupported_thinking_fields
thinking_level_is_set = _client.thinking_level_is_set

# WP-8204b: documented public contract (see module docstring). Private
# compatibility re-exports above stay importable but are excluded from __all__.
__all__ = [
    # errors
    "BudgetExceeded",
    "BudgetExhausted",
    "CancelledError",
    "CircuitOpenError",
    "ContextOverflowError",
    "LLMError",
    "ModelLoadError",
    "RunCancelledError",
    "SecretConfirmationRequired",
    "TemplateError",
    # client
    "CONNECT_HELP",
    "LLMClient",
    "LOAD_HELP",
    "one_shot_completion",
    "unload_model",
    # token estimation and content helpers
    "CHARS_PER_TOKEN",
    "IMAGE_TOKENS_ESTIMATE",
    "MESSAGE_OVERHEAD_TOKENS",
    "estimate_messages",
    "estimate_tokens",
    "extract_content",
    "fold_system",
    "merge_consecutive",
    "repair_truncated_json",
    "schema_example_with",
    "strip_reasoning",
    # streaming
    "CallTiming",
    "RetryPolicy",
    "dedupe_stream_chunks",
    "parse_retry_after",
    "timing_record",
    # routing, capabilities and reasoning effort
    "EFFORT_LEVELS",
    "EFFORT_ORDER",
    "effort_transport_fields",
    "is_external_provider",
    "parse_model_effort",
    "resolve_effective_effort",
    "runtime_capability_evidence",
    "thinking_off_fields",
    "thinking_suffix_for",
    # WP-8602a: cross-server / cross-provider thinking wire adapters
    "ThinkingWirePayload",
    "build_thinking_wire",
    "build_thinking_wire_for_cfg",
    "resolve_requested_thinking_level",
    "strip_unsupported_thinking_fields",
    "thinking_level_is_set",
    # public lazy seam, resolved by the module __getattr__ below (PEP 562)
    "requests",  # noqa: F822 -- lazy attribute, not a module-level binding
]


def __getattr__(name: str):
    """Resolve `requests` lazily so `import pedacito.llm` never loads the
    `requests` package. `monkeypatch.setattr(llm, "requests", ...)` still
    works: setattr writes into the module dict, which wins over this lookup
    (and `routing._LiveRequests` reads the live `llm.requests` first)."""
    if name == "requests":
        import requests as _requests
        return _requests
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
