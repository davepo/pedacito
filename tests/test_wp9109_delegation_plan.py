"""WP-9109 Task 9A tests: immutable DelegationRunPlan, profile resolution,
authority & cost contracts, compact profile roster, backwards-compatible `task`
schema extension, and Gate 4 prompt-token cap verification."""

from __future__ import annotations

import json
import threading
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from pedacito import delegation_plan as dp
from pedacito import interleaved, policy as policy_mod, prompts, session_ctx, tools
from pedacito.agent import GATHER_BASE
from pedacito.config import Config
from pedacito.llm import estimate_tokens
from pedacito.tools import schema as schema_mod


def _multi_profile_cfg(
    *,
    allow_subagents: bool = True,
    auto_route_allow_hosted: bool = True,
    allow_write: bool = True,
    allow_shell: bool = True,
    max_cost: float = 0.0,
) -> Config:
    cfg = Config()
    cfg.active_profile = "qwen35_local"
    cfg.base_url = "http://127.0.0.1:8080/v1"
    cfg.model = "Qwen3.5-35B-A3B"
    cfg.allow_subagents = allow_subagents
    cfg.auto_route_allow_hosted = auto_route_allow_hosted
    cfg.allow_write = allow_write
    cfg.allow_shell = allow_shell
    cfg.max_cost = max_cost
    cfg.profiles = {
        "qwen35_local": {
            "model": "Qwen3.5-35B-A3B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["Qwen 35B"],
        },
        "qwen27_local": {
            "model": "Qwen3-27B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["Qwen 27B"],
        },
        "deepseek_strata": {
            "model": "DeepSeek-Flash",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["DeepSeek Flash"],
        },
        "gemini_hydrogen": {
            "model": "gemini-4-hydrogen",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "provider": "gemini",
            "api_key": "test-gemini-key",
            "supported_thinking_levels": ["low", "medium", "high"],
            "price_input_per_mtok": 0.50,
            "price_output_per_mtok": 2.00,
            "aliases": ["Gemini Hydrogen"],
        },
    }
    return cfg


# --------------------------------------------------------------------------- #
# 1. Default-chat multi-stage prompt -> exact parent + worker resolution
# --------------------------------------------------------------------------- #


def test_default_chat_prompt_resolves_parent_workers_and_is_immutable():
    cfg = _multi_profile_cfg()
    prompt = (
        "Refactor the project in stages. Have local Qwen 35B orchestrate and "
        "delegate to a separate Qwen 35B worker, Qwen 27B and DeepSeek Flash "
        "on local Strata. Have hosted Gemini Hydrogen review at low effort. "
        "Preserve my edits, run the project checks and finish unattended."
    )
    plan = dp.build_delegation_plan(cfg, prompt)

    assert plan.valid, f"unexpected issues: {plan.issues}"
    assert plan.execution_mode == "auto"
    assert plan.preserve_user_edits is True
    assert plan.authority.unattended is True
    assert plan.verification_command == "python -m pytest"

    # Parent bound before planning
    assert plan.parent.profile_name == "qwen35_local"
    assert plan.parent.is_hosted is False

    # Workers resolved cleanly with exact profile IDs & roles
    assert len(plan.workers) == 4
    w_q35, w_q27, w_ds, w_gem = plan.workers
    assert (w_q35.profile.profile_name, w_q35.role, w_q35.separate_instance) == (
        "qwen35_local", "general", True
    )
    assert (w_q27.profile.profile_name, w_q27.role) == ("qwen27_local", "general")
    assert (w_ds.profile.profile_name, w_ds.role, w_ds.profile.is_hosted) == (
        "deepseek_strata", "general", False
    )
    assert (w_gem.profile.profile_name, w_gem.role, w_gem.profile.is_hosted) == (
        "gemini_hydrogen", "verifier", True
    )
    assert w_gem.profile.thinking_effort == "low"
    assert w_gem.independent_verification is True
    # Verifier depends on prior coding workers
    assert set(w_gem.depends_on) == {w_q35.worker_id, w_q27.worker_id, w_ds.worker_id}

    # Immutability check
    with pytest.raises(FrozenInstanceError):
        plan.execution_mode = "task"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        plan.workers[0].role = "explore"  # type: ignore[misc]


