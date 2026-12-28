"""WP-9901B Slice 4C: the revision-bound Issue-to-PR workflow, the opt-in
read-only Independent Critic pass and the 7-locale GUI key parity.

Deterministic and fully offline: every network seam (issue reader, gh runner,
remote mutation, local check) is injected, sockets are guarded against
outbound connections, ``gh`` invocations fail the test, and the critic runs
against fake clients with planted judgments. No real model, no real remote.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli
from pedacito import critic as critic_mod
from pedacito import issue_workflow as iw
from pedacito.config import Config

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
COMMUNITY_CODES = ("fr", "de", "pt-br", "ja", "zh")

# ---------------------------------------------------------------------------
# shared fixtures
# ---------------------------------------------------------------------------

_PATCH_APP = """--- a/app.py
+++ b/app.py
@@ -1,2 +1,4 @@
 def parse(value):
-    return value
+    if not valid(value):
+        raise ValueError("stale")
+    return value
"""

_REAL_GIT_RUN = subprocess.run


def _git_repo(tmp: Path) -> Path:
    """A tiny git repo so patch application and head SHAs are realistic."""
    for args in (["init", "-q"],
                 ["config", "user.email", "test@pedacito.test"],
                 ["config", "user.name", "Pedacito Test"],
                 ["config", "gc.auto", "0"],
                 ["config", "gc.autoDetach", "false"],
                 ["config", "maintenance.auto", "false"]):
        _REAL_GIT_RUN(["git", *args], cwd=str(tmp), check=True,
                      capture_output=True)
    (tmp / "app.py").write_text("def parse(value):\n    return value\n",
                               encoding="utf-8")
    (tmp / "valid.py").write_text("def valid(v):\n    return v is not None\n",
                                  encoding="utf-8")
    _REAL_GIT_RUN(["git", "add", "-A"], cwd=str(tmp), check=True,
                  capture_output=True)
    _REAL_GIT_RUN(["git", "commit", "-qm", "init"], cwd=str(tmp),
                  check=True, capture_output=True)
    return tmp


def _fail(*args, **kwargs):  # pragma: no cover - guard helper
    raise AssertionError("network or gh access attempted during an "
                         "offline/deterministic test")


@pytest.fixture
def no_network(monkeypatch):
    """Zero-network guard: outbound sockets, urllib and gh all explode."""
    monkeypatch.setattr(socket, "create_connection", _fail)
    monkeypatch.setattr(socket.socket, "connect", _fail)
    monkeypatch.setattr(urllib.request, "urlopen", _fail)

    real_run = subprocess.run

    def guarded_run(argv, *args, **kwargs):
        first = str(argv[0]) if isinstance(argv, (list, tuple)) and argv else ""
        base = first.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
        if base in ("gh", "gh.exe"):
            _fail()
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(iw, "_default_gh_issue_reader", _fail)
    monkeypatch.setattr(iw, "_default_remote_mutation", _fail)
    return guarded_run


@pytest.fixture
def project(tmp_path, no_network):
    """A git-backed project with a local issue brief and patch file."""
    _git_repo(tmp_path)
    (tmp_path / "brief.md").write_text(
        "# Parser accepts stale input\n\nThe parser must reject stale "
        "approval.\n", encoding="utf-8")
    (tmp_path / "patch.diff").write_text(_PATCH_APP, encoding="utf-8")
    return tmp_path


def _check_cmd(tmp: Path) -> str:
    script = tmp / "ok_check.py"
    script.write_text("print('all tests passed')\n", encoding="utf-8")
    return f"{sys.executable} {script}"


# ---------------------------------------------------------------------------
# A. revision-bound durable task record
# ---------------------------------------------------------------------------

def test_full_stage_chain_one_durable_record(project):
    """create → repro → implement → hunk review → draft PR → CI triage →
    review feedback all land in ONE record under .pedacito/issue_workflows,
    with every required field, readable across fresh instances."""
    wf = iw.IssueWorkflow(project)
    rec = wf.create_task("#123", brief_text="The parser must reject stale "
                                            "approval.", title="Parser fix")
    tid = rec["task_id"]
    state_file = project / ".pedacito" / "issue_workflows" / f"{tid}.json"
    assert state_file.is_file()

    rec = wf.record_repro(tid, {"summary": "stale input accepted",
                                "source": "#123"})
    assert rec["stage"] == "reproduction" or rec["repro_evidence"]

    rec = wf.implement(tid, patch=_PATCH_APP, apply=True)
    assert rec["implementation"]["applied"] is True
    assert rec["hunks"], "parsed hunks expected"

    rec = wf.review_hunk(tid, path="app.py", decision="approved")
    assert rec["hunk_reviews"] and rec["hunk_reviews"][0]["decision"] == "approved"

    rec = wf.draft_pr(tid)
    assert rec["pr_draft"]["local_only"] is True
    assert rec["pr_draft"]["remote_created"] is False

    rec = wf.triage_ci(tid, "all tests passed")
    assert rec["ci_status"]["classification"] == "passed"
    assert rec["status"] == "verified"
    assert rec["elapsed_to_verified_sec"] is not None
    assert rec["elapsed_to_verified_sec"] >= 0

    rec = wf.submit_review_feedback(tid, "please add a regression test")
    assert rec["review_feedback"]

    # Every required field on the single record.
    for field in ("revision", "issue_ref", "base_sha", "head_sha",
                  "repro_evidence", "hunk_reviews", "pr_draft", "ci_status",
                  "review_feedback", "human_interventions",
                  "elapsed_to_verified_sec"):
        assert field in rec, field
    assert rec["issue_ref"] == "#123"
    assert rec["revision"] > 1
    assert rec["head_sha"]

    # Fresh instances load/list the same record from disk.
    fresh = iw.IssueWorkflow(project)
    loaded = fresh.load_task(tid)
    assert loaded["task_id"] == tid
    assert loaded["revision"] == rec["revision"]
    assert loaded["review_feedback"] == rec["review_feedback"]
    module_level = iw.load_task(project, tid)
    assert module_level["head_sha"] == rec["head_sha"]
    ids = [t["task_id"] for t in iw.list_tasks(project)]
    assert ids == [tid]
    summary = iw.task_summary(project, tid)
    # The final stage stamp is the review feedback; CI evidence stays green.
    assert summary["status"] in ("verified", "review_feedback")
    assert summary["ci_classification"] == "passed"


def test_record_is_data_only_json(project):
    rec = iw.create_task(project, "#9", brief_text="x")
    raw = json.loads((project / ".pedacito" / "issue_workflows"
                      / f"{rec['task_id']}.json").read_text(encoding="utf-8"))
    assert raw["task_id"] == rec["task_id"]
    assert raw["stage"] == "issue_intake"
    with pytest.raises(iw.IssueWorkflowError):
        iw.save_task(project, {"task_id": rec["task_id"],
                               "fn": lambda: None})  # callables rejected


# ---------------------------------------------------------------------------
# B. offline workflow: zero network, local brief/patch/check
# ---------------------------------------------------------------------------

def test_offline_workflow_verified_with_zero_network(project):
    result = iw.run_offline_workflow(
        project, str(project / "brief.md"), patch=_PATCH_APP,
        check_cmd=_check_cmd(project))
    assert result["ok"] is True
    assert result["offline"] is True
    assert result["status"] == "verified"
    assert result["ci_classification"] == "passed"
    assert result["elapsed_to_verified_sec"] is not None
    assert result["elapsed_to_verified_sec"] >= 0
    assert result["human_interventions"] == [] or isinstance(
        result["human_interventions"], list)
    assert result["pr_draft"]["local_only"] is True
    # The patch really landed and the record survived a fresh instance.
    assert "stale" in (project / "app.py").read_text(encoding="utf-8")
    reloaded = iw.load_task(project, result["task_id"])
    assert reloaded["status"] == "verified"
    assert reloaded["revision"] == result["revision"]


def test_offline_failing_check_marks_needs_repair(project):
    bad = project / "bad_check.py"
    bad.write_text("import sys\nprint('1 failed: AssertionError')\n"
                   "sys.exit(1)\n", encoding="utf-8")
    result = iw.run_offline_workflow(
        project, brief_text="fix the parser", patch=_PATCH_APP,
        check_cmd=f"{sys.executable} {bad}")
    assert result["ci_classification"] == "code_failure"
    assert result["status"] == "needs_repair"
    assert result["repair_attempts"] == 1


def test_offline_interrupt_after_review_resumes_from_fresh_instance(project):
    result = iw.run_offline_workflow(
        project, brief_text="fix the parser", patch=_PATCH_APP,
        check_cmd=_check_cmd(project), interrupt_after_review=True)
    assert result["status"] == "interrupted"
    assert result["interrupted_after"] in ("hunk_review", "implementation")
    held_revision = result["revision"]

    fresh = iw.IssueWorkflow(project)
    resumed = fresh.resume_task(result["task_id"])
    assert resumed["ok"] is True
    assert resumed["task"]["status"] == resumed["task"]["stage"]
    assert resumed["task"]["revision"] == held_revision + 1
    assert resumed["next_action"]
    # Still the same durable record.
    assert iw.load_task(project, result["task_id"])["revision"] == \
        held_revision + 1


# ---------------------------------------------------------------------------
# C. mocked online workflow: injected seams, authority-gated mutations
# ---------------------------------------------------------------------------

def _mocked(project, **kwargs):
    def gh_reader(root, ref):
        return {"number": 77, "title": "Parser bug",
                "body": "It must reject stale approval.",
                "url": "https://example.test/issues/77"}

    def runner(root, task, **_kw):
        return {"ok": True, "diff": _PATCH_APP}

    return iw.run_mocked_online_workflow(
        project, "#77", gh_reader=gh_reader, runner=runner, **kwargs)


def test_mocked_online_draft_pr_is_local_only(project):
    result = _mocked(project, ci_text="all tests passed")
    assert result["ok"] is True
    assert result["offline"] is False
    assert result["issue"]["number"] == 77
    assert result["pr_draft"]["local_only"] is True
    assert result["pr_draft"]["remote_created"] is False
    assert result["pr_draft"]["url"] == ""
    # No remote mutation happened during the mocked intake.
    assert "remote" not in result or not result.get("remote")


def test_remote_mutation_refused_without_authority(project):
    result = _mocked(project)
    tid = result["task_id"]
    before = iw.load_task(project, tid)
    calls = []

    def remote_runner(action, record, **_kw):
        calls.append(action)
        return {"ok": True}

    refused = iw.push_remote(project, tid, authority=False,
                             remote_runner=remote_runner)
    assert refused["ok"] is False
    assert refused["requires_authority"] is True
    assert calls == []                      # no mutation invoked
    after = iw.load_task(project, tid)
    assert after["revision"] == before["revision"]   # record untouched
    assert after["authority"]["push"] is False

    # Same for PR creation and commenting.
    assert iw.create_remote_pr(project, tid, authority=False,
                               remote_runner=remote_runner)["ok"] is False
    assert iw.comment_remote(project, tid, body="hi", authority=False,
                             remote_runner=remote_runner)["ok"] is False
    assert calls == []


def test_remote_mutation_with_authority_records_intervention_once(project):
    result = _mocked(project)
    tid = result["task_id"]
    before = iw.load_task(project, tid)
    calls = []

    def remote_runner(action, record, **_kw):
        calls.append(action)
        return {"ok": True, "detail": "mocked push"}

    out = iw.push_remote(project, tid, authority=True,
                         remote_runner=remote_runner)
    assert out["ok"] is True
    assert calls == ["push"]                # injected mutation exactly once
    after = iw.load_task(project, tid)
    assert after["authority"]["push"] is True
    assert after["human_intervention_count"] == \
        before["human_intervention_count"] + 1
    assert any(i.get("action") == "push" or "push" in str(i.get("detail", ""))
               for i in after["human_interventions"])
    assert after["revision"] == before["revision"] + 1


def test_approve_binds_current_revision_and_head(project):
    result = _mocked(project)
    tid = result["task_id"]
    cur = iw.load_task(project, tid)
    out = iw.approve(project, tid, cur["revision"], cur["head_sha"],
                     authority=True, note="lgtm")
    assert out["ok"] is True and out["stale"] is False
    approvals = out["approvals"]
    assert approvals["approved_revision"] == cur["revision"]
    assert approvals["approved_sha"] == cur["head_sha"]
    assert approvals["authority"] is True
    assert approvals["note"] == "lgtm"
    # The approval is a recorded human intervention.
    after = iw.load_task(project, tid)
    assert after["approvals"]["approved_revision"] == cur["revision"]


def test_stale_approval_refused_and_mutates_nothing(project):
    result = _mocked(project)
    tid = result["task_id"]
    old_rev = result["revision"]
    old_sha = result["head_sha"]
    # Move the task on: CI triage bumps revision and status.
    moved = iw.triage_ci(project, tid, "all tests passed")
    assert moved["revision"] > old_rev

    refused = iw.approve(project, tid, old_rev, old_sha, authority=True)
    assert refused["ok"] is False
    assert refused["stale"] is True
    assert "stale approval" in refused["detail"]
    assert refused["current_revision"] == moved["revision"]
    # Nothing was mutated by the refused approval.
    after = iw.load_task(project, tid)
    assert after["approvals"]["approved_revision"] is None
    assert after["approvals"]["authority"] is False
    assert after["revision"] == moved["revision"]
    # A head_sha change alone is also stale.
    assert iw.approve(project, tid, moved["revision"], "deadbeef",
                      authority=True)["stale"] is True


# ---------------------------------------------------------------------------
# D. CI triage classification
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Workflow is queued: runner not acquired, capacity delay.",
    "Status: waiting for a free runner.",
    "in_progress — waiting in queue.",
    "pending: concurrent jobs limit reached.",
    "",
])
def test_classify_ci_queued_messages_are_capacity_delay(text):
    assert iw.classify_ci_state(text) == "queued_capacity_delay"


def test_classify_ci_failure_and_success():
    assert iw.classify_ci_state(
        "FAILED tests/test_a.py::test_b - AssertionError: boom\n1 failed") \
        == "code_failure"
    assert iw.classify_ci_state("Traceback (most recent call last):\n"
                                "ValueError: stale approval") == "code_failure"
    assert iw.classify_ci_state("All 42 tests passed") == "passed"
    assert iw.classify_ci_state(None, ok=True) == "passed"
    assert iw.classify_ci_state(None, returncode=1) == "code_failure"
    assert iw.classify_ci_state({"state": "queued"}) == "queued_capacity_delay"
    assert iw.classify_ci_state({"conclusion": "failure"}) == "code_failure"
    assert iw.classify_ci_state({"status": "success"}) == "passed"


def test_triage_queued_does_not_increment_repairs_but_failure_does(project):
    wf = iw.IssueWorkflow(project)
    rec = wf.create_task("#5", brief_text="parser fix")
    tid = rec["task_id"]
    rec = wf.triage_ci(tid, "queued, waiting for runner capacity")
    assert rec["ci_classification"] == "queued_capacity_delay"
    assert rec["ci_status"]["repair_triggered"] is False
    assert rec["repair_attempts"] == 0
    assert rec["status"] == "queued_capacity_delay"
    # A second queued round still does not trigger repair.
    rec = wf.triage_ci(tid, "still queued / pending")
    assert rec["repair_attempts"] == 0
    # A real failing test log does.
    rec = wf.triage_ci(tid, "FAILED tests/test_x.py - AssertionError\n"
                            "1 failed")
    assert rec["ci_classification"] == "code_failure"
    assert rec["ci_status"]["repair_triggered"] is True
    assert rec["repair_attempts"] == 1
    assert rec["status"] == "needs_repair"
    # Passing evidence verifies and stops the repair counter.
    rec = wf.triage_ci(tid, "all tests passed")
    assert rec["ci_classification"] == "passed"
    assert rec["repair_attempts"] == 1          # unchanged by a pass
    assert rec["status"] == "verified"
    assert rec["elapsed_to_verified_sec"] is not None


def test_triage_with_injected_ci_payloads(project):
    wf = iw.IssueWorkflow(project)
    rec = wf.create_task("#6", brief_text="parser fix")
    tid = rec["task_id"]

    def gh_runner(_root, _pr):
        return {"ok": False, "output": "FAILED tests - 3 failed"}

    rec = wf.triage_ci(tid, None, gh_runner=gh_runner)
    assert rec["ci_classification"] == "code_failure"
    assert rec["repair_attempts"] == 1

    def runner(_root):
        return {"ok": True, "output": "all tests passed"}

    rec = wf.triage_ci(tid, None, runner=runner)
    assert rec["ci_classification"] == "passed"
    assert rec["status"] == "verified"


# ---------------------------------------------------------------------------
# E. interrupt / cross-client resume (module API, CLI, GUI route, TUI)
# ---------------------------------------------------------------------------

def test_interrupt_and_resume_across_fresh_instances(project):
    rec = iw.create_task(project, "#8", brief_text="parser fix")
    tid = rec["task_id"]
    iw.review_hunk(project, tid, path="app.py", decision="approved")
    interrupted = iw.interrupt_task(project, tid, note="hold for review")
    assert interrupted["status"] == "interrupted"
    assert interrupted["interrupted_after"] == "hunk_review"
    held = interrupted["revision"]

    # A completely fresh workflow instance (simulating another client).
    other_client = iw.IssueWorkflow(project)
    assert other_client.load_task(tid)["status"] == "interrupted"
    resumed = other_client.resume_task(tid)
    assert resumed["task"]["status"] == "hunk_review"
    assert resumed["task"]["revision"] == held + 1
    assert resumed["next_action"]
    # Resume without an id picks the interrupted task.
    again = iw.resume_task(project)
    assert again["task"]["task_id"] == tid


def test_cli_resume_offline_and_stale_approve_in_process(project, monkeypatch,
                                                       capsys):
    monkeypatch.chdir(project)
    parser = cli.build_parser("en")

    # Offline workflow through the real CLI adapter.
    ns = parser.parse_args([
        "issue", "--offline", "--brief", "brief.md", "--patch", "patch.diff",
        "--check", _check_cmd(project), "--json"])
    assert ns.offline is True
    rc = iw.cli_adapter(ns)
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert rc == 0 and payload["ok"] is True
    assert payload["status"] == "verified"
    tid = payload["task_id"]

    # Interrupt, then resume from a fresh process-shaped invocation.
    iw.interrupt_task(project, tid, note="hold")
    ns = parser.parse_args(["issue", "--resume", tid, "--json"])
    rc = iw.cli_adapter(ns)
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert rc == 0 and payload["ok"] is True
    assert payload["task"]["status"] != "interrupted"

    # Stale approval through the CLI fails closed (exit 1, stale payload).
    cur = iw.load_task(project, tid)
    ns = parser.parse_args([
        "issue", "--approve", str(cur["revision"] - 1),
        "--head-sha", cur["head_sha"], "--authorize", "--json"])
    rc = iw.cli_adapter(ns)
    err = capsys.readouterr()
    payload = json.loads(err.out or err.err)
    assert rc == 1 and payload["stale"] is True
    # Remote push without --authorize is refused.
    ns = parser.parse_args(["issue", "--push", "--json"])
    ns.ref = tid
    rc = iw.cli_adapter(ns)
    capsys.readouterr()
    assert rc == 1


def test_cli_classify_ci_is_local_only(project, monkeypatch, capsys):
    monkeypatch.chdir(project)
    parser = cli.build_parser("en")
    ns = parser.parse_args([
        "issue", "--classify-ci",
        "FAILED tests/test_a.py - AssertionError\n1 failed", "--json"])
    rc = iw.cli_adapter(ns)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["classification"] == "code_failure"


def test_gui_route_handlers_issue_workflow(project, monkeypatch):
    import pedacito.gui.core as gui_core
    from pedacito.gui.routes import git as git_routes
    monkeypatch.setattr(gui_core.STATE, "root", project)

    rec = iw.create_task(project, "#42", brief_text="parser fix")
    tid = rec["task_id"]

    code, out = git_routes._issue_workflows({}, None)
    assert code == 200 and out["ok"] is True
    assert [t["id"] for t in out["tasks"]] == [tid]

    code, out = git_routes._issue_workflow_get({"id": [tid]}, None)
    assert code == 200 and out["task"]["revision"] == 1

    code, out = git_routes._issue_workflow_action(
        {}, {"id": tid, "action": "draft_pr"})
    assert code == 200 and out["ok"] is True
    assert out["task"]["status"] == "draft_pr"

    code, out = git_routes._issue_workflow_action(
        {}, {"id": tid, "action": "triage_ci", "ci_text": "all tests passed"})
    assert code == 200 and out["task"]["ci_classification"] == "passed"
    cur = out["task"]

    # Stale approval -> 409 with the stale flag and the fresh task.
    code, out = git_routes._issue_workflow_approve(
        {}, {"id": tid, "revision": 1, "head_sha": "nope"})
    assert code == 409 and out["stale"] is True
    assert out["task"]["revision"] == cur["revision"]

    # Fresh approval binds and is recorded.
    code, out = git_routes._issue_workflow_approve(
        {}, {"id": tid, "revision": cur["revision"],
             "head_sha": cur["head_sha"], "authority": True})
    assert code == 200 and out["ok"] is True
    assert out["approval"]["approved_revision"] == cur["revision"]

    # Unknown action fails honestly.
    code, out = git_routes._issue_workflow_action(
        {}, {"id": tid, "action": "launch_missiles"})
    assert code == 400 and out["ok"] is False


def test_tui_issue_and_critic_commands(project, monkeypatch):
    from pedacito.gui import settings_api
    from pedacito.tui import run_tui

    rec = iw.create_task(project, "#7", brief_text="widget bug")
    tid = rec["task_id"]
    monkeypatch.setattr(settings_api, "USER_CONFIG",
                        settings_api.USER_CONFIG.parent / "user.toml")
    settings_api.USER_CONFIG.write_text("[user]\nmodel = 'x'\n",
                                        encoding="utf-8")

    cfg = Config(check_for_updates=False)
    script = (f"/issue list\n/issue show {tid}\n"
              f"/issue approve {tid} 1 deadbeef\n"
              f"/issue approve {tid} 1 deadbeef --authorize\n"
              "/critic status\n/critic on\n/critic reviewer-x\n"
              "/help\n/quit\n")
    out = io.StringIO()
    code = run_tui(project, cfg, headless=True, screen_reader=True,
                   stdin=io.StringIO(script), stdout=out)
    assert code == 0
    text = out.getvalue()
    assert tid in text
    assert "Issue-to-PR task #" in text
    # Approval without --authorize is refused as a remote mutation.
    assert "Refused: approval is a remote mutation" in text
    # Stale approval (revision 1 vs the current one) is refused.
    assert "Stale approval refused" in text
    # Critic status + persistence.
    assert "Critic Pass (critic_pass): OFF" in text
    assert "Critic Pass: ON" in text
    assert cfg.critic_pass is True and cfg.critic_profile == "reviewer-x"
    saved = settings_api.USER_CONFIG.read_text(encoding="utf-8")
    assert "critic_pass = true" in saved
    assert "reviewer-x" in saved
    # Help wires both commands.
    assert "/critic" in text and "/issue" in text


# ---------------------------------------------------------------------------
# F. the Independent Critic
# ---------------------------------------------------------------------------

class FakeCriticClient:
    """Deterministic reviewer double: one bounded turn, stats deltas."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = 0
        self.stats = {"total_tokens": 0.0, "cost": 0.0}
        self.last_messages = None

    def chat(self, messages, max_tokens=1200, stream=False, **_kw):
        self.calls += 1
        self.stats["total_tokens"] += 500
        self.stats["cost"] += 0.02
        self.last_messages = messages
        return {"content": self.reply}


