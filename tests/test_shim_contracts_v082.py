"""WP-8204b: compatibility-shim ownership contracts.

Guards the documented public ``__all__`` contracts of the three compatibility
facades (``pedacito.agent``, ``pedacito.llm``, ``pedacito.config``) and the
categorized ``scripts/dead_code_allowlist.json`` schema (v2) consumed by
``scripts/quality_gate.py --dead-code``.

The pinned caller surfaces below were surveyed from every ``pedacito/``,
``tests/`` and ``scripts/`` import, attribute access and monkeypatch of the
three facades. They enforce the WP-8204b behavior-preservation rule: every
symbol any real caller uses must keep resolving, whether or not it is part of
the public ``__all__`` contract.
"""
from __future__ import annotations

import importlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import quality_gate  # noqa: E402

ALLOWLIST_PATH = ROOT / "scripts" / "dead_code_allowlist.json"
REQUIRED_CATEGORIES = ("public_api", "dynamic_cli_entrypoint", "test_helper")

FACADES = ("pedacito.agent", "pedacito.llm", "pedacito.config")

# Public symbols imported / accessed by real callers (AST survey of pedacito/,
# tests/ and scripts/). Each must be part of the documented __all__ contract.
PUBLIC_CALLERS = {
    "pedacito.agent": {
        "ANSWER_SYSTEM", "Agent", "EDIT_FORMAT", "EvidenceStore",
        "FEWSHOT_HEADER", "FEWSHOT_USER0_READ_LINES", "FLAT_HINT",
        "GATHER_BASE", "RANKED_HINT", "TOOL_HELP", "dispatch",
        "fewshot_actions", "fewshot_block", "fewshot_enabled",
        "parse_edit_intents", "sha256_text",
    },
    "pedacito.llm": {
        "BudgetExceeded", "BudgetExhausted", "CHARS_PER_TOKEN", "CallTiming",
        "CancelledError", "CircuitOpenError", "ContextOverflowError",
        "IMAGE_TOKENS_ESTIMATE", "LLMClient", "LLMError", "ModelLoadError",
        "RetryPolicy", "RunCancelledError", "SecretConfirmationRequired",
        "TemplateError", "dedupe_stream_chunks", "effort_transport_fields",
        "estimate_messages", "estimate_tokens", "extract_content",
        "fold_system", "is_external_provider", "merge_consecutive",
        "one_shot_completion", "parse_model_effort", "parse_retry_after",
        "repair_truncated_json", "requests", "resolve_effective_effort",
        "runtime_capability_evidence", "schema_example_with",
        "strip_reasoning", "thinking_off_fields", "thinking_suffix_for",
        "timing_record", "unload_model",
    },
    "pedacito.config": {
        "Config", "ConfigError", "EXEC_FIELDS", "NOTIFY_EVENTS", "PRESETS",
        "PRESET_TIERS", "PROJECT_CONFIG_NAMES", "REFERENCE_ANNOTATION_HEADER",
        "REFERENCE_TEMPLATE", "RETIRED_FIELDS", "SPECIALTIES", "TEMPLATE",
        "TRUST_FILE", "USER_CONFIG", "USER_STATE_DIR", "USER_THEMES",
        "add_project_shell_pattern", "apply_local_moe_defaults",
        "apply_safe_mode", "atomic_edits_enabled", "auto_fit",
        "budget_warnings", "capability_profile", "cost_blind_warning",
        "discover_servers", "effective_creative_temperature",
        "effective_tier", "fill_default_prices", "find_project_config",
        "hardware_context_tokens", "interactive_setup", "is_hosted",
        "is_local_moe", "is_project_config_path", "is_sparse_moe",
        "is_trusted", "kv_quant_bits", "load", "local_moe_output_budget",
        "missing_hardware", "normalize_specialty", "project_template",
        "resolve_execution_mode", "trust_project", "user_config_dir",
        "validate_utf8_toml", "write_template", "xdg_shadow_note",
    },
}