def test_spanish_prompt_delegation_parsing():
    cfg = _multi_profile_cfg()
    prompt = (
        "Refactorizar el proyecto en etapas. Haz que local Qwen 35B orqueste y "
        "delegar a Qwen 27B y DeepSeek Flash on local Strata. "
        "Haz que hosted Gemini Hydrogen revise con esfuerzo bajo. "
        "Preservar mis cambios, ejecutar las pruebas y terminar sin supervisión."
    )
    plan = dp.build_delegation_plan(cfg, prompt)
    assert plan.valid, f"unexpected issues: {plan.issues}"
    assert plan.execution_mode == "auto"
    assert plan.parent.profile_name == "qwen35_local"
    assert [w.profile.profile_name for w in plan.workers] == [
        "qwen27_local", "deepseek_strata", "gemini_hydrogen"
    ]
    assert plan.workers[-1].role == "verifier"
    assert plan.workers[-1].profile.thinking_effort == "low"


# --------------------------------------------------------------------------- #
# 2. Pre-edit refusals: ambiguous, missing, unavailable, effort, credentials
# --------------------------------------------------------------------------- #


def test_ambiguous_and_missing_profiles_refused_before_edits():
    cfg = _multi_profile_cfg()
    cfg.profiles["qwen35_local"].pop("aliases", None)
    cfg.profiles["qwen35_alt"] = {
        "model": "Qwen3.5-35B-Instruct",
        "base_url": "http://127.0.0.1:8081/v1",
        "provider": "openai",
    }
    # Ambiguous "Qwen 35B" matches both qwen35_local and qwen35_alt
    res, issues = dp.resolve_profile_ref(cfg, "Qwen 35B")
    assert res is None
    assert any(i.code == "ambiguous_profile" and i.blocking for i in issues)

    # Missing profile
    plan_missing = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen27_local",
        workers=[{"profile": "NonExistent 99B", "role": "explore", "brief": "scan"}],
    )
    assert not plan_missing.valid
    assert any(i.code == "missing_profile" for i in plan_missing.blocking_issues)


def test_unavailable_profile_unsupported_effort_and_missing_credentials():
    cfg = _multi_profile_cfg()
    # Remove api_key from hosted profile
    cfg.profiles["gemini_hydrogen"].pop("api_key", None)

    plan = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen35_local",
        workers=[
            {"profile": "qwen27_local", "role": "explore", "brief": "inspect"},
            {
                "profile": "gemini_hydrogen",
                "role": "verifier",
                "thinking_effort": "xhigh",  # not in ["low", "medium", "high"]
                "brief": "review",
            },
        ],
        available_profiles={"qwen35_local": True, "qwen27_local": False, "gemini_hydrogen": True},
        env={},  # no GEMINI_API_KEY in env
    )
    assert not plan.valid
    codes = {i.code for i in plan.blocking_issues}
    assert "unavailable_profile" in codes
    assert "unsupported_thinking_effort" in codes
    assert "missing_credentials" in codes


# --------------------------------------------------------------------------- #
# 3. A2: auto_route_allow_hosted=False & local-named-like-cloud stays local
# --------------------------------------------------------------------------- #


def test_a2_auto_route_allow_hosted_false_blocks_hosted_delegation():
    cfg = _multi_profile_cfg(auto_route_allow_hosted=False)
    plan = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen35_local",
        workers=[
            {"profile": "qwen27_local", "role": "general", "brief": "edit"},
            {"profile": "gemini_hydrogen", "role": "verifier", "brief": "review"},
        ],
    )
    assert not plan.valid
    assert any(
        i.code == "hosted_denied" and i.subject == "gemini_hydrogen"
        for i in plan.blocking_issues
    )
    assert "auto_route_allow_hosted" in plan.authority.missing_authorities


