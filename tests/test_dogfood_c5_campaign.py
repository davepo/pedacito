"""R-501 (v0.8.6): Cycle-5 dogfood campaign regressions.

Deterministic and offline. Covers the four defects fixed in Repair Work
Package R-501:

* C1 -- a hybrid campaign ignored each WP's ``profile_tier`` for the actual
  model call: ``build_agent_wp_executor`` derived the worker ``Config`` for
  warnings/thinking clamps but still built the ``LLMClient`` from the base
  profile, so every wire call hit the base model.
* H2 -- a parked WP lost its ``gate_decision`` (``None`` on the journal record)
  and surfaced only the opaque ``"blocked by campaign gate"`` error.
* M3 -- a WP test command could name the same test file twice (``./tests/x.py``
  vs ``tests/x.py``), e.g. ``node --test x.js x.js``.
* L3 -- ``pdc campaign plan`` repeated a spec's leading WP id in the title
  (``WP-1 WP-1 Fix ...``).
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito.campaign import (  # noqa: E402
    CampaignRunner,
    WorkPackage,
    WPExecutionContext,
    approve_plan,
    build_agent_wp_executor,
    default_test_command,
    parse_spec,
    plan_campaign,
)
from pedacito.campaign_gates import (  # noqa: E402
    TieredGateEvaluator,
    make_gate_hook,
)
from pedacito.campaign_journal import (  # noqa: E402
    CampaignJournal,
    load_campaign_journal,
    make_journal_hook,
)
from pedacito.config import Config  # noqa: E402


# --------------------------------------------------------------------------- #
# C1: the worker client binds to the WP's profile_tier
# --------------------------------------------------------------------------- #

def test_executor_binds_client_to_wp_profile_tier(tmp_path, monkeypatch):
    """A tiered WP must build its LLMClient from the tier's derived config, not
    the base profile, so the actual model call hits the WP's ``profile_tier``."""
    from pedacito.loop import types as loop_types

    cfg = Config()
    cfg.base_url = "https://api.deepseek.com/v1"
    cfg.model = "deepseek-flash"
    cfg.active_profile = "deepseek-flash"
    cfg.sources = {}
    cfg.auto_route_allow_hosted = True
    cfg.profiles = {
        "deepseek-flash": {"base_url": "https://api.deepseek.com/v1",
                           "model": "deepseek-flash"},
        "qwen3_8": {"base_url": "http://127.0.0.1:1234/v1",
                    "model": "qwen3_8-27b"},
    }
    cfg.roles = {}

    # Keep the config-fitting probes offline/deterministic.
    monkeypatch.setattr("pedacito.config.auto_fit",
                        lambda cfg_, verbose=False: None)

    captured: dict = {}

    def fake_run_task(root, cfg_, client, agent, idx, task, apply=True):
        captured["run_cfg"] = cfg_
        captured["client_cfg"] = getattr(client, "cfg", None)
        return loop_types.TaskResult(results=[], reply="ok", applied=True,
                                     changed=["mod.py"], idx=None, stats={})

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task", fake_run_task)

    def fake_llm_client(cfg_):
        return SimpleNamespace(cfg=cfg_)

    monkeypatch.setattr("pedacito.llm.LLMClient", fake_llm_client)
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda idx, client, cfg_: object())

    wp = WorkPackage("WP-2", title="t", target_files=["mod.py"],
                     profile_tier="qwen3_8")
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None, index=object(),
                             thinking_decision={"effective_level": "",
                                                "source": "test"})
    out = build_agent_wp_executor(cfg)(wp, ctx)

    assert out["ok"] is True
    # The client AND the loop config must bind to the tier's endpoint/model.
    assert captured["client_cfg"].model == "qwen3_8-27b"
    assert captured["client_cfg"].base_url == "http://127.0.0.1:1234/v1"
    assert captured["run_cfg"].model == "qwen3_8-27b"
    assert captured["run_cfg"].base_url == "http://127.0.0.1:1234/v1"


def test_executor_keeps_base_client_when_tier_routes_same(tmp_path, monkeypatch):
    """When the WP's tier routes to the base model/base_url, the shared base
    config is reused (no pointless re-derivation / fresh client)."""
    from pedacito.loop import types as loop_types

    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1234/v1"
    cfg.model = "local-model"
    cfg.active_profile = "local"
    cfg.sources = {}
    cfg.profiles = {
        "local": {"base_url": "http://127.0.0.1:1234/v1",
                  "model": "local-model"},
    }
    cfg.roles = {"worker_fast": "local"}

    monkeypatch.setattr("pedacito.config.auto_fit",
                        lambda cfg_, verbose=False: None)

    captured: dict = {}

    def fake_run_task(root, cfg_, client, agent, idx, task, apply=True):
        captured["run_cfg"] = cfg_
        captured["client_cfg"] = getattr(client, "cfg", None)
        return loop_types.TaskResult(results=[], reply="ok", applied=True,
                                     changed=["mod.py"], idx=None, stats={})

    monkeypatch.setattr("pedacito.loop.orchestrator.run_task", fake_run_task)
    monkeypatch.setattr("pedacito.llm.LLMClient",
                        lambda cfg_: SimpleNamespace(cfg=cfg_))
    monkeypatch.setattr("pedacito.agent.Agent",
                        lambda idx, client, cfg_: object())

    wp = WorkPackage("A", title="t", target_files=["mod.py"],
                     profile_tier="worker_fast")
    ctx = WPExecutionContext(wp=wp, root=tmp_path, ws=None, index=object(),
                             thinking_decision={"effective_level": "",
                                                "source": "test"})
    out = build_agent_wp_executor(cfg)(wp, ctx)

    assert out["ok"] is True
    # The tier maps to the active profile: the base config is reused unchanged.
    assert captured["run_cfg"] is cfg
    assert captured["client_cfg"] is cfg


