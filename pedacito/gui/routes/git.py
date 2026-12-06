"""Git routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

def _git_status_payload(root: Path) -> dict:
    status = gitops.status_hunks(root)
    findings = gitops.scan_staged_secrets(root)
    return {
        **status,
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
    """Draft a message (`draft_only`) or commit the staged change."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    if body.get("draft_only"):
        client, cfg = _git_draft_client()
        try:
            message = gitops.draft_commit_message(root, client=client, cfg=cfg)
            findings = gitops.scan_staged_secrets(root)
        except (gitops.GitOpsError, OSError) as e:
            return 400, {"ok": False, "detail": str(e)}
        return 200, {
            "ok": True,
            "message": message,
            "findings": [finding.to_dict() for finding in findings],
            "has_secrets": bool(findings),
        }
    message = str(body.get("message") or "").strip()
    try:
        if not message:
            client, cfg = _git_draft_client()
            message = gitops.draft_commit_message(root, client=client, cfg=cfg)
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
        idx.save()
        with STATE.lock:
            STATE.idx = idx
            STATE.index_gen += 1
        STATE.apply_index(idx)
    except Exception:
        pass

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
    return 200, {
        "ok": True,
        "root": str(root),
        "head_id": head,
        "checkpoints": [dict(cp) for cp in items],
        "count": len(items),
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
    try:
        out = checkpoints_mod.diff_checkpoint(root, checkpoint_id,
                                              against=against)
    except checkpoints_mod.CheckpointError as e:
        return 404, {"ok": False, "detail": str(e)}
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    out["ok"] = True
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

@post("/api/checkpoints/restore")
def _checkpoints_restore(q, body):
    """Restore the whole workspace, or named files, from one checkpoint."""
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
    ok, reason = workspace.check_maintenance_safe(
        root, action="restore", force=bool(body.get("force")))
    if not ok:
        return 409, {"ok": False, "detail": reason}
    try:
        workspace.acquire_lock(root)
    except workspace.ProjectBusy as e:
        return 409, {"ok": False, "detail": str(e)}
    try:
        try:
            out = checkpoints_mod.restore_checkpoint(root, checkpoint_id,
                                                     files=files)
        except checkpoints_mod.CheckpointError as e:
            return 404, {"ok": False, "detail": str(e)}
        except OSError as e:
            return 400, {"ok": False, "detail": str(e)}
        _reindex_after_restore(out.get("restored") or [],
                               out.get("deleted") or [])
    finally:
        workspace.release_lock(root)
    detail = (f"Restored {out['files']} file(s) from {out['checkpoint']}."
              + (f" Removed {len(out['deleted'])} created file(s)."
                 if out.get("deleted") else ""))
    STATE.add_message("system", detail, kind="restored")
    out["detail"] = detail
    return 200, out

