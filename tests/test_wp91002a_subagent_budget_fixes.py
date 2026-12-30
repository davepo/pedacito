"""Plan 07 / WP-91002A regression tests for three surgical self-hosting fixes.

1. General subagent worktree write permission inheritance (safe in-workspace
   only; out-of-worktree / protected-config / destructive writes stay blocked).
2. DashScope/Qwen explicit prompt cache under strict_cost_budget: cache-write
   priced with $0/hour storage is not refused as storage:unknown.
3. Parent vs child stop-reason attribution: a child budget_stop must not mask
   the parent run's own final stop_reason/error.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import billing
from pedacito import policy as policy_mod
from pedacito import security
from pedacito import session_ctx
from pedacito import subagent
from pedacito import taint
from pedacito.config import Config
from pedacito.gui import core as gui_core
from pedacito.gui import jobs as gui_jobs
from pedacito.index import Index


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _git_repo(root: Path) -> Path:
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "a.py").write_text("base\n", encoding="utf-8")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    for cmd in (["git", "init", "-q"],
                ["git", "config", "user.email", "t@example.com"],
                ["git", "config", "user.name", "t"],
                ["git", "add", "."],
                ["git", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=str(root), check=True, capture_output=True,
                       env=env)
    return root


def _parent_cfg(root: Path, *, allow_write: bool = True) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "mock-general"
    cfg.provider = "local"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.allow_subagents = True
    cfg.allow_write = bool(allow_write)
    cfg.permission_mode = "workspace-write"
    cfg._root = str(root)
    cfg.policy = policy_mod.PolicyEngine(
        cfg, root=root, _forced_mode="workspace-write")
    return cfg


def _parent_ctx(root: Path, cfg: Config, *, broker=None):
    return session_ctx.SessionContext(
        root=root, cfg=cfg, mode="interactive",
        policy=getattr(cfg, "policy", None), permission_broker=broker)


def _dashscope_cfg(*, with_write_price: bool = True) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "qwen-mock"
    cfg.provider = "qwen"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "qwen"
    cfg.api_key = "sk-qwen-loopback-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.prompt_cache = "explicit"
    cfg.price_input_per_mtok = 0.15
    cfg.price_output_per_mtok = 0.60
    cfg.price_cached_per_mtok = 0.015
    cfg.sources["price_input_per_mtok"] = "profile 'qwen' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'qwen' (explicit)"
    cfg.sources["price_cached_per_mtok"] = "profile 'qwen' (explicit)"
    if with_write_price:
        cfg.price_cache_write_per_mtok = 0.15
        cfg.sources["price_cache_write_per_mtok"] = "profile 'qwen' (explicit)"
    else:
        cfg.price_cache_write_per_mtok = None
        cfg.sources.pop("price_cache_write_per_mtok", None)
    return cfg


def _explicit_cache_payload(*, ttl: str = "5m") -> dict:
    return {
        "model": "qwen-mock",
        "messages": [
            {"role": "system",
             "content": [{"type": "text", "text": "cache me",
                          "cache_control": {"type": "ephemeral", "ttl": ttl}}]},
            {"role": "user", "content": "hi"},
        ],
        "max_tokens": 64,
    }


# ---------------------------------------------------------------------------
# 1. subagent worktree write inheritance
# ---------------------------------------------------------------------------

def test_general_worktree_child_inherits_parent_write_and_stays_in_scope(tmp_path):
    root = _git_repo(tmp_path / "proj")
    cfg = _parent_cfg(root, allow_write=True)
    parent = _parent_ctx(root, cfg)
    seen: dict = {}

    def runner(ctx, spec, evidence=None):
        seen["allow_write"] = bool(getattr(ctx.cfg, "allow_write", False))
        seen["inherited"] = bool(
            getattr(ctx.cfg, "_subagent_inherited_workspace_write", False))
        seen["root"] = Path(ctx.root)
        worktree = Path(ctx.root)
        assert worktree != root
        idx = Index(worktree, [])
        with session_ctx.use_session(ctx):
            # Simulate the Plan 07 child reading untrusted external content.
            taint.mark_tainted("external_read", "https://example.invalid/doc",
                               injection_detected=True)
            # Safe in-workspace write under the inherited parent grant wins.
            from pedacito.tools import write as write_mod
            obs = write_mod.tool_write(
                idx, ctx.cfg, "src/a.py", "child = 'work'\n")
            seen["write_obs"] = obs
            seen["written_text"] = (
                worktree / "src" / "a.py").read_text(encoding="utf-8")
            decision = policy_mod.enforce(
                ctx.cfg, "write", "src/a.py", root=worktree)
            seen["write_decision"] = decision
            # Out-of-worktree escape remains denied.
            escape = policy_mod.enforce(
                ctx.cfg, "write", "../escape.py", root=worktree)
            seen["escape_decision"] = escape
            # Destructive writes stay quarantined/blocked under taint.
            delete = policy_mod.enforce(
                ctx.cfg, "delete", "src/a.py", root=worktree)
            seen["delete_decision"] = delete
            # Protected config paths stay blocked under taint.
            protected = policy_mod.enforce(
                ctx.cfg, "write", ".pedacito/policy.toml", root=worktree)
            seen["protected_decision"] = protected
        return subagent.SubagentOutcome(
            spec.role, ctx.session_id, False, "", [], error="probe only")

    outcome = subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec("general", "write")],
        runner=runner)[0]
    assert outcome is not None
    assert seen["allow_write"] is True
    assert seen["inherited"] is True
    assert not str(seen["write_obs"]).startswith("ERROR:")
    assert seen["written_text"] == "child = 'work'\n"
    assert seen["write_decision"] is None or (
        seen["write_decision"].decision != "deny"
        and seen["write_decision"].matched_rule != "taint:quarantined")
    assert seen["escape_decision"] is not None
    assert seen["escape_decision"].decision == "deny"
    assert seen["delete_decision"] is not None
    assert seen["delete_decision"].decision != "allow"
    assert seen["delete_decision"].matched_rule == "taint:quarantined"
    assert seen["protected_decision"] is not None
    assert seen["protected_decision"].decision != "allow"
    assert seen["protected_decision"].matched_rule == "taint:quarantined"


def test_general_child_inherits_broker_workspace_write_grant(tmp_path):
    root = _git_repo(tmp_path / "proj")
    cfg = _parent_cfg(root, allow_write=False)
    broker = security.SessionPermissionBroker("ses-parent")
    broker._session_grants.add(
        (security.CAT_MODE_ESCALATION, security.WORKSPACE_WRITE_SENTINEL))
    parent = _parent_ctx(root, cfg, broker=broker)
    seen: dict = {}

    def runner(ctx, spec, evidence=None):
        seen["allow_write"] = bool(getattr(ctx.cfg, "allow_write", False))
        seen["inherited"] = bool(
            getattr(ctx.cfg, "_subagent_inherited_workspace_write", False))
        return subagent.SubagentOutcome(spec.role, ctx.session_id, False, "",
                                        [], error="probe only")

    subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec(
            "general", "edit", evidence_scope=("src/a.py",))],
        runner=runner)
    assert seen["allow_write"] is True
    assert seen["inherited"] is True


def test_general_child_without_parent_grant_and_readonly_roles_stay_readonly(tmp_path):
    root = _git_repo(tmp_path / "proj")
    cfg = _parent_cfg(root, allow_write=False)
    parent = _parent_ctx(root, cfg)
    seen: dict = {}

    def runner(ctx, spec, evidence=None):
        seen[spec.role] = (bool(getattr(ctx.cfg, "allow_write", False)),
                           bool(getattr(
                               ctx.cfg, "_subagent_inherited_workspace_write",
                               False)))
        return subagent.SubagentOutcome(spec.role, ctx.session_id, False, "",
                                        [], error="probe only")

    subagent.run_parallel_subagents(
        parent, [subagent.SubagentSpec(
            "general", "edit", evidence_scope=("src/a.py",))], runner=runner)
    assert seen["general"] == (False, False)

    cfg2 = _parent_cfg(root, allow_write=True)
    parent2 = _parent_ctx(root, cfg2)
    seen.clear()
    subagent.run_parallel_subagents(
        parent2, [subagent.SubagentSpec("explore", "look"),
                  subagent.SubagentSpec("verifier", "check")], runner=runner)
    assert seen["explore"] == (False, False)
    assert seen["verifier"] == (False, False)


# ---------------------------------------------------------------------------
# 2. DashScope/Qwen explicit prompt cache strict budget
# ---------------------------------------------------------------------------

def test_dashscope_explicit_cache_write_price_strict_allows_zero_storage(tmp_path):
    for cfg in (
        _dashscope_cfg(),
        # Qwen preset can carry provider "openai" with a DashScope endpoint.
        SimpleNamespace(**{
            **vars(_dashscope_cfg()),
            "provider": "openai",
            "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        }),
    ):
        payload = _explicit_cache_payload()
        quote = billing.quote_attempt(cfg, payload=payload, max_tokens=64)
        assert "storage:unknown" not in quote.unknown_components
        assert "storage:ttl_unknown" not in quote.unknown_components
        assert quote.storage_bound_usd == 0.0
        assert quote.cache_storage_usd == 0.0
        assert quote.upper_bound_proven is True
        ledger = billing.BillingLedger(
            tmp_path / "qwen.json", root_task_id="t-qwen",
            max_cost_usd=5.0, strict=True)
        result = ledger.reserve(quote)
        assert result is not None


def test_dashscope_without_cache_write_price_and_gemini_still_refuse_unknown_storage(tmp_path):
    no_price = _dashscope_cfg(with_write_price=False)
    quote = billing.quote_attempt(
        no_price, payload=_explicit_cache_payload(), max_tokens=64)
    assert "storage:unknown" in quote.unknown_components
    ledger = billing.BillingLedger(
        tmp_path / "qwen-noprice.json", root_task_id="t-qwen2",
        max_cost_usd=5.0, strict=True)
    with pytest.raises(billing.StrictBudgetRefusal) as ei:
        ledger.reserve(quote)
    assert ei.value.reason_code == "unknown_storage"

    gem = Config()
    gem.base_url = "http://127.0.0.1:9/v1"
    gem.model = "gemini-mock"
    gem.provider = "gemini"
    gem.tier = "hosted"
    gem.active_tier = "hosted"
    gem.active_profile = "mock"
    gem.log_sessions = False
    gem.log_events = False
    gem.circuit_breaker = False
    gem.price_input_per_mtok = 1.0
    gem.price_output_per_mtok = 2.0
    gem.price_cached_per_mtok = 0.5
    gem.price_cache_write_per_mtok = 1.0
    for k in ("price_input_per_mtok", "price_output_per_mtok",
              "price_cached_per_mtok", "price_cache_write_per_mtok"):
        gem.sources[k] = "test explicit"
    gquote = billing.quote_attempt(
        gem, payload={
            "model": "gemini-mock",
            "messages": [{"role": "user",
                          "content": [{"type": "text", "text": "cache",
                                       "cache_control": {
                                           "type": "ephemeral",
                                           "ttl": "5m"}}]}],
            "max_tokens": 64,
        }, max_tokens=64)
    assert "storage:unknown" in gquote.unknown_components
    with pytest.raises(billing.StrictBudgetRefusal) as ei2:
        ledger.reserve(gquote)
    assert ei2.value.reason_code == "unknown_storage"


# ---------------------------------------------------------------------------
# 3. parent vs child stop-reason attribution
# ---------------------------------------------------------------------------

def test_child_budget_stop_event_does_not_set_parent_job_stop_reason(monkeypatch):
    monkeypatch.setattr(
        gui_jobs, "STATE",
        SimpleNamespace(note_event=lambda *a, **k: None))
    job = gui_core.Job(1, "task", "t")
    job.run_id = "gui-parent-run"
    feed = gui_jobs._Feed(SimpleNamespace(site="answer"), job)
    feed.activity = lambda *_a, **_k: None

    feed.event("budget_stop", {
        "reason_code": "unknown_storage",
        "session_id": "ses-child-general",
    })
    assert job.stop_reason == ""

    feed.event("budget_stop", {
        "reason_code": "unknown_storage",
        "child_id": "1",
        "site": "subagent",
    })
    assert job.stop_reason == ""

    feed.event("budget_stop", {
        "reason_code": "unknown_storage",
        "session_id": "gui-parent-run",
    })
    assert job.stop_reason == "unknown_storage"


def test_child_refused_attempt_does_not_poison_parent_budget_scope():
    scope = object.__new__(gui_jobs._JobBudgetScope)
    scope.active = True
    scope.strict = True
    scope._refused = False
    scope.preflight_error = ""
    scope.max_cost = 5.0
    scope.ledger = None
    scope._receipt = lambda: {
        "totals": {"refused_attempts": 1},
        "entries": [{
            "status": "refused", "reason": "unknown_storage",
            "child_id": "1", "role": "explore",
            "model": "qwen4-35b-a3b", "message": "storage unknown",
        }],
    }
    assert scope.refused_attempts() == 1
    assert scope.own_refused_attempts() == 0
    assert scope.check_refusal() == ""
    secret_err = SimpleNamespace(
        reply="[Secrets were detected in the outbound prompt]",
        error="Secrets were detected in the outbound prompt")
    assert scope.check_refusal(secret_err) == ""

    # A genuinely parent-attributed refusal still refuses.
    scope2 = object.__new__(gui_jobs._JobBudgetScope)
    scope2.active = True
    scope2.strict = True
    scope2._refused = False
    scope2.preflight_error = ""
    scope2.max_cost = 5.0
    scope2.ledger = None
    scope2._receipt = lambda: {
        "totals": {"refused_attempts": 1},
        "entries": [{
            "status": "refused", "reason": "unknown_pricing",
            "child_id": "", "role": "coordinator",
            "model": "parent-model", "endpoint": "https://example.invalid/v1",
        }],
    }
    detail = scope2.check_refusal()
    assert "pricing" in detail.lower()


def test_parent_task_non_budget_outcome_beats_child_refused_attempt():
    class _Scope:
        def __init__(self):
            self.calls = 0

        def check_refusal(self, result=None):
            self.calls += 1
            return "Strict cost cap refused the run."

    job = SimpleNamespace(
        stop_reason="unknown_storage",
        last_task_stop_reason="error",
        last_task_error=("Secrets were detected in the outbound prompt to "
                         "api.deepseek.com."),
    )
    result = SimpleNamespace(
        ok=False, stop_reason="error", terminal_error=job.last_task_error,
        budget_reason="", budget_hit=False)
    scope = _Scope()
    tr_stop, is_budget_abort, parent_non_budget, detail = (
        gui_jobs._parent_task_budget_outcome(job, result, scope))
    assert tr_stop == ""
    assert is_budget_abort is False
    assert parent_non_budget is True
    assert detail == ""
    assert scope.calls == 0

    # Genuine parent budget outcome still attributes as budget_stop.
    budget_job = SimpleNamespace(
        stop_reason="", last_task_stop_reason="budget_stop",
        last_task_error="Strict cost cap refused the run.")
    budget_result = SimpleNamespace(
        ok=False, stop_reason="budget_stop", terminal_error="",
        budget_reason="Strict cost cap refused the run.", budget_hit=True)
    scope2 = _Scope()
    tr_stop2, is_budget2, non_budget2, detail2 = (
        gui_jobs._parent_task_budget_outcome(
            budget_job, budget_result, scope2))
    assert tr_stop2 == "budget_stop"
    assert is_budget2 is True
    assert non_budget2 is False
    assert detail2 == "Strict cost cap refused the run."