def test_a2_local_endpoint_named_like_cloud_model_stays_local(monkeypatch):
    # Public provider keys present in environment (A2 wargame condition)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-public-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-live-public-key")

    cfg = _multi_profile_cfg(auto_route_allow_hosted=False)
    cfg.profiles["local_gpt4o"] = {
        "model": "gpt-4o",
        "base_url": "http://127.0.0.1:8080/v1",
        "provider": "openai",
    }

    assert dp.profile_endpoint_is_hosted(cfg, "deepseek_strata") is False
    assert dp.profile_endpoint_is_hosted(cfg, "local_gpt4o") is False

    plan = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen35_local",
        workers=[
            {"profile": "deepseek_strata", "role": "general", "brief": "refactor"},
            {"profile": "local_gpt4o", "role": "verifier", "brief": "verify"},
        ],
        local_only=True,
    )
    assert plan.valid, f"local-named-like-cloud should pass local_only: {plan.issues}"
    assert plan.hosted_profiles == ()
    assert set(plan.local_profiles) == {"qwen35_local", "deepseek_strata", "local_gpt4o"}


def test_a2_hosted_provider_without_base_url_never_inherits_local_url():
    """A hosted provider that omits ``base_url`` is hosted, even when
    ``cfg.base_url`` is a local endpoint (A2 isolation-bypass guard)."""
    cfg = _multi_profile_cfg()          # cfg.base_url == http://127.0.0.1:8080/v1
    assert dp.profile_endpoint_is_hosted(cfg, "gemini_hydrogen") is True
    for provider in ("gemini", "openai", "deepseek", "anthropic",
                     "openrouter", "qwen", "groq"):
        cfg.profiles[f"{provider}_no_url"] = {"provider": provider,
                                               "model": "cloud-model"}
        assert dp.profile_endpoint_is_hosted(cfg, f"{provider}_no_url") is True, \
            f"{provider} without base_url must be hosted, not local"

    # local_only still refuses those hosted profiles (no local fallback).
    plan = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen35_local",
        workers=[{"profile": "gemini_no_url", "role": "verifier",
                  "brief": "review"}],
        local_only=True,
    )
    assert not plan.valid
    assert any(i.code == "hosted_denied" and i.subject == "gemini_no_url"
               for i in plan.blocking_issues)


# --------------------------------------------------------------------------- #
# 4. Strict child policy narrowing & honesty (no parent-fallback verification)
# --------------------------------------------------------------------------- #


def test_child_policy_narrowing_and_role_gates(tmp_path: Path):
    cfg = _multi_profile_cfg(allow_subagents=True, allow_write=True)
    cfg._root = str(tmp_path)
    parent_pol = policy_mod.PolicyEngine(cfg, root=tmp_path)

    # explore & verifier are ALWAYS read-only (plan)
    exp_pol = dp.derive_child_policy(parent_pol, cfg, "explore", evidence_scope=("src/a.py",))
    ver_pol = dp.derive_child_policy(parent_pol, cfg, "verifier")
    assert exp_pol.mode == "plan"
    assert ver_pol.mode == "plan"

    # evidence_scope enforced at policy layer
    out_of_scope = exp_pol.evaluate(policy_mod.PolicyRequest("read", "src/other.py"))
    assert out_of_scope.decision == "deny"
    assert out_of_scope.matched_rule == "evidence_scope"

    # general denied when allow_subagents=False, safe_mode=True, or plan mode
    cfg_no_sub = _multi_profile_cfg(allow_subagents=False)
    with pytest.raises(PermissionError, match="allow_subagents"):
        dp.derive_child_policy(parent_pol, cfg_no_sub, "general")

    cfg_safe = _multi_profile_cfg(allow_subagents=True)
    cfg_safe.safe_mode = True
    with pytest.raises(PermissionError, match="safe_mode"):
        dp.derive_child_policy(parent_pol, cfg_safe, "general")

    cfg_plan = _multi_profile_cfg(allow_subagents=True)
    cfg_plan.permission_mode = "plan"
    with pytest.raises(PermissionError, match="read-only/plan"):
        dp.derive_child_policy(parent_pol, cfg_plan, "general")

    # Nested delegation always refused
    cfg_nested = _multi_profile_cfg(allow_subagents=True)
    cfg_nested._depth = 1
    with pytest.raises(PermissionError, match="Nested delegation"):
        dp.derive_child_policy(parent_pol, cfg_nested, "explore")


