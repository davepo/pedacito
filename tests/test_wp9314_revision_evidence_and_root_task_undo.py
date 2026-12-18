"""WP-9314 (Slice 14C): revision-bound evidence and multi-run root-task undo.

Covers REG-093-EVID-REV (evidence bound to WorkspaceRevision with historical
attribution while stale spans are invalidated), REG-093-P09 (multi-run
root-task selective undo through checkpoints + RecoveryStore), preservation of
outside staged/unstaged edits, overlap refusal, stale checkpoint refusal, and
durable effect receipts reconciled on both sides of a process death.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, cli, recovery_store  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.loop.agent_core import Agent  # noqa: E402
from pedacito.loop.types import EvidenceStore, WorkspaceRevision  # noqa: E402
from pedacito.recovery_store import (  # noqa: E402
    EffectAmbiguousError,
    RecoveryConflictError,
    RecoveryStore,
)
from pedacito.session_store import RootTaskRecord  # noqa: E402


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(root), check=True,
                          capture_output=True, text=True, encoding="utf-8")


def _init_git(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "a@b.c")
    _git(root, "config", "user.name", "test")


# --------------------------------------------------------------------------- #
# 1. Revision-bound EvidenceStore + historical attribution
# --------------------------------------------------------------------------- #

def test_evidence_store_binds_revision_and_preserves_stale_attribution():
    store = EvidenceStore()
    rev1 = WorkspaceRevision(1, "aaaa1111", 1)
    rev2 = WorkspaceRevision(1, "bbbb2222", 2)
    rev3 = WorkspaceRevision(2, "bbbb2222", 3)

    assert store.bind_revision(rev1) == rev1
    span = store.record("app.py", 1, 2, "x = 1\ny = 2", 4)
    assert span.revision == rev1
    assert span.revision == rev1.to_dict()
    assert span.workspace_revision == rev1
    assert store.spans_for_revision(rev1) == [span]

    # record_displayed also inherits the active revision binding.
    shown = store.record_displayed(
        "app.py lines 1-2:\n 1 | x = 1\n 2 | y = 2\n", 5)
    assert shown is not None and shown.revision == rev1

    # A new revision invalidates stale active spans but preserves history.
    stale = store.invalidate_stale(rev2)
    assert len(stale) == 2
    assert store.spans == []
    assert len(store.history) == 2
    assert {s.stale for s in store.history} == {True}
    assert all(s.revision == rev1 for s in store.history)
    assert all(s.invalidated_revision == rev2 for s in store.history)
    assert all(s.stale_reason == "stale_revision" for s in store.history)
    assert store.stale_spans is store.history
    assert store.attribution_history is store.history
    assert store.history_for_file("app.py") == store.history

    # Same-revision spans survive; targeted invalidation archives only that
    # file while keeping the original attribution on both old and new spans.
    store.bind_revision(rev2)
    keep = store.record("helper.py", 1, 1, "h = 1", 1)
    store.record("app.py", 1, 1, "x = 2", 2)
    archived = store.invalidate_files(["app.py"], reason="mutation",
                                      revision=rev3)
    assert [s.file for s in archived] == ["app.py"]
    assert store.spans == [keep]
    assert archived[0].revision == rev2
    assert archived[0].invalidated_revision == rev3
    assert "app.py" in {r["file"] for r in store.attribution()}
    rev_view = store.attribution_by_revision()
    assert any(s.file == "app.py" and s.revision == rev2
               for spans in rev_view.values() for s in spans)

    # Full invalidation clears active spans but never drops historical audit.
    all_archived = store.invalidate_all(reason="rollback", revision=rev3)
    assert [s.file for s in all_archived] == ["helper.py"]
    assert store.spans == []
    assert len(store.history) == 4
    assert all(s.stale for s in store.history)
    assert "stale:mutation" in store.digest(include_history=True)
    # Per-file lookup ignores stale spans as current evidence.
    assert store.for_file("app.py") == []
    assert store.history_for_file("app.py")


def test_agent_evidence_invalidation_keeps_revision_history(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (root / "helper.py").write_text("h = 1\n", encoding="utf-8")
    idx = SimpleNamespace(root=root, generation=1)
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    agent = Agent(idx, SimpleNamespace(stats={}), cfg)
    rev1 = agent.current_workspace_revision()

    span_app = agent.evidence.record("app.py", 1, 2, "x = 1\ny = 2", 1)
    agent.record_read_span("app.py", 1, 2)
    span_helper = agent.evidence.record("helper.py", 1, 1, "h = 1", 2)
    agent.record_read_span("helper.py", 1, 1)
    assert span_app.revision == rev1 and span_helper.revision == rev1

    # Targeted invalidation prunes active spans and records why/when stale.
    agent.invalidate_files("app.py", reason="mutation")
    assert [s.file for s in agent.evidence.spans] == ["helper.py"]
    history = agent.evidence.history
    assert history and history[-1].file == "app.py"
    assert history[-1].revision == rev1
    assert history[-1].stale is True
    new_rev = agent.current_workspace_revision()
    assert new_rev.mutation_seq > rev1.mutation_seq
    assert history[-1].invalidated_revision == new_rev

    # File-hash staleness via validate_read_spans also preserves attribution.
    (root / "helper.py").write_text("h = 2\n", encoding="utf-8")
    evicted = agent.validate_read_spans()
    assert "helper.py" in evicted
    assert agent.evidence.spans == []
    assert any(s.file == "helper.py" and s.revision == rev1
               for s in agent.evidence.history)

    # Full rollback invalidation archives active spans with historical rev.
    agent.evidence.record("app.py", 1, 1, "x = 1", 1)
    rev_before_rb = agent.current_workspace_revision()
    agent.invalidate_all(reason="rollback")
    assert agent.evidence.spans == []
    assert agent.evidence.history[-1].revision == rev_before_rb
    assert agent.evidence.history[-1].stale_reason == "rollback"


# --------------------------------------------------------------------------- #
# 2. Effect receipts: acknowledged effects never replay; ambiguous reconcile
# --------------------------------------------------------------------------- #

def test_acknowledged_writes_charges_dispatches_never_replay(tmp_path):
    store = RecoveryStore(tmp_path / "recovery")
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "a.txt"

    calls = {"n": 0}

    def write_action():
        calls["n"] += 1
        data = b"written once\n"
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        return {"path": "a.txt", "sha": hashlib.sha256(data).hexdigest()}

    first = store.run_effect_once(
        "write-1", "acknowledged_write", write_action,
        intent={"root": str(ws), "path": "a.txt",
                "after_sha": hashlib.sha256(b"written once\n").hexdigest()})
    assert calls["n"] == 1 and first["reused"] is False
    second = store.run_effect_once("write-1", "write", write_action)
    assert calls["n"] == 1 and second["reused"] is True
    assert second["already_applied"] is True
    assert store.is_effect_acknowledged("write-1")
    assert store.get_effect_receipt("write-1")["path"] == "a.txt"

    # Inference charges: acknowledged receipt reused; pending is ambiguous and
    # refused before retry; an explicit reconciler can resolve it.
    charge_calls = {"n": 0}

    def charge_action():
        charge_calls["n"] += 1
        return {"charge_id": "ch-1", "cost_usd": 0.02}

    store.record_inference_charge(
        "charge-ack", {"charge_id": "ch-0", "cost_usd": 0.01})
    replay = store.run_effect_once("charge-ack", "inference_charge",
                                   charge_action)
    assert replay["reused"] is True and charge_calls["n"] == 0

    store.begin_effect("charge-pending", "inference_charge",
                       {"cost_usd": 0.02})
    rec = store.reconcile_effects(["charge-pending"])
    assert rec["ok"] is False and rec["ambiguous"] == ["charge-pending"]
    with pytest.raises(EffectAmbiguousError):
        store.run_effect_once("charge-pending", "inference_charge",
                              charge_action)
    assert charge_calls["n"] == 0
    resolved = store.reconcile_effects(
        ["charge-pending"],
        reconciler=lambda r: {"status": "applied",
                              "receipt": {"charge_id": "ch-1",
                                          "cost_usd": 0.02}})
    assert resolved["ok"] is True
    assert resolved["acknowledged"] == ["charge-pending"]

    # Worker dispatches: pending without proof is ambiguous, never re-dispatched.
    dispatch_calls = {"n": 0}

    def dispatch_action():
        dispatch_calls["n"] += 1
        return {"worker_id": "w-1", "dispatched": True}

    store.begin_effect("dispatch-1", "worker_dispatch",
                       {"worker": "worker-a"})
    with pytest.raises(EffectAmbiguousError):
        store.reconcile_before_retry(["dispatch-1"])
    with pytest.raises(EffectAmbiguousError):
        store.run_effect_once("dispatch-1", "worker_dispatch",
                              dispatch_action)
    assert dispatch_calls["n"] == 0
    # Explicit proof it never dispatched allows exactly one retry.
    store.reconcile_effects(
        ["dispatch-1"],
        reconciler=lambda r: {"status": "not_applied"})
    out = store.run_effect_once("dispatch-1", "worker_dispatch",
                                dispatch_action)
    assert dispatch_calls["n"] == 1 and out["reused"] is False
    again = store.run_effect_once("dispatch-1", "worker_dispatch",
                                  dispatch_action)
    assert dispatch_calls["n"] == 1 and again["reused"] is True

    # All three acknowledged effect classes are visible as receipts.
    acked = {r["kind"] for r in store.acknowledged_effects()}
    assert {"write", "inference_charge", "worker_dispatch"} <= acked


def test_process_death_on_both_sides_of_effect_receipt(tmp_path):
    """Real subprocess death before and after the receipt write.

    * Death AFTER the write landed but BEFORE the receipt was durable leaves a
      pending write intent; the next process reconciles it by file hash and
      does not rewrite/replay it.
    * Death AFTER the receipt was durable leaves an acknowledged effect; the
      next process reuses the receipt and never calls the action.
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    store_dir = tmp_path / "recovery"
    before = b"before\n"
    after = b"after\n"
    (ws / "a.txt").write_bytes(before)
    before_sha = recovery_store.sha256_bytes(before)
    after_sha = recovery_store.sha256_bytes(after)
    repo_root = Path(__file__).resolve().parents[1]

    # Child 1: persist intent, apply write, exit hard BEFORE receipt.
    script1 = f"""
import os, sys
sys.path.insert(0, {str(repo_root)!r})
from pedacito.recovery_store import RecoveryStore
store = RecoveryStore({str(store_dir)!r})
store.begin_effect("crash-before-receipt", "write", {{
    "root": {str(ws)!r}, "path": "a.txt",
    "before_exists": True, "before_sha": {before_sha!r},
    "after_exists": True, "after_sha": {after_sha!r},
}})
with open({str(ws / 'a.txt')!r}, "wb") as fh:
    fh.write({after!r})
    fh.flush(); os.fsync(fh.fileno())
os._exit(0)
"""
    proc1 = subprocess.run([sys.executable, "-c", script1],
                           capture_output=True, text=True, timeout=30,
                           encoding="utf-8")
    assert proc1.returncode == 0, proc1.stderr
    assert (ws / "a.txt").read_bytes() == after

    store = RecoveryStore(store_dir)
    assert store.get_effect("crash-before-receipt")["status"] == "pending"
    rec = store.reconcile_effects(["crash-before-receipt"])
    assert rec["ok"] is True
    assert rec["acknowledged"] == ["crash-before-receipt"]
    # Reconciled by the file hash: no action/rewrite is needed or replayed.
    out = store.run_effect_once(
        "crash-before-receipt", "write",
        lambda: (_ for _ in ()).throw(AssertionError("must not replay")),
        intent={"root": str(ws), "path": "a.txt",
                "after_sha": after_sha})
    assert out["reused"] is True and out["already_applied"] is True

    # Child 2: intent -> write -> durable receipt -> exit hard immediately.
    script2 = f"""
import os, sys
sys.path.insert(0, {str(repo_root)!r})
from pedacito.recovery_store import RecoveryStore
store = RecoveryStore({str(store_dir)!r})
(after_sha, before_sha) = ({after_sha!r}, {before_sha!r})
with open({str(ws / 'b.txt')!r}, "wb") as fh:
    fh.write({after!r})
store.begin_effect("crash-after-receipt", "write", {{
    "root": {str(ws)!r}, "path": "b.txt",
    "before_exists": False, "before_sha": None,
    "after_exists": True, "after_sha": after_sha,
}})
store.acknowledge_effect("crash-after-receipt", {{"applied": True}})
os._exit(0)
"""
    proc2 = subprocess.run([sys.executable, "-c", script2],
                           capture_output=True, text=True, timeout=30,
                           encoding="utf-8")
    assert proc2.returncode == 0, proc2.stderr
    assert store.is_effect_acknowledged("crash-after-receipt")
    out2 = store.run_effect_once(
        "crash-after-receipt", "write",
        lambda: (_ for _ in ()).throw(AssertionError("must not replay")),
        intent={"root": str(ws), "path": "b.txt",
                "after_sha": after_sha})
    assert out2["reused"] is True and out2["already_applied"] is True
    assert (ws / "b.txt").read_bytes() == after

    # Crash BEFORE the effect lands: pending intent, live state matches the
    # pre-effect hash -> reconciled not_applied, then applied exactly once.
    store.begin_effect("crash-before-effect", "write", {
        "root": str(ws), "path": "a.txt",
        "before_exists": True, "before_sha": after_sha,
        "after_exists": True, "after_sha": before_sha,
    })
    aborted = store.reconcile_effects(["crash-before-effect"])
    assert aborted["ok"] is True and aborted["not_applied"] == [
        "crash-before-effect"]
    retry = store.run_effect_once(
        "crash-before-effect", "write",
        lambda: (ws / "a.txt").write_bytes(before) or {"applied": True},
        intent={"root": str(ws), "path": "a.txt",
                "before_sha": after_sha, "after_sha": before_sha})
    assert retry["reused"] is False
    assert (ws / "a.txt").read_bytes() == before


