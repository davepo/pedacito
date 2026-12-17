"""WP00: effect-owned reversal and genuinely non-mutating dry-run.

Covers durable accepted-effect records, one non-mutating reversal planner for
selective last-run and root-task undo, preservation of outside edits and Git
index bytes, refusal of overlapping/stale/ambiguous reversals without side
effects, legacy-checkpoint conservatism, and dry-run traversal of the planner
(no file writes, safety checkpoint, external backup restore, head move or
cleanup mutation).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, cli, config as config_mod  # noqa: E402
from pedacito import external_backups, fileio, recovery_store, review  # noqa: E402


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(root), check=True,
                          capture_output=True, text=True, encoding="utf-8")


def _init_git(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "a@b.c")
    _git(root, "config", "user.name", "test")


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 1. Accepted effect record + R14 review acceptance preservation
# --------------------------------------------------------------------------- #

def test_accepted_effect_record_has_identity_path_operation_images(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "owned.py").write_text("before\n", encoding="utf-8")
    checkpoints.ensure_baseline(root, "baseline")
    rec = checkpoints.record_accepted_effect(
        root, "owned.py",
        before=b"before\n", after=b"after\n",
        task_id="task-14", run_id="run-14",
        root_task_id="root-14", acceptance_id="review-14",
        acceptance_type="review",
    )
    assert rec["task_id"] == "task-14"
    assert rec["run_id"] == "run-14"
    assert rec["root_task_id"] == "root-14"
    assert rec["acceptance_id"] == "review-14"
    assert rec["path"] == "owned.py"
    assert rec["operation"] == "modify"
    assert rec["before_sha"] == _sha("before\n")
    assert rec["after_sha"] == _sha("after\n")
    store = recovery_store.RecoveryStore(root / ".pedacito" / "recovery")
    assert store.get(rec["before_sha"]) == b"before\n"
    assert store.get(rec["after_sha"]) == b"after\n"
    loaded = checkpoints.list_accepted_effects(root, acceptance_id="review-14")
    assert [r["effect_id"] for r in loaded] == [rec["effect_id"]]

    # A hunk-only record still carries exact, reversible images.
    rec2 = checkpoints.record_accepted_effect(
        root, "hunk.py",
        hunk={"before_text": "old\n", "after_text": "new\n"},
        run_id="run-14", acceptance_id="review-14",
    )
    assert rec2["before_sha"] == _sha("old\n")
    assert rec2["after_sha"] == _sha("new\n")


def test_review_owned_undo_preserves_external_files_and_git_index(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _init_git(root)
    (root / "owned.py").write_text("owned v0\n", encoding="utf-8")
    (root / "shared.py").write_text("shared v0\n", encoding="utf-8")
    (root / "unrelated.txt").write_text("unrelated v0\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")

    base = checkpoints.ensure_baseline(root, "baseline before review")
    # Pedacito's review acceptance writes the owned file through fileio (the
    # same path review.write_files uses), and its effect is captured.
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir()
    before = (root / "owned.py").read_text(encoding="utf-8")
    diff = review.FileDiff("owned.py", [], 1, 1, _sha(before),
                           "owned accepted\n", "review")
    diff.hunk_selection = None
    ok, detail = review.write_files(root, [diff], backup_dir)
    assert ok is True, detail

    # Another agent B edits shared.py and unrelated.txt between the baseline
    # and review acceptance; B stages shared.py (index must stay byte-exact).
    (root / "shared.py").write_text("shared by B\n", encoding="utf-8")
    (root / "unrelated.txt").write_text("unrelated by B\n", encoding="utf-8")
    _git(root, "add", "shared.py")
    index_before = (root / ".git" / "index").read_bytes()

    post = checkpoints.create_checkpoint(root, "review: accepted owned change")
    assert post.get("effect_owned") is True
    recs = checkpoints.list_accepted_effects(root, checkpoint_id=post["id"])
    assert [r["path"] for r in recs] == ["owned.py"]
    assert recs[0]["acceptance_id"] == post["id"]
    assert recs[0]["before_sha"] == _sha("owned v0\n")
    assert recs[0]["after_sha"] == _sha("owned accepted\n")

    before_dry = _tree(root)
    preview = checkpoints.undo_last_run(root, selective=True, dry_run=True)
    assert preview["ok"] is True and preview["dry_run"] is True
    assert preview["would_restore"] == ["owned.py"]
    assert "shared.py" in preview["preserved_external"]
    assert "unrelated.txt" in preview["preserved_external"]
    assert _tree(root) == before_dry  # genuinely non-mutating

    result = checkpoints.undo_last_run(root, selective=True)
    assert result["ok"] is True, result
    assert result["restored"] == ["owned.py"]
    assert (root / "owned.py").read_text(encoding="utf-8") == "owned v0\n"
    # B's files and staged index are preserved byte-for-byte.
    assert (root / "shared.py").read_text(encoding="utf-8") == "shared by B\n"
    assert (root / "unrelated.txt").read_text(encoding="utf-8") == "unrelated by B\n"
    assert (root / ".git" / "index").read_bytes() == index_before
    assert "shared.py" in _git(root, "diff", "--cached", "--name-only").stdout
    assert checkpoints.head_id(root) == base["id"]


def test_explicit_accepted_effect_supersedes_legacy_checkpoint_delta(tmp_path):
    """Even when a checkpoint's files_changed list contains B's external
    files, authoritative accepted-effect records restore only proven paths."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "owned.py").write_text("v0\n", encoding="utf-8")
    (root / "shared.py").write_text("s0\n", encoding="utf-8")
    (root / "unrelated.txt").write_text("u0\n", encoding="utf-8")
    base = checkpoints.create_checkpoint(root, "baseline")

    # Legacy-style edits on disk: owned by Pedacito + B's external files.
    (root / "owned.py").write_text("v1\n", encoding="utf-8")
    (root / "shared.py").write_text("s-B\n", encoding="utf-8")
    (root / "unrelated.txt").write_text("u-B\n", encoding="utf-8")
    post = checkpoints.create_checkpoint(root, "run")
    # Drop automatic/legacy ownership claims and record only the real effect.
    data = json.loads(checkpoints.index_path(root).read_text(encoding="utf-8"))
    entry = next(c for c in data["checkpoints"] if c["id"] == post["id"])
    entry.pop("effect_owned", None)
    entry.pop("accepted_effects", None)
    checkpoints.index_path(root).write_text(json.dumps(data), encoding="utf-8")
    checkpoints.record_accepted_effect(
        root, "owned.py", before=b"v0\n", after=b"v1\n",
        checkpoint_id=post["id"], acceptance_id=post["id"],
        task_id="task", run_id="run")

    result = checkpoints.undo_last_run(root, selective=True)
    assert result["ok"] is True, result
    assert (root / "owned.py").read_text(encoding="utf-8") == "v0\n"
    assert (root / "shared.py").read_text(encoding="utf-8") == "s-B\n"
    assert (root / "unrelated.txt").read_text(encoding="utf-8") == "u-B\n"
    assert checkpoints.head_id(root) == base["id"]