_PLANTED_GAP_REPLY = json.dumps({
    "verdict": "fail",
    "gaps": [{"requirement": "must reject stale approval",
              "detail": "the diff never rejects stale approval",
              "severity": "high"}],
    "findings": ["stale approval path unguarded"],
})

_CODE_DIFF = ("--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n"
              " def parse(value):\n-    return value\n"
              "+    return value if fresh(value) else die()\n")


def _all_files(root: Path) -> dict:
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            p = Path(dirpath) / name
            st = p.stat()
            out[p] = (st.st_size, st.st_mtime_ns, st.st_mtime)
    return out


def test_config_defaults_are_opt_in():
    cfg = Config()
    assert cfg.critic_pass is False
    assert cfg.critic_profile == ""


def test_run_critic_planted_gap_fails_read_only_with_zero_writes(project):
    sentinel = project / "sentinel.txt"
    sentinel.write_text("keep me exactly", encoding="utf-8")
    before = _all_files(project)

    cfg = Config()
    client = FakeCriticClient(_PLANTED_GAP_REPLY)
    result = critic_mod.run_critic(
        root=project, cfg=cfg, task="parser fix",
        requirements=["must reject stale approval"], diff=_CODE_DIFF,
        client=client, profile="reviewer-x",
        baseline={"accuracy": 1.0, "cost_usd": 0.01})

    assert result["verdict"] == "fail"
    assert any(g.get("requirement") == "must reject stale approval"
               for g in result["gaps"])
    assert result["findings"]
    assert client.calls == 1                    # exactly one bounded pass
    assert result["read_only"] is True
    assert result["file_writes"] == 0
    assert result["allow_write"] is False
    assert result["allow_shell"] is False
    assert result["mutating_tools"] == []
    assert result["cost_usd"] == pytest.approx(0.02)
    assert result["tokens"] == 500
    assert result["accuracy_delta"] == pytest.approx(-1.0)   # 0.0 - 1.0
    assert result["cost_delta"] == pytest.approx(0.01)       # 0.02 - 0.01
    assert result["reviewer_profile"] == "reviewer-x"
    # Fresh-context audit: only system+user messages, no transcript/tools.
    assert [m["role"] for m in client.last_messages] == ["system", "user"]

    # ZERO writes outside the harness state dir (.pedacito receipts/events).
    after = _all_files(project)
    changed = [p for p, snap in before.items() if after.get(p) != snap]
    added = [p for p in after if p not in before]
    assert changed == []
    assert all(".pedacito" in str(p) for p in added), added
    assert sentinel.read_text(encoding="utf-8") == "keep me exactly"


