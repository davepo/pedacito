"""WP-9627 Repair 1: fail-closed corrupt stores, real campaign verdict
integration, legacy-status non-fabrication, canonical CLI exits/budget,
Windows/POSIX locking and preserved failure/stop-reason detail.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pedacito.campaign as campaign_mod  # noqa: E402
import pedacito.completion_verdict as cv  # noqa: E402
from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito.campaign_journal import load_campaign_journal  # noqa: E402
from pedacito.cli import dispatch  # noqa: E402
from pedacito.completion_verdict import (  # noqa: E402
    BLOCKED,
    BUDGET_EXHAUSTED,
    EXIT_CODES,
    FAILED,
    IMPLEMENTED,
    VERIFIED,
    CompletionVerdictError,
    CompletionVerdictStore,
)


def _run(capsys, argv):
    code = dispatch.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def _plan_approve(capsys, monkeypatch, tmp_path, *,
                  work_packages=None, goal="Repair verification"):
    monkeypatch.chdir(tmp_path)
    if work_packages is None:
        code, out, err = _run(capsys, ["campaign", "plan", goal, "--json"])
    else:
        spec = tmp_path / "spec.json"
        spec.write_text(json.dumps({
            "goal": goal, "work_packages": work_packages}), encoding="utf-8")
        code, out, err = _run(
            capsys, ["campaign", "plan", "--spec", str(spec), "--json"])
    assert code == 0, err
    cid = json.loads(out)["campaign_id"]
    code, out, err = _run(capsys, ["campaign", "approve", cid])
    assert code == 0, err
    return cid


def _write_file(root: Path, rel: str, text: str = "x = 1\n") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _fake_executor(monkeypatch, files=("src/app.py",)):
    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            rel = files[0] if len(files) == 1 else f"{wp.wp_id}.txt"
            ctx.ws.write(rel, f"# {wp.wp_id}\nvalue = 1\n")
            return {"ok": True, "summary": f"{wp.wp_id} applied",
                    "changed_files": [rel]}
        return executor
    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", factory)


def _passing_spec(tmp_path: Path, *, target: str = "generated.txt",
                  command: str | None = None):
    cmd = command or (
        "python -c \"import pathlib; raise SystemExit("
        f"0 if pathlib.Path('{target}').is_file() else 1)\"")
    return [{
        "wp_id": "WP-1",
        "title": "Deliver the feature",
        "target_files": [target],
        "test_command": cmd,
    }]


def _task(store, task_id="WP-1", *, checks=None, changed_files=("src/app.py",)):
    checks = checks or [{
        "id": "C1", "requirement_ids": ["R1"],
        "command": "python -m pytest -q", "files": ["src/app.py"],
        "protected": True,
    }]
    store.create_task(
        task_id,
        objective="deliver feature",
        requirements=[{"id": "R1", "text": "Deliver the feature",
                       "mandatory": True}],
        checks=checks,
        revision="rev-1",
        changed_files=list(changed_files),
    )


# --------------------------------------------------------------------------- #
# 1. corrupt / symlink verdict store fails closed across surfaces
# --------------------------------------------------------------------------- #

def test_corrupt_store_fails_closed_in_cockpit_and_cli(tmp_path, capsys,
                                                       monkeypatch):
    cid = _plan_approve(capsys, monkeypatch, tmp_path)
    store_path = cockpit.verdict_store_path(tmp_path, cid)
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text("{corrupt json", encoding="utf-8")

    detail = cockpit.detail_payload(tmp_path, cid)
    verdict = detail["verdict"]
    assert verdict["state"] == FAILED
    assert verdict["exit_code"] == EXIT_CODES[FAILED]
    assert verdict["verified"] is False
    assert verdict["completed_success"] is False
    assert "store_error" in verdict and "corrupt" in verdict["store_error"].lower()
    assert verdict["work_packages"][0]["state"] == FAILED
    assert verdict["work_packages"][0]["evidence"] == "verdict-store-error"
    assert "corrupt" in " ".join(verdict["reasons"]).lower()

    code, out, err = _run(capsys, ["campaign", "status", cid, "--json"])
    assert code == EXIT_CODES[FAILED]
    status = json.loads(out)
    assert status["verdict"]["state"] == FAILED
    assert status["verdict"]["store_error"]

    code, out, err = _run(capsys, ["campaign", "report", cid, "--json"])
    assert code == EXIT_CODES[FAILED]
    assert json.loads(out)["verdict"]["state"] == FAILED

    called = {"n": 0}

    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            called["n"] += 1
            return {"ok": False, "error": "must not run"}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", factory)
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[FAILED]
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"]["state"] == FAILED
    assert payload["verdict"]["store_error"]
    assert called["n"] == 0  # fail closed before touching the project
    assert store_path.read_text(encoding="utf-8") == "{corrupt json"

    code, out, err = _run(capsys, ["campaign", "resume", cid, "--json"])
    assert code == EXIT_CODES[FAILED]
    resume = json.loads(out)
    assert resume["ok"] is False
    assert resume["verdict"]["state"] == FAILED
    assert resume["verdict"]["store_error"]


def test_symlink_store_fails_closed_without_following(tmp_path, capsys,
                                                      monkeypatch):
    cid = _plan_approve(capsys, monkeypatch, tmp_path)
    store_path = cockpit.verdict_store_path(tmp_path, cid)
    store_path.parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("SENTINEL", encoding="utf-8")
    os.symlink(str(victim), str(store_path))

    detail = cockpit.detail_payload(tmp_path, cid)
    assert detail["verdict"]["state"] == FAILED
    assert detail["verdict"]["exit_code"] == EXIT_CODES[FAILED]
    assert "symlink" in detail["verdict"]["store_error"].lower()
    assert victim.read_text(encoding="utf-8") == "SENTINEL"

    code, out, err = _run(capsys, ["campaign", "status", cid, "--json"])
    assert code == EXIT_CODES[FAILED]
    assert json.loads(out)["verdict"]["state"] == FAILED
    assert victim.read_text(encoding="utf-8") == "SENTINEL"


# --------------------------------------------------------------------------- #
# 2. real campaign run -> authoritative evidence + new-file invalidation
# --------------------------------------------------------------------------- #

def test_real_campaign_run_populates_store_and_new_file_invalidates(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(capsys, monkeypatch, tmp_path,
                        work_packages=_passing_spec(tmp_path,
                                                    target="generated.txt"))
    _fake_executor(monkeypatch, files=("generated.txt",))
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == 0, err
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["verdict"]["state"] == VERIFIED
    assert payload["verdict"]["verified"] is True
    assert payload["verdict"]["evidence_tasks"] == ["WP-1"]
    # Real run populated the store with observed check result + file change.
    store = cockpit.verdict_store(tmp_path, cid)
    verdict = store.evaluate("WP-1")
    assert verdict["state"] == VERIFIED
    assert verdict["changed_files"] == ["generated.txt"]
    assert verdict["command_results"][-1]["status"] == "passed"
    journal = load_campaign_journal(tmp_path, cid)
    assert journal.status == "completed"

    # A newly added file on disk (without record_file_change) invalidates the
    # whole-revision pass, and CLI status reports non-verified/nonzero.
    _write_file(tmp_path, "src/new_untracked.py")
    verdict = store.evaluate("WP-1")
    assert verdict["state"] != VERIFIED
    assert "new_file_after_pass" in {
        r.get("reason") for r in verdict["command_results"][-1:]
    } or any(
        inv.get("reason") == "new_file_after_pass"
        for inv in verdict.get("stale_receipts", []) + [{
            "reason": r.get("invalidated_reason", "")
            for r in verdict["command_results"]}]
    ) or any(
        c["status"] == "invalidated"
        for c in verdict["checks"])
    code, out, err = _run(capsys, ["campaign", "status", cid, "--json"])
    status = json.loads(out)
    assert status["verdict"]["state"] != VERIFIED
    assert status["verdict"]["verified"] is False
    assert status["verdict"]["exit_code"] != 0


def test_real_run_failed_check_sets_failed_exit_and_noncompleted_journal(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(
        capsys, monkeypatch, tmp_path,
        work_packages=_passing_spec(
            tmp_path, target="generated.txt",
            command="python -c \"raise SystemExit(1)\""))
    _fake_executor(monkeypatch, files=("generated.txt",))
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == EXIT_CODES[FAILED]
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"]["state"] == FAILED
    assert payload["verdict"]["verified"] is False
    journal = load_campaign_journal(tmp_path, cid)
    assert journal.status == "failed"
    assert journal.wp_records["WP-1"]["status"] == "failed"


# --------------------------------------------------------------------------- #
# 3. legacy verified status cannot fabricate campaign Verified
# --------------------------------------------------------------------------- #

def test_legacy_verified_status_never_yields_campaign_verified(tmp_path,
                                                               capsys,
                                                               monkeypatch):
    cid = _plan_approve(capsys, monkeypatch, tmp_path)
    journal = load_campaign_journal(tmp_path, cid)
    journal.wp_records["WP-1"]["status"] = "verified"
    journal.status = "completed"
    journal.save()

    payload = cockpit.campaign_verdict_payload(tmp_path, cid)
    assert payload["state"] != VERIFIED
    assert payload["verified"] is False
    assert payload["completed_success"] is False
    assert payload["exit_code"] != 0
    row = payload["work_packages"][0]
    assert row["state"] == IMPLEMENTED  # downgraded at the bridge
    assert row["verified"] is False
    assert row["exit_code"] == EXIT_CODES[IMPLEMENTED]
    assert row["evidence"] == "legacy-status"
    assert payload["evidence_tasks"] == []
    # Library legacy mapping API remains backward compatible.
    assert cv.map_legacy_status("verified") == VERIFIED

    # Direct row bridge also never exits 0 for legacy verified.
    row2 = cockpit.wp_verdict_row(None, "WP-1", "verified")
    assert row2["state"] != VERIFIED
    assert row2["exit_code"] != 0
    assert row2["verified"] is False


# --------------------------------------------------------------------------- #
# 4. canonical exits, journal budget and precedence
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("setup,expected_state,expected_exit", [
    ("blocked", BLOCKED, EXIT_CODES[BLOCKED]),
    ("budget", BUDGET_EXHAUSTED, EXIT_CODES[BUDGET_EXHAUSTED]),
    ("failed_budget", FAILED, EXIT_CODES[FAILED]),
    ("blocked_budget", BLOCKED, EXIT_CODES[BLOCKED]),
])
def test_cli_canonical_exit_codes_and_precedence(tmp_path, capsys,
                                                 monkeypatch, setup,
                                                 expected_state,
                                                 expected_exit):
    cid = _plan_approve(capsys, monkeypatch, tmp_path)
    store = cockpit.verdict_store(tmp_path, cid)
    _write_file(tmp_path, "src/app.py")
    _task(store)
    if setup == "blocked":
        store.record_blocker("WP-1", "C1", "missing hardware: GPU offline")
    elif setup == "budget":
        store.record_budget_exhausted("WP-1", detail="zero paid headroom")
    elif setup == "failed_budget":
        store.record_check_result("WP-1", "C1", exit_code=1, output="boom")
        store.record_budget_exhausted("WP-1", detail="zero paid headroom")
    else:
        store.record_blocker("WP-1", "C1", "missing hardware: GPU offline")
        store.record_budget_exhausted("WP-1", detail="zero paid headroom")

    # Journal budget exhaustion is reflected even alongside store state.
    journal = load_campaign_journal(tmp_path, cid)
    journal.ledger.max_cost = 1.0
    journal.ledger.cost_usd = 1.0
    journal.save()

    payload = cockpit.campaign_verdict_payload(tmp_path, cid)
    assert payload["state"] == expected_state
    assert payload["exit_code"] == expected_exit
    assert payload["verified"] is False
    assert any(s.get("code") == "budget_exhausted"
               for s in payload["stop_reasons"])

    _fake_executor(monkeypatch)
    # Use pre-run journal budget early path: canonical exit, never hardcoded 1.
    code, out, err = _run(capsys, ["campaign", "run", cid, "--json"])
    assert code == expected_exit
    if out.strip():
        run_payload = json.loads(out)
        assert run_payload["verdict"]["state"] == expected_state
        assert run_payload["verdict"]["exit_code"] == expected_exit
    journal2 = load_campaign_journal(tmp_path, cid)
    assert journal2.status != "completed"


def test_completed_journal_with_exhausted_budget_reports_budget_exhausted(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(capsys, monkeypatch, tmp_path)
    store = cockpit.verdict_store(tmp_path, cid)
    _write_file(tmp_path, "src/app.py")
    _task(store)
    store.record_check_result("WP-1", "C1", exit_code=0, output="1 passed",
                              covered_requirement_ids=["R1"])
    journal = load_campaign_journal(tmp_path, cid)
    journal.status = "completed"
    journal.ledger.max_minutes = 1.0
    journal.ledger.elapsed_seconds = 120.0
    journal.save()
    payload = cockpit.campaign_verdict_payload(tmp_path, cid)
    assert payload["state"] == BUDGET_EXHAUSTED
    assert payload["exit_code"] == EXIT_CODES[BUDGET_EXHAUSTED]
    assert payload["budget_exceeded"] is True
    assert any(s.get("code") == "budget_exhausted"
               for s in payload["stop_reasons"])


# --------------------------------------------------------------------------- #
# 5. locking / concurrency (POSIX process lock + Windows msvcrt contract)
# --------------------------------------------------------------------------- #

def test_windows_lock_contract_uses_msvcrt_seek_lock_unlock(tmp_path,
                                                            monkeypatch):
    class FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 0

        def __init__(self):
            self.calls = []
            self.busy_once = True

        def locking(self, fd, mode, nbytes):
            pos = os.lseek(fd, 0, os.SEEK_CUR)
            self.calls.append((mode, nbytes, pos))
            if mode == self.LK_NBLCK and self.busy_once:
                self.busy_once = False
                raise OSError("held by another process")
            return None

    fake = FakeMsvcrt()
    monkeypatch.setattr(cv, "_WINDOWS", True)
    monkeypatch.setattr(cv, "msvcrt", fake)
    monkeypatch.setattr(cv.time, "sleep", lambda _s: None)
    store_path = tmp_path / "store.json"
    store = CompletionVerdictStore(store_path, root=tmp_path)
    _task(store, changed_files=("src/app.py",))
    store.record_check_result("WP-1", "C1", exit_code=0, output="ok")
    assert ("LOCK", fake.LK_NBLCK) and any(
        mode == fake.LK_NBLCK and n == 1 and pos == 0
        for mode, n, pos in fake.calls)
    assert any(mode == fake.LK_UNLCK and n == 1 and pos == 0
               for mode, n, pos in fake.calls)
    lock_path = store_path.with_name(store_path.name + ".lock")
    assert lock_path.stat().st_size >= 1
    assert store.evaluate("WP-1")["state"] == VERIFIED


def test_windows_atomic_replace_retries_permission_error(tmp_path,
                                                         monkeypatch):
    target = tmp_path / "store.json"
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("transient sharing violation")
        return real_replace(src, dst)

    monkeypatch.setattr(cv, "_WINDOWS", True)
    monkeypatch.setattr(cv.os, "replace", flaky_replace)
    monkeypatch.setattr(cv.time, "sleep", lambda _s: None)
    cv._atomic_write_text(target, "hello\n")
    assert calls["n"] == 2
    assert target.read_text(encoding="utf-8") == "hello\n"


def test_windows_lock_without_msvcrt_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(cv, "_WINDOWS", True)
    monkeypatch.setattr(cv, "msvcrt", None)
    with pytest.raises(CompletionVerdictError):
        CompletionVerdictStore(tmp_path / "store.json", root=tmp_path)


def test_cross_process_mutations_do_not_lose_updates(tmp_path):
    store_path = tmp_path / "proc_store.json"
    script = (
        "import sys\n"
        "from pedacito.completion_verdict import CompletionVerdictStore\n"
        "path, worker = sys.argv[1], sys.argv[2]\n"
        "store = CompletionVerdictStore(path)\n"
        "for i in range(15):\n"
        "    store.create_task(f'{worker}-{i}', requirements=['r'],\n"
        "        checks=[{'id': 'C1', 'requirement_ids': ['R1'],"
        " 'command': 'true'}])\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(store_path), f"w{n}"],
            cwd=str(REPO_ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8")
        for n in range(2)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, (out, err)
    reopened = CompletionVerdictStore(store_path)
    tasks = set(reopened.list_tasks())
    assert tasks == {f"w{n}-{i}" for n in range(2) for i in range(15)}


# --------------------------------------------------------------------------- #
# 6. underlying_failures / stop_reasons preserved; evidence filtering
# --------------------------------------------------------------------------- #

def test_failures_and_stop_reasons_preserved_in_rows_and_payload(
        tmp_path, capsys, monkeypatch):
    cid = _plan_approve(capsys, monkeypatch, tmp_path)
    store = cockpit.verdict_store(tmp_path, cid)
    _write_file(tmp_path, "src/app.py")
    _task(store)
    store.record_check_result("WP-1", "C1", exit_code=1, output="boom")
    store.mark_requirement_unmet("WP-1", "R1", "unmet acceptance")
    store.record_budget_exhausted("WP-1", detail="zero paid headroom")
    store.record_stop("WP-1", "interruption", "worker stopped")
    # Unrelated task in the same store must not leak into campaign evidence.
    store.create_task("OTHER-TASK", requirements=["x"],
                      checks=[{"id": "C1", "requirement_ids": ["R1"],
                               "command": "true"}])

    payload = cockpit.campaign_verdict_payload(tmp_path, cid)
    assert payload["evidence_tasks"] == ["WP-1"]
    assert payload["state"] == FAILED
    row = payload["work_packages"][0]
    assert row["underlying_failures"]
    assert any(f.get("kind") == "check" for f in row["underlying_failures"])
    assert any(f.get("kind") == "requirement"
               for f in row["underlying_failures"])
    assert {s.get("code") for s in row["stop_reasons"]} >= {
        "budget_exhausted", "interruption"}
    # Top-level aggregates preserve the same detail tagged with wp_id.
    assert any(f.get("wp_id") == "WP-1" and f.get("kind") == "check"
               for f in payload["underlying_failures"])
    assert any(f.get("wp_id") == "WP-1" and f.get("kind") == "requirement"
               for f in payload["underlying_failures"])
    assert {s.get("code") for s in payload["stop_reasons"]} >= {
        "budget_exhausted", "interruption"}
    assert all(s.get("wp_id") == "WP-1" for s in payload["stop_reasons"])

    legacy = cockpit.wp_verdict_row(None, "WP-1", "failed")
    assert "underlying_failures" in legacy and "stop_reasons" in legacy


def test_begin_revision_revert_detects_newly_added_file(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    _write_file(root, "src/app.py")
    store = cv.CompletionVerdictStore(tmp_path / "revert.json", root=root)
    _task(store, checks=[{
        "id": "C1", "requirement_ids": ["R1"],
        "command": "pytest", "files": [],
    }], changed_files=())
    store.record_check_result("WP-1", "C1", exit_code=0, output="ok")
    assert store.evaluate("WP-1")["state"] == VERIFIED
    store.begin_revision("WP-1", "rev-2")
    _write_file(root, "src/added_later.py")
    # Reverting to the older green revision must not reactivate it blindly.
    store.begin_revision("WP-1", "rev-1")
    verdict = store.evaluate("WP-1")
    assert verdict["state"] != VERIFIED
    assert verdict["verified"] is False
    assert any(c["status"] == "invalidated" for c in verdict["checks"])
