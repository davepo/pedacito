"""Configuration: the Config dataclass, TOML loading, and profile resolution.

    from .config import load

    cfg = load(root=project_root, explicit=None, profile="qwen")

Settings come from TOML files. `[universal]`, `[indexing]` and `[agent]` hold
shared defaults; `[profiles.NAME]` holds server/model-specific keys, and
`[profiles.default]` is the fallback when no profile is named. Precedence,
lowest to highest:

    1. built-in defaults
    2. the user config file
         Linux/macOS: ~/.config/pedacito/config.toml
         Windows:     %APPDATA%\\pedacito\\config.toml
    3. <project>/.pedacito.toml           per-project overrides
    4. --config FILE                      an explicit file
    5. [profiles.NAME] from any of those, selected with --profile NAME
    6. PEDACITO_<KEY> environment variables
    7. command-line flags

Unknown keys are reported rather than ignored.

WP-5001A split the former single-module `pedacito/config.py` into this package
(paths, schema, endpoints, budgets, loader, templates). This `__init__` is a
100% backwards-compatible re-export shim: every public and private name the
old module exposed is still importable from `pedacito.config`, and the
submodules resolve monkeypatchable collaborators through this package at call
time so `monkeypatch.setattr(config, "USER_CONFIG", ...)` keeps working.

WP-8204b: the documented public contract of this package is `__all__` (at the
bottom of this module), enforced by `tests/test_shim_contracts_v082.py`.
Private `_` re-exports and stdlib imports remain importable for backwards
compatibility but are not part of the public contract; the same holds for the
submodule attributes (`paths`, `schema`, `endpoints`, `budgets`, `loader`,
`templates`).
"""

# ruff: noqa: F401

from __future__ import annotations

import difflib
import inspect
import ipaddress
import json
import os
import re
import sys
import textwrap
import tomllib
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from urllib.parse import urlparse

from .. import kvcache as kv_cache_mod
from ..discovery import discover_servers

# --- paths ------------------------------------------------------------------
from .paths import (
    PROJECT_CONFIG_NAMES,
    PROJECT_STATE_CONFIG,
    USER_CONFIG,
    USER_STATE_DIR,
    USER_THEMES,
    _is_windows,
    _user_config_dir,
    _user_state_dir,
    find_project_config,
    is_project_config_path,
    user_config_dir,
    xdg_shadow_note,
)

# --- schema -----------------------------------------------------------------
from .schema import (
    _ALIASES,
    _ENUM_EMPTY_OK,
    _ENUM_FIELDS,
    _FIELDS,
    _JSON_MODE_ALIASES,
    _KV_QUANT_BITS,
    _KV_QUANT_SHORT,
    _NONE_WORDS,
    _OPTIONAL_TYPES,
    _RUNTIME_ONLY_FIELDS,
    _SAFE_MODE_FORCED,
    _SECTIONS,
    _SPECIALTY_SLUG_RE,
    _TABLE_FIELDS,
    _TUPLE_FIELDS,
    _canonical,
    _normalise_kv_quant,
    CAPABILITY_PRESETS,
    CAPABILITY_PRESET_ALIASES,
    CAPABILITY_PRESET_DEFAULT,
    CAPABILITY_PRESET_FIELDS,
    CAPABILITY_PRESET_IDS,
    EXEC_FIELDS,
    NOTIFY_EVENTS,
    PRESETS,
    PRESET_TIERS,
    PROFILE_EXTRA_FIELDS,
    PROFILE_SECTION,
    RETIRED_FIELDS,
    RUNTIME_ONLY_FIELDS,
    SANDBOX_MODES,
    SPECIALTIES,
    Config,
    ConfigError,
    USER_ONLY_FIELDS,
    apply_safe_mode,
    atomic_edits_enabled,
    capability_preset_dicts,
    capability_preset_fields,
    capability_preset_state,
    detect_capability_preset,
    get_capability_preset,
    is_placeholder_model,
    is_placeholder_profile,
    normalize_capability_preset,
    normalize_specialty,
)

# --- endpoints --------------------------------------------------------------
from .endpoints import (
    _LAN_V4_NETS,
    _LAN_V6_NETS,
    _LOCAL_HOSTS,
    _LOCAL_MOE_PATTERNS,
    _LOCAL_PROVIDER_COMPACT,
    _LOCAL_PROVIDER_LABELS,
    _PRICE_FIELDS,
    _SPARSE_MOE_PATTERNS,
    _cfg_get,
    _endpoint_is_local,
    _guess_tier,
    _hostname,
    _local_moe_texts,
    EXECUTION_PROFILES,
    LOCAL_MOE_MAX_TOKENS,
    LOCAL_MOE_MAX_TOKENS_COMPLEX,
    LOCAL_MOE_PROVIDERS,
    LOCAL_MOE_TIMEOUT,
    capability_profile,
    classify_model,
    cost_blind_warning,
    detect_local_moe,
    effective_creative_temperature,
    effective_tier,
    execution_profile,
    fill_default_prices,
    is_hosted,
    is_local_moe,
    is_sparse_moe,
    kv_quant_bits,
    local_moe,
    local_moe_output_budget,
    model_profile,
)