def test_parent_fallback_never_labeled_independent_verification():
    cfg = _multi_profile_cfg()
    plan = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen35_local",
        workers=[
            # Same profile as parent
            {"profile": "qwen35_local", "role": "verifier", "brief": "self-check"},
            # Same family (qwen) as parent
            {"profile": "qwen27_local", "role": "verifier", "brief": "same-family check"},
            # Cross-family (gemini vs qwen)
            {"profile": "gemini_hydrogen", "role": "verifier", "brief": "cross-family check"},
        ],
    )
    assert plan.valid
    assert plan.workers[0].independent_verification is False
    assert plan.workers[1].independent_verification is False
    assert plan.workers[2].independent_verification is True

    # Requiring independent verification rejects same-family/parent fallback
    plan_strict = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen35_local",
        workers=[
            {
                "profile": "qwen35_local",
                "role": "verifier",
                "brief": "must be independent",
                "require_independent": True,
            },
        ],
    )
    assert not plan_strict.valid
    assert any(i.code == "parent_fallback_not_independent" for i in plan_strict.blocking_issues)


def test_apply_approved_grants_isolates_run_config_and_respects_safe_mode():
    cfg = _multi_profile_cfg(allow_subagents=False, auto_route_allow_hosted=False)
    isolated = dp.apply_approved_grants(cfg, {
        "allow_subagents": True,
        "auto_route_allow_hosted": True,
        "auto_resume_rate_limits": True,
    })
    # Global cfg untouched
    assert cfg.allow_subagents is False
    assert cfg.auto_route_allow_hosted is False
    # Isolated run config updated
    assert isolated.allow_subagents is True
    assert isolated.auto_route_allow_hosted is True
    assert isolated.auto_resume_rate_limits is True

    # safe_mode and local_only cannot be overridden
    cfg.safe_mode = True
    cfg.local_only = True
    locked = dp.apply_approved_grants(cfg, {
        "allow_subagents": True,
        "auto_route_allow_hosted": True,
        "allow_write": True,
    })
    assert locked.allow_subagents is False
    assert locked.auto_route_allow_hosted is False


# --------------------------------------------------------------------------- #
# 5. A1: Strict shared dollar budget (atomic concurrent + refuse unpriced)
# --------------------------------------------------------------------------- #


