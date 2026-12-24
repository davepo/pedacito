"""WP-9103 Task 3C: cancelled-run Undo safety, diff-review backend safety,
Reset-project plan ownership, atomic plan saves, and git staged-tree binding.

Covers the observable behaviors the task requires:

* a cancelled run's partial edits are reverted by ``/undo`` to the run's
  ``pre`` baseline -- never to the *previous* completed run -- with no false
  clobber error, and ``--force`` never jumps over ``head`` to
  ``head["parent_id"]``;
* review writer failure restores the staged diffs, ``on_discard()`` runs on
  timeout/cancel, a deletion-only sign-off is accepted (W029), concurrent
  decisions apply once and report ``already_resolved`` (W028), and
  ``dedupe_review_diffs`` renumbers hunks contiguously while preserving
  ``after_text``;
* Reset Project preserves a tracked handwritten ``PLAN.md`` byte-for-byte and
  the dry-run preview matches the real reset (W021);
* a stale plan Save is rejected with ``409`` retaining both versions (W022);
* a git commit rejects a stale staged-tree after a collaborator stages more
  files (W030).
"""
from __future__ import annotations

import hashlib
import http.client
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace


from pedacito import checkpoints, review

from test_gui import gui  # noqa: F401  (shared GUI server fixture)


def _w(root: Path, rel: str, text: str = "x = 1\n") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL)
    return (proc.stdout or "").strip()


# ---------------------------------------------------------------------------
# checkpoints: cancelled-run Undo + --force safety
# ---------------------------------------------------------------------------

def test_record_cancelled_checkpoint_is_noop_without_drift(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "a.txt", "one\n")
    cp = checkpoints.create_checkpoint(root, "pre")
    # Nothing changed since the head -> no partial-edit checkpoint to record.
    assert checkpoints.record_cancelled_checkpoint(root, "cancelled") is None
    assert checkpoints.head_id(root) == cp["id"]


def test_undo_cancelled_run_reverts_only_partial_edits(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "a.txt", "v1\n")
    checkpoints.create_checkpoint(root, "run A pre")
    _w(root, "a.txt", "v2\n")
    checkpoints.create_checkpoint(root, "run A")          # completed run A
    pre_B = checkpoints.ensure_pre_run_checkpoint(
        root, "baseline before B", wal_id="wal-B")
    assert pre_B.get("pre_run") is True
    # Run B writes partial edits, then is interrupted.
    _w(root, "a.txt", "v2-partial\n")
    _w(root, "new.txt", "created\n")
    cancelled = checkpoints.record_cancelled_checkpoint(
        root, "cancelled run B", wal_id="wal-B")
    assert cancelled is not None and cancelled["mode"] == "cancelled"
    assert cancelled["parent_id"] == pre_B["id"]

    res = checkpoints.undo_last_run(root)
    assert res["ok"] is True
    assert res["undone_to"] == pre_B["id"]
    assert (root / "a.txt").read_text(encoding="utf-8") == "v2\n"  # run A kept
    assert not (root / "new.txt").exists()


def test_undo_pre_run_head_reverts_partial_edits_without_clobber(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "a.txt", "v1\n")
    checkpoints.create_checkpoint(root, "pre")
    _w(root, "a.txt", "v2\n")
    checkpoints.create_checkpoint(root, "run")
    pre_B = checkpoints.ensure_pre_run_checkpoint(
        root, "baseline before B", wal_id="wal-B")
    _w(root, "c.txt", "partial\n")
    # No force, no cancelled checkpoint: the pre-run head must still revert the
    # partial edit to itself (not refuse with a false clobber error).
    res = checkpoints.undo_last_run(root)
    assert res["ok"] is True
    assert res["undone_to"] == pre_B["id"]
    assert not (root / "c.txt").exists()


