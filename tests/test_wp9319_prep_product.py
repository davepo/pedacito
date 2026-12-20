"""WP-9319 prep product slice: bounded regressions for the two authorized
WP-9619 exhausted-package release-gate fixes.

F02  `usage` is a first-class registry command (pedacito/cli/registry.py)
     instead of an ad-hoc dispatch fallback.
F06a the campaign retry counter never lands in ``wp.micro_facts``, so the
     internal ``_exec_attempt`` marker cannot leak into handed-off or
     published micro_facts while attempt lineage (attempt_index/retry_of)
     and genuine user micro_facts stay intact.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import session_ctx  # noqa: E402
from pedacito.campaign import (  # noqa: E402
    CampaignPlan,
    CampaignRunner,
    WorkPackage,
    approve_plan,
    plan_campaign,
)
from pedacito.config import Config  # noqa: E402


# --------------------------------------------------------------------------- #
# F02: usage registry coverage
# --------------------------------------------------------------------------- #

def test_usage_is_registered_in_command_handlers():
    from pedacito.cli import registry
    assert registry.COMMAND_HANDLERS.get("usage") == ("cmd_state", "_cmd_usage")


def test_usage_handler_resolves_through_synced_runtime():
    from pedacito.cli import dispatch
    dispatch._load_runtime()
    handler = dispatch._resolve_handler("usage")
    assert callable(handler)
    assert handler.__name__ == "_cmd_usage"
    assert handler.__module__ == "pedacito.cli.cmd_state"


def test_usage_dispatches_end_to_end_without_config(tmp_path, capsys):
    # A missing project root must reach the handler through the early
    # dispatch branch and exit 2 -- proving registry resolution works in the
    # real CLI path (deep behavior lives in tests/test_wp9619_cli_usage.py).
    from pedacito.cli import dispatch
    missing = tmp_path / "no-such-project"
    code = dispatch.main(["usage", "--root", str(missing), "--json"])
    out, err = capsys.readouterr()
    assert code == 2
    assert out == ""
    assert "usage:" in err


# --------------------------------------------------------------------------- #
# F06a: _exec_attempt never leaks into handed-off/published micro_facts
# --------------------------------------------------------------------------- #

class _RecordingBlackboard:
    """Minimal duck-typed blackboard recording published payloads."""

    def __init__(self):
        self.published: list[tuple[str, dict]] = []

    def acquire_lock(self, scope, rel, sid, **kw):
        return True, None

    def release_lock(self, scope, rel, sid):
        return True

    def publish(self, scope, topic, sid, payload):
        self.published.append((topic, dict(payload)))
        return None


def _chain_plan(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    plan = plan_campaign(
        "leak",
        [WorkPackage("A", target_files=["mod.py"]),
         WorkPackage("B", target_files=["other.py"], dependencies=["A"])],
        project_root=root, is_git=False)
    approve_plan(plan)
    return root, plan


def test_exec_attempt_never_leaks_into_handoff_or_publish(tmp_path):
    root, plan = _chain_plan(tmp_path)
    bb = _RecordingBlackboard()
    captured: dict = {}

    def executor(wp, ctx):
        if wp.wp_id == "A":
            ctx.ws.write("a_out.txt", "from A\n")
            wp.micro_facts["note"] = "hello"
            return {"ok": True, "summary": "A brief"}
        captured["handoffs"] = [h.to_dict() for h in ctx.handoffs]
        ctx.ws.write("b_out.txt", "from B\n")
        return {"ok": True, "summary": "B brief"}

    runner = CampaignRunner(plan, cfg=Config(), blackboard=bb,
                            wp_executor=executor)
    result = runner.run()
    assert result["ok"] is True

    # The dependency handoff carries genuine user facts only.
    (handoff,) = captured["handoffs"]
    assert handoff["wp_id"] == "A"
    assert handoff["micro_facts"] == {"note": "hello"}
    assert "_exec_attempt" not in handoff["micro_facts"]

    # The WP's own micro_facts stay user-only too.
    a_wp = plan.work_packages[0]
    assert a_wp.micro_facts.get("note") == "hello"
    assert "_exec_attempt" not in a_wp.micro_facts

    # Published blackboard payloads are clean as well.
    payloads = {p["wp_id"]: p for topic, p in bb.published
                if topic == "campaign_wp"}
    assert "_exec_attempt" not in payloads["A"]["micro_facts"]
    assert payloads["A"]["micro_facts"].get("note") == "hello"


def test_retry_lineage_still_increments_without_the_marker(tmp_path, monkeypatch):
    from pedacito.campaign_gates import RepairEscalationController
    root = tmp_path / "proj"
    root.mkdir()
    (root / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    plan = plan_campaign("g", [WorkPackage("A", target_files=["mod.py"])],
                         project_root=root, is_git=False)
    approve_plan(plan)

    lineage: list[dict] = []
    monkeypatch.setattr(session_ctx, "apply_usage_lineage",
                        lambda cfg, **kw: lineage.append(dict(kw)))

    calls = {"n": 0}

    def executor(wp, ctx):
        calls["n"] += 1
        if calls["n"] == 1:
            ctx.ws.write("mod.py", "VALUE = 9\n")
            raise RuntimeError("frontend contract failure")
        ctx.ws.write("mod.py", "VALUE = 2\n")
        return {"ok": True, "summary": "fixed", "changed_files": ["mod.py"]}

    controller = RepairEscalationController(root, max_repair_attempts=2)
    runner = CampaignRunner(plan, cfg=Config(), wp_executor=executor,
                            repair_controller=controller)
    result = runner.run()
    assert result["ok"] is True

    # Attempt lineage survives the move to runner state: initial attempt 1,
    # repair re-run attempt 2 with retry_of pointing at the WP itself.
    child_calls = [row for row in lineage if row.get("child_id") == "A"]
    assert [row["attempt_index"] for row in child_calls] == [1, 2]
    assert child_calls[0]["retry_of"] == ""
    assert child_calls[1]["retry_of"] == "A"

    # The internal marker never re-enters user micro_facts.
    wp = plan.work_packages[0]
    assert "_exec_attempt" not in wp.micro_facts


def test_user_micro_facts_roundtrip_is_preserved(tmp_path):
    # The fix must not change the plan JSON contract (WP-8403 round-trip):
    # genuine user micro_facts serialize exactly as the runner left them.
    root, plan = _chain_plan(tmp_path)
    plan.work_packages[0].micro_facts["note"] = "hello"
    back = CampaignPlan.from_dict(json.loads(json.dumps(plan.to_dict())))
    assert back.work_packages[0].micro_facts == {"note": "hello"}
    assert root.exists()