def test_run_critic_heuristic_fallback_on_invalid_model_output(project):
    client = FakeCriticClient("I could not produce JSON, sorry.")
    result = critic_mod.run_critic(
        root=project, cfg=Config(), task="parser fix",
        requirements=["must reject stale approval"], diff=_CODE_DIFF,
        client=client)
    assert result["fallback_used"] is True
    assert "heuristic" in result["reason"]
    assert result["verdict"] == "fail"           # planted gap found anyway
    assert any("reject" in g.get("detail", "") or
               "stale" in g.get("detail", "") for g in result["gaps"])
    assert result["read_only"] is True and result["file_writes"] == 0


def test_run_critic_without_client_is_deterministic_heuristic(project):
    r1 = critic_mod.run_critic(root=project, cfg=Config(), task="parser fix",
                               requirements=["must reject stale approval"],
                               diff=_CODE_DIFF, emit_receipt=False)
    r2 = critic_mod.run_critic(root=project, cfg=Config(), task="parser fix",
                               requirements=["must reject stale approval"],
                               diff=_CODE_DIFF, emit_receipt=False)
    assert r1 == r2
    assert r1["verdict"] == "fail"
    assert r1["reviewer_profile"] == ""


def test_run_critic_records_receipt_and_event(project):
    result = critic_mod.run_critic(
        root=project, cfg=Config(), task="parser fix",
        requirements=["must reject stale approval"], diff=_CODE_DIFF,
        emit_receipt=True)
    receipt = result.get("receipt_path")
    assert receipt, "a receipt path is expected"
    receipt_file = project / receipt
    assert receipt_file.is_file()
    payload = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert payload["verdict"] == result["verdict"]
    assert payload["read_only"] is True
    events_dir = project / ".pedacito" / "events"
    assert events_dir.is_dir() and any(events_dir.iterdir())