def test_a1_strict_dollar_budget_refuses_unpriced_and_prevents_concurrent_overspend():
    cfg = _multi_profile_cfg(max_cost=0.05)
    # Remove pricing on hosted profile -> preflight must block
    cfg.profiles["gemini_hydrogen"].pop("price_input_per_mtok")
    cfg.profiles["gemini_hydrogen"].pop("price_output_per_mtok")

    plan_unpriced = dp.build_delegation_plan(
        cfg,
        parent_ref="qwen35_local",
        workers=[{"profile": "gemini_hydrogen", "role": "verifier", "brief": "review"}],
    )
    assert not plan_unpriced.valid
    assert any(i.code == "unpriced_strict_budget" for i in plan_unpriced.blocking_issues)

    # Runtime guard also refuses unpriced hosted call
    budget = session_ctx.RunBudget(max_cost_usd=0.01)
    guard = dp.DelegationBudgetGuard(budget)
    unpriced_prof = plan_unpriced.workers[0].profile
    with pytest.raises(session_ctx.RunBudgetError, match="unknown pricing"):
        guard.reserve(unpriced_prof, input_tokens=1000, max_output_tokens=500)

    # Concurrent atomic reservations under strict $0.01 cap:
    # Each call reserves (10_000 * 0.50 + 1_000 * 2.00) / 1e6 = $0.007.
    # Only ONE of two concurrent workers may succeed; zero overspend!
    priced_cfg = _multi_profile_cfg(max_cost=0.01)
    priced_prof, _ = dp.resolve_profile_ref(priced_cfg, "gemini_hydrogen")
    assert priced_prof is not None
    shared_budget = session_ctx.RunBudget(max_cost_usd=0.01)
    shared_guard = dp.DelegationBudgetGuard(shared_budget)

    barrier = threading.Barrier(2)
    results: list[tuple[str, str | Exception]] = []
    res_lock = threading.Lock()

    def _worker(name: str) -> None:
        barrier.wait()
        try:
            tok = shared_guard.reserve(priced_prof, input_tokens=10_000, max_output_tokens=1_000)
            with res_lock:
                results.append((name, tok))
        except Exception as exc:
            with res_lock:
                results.append((name, exc))

    t1 = threading.Thread(target=_worker, args=("w1",))
    t2 = threading.Thread(target=_worker, args=("w2",))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    ok_tokens = [r for _, r in results if isinstance(r, str)]
    errors = [r for _, r in results if isinstance(r, session_ctx.RunBudgetError)]
    assert len(ok_tokens) == 1
    assert len(errors) == 1
    assert shared_budget.reserved_usd <= shared_budget.max_cost_usd

    # Local worker costs $0.0 and still succeeds under strict cap
    local_prof, _ = dp.resolve_profile_ref(priced_cfg, "qwen27_local")
    assert local_prof is not None
    local_tok = shared_guard.reserve(local_prof, input_tokens=50_000, max_output_tokens=4_000)
    shared_guard.settle(local_tok, 0.0)


# --------------------------------------------------------------------------- #
# 6. Compact orchestrator profile roster (0 tokens when inactive / tiny / small)
# --------------------------------------------------------------------------- #


def test_compact_profile_roster_zero_tokens_when_inactive_or_tiny():
    # Single-model default config -> 0 tokens
    default_cfg = Config()
    assert dp.build_profile_roster(default_cfg) == ""

    # Multi-profile but allow_subagents=False -> 0 tokens
    cfg_off = _multi_profile_cfg(allow_subagents=False)
    assert dp.build_profile_roster(cfg_off) == ""

    # Tiny/small tier -> 0 tokens
    cfg_tiny = _multi_profile_cfg(allow_subagents=True)
    cfg_tiny.prompt_pack = "tiny"
    assert dp.build_profile_roster(cfg_tiny) == ""

    cfg_small = _multi_profile_cfg(allow_subagents=True)
    cfg_small.active_tier = "small"
    assert dp.build_profile_roster(cfg_small) == ""

    # Active multi-profile orchestration with auto_route_allow_hosted=False -> local only
    cfg_local = _multi_profile_cfg(allow_subagents=True, auto_route_allow_hosted=False)
    roster_local = dp.build_profile_roster(cfg_local)
    assert "qwen35_local: Qwen3.5-35B-A3B [local]" in roster_local
    assert "deepseek_strata: DeepSeek-Flash [local]" in roster_local
    assert "gemini_hydrogen" not in roster_local

    # Active with auto_route_allow_hosted=True -> includes hosted clearly tagged
    cfg_both = _multi_profile_cfg(allow_subagents=True, auto_route_allow_hosted=True)
    roster_both = dp.build_profile_roster(cfg_both)
    assert "gemini_hydrogen: gemini-4-hydrogen [hosted]" in roster_both


# --------------------------------------------------------------------------- #
# 7. Backwards-compatible `task` schema extension & Gate 4 prompt-token caps
# --------------------------------------------------------------------------- #