# --------------------------------------------------------------------------- #
# 3. Selective rollback + staged/unstaged outside edits
# --------------------------------------------------------------------------- #

def test_selective_rollback_preserves_staged_unstaged_and_refuses_staged_overlap(
        tmp_path):
    ws = tmp_path / "proj"
    ws.mkdir()
    _init_git(ws)
    (ws / "a.py").write_text("a = 0\n", encoding="utf-8", newline="\n")
    (ws / "b.py").write_text("b = 0\n", encoding="utf-8", newline="\n")
    (ws / "c.py").write_text("c = 0\n", encoding="utf-8", newline="\n")
    _git(ws, "add", ".")
    _git(ws, "commit", "-qm", "init")

    store = RecoveryStore(ws / ".pedacito" / "recovery")
    target_sha = store.put(b"a = 0\n")
    # Agent writes a.py; outside user stages b.py and edits c.py unstaged.
    (ws / "a.py").write_text("a = agent\n", encoding="utf-8", newline="\n")
    (ws / "b.py").write_text("b = staged\n", encoding="utf-8", newline="\n")
    _git(ws, "add", "b.py")
    (ws / "c.py").write_text("c = unstaged\n", encoding="utf-8",
                             newline="\n")

    res = store.selective_rollback(
        ws, {"a.py": target_sha}, targets=["a.py"],
        expected_hashes={
            "a.py": recovery_store.sha256_bytes(b"a = agent\n")})
    assert res["ok"] is True and res["restored"] == ["a.py"]
    assert (ws / "a.py").read_text(encoding="utf-8") == "a = 0\n"
    assert (ws / "b.py").read_text(encoding="utf-8") == "b = staged\n"
    assert (ws / "c.py").read_text(encoding="utf-8") == "c = unstaged\n"
    cached = _git(ws, "show", ":b.py").stdout
    assert cached == "b = staged\n"
    assert _git(ws, "diff", "--cached", "--name-only").stdout.strip() == "b.py"
    assert _git(ws, "diff", "--name-only").stdout.strip() == "c.py"

    # Staged change overlapping the target refuses before mutating anything.
    (ws / "a.py").write_text("a = agent 2\n", encoding="utf-8",
                             newline="\n")
    _git(ws, "add", "a.py")
    with pytest.raises(RecoveryConflictError) as exc:
        store.selective_rollback(
            ws, {"a.py": target_sha}, targets=["a.py"],
            expected_hashes={
                "a.py": recovery_store.sha256_bytes(b"a = agent 2\n")})
    assert exc.value.code == "staged_overlap"
    assert exc.value.recoverable is True and exc.value.hint
    assert (ws / "a.py").read_text(encoding="utf-8") == "a = agent 2\n"
    assert _git(ws, "show", ":a.py").stdout == "a = agent 2\n"
    # Outside files are still byte-for-byte preserved.
    assert (ws / "b.py").read_text(encoding="utf-8") == "b = staged\n"
    assert (ws / "c.py").read_text(encoding="utf-8") == "c = unstaged\n"


