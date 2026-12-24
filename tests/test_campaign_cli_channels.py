"""v0.8.4: `pdc campaign` CLI subcommands and campaign channel alerts.

Covers the parser surface, the plan -> approve -> status/list/report flow in a
temporary non-git project, and the `notify_campaign_event` formatter/scrubber
with a mocked channel transport (no network).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from pedacito import channels  # noqa: E402
from pedacito.channels import (  # noqa: E402
    CAMPAIGN_ALERT_EVENTS,
    RelayChannel,
    format_campaign_alert,
    notify_campaign_event,
)
from pedacito.cli import dispatch, registry  # noqa: E402
from pedacito.cli.parser import build_parser  # noqa: E402
from pedacito.config import Config  # noqa: E402


# --------------------------------------------------------------------------- #
# parser recognition
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("argv,action", [
    (["campaign", "plan", "Improve", "docs"], "plan"),
    (["campaign", "approve", "camp_1"], "approve"),
    (["campaign", "run", "camp_1"], "run"),
    (["campaign", "resume", "camp_1"], "resume"),
    (["campaign", "status"], "status"),
    (["campaign", "status", "camp_1"], "status"),
    (["campaign", "list"], "list"),
    (["campaign", "report", "camp_1"], "report"),
    (["campaign", "self-check"], "self-check"),
])
def test_parser_recognizes_every_campaign_action(argv, action):
    args = build_parser().parse_args(argv)
    assert args.cmd == "campaign"
    assert args.campaign_action == action


# CLI-10: operator subcommands
@pytest.mark.parametrize("argv,action", [
    (["campaign", "gate", "camp_1", "WP-1", "approve"], "gate"),
    (["campaign", "gate", "camp_1", "WP-1", "reject", "--reason", "bad"], "gate"),
    (["campaign", "pause", "camp_1"], "pause"),
    (["campaign", "takeover", "camp_1", "WP-1"], "takeover"),
    (["campaign", "restore", "camp_1", "WP-1"], "restore"),
])
def test_parser_recognizes_operator_actions(argv, action):
    args = build_parser().parse_args(argv)
    assert args.cmd == "campaign"
    assert args.campaign_action == action


def test_campaign_cli_gate_decision_and_reason_args():
    gate = build_parser().parse_args(
        ["campaign", "gate", "camp_1", "WP-1", "reject", "--reason", "rewrite"])
    assert gate.campaign_id == "camp_1"
    assert gate.wp_id == "WP-1"
    assert gate.decision == "reject"
    assert gate.reason == "rewrite"


def test_parser_campaign_flags_and_defaults():
    plan = build_parser().parse_args([
        "campaign", "plan", "Improve", "docs",
        "--spec", "spec.json", "--max-cost", "1.50",
        "--max-minutes", "20", "--no-worktrees", "--json",
    ])
    assert plan.goal == ["Improve", "docs"]
    assert plan.spec == "spec.json"
    assert plan.max_cost == 1.5
    assert plan.max_minutes == 20.0
    assert plan.no_worktrees is True
    assert plan.json is True

    run = build_parser().parse_args([
        "campaign", "run", "camp_1",
        "--allow-unsafe-self-edit", "--channels", "ntfy,desk", "--json",
    ])
    assert run.campaign_id == "camp_1"
    assert run.allow_unsafe_self_edit is True
    assert run.channels == "ntfy,desk"

    status = build_parser().parse_args(["campaign", "status"])
    assert status.campaign_id == ""

    assert registry.COMMAND_HANDLERS["campaign"] == (
        "cmd_campaign", "_cmd_campaign")
    assert "campaign" in registry.LIGHT_COMMANDS


def test_parser_campaign_accepts_config_and_profile():
    """CLI-17: `pdc campaign plan/run/resume` accept `--config`/`--profile`."""
    plan = build_parser().parse_args([
        "campaign", "plan", "Improve", "docs",
        "--config", "custom.toml", "--profile", "worker_fast",
    ])
    assert plan.config == "custom.toml"
    assert plan.profile == "worker_fast"

    run = build_parser().parse_args([
        "campaign", "run", "camp_1", "--config", "custom.toml",
        "--profile", "worker_fast",
    ])
    assert run.config == "custom.toml"
    assert run.profile == "worker_fast"

    resume = build_parser().parse_args([
        "campaign", "resume", "camp_1", "--config", "custom.toml",
        "--profile", "worker_fast",
    ])
    assert resume.config == "custom.toml"
    assert resume.profile == "worker_fast"


def test_campaign_gate_stack_falls_back_to_active_local_profile():
    """CLI-11: with no explicit gate role, a live local profile is used as the
    gate profile (so review gates run), while a bare Config() stays gated off."""
    from pedacito.cli import cmd_campaign

    cfg = Config()
    cfg.profiles = {"worker_local": {"base_url": "http://127.0.0.1:1234/v1",
                                     "model": "local-model"}}
    cfg.active_profile = "worker_local"
    cfg.auto_route_allow_hosted = False
    gate_hook, enforcer, controller = cmd_campaign._campaign_gate_stack(
        Path("."), cfg)
    assert gate_hook is not None

    gate_hook_bare, _, _ = cmd_campaign._campaign_gate_stack(
        Path("."), Config())
    assert gate_hook_bare is None


# --------------------------------------------------------------------------- #
# end-to-end CLI flow (temp non-git directory)
# --------------------------------------------------------------------------- #

def _run(capsys, argv):
    code = dispatch.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def test_campaign_cli_plan_approve_status_list_report_self_check(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    code, out, err = _run(
        capsys, ["campaign", "plan", "Improve the docs", "--json"])
    assert code == 0, err
    planned = json.loads(out)
    campaign_id = planned["campaign_id"]
    assert planned["approved"] is False
    assert planned["goal"] == "Improve the docs"
    assert planned["order"] == ["WP-1"]
    assert planned["work_packages"][0]["dependencies"] == []
    assert Path(planned["journal_path"]).is_file()

    # Running before approval refuses without touching the project.
    code, out, err = _run(capsys, ["campaign", "run", campaign_id])
    assert code == 2
    assert "not approved" in err

    code, out, err = _run(
        capsys, ["campaign", "approve", campaign_id, "--json"])
    assert code == 0, err
    assert json.loads(out)["approved"] is True

    code, out, err = _run(
        capsys, ["campaign", "status", campaign_id, "--json"])
    assert code == 0, err
    status = json.loads(out)
    assert status["approved"] is True
    assert status["work_packages"][0]["status"] == "pending"
    assert "ledger" in status

    code, out, err = _run(capsys, ["campaign", "list", "--json"])
    assert code == 0, err
    listed = json.loads(out)["campaigns"]
    assert [row["campaign_id"] for row in listed] == [campaign_id]

    code, out, err = _run(capsys, ["campaign", "report", campaign_id])
    assert code == 0, err
    assert "# Campaign handoff" in out
    assert "WP-1" in out
    assert "Auto-merged to main/master" in out

    code, out, err = _run(capsys, ["campaign", "self-check", "--json"])
    assert code == 0, err
    check = json.loads(out)
    assert check["safe"] is True
    assert check["is_editable_in_place"] is False


def _verified_run_spec(tmp_path, goal):
    """Spec with an explicit acceptance test so a real CLI run can Verify."""
    spec = tmp_path / "run_spec.json"
    spec.write_text(json.dumps({
        "goal": goal,
        "work_packages": [{
            "wp_id": "WP-1",
            "title": goal,
            "target_files": ["generated.txt"],
            "test_command": (
                "python -c \"import pathlib; raise SystemExit("
                "0 if pathlib.Path('generated.txt').is_file() else 1)\""),
        }],
    }), encoding="utf-8")
    return spec


def test_campaign_run_emits_completion_alert(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    spec = _verified_run_spec(tmp_path, "Run the campaign")
    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec), "--json"])
    assert code == 0, err
    campaign_id = json.loads(out)["campaign_id"]
    assert _run(capsys, ["campaign", "approve", campaign_id])[0] == 0

    alerts: list[tuple] = []

    def fake_notify(spec, event, payload, *, cfg=None):
        alerts.append((spec, event, payload))
        return {"desk": "sent"}

    # CAMPAIGN-03: the CLI wires the real agent executor; substitute a
    # deterministic fake so the run is offline and fast.
    import pedacito.campaign as campaign_mod

    def fake_executor_factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            ctx.ws.write("generated.txt", f"{wp.wp_id} applied\n")
            return {"ok": True, "summary": f"{wp.wp_id} applied",
                    "changed_files": ["generated.txt"]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        fake_executor_factory)
    monkeypatch.setattr(channels, "notify_campaign_event", fake_notify)
    code, out, err = _run(
        capsys, ["campaign", "run", campaign_id, "--channels", "desk",
                 "--json"])
    assert code == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True
    assert any(event == "campaign_completed" for _spec, event, _payload
               in alerts)


def test_campaign_run_json_stdout_is_pure_json(tmp_path, monkeypatch, capsys):
    """DF-092: `pdc campaign run --json` emits exactly one JSON document on
    stdout; loop/progress noise ("--- looking things up ---", "[map: ...]")
    is diverted to stderr instead of corrupting the JSON for callers."""
    monkeypatch.chdir(tmp_path)
    spec = _verified_run_spec(tmp_path, "Run quietly")
    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec), "--json"])
    assert code == 0, err
    campaign_id = json.loads(out)["campaign_id"]
    assert _run(capsys, ["campaign", "approve", campaign_id])[0] == 0

    import pedacito.campaign as campaign_mod

    def fake_executor_factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            print("--- looking things up ---")        # progress noise -> stdout
            print("[map: tier2, ~1 tokens, 1 files]")
            ctx.ws.write("generated.txt", f"{wp.wp_id} applied\n")
            return {"ok": True, "summary": f"{wp.wp_id} applied",
                    "changed_files": ["generated.txt"]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        fake_executor_factory)
    code, out, err = _run(capsys, ["campaign", "run", campaign_id, "--json"])
    assert code == 0, err
    payload = json.loads(out)          # pure, valid JSON on stdout
    assert payload["ok"] is True
    assert "looking things up" not in out
    assert "[map:" not in out
    assert "looking things up" in err  # the noise was diverted to stderr


def test_campaign_plan_reads_a_json_spec(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    spec = tmp_path / "campaign.json"
    spec.write_text(json.dumps({
        "goal": "Split the work",
        "work_packages": [
            {"wp_id": "WP-A", "title": "First", "target_files": ["a.py"]},
            {"wp_id": "WP-B", "title": "Second", "dependencies": ["WP-A"]},
        ],
    }), encoding="utf-8")

    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec), "--json"])
    assert code == 0, err
    planned = json.loads(out)
    assert planned["goal"] == "Split the work"
    assert planned["order"] == ["WP-A", "WP-B"]
    by_id = {wp["wp_id"]: wp for wp in planned["work_packages"]}
    assert by_id["WP-B"]["dependencies"] == ["WP-A"]


def test_campaign_plan_reads_a_markdown_spec(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    spec = tmp_path / "campaign.md"
    spec.write_text(
        "# Ship the refactor\n\n"
        "## WP-A: First slice\n"
        "files: a.py, b.py\n"
        "tier: worker_fast\n"
        "test: pytest -q a\n\n"
        "- [ ] Second slice\n"
        "files: c.py\n"
        "deps: WP-A\n",
        encoding="utf-8")

    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec), "--json"])
    assert code == 0, err
    planned = json.loads(out)
    assert planned["goal"] == "Ship the refactor"
    assert planned["order"] == ["WP-A", "WP-2"]
    by_id = {wp["wp_id"]: wp for wp in planned["work_packages"]}
    assert by_id["WP-A"]["title"] == "First slice"
    assert by_id["WP-A"]["target_files"] == ["a.py", "b.py"]
    assert by_id["WP-A"]["test_command"] == "pytest -q a"
    assert by_id["WP-2"]["dependencies"] == ["WP-A"]


# --------------------------------------------------------------------------- #
# CLI-10: gate / pause / takeover / restore delegate to the cockpit
# --------------------------------------------------------------------------- #

def test_campaign_cli_operator_subcommands_end_to_end(
        tmp_path, monkeypatch, capsys):
    from pedacito import checkpoints
    from pedacito.campaign_journal import load_campaign_journal

    monkeypatch.chdir(tmp_path)
    code, out, err = _run(
        capsys, ["campaign", "plan", "op actions", "--json"])
    assert code == 0, err
    campaign_id = json.loads(out)["campaign_id"]

    # pause -> paused
    code, out, err = _run(
        capsys, ["campaign", "pause", campaign_id, "--json"])
    assert code == 0, err
    assert json.loads(out)["status"] == "paused"

    assert _run(capsys, ["campaign", "approve", campaign_id])[0] == 0

    # takeover -> WP handed to the operator, campaign paused
    code, out, err = _run(
        capsys, ["campaign", "takeover", campaign_id, "WP-1", "--json"])
    assert code == 0, err
    assert json.loads(out)["takeover_wp_id"] == "WP-1"

    # restore -> rolls WP-1 back to its checkpoint
    (tmp_path / "app.py").write_text("before\n", encoding="utf-8")
    cp = checkpoints.create_checkpoint(tmp_path, label="campaign:WP-1")
    journal = load_campaign_journal(tmp_path, campaign_id)
    wp = next(w for w in journal.plan.work_packages if w.wp_id == "WP-1")
    wp.checkpoint_id = cp["id"]
    journal.record_wp(wp)
    journal.save()
    (tmp_path / "app.py").write_text("after\n", encoding="utf-8")

    code, out, err = _run(
        capsys, ["campaign", "restore", campaign_id, "WP-1", "--json"])
    assert code == 0, err
    assert json.loads(out)["checkpoint_id"] == cp["id"]
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "before\n"

    # gate -> approve a gated package
    journal = load_campaign_journal(tmp_path, campaign_id)
    wp = next(w for w in journal.plan.work_packages if w.wp_id == "WP-1")
    wp.status = "gated"
    journal.record_wp(wp)
    journal.save()

    code, out, err = _run(
        capsys, ["campaign", "gate", campaign_id, "WP-1", "approve", "--json"])
    assert code == 0, err
    assert json.loads(out)["status"] == "applied"


# --------------------------------------------------------------------------- #
# channel alert formatting, scrubbing and dispatch
# --------------------------------------------------------------------------- #

_PAYLOADS = {
    "gate_pending": {"campaign_id": "camp_x", "wp_id": "WP-1",
                     "title": "Review gates", "reason": "needs review"},
    "wp_blocked": {"campaign_id": "camp_x", "wp_id": "WP-2",
                   "error": "lock contention"},
    "wp_escalated": {"campaign_id": "camp_x", "wp_id": "WP-3",
                     "repair_attempts": 3, "error": "repair cap exhausted"},
    "wp_failed": {"campaign_id": "camp_x", "wp_id": "WP-4",
                  "error": "tests failed"},
    "budget_paused": {"campaign_id": "camp_x", "reason": "cost cap",
                      "cost_usd": 1.25, "max_cost": 1.0,
                      "elapsed_seconds": 60.0, "max_minutes": 10.0},
    "campaign_completed": {"campaign_id": "camp_x", "applied": 2,
                           "failed": 1, "blocked": 0},
    "gate_decided": {"campaign_id": "camp_x", "wp_id": "WP-5",
                     "decision": "approve"},
}


@pytest.mark.parametrize("event", CAMPAIGN_ALERT_EVENTS)
def test_format_campaign_alert_is_concise_and_event_specific(event):
    title, message = format_campaign_alert(event, _PAYLOADS[event])
    assert title and message
    assert "\n" not in title and "\n" not in message
    assert "camp_x" in message
    if event == "campaign_completed":
        assert "handoff" in title.lower()
    if event == "budget_paused":
        assert "paused" in title.lower()


def test_format_campaign_alert_ignores_unknown_events():
    assert format_campaign_alert("not_a_campaign_event", {}) == ("", "")


def _cfg_with_desk() -> Config:
    cfg = Config()
    cfg.permission_relay_channels = [
        {"name": "desk", "kind": "ntfy", "url": "https://ntfy.sh/topic"},
    ]
    return cfg


def test_notify_campaign_event_scrubs_secrets_and_dispatches(monkeypatch):
    captured: dict = {}

    def fake_post(channel, cfg, body_obj, *, source_label="<relay>"):
        captured["channel"] = channel.name
        captured["body"] = body_obj
        captured["label"] = source_label
        return "sent"

    monkeypatch.setattr(channels, "_post_json", fake_post)
    secret = "AKIAIOSFODNN7EXAMPLE"
    payload = {
        "campaign_id": "camp_x",
        "wp_id": "WP-1",
        "title": f"Fix auth with {secret}",
        "error": f"leaked token {secret}",
    }

    out = notify_campaign_event(
        [RelayChannel("desk", "ntfy", "https://ntfy.sh/topic")],
        "wp_failed", payload, cfg=_cfg_with_desk())

    assert out == {"desk": "sent"}
    assert captured["channel"] == "desk"
    assert captured["label"] == "<campaign-alert>"
    body = captured["body"]
    assert body["kind"] == "campaign_alert"
    assert body["event"] == "campaign_wp_failed"
    assert body["wp_id"] == "WP-1"
    assert secret not in json.dumps(body)
    assert "[REDACTED]" in body["title"]
    assert "[REDACTED]" in body["message"]


def test_notify_campaign_event_resolves_a_channels_selector(monkeypatch):
    calls = []

    def fake_post(channel, cfg, body_obj, *, source_label="<relay>"):
        calls.append(channel.name)
        return "sent"

    monkeypatch.setattr(channels, "_post_json", fake_post)
    cfg = _cfg_with_desk()
    assert notify_campaign_event("desk", "gate_pending", {"campaign_id": "c"},
                                 cfg=cfg) == {"desk": "sent"}
    assert calls == ["desk"]
    assert notify_campaign_event("missing", "gate_pending", {}, cfg=cfg) == {}


def test_notify_campaign_event_without_channels_or_known_event(monkeypatch):
    def fail_post(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("no channel should be dispatched")

    monkeypatch.setattr(channels, "_post_json", fail_post)
    assert notify_campaign_event("missing", "wp_failed", {},
                                 cfg=_cfg_with_desk()) == {}
    assert notify_campaign_event(None, "not_a_campaign_event", {},
                                 cfg=_cfg_with_desk()) == {}


# --------------------------------------------------------------------------- #
# CAMPAIGN-01: the CLI planner builds/loads the index and infers JS edges
# --------------------------------------------------------------------------- #

def test_campaign_plan_infers_js_dependencies_via_index(
        tmp_path, monkeypatch, capsys):
    from pedacito import chunker_ts
    if not chunker_ts.TS_AVAILABLE:
        pytest.skip("tree-sitter unavailable (JS import extraction degrades)")

    monkeypatch.chdir(tmp_path)
    # A JS chain: c.js imports b.js imports a.js.
    (tmp_path / "a.js").write_text("export const a = 1;\n", encoding="utf-8")
    (tmp_path / "b.js").write_text(
        'import { a } from "./a.js";\nexport const b = a;\n', encoding="utf-8")
    (tmp_path / "c.js").write_text(
        'import { b } from "./b.js";\nexport const c = b;\n', encoding="utf-8")
    spec = tmp_path / "campaign.json"
    spec.write_text(json.dumps({
        "goal": "wire the js chain",
        "work_packages": [
            {"wp_id": "WP-1", "title": "a", "target_files": ["a.js"]},
            {"wp_id": "WP-2", "title": "b", "target_files": ["b.js"]},
            {"wp_id": "WP-3", "title": "c", "target_files": ["c.js"]},
        ],
    }), encoding="utf-8")

    code, out, err = _run(
        capsys, ["campaign", "plan", "--spec", str(spec), "--json"])
    assert code == 0, err
    planned = json.loads(out)
    by_id = {wp["wp_id"]: wp for wp in planned["work_packages"]}
    assert by_id["WP-2"]["dependencies"] == ["WP-1"]
    assert by_id["WP-3"]["dependencies"] == ["WP-2"]
    # JS project, but no test files on disk: the auto-default test command is
    # empty (WP-8522 / BUG-005), never a pytest guess.
    assert by_id["WP-1"]["test_command"] == ""