# --------------------------------------------------------------------------- #
# H2: gate parks with a persisted decision and an informative error
# --------------------------------------------------------------------------- #

def test_gate_persists_decision_and_reason(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")

    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False, campaign_id="h2")
    approve_plan(plan)
    journal = CampaignJournal(root, "h2", plan=plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    hook = make_gate_hook(TieredGateEvaluator(
        llm_caller=lambda m, t, s, tools:
            '{"verdict": "escalate", "reasons": ["needs human review"]}',
        profile_used="gate"))
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook,
                            journal_hook=make_journal_hook(journal))
    result = runner.run()

    assert result["gated"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "gated"
    # The error names the gate's actual reason, never just the opaque wording.
    assert "needs human review" in (wp.error or "")

    # The gate decision is persisted on the WP record (not left as None).
    rec = journal.wp_records["A"]
    assert rec["gate_decision"]["verdict"] == "escalate"
    assert rec["gate_decision"]["profile_used"] == "gate"
    assert "needs human review" in rec["gate_decision"]["reasons"]
    assert "token_usage" in rec["gate_decision"]

    loaded = load_campaign_journal(root, "h2")
    assert loaded.wp_records["A"]["gate_decision"]["verdict"] == "escalate"
    assert "needs human review" in \
        loaded.wp_records["A"]["gate_decision"]["reasons"]


def test_gate_rejected_without_fixes_includes_verdict_reason(tmp_path):
    """A hard rejection with no recoverable fixes must still carry a reason."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")

    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    def executor(wp, ctx):
        ctx.ws.edit("mod.py", "VALUE = 1", "VALUE = 2")
        return {"ok": True, "summary": "bumped"}

    hook = make_gate_hook(TieredGateEvaluator(
        llm_caller=lambda m, t, s, tools: '{"verdict": "rejected"}'))
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            gate_hook=hook)
    result = runner.run()

    assert result["gated"] == ["A"]
    wp = plan.work_packages[0]
    assert wp.status == "gated"
    assert "verdict: rejected" in (wp.error or "")


# --------------------------------------------------------------------------- #
# M3: a WP test command never duplicates a test file path
# --------------------------------------------------------------------------- #

def test_default_test_command_dedupes_and_normalises_test_paths(tmp_path):
    root = tmp_path / "py"
    root.mkdir()
    (root / "tests").mkdir()
    (root / "tests" / "test_mod.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8")

    # The same test file spelled three ways (source-derived, bare, `./`) must
    # appear exactly once in the command.
    cmd = default_test_command(
        ["mod.py", "tests/test_mod.py", "./tests/test_mod.py"],
        project_root=root)
    assert cmd == "python -m pytest tests/test_mod.py -x -q"
    assert cmd.count("test_mod.py") == 1


def test_default_test_command_js_stays_single_file(tmp_path):
    """A JS test-file target must never render ``node --test x.js x.js``."""
    root = tmp_path / "js"
    root.mkdir()
    (root / "x.test.js").write_text("", encoding="utf-8")

    cmd = default_test_command(["x.test.js", "./x.test.js"], project_root=root)
    assert cmd == "node --test"


# --------------------------------------------------------------------------- #
# L3: a spec heading already leading with its WP id is not doubled
# --------------------------------------------------------------------------- #

def test_parse_spec_strips_duplicate_leading_wp_id():
    goal, wps = parse_spec(
        "# Goal\n\n"
        "## WP-1: Fix the first thing\n"
        "files: a.py\n\n"
        "## WP-2 Fix the second thing\n"
        "files: b.py\n")
    by_id = {w["wp_id"]: w for w in wps}
    assert by_id["WP-1"]["title"] == "Fix the first thing"
    assert by_id["WP-2"]["title"] == "Fix the second thing"
    assert not by_id["WP-2"]["title"].startswith("WP-2")


def test_parse_spec_keeps_prose_that_merely_starts_with_wp():
    """'WordPress plugin' is free prose, not a work-package id."""
    goal, wps = parse_spec(
        "# Goal\n\n"
        "## WordPress plugin\n"
        "files: a.py\n")
    assert wps[0]["wp_id"] == "WP-1"
    assert wps[0]["title"] == "WordPress plugin"