# --------------------------------------------------------------------------- #
# 4. Multi-run root-task selective Undo
# --------------------------------------------------------------------------- #

def _setup_two_root_task_runs(root: Path, rid: str = "root-task-1"):
    root.mkdir(parents=True, exist_ok=True)
    _init_git(root)
    (root / "a.py").write_text("a = 0\n", encoding="utf-8")
    (root / "b.py").write_text("b = 0\n", encoding="utf-8")
    (root / "c.py").write_text("c = 0\n", encoding="utf-8")
    (root / "d.py").write_text("d = 0\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")

    pre1 = checkpoints.ensure_pre_run_checkpoint(
        root, "baseline before run 1", root_task_id=rid)
    (root / "a.py").write_text("a = 1\n", encoding="utf-8")
    (root / "created1.py").write_text("one\n", encoding="utf-8")
    post1 = checkpoints.create_checkpoint(
        root, "run 1", root_task_id=rid)
    pre2 = checkpoints.ensure_pre_run_checkpoint(
        root, "baseline before run 2", root_task_id=rid)
    (root / "a.py").write_text("a = 2\n", encoding="utf-8")
    (root / "d.py").write_text("d = 2\n", encoding="utf-8")
    (root / "created2.py").write_text("two\n", encoding="utf-8")
    post2 = checkpoints.create_checkpoint(
        root, "run 2", root_task_id=rid)
    return {"pre1": pre1, "pre2": pre2, "post1": post1, "post2": post2}


