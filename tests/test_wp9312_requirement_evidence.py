"""WP-9312 (12B): Requirement -> Revision -> Check -> Evidence mapping,
invalidation/rollback regression, RecoveryStore selective rollback verification,
and WP-9307 carry-over CLI fixes (R8-NEW-07, R8-NEW-13, R8-NEW-14).
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, goal_loop, loop, recovery_store, scaffold, verify  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.loop.phases import verify as phase_verify  # noqa: E402
from pedacito.loop.types import WorkspaceRevision  # noqa: E402


# --------------------------------------------------------------------------- #
# 1. Requirement -> Revision -> Check -> Evidence Mapping & State Separation
# --------------------------------------------------------------------------- #

def test_requirement_status_separation_implemented_tested_verified_blocked():
    task = "Fix retry backoff in client.py and update docs in README.md"
    tracker = verify.RequirementTracker(task)
    rev1 = WorkspaceRevision(index_generation=2, git_head="abc123def456", mutation_seq=1)

    # Initial state: pending
    initial_proj = tracker.requirement_ledger()
    assert len(initial_proj) == 2
    assert all(row["verification_status"] == "pending" for row in initial_proj)
    assert all(not row["implemented"] and not row["tested"] and not row["verified"] for row in initial_proj)

    # Edit lands -> implemented (not yet tested or verified)
    tracker.observe_edit(file="client.py", workspace_revision=rev1)
    r1 = tracker.items[0]
    assert r1.state == verify.REQ_EDITED
    assert r1.implemented is True
    assert r1.tested is False
    assert r1.verified is False
    assert r1.blocked is False
    assert r1.verification_status == "implemented"

    # Check executes without final verification seal -> tested (not yet verified)
    tracker.observe_tested(
        ["client.py"],
        workspace_revision=rev1,
        check_cmd="python -m pytest tests/test_client.py -q",
        runner_output="3 passed in 0.12s",
    )
    assert r1.state == verify.REQ_EDITED
    assert r1.implemented is True
    assert r1.tested is True
    assert r1.verified is False
    assert r1.verification_status == "tested"

    # Independent verification seal -> verified with revision, check_cmd, evidence_sha
    tracker.observe_verified(
        ["client.py"],
        workspace_revision=rev1,
        check_cmd="python -m pytest tests/test_client.py -q",
        runner_output="3 passed in 0.12s",
    )
    assert r1.state == verify.REQ_VERIFIED
    assert r1.implemented is True
    assert r1.tested is True
    assert r1.verified is True
    assert r1.verification_status == "verified"

    proj = verify.requirement_ledger(task, tracker=tracker, include_status=True)
    r1_row, r2_row = proj[0], proj[1]
    assert r1_row["requirement_id"] == "R1"
    assert r1_row["workspace_revision"] == rev1.to_dict()
    assert r1_row["check_cmd"] == "python -m pytest tests/test_client.py -q"
    assert r1_row["evidence_sha"] == hashlib.sha256(b"3 passed in 0.12s").hexdigest()
    assert r1_row["verification_status"] == "verified"
    assert r2_row["verification_status"] == "pending"

    # A failing check on R2 after edit puts it into blocked (not verified)
    tracker.observe_edit(file="README.md", workspace_revision=rev1)
    tracker.observe_verified(
        ["README.md"],
        workspace_revision=rev1,
        check_cmd="python -m pytest tests/test_docs.py -q",
        tests_ok=False,
        returncode=1,
        runner_output="1 failed",
    )
    r2 = tracker.items[1]
    assert r2.state == verify.REQ_EDITED
    assert r2.blocked is True
    assert r2.verified is False
    assert r2.verification_status == "blocked"
    assert r2.blocked_reason == "check_failed"

    # Legacy requirement_ledger(task) keeps tuple format intact
    legacy = verify.requirement_ledger(task)
    assert isinstance(legacy[0], tuple) and len(legacy[0]) == 2


# --------------------------------------------------------------------------- #
# 2. Invalidation on Subsequent Edit, Rename, Deletion & Rollback
# --------------------------------------------------------------------------- #

def test_invalidate_files_regresses_verified_and_edited_to_read_or_located():
    task = "Fix parser in parser.py and update output in fmt.py"
    tracker = verify.RequirementTracker(task)
    r1, r2 = tracker.items

    tracker.observe_read("parser.py", 1, 20, "def parse():\n    pass\n# parser")
    tracker.observe_read("fmt.py", 1, 10, "def fmt():\n    pass\n# output")
    assert r1.state == verify.REQ_READ
    assert r2.state == verify.REQ_READ

    rev = WorkspaceRevision(1, "deadbeef", 1)
    tracker.observe_edit(file="parser.py", workspace_revision=rev)
    tracker.observe_verified(["parser.py"], workspace_revision=rev, check_cmd="pytest -q")
    tracker.observe_edit(file="fmt.py", workspace_revision=rev)
    assert r1.state == verify.REQ_VERIFIED
    assert r2.state == verify.REQ_EDITED

    # Subsequent edit / rename on parser.py must regress r1 (not r2)
    regressed = tracker.invalidate_files(["parser.py"], reason="rename")
    assert regressed == [r1]
    assert r1.state in (verify.REQ_READ, verify.REQ_LOCATED)
    assert r1.state == verify.REQ_LOCATED
    assert r1.verified is False
    assert r1.implemented is False
    assert r1.tested is False
    assert r1.evidence_sha == ""
    assert r1.check_cmd == ""
    assert r1.workspace_revision is None
    assert r2.state == verify.REQ_EDITED

    # Subsequent edit via observe_edit on a VERIFIED requirement also drops VERIFIED
    tracker.observe_edit(file="parser.py", workspace_revision=rev)
    tracker.observe_verified(["parser.py"], workspace_revision=rev, check_cmd="pytest -q")
    assert r1.state == verify.REQ_VERIFIED
    rev2 = WorkspaceRevision(1, "deadbeef", 2)
    tracker.observe_edit(file="parser.py", workspace_revision=rev2)
    assert r1.state == verify.REQ_EDITED
    assert r1.verified is False
    assert r1.evidence_sha == ""


def test_on_rollback_selective_and_full_regress_affected_requirements():
    task = "Fix auth in auth.py and add helper in helper.py"
    tracker = verify.RequirementTracker(task)
    r1, r2 = tracker.items
    rev = WorkspaceRevision(1, "cafebabe", 1)

    tracker.observe_read("auth.py", 1, 10, "auth login")
    tracker.observe_read("helper.py", 1, 10, "helper fn")
    tracker.observe_edit(file="auth.py", workspace_revision=rev)
    tracker.observe_verified(["auth.py"], workspace_revision=rev, check_cmd="pytest -q")
    tracker.observe_edit(file="helper.py", workspace_revision=rev)
    tracker.observe_verified(["helper.py"], workspace_revision=rev, check_cmd="pytest -q")
    assert r1.state == verify.REQ_VERIFIED
    assert r2.state == verify.REQ_VERIFIED

    # Selective rollback of deleted helper.py affects only r2; r1 stays verified
    changed = tracker.on_rollback(restored=[], deleted=["helper.py"])
    assert changed == [r2]
    assert r2.state in (verify.REQ_READ, verify.REQ_LOCATED)
    assert r2.verified is False
    assert r2.evidence_sha == ""
    assert r1.state == verify.REQ_VERIFIED
    assert r1.verified is True

    # Selective rollback of restored auth.py regresses r1
    changed2 = tracker.on_rollback(restored=["auth.py"], deleted=[])
    assert changed2 == [r1]
    assert r1.state in (verify.REQ_READ, verify.REQ_LOCATED)
    assert r1.verified is False

    # Full rollback (on_rollback() with no args) regresses everything
    tracker.observe_edit(file="auth.py", workspace_revision=rev)
    tracker.observe_verified(["auth.py"], workspace_revision=rev, check_cmd="pytest -q")
    full = tracker.on_rollback()
    assert r1 in full
    assert r1.state == verify.REQ_LOCATED
    assert r1.verified is False


# --------------------------------------------------------------------------- #
# 3. Reject False Green Subsets, Skipped Checks, Baseline, Modified Tests, Cancel
# --------------------------------------------------------------------------- #

def test_reject_false_green_subset_skipped_baseline_modified_tests_cancellation(tmp_path):
    task = "Update a.py and b.py together for feature_alpha"
    tracker = verify.RequirementTracker(task)
    # Single requirement touching both a.py and b.py
    assert len(tracker.items) == 1
    req = tracker.items[0]
    rev = WorkspaceRevision(1, "11223344", 1)
    tracker.observe_edit([
        {"file": "a.py", "search": "", "replace": "feature_alpha = 1", "ok": True},
        {"file": "b.py", "search": "", "replace": "feature_alpha_b = 2", "ok": True},
    ], workspace_revision=rev)
    assert req.state == verify.REQ_EDITED

    # 3a. False green subset: partial file list covering only a.py (not b.py)
    tracker.observe_verified(["a.py"], workspace_revision=rev, check_cmd="pytest tests/test_a.py")
    assert req.state == verify.REQ_EDITED
    assert req.verified is False
    assert req.blocked_reason == "false_green_subset"
    assert req.verification_status == "blocked"

    # 3b. Explicit subset flag even when files match
    tracker.observe_verified(
        ["a.py", "b.py"],
        workspace_revision=rev,
        check_cmd="pytest -k smoke",
        subset=True,
    )
    assert req.state == verify.REQ_EDITED
    assert req.blocked_reason == "false_green_subset"

    # 3c. Skipped checks (exit code 5 / collected 0 items / skipped flag)
    tracker.observe_verified(
        ["a.py", "b.py"],
        workspace_revision=rev,
        check_cmd="pytest -q",
        returncode=5,
        runner_output="collected 0 items",
    )
    assert req.state == verify.REQ_EDITED
    assert req.blocked_reason == "skipped_check"
    assert req.tested is False

    # 3d. Baseline failure (tests_preexisting_only / VerificationVerdict)
    baseline_verdict = phase_verify.VerificationVerdict(
        status="baseline_failure",
        verified=False,
        reason="all failures match pre-existing baseline",
        baseline_only=True,
    )
    tracker.observe_verified(
        ["a.py", "b.py"],
        workspace_revision=rev,
        check_cmd="pytest -q",
        verdict=baseline_verdict,
    )
    assert req.state == verify.REQ_EDITED
    assert req.blocked_reason == "baseline_failure"

    # 3e. Modified tests (hash mismatch on protected test file)
    test_file = tmp_path / "tests" / "test_feature.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_alpha():\n    assert False\n", encoding="utf-8")
    expected_hashes = {"tests/test_feature.py": hashlib.sha256(b"def test_alpha():\n    assert True\n").hexdigest()}
    tracker.observe_verified(
        ["a.py", "b.py"],
        workspace_revision=rev,
        check_cmd="pytest -q",
        expected_test_hashes=expected_hashes,
        root=tmp_path,
    )
    assert req.state == verify.REQ_EDITED
    assert req.blocked_reason == "modified_tests"

    # 3f. Cancellation
    tracker.observe_verified(
        ["a.py", "b.py"],
        workspace_revision=rev,
        check_cmd="pytest -q",
        cancelled=True,
    )
    assert req.state == verify.REQ_EDITED
    assert req.blocked_reason == "cancelled"

    # Finally, clean full check with matching test hash succeeds
    clean_hashes = {"tests/test_feature.py": hashlib.sha256(test_file.read_bytes()).hexdigest()}
    promoted = tracker.observe_verified(
        ["a.py", "b.py"],
        workspace_revision=rev,
        check_cmd="pytest -q",
        runner_output="5 passed in 0.2s",
        expected_test_hashes=clean_hashes,
        root=tmp_path,
    )
    assert promoted == [req]
    assert req.state == verify.REQ_VERIFIED
    assert req.verification_status == "verified"


# --------------------------------------------------------------------------- #
# 4. RecoveryStore selective rollback verification & external edit preservation
# --------------------------------------------------------------------------- #

def test_recovery_store_selective_rollback_preserves_external_edits_and_validates_sha256(tmp_path):
    store = recovery_store.RecoveryStore(tmp_path / "store")
    ws = tmp_path / "ws"
    ws.mkdir()

    # Initial workspace state captured in manifest
    orig_a = b"a = 1\n"
    orig_b = b"b = 1\n"
    sha_a = store.put(orig_a)
    sha_b = store.put(orig_b)
    manifest = {"a.py": sha_a, "b.py": sha_b, "created.py": None}

    # Agent edits a.py and creates created.py; external editor modifies b.py and untracked ext.py
    (ws / "a.py").write_bytes(b"a = 999\n")
    (ws / "created.py").write_bytes(b"temp = True\n")
    (ws / "b.py").write_bytes(b"b = 'external edit'\n")
    (ws / "ext.py").write_bytes(b"external_only = 42\n")
    os.utime(ws / "b.py", (1_200_000, 1_200_000))
    b_mtime = (ws / "b.py").stat().st_mtime

    # Tamper blob for a.py -> selective rollback must validate SHA-256 BEFORE touching disk
    store.object_path(sha_a).write_bytes(b"tampered!")
    ok, invalid = store.verify_manifest(manifest, targets=["a.py", "created.py"])
    assert ok is False and invalid == ["a.py"]
    with pytest.raises(ValueError, match="integrity"):
        store.selective_rollback(ws, manifest, targets=["a.py", "created.py"])
    # Fail-closed: created.py was not deleted because a.py failed SHA-256 check
    assert (ws / "a.py").read_bytes() == b"a = 999\n"
    assert (ws / "created.py").exists()

    # Restore valid blob via put() (verifies & repairs corrupted blob on disk)
    assert store.put(orig_a) == sha_a
    res = store.selective_rollback(ws, manifest, targets=["a.py", "created.py"])
    assert res["ok"] is True
    assert res["restored"] == ["a.py"]
    assert res["deleted"] == ["created.py"]
    assert res["preserved"] == ["b.py"]
    assert (ws / "a.py").read_bytes() == orig_a
    assert not (ws / "created.py").exists()
    # External edits on non-target files (b.py and untracked ext.py) are untouched
    assert (ws / "b.py").read_bytes() == b"b = 'external edit'\n"
    assert (ws / "b.py").stat().st_mtime == b_mtime
    assert (ws / "ext.py").read_bytes() == b"external_only = 42\n"


# --------------------------------------------------------------------------- #
# 5. R8-NEW-07: `pdc auto --worktree --verify-final` stderr honesty
# --------------------------------------------------------------------------- #

def test_r8_new_07_auto_worktree_verify_final_does_not_claim_not_run(
        tmp_path, monkeypatch, capsys):
    wt_root = tmp_path / "wt"
    wt_root.mkdir()
    plan = wt_root / "PLAN.md"
    loop.write_plan(plan, "goal", ["one"])
    cfg = Config()
    cfg.auto_smoke = True  # default True; no main.py in wt_root
    cfg.log_events = False
    cfg.log_sessions = False

    monkeypatch.setattr("pedacito.worktree.list_paths", lambda _r: [])
    monkeypatch.setattr("pedacito.worktree.branch_exists", lambda _r, _n: False)
    monkeypatch.setattr("pedacito.worktree.create", lambda _r, _n: wt_root)
    monkeypatch.setattr("pedacito.index.build", lambda *a, **k: SimpleNamespace(root=wt_root))
    monkeypatch.setattr("pedacito.index.Index.load", lambda _r: None)

    def fake_run_loop(_root, run_cfg, *a, **k):
        run_cfg._verify_final_ran = True
        run_cfg._verify_final_ok = True
        return 0

    monkeypatch.setattr(loop, "run_loop", fake_run_loop)
    monkeypatch.setattr(scaffold, "verify_and_fix", lambda *a, **k: (True, ""))

    args = SimpleNamespace(
        task=None, spec=None, plan=None, refine=False, force=False,
        apply=True, verify="python -m pytest -q", verify_final=True, repair=0,
        max_tasks=0, max_minutes=0, keep_going=True, diagnostics=False,
        worktree="feat-wt", auto_install=False, strict=False,
    )
    code = cli._cmd_auto(args, cfg, None, SimpleNamespace(root=tmp_path), tmp_path)
    err = capsys.readouterr().err
    assert code == 0
    assert "verify: not run" not in err
    assert "verify: passed (--verify-final ran once inside the loop)" in err


# --------------------------------------------------------------------------- #
# 6. R8-NEW-13: `pdc goal --json` marks rolled-back files cleanly
# --------------------------------------------------------------------------- #

def test_r8_new_13_goal_json_marks_rolled_back_files_distinct_from_changed(
        tmp_path, monkeypatch, capsys):
    import pedacito.agent as agent_mod

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "kept.py").write_text("y = 1\n", encoding="utf-8")

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False

    calls = {"n": 0}

    def fake_run_task(root, run_cfg, client, agent, idx, task, apply=True):
        calls["n"] += 1
        if calls["n"] == 1:
            (root / "app.py").write_text("x = 'broken'\n", encoding="utf-8")
            return SimpleNamespace(
                ok=True, applied=True, changed=["app.py"],
                stats={"cost": 0.01}, unaccepted=[],
            )
        (root / "kept.py").write_text("y = 2\n", encoding="utf-8")
        return SimpleNamespace(
            ok=True, applied=True, changed=["kept.py"],
            stats={"cost": 0.01}, unaccepted=[],
        )

    def fake_gates(root, run_cfg, idx, spec, changed):
        if calls["n"] == 1:
            return False, "tests failed", "fp-1"
        return True, "", ""

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    monkeypatch.setattr(agent_mod, "Agent", lambda idx, client, run_cfg: SimpleNamespace())
    monkeypatch.setattr(goal_loop, "_run_deterministic_gates", fake_gates)
    monkeypatch.setattr(goal_loop, "_run_verifier", lambda *a, **k: (True, "ok"))

    spec = goal_loop.GoalSpec(
        condition="make tests pass", max_iterations=2, use_scout_verifier=False,
    )
    result = goal_loop.run_goal_loop(proj, cfg, object(), object(), spec)
    assert result.met is True
    assert len(result.iterations) == 2

    it1, it2 = result.iterations
    assert it1.rolled_back is True
    assert list(it1.rolled_back_files) == ["app.py"]
    assert list(it1.changed_files) == []
    assert it2.rolled_back is False
    assert list(it2.rolled_back_files) == []
    assert list(it2.changed_files) == ["kept.py"]
    assert (proj / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (proj / "kept.py").read_text(encoding="utf-8") == "y = 2\n"

    # Now verify `pdc goal --json` surfaces rolled_back & rolled_back_files cleanly
    monkeypatch.setattr(goal_loop, "run_goal_loop", lambda *a, **k: result)
    args = SimpleNamespace(
        condition="make tests pass", verify="", max_iterations=2,
        max_cost=0.0, max_minutes=5.0, no_verifier=True, json=True,
    )
    code = cli.cmd_run._cmd_goal_body(args, cfg, None, None, proj)
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert code == 0
    assert payload["rolled_back"] is True
    assert payload["rolled_back_files"] == ["app.py"]
    assert payload["changed_files"] == ["kept.py"]
    assert payload["iterations"][0]["rolled_back"] is True
    assert payload["iterations"][0]["rolled_back_files"] == ["app.py"]
    assert payload["iterations"][0]["changed_files"] == []
    assert payload["iterations"][1]["rolled_back"] is False
    assert payload["iterations"][1]["rolled_back_files"] == []
    assert payload["iterations"][1]["changed_files"] == ["kept.py"]


# --------------------------------------------------------------------------- #
# 7. R8-NEW-14: `pdc campaign self-check --json` always populates paths/commands
# --------------------------------------------------------------------------- #

def test_r8_new_14_campaign_self_check_json_always_populates_fields(
        tmp_path, monkeypatch, capsys):
    # Case 1: Unsafe editable in-place self-target (SelfHostingGuardError path)
    repo = tmp_path / "pedacito_repo"
    (repo / "pedacito").mkdir(parents=True)
    (repo / "pedacito" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "pedacito"\n', encoding="utf-8")

    monkeypatch.setattr(
        "pedacito.campaign_journal._active_package_dir",
        lambda: str(repo / "pedacito"),
    )
    monkeypatch.chdir(repo)
    code = cli.dispatch.main(["campaign", "self-check", "--json"])
    out, err = capsys.readouterr()
    assert code == 1, err
    unsafe_payload = json.loads(out)
    assert unsafe_payload["safe"] is False
    assert unsafe_payload["is_editable_in_place"] is True
    assert unsafe_payload["active_package_path"] == str(repo / "pedacito")
    assert unsafe_payload["recommended_command"]
    assert "worktree" in unsafe_payload["recommended_command"]

    # Case 2: Safe isolated target
    other = tmp_path / "other_proj"
    other.mkdir()
    monkeypatch.chdir(other)
    code2 = cli.dispatch.main(["campaign", "self-check", "--json"])
    out2, err2 = capsys.readouterr()
    assert code2 == 0, err2
    safe_payload = json.loads(out2)
    assert safe_payload["safe"] is True
    assert safe_payload["active_package_path"] == str(repo / "pedacito")
    assert safe_payload["recommended_command"]


# --------------------------------------------------------------------------- #
# 8. Gate N2 Blocker 1: Agent.apply_edit_intents E2E & observe_edit regression
# --------------------------------------------------------------------------- #

def test_agent_apply_edit_intents_populates_clause_map_and_regresses_on_subsequent_ops(tmp_path):
    from pedacito import index as index_mod
    from pedacito.agent import Agent

    (tmp_path / "app.py").write_text("def compute():\n    return 1\n", encoding="utf-8")
    (tmp_path / "helper.py").write_text("def assist():\n    return 2\n", encoding="utf-8")

    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.static_gate = False
    cfg.frontend_contracts = False
    cfg.interface_lock = False
    cfg.lang_gates = False
    cfg.verify_tests = False
    cfg.auto_heal_imports = False

    idx = index_mod.build([str(tmp_path)], cfg, root=tmp_path, summarise=False, verbose=False)
    task = "Update compute in app.py and update assist in helper.py"

    class FakeClient:
        def __init__(self, c):
            self.cfg = c
            self.site = ""
            self.stats = {"completion_tokens": 0}
            self.stream_truncated = False

        def chat(self, messages, **_kw):
            prompt = messages[-1]["content"]
            if "file: app.py" in prompt:
                return (
                    "--- FILE: app.py SYMBOL compute\n"
                    "<<<<<<< SEARCH\n"
                    "=======\n"
                    "def compute():\n    return 42\n"
                    ">>>>>>> REPLACE\n"
                )
            return (
                "--- FILE: helper.py SYMBOL assist\n"
                "<<<<<<< SEARCH\n"
                "=======\n"
                "def assist():\n    return 99\n"
                ">>>>>>> REPLACE\n"
            )

    agent = Agent(idx, FakeClient(cfg), cfg)
    agent.requirements = verify.RequirementTracker(task)
    # Seed read spans so stale preimage check passes and spans get evicted on apply
    agent.record_read_span("app.py", 1, 2)
    agent.record_read_span("helper.py", 1, 2)

    intents = [
        {"file": "app.py", "symbol": "compute", "intended_change": "return 42"},
        {"file": "helper.py", "symbol": "assist", "intended_change": "return 99"},
    ]
    results, _reply, _findings = agent.apply_edit_intents(task, "", intents, verbose=False)
    assert len(results) == 2
    assert all(r.ok for r in results)

    # Read spans were evicted by invalidate_files(reason="edit_applied"),
    # while requirements kept their edit_spans and verification state.
    assert agent._read_spans == {}
    cmap = agent.requirements.clause_map()
    assert cmap.get("app.py") == ["R1"]
    assert cmap.get("helper.py") == ["R2"]
    unaccepted = [
        req.req_id or req.text
        for req in agent.requirements
        if req.is_edit and req.state in (
            verify.REQ_UNLOCATED, verify.REQ_LOCATED, verify.REQ_READ
        )
    ]
    assert unaccepted == []
    assert agent.requirements.items[0].state == verify.REQ_VERIFIED
    assert agent.requirements.items[1].state == verify.REQ_VERIFIED

    # Subsequent edit touching a file in verified_files/edit_spans without hunk term
    # overlap must still demote REQ_VERIFIED -> REQ_EDITED and clear verification.
    r1, r2 = agent.requirements.items
    # Replace task text on R1 with one that doesn't name the file directly to test
    # verified_files/edit_spans invalidation regardless of hunk term overlap.
    r1.text = "Adjust main calculation"
    r1.terms = ["calculation"]
    rev2 = WorkspaceRevision(1, "bead1234", 2)
    agent.requirements.observe_edit(
        [{"file": "app.py", "search": "return 42", "replace": "return 43", "ok": True}],
        workspace_revision=rev2,
    )
    assert r1.state == verify.REQ_EDITED
    assert r1.tested is False
    assert r1.check_cmd == ""
    assert r1.evidence_sha == ""
    assert r1.verified_files == []
    assert r2.state == verify.REQ_VERIFIED

    # Re-verify R1, then rename via agent.invalidate_files(..., reason="rename") -> regresses R1
    agent.requirements.observe_verified(["app.py"], workspace_revision=rev2, check_cmd="pytest -q")
    assert r1.state == verify.REQ_VERIFIED
    agent.invalidate_files("app.py", reason="rename")
    assert r1.state == verify.REQ_LOCATED
    assert r1.verified is False
    unaccepted_after_rename = [
        req.req_id or req.text
        for req in agent.requirements
        if req.is_edit and req.state in (
            verify.REQ_UNLOCATED, verify.REQ_LOCATED, verify.REQ_READ
        )
    ]
    assert unaccepted_after_rename == ["R1"]

    # Re-edit/verify R1, then full rollback via agent.invalidate_all(reason="rollback") -> regresses all
    agent.requirements.observe_edit(file="app.py", workspace_revision=rev2)
    agent.requirements.observe_verified(["app.py"], workspace_revision=rev2, check_cmd="pytest -q")
    agent.invalidate_all(reason="rollback")
    assert r1.state == verify.REQ_LOCATED
    assert r2.state == verify.REQ_LOCATED
    assert r1.verified is False
    assert r2.verified is False


# --------------------------------------------------------------------------- #
# 9. Gate N2 Blocker 2: RecoveryStore fault-injection & dotfile tests
# --------------------------------------------------------------------------- #

def test_recovery_store_fault_injection_traversal_hashes_blob_perms_and_replace(
    tmp_path, monkeypatch
):
    store = recovery_store.RecoveryStore(tmp_path / "store")
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("do-not-touch\n", encoding="utf-8")

    # 1. Path traversal (../, absolute path) and symlink escape refusal
    bad_sha = store.put(b"evil")
    for bad_path in ("../outside.txt", str(outside), "sub/../../outside.txt"):
        with pytest.raises(ValueError):
            store.selective_rollback(ws, {bad_path: bad_sha})
    assert outside.read_text(encoding="utf-8") == "do-not-touch\n"

    escape_dir = ws / "escape_dir"
    escape_dir.symlink_to(tmp_path)
    with pytest.raises(ValueError, match="escapes"):
        store.selective_rollback(ws, {"escape_dir/outside.txt": bad_sha})
    escape_link = ws / "escape_link.txt"
    escape_link.symlink_to(outside)
    with pytest.raises(ValueError, match="escapes"):
        store.selective_rollback(ws, {"escape_link.txt": bad_sha})
    assert outside.read_text(encoding="utf-8") == "do-not-touch\n"

    # 2. verify_manifest preserves dotfiles like .env and ./.env
    dot_sha = store.put(b"SECRET=1\n")
    ok_dot, inv_dot = store.verify_manifest({"./.env": dot_sha}, targets=[".env"])
    assert ok_dot is True and inv_dot == []
    missing_sha = hashlib.sha256(b"missing-blob-bytes").hexdigest()
    ok_bad_dot, inv_bad_dot = store.verify_manifest({".env": missing_sha}, targets=["./.env"])
    assert ok_bad_dot is False and inv_bad_dot == [".env"]

    # 3. expected_hashes mismatch aborts BEFORE any disk mutation
    orig_a = b"a = orig\n"
    orig_b = b"b = orig\n"
    sha_a = store.put(orig_a)
    sha_b = store.put(orig_b)
    (ws / "a.py").write_bytes(b"a = cur\n")
    (ws / "b.py").write_bytes(b"b = cur\n")
    (ws / "extra.py").write_bytes(b"temp\n")
    manifest = {"a.py": sha_a, "b.py": sha_b, "extra.py": None}
    with pytest.raises(ValueError, match="preimage mismatch"):
        store.selective_rollback(
            ws,
            manifest,
            expected_hashes={"b.py": recovery_store.sha256_bytes(b"wrong")},
        )
    assert (ws / "a.py").read_bytes() == b"a = cur\n"
    assert (ws / "b.py").read_bytes() == b"b = cur\n"
    assert (ws / "extra.py").exists()

    # 4. Missing blob raises ValueError cleanly without mutating disk
    with pytest.raises(ValueError, match="missing recovery blob"):
        store.selective_rollback(ws, {"a.py": missing_sha, "extra.py": None})
    assert (ws / "a.py").read_bytes() == b"a = cur\n"
    assert (ws / "extra.py").exists()

    # 5. Permission (0o755 / 0o600) preservation on restore
    exec_file = ws / "run.sh"
    priv_file = ws / "secret.cfg"
    exec_orig = b"#!/bin/sh\necho ok\n"
    priv_orig = b"token=abc\n"
    exec_sha = store.put(exec_orig)
    priv_sha = store.put(priv_orig)
    exec_file.write_bytes(b"#!/bin/sh\necho dirty\n")
    priv_file.write_bytes(b"token=dirty\n")
    os.chmod(exec_file, 0o755)
    os.chmod(priv_file, 0o600)
    # Windows chmod only controls the read-only flag. Compare the modes the
    # filesystem actually stored, including all permission bits on POSIX.
    exec_mode = exec_file.stat().st_mode & 0o777
    priv_mode = priv_file.stat().st_mode & 0o777

    rb_res = store.selective_rollback(
        ws,
        {"run.sh": exec_sha, "secret.cfg": priv_sha},
    )
    assert rb_res["restored"] == ["run.sh", "secret.cfg"]
    assert exec_file.read_bytes() == exec_orig
    assert priv_file.read_bytes() == priv_orig
    assert (exec_file.stat().st_mode & 0o777) == exec_mode
    assert (priv_file.stat().st_mode & 0o777) == priv_mode

    # 6. os.replace OSError cleans up temp files with no torn write
    (ws / "atomic.txt").write_bytes(b"dirty-atomic\n")
    atomic_orig = b"clean-atomic\n"
    atomic_sha = store.put(atomic_orig)

    def boom_replace(_src, _dst):
        raise OSError("simulated rename failure")

    monkeypatch.setattr(recovery_store.os, "replace", boom_replace)
    with pytest.raises(OSError, match="simulated rename failure"):
        store.selective_rollback(ws, {"atomic.txt": atomic_sha})
    assert (ws / "atomic.txt").read_bytes() == b"dirty-atomic\n"
    leftover_tmps = [p for p in ws.iterdir() if ".rb-tmp" in p.name]
    assert leftover_tmps == []
