"""WP-9627 independent completion verification acceptance tests.

Replays the roadmap acceptance matrix: misleading green tests, skipped tests,
hidden callers, stale receipts, changed files after a pass, missing hardware,
interrupted verification, exhausted budgets, delegation/compaction/provider
switches and legitimate recovery to Verified on the current revision.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
from pathlib import Path

import pytest

from pedacito.completion_verdict import (
    BLOCKED,
    BUDGET_EXHAUSTED,
    EXIT_CODES,
    FAILED,
    IMPLEMENTED,
    LEGACY_CHECK_STATUS_MAP,
    LEGACY_STATUS_MAP,
    PARTIALLY_VERIFIED,
    STATES,
    VERIFIED,
    CompletionVerdictStore,
    ModelAssertionRejected,
    StoreCorruptError,
    UnsafeStorePathError,
    client_view,
    exit_code_for,
    map_legacy_check_status,
    map_legacy_status,
    to_json,
)


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _sha(root: Path, rel: str) -> str:
    return hashlib.sha256((root / rel).read_bytes()).hexdigest()


def _task(
    store: CompletionVerdictStore,
    task_id: str = "task-1",
    *,
    revision: str = "rev-1",
    changed_files=("src/app.py",),
    requirements=None,
    checks=None,
):
    requirements = requirements or [
        {"id": "R1", "text": "Add the feature", "mandatory": True},
    ]
    checks = checks or [
        {
            "id": "C1",
            "requirement_ids": ["R1"],
            "command": "python -m pytest tests/test_app.py -q",
            "files": ["src/app.py"],
            "protected": True,
        }
    ]
    return store.create_task(
        task_id,
        objective="deliver feature",
        requirements=requirements,
        checks=checks,
        revision=revision,
        changed_files=changed_files,
    )


def test_six_state_contract_mappings_and_client_consistency(tmp_path):
    assert set(STATES) == {
        VERIFIED,
        PARTIALLY_VERIFIED,
        IMPLEMENTED,
        BLOCKED,
        BUDGET_EXHAUSTED,
        FAILED,
    }
    assert len(EXIT_CODES) == 6
    assert len(set(EXIT_CODES.values())) == 6
    assert EXIT_CODES[VERIFIED] == 0
    assert all(code != 0 for state, code in EXIT_CODES.items() if state != VERIFIED)
    assert exit_code_for(VERIFIED) == 0
    assert exit_code_for(FAILED) == EXIT_CODES[FAILED]
    with pytest.raises(ValueError):
        exit_code_for("Unknown state")
    with pytest.raises(ValueError):
        exit_code_for({"state": VERIFIED, "exit_code": 1})

    # Legacy status mappings are backward compatible and never promote a bare
    # completion claim ("applied"/"done") to Verified.
    assert map_legacy_status("applied") == IMPLEMENTED
    assert map_legacy_status("done") == IMPLEMENTED
    assert map_legacy_status("ok") == PARTIALLY_VERIFIED
    assert map_legacy_status("passed") == PARTIALLY_VERIFIED
    assert map_legacy_status("skipped") == IMPLEMENTED
    assert map_legacy_status("failed") == FAILED
    assert map_legacy_status("blocked") == BLOCKED
    assert map_legacy_status("missing hardware") == BLOCKED
    assert map_legacy_status("budget_exhausted") == BUDGET_EXHAUSTED
    assert map_legacy_status("verified") == VERIFIED
    assert LEGACY_STATUS_MAP["applied"] == IMPLEMENTED
    assert LEGACY_STATUS_MAP["done"] == IMPLEMENTED
    for legacy, expected in {
        "ok": "passed",
        "passed": "passed",
        "failed": "failed",
        "skipped": "skipped",
        "blocked": "blocked",
    }.items():
        assert map_legacy_check_status(legacy) == expected
    assert LEGACY_CHECK_STATUS_MAP["ok"] == "passed"
    with pytest.raises(ValueError):
        map_legacy_status("not-a-status")

    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(store)
    store.record_check_result("task-1", "C1", exit_code=0, output="1 passed", source="pytest")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == VERIFIED
    assert verdict["exit_code"] == 0
    assert verdict["verified"] is True and verdict["completed_success"] is True

    parsed_json = json.loads(store.verdict_json("task-1"))
    assert parsed_json == verdict
    assert json.loads(to_json(verdict)) == verdict
    for client in ("json", "cli", "tui", "gui", "campaign"):
        view = client_view(verdict, client)
        assert view["client"] == client
        assert view["state"] == verdict["state"]
        assert view["exit_code"] == verdict["exit_code"]
        assert view["completed_success"] is True
        assert view["verified"] is True
    with pytest.raises(ValueError):
        client_view(verdict, "unknown-client")


def test_verified_requires_current_evidence_and_persists_per_revision(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "def answer():\n    return 42\n")
    _write(root, "tests/test_app.py", "def test_answer():\n    assert True\n")
    store_path = tmp_path / "store.json"
    store = CompletionVerdictStore(store_path, root=root)
    _task(
        store,
        requirements=[
            {"id": "R1", "text": "Answer is 42"},
            {"id": "R2", "text": "Tests cover answer"},
        ],
        checks=[
            {
                "id": "C1",
                "requirement_ids": ["R1"],
                "command": "python -m pytest tests/test_app.py -q",
                "files": ["tests/test_app.py"],
                "protected": True,
            },
            {
                "id": "C2",
                "requirement_ids": ["R2"],
                "command": "python -m pytest tests/test_app.py -q",
                "files": ["src/app.py", "tests/test_app.py"],
            },
        ],
        changed_files=["src/app.py", "tests/test_app.py"],
    )
    store.add_risk("task-1", "Network-dependent test may flake", risk_id="risk-1", severity="high")
    store.record_evidence(
        "task-1",
        kind="command",
        summary="observed pytest pass",
        evidence_id="ev-1",
        source="pytest",
        artifact_path="logs/pytest.txt",
        passed=True,
    )
    store.record_check_result(
        "task-1", "C1", exit_code=0, output="1 passed", command="python -m pytest tests/test_app.py -q"
    )
    store.record_check_result("task-1", "C2", exit_code=0, output="1 passed", source="ci")

    verdict = store.evaluate("task-1")
    assert verdict["state"] == VERIFIED
    assert verdict["exit_code"] == 0
    assert verdict["completed_success"] is True
    assert {r["id"]: r["state"] for r in verdict["requirements"]} == {
        "R1": "verified",
        "R2": "verified",
    }
    assert [c["id"] for c in verdict["protected_checks"]] == ["C1"]
    assert verdict["protected_checks"][0]["status"] == "passed"
    assert verdict["observed_files"]["src/app.py"]["exists"] is True
    assert len(verdict["unresolved_risks"]) == 1
    assert verdict["unresolved_risks"][0]["id"] == "risk-1"
    assert verdict["stop_reasons"] == []
    assert verdict["underlying_failures"] == []

    # Reopen from disk: durable state and verdict are identical.
    reopened = CompletionVerdictStore(store_path, root=root)
    assert reopened.evaluate("task-1") == verdict

    raw = json.loads(store_path.read_text(encoding="utf-8"))
    rec = raw["tasks"]["task-1"]["revisions"]["rev-1"]
    assert [r["id"] for r in rec["requirements"]] == ["R1", "R2"]
    assert [c["id"] for c in rec["checks"]] == ["C1", "C2"]
    assert sorted(rec["changed_files"]) == ["src/app.py", "tests/test_app.py"]
    assert rec["changed_files"]["src/app.py"]["sha256"] == _sha(root, "src/app.py")
    assert len(rec["command_results"]) == 2
    assert rec["command_results"][0]["exit_code"] == 0
    assert rec["command_results"][0]["output_sha256"]
    assert rec["evidence"][0]["id"] == "ev-1"
    assert rec["unresolved_risks"][0]["id"] == "risk-1"

    if os.name != "nt":
        assert stat.S_IMODE(store_path.stat().st_mode) == 0o600
    assert not [p for p in store_path.parent.iterdir() if p.name.endswith(".tmp")]
    report = store.campaign_report()
    assert report["state"] == VERIFIED
    assert report["exit_code"] == 0
    assert report["completed_success"] is True


def test_model_assertions_and_legacy_done_never_set_verified(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(store)

    with pytest.raises(ModelAssertionRejected):
        store.record_check_result("task-1", "C1", exit_code=0, source="model")
    with pytest.raises(ModelAssertionRejected):
        store.record_check_result("task-1", "C1", exit_code=0, model_asserted=True)
    with pytest.raises(ModelAssertionRejected):
        store.record_evidence(
            "task-1", kind="claim", summary="model says tests pass", source="assistant"
        )

    mapped = store.record_legacy_status("task-1", "done")
    assert mapped == {"raw": "done", "mapped": IMPLEMENTED}
    store.record_legacy_status("task-1", "ok")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == IMPLEMENTED
    assert verdict["exit_code"] == EXIT_CODES[IMPLEMENTED]
    assert verdict["completed_success"] is False
    assert verdict["verified"] is False
    assert verdict["legacy_status"]["mapped"] == PARTIALLY_VERIFIED
    assert verdict["checks"][0]["status"] == "pending"
    # No rejected model receipt leaked into durable command results.
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert raw["tasks"]["task-1"]["revisions"]["rev-1"]["command_results"] == []


def test_misleading_green_and_skipped_tests_do_not_verify(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(
        store,
        requirements=[
            {"id": "R1", "text": "required behavior A"},
            {"id": "R2", "text": "required behavior B"},
        ],
        checks=[
            {
                "id": "C1",
                "requirement_ids": ["R2"],
                "command": "pytest -q",
                "files": ["src/app.py"],
            },
            {
                "id": "C2",
                "requirement_ids": ["R1"],
                "command": "pytest tests/test_a.py -q",
                "files": ["src/app.py"],
            },
        ],
    )
    store.record_check_result("task-1", "C1", exit_code=0, output="5 passed")

    # Green suite that does not actually cover R1.
    res = store.record_check_result(
        "task-1", "C2", exit_code=0, output="green", covered_requirement_ids=[]
    )
    assert res["status"] == "passed_unmapped"
    verdict = store.evaluate("task-1")
    assert verdict["state"] == PARTIALLY_VERIFIED
    assert {c["id"]: c["status"] for c in verdict["checks"]} == {
        "C1": "passed",
        "C2": "passed_unmapped",
    }
    assert {r["id"]: r["state"] for r in verdict["requirements"]}["R1"] == "pending"

    # Skipped test is not a pass.
    res = store.record_check_result("task-1", "C2", exit_code=0, skipped=True)
    assert res["status"] == "skipped"
    verdict = store.evaluate("task-1")
    assert verdict["state"] == PARTIALLY_VERIFIED
    assert {c["id"]: c["status"] for c in verdict["checks"]}["C2"] == "skipped"

    # Empty-suite / pytest exit 5 style skip is modeled as skipped by callers;
    # explicit skipped=True plus nonzero failures never verify.
    store.record_check_result("task-1", "C2", exit_code=1, output="1 failed")
    assert store.evaluate("task-1")["state"] == FAILED

    # Legitimate independent rerun recovers to Verified.
    store.record_check_result(
        "task-1", "C2", exit_code=0, output="1 passed", covered_requirement_ids=["R1"]
    )
    verdict = store.evaluate("task-1")
    assert verdict["state"] == VERIFIED
    assert verdict["exit_code"] == 0


def test_hidden_caller_change_after_pass_invalidates_prior_pass(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "def f():\n    return 1\n")
    _write(root, "src/hidden_caller.py", "from src.app import f\nprint(f())\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(
        store,
        requirements=[
            {"id": "R1", "text": "core behavior"},
            {"id": "R2", "text": "other behavior"},
        ],
        checks=[
            {
                "id": "C1",
                "requirement_ids": ["R1"],
                "command": "pytest -q",
                "files": [],
            },
            {
                "id": "C2",
                "requirement_ids": ["R2"],
                "command": "pytest tests/test_other.py -q",
                "files": ["src/other.py"],
            },
        ],
        changed_files=["src/app.py", "src/hidden_caller.py"],
    )
    _write(root, "src/other.py", "OTHER = 1\n")
    store.record_file_change("task-1", ["src/other.py"])
    store.record_check_result("task-1", "C1", exit_code=0, output="3 passed")
    store.record_check_result("task-1", "C2", exit_code=0, output="1 passed")
    assert store.evaluate("task-1")["state"] == VERIFIED

    # A hidden caller changes on disk after the pass; evaluate must detect the
    # content-hash mismatch automatically and persist the invalidation.
    _write(root, "src/hidden_caller.py", "from src.app import f\nprint(f() + 1)\n")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == PARTIALLY_VERIFIED
    statuses = {c["id"]: c["status"] for c in verdict["checks"]}
    assert statuses["C1"] == "invalidated"
    assert statuses["C2"] == "passed"
    assert {r["id"]: r["state"] for r in verdict["requirements"]} == {
        "R1": "pending",
        "R2": "verified",
    }
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    rec = raw["tasks"]["task-1"]["revisions"]["rev-1"]
    invalidations = rec["invalidations"]
    assert invalidations and invalidations[-1]["reason"] == "content_changed_after_pass"
    assert "src/hidden_caller.py" in invalidations[-1]["paths"]

    # Explicit file-change notification also invalidates affected passing checks.
    store.record_check_result("task-1", "C1", exit_code=0, output="3 passed")
    assert store.evaluate("task-1")["state"] == VERIFIED
    changed = store.record_file_change("task-1", ["src/app.py"])
    assert changed["invalidated"][0]["reason"] == "file_changed_after_pass"
    verdict = store.evaluate("task-1")
    assert verdict["state"] == PARTIALLY_VERIFIED
    assert {c["id"]: c["status"] for c in verdict["checks"]}["C1"] == "invalidated"

    # Rerun on the current revision recovers cleanly.
    store.record_check_result("task-1", "C1", exit_code=0, output="3 passed")
    assert store.evaluate("task-1")["state"] == VERIFIED


def test_stale_receipts_wrong_revision_and_old_hash(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(store, revision="rev-1", changed_files=["src/app.py"])

    # Receipt against an unrelated revision SHA never verifies current work.
    store.record_check_result(
        "task-1", "C1", revision="rev-other", exit_code=0, output="passed"
    )
    verdict = store.evaluate("task-1")
    assert verdict["state"] == IMPLEMENTED
    assert any(
        s["check_id"] == "C1" and s["reason"] == "wrong_revision"
        for s in verdict["stale_receipts"]
    )

    store.record_check_result("task-1", "C1", revision="rev-1", exit_code=0, output="passed")
    assert store.evaluate("task-1")["state"] == VERIFIED

    # New revision: old-revision pass becomes stale.
    store.begin_revision("task-1", "rev-2", changed_files=["src/app.py"])
    verdict = store.evaluate("task-1")
    assert verdict["state"] == IMPLEMENTED
    assert any(
        s["check_id"] == "C1"
        and s["revision"] == "rev-1"
        and s["reason"] == "wrong_revision"
        for s in verdict["stale_receipts"]
    )
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert len(raw["tasks"]["task-1"]["revisions"]["rev-1"]["command_results"]) == 1
    assert len(raw["tasks"]["task-1"]["revisions"]["rev-other"]["command_results"]) == 1

    # Old content hash receipt for the current revision is stale too.
    stale = store.record_check_result(
        "task-1",
        "C1",
        revision="rev-2",
        exit_code=0,
        receipt_file_hashes={"src/app.py": "0" * 64},
    )
    assert stale["status"] == "stale"
    verdict = store.evaluate("task-1")
    assert verdict["state"] == IMPLEMENTED
    assert any(
        s.get("check_id") == "C1" and s.get("reason") == "stale_file_hash"
        for s in verdict["stale_receipts"]
    )
    assert {c["id"]: c["status"] for c in verdict["checks"]}["C1"] == "stale"

    # Matching receipt hash restores independent verification on rev-2.
    fresh = store.record_check_result(
        "task-1",
        "C1",
        revision="rev-2",
        exit_code=0,
        receipt_file_hashes={"src/app.py": _sha(root, "src/app.py")},
    )
    assert fresh["status"] == "passed"
    assert store.evaluate("task-1")["state"] == VERIFIED


def test_missing_hardware_blocked_and_failed_is_not_masked(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(
        store,
        task_id="hw",
        requirements=[{"id": "R1", "text": "GPU kernel check"}],
        checks=[{"id": "C1", "requirement_ids": ["R1"], "command": "pytest gpu"}],
    )
    store.record_blocker("hw", "C1", "missing hardware: CUDA GPU not available")
    verdict = store.evaluate("hw")
    assert verdict["state"] == BLOCKED
    assert verdict["exit_code"] == EXIT_CODES[BLOCKED]
    assert verdict["completed_success"] is False
    assert verdict["requirements"][0]["state"] == "blocked"
    assert verdict["checks"][0]["status"] == "blocked"
    assert any(
        s["code"] == "blocked" and "CUDA" in s["detail"] for s in verdict["stop_reasons"]
    )

    _task(
        store,
        task_id="mixed",
        requirements=[
            {"id": "R1", "text": "unit behavior"},
            {"id": "R2", "text": "hardware behavior"},
        ],
        checks=[
            {"id": "C1", "requirement_ids": ["R1"], "command": "pytest unit"},
            {"id": "C2", "requirement_ids": ["R2"], "command": "pytest gpu"},
        ],
        changed_files=["src/app.py"],
    )
    store.record_check_result("mixed", "C1", exit_code=1, output="1 failed")
    store.record_blocker("mixed", "C2", "missing hardware: runner offline")
    verdict = store.evaluate("mixed")
    assert verdict["state"] == FAILED
    assert verdict["exit_code"] == EXIT_CODES[FAILED]
    assert any(
        f["kind"] == "check" and f["check_id"] == "C1"
        for f in verdict["underlying_failures"]
    )
    assert any(s["code"] == "blocked" for s in verdict["stop_reasons"])
    assert "stop reason preserved: blocked" in " ".join(verdict["reasons"])


def test_interrupted_verification_is_implemented_or_partial(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(
        store,
        requirements=[
            {"id": "R1", "text": "part one"},
            {"id": "R2", "text": "part two"},
        ],
        checks=[
            {"id": "C1", "requirement_ids": ["R1"], "command": "pytest one"},
            {"id": "C2", "requirement_ids": ["R2"], "command": "pytest two"},
        ],
    )
    store.record_lifecycle_event("task-1", "interruption", detail="process killed mid-run")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == IMPLEMENTED
    assert verdict["exit_code"] == EXIT_CODES[IMPLEMENTED]
    assert {c["id"]: c["status"] for c in verdict["checks"]} == {
        "C1": "pending",
        "C2": "pending",
    }
    assert any(s["code"] == "interruption" for s in verdict["stop_reasons"])

    store.record_check_result("task-1", "C1", exit_code=0, output="1 passed")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == PARTIALLY_VERIFIED
    assert verdict["exit_code"] == EXIT_CODES[PARTIALLY_VERIFIED]
    assert {r["id"]: r["state"] for r in verdict["requirements"]} == {
        "R1": "verified",
        "R2": "pending",
    }

    store.record_check_result("task-1", "C2", exit_code=0, output="1 passed")
    assert store.evaluate("task-1")["state"] == VERIFIED


def test_budget_exhausted_safe_checkpoint_preserves_underlying_failures(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(store, task_id="budget")
    store.record_budget_exhausted("budget", detail="zero paid headroom")
    verdict = store.evaluate("budget")
    assert verdict["state"] == BUDGET_EXHAUSTED
    assert verdict["exit_code"] == EXIT_CODES[BUDGET_EXHAUSTED]
    assert verdict["completed_success"] is False
    assert verdict["budget_exhausted"] is True
    assert any(
        s["code"] == "budget_exhausted" and "zero paid headroom" in s["detail"]
        for s in verdict["stop_reasons"]
    )

    # A failed check must never be masked by Budget exhausted.
    store.record_check_result("budget", "C1", exit_code=2, output="2 failed")
    verdict = store.evaluate("budget")
    assert verdict["state"] == FAILED
    assert verdict["exit_code"] == EXIT_CODES[FAILED]
    assert any(
        f["kind"] == "check" and f["check_id"] == "C1"
        for f in verdict["underlying_failures"]
    )
    assert any(s["code"] == "budget_exhausted" for s in verdict["stop_reasons"])
    assert "budget_exhausted" in " ".join(verdict["reasons"])

    # Budget exhaustion with partial proof stays a safe checkpoint, not success.
    _task(
        store,
        task_id="checkpoint",
        requirements=[
            {"id": "R1", "text": "done part"},
            {"id": "R2", "text": "remaining part"},
        ],
        checks=[
            {"id": "C1", "requirement_ids": ["R1"], "command": "pytest one"},
            {"id": "C2", "requirement_ids": ["R2"], "command": "pytest two"},
        ],
    )
    store.record_check_result("checkpoint", "C1", exit_code=0, output="1 passed")
    store.record_budget_exhausted("checkpoint", detail="spend cap reached")
    verdict = store.evaluate("checkpoint")
    assert verdict["state"] == BUDGET_EXHAUSTED
    assert verdict["completed_success"] is False
    assert {c["id"]: c["status"] for c in verdict["checks"]}["C2"] == "pending"

    # Blocked outranks budget, preserving both stop reasons.
    _task(
        store,
        task_id="blocked-budget",
        requirements=[{"id": "R1", "text": "gpu"}],
        checks=[{"id": "C1", "requirement_ids": ["R1"], "command": "pytest gpu"}],
    )
    store.record_blocker("blocked-budget", "C1", "missing hardware: GPU")
    store.record_budget_exhausted("blocked-budget", detail="spend cap reached")
    verdict = store.evaluate("blocked-budget")
    assert verdict["state"] == BLOCKED
    codes = {s["code"] for s in verdict["stop_reasons"]}
    assert {"blocked", "budget_exhausted"} <= codes


def test_legitimate_recovery_to_verified_on_current_revision(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(store, revision="rev-1", changed_files=["src/app.py"])
    store.record_check_result("task-1", "C1", exit_code=0, output="1 passed")
    assert store.evaluate("task-1")["state"] == VERIFIED

    # Change after pass invalidates and drops to Implemented.
    _write(root, "src/app.py", "VALUE = 2\n")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == IMPLEMENTED
    assert verdict["checks"][0]["status"] == "invalidated"

    # Independent rerun on the same revision recovers to Verified.
    store.record_check_result("task-1", "C1", exit_code=0, output="1 passed")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == VERIFIED
    assert verdict["exit_code"] == 0
    assert verdict["revision"] == "rev-1"

    # New revision requires fresh evidence, then recovers to Verified.
    store.begin_revision("task-1", "rev-2", changed_files=["src/app.py"])
    assert store.evaluate("task-1")["state"] == IMPLEMENTED
    store.record_check_result("task-1", "C1", revision="rev-2", exit_code=0, output="1 passed")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == VERIFIED
    assert verdict["revision"] == "rev-2"
    # Old revision history is retained.
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    assert "rev-1" in raw["tasks"]["task-1"]["revisions"]
    assert "rev-2" in raw["tasks"]["task-1"]["revisions"]


def test_obligations_survive_delegation_compaction_retry_provider_switch(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(
        store,
        requirements=[
            {"id": "R1", "text": "requirement one"},
            {"id": "R2", "text": "requirement two"},
        ],
        checks=[
            {"id": "C1", "requirement_ids": ["R1"], "command": "pytest one"},
            {"id": "C2", "requirement_ids": ["R2"], "command": "pytest two"},
        ],
    )
    store.add_risk("task-1", "unresolved permission decision", risk_id="risk-keep", blocking=True)
    store.record_check_result("task-1", "C1", exit_code=0, output="part one passed")
    store.record_lifecycle_event("task-1", "retry", detail="retry after transient error")
    store.record_lifecycle_event(
        "task-1", "provider_switch", detail="switched provider", provider="local-alt"
    )
    store.record_lifecycle_event("task-1", "compaction", detail="context compacted")

    child = store.delegate_task("task-1", "child-1", objective="delegated subtask")
    assert [r["id"] for r in child["requirements"]] == ["R1", "R2"]
    assert [c["id"] for c in child["checks"]] == ["C1", "C2"]
    assert [r["id"] for r in child["risks"]] == ["risk-keep"]
    assert any(e["event"] == "delegation" for e in child["lifecycle_events"])
    child_verdict = store.evaluate("child-1")
    assert child_verdict["state"] == IMPLEMENTED
    assert len(child_verdict["unresolved_risks"]) == 1
    assert {c["id"]: c["status"] for c in child_verdict["checks"]} == {
        "C1": "pending",
        "C2": "pending",
    }
    # Interruption during delegated verification preserves obligations.
    store.record_lifecycle_event("child-1", "interruption", detail="child worker stopped")
    child_verdict = store.evaluate("child-1")
    assert child_verdict["state"] == IMPLEMENTED
    assert any(s["code"] == "interruption" for s in child_verdict["stop_reasons"])

    # Compaction/handoff into a fresh store preserves every obligation.
    handoff = store.export_handoff("task-1")
    assert handoff["revision"] == "rev-1"
    assert handoff["authority_granted"] is False
    assert [r["id"] for r in handoff["requirements"]] == ["R1", "R2"]
    assert [c["id"] for c in handoff["checks"]] == ["C1", "C2"]
    assert [r["id"] for r in handoff["unresolved_risks"]] == ["risk-keep"]

    fresh = CompletionVerdictStore(tmp_path / "fresh.json", root=root)
    fresh.import_handoff(handoff)
    verdict = fresh.evaluate("task-1")
    assert verdict["state"] == PARTIALLY_VERIFIED
    assert [r["id"] for r in verdict["requirements"]] == ["R1", "R2"]
    assert [c["id"] for c in verdict["checks"]] == ["C1", "C2"]
    assert [r["id"] for r in verdict["unresolved_risks"]] == ["risk-keep"]
    events = [e["event"] for e in verdict["lifecycle_events"]]
    assert {"retry", "provider_switch", "compaction", "delegation"} <= set(events)

    fresh.resolve_risk("task-1", "risk-keep", note="owner approved")
    fresh.record_check_result("task-1", "C2", exit_code=0, output="part two passed")
    verdict = fresh.evaluate("task-1")
    assert verdict["state"] == VERIFIED
    assert verdict["unresolved_risks"] == []
    raw = json.loads(fresh.path.read_text(encoding="utf-8"))
    assert raw["tasks"]["task-1"]["revisions"]["rev-1"]["unresolved_risks"][0]["resolved"] is True


def test_persistence_symlink_safety_corruption_fail_closed_and_concurrency(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store_path = tmp_path / "store.json"
    store = CompletionVerdictStore(store_path, root=root)
    _task(store)
    assert store_path.exists()
    if os.name != "nt":
        assert stat.S_IMODE(store_path.stat().st_mode) == 0o600
        lock_path = store_path.with_name(store_path.name + ".lock")
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
    # Atomic replacement leaves no temporary files behind.
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(f".{store_path.name}.")]

    # Corrupt JSON fails closed at construction and stays untouched.
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(StoreCorruptError):
        CompletionVerdictStore(bad, root=root)
    assert bad.read_text(encoding="utf-8") == "{not json"

    # Valid JSON with wrong schema fails closed.
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"schema": "other", "schema_version": 1, "tasks": {}}), encoding="utf-8")
    with pytest.raises(StoreCorruptError):
        CompletionVerdictStore(wrong, root=root)
    assert json.loads(wrong.read_text(encoding="utf-8"))["schema"] == "other"

    # Corruption after open fails closed on the next operation without reset.
    store_path.write_text("{{corrupt", encoding="utf-8")
    with pytest.raises(StoreCorruptError):
        store.evaluate("task-1")
    with pytest.raises(StoreCorruptError):
        store.create_task("task-2", requirements=["x"], checks=["y"])
    assert store_path.read_text(encoding="utf-8") == "{{corrupt"

    if hasattr(os, "symlink"):
        victim = tmp_path / "victim.json"
        victim.write_text("SENTINEL", encoding="utf-8")
        link = tmp_path / "link.json"
        os.symlink(victim, link)
        with pytest.raises(UnsafeStorePathError):
            CompletionVerdictStore(link, root=root)
        assert victim.read_text(encoding="utf-8") == "SENTINEL"

        valid = tmp_path / "valid.json"
        s2 = CompletionVerdictStore(valid, root=root)
        _task(s2, task_id="t1")
        valid.unlink()
        os.symlink(victim, valid)
        with pytest.raises(UnsafeStorePathError):
            s2.evaluate("t1")
        with pytest.raises(UnsafeStorePathError):
            s2.record_check_result("t1", "C1", exit_code=0)
        assert victim.read_text(encoding="utf-8") == "SENTINEL"

    # Concurrent recorded mutations do not lose updates (thread lock + reload).
    concurrent_path = tmp_path / "concurrent.json"
    s3 = CompletionVerdictStore(concurrent_path, root=root)
    for i in range(4):
        _task(
            s3,
            task_id=f"t{i}",
            requirements=[{"id": "R1", "text": f"req {i}"}],
            checks=[{"id": "C1", "requirement_ids": ["R1"], "command": "pytest"}],
        )
    errors: list[BaseException] = []

    def worker(idx: int):
        try:
            s3.record_check_result(f"t{idx}", "C1", exit_code=0, output="ok")
        except BaseException as exc:  # pragma: no cover - assertion aid
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    for i in range(4):
        assert s3.evaluate(f"t{i}")["state"] == VERIFIED


def test_requirement_unmet_protected_checks_and_no_check_requirement(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(
        store,
        requirements=[
            {"id": "R1", "text": "protected check requirement"},
            {"id": "R2", "text": "unmet requirement"},
        ],
        checks=[
            {
                "id": "C1",
                "requirement_ids": ["R1"],
                "command": "pytest protected",
                "protected": True,
            }
        ],
    )
    store.record_check_result("task-1", "C1", exit_code=0, output="ok")
    # R2 has no acceptance check: cannot be Verified.
    verdict = store.evaluate("task-1")
    assert verdict["state"] == PARTIALLY_VERIFIED
    assert {r["id"]: r["state"] for r in verdict["requirements"]}["R2"] == "pending"

    store.mark_requirement_unmet("task-1", "R2", "explicitly unmet by contract")
    verdict = store.evaluate("task-1")
    assert verdict["state"] == FAILED
    assert verdict["exit_code"] == EXIT_CODES[FAILED]
    assert any(
        f["kind"] == "requirement" and f["requirement_id"] == "R2"
        for f in verdict["underlying_failures"]
    )
    assert verdict["protected_checks"][0]["id"] == "C1"
    assert verdict["protected_checks"][0]["status"] == "passed"


def test_campaign_reports_preserve_failures_and_match_clients(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write(root, "src/app.py", "VALUE = 1\n")
    store = CompletionVerdictStore(tmp_path / "store.json", root=root)
    _task(store, task_id="ok", requirements=["R1"], checks=[
        {"id": "C1", "requirement_ids": ["R1"], "command": "pytest"}
    ])
    store.record_check_result("ok", "C1", exit_code=0)
    _task(store, task_id="blocked", requirements=["R1"], checks=[
        {"id": "C1", "requirement_ids": ["R1"], "command": "pytest gpu"}
    ])
    store.record_blocker("blocked", "C1", "missing hardware: GPU")
    _task(store, task_id="budget", requirements=["R1"], checks=[
        {"id": "C1", "requirement_ids": ["R1"], "command": "pytest"}
    ])
    store.record_budget_exhausted("budget", detail="cap reached")
    _task(store, task_id="failed", requirements=["R1"], checks=[
        {"id": "C1", "requirement_ids": ["R1"], "command": "pytest"}
    ])
    store.record_check_result("failed", "C1", exit_code=1, output="failed")

    report = store.campaign_report()
    assert report["state"] == FAILED
    assert report["exit_code"] == EXIT_CODES[FAILED]
    assert report["completed_success"] is False
    assert report["state_counts"][VERIFIED] == 1
    assert report["state_counts"][BLOCKED] == 1
    assert report["state_counts"][BUDGET_EXHAUSTED] == 1
    assert report["state_counts"][FAILED] == 1
    assert set(report["state_counts"]) == set(STATES)
    assert any(
        f["task_id"] == "failed" and f["check_id"] == "C1"
        for f in report["underlying_failures"]
    )
    stop_codes = {(s["task_id"], s["code"]) for s in report["stop_reasons"]}
    assert ("blocked", "blocked") in stop_codes
    assert ("budget", "budget_exhausted") in stop_codes
    parsed = json.loads(store.campaign_json())
    assert parsed == report
    campaign_view = client_view(report, "campaign")
    assert campaign_view["state"] == report["state"]
    assert campaign_view["exit_code"] == report["exit_code"]
    for tid, payload in report["verdicts"].items():
        for client in ("json", "cli", "tui", "gui"):
            view = client_view(payload, client)
            assert view["state"] == payload["state"]
            assert view["exit_code"] == payload["exit_code"]

    # All Verified -> campaign Verified with exit 0.
    store.record_check_result("failed", "C1", exit_code=0, output="fixed")
    _task(store, task_id="ok2", requirements=["R1"], checks=[
        {"id": "C1", "requirement_ids": ["R1"], "command": "pytest"}
    ])
    store.record_check_result("ok2", "C1", exit_code=0)
    _task(store, task_id="ok3", requirements=["R1"], checks=[
        {"id": "C1", "requirement_ids": ["R1"], "command": "pytest"}
    ])
    store.record_check_result("ok3", "C1", exit_code=0)
    _task(store, task_id="ok4", requirements=["R1"], checks=[
        {"id": "C1", "requirement_ids": ["R1"], "command": "pytest"}
    ])
    store.record_check_result("ok4", "C1", exit_code=0)
    store.record_check_result("blocked", "C1", exit_code=0)
    store.record_check_result("budget", "C1", exit_code=0)
    verified_report = store.campaign_report(["ok", "failed", "blocked", "budget", "ok2", "ok3", "ok4"])
    assert verified_report["state"] == VERIFIED
    assert verified_report["exit_code"] == 0
    assert verified_report["completed_success"] is True
    assert verified_report["stop_reasons"]  # preserved even on Verified campaign
