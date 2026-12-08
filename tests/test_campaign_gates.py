"""WP-8402: zero-tool-loop review packets, tiered gates and escalation caps.

Deterministic and offline (no live LLM/network). Covers ReviewPacket building on
git and non-git projects with union secret redaction and bounded output,
single-turn tiered gate sign-off, hard repair caps with deterministic
autofix-first and one escalation, the ``auto_route_allow_hosted`` local-only
boundary, and ModelLeaseManager lease acquisition/release around worker and gate
execution.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.campaign import (
    CampaignRunner,
    WorkPackage,
    approve_plan,
    plan_campaign,
)
from pedacito.campaign_gates import (
    GateDecision,
    GateError,
    HostedRoutingBlockedError,
    ProfilePolicyEnforcer,
    RepairEscalationController,
    ReviewPacket,
    ReviewPacketBuilder,
    TieredGateEvaluator,
    build_review_packet,
    classify_tier,
    make_gate_hook,
    parse_gate_verdict,
)
from pedacito.config import Config

_HAS_GIT = shutil.which("git") is not None
gitmark = pytest.mark.skipif(not _HAS_GIT, reason="git is not installed")


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #

AWS = "AKIAIOSFODNN7EXAMPLE"
GITHUB = "ghp_" + "abcdefghijklmnopqrstuvwxyz1234567"
PYPI = "pypi-" + "abcdefghijklmnopqrstuvwxyz"
HF = "hf_" + "abcdefghijklmnopqrstuvwxyz123456789"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOjEyMzQ1Njc4OTB9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJVadQssw5c"

_SECRETS = (AWS, GITHUB, PYPI, HF, JWT)


def _secret_lines() -> str:
    return "".join(f"{s}\n" for s in _SECRETS)


def _proj(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


def _git_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root,
                   check=True)
    subprocess.run(["git", "branch", "-M", "feature"], cwd=root, check=True)
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


def _checkpoint(root: Path, content: str = "VALUE = 1\n") -> dict:
    from pedacito import checkpoints
    (root / "mod.py").write_text(content, encoding="utf-8")
    return checkpoints.create_checkpoint(root, "baseline", mode="task")


def _packet_text(packet: ReviewPacket) -> str:
    return json.dumps(packet.to_dict(), ensure_ascii=False, default=str)


# --------------------------------------------------------------------------- #
# ReviewPacketBuilder: redaction, boundedness, git/non-git
# --------------------------------------------------------------------------- #

def test_packet_scrubs_secrets_from_diff_and_output_non_git(tmp_path):
    root = _proj(tmp_path)
    cp = _checkpoint(root)
    (root / "mod.py").write_text("VALUE = 1\n" + _secret_lines(),
                                 encoding="utf-8")
    wp = WorkPackage("A", target_files=["mod.py"])
    packet = build_review_packet(
        root, wp=wp, checkpoint_id=cp["id"],
        test_output="test failed with token " + AWS + " and " + PYPI,
    )
    text = _packet_text(packet)

    assert packet.redaction_hits > 0
    assert packet.redacted_clean is True
    for secret in _SECRETS:
        assert secret not in text
    assert AWS not in packet.to_prompt_text()
    # The checkpoint diff was actually collected (a real, non-empty delta).
    assert "mod.py" in packet.changed_files
    assert "VALUE" in packet.checkpoint_diff or packet.checkpoint_diff


def test_packet_scrubs_autopsy_fields(tmp_path):
    root = _proj(tmp_path)
    from pedacito.autopsy import Autopsy
    autopsy = Autopsy(
        category="test_regression",
        evidence=({"kind": "test", "secret": GITHUB,
                   "token": "password=" + PYPI},),
        next_steps=("run_failing_test_scope",),
        incomplete=False,
    )
    packet = build_review_packet(
        root, wp=WorkPackage("A"), autopsy_result=autopsy)
    text = _packet_text(packet)
    assert packet.redacted_clean is True
    assert GITHUB not in text and PYPI not in text
    assert packet.autopsy.get("category") == "test_regression"


def test_packet_bounded_output(tmp_path):
    root = _proj(tmp_path)
    big = "x = " + ("1" * 8000) + "\n"
    cp = _checkpoint(root)
    (root / "mod.py").write_text(big, encoding="utf-8")
    packet = build_review_packet(root, wp=WorkPackage("A"),
                                 checkpoint_id=cp["id"],
                                 test_output="y" * 9000)
    assert len(packet.to_prompt_text(500)) <= 500
    assert len(packet.to_prompt_text(2000)) <= 2000
    # to_dict round-trips as JSON (bounded, no raw secret material).
    json.loads(_packet_text(packet))


@gitmark
def test_packet_git_diff_scrubbed(tmp_path):
    root = _git_repo(tmp_path)
    cp = _checkpoint(root)
    (root / "mod.py").write_text("VALUE = 1\n" + _secret_lines(),
                                 encoding="utf-8")
    packet = build_review_packet(
        root, wp=WorkPackage("A", target_files=["mod.py"]),
        checkpoint_id=cp["id"])
    text = _packet_text(packet)
    assert packet.is_git is True
    assert packet.git_diff                       # the dirty tree produced a diff
    for secret in _SECRETS:
        assert secret not in text
    assert packet.redacted_clean is True


def test_builder_class_explicit_fields(tmp_path):
    root = _proj(tmp_path)
    packet = ReviewPacketBuilder(root, wp=WorkPackage("A")).build(
        verify_findings=["placeholder: mod.py: TODO"],
        test_output="assertion failed: token " + HF,
    )
    assert packet.verify_findings == ["placeholder: mod.py: TODO"]
    assert HF not in packet.test_output
    assert packet.redacted_clean is True


def test_packet_scrubs_dict_keys(tmp_path):
    root = _proj(tmp_path)
    packet = build_review_packet(
        root, wp=WorkPackage("A"),
        perf_budget={"api_key=" + AWS: "value", "normal": "ok"})
    text = _packet_text(packet)
    assert AWS not in text
    assert packet.redacted_clean is True
    # The secret-shaped key was redacted, not dropped.
    assert "api_key=" in text and "[REDACTED]" in text


def test_to_prompt_text_rescrubs_mutated_packet(tmp_path):
    root = _proj(tmp_path)
    packet = build_review_packet(root, wp=WorkPackage("A"))
    # Mutate a field after building -- the prompt rendering must still scrub.
    packet.test_output = "leaked " + AWS
    assert AWS not in packet.to_prompt_text()


# --------------------------------------------------------------------------- #
# CLI-08: real test evidence + optional-missing-tool n/a classification
# --------------------------------------------------------------------------- #

def test_packet_pulls_test_output_and_command_from_wp(tmp_path):
    root = _proj(tmp_path)
    wp = WorkPackage("A", target_files=["mod.py"], test_command="npm test")
    wp.micro_facts["_test_output"] = "3 passed, 0 failed"
    packet = build_review_packet(root, wp=wp)
    assert "npm test" in packet.test_output
    assert "3 passed" in packet.test_output


def test_packet_explicit_test_output_wins_over_wp_evidence(tmp_path):
    root = _proj(tmp_path)
    wp = WorkPackage("A", target_files=["mod.py"], test_command="npm test")
    wp.micro_facts["_test_output"] = "stale output"
    packet = build_review_packet(root, wp=wp, test_output="explicit output")
    assert packet.test_output == "explicit output"


def test_lang_gates_missing_tool_is_na_not_failure(tmp_path, monkeypatch):
    from pedacito import lang_gates
    root = _proj(tmp_path)

    def fake_run_lang_gates(*args, **kwargs):
        return [lang_gates.GateResult(
            "js", "eslint", "unavailable", (), (), 0.0, "eslint/npx not found")]

    monkeypatch.setattr(lang_gates, "run_lang_gates", fake_run_lang_gates)
    builder = ReviewPacketBuilder(root, cfg=Config(), wp=WorkPackage("A"))
    summaries = builder._collect_lang_gates(["x.js"])
    assert any("n/a (optional tool not installed)" in s for s in summaries)
    assert all("failed" not in s for s in summaries)


def test_gate_prompt_instructs_na_never_rejection_and_test_evidence():
    caller = RecordingCaller('{"verdict":"approved"}')
    TieredGateEvaluator(llm_caller=caller).evaluate(ReviewPacket(wp_id="A"))
    system = caller.calls[0]["messages"][0]["content"]
    assert "n/a (optional tool not installed)" in system
    assert "NEVER a rejection reason" in system
    assert "no test execution results were provided" in system


# --------------------------------------------------------------------------- #
# tier classification
# --------------------------------------------------------------------------- #

def test_classify_tier():
    assert classify_tier(WorkPackage("A", title="add authentication")) == "tier1"
    assert classify_tier(WorkPackage("A", description="fix a typo")) == "tier2"
    assert classify_tier(WorkPackage("A", target_files=["src/release.py"])) == "tier1"


# --------------------------------------------------------------------------- #
# single-turn tiered gate sign-off
# --------------------------------------------------------------------------- #

class RecordingCaller:
    def __init__(self, reply):
        self.reply = reply
        self.calls: list[dict] = []

    def __call__(self, messages, max_tokens, schema, tools):
        self.calls.append({"messages": messages, "max_tokens": max_tokens,
                           "schema": schema, "tools": tools})
        return self.reply


def test_gate_single_turn_zero_tools():
    caller = RecordingCaller(json.dumps(
        {"verdict": "approved", "reasons": ["looks good"],
         "risk_level": "low"}))
    evaluator = TieredGateEvaluator(llm_caller=caller, profile_used="gate")
    decision = evaluator.evaluate(
        ReviewPacket(wp_id="A", tier="tier1"), tier="tier1")

    assert len(caller.calls) == 1                # exactly one model turn
    assert evaluator.turns == 1
    assert caller.calls[0]["tools"] == ()        # zero tool calls
    assert "NO tools" in caller.calls[0]["messages"][0]["content"]
    assert decision.verdict == "approved"
    assert decision.tier == "tier1"
    assert decision.profile_used == "gate"
    assert decision.risk_level == "low"


def test_gate_tier2_default():
    caller = RecordingCaller('{"verdict": "needs_repair", '
                             '"required_fixes": ["fix imports"], '
                             '"risk_level": "high"}')
    decision = TieredGateEvaluator(llm_caller=caller).evaluate(
        ReviewPacket(wp_id="B"))
    assert decision.verdict == "needs_repair"
    assert decision.tier == "tier2"
    assert decision.required_fixes == ["fix imports"]


def test_parse_gate_verdict_json_and_text():
    d = parse_gate_verdict(
        '```json\n{"verdict": "escalate", "reasons": ["too complex"]}\n```')
    assert d.verdict == "escalate"
    assert d.reasons == ["too complex"]

    assert parse_gate_verdict("approved").verdict == "approved"
    assert parse_gate_verdict("repair it").verdict == "needs_repair"
    # Fail closed on an unparseable verdict: BUG-006 requires request_changes,
    # never approved.
    assert parse_gate_verdict("gibberish").verdict == "request_changes"
    assert isinstance(parse_gate_verdict({}), GateDecision)


def test_gate_hook_campaign_runner_approve(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    hook = make_gate_hook(TieredGateEvaluator(
        llm_caller=lambda m, t, s, tools: '{"verdict":"approved"}'))
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook)
    result = runner.run()
    assert result["ok"] is True and result["applied"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "applied"
    assert wp.micro_facts["gate_decision"]["verdict"] == "approved"


def test_gate_hook_campaign_runner_reject(tmp_path):
    root = _proj(tmp_path)
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    hook = make_gate_hook(TieredGateEvaluator(
        llm_caller=lambda m, t, s, tools: '{"verdict":"rejected"}'))
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook)
    result = runner.run()
    assert result["gated"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "gated"
    assert wp.micro_facts["gate_decision"]["verdict"] == "rejected"


def test_gate_evaluator_blocks_hosted_profile():
    cfg = _hosted_cfg(include_local=False)
    evaluator = TieredGateEvaluator(
        cfg=cfg, llm_caller=lambda m, t, s, tools: '{"verdict":"approved"}',
        profile_used="gate_hosted")
    with pytest.raises(HostedRoutingBlockedError):
        evaluator.evaluate(ReviewPacket(wp_id="A", tier="tier2"))


def test_gate_prompt_scrubs_wp_title_and_description():
    caller = RecordingCaller('{"verdict":"approved"}')
    evaluator = TieredGateEvaluator(llm_caller=caller)
    wp = WorkPackage("A", title="fix " + AWS + " leak",
                     description="rotate " + GITHUB)
    evaluator.evaluate(ReviewPacket(wp_id="A"), wp=wp)
    user = caller.calls[0]["messages"][1]["content"]
    assert AWS not in user and GITHUB not in user


# --------------------------------------------------------------------------- #
# repair escalation controller
# --------------------------------------------------------------------------- #

def _controller(root, *, max_repair_attempts=2, worker="worker",
                escalation="escalate", autofix_verified=False,
                repair, verify, rollback=None, preserve=None, notify=None,
                codemod=None):
    return RepairEscalationController(
        root,
        max_repair_attempts=max_repair_attempts,
        worker_profile=worker,
        escalation_profile=escalation,
        autofix=lambda r, f, cfg=None: SimpleNamespace(verified=autofix_verified),
        codemod=codemod,
        repair=repair,
        verify=verify,
        rollback=rollback,
        preserve_candidate=preserve,
        notify=notify,
    )


def test_autofix_runs_before_any_model_repair(tmp_path):
    root = _proj(tmp_path)
    wp = WorkPackage("A", target_files=["mod.py"])
    repairs: list[str] = []

    controller = _controller(
        root, autofix_verified=True,
        repair=lambda profile, w: (repairs.append(profile), False)[1],
        verify=lambda w: True)
    outcome = controller.run(wp)

    assert outcome.ok is True and outcome.status == "autofixed"
    assert repairs == []                          # zero model spend


def test_repair_cap_two_attempts_then_escalate_once(tmp_path):
    root = _proj(tmp_path)
    wp = WorkPackage("A", target_files=["mod.py"],
                     checkpoint_id="cp_x", ratchet_id="3")
    profiles: list[str] = []
    notified: list[dict] = []

    controller = _controller(
        root, max_repair_attempts=2, worker="worker", escalation="escalate",
        repair=lambda profile, w: (profiles.append(profile), False)[1],
        verify=lambda w: False,
        rollback=lambda r, w: "ratchet:3",
        preserve=lambda w: "checkpoint:cp_x",
        notify=lambda payload: (notified.append(payload), payload)[1])
    outcome = controller.run(wp)

    # Exactly max_repair_attempts worker repairs, then one escalation -- finite.
    assert profiles == ["worker", "worker", "escalate"]
    assert wp.escalated is True
    assert wp.repair_attempts == 2
    assert wp.status == "failed"
    assert outcome.ok is False and outcome.status == "failed"
    assert outcome.failed_candidate_ref == "checkpoint:cp_x"
    assert wp.micro_facts["failed_candidate_ref"] == "checkpoint:cp_x"
    assert notified
    assert notified[0]["event"] == "campaign_repair_escalation_exhausted"
    assert notified[0]["wp_id"] == "A"


def test_escalation_succeeds_after_worker_cap(tmp_path):
    root = _proj(tmp_path)
    wp = WorkPackage("A", target_files=["mod.py"])
    profiles: list[str] = []

    def repair(profile, w):
        profiles.append(profile)
        return profile == "escalate"

    controller = _controller(
        root, max_repair_attempts=2, worker="worker", escalation="escalate",
        repair=repair, verify=lambda w: True)
    outcome = controller.run(wp)

    assert outcome.ok is True and outcome.status == "escalated"
    assert outcome.escalated is True
    assert wp.escalated is True
    assert profiles == ["worker", "worker", "escalate"]


def test_repair_succeeds_on_second_worker_attempt(tmp_path):
    root = _proj(tmp_path)
    wp = WorkPackage("A", target_files=["mod.py"])
    count = {"n": 0}

    def repair(profile, w):
        count["n"] += 1
        return count["n"] >= 2

    controller = _controller(
        root, max_repair_attempts=2, worker="worker", escalation="escalate",
        repair=repair, verify=lambda w: True)
    outcome = controller.run(wp)

    assert outcome.ok is True and outcome.status == "repaired"
    assert outcome.repair_attempts == 2
    assert count["n"] == 2 and wp.escalated is False


def test_default_rollback_and_candidate_reference(tmp_path):
    from pedacito.campaign_gates import (
        _default_preserve_candidate,
        _default_rollback,
    )

    root = _proj(tmp_path)
    cp = _checkpoint(root)
    wp = WorkPackage("A", target_files=["mod.py"],
                     checkpoint_id=cp["id"], ratchet_id="1")
    (root / "mod.py").write_text("VALUE = 999\n", encoding="utf-8")

    assert _default_preserve_candidate(wp) == f"checkpoint:{cp['id']}"
    ref = _default_rollback(root, wp)
    assert "checkpoint" in ref
    # The rollback restored the pre-WP content.
    assert (root / "mod.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_repair_cap_is_cumulative_across_runs(tmp_path):
    root = _proj(tmp_path)
    wp = WorkPackage("A", target_files=["mod.py"])
    profiles: list[str] = []

    controller = _controller(
        root, max_repair_attempts=2, worker="worker", escalation="escalate",
        repair=lambda profile, w: (profiles.append(profile), False)[1],
        verify=lambda w: False)
    controller.run(wp)
    controller.run(wp)

    # The cap is cumulative: worker repairs are 2 across BOTH runs, escalation
    # happens once -- never a reset that would double the spend.
    assert profiles.count("worker") == 2
    assert profiles.count("escalate") == 1
    assert wp.repair_attempts == 2
    assert wp.escalated is True


def test_policy_denial_halts_repair_not_swallowed(tmp_path):
    from pedacito.policy import PolicyDecision

    class DenyingPolicy:
        def evaluate(self, req):
            return PolicyDecision("deny", "policy:deny", "blocked", False)

    root = _proj(tmp_path)
    cfg = Config()
    cfg.policy = DenyingPolicy()
    wp = WorkPackage("A", target_files=["mod.py"], profile_tier="worker")
    repair_calls: list[str] = []

    controller = RepairEscalationController(
        root, cfg=cfg, worker_profile="worker",
        autofix=lambda r, f, cfg=None: SimpleNamespace(verified=False),
        repair=lambda profile, w: (repair_calls.append(profile), False)[1],
        verify=lambda w: False)
    with pytest.raises(GateError):
        controller.run(wp)
    assert repair_calls == []                 # denial aborted before any model spend


def test_repair_controller_blocks_hosted_profile(tmp_path):
    cfg = _hosted_cfg(include_local=False)
    wp = WorkPackage("A", target_files=["mod.py"], profile_tier="worker")
    controller = RepairEscalationController(
        tmp_path, cfg=cfg, worker_profile="worker_hosted",
        escalation_profile="escalate_hosted",
        autofix=lambda r, f, cfg=None: SimpleNamespace(verified=False),
        repair=lambda profile, w: False,
        verify=lambda w: False)
    with pytest.raises(HostedRoutingBlockedError):
        controller.run(wp)


# --------------------------------------------------------------------------- #
# auto_route_allow_hosted boundary
# --------------------------------------------------------------------------- #

def _hosted_cfg(*, include_local: bool = False) -> Config:
    cfg = Config()
    cfg.auto_route_allow_hosted = False
    cfg.profiles = {
        "planner_hosted": {"base_url": "https://api.openai.com/v1",
                           "model": "gpt-4o"},
        "escalate_hosted": {"base_url": "https://api.anthropic.com/v1",
                            "model": "claude"},
        "gate_hosted": {"base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek"},
        "worker_hosted": {"base_url": "https://api.openai.com/v1",
                          "model": "gpt-4o"},
    }
    if include_local:
        cfg.profiles["worker_local"] = {"base_url": "http://127.0.0.1:1234/v1",
                                        "model": "local-model"}
    cfg.roles = {"planner": "planner_hosted", "escalate": "escalate_hosted",
                 "gate": "gate_hosted"}
    cfg.active_profile = "worker_hosted"
    return cfg


def test_hosted_profiles_blocked_local_only_no_fallback():
    enforcer = ProfilePolicyEnforcer(_hosted_cfg(include_local=False))
    for role in ("planner", "worker", "escalation", "gate"):
        with pytest.raises(HostedRoutingBlockedError):
            enforcer.enforce_local_profile(role)


def test_local_only_falls_back_to_local_profile():
    enforcer = ProfilePolicyEnforcer(_hosted_cfg(include_local=True))
    for role in ("planner", "worker", "escalation", "gate"):
        assert enforcer.enforce_local_profile(role) == "worker_local"


def test_allow_hosted_dispatches_to_hosted():
    cfg = _hosted_cfg(include_local=False)
    cfg.auto_route_allow_hosted = True
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.enforce_local_profile("planner") == "planner_hosted"
    assert enforcer.enforce_local_profile("gate") == "gate_hosted"


def test_profile_hosted_fails_closed_on_exception(monkeypatch):
    from pedacito import roles

    cfg = Config()
    cfg.profiles = {"p": {"base_url": "http://127.0.0.1:1234/v1",
                          "model": "m"}}
    enforcer = ProfilePolicyEnforcer(cfg)

    def boom(cfg, name):
        raise RuntimeError("boom")

    monkeypatch.setattr(roles, "profile_is_hosted", boom)
    assert enforcer.profile_hosted("p") is True   # fail closed, not False


def test_profile_hosted_empty_base_url_hosted_indicator():
    cfg = Config()
    cfg.base_url = "http://localhost:1234/v1"     # local default
    cfg.profiles = {"p": {"provider": "openai",
                          "api_key_env": "OPENAI_API_KEY"}}
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.profile_hosted("p") is True   # empty base_url + hosted signal


# --------------------------------------------------------------------------- #
# DF-090/092/093: the model id is NOT a hosted signal; the endpoint is
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("model", [
    "google/gemma-3-27b",          # the default Config().model
    "openai/gpt-oss-120b",
    "qwen/qwen2.5-coder-32b",
    "deepseek/deepseek-coder-6.7b",
])
def test_local_model_id_is_not_a_hosted_signal(model):
    """A local loopback endpoint stays local even when the model id carries a
    hosted vendor prefix -- hostedness is an endpoint property."""
    cfg = Config()
    cfg.model = model
    cfg.base_url = "http://localhost:1234/v1"
    cfg.auto_route_allow_hosted = False
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.profile_hosted("escalate") is False
    assert enforcer.enforce_local_profile("escalation") == "escalate"


def test_profileless_default_config_escalation_is_not_blocked():
    """DF-090/092: a bare profile-less Config() (local base_url, default model
    "google/gemma-3-27b") must NOT raise HostedRoutingBlockedError on the
    default "escalate" repair fallback role."""
    cfg = Config()                       # base_url local, model "google/gemma-3-27b"
    cfg.auto_route_allow_hosted = False
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.profile_hosted("escalate") is False
    assert enforcer.enforce_local_profile("escalation") == "escalate"


def test_genuine_hosted_profiles_still_blocked():
    """DF-093: genuine hosted endpoints and hosted provider/api_key signals are
    still detected and blocked with auto_route_allow_hosted=False."""
    hosted_base_urls = [
        "https://generativelanguage.googleapis.com/v1beta",
        "https://api.openai.com/v1",
        "https://api.anthropic.com/v1",
        "https://api.deepseek.com/v1",
    ]
    for url in hosted_base_urls:
        cfg = Config()
        cfg.auto_route_allow_hosted = False
        cfg.profiles = {"escalate": {"base_url": url,
                                     "model": "google/gemma-3-27b"}}
        enforcer = ProfilePolicyEnforcer(cfg)
        assert enforcer.profile_hosted("escalate") is True
        with pytest.raises(HostedRoutingBlockedError):
            enforcer.enforce_local_profile("escalation")

    # provider="gemini" with no local base_url is still an explicit hosted signal
    cfg = Config()
    cfg.auto_route_allow_hosted = False
    cfg.base_url = "http://localhost:1234/v1"
    cfg.profiles = {"escalate": {"provider": "gemini",
                                 "model": "gemini-2.5-pro"}}
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.profile_hosted("escalate") is True
    with pytest.raises(HostedRoutingBlockedError):
        enforcer.enforce_local_profile("escalation")


def test_policy_transition_denied_raises():
    from pedacito.policy import PolicyDecision

    class DenyingPolicy:
        def evaluate(self, req):
            return PolicyDecision("deny", "policy:deny", "blocked", False)

    cfg = Config()
    cfg.policy = DenyingPolicy()
    enforcer = ProfilePolicyEnforcer(cfg)
    with pytest.raises(Exception):
        enforcer.enforce_transition("worker:run", "", "worker")


# --------------------------------------------------------------------------- #
# ModelLeaseManager lease acquisition / release
# --------------------------------------------------------------------------- #

def test_lease_acquired_and_released_around_worker_and_gate(tmp_path):
    from pedacito.leases import ModelLeaseManager

    cfg = Config()
    cfg.profiles = {"local": {"base_url": "http://127.0.0.1:1234/v1",
                              "model": "local-model"}}
    cfg.roles = {"worker": "local", "gate": "local"}
    cfg.active_profile = "local"
    mgr = ModelLeaseManager()
    enforcer = ProfilePolicyEnforcer(cfg, lease_manager=mgr)

    ran: list[str] = []
    assert enforcer.run_worker("s1", lambda: ran.append("w") or "w-ok") == "w-ok"
    assert ran == ["w"]
    assert mgr.snapshot()["active_leases"] == []   # released after worker

    enforcer.run_gate("s1", lambda: ran.append("g"))
    assert ran == ["w", "g"]
    assert mgr.snapshot()["active_leases"] == []   # released after gate