def test_multi_run_root_task_undo_reverts_all_runs_and_preserves_outside_edits(
        tmp_path):
    root = tmp_path / "proj"
    rid = "root-task-1"
    cps = _setup_two_root_task_runs(root, rid)

    # Root task receipts (writes/charges/dispatches) remain untouched.
    rec_store = RecoveryStore(root / ".pedacito" / "recovery")
    root_task = RootTaskRecord(
        root_task_id=rid,
        receipts=[
            {"receipt_id": "w-1", "kind": "write"},
            {"receipt_id": "ch-1", "kind": "inference_charge",
             "cost_usd": 0.25},
            {"receipt_id": "d-1", "kind": "worker_dispatch"},
        ],
        spend={"cost_usd": 0.25},
    )
    rec_store.save_root_task(root_task, rid)

    # Outside edits after the runs: staged b.py, unstaged c.py, untracked u.py.
    (root / "b.py").write_text("b = staged outside\n", encoding="utf-8")
    _git(root, "add", "b.py")
    (root / "c.py").write_text("c = unstaged outside\n", encoding="utf-8")
    (root / "u.py").write_text("untracked outside\n", encoding="utf-8")

    preview = checkpoints.undo_root_task(root, rid, dry_run=True)
    assert preview["ok"] is True and preview["dry_run"] is True
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 2\n"
    index_bytes = (root / ".git" / "index").read_bytes()

    result = checkpoints.undo_root_task(root, rid)
    assert result["ok"] is True, result
    assert result["root_task_id"] == rid
    assert result["runs"] == [cps["post1"]["id"], cps["post2"]["id"]]
    assert result["undone_to"] == cps["pre1"]["id"]
    assert result["from"] == cps["post2"]["id"]
    assert result["restored"] == ["a.py", "d.py"]
    assert result["deleted"] == ["created1.py", "created2.py"]
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 0\n"
    assert (root / "d.py").read_text(encoding="utf-8") == "d = 0\n"
    assert not (root / "created1.py").exists()
    assert not (root / "created2.py").exists()

    # Outside edits byte-for-byte, including staged/unstaged git state.
    assert (root / "b.py").read_text(encoding="utf-8") == "b = staged outside\n"
    assert (root / "c.py").read_text(encoding="utf-8") == "c = unstaged outside\n"
    assert (root / "u.py").read_text(encoding="utf-8") == "untracked outside\n"
    assert _git(root, "show", ":b.py").stdout == "b = staged outside\n"
    assert (root / ".git" / "index").read_bytes() == index_bytes
    assert "b.py" in _git(root, "diff", "--cached", "--name-only").stdout
    assert "c.py" in _git(root, "diff", "--name-only").stdout
    assert "a.py" not in _git(root, "diff", "--name-only").stdout
    assert checkpoints.head_id(root) == cps["pre1"]["id"]
    assert result["safety_id"]

    # Acknowledged root-task effects/receipts/spend were not replayed or lost.
    loaded = rec_store.load_root_task(rid)
    assert [r["receipt_id"] for r in loaded.receipts] == [
        "w-1", "ch-1", "d-1"]
    assert loaded.spend["cost_usd"] == 0.25