# Private compatibility re-exports used by real callers (mostly tests). They
# are NOT public contract members, but must keep resolving from the facade.
PRIVATE_COMPAT = {
    "pedacito.agent": {
        "_MAX_MALFORMED_STEPS", "_MAX_PAYLOAD_CUTS", "_NUMBERED_LINE_RX",
        "_PATH_LINE_RE", "_READ_HEAD_RX", "_READ_STEP_REFETCH",
        "_clause_names_file", "_compact", "_compact_result_marker",
        "_delivered_end", "_detect_oscillation", "_diagnostic_pins",
        "_evict_duplicate_reads", "_evict_overflow_turns",
        "_first_seen_spans", "_fold_spans", "_gate_flagged_files",
        "_is_prose_doc", "_oscillation_key", "_subtract_spans",
        "_trim_gathered", "_unusable_continuation",
    },
    "pedacito.llm": {
        "_ACCEL_CAPS", "_HOSTED_SAMPLING_KEYS", "_JSON_CAPS",
        "_MAX_RATE_LIMIT_RETRIES", "_MODE_CACHE_TTL",
        "_PROTECTED_SAMPLER_KEYS", "_STREAM_BLOCK_DONE_RE",
        "_TOKENIZER_SAMPLE", "_Transient", "_accel_caps", "_always_thinks",
        "_api_key", "_append_message_text", "_close", "_deny_accel_cap",
        "_deny_json_cap", "_hosted_sampling", "_is_local_server",
        "_json_caps", "_load_mode_cache", "_omit_hosted_temp",
        "_retry_after", "_save_mode_cache", "_schema_example",
        "_server_root",
    },
    "pedacito.config": {
        "_ENUM_FIELDS", "_FIELDS", "_KV_QUANT_BITS", "_LOCAL_HOSTS",
        "_SECTIONS", "_apply_preset", "_ask", "_coerce", "_drop_untrusted",
        "_endpoint_is_local", "_flatten", "_guess_tier", "_hostname",
        "_is_explicit_limit", "_normalise_kv_quant", "_parse_env", "_read",
        "_toml_literal", "_trust_path", "_user_config_dir",
        "_user_state_dir", "_warned_untrusted",
    },
}

# Stdlib monkeypatch seams and structural submodule attributes: importable
# compatibility plumbing, intentionally excluded from the flat __all__.
SEAMS_AND_SUBMODULES = {
    "pedacito.agent": {"time"},
    "pedacito.llm": {
        "time", "random",
        "client", "errors", "tokens", "streaming", "caching", "routing",
    },
    "pedacito.config": {
        "paths", "schema", "endpoints", "budgets", "loader", "templates",
    },
}


def _facade(name: str):
    return importlib.import_module(name)


# ----------------------------------------------------------- facade contracts
@pytest.mark.parametrize("facade", FACADES)
def test_facade_all_is_public_unique_and_resolves(facade):
    mod = _facade(facade)
    exported = getattr(mod, "__all__", None)
    assert isinstance(exported, (list, tuple)), f"{facade} must define __all__"
    assert exported, f"{facade}.__all__ must not be empty"
    assert all(isinstance(n, str) for n in exported)
    assert len(set(exported)) == len(exported), f"{facade}.__all__ has duplicates"
    leaks = [n for n in exported if n.startswith("_")]
    assert leaks == [], f"{facade}.__all__ leaks private names: {leaks}"
    for name in exported:
        getattr(mod, name)  # every documented public symbol resolves cleanly


@pytest.mark.parametrize("facade", FACADES)
def test_facade_star_import_surface_matches_all(facade):
    mod = _facade(facade)
    ns: dict = {}
    exec(f"from {facade} import *", ns)  # noqa: S102 -- contract probe
    ns.pop("__builtins__", None)
    assert set(ns) == set(mod.__all__)


@pytest.mark.parametrize("facade", FACADES)
def test_facade_public_contract_covers_real_callers(facade):
    mod = _facade(facade)
    missing = PUBLIC_CALLERS[facade] - set(mod.__all__)
    assert missing == set(), f"{facade}.__all__ omits public caller symbols: {sorted(missing)}"


@pytest.mark.parametrize("facade", FACADES)
def test_facade_private_compat_and_seams_still_resolve(facade):
    """Behavior preservation: every private re-export, stdlib seam and
    submodule attribute any caller relies on stays importable, even though
    it is not part of the public __all__ contract."""
    mod = _facade(facade)
    for name in sorted(PRIVATE_COMPAT[facade] | SEAMS_AND_SUBMODULES[facade]):
        getattr(mod, name)
    overlap = set(mod.__all__) & SEAMS_AND_SUBMODULES[facade]
    assert overlap == set(), f"{facade}.__all__ must stay a flat symbol contract: {overlap}"


@pytest.mark.parametrize("facade", FACADES)
def test_facade_docstring_documents_the_contract(facade):
    mod = _facade(facade)
    assert mod.__doc__ and "__all__" in mod.__doc__, (
        f"{facade} docstring must document the __all__ public contract"
    )


def test_llm_requests_seam_stays_lazy():
    """`import pedacito.llm` never loads or binds `requests`; the public
    attribute resolves through the module __getattr__ on demand."""
    probe = (
        "import sys\n"
        "import pedacito.llm as m\n"
        "assert 'requests' not in vars(m), 'requests eagerly bound'\n"
        "assert 'requests' not in sys.modules, 'requests eagerly loaded'\n"
        "r = m.requests\n"
        "assert r.__name__ == 'requests'\n"
        "assert 'requests' not in vars(m), 'getattr cached into module dict'\n"
        "print('ok')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], cwd=str(ROOT), shell=False,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines()[-1] == "ok"


# ------------------------------------------------- categorized allowlist (v2)
def _raw_allowlist() -> dict:
    return json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))