# --------------------------------------------------------------------------- #
# 2. Root-task undo shares the planner + preserves outside/index
# --------------------------------------------------------------------------- #

def test_root_task_effect_owned_undo_and_dry_run(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _init_git(root)
    (root / "a.py").write_text("a0\n", encoding="utf-8")
    (root / "b.py").write_text("b0\n", encoding="utf-8")
    (root / "shared.py").write_text("s0\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    rid = "root-effect-1"

    pre = checkpoints.ensure_pre_run_checkpoint(
        root, "pre 1", root_task_id=rid)
    fileio.write(root / "a.py", "a1\n")
    fileio.write(root / "created.py", "created\n")
    checkpoints.create_checkpoint(root, "run 1", root_task_id=rid)

    checkpoints.ensure_pre_run_checkpoint(
        root, "pre 2", root_task_id=rid)
    fileio.write(root / "a.py", "a2\n")
    fileio.write(root / "b.py", "b2\n")
    checkpoints.create_checkpoint(root, "run 2", root_task_id=rid)

    (root / "shared.py").write_text("shared by B\n", encoding="utf-8")
    (root / "outside.py").write_text("outside\n", encoding="utf-8")
    _git(root, "add", "shared.py")
    index_before = (root / ".git" / "index").read_bytes()

    before_dry = _tree(root)
    preview = checkpoints.undo_root_task(root, rid, dry_run=True)
    assert preview["ok"] is True and preview["dry_run"] is True
    assert preview["would_restore"] == ["a.py", "b.py"]
    assert preview["would_delete"] == ["created.py"]
    assert "shared.py" in preview["preserved_external"]
    assert "outside.py" in preview["preserved_external"]
    assert _tree(root) == before_dry

    result = checkpoints.undo_root_task(root, rid)
    assert result["ok"] is True, result
    assert result["restored"] == ["a.py", "b.py"]
    assert result["deleted"] == ["created.py"]
    assert (root / "a.py").read_text(encoding="utf-8") == "a0\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "b0\n"
    assert not (root / "created.py").exists()
    assert (root / "shared.py").read_text(encoding="utf-8") == "shared by B\n"
    assert (root / "outside.py").read_text(encoding="utf-8") == "outside\n"
    assert (root / ".git" / "index").read_bytes() == index_before
    assert checkpoints.head_id(root) == pre["id"]


# --------------------------------------------------------------------------- #
# 3. Refusals leave no side effects
# --------------------------------------------------------------------------- #

def test_overlap_and_staged_overlap_refuse_without_side_effects(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _init_git(root)
    (root / "a.py").write_text("a0\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    checkpoints.ensure_baseline(root, "baseline")
    fileio.write(root / "a.py", "a1\n")
    post = checkpoints.create_checkpoint(root, "run")

    # Outside edit overlaps the owned path -> refuse, nothing changed.
    (root / "a.py").write_text("manual\n", encoding="utf-8")
    before = _tree(root)
    head_before = checkpoints.head_id(root)
    refused = checkpoints.undo_last_run(root, selective=True)
    assert refused["ok"] is False
    assert refused["code"] == "overlap_conflict"
    assert refused["clobber"] is True and refused["recoverable"] is True
    assert "a.py" in refused.get("conflict_paths", [])
    assert _tree(root) == before
    assert checkpoints.head_id(root) == head_before

    # A staged edit overlapping the target refuses with staged_overlap and
    # leaves the Git index and working tree byte-for-byte intact.
    (root / "a.py").write_text("a1\n", encoding="utf-8")
    _git(root, "add", "a.py")
    index_before = (root / ".git" / "index").read_bytes()
    before = _tree(root)
    refused2 = checkpoints.undo_last_run(root, selective=True)
    assert refused2["ok"] is False
    assert refused2["code"] == "staged_overlap"
    assert _tree(root) == before
    assert (root / ".git" / "index").read_bytes() == index_before
    assert checkpoints.head_id(root) == post["id"]

    # Root-task path shares the same refusal semantics.
    rid = "root-stage"
    checkpoints.ensure_pre_run_checkpoint(root, "pre", root_task_id=rid)
    fileio.write(root / "a.py", "a2\n")
    post2 = checkpoints.create_checkpoint(root, "run2", root_task_id=rid)
    _git(root, "add", "a.py")
    index_before = (root / ".git" / "index").read_bytes()
    before = _tree(root)
    refused3 = checkpoints.undo_root_task(root, rid)
    assert refused3["ok"] is False and refused3["code"] == "staged_overlap"
    assert _tree(root) == before
    assert (root / ".git" / "index").read_bytes() == index_before
    assert checkpoints.head_id(root) == post2["id"]


def test_stale_or_missing_accepted_effect_refuses_without_mutation(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("a0\n", encoding="utf-8")
    checkpoints.ensure_baseline(root, "baseline")
    fileio.write(root / "a.py", "a1\n")
    post = checkpoints.create_checkpoint(root, "run")
    recs = checkpoints.list_accepted_effects(root, checkpoint_id=post["id"])
    assert recs
    store = recovery_store.RecoveryStore(root / ".pedacito" / "recovery")
    # Tamper the post-image blob -> stale integrity refusal, no mutation.
    after_sha = recs[0]["after_sha"]
    store.object_path(after_sha).write_bytes(b"tampered\n")
    before = _tree(root)
    head_before = checkpoints.head_id(root)
    stale = checkpoints.undo_last_run(root, selective=True, dry_run=True)
    assert stale["ok"] is False
    assert stale["code"] == "stale_checkpoint"
    assert _tree(root) == before
    assert checkpoints.head_id(root) == head_before
    # Restore the shared blob so the missing-record refusal is exercised.
    store.object_path(after_sha).write_bytes(b"a1\n")
    # Missing record referenced by the entry marker -> ambiguous refusal.
    data = json.loads(checkpoints.index_path(root).read_text(encoding="utf-8"))
    entry = next(c for c in data["checkpoints"] if c["id"] == post["id"])
    entry["accepted_effects"] = ["accepted:missing:record"]
    checkpoints.index_path(root).write_text(json.dumps(data), encoding="utf-8")
    before = _tree(root)
    missing = checkpoints.undo_last_run(root, selective=True)
    assert missing["ok"] is False
    assert missing["code"] == "ambiguous_effect"
    assert _tree(root) == before


def test_legacy_checkpoint_without_ownership_proof_refuses_selective(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("a0\n", encoding="utf-8")
    checkpoints.create_checkpoint(root, "baseline")
    (root / "a.py").write_text("a1\n", encoding="utf-8")
    (root / "external.py").write_text("external\n", encoding="utf-8")
    post = checkpoints.create_checkpoint(root, "legacy run")
    data = json.loads(checkpoints.index_path(root).read_text(encoding="utf-8"))
    entry = next(c for c in data["checkpoints"] if c["id"] == post["id"])
    entry.pop("files_changed", None)
    entry.pop("effect_owned", None)
    entry.pop("accepted_effects", None)
    checkpoints.index_path(root).write_text(json.dumps(data), encoding="utf-8")
    before = _tree(root)
    refused = checkpoints.undo_last_run(root, selective=True)
    assert refused["ok"] is False
    assert refused["code"] == "unproven_ownership"
    assert refused["clobber"] is True
    assert _tree(root) == before


# --------------------------------------------------------------------------- #
# 4. CLI --dry-run + legacy backup fallback stay non-mutating
# --------------------------------------------------------------------------- #

def test_cli_selective_dry_run_is_genuinely_non_mutating(tmp_path, monkeypatch,
                                                         capsys):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("a0\n", encoding="utf-8")
    checkpoints.ensure_baseline(root, "baseline")
    fileio.write(root / "a.py", "a1\n")
    checkpoints.create_checkpoint(root, "run")
    (root / "unrelated.py").write_text("external\n", encoding="utf-8")

    # A pending external backup must also stay untouched on dry-run.
    state = tmp_path / "state"
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", state)
    ext_dir = tmp_path / "external"
    ext_dir.mkdir()
    target = ext_dir / "host.conf"
    target.write_text("original\n", encoding="utf-8")
    backup = external_backups.record_external_backup(root, target)
    target.write_text("broken\n", encoding="utf-8")
    external_backups.finalize_external_backup(root, backup["backup_id"])

    before = _tree(root)
    head_before = checkpoints.head_id(root)
    checkpoint_count = len(checkpoints.list_checkpoints(root))
    code = cli.main(["undo", "--root", str(root), "--selective", "--dry-run"])
    assert code == 0
    err = capsys.readouterr().err
    assert "undo preview" in err and "no files modified" in err
    assert "unrelated.py" in err
    assert _tree(root) == before
    assert target.read_text(encoding="utf-8") == "broken\n"
    assert checkpoints.head_id(root) == head_before
    assert len(checkpoints.list_checkpoints(root)) == checkpoint_count
    # No safety checkpoint and no effect receipts were written.
    assert not (root / ".pedacito" / "recovery" / "effects").exists()


def test_workspace_plan_restore_and_cli_backup_dry_run_non_mutating(
        tmp_path, capsys):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("orig\n", encoding="utf-8")
    snap = root / ".pedacito" / "backups" / "20260101-000000"
    snap.mkdir(parents=True)
    (snap / "app.py").write_text("backup\n", encoding="utf-8")
    before = _tree(root)
    from pedacito import workspace
    assert workspace.plan_restore(root, snap) == ["app.py"]
    code = cli.main(["undo", "--root", str(root), "--dry-run"])
    assert code == 0
    assert _tree(root) == before
    assert (root / "app.py").read_text(encoding="utf-8") == "orig\n"