def test_run_critic_skips_trivial_tasks(project):
    client = FakeCriticClient(_PLANTED_GAP_REPLY)
    docs_diff = ("--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n"
                 "-old\n+new docs\n")
    result = critic_mod.run_critic(
        root=project, cfg=Config(), task="docs touch-up", diff=docs_diff,
        client=client)
    assert result["skipped"] is True
    assert "docs-only" in result["reason"]
    assert client.calls == 0
    empty = critic_mod.run_critic(root=project, cfg=Config(), task="x",
                                  diff="", client=client, emit_receipt=False)
    assert empty["skipped"] is True
    assert client.calls == 0


def test_is_non_trivial_task_classification():
    docs_diff = ("--- a/docs/guide.md\n+++ b/docs/guide.md\n@@ -1 +1 @@\n"
                 "-a\n+b\n")
    assert critic_mod.is_non_trivial_task("docs", docs_diff) is False
    assert critic_mod.is_non_trivial_task("empty", "") is False
    assert critic_mod.is_non_trivial_task("code", _CODE_DIFF) is True
    comment_diff = ("--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n x = 1\n"
                    "-# old comment\n+# new comment\n")
    assert critic_mod.is_non_trivial_task("comment tweak", comment_diff) \
        is False


def test_parse_critic_output_shapes():
    parsed = critic_mod.parse_critic_output(
        '{"verdict": "fail", "gaps": [{"requirement": "r", "detail": "d", '
        '"severity": "high"}], "findings": ["f"]}')
    assert parsed and parsed["verdict"] == "fail"
    # Prose-wrapped JSON is still extracted.
    parsed = critic_mod.parse_critic_output(
        'Sure!\n```json\n{"verdict": "pass", "gaps": [], "findings": []}\n```')
    assert parsed and parsed["verdict"] == "pass"
    assert critic_mod.parse_critic_output("no json here") is None
    assert critic_mod.parse_critic_output(None) is None


