"""WP-8202b: behavior-preserving decomposition of ``pedacito.llm.client``.

The 5.6k-line monolith was split into ``pedacito.llm.diagnostics`` (the
module-level reasoning/thinking/effort, wire-param sanitization, retry/backoff
classification and telemetry-normalization helpers) and
``pedacito.llm.transports.*`` (per-provider request/stream/consume mixins that
``LLMClient`` composes). This module pins the invariants of that split:

1. every new module imports in a fresh process (zero circular imports);
2. no transport module imports ``pedacito.llm.client`` (the graph stays
   acyclic — ``client.py`` is the only assembler);
3. ``LLMClient`` keeps its full public API after the mixin refactor;
4. every symbol previously importable from ``pedacito.llm.client`` is still
   importable from there and resolves to the same object the ``pedacito.llm``
   facade re-exports.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

import pedacito.llm as llm_mod
from pedacito.llm import LLMClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
LLM_DIR = ROOT / "pedacito" / "llm"


def _fresh(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
# 1. module isolation & zero circular imports
# --------------------------------------------------------------------------- #
MODULES = (
    "pedacito.llm.diagnostics",
    "pedacito.llm.transports",
    "pedacito.llm.transports.http",
    "pedacito.llm.transports.base",
    "pedacito.llm.transports.openai_compat",
    "pedacito.llm.transports.anthropic",
    "pedacito.llm.transports.gemini",
    "pedacito.llm.transports.responses",
    "pedacito.llm.transports.local",
    "pedacito.llm.client",
)


def test_every_module_imports_in_a_fresh_process():
    for module in MODULES:
        result = _fresh(f"import {module}")
        assert result.returncode == 0, f"{module}: {result.stderr}"


def test_llm_package_still_imports_together_without_cycles():
    result = _fresh(
        "import importlib; "
        "[importlib.import_module(n) for n in "
        "('pedacito.llm.diagnostics', 'pedacito.llm.transports', "
        "'pedacito.llm.transports.openai_compat', 'pedacito.llm.client', "
        "'pedacito.llm')]"
    )
    assert result.returncode == 0, result.stderr


def test_no_transport_module_imports_client():
    """``client.py`` is the only assembler: nothing under ``transports/`` (nor
    ``diagnostics.py``) may import ``pedacito.llm.client`` at module scope."""
    sources = [LLM_DIR / "diagnostics.py"]
    sources += sorted((LLM_DIR / "transports").glob("*.py"))
    for source in sources:
        for line in source.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            assert not stripped.startswith("from .client import"), (source, line)
            assert not stripped.startswith("from ..client import"), (source, line)
            assert not stripped.startswith("from ...client import"), (source, line)
            assert not stripped.startswith("import pedacito.llm.client"), (source, line)


def test_transport_mixins_are_composed_into_llmclient():
    from pedacito.llm.transports import (
        _AnthropicTransportMixin,
        _BaseTransportMixin,
        _GeminiTransportMixin,
        _HttpTransportMixin,
        _LocalTransportMixin,
        _OpenAICompatMixin,
        _OpenAIResponsesTransportMixin,
    )

    mro_names = [m.__name__ for m in LLMClient.__mro__]
    for mixin in (
        _HttpTransportMixin,
        _BaseTransportMixin,
        _OpenAICompatMixin,
        _AnthropicTransportMixin,
        _GeminiTransportMixin,
        _OpenAIResponsesTransportMixin,
        _LocalTransportMixin,
    ):
        assert mixin.__name__ in mro_names, mixin.__name__


# --------------------------------------------------------------------------- #
# 2. LLMClient public API parity
# --------------------------------------------------------------------------- #
PUBLIC_METHODS = {
    "chat",
    "chat_json",
    "complete_once",
    "check",
    "warmup",
    "calibrate_tokenizer",
    "model_info",
    "loaded_models",
    "embed",
    "vision",
    "close",
    "cancel",
    "set_cancel_event",
    "timing_record",
    "telemetry",
    "provider_label",
    "idempotency_key",
    "stream_resume_supported",
    "stream_state",
    "temperature",
    "cache_ttl_status",
    "subagent_cost_usd",
    "doctor_prompt_cache",
    "probe_json_modes",
    "estimate_tokens",
}

PUBLIC_PROPERTIES = {
    "context_tokens",
    "context_utilization_pct",
    "avg_tok_per_s",
}


def test_llmclient_public_methods_present():
    missing = {name for name in PUBLIC_METHODS if not hasattr(LLMClient, name)}
    assert not missing, f"missing public methods: {sorted(missing)}"


def test_llmclient_public_properties_present():
    for name in PUBLIC_PROPERTIES:
        assert isinstance(getattr(LLMClient, name), property), name


# --------------------------------------------------------------------------- #
# 3. backwards-compatible re-exports from pedacito.llm.client
# --------------------------------------------------------------------------- #
# Every symbol the `pedacito.llm` facade reads off `_client` must still resolve
# from `pedacito.llm.client`, and must be the same object.
REEXPORTED = (
    "CONNECT_HELP",
    "LOAD_HELP",
    "EFFORT_LEVELS",
    "EFFORT_ORDER",
    "_CONTEXT_OVERFLOW_RE",
    "_GIB",
    "_HOSTED_SAMPLING_KEYS",
    "_LOADING",
    "_LOAD_FAILED",
    "_LOCAL_THINKING_OFF",
    "_MAX_RATE_LIMIT_RETRIES",
    "_OOM_MARKERS",
    "_PROTECTED_SAMPLER_KEYS",
    "_REAL_POST",
    "_REAL_SLEEP",
    "_TEMPLATE_HINTS",
    "_VISION_UNSUPPORTED_HINTS",
    "_always_thinks",
    "_append_message_text",
    "_close",
    "_has",
    "_host_name",
    "_hosted_sampling",
    "_hosted_thinking_off",
    "_is_deepseek",
    "_is_effort_model",
    "_is_gemma_reasoning",
    "_is_glm_reasoning",
    "_is_gpt_oss",
    "_is_granite_reasoning",
    "_is_kimi",
    "_is_kimi_reasoning",
    "_is_liquid_reasoning",
    "_is_magistral",
    "_is_nanbeige",
    "_is_qwen_soft",
    "_is_seed_oss",
    "_local_thinking_off",
    "_model_name",
    "_omit_hosted_temp",
    "_oom_hint",
    "_positive_int",
    "_supports_reasoning_effort",
    "_usage_tokens",
    "parse_model_effort",
    "resolve_effective_effort",
    "effort_transport_fields",
    "one_shot_completion",
    "thinking_off_fields",
    "thinking_suffix_for",
    "unload_model",
)


def test_client_reexports_match_llm_facade():
    import pedacito.llm.client as client

    for name in REEXPORTED:
        assert hasattr(client, name), f"client.{name} missing"
        assert getattr(client, name) is getattr(llm_mod, name), name


def test_client_reexports_diagnostics_helpers():
    import pedacito.llm.client as client
    import pedacito.llm.diagnostics as diagnostics

    for name in (
        "resolve_effective_effort",
        "parse_model_effort",
        "effort_transport_fields",
        "thinking_off_fields",
        "_always_thinks",
        "_positive_int",
        "_usage_tokens",
        "unload_model",
    ):
        assert getattr(client, name) is getattr(diagnostics, name), name