def test_undo_force_does_not_destroy_previous_completed_run(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _w(root, "a.txt", "v1\n")
    checkpoints.create_checkpoint(root, "run A pre")
    _w(root, "a.txt", "v2\n")
    checkpoints.create_checkpoint(root, "run A")          # completed run A
    pre_B = checkpoints.ensure_pre_run_checkpoint(
        root, "baseline before B", wal_id="wal-B")
    assert pre_B.get("pre_run") is True
    # Run B is interrupted after writing; no cancelled checkpoint was recorded.
    _w(root, "c.txt", "partial\n")
    # --force must revert the partial edit to pre_B, never to pre_B's parent
    # (run A's completed state).
    res = checkpoints.undo_last_run(root, force=True)
    assert res["ok"] is True
    assert res["undone_to"] == pre_B["id"]
    assert (root / "a.txt").read_text(encoding="utf-8") == "v2\n"  # run A kept
    assert not (root / "c.txt").exists()


# ---------------------------------------------------------------------------
# review: writer-failure rollback, W029 deletions, dedupe, W028 concurrency,
# on_discard on timeout/cancel, already_resolved flag
# ---------------------------------------------------------------------------

def test_apply_hunk_selection_marks_deletion_only_writable():
    from pedacito.review import FileDiff, apply_hunk_selection
    d = FileDiff("gone.txt", [], 1, 0, "sha", "", "delete", deleted=True)
    ok, detail = apply_hunk_selection([d], {})
    assert ok is True, detail
    assert d.deleted is True and d.hunk_selection is None


def test_dedupe_review_diffs_renumbers_hunks_and_preserves_after_text():
    from pedacito.review import FileDiff, Hunk, dedupe_review_diffs
    d1 = FileDiff("a.py", [], 1, 0, "sha", "after1\n", "m",
                  hunks=[Hunk(0, 1, 1, 1, 1, 1, 0)])
    d2 = FileDiff("./a.py", [], 1, 0, "sha", "after2\n", "m",
                  hunks=[Hunk(0, 2, 1, 2, 1, 1, 0),
                         Hunk(0, 3, 1, 3, 1, 1, 0)])
    out, errors = dedupe_review_diffs([d1, d2])
    assert not errors
    assert len(out) == 1
    assert [h.index for h in out[0].hunks] == [0, 1, 2]
    assert out[0].after_text == "after1\n"          # first diff wins


def test_review_queue_decide_restores_diffs_on_writer_failure():
    from pedacito.review import FileDiff, Hunk, ReviewQueue
    q = ReviewQueue("ses-test")
    calls = []

    def writer():
        calls.append(1)
        return False, "write failed"

    d = FileDiff("a.py", [], 1, 0, "sha", "final\n", "m",
                 hunks=[Hunk(0, 1, 1, 1, 1, 1, 0)], before_text="orig\n")
    staged = q.stage(task="t", diffs=[d], writer=writer, partial_ok=True)
    orig_after, orig_sel = d.after_text, getattr(d, "hunk_selection", None)
    ok, detail = q.decide(staged.review_id, "apply",
                          accepted_hunks={"a.py": [0]})
    assert not ok and "write failed" in detail
    assert staged.outcome == ""                    # still retryable
    assert staged.diffs == [d]
    assert d.after_text == orig_after
    assert getattr(d, "hunk_selection", None) == orig_sel


def test_review_queue_decide_applies_once_when_concurrent():
    from pedacito.review import FileDiff, ReviewQueue
    q = ReviewQueue("ses-test")
    calls = []
    entered = threading.Event()
    release = threading.Event()

    def writer():
        calls.append(1)
        entered.set()
        release.wait(5)
        return True, "ok"

    d = FileDiff("a.py", [], 1, 0, "sha", "x\n", "m")
    staged = q.stage(task="t", diffs=[d], writer=writer, partial_ok=True)
    results = {}

    def apply(name):
        results[name] = q.decide(staged.review_id, "apply")

    t1 = threading.Thread(target=apply, args=("a",))
    t1.start()
    assert entered.wait(5)
    t2 = threading.Thread(target=apply, args=("b",))
    t2.start()
    release.set()
    t1.join(5)
    t2.join(5)

    assert calls == [1]                            # applied exactly once
    assert results["a"][0] is True
    assert results["b"][0] is False
    assert "already" in results["b"][1]
    assert staged.outcome == "applied"


def test_run_invokes_on_discard_on_timeout(monkeypatch):
    monkeypatch.setattr(review, "RUNNER", None)
    calls = []

    def on_discard():
        calls.append(1)

    outcome = review.run("<html></html>", "tok", lambda: (True, "ok"),
                         open_browser=False, timeout=0.2,
                         on_discard=on_discard)
    assert outcome[0] == "timeout"
    assert calls == [1]


def test_handler_reports_already_resolved_on_second_apply():
    from pedacito.local_server import LocalHTTPServer
    srv = LocalHTTPServer(("127.0.0.1", 0), review._Handler)
    srv.page = "<html></html>"
    srv.nonce = "tok"
    srv.writer = lambda: (True, "ok")
    srv.on_discard = None
    srv.lock = threading.Lock()
    srv.done = threading.Event()
    srv.outcome = ("timeout", "")
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        port = srv.server_address[1]

        def post(body):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/apply", json.dumps(body),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, json.loads(data or b"{}")

        status, _ = post({"nonce": "tok"})
        assert status == 200
        status, body = post({"nonce": "tok"})
        assert status == 409
        assert body.get("already_resolved") is True
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


# ---------------------------------------------------------------------------
# W021: Reset Project preserves a tracked handwritten PLAN.md
# ---------------------------------------------------------------------------

def test_w021_reset_preserves_tracked_handwritten_plan(gui):  # noqa: F811
    from pedacito import workspace
    from pedacito.gui import core
    root = gui.tmp / "proj"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    plan_text = "# Our Plan\n\nA handwritten roadmap with prose and notes.\n"
    (root / "PLAN.md").write_text(plan_text, encoding="utf-8")
    _git(root, "add", "PLAN.md")
    _git(root, "commit", "-qm", "plan")
    (root / "index.html").write_text("<html></html>", encoding="utf-8")

    core.STATE.root = root
    core.STATE.cfg = SimpleNamespace(auto_plan_file="PLAN.md")
    state = workspace.state_dir(root)
    state.mkdir(parents=True, exist_ok=True)
    (state / "memory.md").write_text("# memory\n", encoding="utf-8")

    status, preview = gui.post("/api/project/reset", {"dry_run": True})
    assert status == 200 and preview["ok"], preview
    assert preview["plan_removed"] is False
    assert (root / "PLAN.md").read_text(encoding="utf-8") == plan_text

    status, done = gui.post("/api/project/reset", {})
    assert status == 200 and done["ok"], done
    assert done["plan_removed"] is False
    # Byte-for-byte: the tracked handwritten plan survives the reset.
    assert (root / "PLAN.md").read_text(encoding="utf-8") == plan_text
    # Runtime state was still reset.
    assert not (state / "memory.md").exists()


def test_w021_reset_removes_untracked_generated_plan(gui):  # noqa: F811
    from pedacito import workspace
    from pedacito.gui import core
    root = gui.tmp / "proj"
    root.mkdir()
    (root / "PLAN.md").write_text("# Plan\n\nGoal: build it\n\n- [ ] task\n",
                                  encoding="utf-8")
    (root / "index.html").write_text("<html></html>", encoding="utf-8")
    core.STATE.root = root
    core.STATE.cfg = SimpleNamespace(auto_plan_file="PLAN.md")
    state = workspace.state_dir(root)
    state.mkdir(parents=True, exist_ok=True)

    status, done = gui.post("/api/project/reset", {})
    assert status == 200 and done["ok"], done
    assert done["plan_removed"] is True
    assert not (root / "PLAN.md").exists()


# ---------------------------------------------------------------------------
# W022: atomic plan save with version / ownership check
# ---------------------------------------------------------------------------

def _plan_token(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_w022_plan_save_rejects_stale_version(gui):  # noqa: F811
    from pedacito.gui import core
    root = gui.tmp / "proj"
    root.mkdir()
    (root / "PLAN.md").write_text("v1\n", encoding="utf-8", newline="\n")
    core.STATE.root = root
    core.STATE.cfg = SimpleNamespace(auto_plan_file="PLAN.md")
    core.STATE.plan_path = root / "PLAN.md"
    core.STATE.job = None

    # Save with the token of the loaded content: succeeds and returns the new
    # version token.
    status, body = gui.post("/api/plan", {
        "text": "v2\n", "version": _plan_token("v1\n")})
    assert status == 200 and body["ok"], body
    assert body["version"] == _plan_token("v2\n")
    assert (root / "PLAN.md").read_text(encoding="utf-8") == "v2\n"

    # Save again with the STALE token: 409 retaining both versions.
    status, body = gui.post("/api/plan", {
        "text": "v3\n", "version": _plan_token("v1\n")})
    assert status == 409
    assert body.get("stale") is True
    assert body["current_version"] == _plan_token("v2\n")
    assert body["current_text"] == "v2\n"
    assert body["submitted_text"] == "v3\n"
    # Nothing was written by the refused save.
    assert (root / "PLAN.md").read_text(encoding="utf-8") == "v2\n"


def test_w022_plan_payload_returns_version(gui):  # noqa: F811
    """GET /api/plan (plan_payload) returns the exact SHA-256 content `version`
    token, so the plan editor can send it back on Save to detect staleness."""
    from pedacito.gui import core
    root = gui.tmp / "proj"
    root.mkdir()
    plan_text = "# Plan\n\nGoal: build it\n\n- [ ] task\n"
    (root / "PLAN.md").write_text(plan_text, encoding="utf-8", newline="\n")
    core.STATE.root = root
    core.STATE.cfg = SimpleNamespace(auto_plan_file="PLAN.md")
    core.STATE.plan_path = root / "PLAN.md"
    core.STATE.job = None

    status, body = gui.get("/api/plan")
    assert status == 200 and body["exists"], body
    assert body["version"] == _plan_token(plan_text)


# ---------------------------------------------------------------------------
# W030: git commit rejects a stale staged-tree after collaborator drift
# ---------------------------------------------------------------------------

def test_w030_git_commit_rejects_stale_staged_tree(gui):  # noqa: F811
    from pedacito.gui import core
    root = gui.tmp / "proj"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", "a.txt")

    core.STATE.root = root
    core.STATE.cfg = SimpleNamespace(model="")

    status, preview = gui.post("/api/git/commit", {"draft_only": True})
    assert status == 200 and preview["ok"], preview
    tree = preview["staged_tree"]
    branch = preview["branch"]
    assert tree and branch

    # A collaborator stages an extra file before the commit.
    (root / "b.txt").write_text("two\n", encoding="utf-8")
    _git(root, "add", "b.txt")

    status, body = gui.post("/api/git/commit", {
        "message": "commit", "staged_tree": tree, "branch": branch})
    assert status == 409
    assert body.get("stale") is True
    # Nothing was committed: HEAD is still unborn.
    proc = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root,
                          capture_output=True)
    assert proc.returncode != 0


def test_w030_git_status_stage_unstage_return_staged_tree_and_conflict_fallback(gui):  # noqa: F811
    from pedacito.gui import core
    root = gui.tmp / "proj"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "init.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "init.txt")
    _git(root, "commit", "-qm", "init")

    (root / "a.txt").write_text("one\n", encoding="utf-8")
    (root / "b.txt").write_text("two\n", encoding="utf-8")
    core.STATE.root = root
    core.STATE.cfg = SimpleNamespace(model="")

    # 1. GET /api/git/status returns exact write-tree even before any file is staged
    status_code, st = gui.get("/api/git/status")
    assert status_code == 200 and st["ok"] is True
    empty_tree = _git(root, "write-tree")
    assert empty_tree
    assert st["staged_tree"] == empty_tree

    # 2. POST /api/git/stage returns updated exact write-tree
    code, staged = gui.post("/api/git/stage", {"paths": ["a.txt"]})
    assert code == 200 and staged["ok"] is True
    tree_a = _git(root, "write-tree")
    assert tree_a != empty_tree
    assert staged["staged_tree"] == tree_a

    # External drift after /api/git/stage is rejected with 409 (no draft_only call)
    (root / "extra.txt").write_text("extra\n", encoding="utf-8")
    _git(root, "add", "extra.txt")
    code, body = gui.post("/api/git/commit", {
        "message": "manual commit",
        "staged_tree": staged["staged_tree"],
        "branch": staged["branch"],
    })
    assert code == 409
    assert body.get("stale") is True

    # 3. POST /api/git/unstage returns updated exact write-tree (even down to empty index)
    code, unstaged = gui.post("/api/git/unstage", {"paths": ["a.txt", "extra.txt"]})
    assert code == 200 and unstaged["ok"] is True
    assert unstaged["staged_tree"] == empty_tree

    # External drift after unstaging down to empty index is STILL caught with 409
    _git(root, "add", "b.txt")
    code, body = gui.post("/api/git/commit", {
        "message": "manual commit after unstage",
        "staged_tree": unstaged["staged_tree"],
        "branch": unstaged["branch"],
    })
    assert code == 409
    assert body.get("stale") is True
    # Only the initial commit exists; b.txt was not committed
    assert _git(root, "rev-list", "--count", "HEAD") == "1"

    # 4. Unmerged conflict entries safely fall back staged_tree to ""
    _git(root, "reset", "-q", "--hard", "HEAD")
    main_branch = _git(root, "symbolic-ref", "--short", "HEAD")
    _git(root, "checkout", "-qb", "side")
    (root / "init.txt").write_text("side\n", encoding="utf-8")
    _git(root, "commit", "-qam", "side")
    _git(root, "checkout", "-q", main_branch)
    (root / "init.txt").write_text("main\n", encoding="utf-8")
    _git(root, "commit", "-qam", "main")
    subprocess.run(["git", "merge", "side"], cwd=root, capture_output=True)

    status_code, conflict_st = gui.get("/api/git/status")
    assert status_code == 200 and conflict_st["ok"] is True
    assert "init.txt" in conflict_st["conflicts"]
    assert conflict_st["staged_tree"] == ""


def test_w030_non_stage_all_unbound_commit_rejects_drifted_index(gui):  # noqa: F811
    """F-GP05-a: an unbound non-stage_all commit must never commit a drifted index."""
    from pedacito.gui import core
    root = gui.tmp / "proj_unbound_drift"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n",
                                  encoding="utf-8")
    _git(root, "add", "calc.py")
    _git(root, "commit", "-qm", "init")

    core.STATE.root = root
    core.STATE.cfg = SimpleNamespace(model="")

    code, staged = gui.post("/api/git/stage", {"paths": ["calc.py"]})
    assert code == 200 and staged["ok"] is True

    # External `git add` drifts the index after the staged preview.
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n",
                                  encoding="utf-8")
    _git(root, "add", "calc.py")
    drifted_tree = _git(root, "write-tree")
    assert drifted_tree != staged["staged_tree"]

    count_before = _git(root, "rev-list", "--count", "HEAD")
    code, body = gui.post("/api/git/commit", {
        "message": "probe unbound stale commit",
    })
    assert code == 409, body
    assert body.get("stale") is True
    assert _git(root, "rev-list", "--count", "HEAD") == count_before
    assert "return a - b" not in _git(root, "show", "HEAD:calc.py")

    # A valid bound commit after a fresh preview succeeds.
    code, fresh = gui.get("/api/git/status")
    assert code == 200 and fresh["ok"] is True
    code, done = gui.post("/api/git/commit", {
        "message": "fix: calc subtraction",
        "staged_tree": fresh["staged_tree"],
        "branch": fresh["branch"],
    })
    assert code == 200 and done.get("ok") is True, done
    assert "return a - b" in _git(root, "show", "HEAD:calc.py")