def test_critic_profile_resolution_from_cfg_and_argument(project):
    cfg = Config()
    cfg.critic_profile = "cfg-critic"
    # cfg.critic_profile is recorded as the distinct reviewer profile.
    result = critic_mod.run_critic(root=project, cfg=cfg, task="parser fix",
                                   diff=_CODE_DIFF,
                                   client=FakeCriticClient(_PLANTED_GAP_REPLY),
                                   emit_receipt=False)
    assert result["reviewer_profile"] == "cfg-critic"
    # An explicit profile argument wins over the config value.
    result = critic_mod.run_critic(root=project, cfg=cfg, task="parser fix",
                                   diff=_CODE_DIFF, profile="explicit-critic",
                                   client=FakeCriticClient(_PLANTED_GAP_REPLY),
                                   emit_receipt=False)
    assert result["reviewer_profile"] == "explicit-critic"


def test_maybe_run_critic_gate_and_single_bounded_pass(project):
    from pedacito.loop.phases.finalize import maybe_run_critic

    # Off by default: no run, no client call, no result.
    client = FakeCriticClient(_PLANTED_GAP_REPLY)
    tr_off = SimpleNamespace(results=[], changed=["app.py"], tests_ok=True,
                             tests_infra="", ok=True)
    assert maybe_run_critic(Config(), project, tr_off, task="parser fix",
                            client=client) is None
    assert client.calls == 0
    assert not hasattr(tr_off, "critic_result")

    # On: exactly one bounded pass, result attached, gaps flag completion.
    cfg = Config()
    cfg.critic_pass = True
    client = FakeCriticClient(_PLANTED_GAP_REPLY)
    tr = SimpleNamespace(results=[], changed=["app.py"], tests_ok=True,
                         tests_infra="", ok=True)
    result = maybe_run_critic(cfg, project, tr, task="parser fix",
                              client=client)
    assert result is not None
    assert client.calls == 1
    assert tr.critic_result is result
    assert result["verdict"] == "fail"
    assert tr.ok is False                      # gaps flag completion
    assert tr.critic_gaps


