"""WP-7100: regression tests for the 14 confirmed dogfood product bugs.

Each test names the finding it pins (DF-0xx) so a future regression is
traceable to the dogfood report that found it.
"""
from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pedacito
from pedacito import (  # noqa: E402
    config,
    goal_loop,
    index_store,
    inference_opt,
    leaderboard,
    mcp_server,
    packages,
    pkg_manifest,
    plan,
    session_store,
    worktree,
)
from pedacito.chunker import Chunk  # noqa: E402
from pedacito.cli import cmd_run, cmd_state, cmd_tools  # noqa: E402
from pedacito.loop import answer, orchestrator  # noqa: E402
from pedacito.loop.types import TaskResult  # noqa: E402


# --------------------------------------------------------------------------- #
# DF-017 - pkg registry config uses the current `config.load` API
# --------------------------------------------------------------------------- #

def test_df017_registry_config_calls_config_load(tmp_path, monkeypatch):
    seen: dict = {}

    def fake_load(**kwargs):
        seen.update(kwargs)
        return "registry-config"

    monkeypatch.setattr(config, "load", fake_load)
    args = SimpleNamespace(root=str(tmp_path))
    assert cmd_tools._registry_config(args) == "registry-config"
    assert seen["root"] == tmp_path.resolve()
    assert seen["require_hardware"] is False


# --------------------------------------------------------------------------- #
# DF-011 - pkg audit resolves the installed store before the bundled pack
# --------------------------------------------------------------------------- #

def _write_package(path: Path, name: str, version: str = "1.0.0",
                   kind: str = "command") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / pkg_manifest.MANIFEST_FILENAME).write_text(
        f'''schema_version = 1
name = "{name}"
version = "{version}"
kind = "{kind}"
capabilities = ["prompts"]

[assets]
commands = ["commands"]
''', encoding="utf-8")
    (path / "commands").mkdir(exist_ok=True)
    (path / "commands" / "hello.md").write_text("hello\n", encoding="utf-8")
    return path


def test_df011_audit_by_name_prefers_installed_package(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "USER_STATE_DIR", tmp_path / "state")
    project = tmp_path / "project"
    project.mkdir()
    store = packages._packages_root("project", project)
    installed = _write_package(store / "pedacito-python", "pedacito-python",
                               version="9.9.9")
    digest = packages._tree_sha256(installed)
    packages._write_lock(store, {
        "schema_version": 1,
        "packages": {
            "pedacito-python": {
                "version": "9.9.9",
                "kind": "command",
                "path": "pedacito-python",
                "sha256": digest,
            },
        },
    })
    pkg_manifest.trust_manifest(installed)

    # The bundled starter pack also exists under this name. The installed copy
    # (9.9.9, trusted, matching lockfile) must win for both `--root` spellings.
    for root in (project, store):
        report = packages.audit_package("pedacito-python", root=root)
        assert report.version == "9.9.9", (root, report)
        assert report.trusted is True, (root, report)
        assert report.warnings == (), (root, report)


# --------------------------------------------------------------------------- #
# DF-013 - /fork NAME without a turn id keeps the current head's context
# --------------------------------------------------------------------------- #

def test_df013_fork_without_turn_uses_active_branch_head(tmp_path):
    store = session_store.SessionStore(tmp_path)
    try:
        session = store.create_session(title="fork source")
        sid = session.session_id
        first = store.append_turn(sid, "user", "step one")
        second = store.append_turn(sid, "assistant", "step two",
                                   parent_turn_id=first.turn_id)
        branch = store.fork_branch(sid, "alt-branch")
        assert branch.head_turn_id == second.turn_id
        assert branch.fork_turn_id == second.turn_id
        assert branch.parent_branch == second.branch_name
        assert len(store.lineage(sid, branch_name="alt-branch")) == 2
    finally:
        store.close()


def test_df013_empty_session_fork_stays_empty(tmp_path):
    store = session_store.SessionStore(tmp_path)
    try:
        sid = store.create_session(title="empty").session_id
        branch = store.fork_branch(sid, "alt")
        assert branch.head_turn_id is None
        assert branch.fork_turn_id is None
        assert store.lineage(sid, branch_name="alt") == []
    finally:
        store.close()