def test_task_schema_backwards_compatible_and_extended_only_when_active():
    # Default Config (allow_subagents=False): extended task fields are ABSENT
    default_schema = tools.schema_for(Config())
    assert "task" in default_schema["properties"]["action"]["enum"]
    for field in ("role", "profile", "evidence_scope", "tasks", "session_id"):
        assert field not in default_schema["properties"]

    # Compact / tiny 4B-14B tier WITHOUT a delegation grant stays compact
    tiny_default = Config()
    tiny_default.prompt_pack = "tiny"
    tiny_default_schema = tools.schema_for(tiny_default)
    for field in ("role", "profile", "evidence_scope", "tasks", "session_id"):
        assert field not in tiny_default_schema["properties"]

    # R4-NEW-01: explicit allow_subagents (or an approved _delegation_plan)
    # must unlock the extended delegation controls on 4B/9B tiers too.
    tiny_cfg = Config()
    tiny_cfg.prompt_pack = "tiny"
    tiny_cfg.allow_subagents = True
    tiny_schema = tools.schema_for(tiny_cfg)
    for field in ("role", "profile", "evidence_scope", "tasks", "session_id"):
        assert field in tiny_schema["properties"]

    tiny_plan = Config()
    tiny_plan.prompt_pack = "small"
    tiny_plan._delegation_plan = object()
    tiny_plan_schema = tools.schema_for(tiny_plan)
    for field in ("role", "profile", "evidence_scope", "tasks", "session_id"):
        assert field in tiny_plan_schema["properties"]

    # Non-compact orchestrator with allow_subagents=True: extended fields present & optional
    orch_cfg = Config()
    orch_cfg.allow_subagents = True
    orch_schema = tools.schema_for(orch_cfg)
    for field in ("role", "profile", "evidence_scope", "tasks", "session_id"):
        assert field in orch_schema["properties"]
        assert field not in orch_schema["required"]  # backwards-compatible!

    # Native function tool schema helper
    compact_fn = schema_mod.task_tool_schema(Config())
    assert list(compact_fn["function"]["parameters"]["properties"].keys()) == ["content"]
    assert compact_fn["function"]["parameters"]["required"] == ["content"]

    ext_fn = schema_mod.task_tool_schema(orch_cfg)
    ext_props = ext_fn["function"]["parameters"]["properties"]
    assert {"content", "role", "profile", "evidence_scope", "tasks", "session_id"} <= set(ext_props)
    assert ext_props["role"]["enum"] == ["explore", "general", "verifier"]

    # Legacy single-string normalization
    norm_legacy = schema_mod.normalize_task_step_args({"content": "who calls retry?"})
    assert norm_legacy["role"] == "explore"
    assert norm_legacy["content"] == "who calls retry?"
    assert norm_legacy["tasks"] == ()

    # Extended batched normalization
    norm_batch = schema_mod.normalize_task_step_args({
        "role": "general",
        "profile": "qwen27_local",
        "evidence_scope": ["pedacito/a.py"],
        "session_id": "sub_1",
        "tasks": [
            {"role": "general", "brief": "fix a", "profile": "qwen27_local", "evidence_scope": ["a.py"]},
            {"role": "verifier", "content": "verify", "profile": "gemini_hydrogen"},
        ],
    })
    assert norm_batch["role"] == "general"
    assert norm_batch["session_id"] == "sub_1"
    assert len(norm_batch["tasks"]) == 2
    assert norm_batch["tasks"][0]["content"] == "fix a"
    assert norm_batch["tasks"][1]["role"] == "verifier"


