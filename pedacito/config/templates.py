"""Starter/reference templates and the interactive setup wizard.

Split out of the single-module `pedacito.config` in WP-5001A. Every name is
re-exported from `pedacito.config`, so existing imports keep working.
"""

from __future__ import annotations

import inspect
import json
import re
import sys
import textwrap
from dataclasses import MISSING
from pathlib import Path

from . import endpoints as _endpoints
from .paths import is_project_config_path
from .schema import (
    _FIELDS,
    _OPTIONAL_TYPES,
    Config,
    ConfigError,
    EXEC_FIELDS,
    PRESETS,
    PRESET_TIERS,
)


def _live_config():
    """The `pedacito.config` package, resolved lazily for monkeypatch parity."""
    import pedacito.config as _cfg_pkg
    return _cfg_pkg


def _toml_literal(value) -> str:
    """Render a Config default as a TOML literal."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (tuple, list)):
        return "[" + ", ".join(_toml_literal(v) for v in value) + "]"
    if isinstance(value, dict):
        def _key(k) -> str:
            k = str(k)
            # TOML bare keys are [A-Za-z0-9_-]+; project roots need quoting.
            return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)
        return "{" + ", ".join(f"{_key(k)} = {_toml_literal(v)}"
                               for k, v in value.items()) + "}"
    return json.dumps(str(value))


# Help for fields whose `Config` declaration has no comment block of its own
# (adjacent fields share a paragraph, or the comment sits on the group header).
# The per-setting reference section, the GUI's All settings tab, and the `how`
# index all read the merged text from REFERENCE_TEMPLATE, so one entry here
# documents the key everywhere.
_EXTRA_FIELD_HELP = {
    "base_url": "Base URL of the OpenAI-compatible model server (or hosted "
                "API), including the /v1 suffix.",
    "api_key": "API key sent to the server. Local servers ignore it, so any "
               "string works; prefer api_key_env for hosted APIs.",
    "model": "Model id exactly as the server reports it.",
    "timeout": "Seconds to wait for one request before failing.",
    "temperature": "Sampling temperature for gather steps; keep it low for "
                   "reliable tool calls. The answer phase uses "
                   "temperature_answer.",
    "temperature_repair": "Temperature for repair re-asks; unset uses the "
                          "global temperature.",
    "max_tokens_summary": "Output-token budget for one indexing summary call.",
    "max_tokens_answer": "Output-token budget for the answer phase.",
    "max_tokens_build": "Output-token budget for the scaffold build call.",
    "max_unit_chars": "Split a function, method or preamble larger than this "
                      "many characters into name#2, name#3, ... parts.",
    "summarise_documented": "Also summarise units that already have a "
                            "docstring.",
    "summarise_references": "Summarise reference files (markdown, JSON, ...) "
                            "instead of listing only their structure.",
    "max_instruction_chars": "Cap on project instruction text included in "
                             "every prompt, including nested path-scoped files.",
    "max_no_progress_steps": "Consecutive gather steps that add no new code "
                             "or symbol before gather ends cleanly.",
    "max_task_seconds": "Wall-clock ceiling for one task; 0 disables it.",
    "max_read_lines": "Maximum lines returned by one `read` call.",
    "diagnostics_timeout": "Seconds allowed for one auto-diagnostics "
                            "linter/typechecker run.",
    "max_diagnostics_chars": "Cap on diagnostics text fed back into repair.",
    "mcp_timeout": "Seconds allowed for one MCP server request.",
    "lsp_servers": "Map file extensions to language-server commands, e.g. "
                   '{ ".py" = "pyright-langserver --stdio" }.',
    "lsp_timeout": "Seconds allowed for one language-server request.",
    "lsp_diagnostics_gate": "Compare language-server diagnostics before and "
                            "after a symbol edit (needs allow_lsp); only new "
                            "findings on changed lines reach repair. Off by "
                            "default; 'unverified' when the server cannot prove "
                            "freshness.",
    "serve_wait": "Seconds to wait for a background server to print its "
                  "localhost URL.",
    "browser_headless": "Run the browser action headless (no visible window).",
    "vision_max_tokens": "Output-token cap for the vision model's screenshot "
                         "description.",
    "semantic_top_k": "Number of nearest indexed units semantic search reports.",
    "fuzzy_min_ratio": "Minimum similarity for a fuzzy edit anchor; below "
                       "this the edit fails instead of guessing.",
    "auto_checkpoint_max_files": "Maximum files recorded in one auto-step "
                                 "snapshot; the walk stops there.",
    "auto_smoke_timeout": "Seconds allowed for the post-build smoke run.",
    "thinking_suffix": "Soft no-thinking suffix appended to the last message "
                       "(e.g. /no_think); empty picks one for Qwen3/SmolLM3.",
    "review_port": "Port for the review page; 0 lets the OS choose a free "
                   "one.",
    "open_browser": "Open the review page in a browser automatically.",
    "review_timeout": "Seconds before an unanswered review page expires.",
    "enable_prompt_lookup": "Add prompt_lookup_num_tokens to self-hosted "
                            "endpoints to enable n-gram speculative decoding.",
    "prompt_lookup_num_tokens": "Draft tokens requested per step for n-gram "
                                "prompt lookup.",
    "circuit_failures": "Consecutive transport/server failures before the "
                        "circuit opens.",
    "circuit_cooldown": "Seconds the circuit stays open before one probe is "
                        "allowed.",
    "security_outbound_mode": "Outbound secret guard for hosted providers: "
                              "warn, redact, or allow. Loopback/LAN endpoints "
                              "are never scanned.",
    "price_output_per_mtok": "USD per million output tokens, used for cost "
                             "reporting and max_cost.",
    "price_cached_per_mtok": "USD per million cache-read tokens, used for "
                             "cost reporting.",
    "price_reasoning_per_mtok": "Optional USD per million reasoning tokens, "
                                "sourced/verified like the other price_* fields.",
    "price_cache_storage_per_mtok_hour": "Optional USD per million cached "
                                         "tokens per hour; explicit 0.0 is a "
                                         "binding $0 storage quote.",
    "strict_cost_budget": "Enforce max_cost strictly: reserve a conservative "
                          "maximum from known pricing/output bound before each "
                          "billable call and refuse unknown pricing, unknown "
                          "usage, or unbounded output (default off, estimate-only).",
    "max_whole_file_lines": "Refuse a whole-file rewrite larger than this many "
                            "lines in a small context.",
    "max_brief_tokens": "Token cap for the deterministic repository brief.",
    "test_command": "Shell command used to run tests; empty auto-detects "
                    "pytest, npm test and similar.",
    "test_timeout": "Seconds allowed for one test-command run.",
    "dom_entry": "Entry HTML page for the DOM smoke check; empty auto-detects "
                 "it.",
    "dom_timeout": "Seconds allowed for one DOM page load.",
    "max_memory_chars": "Cap on project and user memory text included in "
                        "prompts.",
    "max_skill_catalog_chars": "Cap on the skills catalog block in prompts.",
    "subagent_max_steps": "Lookup-step limit for one `task` subagent.",
    "git_context": "Include branch, dirty state and recent commits in the "
                   "prompt.",
    "hook_timeout": "Seconds allowed for one hook command.",
    "fetch_allowed_hosts": "Hosts the `fetch` action may contact; empty means "
                           "none.",
    "max_fetch_chars": "Cap on fetched page text fed back to the model.",
    "package_registries": "Static package registries (registry.json): local "
                          "paths, git+https:// repos or https:// URLs; empty "
                          "means none.",
    "keep_backups": "Backups kept by `pedacito prune`; 0 keeps everything.",
    "keep_events": "Event files kept by `pedacito prune`; 0 keeps everything.",
    "log_max_bytes": "Rotate the event log after this many bytes.",
    "otel_enabled": "Opt in to asynchronous, scrubbed OTLP/HTTP trace export. "
                    "Disabled by default and trust-gated in project configs.",
    "otel_endpoint": "HTTP(S) OTLP/HTTP traces endpoint. Credentials in the URL "
                     "are refused.",
    "otel_headers_env": "Environment variable containing OTLP request headers "
                        "as comma-separated key=value pairs; never put tokens "
                        "directly in config.",
    "otel_include_prompts": "Include scrubbed prompt/response text in exported "
                            "spans. Off by default.",
    "workspace_roots": "External repository roots (relative to the project, or "
                       "absolute) to coordinate with this project; trust-gated "
                       "(EXEC_FIELDS). In-tree monorepo members are discovered "
                       "automatically.",
    "workspace_manifest": "Alternate path to a workspace manifest (a "
                          ".pedacito/workspace.toml-style TOML of external "
                          "roots); trust-gated (EXEC_FIELDS).",
    "allowed_read_roots": "Read-only external folders the model may read "
                          "(files, directory listings, find and grep) without "
                          "a per-file prompt. A USER-ONLY setting "
                          "(USER_ONLY_FIELDS): a project config can never set "
                          "it (even after `pedacito trust`), and the GUI's "
                          "Always-Allow answer persists to the user state "
                          "store instead. Writes, edits, moves and deletes "
                          "stay outside unless approved via `CAT_EXTERNAL_WRITE` "
                          "or `allowed_write_roots`, and every read still "
                          "passes the sensitive-file gate and symlink containment.",
    "allowed_write_roots": "Folders outside the project root the model may "
                           "write to, after diff-gated approval and the hard "
                           "host denylist. A USER-ONLY setting: a project "
                           "config can never set it (even when trusted), and "
                           "the Always-Allow answer persists to the user state "
                           "store instead of the project config.",
    "v_cache_quant": "V-cache quantization the server was loaded with (f16, "
                     "bf16, q8_0, q5_1, q5_0, q4_1, q4_0, iq4_nl, iq4_xs); "
                     "empty means 16-bit.",
}


# v0.8.0 fields whose `Config` comment is shared with a neighbour (or is not
# theirs at all), so the generated reference states their own help.
_V080_FIELD_HELP = {
    "auto_resume_rate_limits": "Continue a task paused by a hosted provider rate "
                               "limit once the cooldown expires. Off keeps the "
                               "task paused until you run it again.",
    "voice_backend": "Local speech-to-text backend for dictation: auto picks an "
                     "installed one, faster-whisper or whisper-cpp forces one, off "
                     "disables voice. Audio never leaves this machine.",
    "voice_model": "Local Whisper model name or size, e.g. tiny, base, small or "
                   "medium.",
}


def _config_field_help() -> dict[str, str]:
    """{field: help text} from the `Config` dataclass's own comment blocks,
    with `_EXTRA_FIELD_HELP` filling fields that share a paragraph."""
    help_by: dict[str, str] = {}
    try:
        source = inspect.getsource(Config)
    except (OSError, TypeError):
        return dict(_EXTRA_FIELD_HELP)
    comment: list[str] = []
    group_re = re.compile(r"^\s{4}#\s*---+\s*(.*?)\s*-+\s*$")
    comment_re = re.compile(r"^\s{4}#\s?(.*)$")
    field_re = re.compile(r"^\s{4}([A-Za-z_]\w*)\s*:\s*[^=]+?(?:=.*)?$")
    for line in source.splitlines():
        if not line.strip():
            comment = []
            continue
        if group_re.match(line):
            comment = []
            continue
        c = comment_re.match(line)
        if c:
            comment.append(c.group(1).rstrip())
            continue
        f = field_re.match(line)
        if f:
            if comment:
                text = " ".join(t for t in comment if t).strip()
                if text:
                    help_by[f.group(1)] = text
            comment = []
            continue
        comment = []
    help_by.update(_V080_FIELD_HELP)
    for name, text in _EXTRA_FIELD_HELP.items():
        help_by.setdefault(name, text)
    return help_by


# Marks the generated, per-setting annotation section at the end of
# REFERENCE_TEMPLATE. config_editor parses this section for GUI help and for
# the drift guard's default-value comparison.
REFERENCE_ANNOTATION_HEADER = "# --- Per-setting defaults and help ---"


def _reference_setting_annotations() -> str:
    """A comment block for every user-facing setting: its help text and its
    exact built-in default (or an 'unset by default' sample when TOML has no
    null). Generated from `Config` so `--reference`, the GUI and the upgrader
    all carry the same documentation."""
    help_by = _config_field_help()
    base = Config()
    out = ["", "", REFERENCE_ANNOTATION_HEADER,
           "#",
           "# Every user-facing setting with its built-in default and a",
           "# description. A line marked \"unset by default\" has no TOML",
           "# representation (null); the sample shows the shape the key accepts."]
    for name in _FIELDS:
        if name == "active_tier":       # bookkeeping, not a user setting
            continue
        out.append("")
        text = help_by.get(name, "").strip() or f"The `{name}` setting."
        for chunk in textwrap.wrap(text, width=78):
            out.append("# " + chunk)
        value = getattr(base, name)
        if value is None:
            if _OPTIONAL_TYPES.get(name) is bool:
                sample = "true"
            elif name == "edit_style":
                sample = '""'
            elif name == "hosted_temperature":
                out.append(f"# {name} = 1.0   # unset by default: the hosted "
                           "API samples at its own default")
                continue
            else:
                sample = "0.0"
            out.append(f"# {name} = {sample}   # unset by default: the model "
                       "card or the global value decides")
        else:
            out.append(f"# {name} = {_toml_literal(value)}")
    return "\n".join(out)


_PROFILE_FIELD_EXCLUDE = {
    "base_url", "model", "vram_gb", "default_profile", "tier", "active_tier",
}


def _profile_override_comments() -> str:
    """Every profile-overridable setting, commented at its built-in default."""
    out: list[str] = []
    for name, f in _FIELDS.items():
        if name in _PROFILE_FIELD_EXCLUDE:
            continue
        if f.default is not MISSING:
            value = f.default
        elif f.default_factory is not MISSING:
            value = f.default_factory()
        else:
            continue
        if value is None and name in _OPTIONAL_TYPES:
            # TOML has no null: show an example value, and what unset means.
            if name == "hosted_temperature":
                sample, unset = "1.0", "the hosted API's own default applies"
            else:
                sample, unset = (("true", "the model card decides")
                                 if _OPTIONAL_TYPES[name] is bool
                                 else ("0.0", "the global value applies"))
            out.append(f"# {name} = {sample}   # unset: {unset}")
            continue
        if name == "edit_style":
            out.append('# edit_style = ""   # unset: the model card decides')
            continue
        out.append(f"# {name} = {_toml_literal(value)}")
    return "\n".join(out)


TEMPLATE = '''\
# Pedacito configuration.
#
# Run `pedacito config --setup` to generate this file interactively, or edit
# the values below. The file is profile-based:
#
#   [universal]  optional defaults that apply to every profile
#   [indexing]   chunking, retrieval, and semantic-search defaults
#   [agent]      tool opt-ins, budgets, and autonomous-loop settings
#   [profiles.X] server/model-specific settings
#
# A profile named by `default_profile` below is the default model. Every key
# in the sections above can be overridden by a profile. Select one with
# --profile NAME, PEDACITO_PROFILE, or default_profile below.
#
# MANDATORY for a local setup: base_url and model in your profile table.
# vram_gb in [universal] is the total GPU VRAM in whole gigabytes on the
# machine running the model server (e.g. 8, 12 or 24) -- auto-fit uses it to
# size the context window. Override it inside a profile only when that model
# runs on a different GPU. Find yours with `nvidia-smi` / `rocm-smi`, or run
# `pedacito config --setup` (or `pedacito setup`) to detect it for you.
# Hosted APIs do not need vram_gb at all.
#
# Precedence: built-ins < this file < project .pedacito.toml < --config FILE
#             < --profile NAME < CLI flags.

# default_profile = ""

# Declarative agent persona for ask/chat when --persona is not given: a name
# from .pedacito/agents/NAME.md, the user agents directory, or a bundled
# persona (planner, builder, reviewer, tester, documenter). A persona can only
# narrow permissions, tools and budgets -- never widen them.
# default_persona = ""

# Dual-model scout/architect routing: name a [profiles.*] profile whose faster
# model runs the gather lookup loop (grep/read/outline/symbol/usages) while
# planning, answers, and edits stay on the active profile. A classic two-GPU
# setup: a 27B architect on a 24 GB card, a fast 9B scout on a 16 GB card.
# scout_profile = ""    # e.g. scout_profile = "scout"

# Specialist delegation: tag each profile with `specialties = ["coding", ...]`
# (or let `pedacito calibrate` detect them), then set auto_route_specialties
# or pass --auto-delegate: every task goes to the best-matching specialist at
# task boundaries, with a clean VRAM handoff on a single local server.
# auto_route_specialties = false
# Hosted profiles are excluded from that delegation by default: an
# --auto-delegate run stays on your local models even when a cloud profile
# carries the matching tag. Set auto_route_allow_hosted = true in your user
# config or --config to include them (and their cost). A project may only
# turn this off. The old --auto-route / --no-auto-route flags remain
# compatibility aliases.
# auto_route_allow_hosted = false

[universal]
# Connection, generation, and shared hardware/workspace defaults. A profile
# overrides any of these. See `pedacito config --reference` for the full list.
vram_gb = 8
timeout = 600.0
load_wait_seconds = 240
max_consecutive_failures = 3
json_mode = "schema"
# Image generation (opt-in discovery modality). Point image_profile at a
# [profiles.*] table whose server serves /images/generations (a local
# Stable Diffusion / Flux backend, or a hosted image endpoint) and mark that
# profile `modality = "image"`. allow_image_gen exposes the generate_image
# agent tool; image_default_size/steps are the fallback request size and
# diffusion steps when the caller passes none.
# image_profile = ""
# allow_image_gen = false
# image_default_size = "1024x1024"
# image_default_steps = 0
# Engine-level constrained JSON: schema requests (gather and plan) are sent as
# response_format json_schema so the server constrains sampling to valid
# tool-call JSON; a 400 downgrades that endpoint automatically.
enforce_json_schema = true
# tool_mode = "grammar"     # "native" = the model's tool-call channel;
#                           # "plain" = plain-word gather format (action read /
#                           # file x.py / lines 10 to 40, or key: value lines)
# execution_mode = "two_phase"  # "interleaved" = agentic read/edit/test loop;
#                               # "auto" picks by model class: hosted, local-MoE
#                               # and calibrated large -> interleaved, else two_phase
# temperature = 0.2
# temperature_answer = 0.3  # answer phase; 0 = greedy, unset = temperature
# Hosted APIs (non-local base_url) get NO sampling keys by default -- the
# provider applies the defaults it tuned for the model. Opt back in with
# send_temperature_to_hosted, or pin one temperature for hosted endpoints:
# send_temperature_to_hosted = false
# hosted_temperature = 1.0  # unset: omit; local servers ignore this key
# sampler = {}              # e.g. { top_p = 0.95, top_k = 40, min_p = 0.05 }
#                           # (sampling keys are stripped for hosted APIs)
disable_thinking = false
thinking_suffix = ""
# step_reasoning_first = true
# thinking_level = "default"
# max_thinking_level = "high"
# allow_orchestrator_thinking_override = true
# Optional local LoRA adapter for compatible local servers (llama.cpp /
# llama-server, Lemonade, vLLM, or a generic local loopback/LAN server): a
# server-advertised adapter id or a local .gguf adapter file. Empty = none;
# never sent to hosted APIs or native Responses/Anthropic/Gemini transports.
# lora_adapter = ""
# Local directories scanned for .gguf LoRA adapter files (missing dirs are
# skipped; PEDACITO_LORA_ADAPTER_DIRS overrides this list).
# lora_adapter_dirs = []
# Local inference acceleration (self-hosted endpoints only; hosted servers
# never see these keys). cache_prompt keeps the KV prefix of the replayed
# gather context warm between steps; the lookup pair switches on n-gram
# speculative decoding. An endpoint that answers 400/422 with either key
# attached is downgraded on the spot and remembered per endpoint.
enable_prompt_cache = true
enable_prompt_lookup = false
prompt_lookup_num_tokens = 10
# Persistent prefix KV cache (opt-in; see pedacito/kv_persist.py):
# kv_cache_persist = false          # save/restore llama.cpp slot KV caches
# (draft_model / draft_profile / prefix_affinity_routing were removed in
#  v0.8.1: no runtime path read them; the inference_opt helpers take explicit
#  arguments. Old files keep loading -- the keys are accepted and ignored.)
circuit_breaker = true
circuit_failures = 4
circuit_cooldown = 60.0
k_cache_quant = ""
v_cache_quant = ""
kv_cache_bytes_per_token = 0
# Token/context budgets are intentionally left at their built-in defaults
# here: auto_fit sizes them from the server's real window and the model's
# footprint before every run. Uncomment any line to pin it explicitly.
# max_tokens_summary = 220
# max_tokens_step = 700
# max_tokens_answer = 3000
max_output_tokens = 0
# context_tokens = 8192
# reserve_tokens = 2048
auto_fit = true
auto_detect_context = true
# CFG-02: clamp an explicit context_tokens pin that the local VRAM estimate
# cannot hold by more than 2x (in memory for this run only; the file is never
# rewritten). false keeps the pin and prints a warning instead.
auto_clamp_context = false
request_max_tokens_cap = 32768
# flat_map_token_budget = 4000
file_card_line_ranges = true
repair_rounds = 2
collapse_repair_turns = true
# Static analysis gate: undefined names, bad __all__ entries and import
# placement are checked in-process before any test/lint subprocess. Only
# errors the task introduced are fed back.
static_gate = true
static_gate_timeout = 3.0
# Insert the one unambiguous missing import (stdlib name, or a symbol exactly
# one local module exports) before an F821 finding reaches the model.
auto_heal_imports = true
backup = true
log_sessions = true
# record_trajectories: opt-in full-prompt ChatML export for SFT/GRPO under
# .pedacito/trajectories/ (redacted, local only). Off by default; `pdc ask
# --save-trajectory` turns it on for one run.
record_trajectories = false
# Hosted-teacher budget and optional backend used by `pdc distill` / `pdc train`.
distill_max_cost_usd = 5.0
train_backend = ""
review = false
review_port = 0
open_browser = true
review_timeout = 1800
manage_gitignore = true
create_ignore_file = true
# gui_theme: colorscheme of `pedacito gui` (slate, light, daylight, nord,
# midnight, jazz_solo, trapper_keeper, memphis_arcade, windbreaker,
# high_contrast_dark, high_contrast_light; the high-contrast pair meets WCAG
# AAA). The GUI's topbar picker writes this key; cosmetic only, never reloads
# the project.
gui_theme = "slate"
# gui_high_contrast: WCAG AAA high-contrast variant of the active theme (any
# palette, GUI and TUI). The GUI's Settings and Theme Manager toggles write
# this key and the shared themes.json flag together; cosmetic only.
# gui_high_contrast = false
# check_for_updates: quiet PyPI release check at startup (one anonymous GET,
# cached 24 h; GUI banner, `pdc update`, TUI `/update`). false = fully offline.
check_for_updates = true
# update_channel: "stable" ignores pre/dev/rc/alpha/beta PyPI releases; "any"
# includes them (PEDACITO_UPDATE_CHANNEL overrides).
update_channel = "stable"
# show_update_reminder: show a 1-line active-development reminder on interactive
# exit and a subtle dismissible notice in the GUI. false opts out.
# show_update_reminder = true
# persona_pack: Stylistic Persona Pack ("default", "the_captain", "the_maverick",
# "the_fixer", "the_atelier", "the_alchemist", or a user pack id).
# persona_pack = "default"
# picard_mode: Backwards-compatible alias for persona_pack = "the_captain".
# picard_mode = false
# screen_reader_mode: linear plain-text TUI output for screen readers ([STATUS],
# [TOOL], [DIFF], [PERMISSION] lines; no cursor movement, box drawing or
# spinners). ACCESSIBLE=1 and PEDACITO_SCREEN_READER=1 enable it too; `pdc tui
# --screen-reader` and the TUI's /a11y command toggle it.
# screen_reader_mode = false
# Scrubbed OTLP/HTTP JSON tracing (opt-in; project config requires trust).
# otel_enabled = false
# otel_endpoint = "http://127.0.0.1:4318/v1/traces"
# otel_headers_env = ""       # name of env var containing k=v,k2=v2
# otel_include_prompts = false
# Hosted native transports and provider catalog sync:
# gemini_native = true
# openai_responses = false
# auto_refresh_model_catalog = true
# api_key_keyring = ""          # e.g. "pedacito/openai" (requires pedacito[keyring])
# language: interface language: en, es, fr, de, pt-br, ja or zh. Menus, messages
# and the GUI/TUI chrome localise from pedacito/locales/<code>.json; the CLI
# flag, PEDACITO_LANG (alias PEDACITO_LANGUAGE) and this key feed i18n.detect_lang.
# language = "en"
# llm_reply_language: what language the model writes its prose in. "match_ui"
# follows `language`; "es" forces neutral Latin American Spanish prose (code,
# identifiers, paths and edit markers stay English); "auto" leaves it to the
# model; "en" forces English.
# llm_reply_language = "match_ui"

[indexing]
# Chunking and retrieval. Oversized units split at statement boundaries.
class_split_lines = 60
max_unit_lines = 220
max_unit_chars = 12000
max_unit_tokens = 3000
unit_overlap_lines = 0
max_chunk_chars = 6000
min_lines_to_summarise = 4
summarise_methods = false
summarise_documented = false
include_references = true
extra_extensions = []
max_reference_bytes = 2000000
summarise_references = false
# Semantic search is opt-in. It needs an embeddings-capable server.
semantic_search = false
embedding_model = ""
semantic_top_k = 5
semantic_min_score = 0.2
# Keep the SQLite index store in step with edits between manual rebuilds.
index_watch = false
index_watch_debounce_ms = 500

[agent]
# Project context and the model's own checklist.
# Package metadata and prompt assets are enabled by default. Package hooks and
# codemods stay inert unless explicitly enabled AND their manifest is trusted.
# packages_enabled = true
# allow_package_hooks = false
# allow_package_codemods = false
use_project_instructions = true
max_instruction_chars = 2000
max_todo_chars = 1500
max_steps = 0
max_completion_rounds = 0
max_continuation_rounds = 0
# `NEED file.py:120-168` exact-span rehydration rounds per generation.
max_rehydration_rounds = 2
# max_gathered_chars = 24000   # auto_fit sizes this to the context window
max_read_lines = 200
read_context_hint = true
# Oversized class/module reads return a folded AST skeleton (signatures,
# docstrings, [lines X-Y] pointers) instead of a truncated first page.
read_skeleton = true

# Opt-in tool capabilities. In a fresh interactive config (CLI TTY, GUI, TUI,
# ACP) leave allow_write and allow_shell UNSET: each write/shell action is then
# prompted through the live permission broker / Diff Review under
# workspace-write sandboxing, and `Read-only` remains one click away. Set an
# explicit `false` to refuse that capability everywhere (including interactive
# sessions); set `true` to allow it without asking. Headless, daemon, CI and
# unattended runs without a broker still fail closed unless explicitly granted
# here or via --allow-write / --allow-shell.
# In a project's own .pedacito.toml these toggles are ignored until `pedacito
# trust PROJ`, because they unlock commands, writes and capture of code that
# file came with. Your user config and --config FILE need no approval.
# allow_write = false
max_write_chars = 200000
max_write_lines = 120
# allow_shell = false
allow_serve = false
serve_wait = 3.0
shell_timeout = 120
shell_idle_seconds = 10
shell_allowlist = []
shell_allowlist_by_project = {}
max_shell_output_chars = 8000
# Gather-phase `run_test`: scoped pytest runs for live tracebacks. Off = the
# GUI permission broker is asked per call (category test_execution).
enable_run_test_in_gather = true
allow_screenshots = false
screenshot_wait_seconds = 5
allow_browser = false
browser_wait_seconds = 3
browser_server_wait_seconds = 15
browser_headless = true
browser_timeout_seconds = 20
# Built-in web tools (`fetch_url` / `web_search`): off = every attempt asks
# the GUI permission broker instead of fetching directly.
enable_web = false
vision_model = ""
vision_max_tokens = 400
allow_diff = true
compact_step_schema = false
allow_rename = true
fuzzy_match = false
fuzzy_min_ratio = 0.85
# Creative/design mode: designer persona, warmer answer sampling, whole-file
# HTML/CSS rewrites. true = every task; false + creative_auto = detect design
# tasks (website/portfolio/redesign prompts, UI file targets). CLI --creative,
# TUI /creative on|off|auto, GUI composer toggle.
creative_mode = false
creative_auto = true

# Diagnostics and MCP are opt-in. MCP also needs mcp_servers configured.
auto_diagnostics = false
post_edit_check = true
# Opt-in autofix ladder: before model repair, run the project's own
# formatters/linters (ruff check --fix, Biome/ESLint --fix, gofmt, cargo fmt,
# cargo clippy --fix) on an independent no-link shadow copy and keep a
# candidate only when it is a proven net-positive fix (fewer findings, no new
# ones, impacted tests still green). Runs commands, so it needs trust in a
# project config. Off by default.
autofix_enabled = false
# Deterministic HTML/JS DOM contract gate (missing <script src>/<link href>
# targets, getElementById/querySelector('#id') names with no matching HTML id,
# unparseable JS). Set false to disable the gate.
frontend_contracts = true
auto_allowlist = false
diagnostics_timeout = 90
max_diagnostics_chars = 8000
allow_mcp = false
# Legacy format: an empty table here means "none defined"; the catalog action
# also accepts a list of stdio command strings, e.g. ["python server.py"].
mcp_servers = {}
mcp_timeout = 30
# Opt-in sandboxed Python codemode (`mcp_code`): one short script chains MCP
# tool calls through an AST whitelist (no exec/eval). mcp_codemode_max_calls
# caps tool calls per script; mcp_codemode_timeout caps its seconds. Trust-gated.
# mcp_codemode = false
# mcp_codemode_max_calls = 8
# mcp_codemode_timeout = 20
# Named MCP servers (`mcp_call`, gated by enable_mcp): [mcp_servers.<name>]
# tables with command + args (stdio) or url (HTTP), optional env, enabled
# (default true) and trusted (default false; untrusted calls ask first).
# enable_mcp = true
# [mcp_servers.docs]
# command = "python"
# args = ["/path/to/server.py"]
# env = {}
# trusted = false
allow_lsp = false
# lsp_servers = {}          # e.g. { ".py" = "pyright-langserver --stdio" }
lsp_timeout = 10.0
# Opt-in: report only NEW diagnostics on changed lines after a symbol edit
# (needs allow_lsp; unverified when the server cannot prove freshness).
lsp_diagnostics_gate = false
# Opt-in: let the API oracle execute `go doc`, cargo metadata --offline
# --no-deps, or the resolved interpreter's inspect after static declarations
# produced nothing. Also needs allow_shell and an allowing policy.
api_oracle_exec = false
# Opt-in isolated shadow tests: run the test command in an independent copy
# with a private HOME/TMP, copied (never linked) dependencies, loopback ports
# and a scrubbed env under the OS sandbox. Runs commands, so a project config
# needs `pedacito trust`. Windows cannot promise network isolation here.
shadow_tests = false

# Autonomous loop (`pedacito auto`).
auto_plan_file = "PLAN.md"
auto_verify = ""
# true = run auto_verify once after the LAST unchecked task (whole-goal
# mode) instead of after every task, so mid-plan partial fixes are not
# rolled back by a check that cannot pass yet. CLI: auto --verify-final.
auto_verify_final = false
auto_max_tasks = 0
auto_max_minutes = 0
auto_repair_rounds = 2
auto_split_lines = 120
auto_install_deps = false
auto_smoke = true
auto_smoke_timeout = 20
auto_verify_rounds = 2
# Green ratchet: snapshot each step and undo a step that fails its check after
# every repair round, so later steps never build on a broken workspace.
auto_green_ratchet = true
auto_checkpoint_max_file_bytes = 1000000
auto_checkpoint_max_files = 1500
auto_keep_checkpoints = 25
# Ceiling (MB) on checkpoint/snapshot/ratchet/backup bytes under .pedacito/.
# 0 = unlimited (legacy). When set, oldest-eligible history is GC'd and the
# head/ancestors/in-flight WAL/green frontier/safety snapshots are never
# deleted; if the quota cannot be met safely, new snapshot writes stop.
# checkpoint_quota_mb = 0
interface_lock = true

# Notifications: desktop popup, terminal bell, GUI toast and an optional
# webhook for done, failed, permission and budget events.
# notify_desktop = false
# notify_bell = false
# notify_gui = true
# notify_webhook_url = ""               # execution setting: user config only
# notify_webhook_events = ["done", "failed", "permission", "budget"]

# Optional CPU semantic router. Off by default. It needs the extra package:
#   pip install 'pedacito[router]'
# When on, a small static-embedding model helps pick the chat route and the
# specialist tag after the built-in guards. A missing package or an unsure
# answer (below semantic_router_threshold) falls back to the heuristic router.
# semantic_router_enabled = false
# semantic_router_model = "minishlab/potion-multilingual-128M"   # or potion-base-8M, blink-8M (English only)
# semantic_router_threshold = 0.65

# Local scheduler (`pedacito schedule`) and file watcher (`pedacito watch`).
# Both RUN `pedacito ask` for you (worktree-isolated, D14 sandbox-gated and
# budget-capped). Configure them with the CLI (`pdc schedule add`, `pdc watch`):
# they persist their own stores. The `schedules` / `watch_rules` config fields
# were removed in v0.8.1 (no runtime reader); old files keep loading -- the
# keys are accepted and ignored.

# Background agents / daemon concurrency: how many agent runs one daemon /
# parallel session group may run at once (validated 1..16).
# max_parallel_sessions = 3

# Project scaffolding (`pedacito new`).
max_new_files = 24
max_spec_chars = 60000
max_tokens_plan = 2000
max_tokens_build = 8000

[profiles.default]
# Starter profile: replace the placeholder below with the exact id your server
# reports, or run `pedacito config --setup` to auto-detect a running local
# model and write a model-named profile for you.
base_url = "http://localhost:1234/v1"
model    = "REPLACE_WITH_MODEL_ID"
# modality = ""                 # text | image | audio | embedding (auto = "")
# lora_adapter = ""             # server-advertised id or local .gguf adapter file
# lora_adapter_dirs = []        # local directories scanned for .gguf adapters
'''


# `--init` writes TEMPLATE; `--reference` appends these longer notes and
# commented example profiles (kept out of TEMPLATE so a generated starter
# config never leaks a block of example comments into its first profile table).
REFERENCE_TEMPLATE = TEMPLATE + '''

# --- Detailed notes ----------------------------------------------------------
#
# --- Example profiles -------------------------------------------------------
# Local model example (Qwen):
# [profiles.example_qwen]
# base_url = "http://127.0.0.1:11434/v1"
# model    = "Qwen3.8-27B-GSQ-RCO-GGUF"
# vram_gb  = 24
# tier     = "medium"
# json_mode = "schema"
# semantic_search = true
# k_cache_quant = "q8_0"
# v_cache_quant = "q5_1"
# allow_shell = true
# allow_screenshots = true
# allow_browser = true
# max_gathered_chars = 48000
# max_read_lines = 200
#
# Hosted API example (DeepSeek):
# [profiles.example_deepseek]
# base_url = "https://api.deepseek.com/v1"
# api_key  = "sk-..."
# model    = "deepseek-chat"
# tier     = "hosted"
# json_mode = "object"          # hosted APIs usually reject json_schema
# timeout  = 120.0
# max_tokens_answer = 40000
# context_tokens = 128000
# max_gathered_chars = 100000
# max_read_lines = 400
#
# Local image generation example (Flux via Lemonade):
# [profiles.example_image]
# base_url = "http://localhost:8001/v1"
# model    = "flux-schnell"
# modality = "image"             # routes this profile to /images/generations
# image_default_size = "1024x1024"
# image_default_steps = 4
# Then set image_profile = "example_image" in [universal], or run with
# --profile example_image, and set allow_image_gen = true to give the agent
# the generate_image tool.
#
# --- Notes ------------------------------------------------------------------
#
# The value on each commented line is the built-in default. Uncomment what you
# need. Section names are organizational; any valid field is accepted under any
# section, and a profile may override any universal/indexing/agent field.
#
# --- Example: long prompts and a separate spending cap ---------------------
# Copy the lines after "| " above any tables in your user config. Replace
# "economy" with your cheaper profile name. Configure pricing and an output
# bound for both profiles. The thresholds below mean over 50,000 input tokens
# or at least $10 spent. The separate strict cap is $15.
# | model_policy_mode = "custom"
# | model_policy_rules = [
# |   { when = { min_input_tokens = 50001 }, profile = "economy" },
# |   { when = { min_cumulative_spend_usd = 10 }, profile = "economy" },
# | ]
# | max_cost = 15.0
# | strict_cost_budget = true
#
# --- Connection and generation ---------------------------------------------
# base_url / model are mandatory in the default local profile.
# vram_gb is a shared hardware setting in [universal]; override it in a
# profile when that model runs on a different GPU.
# api_key is ignored by local servers; any string works.
# json_mode: "schema" for llama.cpp/LM Studio, "object" for hosted APIs.
# enforce_json_schema: on by default. With a "schema" request (the gather
# tool loop and plan calls) pedacito sends response_format {"type":
# "json_schema", "strict": true} so the inference engine itself constrains
# token sampling to valid tool-call JSON -- zero syntax retries. llama.cpp,
# Lemonade Server (lemond), LM Studio, Ollama /v1, vLLM, OpenAI and DeepSeek
# all speak this; an endpoint that answers HTTP 400 is remembered per
# (base_url, model) and immediately retried one tier down (json_object, then
# plain JSON prompting), so a server that cannot do schemas never fails a
# call for it. false turns engine schemas off everywhere.
# timeout: seconds per request. load_wait_seconds: model load wait.
# max_consecutive_failures: abort an indexing batch after N failures.
# progress_timeout: seconds without response/token progress before a stalled
# request is aborted (0 disables; `timeout` still caps one request).
# progress_timeout = 120.0
# Image generation (opt-in discovery modality): `modality = "image"` marks a
# profile as an image generator; `image_profile` names the [profiles.*] table
# whose server serves /images/generations (Lemonade sd-cpp/Flux, or a hosted
# image endpoint). `allow_image_gen = true` exposes the generate_image agent
# tool; with it off, the GUI permission broker can still approve one call when
# an image profile is configured. `image_default_size` is the fallback `size`
# sent when the caller passes none; `image_default_steps` the fallback
# diffusion steps (0 = the server's own default). The image profile is written
# into `.pedacito/images/` (or the tool's `file` target) via the same
# workspace containment and atomic write every other file write uses.
# temperature: keep low for tool calls. temperature_answer / temperature_repair
# override it for the answer and the repair re-asks, which copy SEARCH text
# character for character (0 = greedy; unset = temperature). temperature_answer
# defaults to 0.3 (greedy 0.0 froze weak local models into verbatim loops);
# temperature_repair defaults to unset. Gather keeps `temperature`; best_of
# candidates run at the answer temperature + 0.4. Creative/design tasks run
# the answer at >= 0.6 on local servers.
# sampler: per-server sampler keys, usually placed inside a profile.
# Hosted APIs (a non-local base_url) receive NO sampling keys by default:
# temperature, top_p, top_k, min_p and repeat_penalty are stripped from the
# request (including the sampler table) so the provider applies its own
# tuned defaults. send_temperature_to_hosted = true sends the configured
# temperature anyway; hosted_temperature pins one (e.g. 1.0 for Claude).
# A local server that falls into a verbatim repetition loop gets one gentle
# presence_penalty = 0.15 nudge on the retry -- never a cold temperature.
# creative_mode / creative_auto: creative_mode = true forces the designer
# persona, warmer sampling, an >= 8192-token answer budget and whole-file
# HTML/CSS rewrites for every task. With creative_mode = false,
# creative_auto = true (the default) still detects design tasks; set both
# false for the surgical smallest-diff discipline everywhere.
#
# --- Reasoning models -------------------------------------------------------
# reasoning_effort = "default" sends no field; off, minimal, low, medium, high
# and max are forwarded where the model exposes them. max_effort_level (default
# "high") is the ceiling for CLI --effort, inline model:effort and GUI requests.
# reasoning_effort = "default"
# max_effort_level = "high"
# disable_thinking is family-aware. Local servers get enable_thinking=false and
# thinking=false (a template ignores the variable it does not use); Magistral
# also gets reasoning_effort=none and Seed-OSS thinking_budget=0. Recognised
# hosted providers get their own spelling; an unknown hosted model gets no
# field, so a strict API cannot reject it. thinking_suffix appends a prompt
# soft switch and defaults to /no_think for Qwen3/SmolLM3. Output markers
# (Qwen-style reasoning tags, bracket [THINK] markers, Seed-OSS tags, harmony
# analysis, Gemma 4 thought) are stripped regardless.
#
# --- Reliability -------------------------------------------------------------
# circuit_breaker fails fast after repeated transport/server failures instead
# of retrying a dead server; circuit_failures and circuit_cooldown tune it.
# Rate limits, context overflows and 4xx request errors do not trip it.
#
# --- Context and token budgets ---------------------------------------------
# context_tokens is the server-side window. reserve_tokens is held back for
# replies. Pedacito auto-fits budgets from the server's reported context and
# VRAM; explicit profile values always win.
# k_cache_quant / v_cache_quant let the VRAM estimate match the runtime's
# KV-cache quantization (f16, bf16, q8_0, q5_1, q5_0, q4_1, q4_0, ...).
# kv_cache_bytes_per_token is a measured escape hatch.
#
# --- Indexing ---------------------------------------------------------------
# max_unit_lines / max_unit_chars / max_unit_tokens split oversized functions,
# methods, classes, and preambles into name#2, name#3, ... parts.
# unit_overlap_lines adds context to giant-statement line windows.
# max_chunk_chars caps source sent to the summariser.
# min_lines_to_summarise avoids spending a call on tiny units.
# summarise_methods / summarise_documented re-enable summaries the defaults
# skip to save time.
# include_references indexes .md/.json/.toml/.yaml/.sql/.sh and similar files
# structurally; extra_extensions adds more.
# semantic_search is opt-in and needs an embeddings-capable server.
# embedding_model empty means "use the chat model".
# index_watch keeps the SQLite index store in step with edits between manual
# rebuilds; index_watch_debounce_ms is the quiet period it coalesces saves.
#
# --- Agent loop and tool opt-ins --------------------------------------------
# max_steps 0 means no lookup limit; token budgets are the intended bound.
# max_gathered_chars caps accumulated source per task.
# max_read_lines caps one `read` call.
# read_context_hint adds the enclosing signature and module imports to a
# mid-file read.
# use_project_instructions includes PEDACITO.md / AGENTS.md / CLAUDE.md /
# GEMINI.md, plus nested instruction files for the paths a task names.
# allow_write enables write/append/move/delete during gather; unset = prompt
# per action in interactive sessions (broker/Diff Review), false = always
# refuse, true = allow without asking.
# allow_shell enables run/diagnose (commands execute without a shell); unset =
# prompt via the shell approval broker, false = always refuse, true = allow.
# allow_serve enables the background server registry (`serve` action and
# `pedacito serve`); serve_wait is how long to wait for a printed URL.
# allow_screenshots enables desktop capture; allow_browser enables headless
# page capture. Both are privacy/trust decisions and are off by default.
# allow_diff keeps the read-only `diff` action.
# allow_rename treats create-new + clear-old blocks as a real move.
# fuzzy_match anchors near-miss search blocks to the most similar text.
# compact_step_schema is experimental: drops unused fields from step replies.
# step_reasoning_first puts `reasoning` before the action in each step; it is
# on by default (set false to disable, or leave it unset for the card to decide
# via `pedacito calibrate`).
# fewshot_steps shows three worked steps from this project once in the first
# user turn (unset = the model card decides).
# edit_plan_brief asks for 1-3 plan lines before the edit blocks (on by
# default; set false to ablate it).
# incremental_edit_loop keeps multi-hunk/multi-file edits to one verified
# symbol hunk at a time (on by default; the model card turns it on for weaker
# edit-format scores, and an explicit false disables it).
# auto_diagnostics runs the detected linter/typechecker after each auto task.
# post_edit_check runs a cheap per-file lint/syntax check after every applied
# edit and feeds back only NEW findings (diffed against a pre-task baseline);
# it is on by default and bounded by repair_rounds.
# auto_allowlist restricts writes per task: an EXISTING file may only be
# edited/moved/deleted if the task title names it or the lookup phase read it;
# new files are always allowed. Off by default.
# allow_mcp exposes one `mcp` action and a short tool catalog; mcp_servers is
# a list of command strings such as ["python server.py"]. Named
# [mcp_servers.<name>] tables (command/args for stdio, url for HTTP, plus env,
# enabled, trusted) instead feed the pruned `mcp_call` action: only the tools
# that match the current task are listed to the model, and a server not marked
# trusted goes through the permission broker before anything runs. enable_mcp
# gates that path independently of allow_mcp.
# allow_lsp exposes exact definition/references/hover/diagnostics through a
# language server; lsp_servers maps extensions to commands, and PATH detection
# covers pyright/pylsp/typescript-language-server/rust-analyzer/gopls.
# api_oracle_exec lets the API oracle enrich its read-only static index with
# `go doc`, offline `cargo metadata --no-deps`, or the project interpreter's
# inspect; it also needs allow_shell and an allowing policy. Off by default:
# static `.pyi`/`.py`/`.d.ts` indexing never imports or executes package code.
# auto_plan_file / auto_verify / auto_* configure `pedacito auto`.
#
# --- Context management and measurement ------------------------------------
# prompt_pack (tiny/small/full) sets how dense the instructions are; empty
# picks from the model card (`pedacito calibrate`), then the tier. Only enabled
# actions are described either way.
# answer_mode: "rebuild" sends the answer phase a fresh prompt; "continue"
# appends to the lookup conversation so the server's prompt cache covers the map
# and the source; "auto" continues and falls back to rebuild on a bad reply.
# Empty = model card, then auto (hosted) / rebuild (local).
# compaction: when the window fills, older lookups fold into ONE STATE digest
# ("deterministic", or "model" for a model-written one); "off" keeps the old
# turn-by-turn clipping. fold_tail_steps keeps the last N steps verbatim.
# small_context_tokens: an effective window at or below this many tokens is
# "small" -- the answer brief then demands chunked/anchored edits, and a
# whole-file rewrite of a file bigger than max_whole_file_lines is refused
# before it can land (unless the task explicitly asks to rewrite that file).
# 0 = off. This is the context-pressure edit discipline (TECHNIQUES.md #41).
# rank_map orders the big-project map by relevance to the task; repo_brief adds
# a deterministic stack/entry-point/commands block above the map.
# stream_usage asks servers to report usage on streamed replies;
# enable_prompt_cache adds llama.cpp's `cache_prompt` to requests sent to
# self-hosted endpoints (the KV prefix of the replayed gather context stays
# warm between steps) and enable_prompt_lookup adds
# `prompt_lookup_num_tokens` for n-gram speculative decoding; a server that
# answers 400/422 with either key attached is downgraded on the spot and
# remembered per endpoint. max_total_tokens / max_cost stop before the next
# call once spent, and
# price_*_per_mtok (USD per million tokens) enable cost reporting.
# summary_workers sets concurrent index summaries (0 = hosted 4, local 1);
# refresh_summaries re-summarises that many changed units after each task;
# summary_batch > 1 sends short units N per request (fewer round-trips).
# max_observation_tokens caps one non-read observation (0 = auto).
# plan_threshold > 0 auto-splits tasks that name that many files/requirements
# into single-focus steps (`ask --plan` forces it, `--no-plan` opts one task
# out; a task naming 5+ files is auto-split even at 0 unless plan_threshold
# is set here explicitly); max_replans bounds the
# planner's revisions after a failed step; allow_steering delivers lines typed
# mid-task in `chat`. roles also accept `escalate` (one retry on a stronger
# model) and `fallback` (when the worker errors out). auto_escalate (on by
# default) widens that retry beyond "no edit landed": a task that ends in a
# semantic repair failure (TypeError / failed assertion / infinite loop after
# the repair rounds), two no-progress leases, or repeated zero-edit runs is
# re-run ONCE on the escalate model even if edits applied. An
# `escalation_suggested` event carries the reason either way, so an
# unconfigured role still surfaces the signal. escalation_zero_edit_runs is
# how many zero-edit runs one profile accumulates before that suggestion
# (the per-profile failure statistic, .pedacito/profile_stats.json); 0 = off.
#
# --- v0.8.0 settings ---------------------------------------------------------
# Each value shown is the built-in default. whisper_cpp_bin is trust-gated
# (EXEC_FIELDS): a project's own .pedacito.toml cannot set it until `pedacito
# trust`. Every other key here is a local preference.
# short_context_compaction: default-on End-of-Conversation Compaction (EoCC).
# false reverts to legacy fold_middle compaction on window overflow only.
# short_context_compaction = true
# compaction_regime: "eocc" (default), "sac" (experimental semantic state),
# "legacy" (overflow only) or "off".
# compaction_regime = "eocc"
# eocc_ceiling_tokens: active-context ceiling for EoCC; 0 = automatic from the
# size band in tiers.py.
# eocc_ceiling_tokens = 0
# eocc_trigger_tokens: proactive EoCC trigger; 0 = automatic from the size band.
# eocc_trigger_tokens = 0
# auto_resume_rate_limits: opt in to automatic continuation when a hosted
# rate-limit cooldown expires.
# auto_resume_rate_limits = false
# voice_backend: "auto", "faster-whisper", "whisper-cpp" or "off" (local only).
# voice_backend = "auto"
# voice_model: local Whisper model name or size (tiny, base, small, medium).
# voice_model = "base"
# whisper_cpp_bin: explicit whisper.cpp executable path (trust-gated).
# whisper_cpp_bin = ""
# cost_optimization: "auto", "aggressive" (also steps reasoning effort down under
# budget pressure) or "off".
# cost_optimization = "auto"
# service_tier: "auto", "standard", "flex" or "batch".
# service_tier = "auto"
# provider_plan: flat-rate plan marker such as "glm-coding-plan"; that plan is
# never throttled or downgraded. Empty means pay-per-token.
# provider_plan = ""
# hosted_scratch_threshold_chars: hosted profiles spill verbose tool, test and
# grep output to .pedacito/scratch/ above this many characters.
# hosted_scratch_threshold_chars = 6000
# role_max_tokens: optional per-role reply caps keyed by role name. Empty by
# default; for example, a scout cap of 1024 tokens and a subagent cap of 2048.
# role_max_tokens = {}
# unified_chat_default_mode: "auto-route", "ask", "task", "auto" or "plan".
# unified_chat_default_mode = "auto-route"
#
# --- Verification, memory, helpers ------------------------------------------
# verify_answer: "deterministic" checks edits before they are written (unread
# code, placeholders, stale references, unaddressed requirements); "full" adds
# one verifier model call; "off" disables. best_of > 1 samples candidates and
# keeps the best-scoring one. verify_tests runs the tests an edit can break
# (needs allow_shell; test_command overrides detection). verify_dom is the
# headless DOM smoke check (TECHNIQUES.md #45): after applied web edits it
# loads the entry page in headless Chromium, proves the module graph mounts,
# and diffs the mounted surface against a pre-edit snapshot (the BUG-216
# regression shape). It runs project code, so it needs allow_shell AND the
# optional Playwright install; `ask --verify-dom` flips it per run, and
# `pedacito domcheck` runs it on demand. dom_entry overrides the detected
# entry HTML; dom_timeout caps one page load (seconds). Off by default.
# use_memory / use_skills push .pedacito/memory.md, rules and the skills
# catalog. allow_git adds a read-only `git` action; git_context adds a
# branch/dirty/recent-commits line. allow_subagents adds the `task` action
# (read-only helper; subagent_max_steps bounds it). allow_fetch +
# fetch_allowed_hosts add `fetch`. enable_web adds the built-in
# `fetch_url`/`web_search` tools; with it off, a web-tool attempt asks the
# GUI permission broker (Always Allow flips enable_web itself).
# roles = { planner = "big", verifier = "big", summarizer = "tiny" } routes
# those jobs to other profiles. scout_profile = "scout" runs the gather lookup
# loop on a faster profile (dual-GPU scout/architect routing) while planning,
# answers, and edits stay on the active one.
# specialties = ["coding", "testing_qa"] tags a profile's model with what it
# is good at. Canonical tags: general, coding, frontend_ui, 3d_graphics_svg,
# math_algorithms, testing_qa, sql_data, translation_i18n; custom lowercase
# slugs ([a-z0-9_-]+) work too. Empty = the model card detects them:
# `pedacito calibrate` combines model-name heuristics with six micro-probes
# (SVG/UI, math, translation, SQL, testing, planning) and saves the tags on
# the card. An explicit
# list always wins over the card. auto_route_specialties = true (or
# --auto-delegate) sends each task to the best-matching specialist profile at
# task boundaries only -- never mid-gather, so the KV prefix cache survives
# (TECHNIQUES.md #50). A task may force a tag with a "[specialty: TAG]"
# prefix. On one local server the outgoing model is unloaded before the
# specialist loads (clean VRAM handoff); profiles on different servers stay
# warm together, and an unreachable specialist falls back to the worker.
# --auto-route / --no-auto-route remain compatibility aliases.
# auto_route_allow_hosted = false keeps hosted (remote API) profiles out of
# that delegation even when their tags match, so a local run never silently
# switches to a paid cloud model.
# hooks = { post_edit = ["ruff format {file}"] }
# runs your commands at events (see the README); in a PROJECT config, hooks,
# mcp_servers, auto_verify and test_command only apply after `pedacito trust`.
# stuck_recovery gives a stuck model one targeted nudge; use_model_card lets a
# calibrated card fill settings you left at their defaults.
#
# --- Safety -----------------------------------------------------------------
# scrub_env launches model-chosen commands with a minimal environment;
# env_passthrough names variables (or PREFIX*) they may still see.
# wrap_observations fences untrusted tool output; redact_secrets masks secrets
# in session files, logs and events. security_outbound_mode ("warn", "redact"
# or "allow") controls the guard that scans requests to hosted cloud providers
# for secrets before they leave the machine; loopback/LAN endpoints are exempt.
# protected_paths lists files the model may
# never write (on top of .git/, .pedacito/, the plan file); shell_deny lists
# command patterns `run` refuses; browser_eval_hosts limits where the browser
# `eval` action may run JavaScript.
# atomic_edits = true stages a multi-file reply all-or-nothing (validate and
# snapshot a durable WAL before the first write); left unset it auto-enables
# for a local tiny/small/medium endpoint.
# sandbox (on) runs `run` and post-edit test commands under bubblewrap (Linux)
# or sandbox-exec (macOS): writes only to the project and a temp dir, .git/ and
# .pedacito/ read-only, credentials hidden, network off. sandbox_network = true
# allows the network; sandbox_writable lists extra writable directories;
# sandbox_strict refuses to run when no sandbox can be applied (the default is
# one notice, then unsandboxed -- Windows has no backend). A project's own
# config cannot change these until `pedacito trust`. sandbox_mode sets how far
# the OS sandbox confines commands (read-only, workspace-write, danger-full-access
# or off); it is independent of approval_policy, which decides how capability
# requests are approved.
# sandbox_mode = "workspace-write"
# log_events writes .pedacito/events/*.jsonl (local only); keep_events,
# keep_sessions, keep_backups and log_max_bytes feed `pedacito prune`.
# OTel export is off by default. To enable it, set otel_enabled = true,
# otel_endpoint to an http(s) OTLP/HTTP endpoint, and optionally
# otel_headers_env to the name of an environment variable containing
# comma-separated headers. Prompt/response content is never exported unless
# otel_include_prompts = true; all attributes remain secret-scrubbed.
# session_auto_archive_days, session_tool_output_gc_days and
# scratch_max_age_days set the `pdc sessions gc` retention defaults: archive
# unpinned sessions older than N days, compact bulky old tool turns, and prune
# aged .pedacito/scratch/*.log files (0 turns one rule off).
#
# --- Review, workspace, and backups ----------------------------------------
# backup snapshots originals before writes; `pedacito restore` restores them.
# log_sessions writes .pedacito/sessions/*.md.
# record_trajectories (off) writes full-prompt ChatML transcripts under
# .pedacito/trajectories/ for SFT/GRPO datasets; unlike replay they contain the
# real prompts, so they are opt-in, redacted and local only.
# review/review_port/open_browser/review_timeout control the side-by-side page.
# manage_gitignore/create_ignore_file control first-run workspace scaffolding.
#
# --- Profiles ---------------------------------------------------------------
# A profile overrides any setting in [universal], [indexing], or [agent].
# `tier` is a shortcut that applies a preset (tiny, small, medium, large,
# hosted) underneath the keys you write explicitly. Without `tier`, Pedacito
# guesses from the model name; set tier = "" to disable guessing.
#
# Every profile-overridable setting, commented at its built-in default:
# vram_gb = 8                   # optional per-model hardware override
# tier = ""                     # tiny | small | medium | large | hosted
''' + _profile_override_comments() + '''


''' + _reference_setting_annotations()


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        raw = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        raw = ""
    return raw or default


def _is_claude_endpoint(base_url: str, model: str = "") -> bool:
    """True for an Anthropic/Claude endpoint, whose OpenAI-compatible surface
    rejects ``json_mode = "object"`` (CLI-02)."""
    url = str(base_url or "").lower()
    m = str(model or "").lower()
    return ("anthropic.com" in url or "claude" in m
            or (m.startswith("anthropic") and "/openai" not in url))


def interactive_setup(path: Path | None = None, force: bool = False,
                      stdin=input, stdout=None) -> Path:
    """Ask for server, model, hosted-or-local and VRAM, then write the starter
    template with a model-named profile selected as the default.

    An existing file is backed up to <path>.bak. The result is load()-checked
    before being written; raises ConfigError on bad answers."""
    out = stdout or sys.stdout
    def say(s=""):
        print(s, file=out)

    p = path or _live_config().USER_CONFIG
    if p.exists() and not force:
        ans = _live_config()._ask(f"{p} already exists. Overwrite it? [y/N]")
        if ans.lower() not in ("y", "yes"):
            raise ConfigError("setup cancelled; existing config left untouched")

    say("Pedacito setup -- three settings are mandatory: where your model")
    say("lives (base_url), its exact name (model), and the VRAM on the machine")
    say("running the server (vram_gb). vram_gb is your GPU's total memory in")
    say("whole GB (e.g. 8, 12, 24); auto-fit uses it to size the context window.")
    say("Everything else has a working default.")
    say("Press Enter to accept any suggestion in [brackets].")
    say()

    def _gb(prompt: str, default: str) -> int:
        raw = _live_config()._ask(prompt, default)
        try:
            value = int(raw)
        except ValueError:
            raise ConfigError(f"{prompt}: expected a whole number of GB, "
                              f"got {raw!r}")
        if value <= 0:
            raise ConfigError(f"{prompt}: must be greater than zero")
        return value

    servers = _live_config().discover_servers()
    base_url = model = ""
    hosted = False
    api_key_env = ""
    scan = False
    scan_label = scan_url = ""
    scan_ids: list[str] = []
    fit_default = ""
    vram_gb = 0
    if servers:
        say("Found running model servers on this machine:")
        for i, (label, url, ids) in enumerate(servers, 1):
            say(f"  {i}) {label}  {url}  ({len(ids)} model(s) listed)")
        say("  0) none of these -- use a hosted API (DeepSeek, OpenAI, ...)")
        choice = _live_config()._ask("Choose a server", str(len(servers)) if len(servers) == 1 else "1")
        if choice == "0":
            hosted = True
        else:
            try:
                label, base_url, ids = servers[int(choice) - 1]
            except (ValueError, IndexError):
                raise ConfigError(f"not a valid server choice: {choice!r}")
            ids = [str(m) for m in (ids or []) if str(m).strip()]
            # Hosted APIs need no GPU VRAM on this machine (CLI-02): never ask
            # for it. For a local server ask VRAM before selecting a model so
            # the default is the hardware-fit choice, not blind ids[0].
            if not hosted:
                vram_gb = _gb(
                    "GPU VRAM on the model server, in GB (total GPU memory; "
                    "auto-fit uses it to size the context window)", "8")
            if ids:
                from .. import setup_wizard
                fit_default = setup_wizard.pick_fit_model(
                    ids, vram_gb=vram_gb or None)
                say("Models that server reports:")
                for i, m in enumerate(ids, 1):
                    say(f"  {i}) {m}")
                if fit_default:
                    say(f"  Recommended fit for {vram_gb} GB VRAM: {fit_default}")
                if len(ids) > 1:
                    ans = _live_config()._ask("Add a profile for every model listed "
                               "(recommended)? [Y/n]", "y")
                    if ans.lower() != "n":
                        scan = True
                        scan_label, scan_url, scan_ids = label, base_url, ids
                        model = fit_default or ids[0]
                if not scan:
                    fallback = fit_default or ids[0]
                    pick = _live_config()._ask("Which model should Pedacito use?", fallback)
                    try:
                        model = ids[int(pick) - 1]
                    except (ValueError, IndexError):
                        model = pick          # allow typing an id not currently listed
            else:
                model = _live_config()._ask("Model name (exactly as the server reports it)")
    else:
        say("No local model server (LM Studio, Ollama, Lemonade, llama.cpp) "
            "answered on localhost.")
        hosted = _live_config()._ask("Is this a hosted API (DeepSeek/OpenAI-style)? [Y/n]"
                      ).lower() != "n"

    if hosted:
        base_url = _live_config()._ask("API base URL", "https://api.deepseek.com/v1")
        api_key_env = _live_config()._ask("Env var holding the API key (e.g. DEEPSEEK_API_KEY); "
                           "the key itself is never written to this file")
        model = _live_config()._ask("Model name", "deepseek-chat")
        vram_gb = 0
    elif not servers:
        vram_gb = _gb(
            "GPU VRAM on the model server, in GB (total GPU memory; "
            "auto-fit uses it to size the context window)", "8")

    if not base_url or not model:
        raise ConfigError("base_url and model are mandatory -- setup needs both")

    if scan:
        # Prefer the hardware-fit model as the default profile; the rest of
        # the discovered models are appended below as their own profiles.
        model = fit_default or scan_ids[0]
        base_url = scan_url
        tier = _endpoints._guess_tier(model, {"model": model,
                                   "base_url": base_url}) or "medium"
        scan_extra = [mid for mid in scan_ids if mid != model]
    else:
        tier = "hosted" if hosted else _live_config()._ask(
            "Model size tier -- tiny (3-4B), small (~9B), medium (~14-27B), "
            "large (35B+)",
            "medium")
        if tier not in PRESETS:
            raise ConfigError(f"tier must be one of {', '.join(PRESET_TIERS)}, got {tier!r}")
        scan_extra = []

    from .. import config_editor
    profile_name = config_editor.model_profile_name(model)
    extra: dict = {}
    if api_key_env:
        extra["api_key_env"] = api_key_env
    if hosted and not _is_claude_endpoint(base_url, model):
        # Most hosted APIs reject json_schema; Claude's OpenAI-compat endpoint
        # rejects json_object instead, so it must stay at the schema default.
        extra["json_mode"] = "object"
    body, profile_name = config_editor.starter_config_text(
        base_url, model, profile_name=profile_name, tier=tier,
        vram_gb=None if hosted else vram_gb, extra=extra, template=TEMPLATE)

    if scan_extra:
        entries = [{"model": mid, "base_url": scan_url,
                    "server_label": scan_label,
                    "tier": _endpoints._guess_tier(mid, {"model": mid,
                                               "base_url": scan_url}) or "medium",
                    "vram_gb": vram_gb} for mid in scan_extra]
        body = config_editor.upsert_profiles(body, entries)

    # Validate before touching the user's file.
    probe = p.with_suffix(".toml.setup-probe") if p.parent.exists() else \
        Path("pedacito-setup-probe.toml")
    try:
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text(body, encoding="utf-8")
        # Validate without diagnostics chatter: the just-generated starter
        # must not print budget-overflow warnings that auto-fit resolves.
        _live_config().load(
            explicit=probe, use_env=False, require_hardware=False,
            warn_budgets=False, upgrade_user_config=False)
    finally:
        try:
            probe.unlink()
        except OSError:
            pass

    if p.exists():
        backup = p.with_name(p.name + ".bak")
        backup.write_bytes(p.read_bytes())
        say(f"(previous config saved to {backup})")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    say()
    say(f"Wrote {p}")
    if scan:
        say(f"  server   = {scan_label}  ({scan_url})")
        say(f"  profiles = {len(scan_ids)} model(s); default = {profile_name}")
        if not hosted:
            say(f"  vram_gb  = {vram_gb}")
    else:
        say(f"  base_url = {base_url}")
        say(f"  model    = {model}")
        if not hosted:
            say(f"  vram_gb  = {vram_gb}")
        say(f"  tier     = {tier}"
            + ("  (api_key_env set)" if api_key_env else ""))
    say("Test it any time with:  pedacito config --check")
    return p


# Keys that belong to the USER's machine: which model server to reach, which
# model to send it, how much VRAM it has, and which profile answers for every
# project. They are mandatory in the user starter, and wrong in a project file.
_USER_SCOPE_KEYS = ('base_url = "http://localhost:1234/v1"',
                    'model    = "REPLACE_WITH_MODEL_ID"',
                    "vram_gb = 8")


_PROJECT_HEADER = """\
# Pedacito project configuration.
#
# This file layers OVER the user config, so it only needs the settings that
# differ for this repository. The server, model, vram_gb and default_profile
# lines below are commented out on purpose: a project file that names them
# silently replaces the model the user picked, and its placeholder profile
# points at a server that does not exist here.
#
# Settings that run something are ignored until you read this file and run
# `pedacito trust`: hooks, mcp_servers, auto_verify, test_command, allow_serve,
# allow_lsp, lsp_servers, lsp_diagnostics_gate, api_oracle_exec, shadow_tests,
# the sandbox settings, and the capability toggles allow_shell, allow_write,
# allow_browser, allow_screenshots, enable_mcp and allow_mcp. They are shown
# commented out here: active defaults would warn on every load, and once trusted
# they would overrule the capabilities you granted at user scope.
# Uncomment only the ones this repository genuinely needs. Everything else in
# this file applies immediately.
#
"""


def _is_exec_line(line: str) -> bool:
    """Whether a starter line assigns an EXEC_FIELDS setting."""
    if "=" not in line:
        return False
    return line.split("=", 1)[0].strip() in EXEC_FIELDS


def project_template() -> str:
    """`TEMPLATE` with the user-scope and execution-capable keys commented out
    and a project header, for writing a per-project starter. An active
    execution field at its default would warn on every load while untrusted,
    and would revoke a user-granted capability once the file is trusted."""
    out: list[str] = []
    for line in TEMPLATE.splitlines():
        if line.strip() in _USER_SCOPE_KEYS or _is_exec_line(line):
            out.append("# " + line)
        else:
            out.append(line)
    return _PROJECT_HEADER + "\n".join(out) + "\n"


def write_template(path: Path | None = None, force: bool = False) -> Path:
    """Write the starter template to `path` (default: USER_CONFIG); refuses to
    overwrite an existing file unless `force`. A project-scoped path gets the
    overrides-only form, never the user starter's server and profile."""
    p = path or _live_config().USER_CONFIG
    if p.exists() and not force:
        raise ConfigError(f"{p} already exists; pass --force to overwrite")
    text = TEMPLATE
    if is_project_config_path(p):
        text = project_template()
        if _live_config().USER_CONFIG.exists():
            print(f"[config] {p} is a project config: it overrides "
                  f"{_live_config().USER_CONFIG}, so the server, model and profile lines are "
                  "left commented. Uncomment them only when this repository "
                  "truly needs its own model.", file=sys.stderr)
    from .. import isolation as _isolation
    with _isolation.owner_config_change():
        p.parent.mkdir(parents=True, exist_ok=True)
        _isolation.owner_write_bytes(p, text.encode("utf-8"), mode=0o600)
    return p