def test_df013_tree_json_exposes_structured_branches_and_turns(
        tmp_path, capsys):
    store = session_store.SessionStore(tmp_path)
    try:
        sid = store.create_session(title="tree").session_id
        first = store.append_turn(sid, "user", "hello")
        store.fork_branch(sid, "topic")
        second = store.append_turn(sid, "assistant", "world",
                                   parent_turn_id=first.turn_id)
    finally:
        store.close()

    args = SimpleNamespace(root=str(tmp_path), session_id="", json=True,
                           ascii=True)
    assert cmd_state._cmd_tree(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == sid
    assert payload["count"] == 1
    assert [b["branch_name"] for b in payload["branches"]] == ["main", "topic"]
    assert {t["turn_id"] for t in payload["turns"]} == {
        first.turn_id, second.turn_id}
    assert {"head_turn_id", "fork_turn_id", "parent_branch"} <= set(
        payload["branches"][0])


# --------------------------------------------------------------------------- #
# DF-014a - numbered Markdown checklists are executable plans
# --------------------------------------------------------------------------- #

def _plan_issues(tmp_path: Path, text: str):
    from pedacito.index import Index
    plan_path = tmp_path / "PLAN.md"
    plan_path.write_text(text, encoding="utf-8")
    issues, _impact = plan.check_plan(tmp_path, plan_path, Index(tmp_path, []))
    return issues, plan.check_plan_exit_code(issues)


def test_df014a_numbered_plan_cycle_is_detected(tmp_path):
    issues, code = _plan_issues(tmp_path, (
        "# Plan\n"
        "1. [ ] add parser (depends on 2)\n"
        "2. [ ] add tests (depends on 1)\n"
    ))
    codes = {issue.code for issue in issues}
    assert "invalid_plan" not in codes
    assert "task_dependency_cycle" in codes
    assert code == 1


def test_df014a_numbered_plan_path_escape_is_flag(tmp_path):
    issues, code = _plan_issues(tmp_path, (
        "# Plan\n"
        "1. [ ] update `../outside.py`\n"
    ))
    codes = {issue.code for issue in issues}
    assert "invalid_plan" not in codes
    assert "path_escape" in codes
    assert code in (1, 2)


def test_df014a_bullet_and_numbered_plans_parse_identically(tmp_path):
    bullet = "# Plan\n- [ ] one\n- [ ] two\n"
    numbered = "# Plan\n1. [ ] one\n2. [ ] two\n"
    assert plan._task_rows(bullet) == plan._task_rows(numbered)
    from pedacito.loop import planner
    assert planner._is_unchecked("1. [ ] one")
    assert not planner._is_unchecked("1. [x] one")


# --------------------------------------------------------------------------- #
# DF-014b - an already-satisfied goal stops as goal_met, not stalled
# --------------------------------------------------------------------------- #

def test_df014b_already_green_goal_needs_no_edits():
    class GreenTask:
        ok = None
        applied = False
        changed: list = []
        stats: dict = {}

    tr = GreenTask()
    assert goal_loop._goal_met(True, False, True, tr) is True
    # ARCH-10: a missing verifier verdict (None) only stands when task_ok is True.
    assert goal_loop._goal_met(True, True, None, tr) is True
    assert goal_loop._goal_met(True, False, None, tr) is False
    assert goal_loop._goal_met(True, False, False, tr) is False
    assert goal_loop._goal_met(False, True, True, tr) is False

    iteration = goal_loop.GoalIteration(
        iteration=1, task_ok=False, deterministic_green=False,
        verifier_met=None, verifier_reason="", changed_files=(),
        cost_usd=0.0, elapsed_s=0.0, gate_report="tests failed: boom")
    assert iteration.gate_report == "tests failed: boom"
    assert "gate_report" in {f.name for f in
                             dataclasses.fields(goal_loop.GoalIteration)}


# --------------------------------------------------------------------------- #
# DF-035 - configured vram_gb sizes a remote/unknown server
# --------------------------------------------------------------------------- #

def test_df035_configured_vram_used_when_probe_is_unknown():
    cfg = config.Config(model="qwen3-32b", model_quant="q4",
                        context_tokens=8192, vram_gb=24)
    assert inference_opt._vram_available({}, cfg) == (24.0, 24.0)
    # Backwards-compatible one-argument call still reports "unknown".
    assert inference_opt._vram_available({}) == (0.0, 0.0)

    advice = inference_opt.advise_server_flags(cfg, snapshot={})
    assert advice.flags
    assert advice.available_vram_gb == 24.0
    fit = inference_opt.check_speculative_fit(
        cfg, draft_model="qwen3-0.6b", snapshot={})
    assert fit.available_vram_gb == 24.0
    assert fit.fits is True


def test_df035_configured_vram_wins_for_remote_server():
    cfg = config.Config(model="qwen3-32b", model_quant="q4",
                        context_tokens=8192, vram_gb=24,
                        base_url="http://10.0.0.5:8080/v1")
    local_probe = {"vram_total_gb": 6.0,
                   "vram": {"total_gb": 6.0, "used_gb": 0.0}}
    assert inference_opt._vram_available(local_probe, cfg) == (24.0, 24.0)


# --------------------------------------------------------------------------- #
# DF-001 - schema rejection reasons reach the task result and the CLI
# --------------------------------------------------------------------------- #

def test_df001_schema_rejection_reason_is_kept():
    class FakeAgent:
        def __init__(self):
            self.events = []

        def _emit(self, kind, **fields):
            self.events.append((kind, fields))

    agent = FakeAgent()
    answer._record_schema_rejection(
        agent, "calc.py: replace_symbol 'add' targets a file this run never read")
    assert agent.events[0][0] == "schema_rejection"
    assert agent.schema_rejections
    assert "never read" in agent.schema_rejections[-1]

    tr = TaskResult([], "", False, [], None)
    tr.schema_rejections.append(
        "calc.py: replace_symbol 'add' targets a file this run never read")
    note = cmd_run._schema_rejection_note(
        SimpleNamespace(redact_secrets=True), tr)
    assert "[last edit rejection:" in note
    assert "never read" in note


# --------------------------------------------------------------------------- #
# DF-021 - bare `winerror 2` is a missing-binary environment blocker
# --------------------------------------------------------------------------- #

def test_df021_bare_winerror_2_is_environment_blocker():
    tr = SimpleNamespace(
        reply="[WinError 2] The system cannot find the file specified",
        steps=[], blockers=[])
    reason = orchestrator._environment_blocker_reason("run the tests", tr)
    assert "executable is missing" in reason
    ok_tr = SimpleNamespace(reply="sh: 1: tool: command not found", steps=[])
    assert orchestrator._environment_blocker_reason("run", ok_tr)


# --------------------------------------------------------------------------- #
# DF-024 - worktree secret refusal names the CLI flag
# --------------------------------------------------------------------------- #

def _git_repo(root: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=root,
                   check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root,
                   check=True)
    (root / "app.py").write_text("base = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


@pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")
def test_df024_secret_refusal_names_allow_secrets_flag(tmp_path):
    root = _git_repo(tmp_path)
    dest = worktree.create(root, "secret")
    secret = "sk-" + "c" * 30
    (dest / "leak.py").write_text(f"KEY = '{secret}'\n", encoding="utf-8")
    subprocess.run(["git", "add", "leak.py"], cwd=dest, check=True)
    subprocess.run(["git", "commit", "-qm", "leak"], cwd=dest, check=True)

    result = worktree.merge_worktree(root, "secret", strategy="merge")
    assert result.ok is False
    assert "--allow-secrets" in result.detail
    assert "allow_secrets=True" not in result.detail


# --------------------------------------------------------------------------- #
# DF-016 - MCP initialize advertises the installed version
# --------------------------------------------------------------------------- #

def test_df016_mcp_server_info_version_matches_package(tmp_path):
    server = mcp_server._McpServer(tmp_path)
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {}})
    assert reply["serverInfo"]["version"] == pedacito.__version__