def test_multi_run_root_task_undo_refuses_inter_run_external_edit(tmp_path):
    root = tmp_path / "proj"
    rid = "root-inter-run-drift"
    root.mkdir(parents=True)
    _init_git(root)
    (root / "a.py").write_text("a = 0\n", encoding="utf-8")
    (root / "b.py").write_text("b = 0\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")

    pre1 = checkpoints.ensure_pre_run_checkpoint(
        root, "baseline before run 1", root_task_id=rid)
    (root / "a.py").write_text("a = 1\n", encoding="utf-8")
    post1 = checkpoints.create_checkpoint(root, "run 1", root_task_id=rid)

    # External edit between runs; Run 2 resumes without touching a.py.
    (root / "a.py").write_text("a = external\n", encoding="utf-8")
    pre2 = checkpoints.ensure_pre_run_checkpoint(
        root, "baseline before run 2", root_task_id=rid)
    assert pre2["id"] != post1["id"]
    (root / "b.py").write_text("b = 2\n", encoding="utf-8")
    checkpoints.create_checkpoint(root, "run 2", root_task_id=rid)
    assert pre1["id"] != post1["id"]

    post_head = checkpoints.head_id(root)
    before = {p.name: p.read_bytes() for p in root.iterdir()
              if p.is_file() and p.name != ".pedacito"}
    res = checkpoints.undo_root_task(root, rid)
    assert res["ok"] is False
    assert res["code"] == "overlap_conflict"
    assert res["clobber"] is True and res["recoverable"] is True
    assert "a.py" in res["conflict_paths"]
    assert res["hint"]
    assert checkpoints.head_id(root) == post_head
    assert {p.name: p.read_bytes() for p in root.iterdir()
            if p.is_file() and p.name != ".pedacito"} == before
    assert (root / "a.py").read_text(encoding="utf-8") == "a = external\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "b = 2\n"