# ---------------------------------------------------------------------------
# G. wiring: CLI parser, GUI status/settings, GUI JS, TUI help, locales
# ---------------------------------------------------------------------------

def test_cli_parser_accepts_critic_and_issue_flags():
    parser = cli.build_parser("en")
    ns = parser.parse_args(["auto", "--critic", "--critic-profile",
                            "reviewer", "fix the parser"])
    assert ns.critic is True and ns.critic_profile == "reviewer"
    ns = parser.parse_args(["ask", "--critic"])
    assert ns.critic is True

    ns = parser.parse_args(["issue", "--offline", "--no-network",
                            "--brief", "b.md", "--patch", "p.diff",
                            "--check", "pytest -q", "--title", "T",
                            "--base", "main"])
    assert ns.offline is True and ns.no_network is True
    assert ns.brief == "b.md" and ns.patch == "p.diff"
    assert ns.verify_cmd == "pytest -q"
    assert ns.title == "T" and ns.base == "main"

    ns = parser.parse_args(["issue", "--resume", "wf_1", "--task-id", "wf_1",
                            "--interrupt", "--classify-ci", "queued"])
    assert ns.resume == "wf_1" and ns.task_id == "wf_1"
    assert ns.interrupt_after_review is True
    assert ns.classify_ci == "queued"

    ns = parser.parse_args(["issue", "--approve", "3", "--head-sha", "abc123",
                            "--authorize", "--authority", "--push",
                            "--comment", "note"])
    assert ns.approve == "3" and ns.head_sha == "abc123"
    assert ns.authorize is True and ns.authority is True
    assert ns.push_branch is True and ns.comment == "note"


