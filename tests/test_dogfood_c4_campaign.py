"""R-402 dogfood regressions: hosted campaign gate routing, verdict parsing,
token usage + event logging, and git-worktree auto-branch on protected branches.

Deterministic and offline (no live LLM / network). Covers the two Cycle-4
dogfood defects fixed in Repair Work Package R-402:

* C3 -- a hosted campaign's review gate was silently routed to a random local
  model, hosted verdicts failed to parse, and no token usage / event was logged.
* H2 -- a fresh git repo checked out on ``main``/``master`` could not run a
  git-worktree campaign without manually switching branches.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events
from pedacito.campaign import (
    CampaignError,
    CampaignRunner,
    WorkPackage,
    approve_plan,
    plan_campaign,
)
from pedacito.campaign_gates import (
    ProfilePolicyEnforcer,
    ReviewPacket,
    TieredGateEvaluator,
    _default_llm_caller,
    make_gate_hook,
    parse_gate_verdict,
)
from pedacito.config import Config

_HAS_GIT = shutil.which("git") is not None
gitmark = pytest.mark.skipif(not _HAS_GIT, reason="git is not installed")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _proj(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


def _git_repo_on(tmp_path: Path, branch: str) -> Path:
    """A fresh git repo with one committed file, checked out on `branch`."""
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root,
                   check=True)
    subprocess.run(["git", "branch", "-M", branch], cwd=root, check=True)
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


def _git(root: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=str(root), check=False,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return (p.stdout or "") + (p.stderr or "")


def _hosted_campaign_cfg() -> Config:
    """A config whose ACTIVE endpoint is hosted (an explicit --profile launch)."""
    cfg = Config()
    cfg.base_url = "https://api.deepseek.com/v1"
    cfg.model = "deepseek-flash"
    cfg.active_profile = "deepseek-flash"
    cfg.auto_route_allow_hosted = False
    cfg.profiles = {
        "deepseek-flash": {"base_url": "https://api.deepseek.com/v1",
                           "model": "deepseek-flash"},
        "qwen_local": {"base_url": "http://127.0.0.1:1234/v1",
                       "model": "qwen3_5-4b-3d-coder-q8-0"},
    }
    cfg.roles = {}
    return cfg


# --------------------------------------------------------------------------- #
# C3: hosted campaigns never silently fall back to a local review gate
# --------------------------------------------------------------------------- #

def test_hosted_campaign_gate_keeps_its_hosted_profile():
    cfg = _hosted_campaign_cfg()
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.campaign_hosted() is True
    # No roles.gate: the campaign's own hosted profile is the gate -- never the
    # random local model, even though auto_route_allow_hosted is off.
    assert enforcer.enforce_local_profile("gate", "deepseek-flash") \
        == "deepseek-flash"


def test_hosted_campaign_configured_hosted_gate_is_kept():
    cfg = _hosted_campaign_cfg()
    cfg.profiles["gemini-gate"] = {
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-4-hydrogen"}
    cfg.roles = {"gate": "gemini-gate"}
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.enforce_local_profile("gate") == "gemini-gate"


def test_local_campaign_gate_still_refuses_or_falls_back():
    """A LOCAL campaign (local active endpoint) keeps the hard local-only
    boundary: a hosted gate profile is refused (or falls back to a local one),
    exactly as before R-402."""
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1234/v1"
    cfg.auto_route_allow_hosted = False
    cfg.profiles = {
        "gate_hosted": {"base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek"},
        "worker_local": {"base_url": "http://127.0.0.1:1234/v1",
                         "model": "local"},
    }
    cfg.roles = {"gate": "gate_hosted"}
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.campaign_hosted() is False
    assert enforcer.enforce_local_profile("gate") == "worker_local"

    cfg2 = Config()
    cfg2.base_url = "http://127.0.0.1:1234/v1"
    cfg2.auto_route_allow_hosted = False
    cfg2.profiles = {"gate_hosted": {"base_url": "https://api.deepseek.com/v1",
                                     "model": "deepseek"}}
    cfg2.roles = {"gate": "gate_hosted"}
    from pedacito.campaign_gates import HostedRoutingBlockedError
    with pytest.raises(HostedRoutingBlockedError):
        ProfilePolicyEnforcer(cfg2).enforce_local_profile("gate")


# --------------------------------------------------------------------------- #
# C3: defensive hosted verdict parsing
# --------------------------------------------------------------------------- #

def test_parse_hosted_verdict_decision_key():
    d = parse_gate_verdict('{"decision": "approved", "reasons": ["ok"]}')
    assert d.verdict == "approved"
    assert d.reasons == ["ok"]


def test_parse_hosted_verdict_uppercase_keys_and_values():
    assert parse_gate_verdict('{"VERDICT": "APPROVED"}').verdict == "approved"
    assert parse_gate_verdict('{"Decision": "request_changes"}').verdict \
        == "request_changes"


def test_parse_hosted_verdict_reasoning_and_fences():
    raw = (
        "[thinking]the diff looks safe and the tests passed[/thinking]\n"
        "````json\n"
        '{"decision": "approve", "reasons": ["diff and tests agree"], '
        '"risk_level": "low"}\n'
        "````"
    )
    d = parse_gate_verdict(raw)
    assert d.verdict == "approved"
    assert d.reasons == ["diff and tests agree"]
    assert d.risk_level == "low"
    # Reasoning content never leaks into the parsed raw or reasons.
    assert "thinking" not in d.raw.lower()
    assert all("thinking" not in r.lower() for r in d.reasons)

    # Tilde fence + uppercase decision value.
    d = parse_gate_verdict('~~~json\n{"decision": "REJECT"}\n~~~')
    assert d.verdict == "rejected"


@pytest.mark.parametrize("text,expected", [
    ("APPROVE", "approved"),
    ("APPROVED", "approved"),
    ("REJECT", "rejected"),
    ("REQUEST_CHANGES", "request_changes"),
])
def test_parse_hosted_plain_text_verdicts(text, expected):
    assert parse_gate_verdict(text).verdict == expected


def test_parse_hosted_unparseable_still_fails_closed():
    d = parse_gate_verdict("zxq wlrp blorp gibberish")
    assert d.verdict == "request_changes"
    assert "unparseable verdict" in d.reasons[0]


# --------------------------------------------------------------------------- #
# C3: real token usage captured and the gate call logged to the EventLog
# --------------------------------------------------------------------------- #

class _UsageFakeClient:
    """A duck-typed LLMClient that reports real per-call usage through on_call."""

    def __init__(self, cfg, *, reply='{"verdict": "approved"}'):
        self.cfg = cfg
        self.on_call = None
        self.reply = reply

    def chat(self, messages, **kwargs):
        record = {"site": "gate", "prompt_tokens": 321,
                  "completion_tokens": 45, "cached_tokens": 120,
                  "cost": 0.00042, "model": "gemini-4-hydrogen",
                  "provider": "gemini", "hosted": True}
        if self.on_call is not None:
            self.on_call(record)
        return self.reply


def test_default_caller_captures_real_usage(monkeypatch):
    monkeypatch.setattr("pedacito.llm.LLMClient", _UsageFakeClient)
    caller = _default_llm_caller(Config())
    out = caller([{"role": "user", "content": "review"}], 512, None, ())
    assert out == '{"verdict": "approved"}'
    usage = caller._gate_usage["usage"]
    assert usage == {"prompt_tokens": 321, "completion_tokens": 45,
                     "cached_tokens": 120, "cost": 0.00042}


def test_gate_evaluate_attaches_usage_and_logs_call(tmp_path, monkeypatch):
    root = _proj(tmp_path)
    monkeypatch.setattr("pedacito.llm.LLMClient", _UsageFakeClient)

    evaluator = TieredGateEvaluator(cfg=Config())
    decision = evaluator.evaluate(
        ReviewPacket(wp_id="A", tier="tier1", project_root=str(root)),
        tier="tier1", root=root, session_id="ses-c4")

    assert decision.verdict == "approved"
    assert decision.token_usage == {
        "prompt_tokens": 321, "completion_tokens": 45,
        "cached_tokens": 120, "cost": 0.00042}

    records = events.load(root)
    calls = [r for r in records if r.get("kind") == "call"]
    assert calls, "the gate call must be logged to the session EventLog"
    call = calls[-1]
    assert call.get("site") == "gate"
    assert call.get("verdict") == "approved"
    assert call.get("session_id") == "ses-c4"
    assert call.get("prompt_tokens") == 321
    assert call.get("completion_tokens") == 45
    assert call.get("cached_tokens") == 120


def test_gate_hook_stashes_usage_and_logs_call(tmp_path, monkeypatch):
    root = _proj(tmp_path)
    monkeypatch.setattr("pedacito.llm.LLMClient", _UsageFakeClient)

    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    evaluator = TieredGateEvaluator(cfg=Config())
    hook = make_gate_hook(evaluator, cfg=Config())
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook)
    result = runner.run()

    assert result["ok"] is True
    wp = plan.work_packages[0]
    decision = wp.micro_facts["gate_decision"]
    assert decision["verdict"] == "approved"
    assert decision["token_usage"]["prompt_tokens"] == 321
    assert decision["token_usage"]["completion_tokens"] == 45
    assert decision["token_usage"]["cached_tokens"] == 120

    records = events.load(root)
    calls = [r for r in records if r.get("kind") == "call"]
    assert calls and calls[-1].get("site") == "gate"


# --------------------------------------------------------------------------- #
# H2: git-worktree auto-branch on a protected branch (opt-in)
# --------------------------------------------------------------------------- #

@gitmark
def test_auto_branch_creates_campaign_branch_on_protected(tmp_path):
    root = _git_repo_on(tmp_path, "main")
    assert _git(root, "symbolic-ref", "--short", "HEAD").strip() == "main"
    before = _git(root, "rev-parse", "HEAD").strip()

    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=True,
                         campaign_id="c4")
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "committed\n")
        return {"ok": True, "summary": "A"}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            auto_branch=True)
    result = runner.run()

    assert result["ok"] is True
    assert result["applied"] == ["A"]
    # The campaign branch was created and became HEAD.
    assert "pedacito/campaign-c4" in _git(root, "branch", "--list")
    assert _git(root, "symbolic-ref", "--short", "HEAD").strip() \
        == "pedacito/campaign-c4"
    # `main` is untouched (no merge commit moved it).
    assert _git(root, "rev-parse", "main").strip() == before
    # The WP's change landed on the campaign branch, not main.
    assert (root / "a.txt").read_text(encoding="utf-8") == "committed\n"
    assert _git(root, "show", "main:a.txt") != "committed\n"


@gitmark
def test_auto_branch_disabled_still_refuses_protected(tmp_path):
    """R-402 keeps the low-level merge refusal intact: without auto_branch a
    protected-branch worktree campaign still fails fast, exactly as before."""
    root = _git_repo_on(tmp_path, "master")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["a.txt"])],
                         project_root=root, is_git=True, use_worktrees=True)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.write("a.txt", "content\n")
        return {"ok": True}

    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor)
    with pytest.raises(CampaignError) as err:
        runner.run()
    assert "protected branch" in str(err.value)