def test_multi_run_root_task_undo_refuses_overlap_with_recoverable_explanation(
        tmp_path):
    root = tmp_path / "proj"
    rid = "root-overlap"
    _setup_two_root_task_runs(root, rid)
    post_head = checkpoints.head_id(root)
    before = {p.name: p.read_bytes() for p in root.iterdir()
              if p.is_file() and p.name != ".pedacito"}

    # Outside edit overlaps an agent-owned path.
    (root / "a.py").write_text("a = external\n", encoding="utf-8")
    drifted = {p.name: p.read_bytes() for p in root.iterdir()
               if p.is_file() and p.name != ".pedacito"}
    res = checkpoints.undo_root_task(root, rid)
    assert res["ok"] is False
    assert res["code"] == "overlap_conflict"
    assert res["clobber"] is True and res["recoverable"] is True
    assert "a.py" in res["conflict_paths"]
    assert res["hint"]
    assert checkpoints.head_id(root) == post_head
    assert {p.name: p.read_bytes() for p in root.iterdir()
            if p.is_file() and p.name != ".pedacito"} == drifted
    assert drifted != before
    assert (root / "a.py").read_text(encoding="utf-8") == "a = external\n"


def test_multi_run_root_task_undo_refuses_staged_overlap(tmp_path):
    root = tmp_path / "proj"
    rid = "root-staged"
    _setup_two_root_task_runs(root, rid)
    post_head = checkpoints.head_id(root)
    _git(root, "add", "a.py")  # staged agent edit overlaps the reversal
    res = checkpoints.undo_root_task(root, rid)
    assert res["ok"] is False and res["code"] == "staged_overlap"
    assert res["recoverable"] is True and res["hint"]
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 2\n"
    assert _git(root, "show", ":a.py").stdout == "a = 2\n"
    assert checkpoints.head_id(root) == post_head