def test_allowlist_has_required_categories_and_valid_structure():
    data = _raw_allowlist()
    assert data["schema_version"] == 2
    categories = data["categories"]
    assert set(categories) == set(REQUIRED_CATEGORIES)
    symbol_key_re = re.compile(r"[A-Za-z_][A-Za-z0-9_/]*\.py::[A-Za-z_]\w*")
    module_key_re = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
    seen_modules: dict[str, str] = {}
    seen_symbols: dict[str, str] = {}
    for cat in REQUIRED_CATEGORIES:
        section = categories[cat]
        assert isinstance(section, dict), cat
        assert set(section) <= {"modules", "symbols"}, cat
        modules = section.get("modules", {})
        symbols = section.get("symbols", {})
        assert isinstance(modules, dict) and isinstance(symbols, dict), cat
        for key, reason in modules.items():
            assert module_key_re.fullmatch(key), (cat, key)
            assert isinstance(reason, str) and reason.strip(), (cat, key)
            assert key not in seen_modules, f"module {key} duplicated across sections"
            seen_modules[key] = cat
        for key, reason in symbols.items():
            assert symbol_key_re.fullmatch(key), (cat, key)
            assert isinstance(reason, str) and reason.strip(), (cat, key)
            assert key not in seen_symbols, f"symbol {key} duplicated across sections"
            seen_symbols[key] = cat
    assert seen_modules and seen_symbols


def test_allowlist_loader_flattens_categories_to_legacy_views():
    data = _raw_allowlist()
    loaded = quality_gate.load_dead_code_allowlist(ALLOWLIST_PATH)
    flat_modules: dict = {}
    flat_symbols: dict = {}
    for cat in REQUIRED_CATEGORIES:
        flat_modules.update(data["categories"][cat].get("modules", {}))
        flat_symbols.update(data["categories"][cat].get("symbols", {}))
    assert loaded["modules"] == flat_modules
    assert loaded["symbols"] == flat_symbols
    assert loaded["categories"] == data["categories"]


def test_allowlist_entries_land_in_expected_sections():
    categories = _raw_allowlist()["categories"]
    assert "pedacito.sdk" in categories["public_api"]["modules"]
    assert "pedacito.sdk.conformance" in categories["public_api"]["modules"]
    for key in (
        "pedacito/edits/apply_group.py::duplicate_tail_refusal",
        "pedacito/sandbox_win.py::run_sandboxed",
        "pedacito/sandbox_win.py::JOBOBJECT_BASIC_UI_RESTRICTIONS",
    ):
        assert key in categories["public_api"]["symbols"], key
    for key in (
        "pedacito/cli/cmd_ops.py::_cmd_audit",
        "pedacito/cli/cmd_state.py::_cmd_tree",
        "pedacito/config/templates.py::interactive_setup",
        "pedacito/importers.py::plan_import",
        "pedacito/roles.py::describe",
    ):
        assert key in categories["dynamic_cli_entrypoint"]["symbols"], key
    for key in (
        "pedacito/chunker_ts.py::_clear_parsers",
        "pedacito/index.py::_chunk_file",
        "pedacito/watcher.py::reset_watch_warnings",
        "pedacito/proc.py::kill_tree",
        "pedacito/sandbox.py::reset_linux_probe",
    ):
        assert key in categories["test_helper"]["symbols"], key


def test_allowlist_v1_flat_schema_still_supported(tmp_path):
    legacy = {
        "schema_version": 1,
        "modules": {"pedacito.sdk": "public_api / SDK"},
        "symbols": {"pedacito/cli.py::_synthetic_dead_fn": "synthetic"},
    }
    path = tmp_path / "dead_code_allowlist.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    loaded = quality_gate.load_dead_code_allowlist(path)
    assert loaded["modules"] == legacy["modules"]
    assert loaded["symbols"] == legacy["symbols"]


def _write_synthetic_pkg(tmp_path: Path) -> Path:
    pkg = tmp_path / "pedacito"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('"""Synthetic package."""\n', encoding="utf-8")
    (pkg / "cli.py").write_text(
        "def main() -> int:\n    return 0\n\n"
        "def _synthetic_dead_fn() -> int:\n    return 42\n",
        encoding="utf-8",
    )
    (pkg / "orphan.py").write_text(
        '"""Orphan module."""\n\nVALUE = 1\n', encoding="utf-8"
    )
    return tmp_path


