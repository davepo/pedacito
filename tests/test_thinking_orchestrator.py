"""WP-8603a: EN/ES thinking directives, auto-routing, campaign orchestrator & trace.

Hermetic and offline (no real model server, no network).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import campaign as campaign_mod  # noqa: E402
from pedacito import intent_router, thinking, trace_store  # noqa: E402
from pedacito.campaign import (  # noqa: E402
    CampaignPlan,
    CampaignRunner,
    WorkPackage,
    approve_plan,
    build_agent_wp_executor,
    plan_campaign,
)
from pedacito.config import Config  # noqa: E402
from pedacito.loop import types as loop_types  # noqa: E402

LOCAL = "http://127.0.0.1:11434/v1"
HOSTED = "https://api.openai.com/v1"


def _cfg(**overrides) -> Config:
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "gemini-3-pro"
    cfg.provider = "gemini"
    cfg.semantic_router_enabled = False
    cfg.log_events = True
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


# --------------------------------------------------------------------------- #
# 1. Natural-language thinking directives (EN & ES)
# --------------------------------------------------------------------------- #

def test_parse_thinking_directive_english_clauses():
    d1 = thinking.parse_thinking_directive(
        "use low thinking for routine WPs and high thinking for security review"
    )
    assert d1.has_overrides is True
    assert d1.routine_level == "low"
    assert d1.security_level == "high"
    assert d1.source == "user_directive"

    d2 = thinking.parse_thinking_directive(
        "turn off thinking for quick edits, use xhigh for architecture review"
    )
    assert d2.routine_level == "off"
    assert d2.architecture_level == "xhigh"

    assert thinking.parse_thinking_directive("no thinking").default_level == "off"
    assert thinking.parse_thinking_directive("think hard").default_level == "high"
    assert thinking.parse_thinking_directive("use medium thinking").default_level == "medium"


def test_parse_thinking_directive_spanish_clauses():
    d1 = thinking.parse_thinking_directive(
        "usa pensamiento bajo para tareas rutinarias y alto para revisión de seguridad"
    )
    assert d1.has_overrides is True
    assert d1.routine_level == "low"
    assert d1.security_level == "high"

    assert thinking.parse_thinking_directive("sin pensamiento").default_level == "off"
    assert thinking.parse_thinking_directive("pensamiento alto").default_level == "high"
    d2 = thinking.parse_thinking_directive("pensamiento muy alto para arquitectura")
    assert d2.architecture_level == "xhigh"


def test_parse_thinking_directive_no_false_positives():
    for prompt in (
        "fix high priority bug in auth.py",
        "explain how low level memory works",
        "refactor the review endpoint with low latency",
        "add high contrast theme",
    ):
        d = thinking.parse_thinking_directive(prompt)
        assert d.has_overrides is False, prompt


# --------------------------------------------------------------------------- #
# 2. Intent router integration & safety invariants
# --------------------------------------------------------------------------- #

def test_intent_router_applies_directive_and_clamps_to_spec_and_max(tmp_path):
    # levels model with max_thinking_level="high": xhigh directive clamps to high
    cfg = _cfg(
        model="gemini-3-pro",
        provider="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        max_thinking_level="high",
    )
    dec = intent_router.route_intent(
        "Refactor the pipeline; use xhigh thinking for architecture review",
        tmp_path,
        cfg,
    )
    assert dec.thinking_requested_level == "xhigh"
    assert dec.thinking_level == "high"
    assert dec.thinking_clamped is True
    assert dec.thinking_allow_override is True
    assert cfg._last_router_telemetry["thinking_policy"]["effective_level"] == "high"
    assert cfg._last_thinking_telemetry["clamped"] is True

    # always_on_levels model: "no thinking" clamps off -> low
    cfg_oss = _cfg(model="gpt-oss-120b", provider="ollama", base_url=LOCAL)
    dec_oss = intent_router.route_intent(
        "use no thinking; rename foo to bar in a.py",
        tmp_path,
        cfg_oss,
    )
    assert dec_oss.thinking_requested_level == "off"
    assert dec_oss.thinking_level == "low"
    assert dec_oss.thinking_clamped is True


def test_intent_router_respects_allow_orchestrator_thinking_override_false(tmp_path):
    cfg = _cfg(
        thinking_level="medium",
        allow_orchestrator_thinking_override=False,
    )
    dec = intent_router.route_intent(
        "use xhigh thinking for security review of auth.py",
        tmp_path,
        cfg,
    )
    assert dec.thinking_allow_override is False
    assert dec.thinking_level == "medium"
    assert dec.thinking_requested_level == "medium"


def test_intent_router_preserves_readonly_and_auto_route_allow_hosted_guards(tmp_path):
    cfg = _cfg(
        auto_route_specialties=True,
        auto_route_allow_hosted=False,
        allow_orchestrator_thinking_override=True,
    )
    dec = intent_router.route_intent(
        "Explain how auth.py works; do not modify anything; use high thinking",
        tmp_path,
        cfg,
    )
    assert dec.resolved_route == "ask"
    assert dec.requires_mutation is False
    assert cfg.auto_route_allow_hosted is False


# --------------------------------------------------------------------------- #
# 3. Campaign planner, executor clamping, override guard & trace inspector
# --------------------------------------------------------------------------- #

def test_workpackage_and_plan_round_trip_thinking_fields(tmp_path):
    wp = WorkPackage("WP-1", title="Security audit", thinking_level="high")
    wp2 = WorkPackage.from_dict(wp.to_dict())
    assert wp2.thinking_level == "high"

    plan = plan_campaign(
        "use low thinking for routine WPs and high thinking for security review",
        [
            {"wp_id": "WP-1", "title": "Update README docs", "target_files": ["README.md"]},
            {"wp_id": "WP-2", "title": "Security review of auth", "target_files": ["auth.py"]},
        ],
        project_root=tmp_path,
        is_git=False,
        cfg=_cfg(max_thinking_level="high"),
    )
    assert plan.thinking_policy["routine_level"] == "low"
    assert plan.thinking_policy["security_level"] == "high"
    by_id = {w.wp_id: w for w in plan.work_packages}
    assert by_id["WP-1"].thinking_level == "low"
    assert by_id["WP-2"].thinking_level == "high"

    rebuilt = CampaignPlan.from_dict(json.loads(json.dumps(plan.to_dict())))
    assert rebuilt.thinking_policy == plan.thinking_policy
    assert [w.thinking_level for w in rebuilt.work_packages] == ["low", "high"]


def test_campaign_parse_spec_parses_thinking_key():
    spec = (
        "# Harden auth\n"
        "## WP-1: Audit tokens\n"
        "files: auth.py\n"
        "thinking: high\n"
        "Check token validation.\n"
    )
    goal, wps = campaign_mod.parse_spec(spec)
    assert goal == "Harden auth"
    assert wps[0]["thinking_level"] == "high"


def test_campaign_plan_honors_allow_orchestrator_override_false(tmp_path):
    cfg = _cfg(
        thinking_level="medium",
        allow_orchestrator_thinking_override=False,
    )
    plan = plan_campaign(
        "use low thinking for routine WPs and high thinking for security review",
        [
            {"wp_id": "WP-1", "title": "Update README", "target_files": ["README.md"]},
            {"wp_id": "WP-2", "title": "Security audit", "target_files": ["auth.py"]},
        ],
        project_root=tmp_path,
        is_git=False,
        cfg=cfg,
    )
    assert all(w.thinking_level == "" for w in plan.work_packages)


def test_campaign_executor_clamps_worker_spec_and_max_thinking_level(
    tmp_path, monkeypatch
):
    (tmp_path / "mod.py").write_text("X = 1\n", encoding="utf-8")
    seen_cfgs: list[Config] = []

    def fake_run_task(workspace, run_cfg, client, agent, idx, task, apply=True):
        seen_cfgs.append(run_cfg)
        return loop_types.TaskResult(
            results=[], reply="ok", applied=True, changed=["mod.py"],
            idx=None, stats={},
        )

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task", fake_run_task)
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda cfg: object())
    monkeypatch.setattr("pedacito.agent.Agent", lambda idx, client, cfg: object())

    # 1. Worker profile has always_on_levels (gpt-oss-120b) -> "off" clamps to "low"
    #    and global max_thinking_level="medium" clamps "xhigh" to "medium".
    cfg = _cfg(
        model="gemini-3-pro",
        provider="gemini",
        max_thinking_level="medium",
        profiles={
            "fast_oss": {
                "base_url": LOCAL,
                "model": "gpt-oss-120b",
                "provider": "ollama",
                "vram_gb": 48,
            },
            "deep_gemini": {
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "model": "gemini-3-pro",
                "provider": "gemini",
            },
        },
        roles={
            "worker_fast": "fast_oss",
            "worker_systems": "deep_gemini",
        },
    )

    plan = plan_campaign(
        "turn off thinking for quick edits and use xhigh thinking for security review",
        [
            WorkPackage("WP-1", title="Quick typo fix", target_files=["mod.py"],
                        profile_tier="worker_fast", thinking_level="off"),
            WorkPackage("WP-2", title="Security review", target_files=["mod.py"],
                        profile_tier="worker_systems", thinking_level="xhigh"),
        ],
        project_root=tmp_path,
        is_git=False,
        cfg=cfg,
    )
    # Planner already clamped WP-1 off -> low and WP-2 xhigh -> medium.
    assert plan.work_packages[0].thinking_level == "low"
    assert plan.work_packages[1].thinking_level == "medium"

    # Also prove execution-time strict clamping even if a WP carries unclamped levels:
    plan.work_packages[0].thinking_level = "off"
    plan.work_packages[1].thinking_level = "xhigh"
    approve_plan(plan)

    emitted: list[tuple[str, str, dict]] = []
    runner = CampaignRunner(
        plan,
        cfg=cfg,
        wp_executor=build_agent_wp_executor(cfg),
        event_callback=lambda name, wp, data: emitted.append(
            (name, wp.wp_id if wp else "", dict(data or {}) if isinstance(data, dict) else {})
        ),
    )
    res = runner.run()
    assert res["ok"] is True

    assert len(seen_cfgs) == 2
    assert seen_cfgs[0].thinking_level == "low"      # off clamped on always_on_levels
    assert seen_cfgs[0].disable_thinking is False
    assert seen_cfgs[1].thinking_level == "medium"   # xhigh clamped to max_thinking_level=medium

    # Campaign event stream received wp_thinking_policy for each WP
    policy_events = [row for row in emitted if row[0] == "wp_thinking_policy"]
    assert len(policy_events) == 2
    assert policy_events[0][1] == "WP-1" and policy_events[0][2]["clamped"] is True
    assert policy_events[1][1] == "WP-2" and policy_events[1][2]["effective_level"] == "medium"
    assert policy_events[1][2]["clamped"] is True

    # Execution Trace Inspector reads the emitted campaign_wp_thinking events!
    trace = trace_store.build_execution_trace(tmp_path)
    policy_spans = [
        s for s in trace.spans if s.name.startswith("gate:thinking_policy")
    ]
    assert len(policy_spans) >= 2
    assert "thinking_decisions" in trace.routing
    assert len(trace.routing["thinking_decisions"]) >= 2
    assert any(
        d["wp_id"] == "WP-2" and d["effective_level"] == "medium" and d["clamped"]
        for d in trace.routing["thinking_decisions"]
    )