def test_gate4_prompt_token_caps_strictly_within_v090_baseline():
    """Gate 4 Prompt-Token Bloat Guard: hard token caps unchanged from v0.9.0."""
    # Exact v0.9.0 baseline numbers from v090_baseline_manifest.json
    V090_TWO_PHASE_DEFAULT_TOTAL = 2460
    V090_TWO_PHASE_DEFAULT_SCHEMA = 417
    V090_TWO_PHASE_RW_TOTAL = 3099
    V090_TWO_PHASE_RW_SCHEMA = 613
    V090_LEAN_TWOPHASE_TOTAL = 516
    V090_LEAN_TWOPHASE_SCHEMA = 349
    V090_LEAN_INTERLEAVED_TOTAL = 831
    V090_LEAN_INTERLEAVED_SCHEMA = 690

    # 1. two_phase_default
    cfg_std = Config()
    cfg_std.log_events = False
    cfg_std.log_sessions = False
    cfg_std.use_project_rules = False
    std_sys = prompts.gather_system(cfg_std, GATHER_BASE, tools.TOOL_HELP)
    std_schema = tools.schema_for(cfg_std)
    std_schema_toks = estimate_tokens(json.dumps(std_schema))
    std_total = estimate_tokens(std_sys) + std_schema_toks
    assert std_schema_toks <= V090_TWO_PHASE_DEFAULT_SCHEMA
    assert std_total <= V090_TWO_PHASE_DEFAULT_TOTAL

    # 2. two_phase_rw_shell
    cfg_rw = Config()
    cfg_rw.allow_write = True
    cfg_rw.allow_shell = True
    cfg_rw.log_events = False
    cfg_rw.log_sessions = False
    cfg_rw.use_project_rules = False
    rw_sys = prompts.gather_system(cfg_rw, GATHER_BASE, tools.TOOL_HELP)
    rw_schema = tools.schema_for(cfg_rw)
    rw_schema_toks = estimate_tokens(json.dumps(rw_schema))
    rw_total = estimate_tokens(rw_sys) + rw_schema_toks
    assert rw_schema_toks <= V090_TWO_PHASE_RW_SCHEMA
    assert rw_total <= V090_TWO_PHASE_RW_TOTAL

    # 3. lean_two_phase
    cfg_lean = Config()
    cfg_lean.prompt_profile = "lean"
    cfg_lean.allow_write = True
    cfg_lean.allow_shell = True
    cfg_lean.log_events = False
    cfg_lean.log_sessions = False
    cfg_lean.use_project_rules = False
    lean_tp_sys = prompts.lean_gather_system(cfg_lean)
    lean_tp_schema = tools.schema_for(cfg_lean)
    lean_tp_schema_toks = estimate_tokens(json.dumps(lean_tp_schema))
    lean_tp_total = estimate_tokens(lean_tp_sys) + lean_tp_schema_toks
    assert lean_tp_schema_toks <= V090_LEAN_TWOPHASE_SCHEMA
    assert lean_tp_total <= V090_LEAN_TWOPHASE_TOTAL

    # 4. lean_interleaved_native
    lean_iv_sys = prompts.lean_interleaved_system(cfg_lean)
    lean_iv_schemas = interleaved.build_tool_schemas(cfg_lean)
    lean_iv_schema_toks = estimate_tokens(json.dumps(lean_iv_schemas))
    lean_iv_total = estimate_tokens(lean_iv_sys) + lean_iv_schema_toks
    assert lean_iv_schema_toks <= V090_LEAN_INTERLEAVED_SCHEMA
    assert lean_iv_total <= V090_LEAN_INTERLEAVED_TOTAL


def test_frozen_handoff_states_and_event_types():
    assert set(dp.HANDOFF_STATES) == {
        "ACTIVE",
        "SUSPENDING_PARENT",
        "PARENT_UNLOADED",
        "CHILD_BATCH_RUNNING",
        "CHILD_UNLOADED",
        "RELOADING_PARENT",
        "FAILED_RELOAD_RECOVERABLE",
        "CANCELLED",
    }
    assert set(dp.HANDOFF_TRANSITIONS.keys()) == set(dp.HANDOFF_STATES)
    assert dp.SUBAGENT_EVENT_TYPES == (
        "subagent_start",
        "subagent_step",
        "subagent_finished",
        "subagent_swap",
        "subagent_conflict",
    )