def test_cli_critic_flags_reach_the_config():
    from pedacito import config as config_mod
    from pedacito.cli.common import _config
    # A minimal isolated user config so the loader does not demand VRAM.
    config_mod.USER_CONFIG.write_text(
        '[universal]\nvram_gb = 16\n\n[profiles.default]\n'
        'model = "test-model"\n', encoding="utf-8")
    parser = cli.build_parser("en")
    ns = parser.parse_args(["auto", "--critic", "--critic-profile",
                            "reviewer", "x"])
    cfg = _config(ns)
    assert cfg.critic_pass is True
    assert cfg.critic_profile == "reviewer"
    assert cfg.sources.get("critic_pass") == "--critic"
    ns = parser.parse_args(["auto", "x"])
    cfg = _config(ns)
    assert cfg.critic_pass is False


def test_gui_status_and_settings_expose_critic_keys(project, monkeypatch):
    import pedacito.gui.core as gui_core
    from pedacito.gui import settings_api

    cfg = Config(check_for_updates=False, critic_pass=True,
                 critic_profile="rev-x")
    monkeypatch.setattr(gui_core.STATE, "cfg", cfg)
    status = gui_core.STATE.status()
    assert status["critic_pass"] is True
    assert status["critic_profile"] == "rev-x"

    # The settings API behind /api/settings/set accepts both keys.
    settings_api.USER_CONFIG.write_text("[user]\nmodel = 'x'\n",
                                        encoding="utf-8")
    out = settings_api.apply_changes(
        "user", None, {"critic_pass": True, "critic_profile": "rev-y"},
        [], expected_revision=None)
    assert out
    saved = settings_api.USER_CONFIG.read_text(encoding="utf-8")
    assert "critic_pass = true" in saved
    assert "rev-y" in saved


def test_gui_js_power_options_and_issue_panel_wiring():
    chat = (STATIC / "views" / "chat.js").read_text(encoding="utf-8")
    workspace = (STATIC / "views" / "workspace.js").read_text(encoding="utf-8")
    review = (STATIC / "views" / "review.js").read_text(encoding="utf-8")

    # Critic controls live inside the Power Options grid (PowerGrid renders
    # into the #powerBox popover), never as default composer clutter.
    grid = chat[chat.index("function PowerGrid"):chat.index("function Composer")]
    assert 'id="powerCritic"' in grid
    assert "setCriticPass" in grid and "setCriticProfile" in grid
    assert "gui.power.critic_toggle" in chat
    assert "gui.power.critic_profile" in chat
    assert 'id="powerBox"' in chat
    assert "gui.issue." not in chat and "gui.issue." not in workspace

    # Toasts wire the settings/set route with the critic keys.
    assert "/api/settings/set" in workspace
    assert "critic_pass" in workspace and "critic_profile" in workspace
    assert "gui.power.critic_on_toast" in workspace
    assert "gui.power.critic_off_toast" in workspace
    assert "gui.power.critic_profile_toast" in workspace
    assert "gui.power.critic_profile_cleared_toast" in workspace

    # The Issue-to-PR panel lives in the Git dialog and talks to the
    # /api/issue routes with revision/head_sha/authority + 409 stale handling.
    assert "function issueToPrPanel" in review
    for endpoint in ("/api/issue/workflows", "/api/issue/workflow/start",
                     "/api/issue/workflow/action", "/api/issue/workflow/approve"):
        assert endpoint in review, endpoint
    assert "revision:" in review and "head_sha:" in review
    assert "authority: true" in review
    assert "j._status === 409" in review and "j.stale" in review
    assert "gui.issue.stale_msg" in review
    assert "issueToPrPanel()" in review
    # Rendered inside the Git modal, collapsed by default.
    assert "Git \\u2014 commit & pull request" in review or \
        "Git — commit & pull request" in review
    assert "box.open = !!issuePanelState.open" in review