def _v2_payload() -> dict:
    return {
        "schema_version": 2,
        "categories": {
            "public_api": {"modules": {}, "symbols": {}},
            "dynamic_cli_entrypoint": {"modules": {}, "symbols": {}},
            "test_helper": {"modules": {}, "symbols": {}},
        },
    }


def test_dead_code_gate_consumes_categorized_allowlist(tmp_path):
    root = _write_synthetic_pkg(tmp_path)
    allow_file = tmp_path / "dead_code_allowlist.json"

    # Unallowlisted: the sweep flags the dead function and the orphan module.
    allow_file.write_text(json.dumps(_v2_payload()), encoding="utf-8")
    res = quality_gate.check_dead_code(root, allow_file, use_vulture=False)
    assert res["ok"] is False
    assert [s["symbol"] for s in res["unreachable_symbols"]] == [
        "pedacito/cli.py::_synthetic_dead_fn"
    ]
    assert [m["module"] for m in res["unreachable_modules"]] == ["pedacito.orphan"]

    # Categorized entries bypass exactly like the legacy flat allowlist.
    payload = _v2_payload()
    payload["categories"]["test_helper"]["symbols"][
        "pedacito/cli.py::_synthetic_dead_fn"
    ] = "synthetic test helper"
    payload["categories"]["public_api"]["modules"]["pedacito.orphan"] = (
        "synthetic public module"
    )
    allow_file.write_text(json.dumps(payload), encoding="utf-8")
    res = quality_gate.check_dead_code(root, allow_file, use_vulture=False)
    assert res["ok"] is True, res
    assert res["allowlisted_modules"] == 1
    assert res["allowlisted_symbols"] == 1
    assert res["allowlist_categories"] == {
        "public_api": {"modules": 1, "symbols": 0},
        "dynamic_cli_entrypoint": {"modules": 0, "symbols": 0},
        "test_helper": {"modules": 0, "symbols": 1},
    }

    # Backwards compatibility: the same exemptions in a flat v1 file.
    allow_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "modules": {"pedacito.orphan": "synthetic public module"},
                "symbols": {"pedacito/cli.py::_synthetic_dead_fn": "synthetic"},
            }
        ),
        encoding="utf-8",
    )
    res = quality_gate.check_dead_code(root, allow_file, use_vulture=False)
    assert res["ok"] is True, res
    assert res["allowlist_categories"] is None


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_category",
        "unknown_category",
        "duplicate_symbol_across_sections",
        "duplicate_module_across_sections",
        "bad_symbol_key",
        "bad_module_key",
        "empty_reason",
        "non_dict_section",
        "unknown_section_key",
        "missing_categories",
        "bad_schema_version",
    ],
)
def test_allowlist_loader_rejects_invalid_v2(tmp_path, mutation):
    payload = _v2_payload()
    cats = payload["categories"]
    if mutation == "missing_category":
        del cats["test_helper"]
    elif mutation == "unknown_category":
        cats["platform_api"] = {"modules": {}, "symbols": {}}
    elif mutation == "duplicate_symbol_across_sections":
        cats["public_api"]["symbols"]["pedacito/x.py::dup"] = "one"
        cats["test_helper"]["symbols"]["pedacito/x.py::dup"] = "two"
    elif mutation == "duplicate_module_across_sections":
        cats["public_api"]["modules"]["pedacito.dup"] = "one"
        cats["test_helper"]["modules"]["pedacito.dup"] = "two"
    elif mutation == "bad_symbol_key":
        cats["test_helper"]["symbols"]["pedacito/x.py"] = "missing ::name"
    elif mutation == "bad_module_key":
        cats["public_api"]["modules"]["not a module!"] = "bad key"
    elif mutation == "empty_reason":
        cats["test_helper"]["symbols"]["pedacito/x.py::fn"] = "   "
    elif mutation == "non_dict_section":
        cats["test_helper"] = []
    elif mutation == "unknown_section_key":
        cats["test_helper"]["description"] = "not allowed"
    elif mutation == "missing_categories":
        del payload["categories"]
    elif mutation == "bad_schema_version":
        payload["schema_version"] = 3
    path = tmp_path / "dead_code_allowlist.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        quality_gate.load_dead_code_allowlist(path)


def test_allowlist_loader_rejects_duplicate_json_keys(tmp_path):
    path = tmp_path / "dead_code_allowlist.json"
    path.write_text(
        '{"schema_version": 2, "categories": {'
        '"public_api": {"modules": {}, "symbols": {}},'
        '"dynamic_cli_entrypoint": {"modules": {}, "symbols": {}},'
        '"test_helper": {"modules": {}, "symbols": {'
        '"pedacito/x.py::fn": "one", "pedacito/x.py::fn": "two"}}}}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate key"):
        quality_gate.load_dead_code_allowlist(path)