def test_multi_run_root_task_undo_refuses_stale_damaged_checkpoint(tmp_path):
    root = tmp_path / "proj"
    rid = "root-stale"
    cps = _setup_two_root_task_runs(root, rid)
    post_head = checkpoints.head_id(root)
    before_a = (root / "a.py").read_bytes()
    # Tamper the pre-run snapshot blob for a.py.
    pre_map = checkpoints._checkpoint_snapshot_map(root, cps["pre1"]["id"])
    pre_map["a.py"].write_bytes(b"tampered snapshot\n")
    res = checkpoints.undo_root_task(root, rid)
    assert res["ok"] is False and res["code"] == "stale_checkpoint"
    assert res["stale_checkpoint"] == cps["pre1"]["id"]
    assert res["recoverable"] is True and res["hint"]
    assert (root / "a.py").read_bytes() == before_a
    assert checkpoints.head_id(root) == post_head


def test_multi_run_root_task_undo_crash_retry_reconciles_without_replay(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    rid = "root-crash"
    cps = _setup_two_root_task_runs(root, rid)
    original_ack = RecoveryStore.acknowledge_effect
    crashed = {"done": False}

    def crash_once(self, effect_id, receipt=None, **kwargs):
        if ":write:" in str(effect_id) and not crashed["done"]:
            crashed["done"] = True
            raise RuntimeError("simulated process death before receipt")
        return original_ack(self, effect_id, receipt, **kwargs)

    monkeypatch.setattr(RecoveryStore, "acknowledge_effect", crash_once)
    with pytest.raises(RuntimeError, match="simulated process death"):
        checkpoints.undo_root_task(root, rid)
    # First file landed before the crash; its effect has only a pending intent.
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 0\n"
    assert (root / "d.py").read_text(encoding="utf-8") == "d = 2\n"
    store = RecoveryStore(root / ".pedacito" / "recovery")
    assert [r["status"] for r in store.pending_effects()] == ["pending"]
    a_inode = (root / "a.py").stat().st_ino
    a_mtime = (root / "a.py").stat().st_mtime_ns

    monkeypatch.setattr(RecoveryStore, "acknowledge_effect", original_ack)
    res = checkpoints.undo_root_task(root, rid)
    assert res["ok"] is True
    assert "a.py" in res["already_applied"]  # reconciled, not rewritten
    assert res["restored"] == ["d.py"]
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 0\n"
    assert (root / "a.py").stat().st_ino == a_inode
    assert (root / "a.py").stat().st_mtime_ns == a_mtime
    assert (root / "d.py").read_text(encoding="utf-8") == "d = 0\n"
    assert checkpoints.head_id(root) == cps["pre1"]["id"]
    assert all(r["status"] == "acknowledged"
               for r in store.list_effects())


def test_cli_undo_root_task_and_recoverable_refusal(tmp_path, capsys):
    root = tmp_path / "proj"
    rid = "root-cli"
    _setup_two_root_task_runs(root, rid)
    (root / "outside.py").write_text("outside\n", encoding="utf-8")

    code = cli.main(["undo", "--root", str(root), "--root-task", rid,
                     "--dry-run"])
    assert code == 0
    err = capsys.readouterr().err
    assert "root task" in err and "outside.py" in err
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 2\n"

    code = cli.main(["undo", "--root", str(root), "--root-task", rid])
    assert code == 0
    err = capsys.readouterr().err
    assert "root task" in err and "restored a.py" in err
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 0\n"
    assert (root / "outside.py").read_text(encoding="utf-8") == "outside\n"

    # New root task run, then an overlapping outside edit -> recoverable refusal.
    checkpoints.ensure_pre_run_checkpoint(
        root, "pre", root_task_id="root-cli-2")
    (root / "a.py").write_text("a = new\n", encoding="utf-8")
    checkpoints.create_checkpoint(root, "run", root_task_id="root-cli-2")
    (root / "a.py").write_text("a = outside\n", encoding="utf-8")
    code = cli.main(["undo", "--root", str(root), "--root-task", "root-cli-2"])
    assert code == 1
    err = capsys.readouterr().err
    assert "undo refused" in err and "a.py" in err
    assert "No files were modified" in err or "retry" in err
    assert (root / "a.py").read_text(encoding="utf-8") == "a = outside\n"