# --------------------------------------------------------------------------- #
# DF-026 - pruned content is zeroed in the raw index database
# --------------------------------------------------------------------------- #

def test_df026_pruned_content_is_zeroed(tmp_path):
    store = index_store.IndexStore(tmp_path)
    try:
        assert store._conn.execute(
            "PRAGMA secure_delete").fetchone()[0] == 1
        store.upsert_file(
            "obsolete.py",
            [Chunk(file="obsolete.py", qualname="legacy_obsolete_fn",
                   kind="function", start=1, end=2,
                   signature="def legacy_obsolete_fn()",
                   summary="legacy_obsolete_fn", sha="deadbeef")],
            file_hash="h", mtime_ns=1, size=1, imports=[])
        store.remove_file("obsolete.py")
        store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        store.close()
    raw = (tmp_path / ".pedacito" / "index.db").read_bytes()
    assert b"legacy_obsolete_fn" not in raw


# --------------------------------------------------------------------------- #
# DF-034a/b - vram capacity never inflates measured peak; elapsed_s sums
# --------------------------------------------------------------------------- #

def test_df034a_vram_gb_does_not_overwrite_measured_peak():
    measured = {"rubric": {"ok": True, "passed": 10, "total": 10},
                "stats": {"peak_vram_gb": 20.0}, "duration": 1.0}
    entry = leaderboard.build_submission([measured], model_id="m",
                                         vram_gb=24.0)
    assert entry.vram_gb == 24.0
    assert entry.peak_vram_gb == 20.0

    unmeasured = {"rubric": {"ok": True, "passed": 10, "total": 10},
                  "duration": 1.0}
    entry = leaderboard.build_submission([unmeasured], model_id="m",
                                         vram_gb=24.0)
    assert entry.peak_vram_gb == 0.0


def test_df034b_per_task_elapsed_s_sums_into_wall_clock():
    assert leaderboard._result_wall_clock({"elapsed_s": 8.5}) == 8.5
    assert leaderboard._result_wall_clock(
        {"stats": {"elapsed_s": 3.25}}) == 3.25
    rows = [
        {"elapsed_s": 8.5, "rubric": {"ok": True, "passed": 1, "total": 1}},
        {"elapsed_s": 12.0, "rubric": {"ok": True, "passed": 1, "total": 1}},
    ]
    entry = leaderboard.build_submission(rows, model_id="m")
    assert entry.wall_clock_s == 20.5
