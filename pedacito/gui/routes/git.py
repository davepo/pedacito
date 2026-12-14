"""Git routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

def _git_status_payload(root: Path) -> dict:
    resolved = gitops._require_repo(root)
    proc = gitops._git(resolved, "status", "--porcelain=v1", "-b")
    if proc.returncode != 0:
        raise gitops.GitOpsError(gitops._output(proc) or "`git status` failed.")
    parsed = gitops._parse_status(proc.stdout or "")
    dirty = bool(parsed["staged"] or parsed["unstaged"]
                 or parsed["untracked"] or parsed["conflicts"])
    findings = gitops.scan_staged_secrets(root)
    staged_tree = ""
    if not parsed["conflicts"]:
        try:
            staged_tree = _git_write_tree(resolved)
        except (gitops.GitOpsError, OSError):
            staged_tree = ""
    return {
        "ok": True,
        "root": str(resolved),
        **parsed,
        "dirty": dirty,
        "staged_tree": staged_tree,
        "findings": [finding.to_dict() for finding in findings],
        "has_secrets": bool(findings),
    }

def _git_draft_client():
    """(client, cfg) for drafting; (None, cfg) when no model is configured."""
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None or not str(getattr(cfg, "model", "") or ""):
        return None, cfg
    try:
        from ..llm import LLMClient
        return LLMClient(cfg), cfg
    except Exception:
        return None, cfg


# Serialises the staged-tree revalidation + commit so a concurrent stage/commit
# cannot slip a change between the `git write-tree` check and `git commit`.
_git_mutation_lock = threading.Lock()


def _git_write_tree(root: Path) -> str:
    """The exact staged tree hash (`git write-tree`) of the current index."""
    resolved = gitops._require_repo(root)
    proc = gitops._git(resolved, "write-tree")
    if proc.returncode != 0:
        raise gitops.GitOpsError(
            gitops._output(proc) or "`git write-tree` failed.")
    return (proc.stdout or "").strip()


def _git_current_branch(root: Path) -> str:
    """The current branch name, or '' on a detached HEAD.

    ``git symbolic-ref --short HEAD`` also works on an unborn branch (no
    commits yet), where ``git rev-parse --abbrev-ref HEAD`` errors."""
    resolved = gitops._require_repo(root)
    proc = gitops._git(resolved, "symbolic-ref", "--short", "HEAD")
    if proc.returncode == 0:
        return (proc.stdout or "").strip()
    return ""

@get("/api/git/status")
def _git_status(q, body=None):
    """Branch, dirty state, per-file diffs and the staged secret scan."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        return 200, _git_status_payload(root)
    except (gitops.GitOpsError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/git/stage")
def _git_stage(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    paths = body.get("paths", body.get("path"))
    try:
        result = gitops.stage_files(root, paths)
        return 200, {**_git_status_payload(root), **result}
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/git/unstage")
def _git_unstage(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    paths = body.get("paths", body.get("path"))
    try:
        result = gitops.unstage_files(root, paths)
        return 200, {**_git_status_payload(root), **result}
    except (gitops.GitOpsError, security.SecurityError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}

@post("/api/git/commit")
def _git_commit(q, body):
    """Draft a message (`draft_only`) or commit the staged change.

    The draft preview returns the exact staged tree hash (`git write-tree`)
    and branch. The commit revalidates the exact staged tree + branch under a
    lock and refuses a stale preview (a collaborator staged more files since)
    with a 409, refreshing findings instead of committing unreviewed staged
    files (W030)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    if body.get("draft_only"):
        client, cfg = _git_draft_client()
        try:
            message = gitops.draft_commit_message(root, client=client, cfg=cfg)
            findings = gitops.scan_staged_secrets(root)
            staged_tree = _git_write_tree(root)
            branch = _git_current_branch(root)
        except (gitops.GitOpsError, OSError) as e:
            return 400, {"ok": False, "detail": str(e)}
        return 200, {
            "ok": True,
            "message": message,
            "staged_tree": staged_tree,
            "branch": branch,
            "findings": [finding.to_dict() for finding in findings],
            "has_secrets": bool(findings),
        }
    message = str(body.get("message") or "").strip()
    with _git_mutation_lock:
        try:
            expected_tree = body.get("staged_tree")
            expected_branch = body.get("branch")
            if expected_tree is not None or expected_branch is not None:
                current_tree = _git_write_tree(root)
                current_branch = _git_current_branch(root)
                drifted = (
                    (expected_tree is not None
                     and str(expected_tree) != current_tree)
                    or (expected_branch is not None
                        and str(expected_branch) != current_branch))
                if drifted:
                    findings = gitops.scan_staged_secrets(root)
                    return 409, {
                        "ok": False,
                        "stale": True,
                        "detail": ("The staged change drifted since the "
                                   "preview; re-review before committing."),
                        "staged_tree": current_tree,
                        "branch": current_branch,
                        "findings": [f.to_dict() for f in findings],
                        "has_secrets": bool(findings),
                    }
            if not message:
                client, cfg = _git_draft_client()
                message = gitops.draft_commit_message(
                    root, client=client, cfg=cfg)
            result = gitops.create_commit(
                root, message,
                stage_all=bool(body.get("stage_all")),
                allow_secrets=bool(body.get("allow_secrets")))
            status = _git_status_payload(root)
            return 200, {**status, **result,
                         "findings": status["findings"],
                         "has_secrets": status["has_secrets"]}
        except (gitops.GitOpsError, security.SecurityError, OSError) as e:
            return 400, {"ok": False, "detail": str(e)}

@post("/api/git/branch")
def _git_branch(q, body):
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        result = gitops.create_branch(
            root, str(body.get("name") or ""),
            checkout=bool(body.get("checkout", True)))
        return 200, {**_git_status_payload(root), **result}
    except (gitops.GitOpsError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}

def _reindex_after_restore(restored, deleted) -> None:
    """Keep an open index in step with files a checkpoint restore touched."""
    try:
        from .. import index as index_mod
        with STATE.lock:
            idx, cfg = STATE.idx, STATE.cfg
        if idx is None or cfg is None:
            return
        for rel in restored:
            idx = index_mod.reindex_file(idx, rel, cfg, save=False)
        for rel in deleted:
            idx.forget(rel)
        # WP-9101: batched incremental persistence (never a full rewrite).
        idx.save_files(list(restored) + list(deleted))
        with STATE.lock:
            STATE.idx = idx
            STATE.index_gen += 1
        STATE.apply_index(idx)
    except Exception:
        pass

def _pending_external_backups(root: Path) -> list[dict]:
    """Un-restored external file writes recorded for `root` (unified Undo)."""
    try:
        from .. import external_backups
        entries = external_backups.list_external_backups(root)
    except Exception:
        return []
    out: list[dict] = []
    for e in reversed(entries):
        if e.get("restored"):
            continue
        out.append({
            "backup_id": str(e.get("backup_id") or ""),
            "target_path": str(e.get("target_path") or ""),
            "existed": bool(e.get("existed")),
            "created_at": str(e.get("created_at") or ""),
            "action": "restore" if e.get("existed") else "delete",
        })
    return out


@get("/api/checkpoints")
def _checkpoints_list(q, body=None):
    """The checkpoint tree for the active workspace."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        items = checkpoints_mod.list_checkpoints(root)
        head = checkpoints_mod.head_id(root)
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    ext_pending = _pending_external_backups(root)
    return 200, {
        "ok": True,
        "root": str(root),
        "head_id": head,
        "checkpoints": [dict(cp) for cp in items],
        "count": len(items),
        "external_pending": ext_pending,
    }

@get("/api/checkpoints/diff")
def _checkpoints_diff(q, body=None):
    """Unified diff for one checkpoint, against its parent or the live tree."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    checkpoint_id = str(q.get("id", [""])[0] or "")
    against = str(q.get("against", ["workspace"])[0] or "workspace").lower()
    if not checkpoint_id:
        return 400, {"ok": False, "detail": "An id is required."}
    if against not in ("parent", "workspace"):
        return 400, {"ok": False,
                     "detail": "against must be 'parent' or 'workspace'."}
    ext_pending = _pending_external_backups(root)
    if checkpoint_id == "__external__":
        return 200, {
            "ok": True,
            "checkpoint": "__external__",
            "against": against,
            "files": [],
            "changed_files": [],
            "diff": "",
            "external_pending": ext_pending,
        }
    try:
        out = checkpoints_mod.diff_checkpoint(root, checkpoint_id,
                                              against=against)
    except checkpoints_mod.CheckpointError as e:
        return 404, {"ok": False, "detail": str(e)}
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    out["ok"] = True
    out["external_pending"] = ext_pending
    return 200, out

@post("/api/checkpoints/create")
def _checkpoints_create(q, body):
    """Record a manual named checkpoint (the header's pin button)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    label = str(body.get("label") or body.get("name")
                or "manual checkpoint")
    try:
        cp = checkpoints_mod.create_checkpoint(root, label, mode="manual")
    except (checkpoints_mod.CheckpointError, OSError) as e:
        return 400, {"ok": False, "detail": str(e)}
    STATE.add_message("system", f"Checkpoint {cp['id']} recorded.",
                      kind="checkpoint")
    return 200, {"ok": True, "checkpoint": cp}

def _revert_pending_externals(root: Path, cp_timestamp: str = "") -> tuple[list[str], str]:
    """Revert pending external writes created at/after `cp_timestamp` (or the
    most recent un-restored external write when no timestamp filter applies)."""
    from .. import external_backups
    restored: list[str] = []
    pending = _pending_external_backups(root)
    if not pending:
        return restored, ""
    if cp_timestamp:
        count = sum(1 for e in pending if str(e.get("created_at") or "") >= cp_timestamp)
        limit = count if count > 0 else 1
    else:
        limit = 1
    for _ in range(limit):
        res = external_backups.undo_last_external_write(root)
        if not res.get("ok"):
            return restored, str(res.get("detail") or "")
        restored.extend(str(p) for p in (res.get("external_restored") or []))
    return restored, ""


@post("/api/checkpoints/restore")
def _checkpoints_restore(q, body):
    """Restore the whole workspace, or named files, from one checkpoint,
    and revert pending external writes consistently (Unified Undo)."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    with STATE.lock:
        busy = STATE.job is not None and STATE.job.active
    if busy:
        return 409, {"ok": False,
                     "detail": "A job is running. Wait for it or press Stop."}
    checkpoint_id = str(body.get("id") or body.get("checkpoint") or "")
    if not checkpoint_id:
        return 400, {"ok": False, "detail": "A checkpoint id is required."}
    files = body.get("files")
    if files is None and body.get("file"):
        files = [body.get("file")]
    if isinstance(files, str):
        files = [files]
    include_external = bool(body.get("include_external", files is None))
    ok, reason = workspace.check_maintenance_safe(
        root, action="restore", force=bool(body.get("force")))
    if not ok:
        return 409, {"ok": False, "detail": reason}
    try:
        workspace.acquire_lock(root)
    except workspace.ProjectBusy as e:
        return 409, {"ok": False, "detail": str(e)}
    ext_restored: list[str] = []
    ext_err = ""
    cp_ts = ""
    out: dict = {"ok": True, "checkpoint": checkpoint_id, "files": 0,
                 "restored": [], "deleted": []}
    try:
        if checkpoint_id != "__external__":
            try:
                for cp in checkpoints_mod.list_checkpoints(root):
                    if cp.get("id") == checkpoint_id:
                        cp_ts = str(cp.get("timestamp") or "")
                        break
            except OSError:
                cp_ts = ""
            try:
                out = checkpoints_mod.restore_checkpoint(root, checkpoint_id,
                                                         files=files)
            except checkpoints_mod.CheckpointError as e:
                return 404, {"ok": False, "detail": str(e)}
            except OSError as e:
                return 400, {"ok": False, "detail": str(e)}
            _reindex_after_restore(out.get("restored") or [],
                                   out.get("deleted") or [])
        if include_external or checkpoint_id == "__external__":
            ext_restored, ext_err = _revert_pending_externals(root, cp_ts)
    finally:
        workspace.release_lock(root)
    if checkpoint_id == "__external__" and not ext_restored:
        return 400, {"ok": False,
                     "detail": ext_err or "No pending external writes to revert."}
    parts: list[str] = []
    if checkpoint_id != "__external__":
        parts.append(f"Restored {out['files']} file(s) from {out['checkpoint']}.")
        if out.get("deleted"):
            parts.append(f"Removed {len(out['deleted'])} created file(s).")
    if ext_restored:
        parts.append(
            f"Reverted {len(ext_restored)} external file(s): "
            + ", ".join(ext_restored) + "."
        )
    elif ext_err:
        parts.append(f"External revert warning: {ext_err}")
    detail = " ".join(parts)
    STATE.add_message("system", detail, kind="restored")
    out["detail"] = detail
    out["external_restored"] = ext_restored
    if ext_err:
        out["external_error"] = ext_err
    return 200, out