# --- budgets ----------------------------------------------------------------
from .budgets import (
    CONTEXT_CLAMP_RATIO,
    EXECUTION_MODES,
    LoopDecision,
    _GIB,
    _is_explicit_limit,
    apply_local_moe_defaults,
    auto_fit,
    budget_warnings,
    clamp_context_to_hardware,
    hardware_context_estimate,
    hardware_context_tokens,
    missing_hardware,
    oversized_context_pin,
    resolve_execution_mode,
    select_execution_loop,
)

# --- loader -----------------------------------------------------------------
from .loader import (
    TRUST_FILE,
    _apply_preset,
    _coerce,
    _drop_untrusted,
    _drop_user_only,
    _file_digest,
    _flatten,
    _parse_env,
    _read,
    _read_utf8_toml,
    _trust_path,
    _user_only_warned,
    _warned_untrusted,
    add_project_shell_pattern,
    is_trusted,
    load,
    trust_project,
    validate_utf8_toml,
)

# --- templates --------------------------------------------------------------
from .templates import (
    REFERENCE_ANNOTATION_HEADER,
    REFERENCE_TEMPLATE,
    TEMPLATE,
    _EXTRA_FIELD_HELP,
    _PROFILE_FIELD_EXCLUDE,
    _PROJECT_HEADER,
    _USER_SCOPE_KEYS,
    _ask,
    _config_field_help,
    _is_exec_line,
    _profile_override_comments,
    _reference_setting_annotations,
    _toml_literal,
    interactive_setup,
    project_template,
    write_template,
)

# WP-8204b: documented public contract. Private compatibility re-exports above
# stay importable but are intentionally excluded from __all__.
__all__ = [
    # paths
    "PROJECT_CONFIG_NAMES",
    "PROJECT_STATE_CONFIG",
    "USER_CONFIG",
    "USER_STATE_DIR",
    "USER_THEMES",
    "find_project_config",
    "is_project_config_path",
    "user_config_dir",
    "xdg_shadow_note",
    # schema
    "CAPABILITY_PRESETS",
    "CAPABILITY_PRESET_ALIASES",
    "CAPABILITY_PRESET_DEFAULT",
    "CAPABILITY_PRESET_FIELDS",
    "CAPABILITY_PRESET_IDS",
    "EXEC_FIELDS",
    "NOTIFY_EVENTS",
    "PRESETS",
    "PRESET_TIERS",
    "PROFILE_EXTRA_FIELDS",
    "PROFILE_SECTION",
    "RETIRED_FIELDS",
    "RUNTIME_ONLY_FIELDS",
    "SANDBOX_MODES",
    "SPECIALTIES",
    "Config",
    "ConfigError",
    "USER_ONLY_FIELDS",
    "apply_safe_mode",
    "atomic_edits_enabled",
    "capability_preset_dicts",
    "capability_preset_fields",
    "capability_preset_state",
    "detect_capability_preset",
    "is_placeholder_model",
    "is_placeholder_profile",
    "get_capability_preset",
    "normalize_capability_preset",
    "normalize_specialty",
    # endpoints
    "EXECUTION_PROFILES",
    "LOCAL_MOE_MAX_TOKENS",
    "LOCAL_MOE_MAX_TOKENS_COMPLEX",
    "LOCAL_MOE_PROVIDERS",
    "LOCAL_MOE_TIMEOUT",
    "capability_profile",
    "classify_model",
    "cost_blind_warning",
    "detect_local_moe",
    "effective_creative_temperature",
    "effective_tier",
    "execution_profile",
    "fill_default_prices",
    "is_hosted",
    "is_local_moe",
    "is_sparse_moe",
    "kv_quant_bits",
    "local_moe",
    "local_moe_output_budget",
    "model_profile",
    # budgets
    "EXECUTION_MODES",
    "LoopDecision",
    "apply_local_moe_defaults",
    "auto_fit",
    "budget_warnings",
    "clamp_context_to_hardware",
    "hardware_context_estimate",
    "hardware_context_tokens",
    "missing_hardware",
    "oversized_context_pin",
    "resolve_execution_mode",
    "select_execution_loop",
    # loader
    "TRUST_FILE",
    "add_project_shell_pattern",
    "is_trusted",
    "load",
    "trust_project",
    "validate_utf8_toml",
    # templates
    "REFERENCE_ANNOTATION_HEADER",
    "REFERENCE_TEMPLATE",
    "TEMPLATE",
    "interactive_setup",
    "project_template",
    "write_template",
    # discovery re-export
    "discover_servers",
]