def test_gui_js_passes_node_syntax_check():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    for rel in ("views/chat.js", "views/workspace.js", "views/review.js",
                "app.js"):
        target = STATIC / rel
        proc = subprocess.run([node, "--check", str(target)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        assert proc.returncode == 0, (rel, proc.stderr)


def test_config_docs_mention_critic_keys():
    for rel in ("docs/CONFIG.md", "docs/es/CONFIG.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "`critic_pass`" in text, rel
        assert "`critic_profile`" in text, rel


# ---------------------------------------------------------------------------
# H. 7-locale parity for the new GUI keys
# ---------------------------------------------------------------------------

_NEW_KEYS = [
    "gui.power.critic", "gui.power.critic_title", "gui.power.critic_toggle",
    "gui.power.critic_profile", "gui.power.critic_profile_ph",
    "gui.power.critic_on_toast", "gui.power.critic_off_toast",
    "gui.power.critic_profile_toast",
    "gui.power.critic_profile_cleared_toast",
    "gui.issue.panel_title", "gui.issue.unavailable", "gui.issue.pick",
    "gui.issue.pick_ph", "gui.issue.load_btn", "gui.issue.refresh_title",
    "gui.issue.empty", "gui.issue.issue_ref_ph", "gui.issue.brief_ph",
    "gui.issue.offline", "gui.issue.start_btn", "gui.issue.need_ref",
    "gui.issue.none_loaded", "gui.issue.stage", "gui.issue.revision",
    "gui.issue.head_sha", "gui.issue.elapsed", "gui.issue.interventions",
    "gui.issue.ci_badge", "gui.issue.ci_unknown", "gui.issue.actions_title",
    "gui.issue.note_ph", "gui.issue.reproduce", "gui.issue.implement",
    "gui.issue.review_hunk", "gui.issue.triage_ci",
    "gui.issue.review_feedback", "gui.issue.draft_pr",
    "gui.issue.interrupt", "gui.issue.resume", "gui.issue.authorize",
    "gui.issue.approve", "gui.issue.approve_hint",
    "gui.issue.authority_required", "gui.issue.approved",
    "gui.issue.stale_msg", "gui.issue.action_failed",
    "gui.issue.load_failed", "gui.issue.list_failed", "gui.issue.loading",
]

_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def _catalog(code):
    return json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))


def test_every_locale_has_the_new_gui_keys():
    catalogs = {code: _catalog(code) for code in UI_CODES}
    for code, catalog in catalogs.items():
        for key in _NEW_KEYS:
            assert key in catalog, (code, key)
            assert catalog[key].strip(), (code, key)
    # The retired placeholder key is gone everywhere (identical key sets).
    for code, catalog in catalogs.items():
        assert "gui.power.critic_soon" not in catalog, code
    en = catalogs["en"]
    for code in UI_CODES:
        assert set(catalogs[code]) == set(en), code
        for key in en:
            assert set(_PLACEHOLDER.findall(en[key])) == \
                set(_PLACEHOLDER.findall(catalogs[code][key])), (code, key)


def test_locale_keys_cover_every_gui_reference():
    """Every gui.issue.* / gui.power.critic* key the JS actually renders
    exists in all seven catalogs (no English-fallback-only keys)."""
    used = set()
    pattern = re.compile(r"(gui\.issue\.[a-z_]+|gui\.power\.critic[a-z_]*)")
    for rel in ("views/chat.js", "views/workspace.js", "views/review.js",
                "app.js"):
        text = (STATIC / rel).read_text(encoding="utf-8")
        used.update(pattern.findall(text))
    assert used, "no GUI keys found — the regex or the JS moved"
    assert "gui.power.critic_soon" not in used
    catalogs = {code: _catalog(code) for code in UI_CODES}
    for key in sorted(used):
        for code, catalog in catalogs.items():
            assert key in catalog, (code, key)


@pytest.mark.parametrize("code", COMMUNITY_CODES)
def test_community_catalogs_stay_translated(code):
    en = _catalog("en")
    other = _catalog(code)
    same = [key for key in en if en[key] == other[key]]
    assert len(same) / len(en) < 0.10, same[:25]


# ---------------------------------------------------------------------------
# I. mini dogfooding: the whole WP-9901B story in one deterministic run
# ---------------------------------------------------------------------------

def test_dogfood_sequence_offline_online_stale_resume_and_critic(project):
    # 1. Offline issue-to-PR, zero network, verified end to end.
    offline = iw.run_offline_workflow(
        project, str(project / "brief.md"), patch=_PATCH_APP,
        check_cmd=_check_cmd(project), interrupt_after_review=True)
    assert offline["ok"] and offline["status"] == "interrupted"
    held = offline["revision"]

    # 2. Cross-client resume from a fresh instance.
    resumed = iw.IssueWorkflow(project).resume_task(offline["task_id"])
    assert resumed["ok"] and resumed["task"]["revision"] == held + 1

    # 3. Stale approval is refused (offline record already moved on).
    stale = iw.approve(project, offline["task_id"], held - 1,
                       offline["head_sha"], authority=True)
    assert stale["ok"] is False and stale["stale"] is True

    # 4. Mocked online flow: authority-gated push recorded as an
    #    intervention, injected mutation called exactly once.
    calls = []
    online = _mocked(project, ci_text="all tests passed")
    pushed = iw.push_remote(
        project, online["task_id"], authority=True,
        remote_runner=lambda action, record, **_kw: (
            calls.append(action) or {"ok": True}))
    assert pushed["ok"] and calls == ["push"]

    # 5. The critic catches the planted requirement gap with ZERO file
    #    edits: the planted "must reject stale approval" gap is reported,
    #    nothing on disk outside .pedacito changes.
    before = _all_files(project)
    client = FakeCriticClient(_PLANTED_GAP_REPLY)
    verdict = critic_mod.run_critic(
        root=project, cfg=Config(), task="The parser must reject stale "
                             "approval.",
        requirements=["must reject stale approval"],
        diff=_CODE_DIFF, client=client)
    assert verdict["verdict"] == "fail"
    assert client.calls == 1
    assert verdict["file_writes"] == 0
    after = _all_files(project)
    assert [p for p, snap in before.items() if after.get(p) != snap] == []
    assert all(".pedacito" in str(p) for p in after if p not in before)
