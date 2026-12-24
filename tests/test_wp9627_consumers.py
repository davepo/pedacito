"""WP-9627 consumer integration regressions.

Covers the mechanical repair of :mod:`pedacito.completion_verdict` (the unused
``by_check_id`` local removed; every journal WP status maps) and the wiring of
the six-state verdict contract into the real campaign surfaces: the shared
cockpit bridge the TUI and GUI render, CLI status/report/run JSON and exit
codes. Stale-success invalidation (including newly added files), misleading
green/skipped checks, failed/blocked/budget precedence and legitimate
recovery to Verified are exercised through the real store and CLI functions.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito.cli import dispatch  # noqa: E402
from pedacito.completion_verdict import (  # noqa: E402
    BLOCKED,
    BUDGET_EXHAUSTED,
    EXIT_CODES,
    FAILED,
    IMPLEMENTED,
    VERIFIED,
    CompletionVerdictStore,
)


def _run(capsys, argv):
    code = dispatch.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def _setup_campaign(capsys, monkeypatch, tmp_path, goal="Wire the verdict"):
    """Plan + approve one campaign in ``tmp_path`` and return its id."""
    monkeypatch.chdir(tmp_path)
    code, out, err = _run(capsys, ["campaign", "plan", goal, "--json"])
    assert code == 0, err
    campaign_id = json.loads(out)["campaign_id"]
    code, out, err = _run(capsys, ["campaign", "approve", campaign_id])
    assert code == 0, err
    return campaign_id


def _write_app(root: Path, text: str = "value = 1\n") -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "app.py").write_text(text, encoding="utf-8")


def _store_with_task(root: Path, store_path: Path, task_id: str = "WP-1",
                     *, revision: str = "rev-1", check_files=("src/app.py",)):
    _write_app(root)
    store = CompletionVerdictStore(store_path, root=root)
    store.create_task(
        task_id,
        objective="deliver feature",
        requirements=[{"id": "R1", "text": "Add the feature",
                       "mandatory": True}],
        checks=[{
            "id": "C1",
            "requirement_ids": ["R1"],
            "command": "python -m pytest tests/test_app.py -q",
            "files": list(check_files),
            "protected": True,
        }],
        revision=revision,
        changed_files=list(check_files) or ["src/app.py"],
    )
    return store


def _pass_check(store, task_id="WP-1", check_id="C1", **kw):
    store.record_check_result(
        task_id, check_id, exit_code=0, output="1 passed",
        covered_requirement_ids=["R1"], **kw)


# --------------------------------------------------------------------------- #
# legacy mapping surface (journal statuses never fabricate Verified)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("status,expected", [
    ("pending", IMPLEMENTED),
    ("running", IMPLEMENTED),
    ("gated", IMPLEMENTED),
    ("paused", IMPLEMENTED),
    ("applied", IMPLEMENTED),
    ("failed", FAILED),
    ("blocked", BLOCKED),
])
def test_legacy_wp_status_rows_never_claim_verified(status, expected):
    row = cockpit.wp_verdict_row(None, "WP-1", status)
    assert row["state"] == expected
    assert row["verified"] is False
    assert row["exit_code"] == EXIT_CODES[expected]
    assert row["evidence"] == "legacy-status"
    if expected != VERIFIED:
        assert row["exit_code"] != 0


def test_unknown_legacy_status_fails_closed_to_implemented():
    row = cockpit.wp_verdict_row(None, "WP-1", "status-from-the-future")
    assert row["state"] == IMPLEMENTED
    assert row["verified"] is False


# --------------------------------------------------------------------------- #
# store evidence: stale success, added files, skipped greens, recovery
# --------------------------------------------------------------------------- #

def test_stale_success_is_invalidated_and_recovery_verifies(tmp_path):
    store = _store_with_task(tmp_path, tmp_path / "verdict.json")
    _pass_check(store)
    row = cockpit.wp_verdict_row(store, "WP-1", "applied")
    assert row["state"] == VERIFIED
    assert row["verified"] is True
    assert row["exit_code"] == 0

    # The tracked file changes after the green receipt: the pass is stale.
    _write_app(tmp_path, "value = 2\n")
    verdict = store.evaluate("WP-1")
    assert verdict["state"] != VERIFIED
    assert verdict["verified"] is False
    row = cockpit.wp_verdict_row(store, "WP-1", "applied")
    assert row["state"] != VERIFIED
    assert row["verified"] is False

    # Legitimate recovery on the current revision verifies again.
    store.begin_revision("WP-1", "rev-2")
    _pass_check(store, revision="rev-2")
    row = cockpit.wp_verdict_row(store, "WP-1", "applied")
    assert row["state"] == VERIFIED
    assert row["verified"] is True
    assert row["revision"] == "rev-2"


def test_newly_added_file_invalidates_bound_green_check(tmp_path):
    # A whole-revision check (no declared file scope) must not stay green when
    # a newly added tracked file lands after the pass.
    _write_app(tmp_path)
    store = CompletionVerdictStore(tmp_path / "verdict.json", root=tmp_path)
    store.create_task(
        "WP-1",
        objective="deliver feature",
        requirements=[{"id": "R1", "text": "Add the feature",
                       "mandatory": True}],
        checks=[{"id": "C1", "requirement_ids": ["R1"],
                 "command": "python -m pytest -q", "files": [],
                 "protected": True}],
        revision="rev-1",
        changed_files=["src/app.py"],
    )
    _pass_check(store)
    assert store.evaluate("WP-1")["state"] == VERIFIED

    (tmp_path / "src" / "extra.py").write_text("new = 1\n", encoding="utf-8")
    store.record_file_change("WP-1", ["src/extra.py"], revision="rev-2")
    verdict = store.evaluate("WP-1")
    assert verdict["state"] != VERIFIED
    assert verdict["verified"] is False
    assert any(r["reason"] == "wrong_revision" for r in verdict["stale_receipts"])


def test_skipped_and_uncovered_green_checks_never_verify(tmp_path):
    store = _store_with_task(tmp_path, tmp_path / "verdict.json")
    store.record_check_result("WP-1", "C1", exit_code=0, output="5 passed",
                              skipped=True)
    verdict = store.evaluate("WP-1")
    assert verdict["state"] != VERIFIED
    assert verdict["verified"] is False

    # A green receipt that does not cover the requirement stays short.
    store.record_check_result("WP-1", "C1", exit_code=0, output="5 passed",
                              covered_requirement_ids=[])
    verdict = store.evaluate("WP-1")
    assert verdict["state"] != VERIFIED


def test_failed_blocked_budget_precedence(tmp_path):
    # Failed beats blocked and budget exhaustion.
    store = _store_with_task(tmp_path, tmp_path / "verdict.json")
    store.record_check_result("WP-1", "C1", exit_code=1, output="boom")
    store.record_budget_exhausted("WP-1", detail="zero paid headroom")
    verdict = store.evaluate("WP-1")
    assert verdict["state"] == FAILED
    assert verdict["exit_code"] == EXIT_CODES[FAILED]

    # Blocked beats budget exhaustion.
    store2 = _store_with_task(tmp_path, tmp_path / "verdict2.json")
    store2.record_blocker("WP-1", "C1", "missing hardware: GPU offline")
    store2.record_budget_exhausted("WP-1", detail="spend cap reached")
    verdict2 = store2.evaluate("WP-1")
    assert verdict2["state"] == BLOCKED
    assert verdict2["exit_code"] == EXIT_CODES[BLOCKED]

    # Budget exhaustion with no evidence is its own state.
    store3 = _store_with_task(tmp_path, tmp_path / "verdict3.json")
    store3.record_budget_exhausted("WP-1", detail="spend cap reached")
    verdict3 = store3.evaluate("WP-1")
    assert verdict3["state"] == BUDGET_EXHAUSTED
    assert verdict3["exit_code"] == EXIT_CODES[BUDGET_EXHAUSTED]


# --------------------------------------------------------------------------- #
# cockpit bridge: the single data source for TUI and GUI
# --------------------------------------------------------------------------- #

def test_cockpit_detail_payload_carries_campaign_verdict(tmp_path, capsys,
                                                          monkeypatch):
    cid = _setup_campaign(capsys, monkeypatch, tmp_path)
    detail = cockpit.detail_payload(tmp_path, cid)
    verdict = detail["verdict"]
    assert verdict["state"] == IMPLEMENTED
    assert verdict["verified"] is False
    assert verdict["exit_code"] == EXIT_CODES[IMPLEMENTED]
    assert verdict["evidence_tasks"] == []
    assert verdict["work_packages"][0]["wp_id"] == "WP-1"
    assert verdict["work_packages"][0]["verified"] is False

    # Store evidence for one WP flips only that row and the aggregate.
    store = cockpit.verdict_store(tmp_path, cid)
    _write_app(tmp_path)
    store.create_task(
        "WP-1", objective="deliver feature",
        requirements=[{"id": "R1", "text": "Add the feature",
                       "mandatory": True}],
        checks=[{"id": "C1", "requirement_ids": ["R1"],
                 "command": "python -m pytest -q",
                 "files": ["src/app.py"], "protected": True}],
        revision="rev-1", changed_files=["src/app.py"])
    _pass_check(store)
    detail = cockpit.detail_payload(tmp_path, cid)
    assert detail["verdict"]["state"] == VERIFIED
    assert detail["verdict"]["exit_code"] == 0
    assert detail["verdict"]["work_packages"][0]["evidence"] == "verdict-store"


# --------------------------------------------------------------------------- #
# CLI surface: status/report JSON, human output and run exit codes
# --------------------------------------------------------------------------- #

def test_cli_status_and_report_carry_verdict_json(tmp_path, capsys,
                                                   monkeypatch):
    cid = _setup_campaign(capsys, monkeypatch, tmp_path)

    code, out, err = _run(capsys, ["campaign", "status", cid, "--json"])
    assert code == 0, err
    status = json.loads(out)
    assert status["verdict"]["state"] == IMPLEMENTED
    row = status["work_packages"][0]["verdict"]
    assert row["state"] == IMPLEMENTED
    assert row["verified"] is False

    code, out, err = _run(capsys, ["campaign", "report", cid, "--json"])
    assert code == 0, err
    assert json.loads(out)["verdict"]["state"] == IMPLEMENTED

    # Human status prints the per-WP and campaign verdict lines.
    code, out, err = _run(capsys, ["campaign", "status", cid])
    assert code == 0, err
    assert "verdict=Implemented" in out
    assert "Verdict: Implemented" in out

    # Human report prints the verdict section.
    code, out, err = _run(capsys, ["campaign", "report", cid])
    assert code == 0, err
    assert "Completion verdict: Implemented" in out


def _fake_executor(monkeypatch):
    import pedacito.campaign as campaign_mod

    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            ctx.ws.write(f"{wp.wp_id}.txt", f"{wp.wp_id} applied\n")
            return {"ok": True, "summary": f"{wp.wp_id} applied",
                    "changed_files": [f"{wp.wp_id}.txt"]}
        return executor
    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", factory)


@pytest.mark.parametrize("evidence,expected", [
    ("failed", FAILED),
    ("blocked", BLOCKED),
    ("budget", BUDGET_EXHAUSTED),
    ("verified", VERIFIED),
    ("pending", IMPLEMENTED),
])
def test_cli_run_exit_code_follows_verdict_contract(tmp_path, capsys,
                                                    monkeypatch, evidence,
                                                    expected):
    cid = _setup_campaign(capsys, monkeypatch, tmp_path)
    _write_app(tmp_path)
    store = CompletionVerdictStore(
        cockpit.verdict_store_path(tmp_path, cid), root=tmp_path)
    store.create_task(
        "WP-1", objective="deliver feature",
        requirements=[{"id": "R1", "text": "Add the feature",
                       "mandatory": True}],
        checks=[{"id": "C1", "requirement_ids": ["R1"],
                 "command": "python -m pytest -q",
                 "files": ["src/app.py"], "protected": True}],
        revision="rev-1", changed_files=["src/app.py"])
    if evidence == "failed":
        store.record_check_result("WP-1", "C1", exit_code=1, output="boom")
    elif evidence == "blocked":
        store.record_blocker("WP-1", "C1", "missing hardware: GPU offline")
    elif evidence == "budget":
        store.record_budget_exhausted("WP-1", detail="spend cap reached")
    elif evidence == "verified":
        _pass_check(store)
    # "pending" leaves the task registered with no results at all.

    _fake_executor(monkeypatch)
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    payload = json.loads(out)
    # WP-9627 Repair 1: summary.ok aligns with the canonical verdict; only
    # authoritative Verified reports ok/completed success.
    assert payload["ok"] is (expected == VERIFIED)
    assert payload["verdict"]["state"] == expected
    assert code == EXIT_CODES[expected]
    if expected == VERIFIED:
        assert code == 0  # only Verified reports completed success


def test_cli_run_without_tests_does_not_fabricate_success(tmp_path, capsys,
                                                          monkeypatch):
    """WP-9627 Repair 1: a real run always populates the verdict store; an
    executor success with no observed acceptance check is Implemented (exit 3),
    never a fabricated Verified/exit 0."""
    cid = _setup_campaign(capsys, monkeypatch, tmp_path)
    _fake_executor(monkeypatch)
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[IMPLEMENTED], err
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"]["evidence_tasks"] == ["WP-1"]
    assert payload["verdict"]["state"] == IMPLEMENTED
    assert payload["verdict"]["verified"] is False
