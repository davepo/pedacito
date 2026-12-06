"""Preview routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

@post("/api/arena/run")
def _arena_run(q, body):
    """Start an arena comparison: {"text", "model_a", "model_b"} (contestants
    are profile names, 'provider:model' strings or {provider, model} dicts).
    Both runs happen in isolated sandboxes; the workspace is not touched."""
    body = body or {}
    return _busy_reply(jobs.spawn(
        "arena", "arena comparison",
        lambda job: jobs.run_arena(job, {**body, "_echoed": True}),
        echo=lambda: jobs.echo_submission("arena", body)))

@get("/api/arena/last")
def _arena_last(q, body=None):
    """The stored comparison (scorecard + diffs) for the open project."""
    from .. import arena as arena_mod
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    return 200, {"ok": True, "arena": arena_mod.last_arena(root)}

@post("/api/arena/apply")
def _arena_apply(q, body):
    """Adopt a winner's sandbox into the workspace between two checkpoints.
    Synchronous (file copies only, no model calls); refuses while a job runs."""
    from .. import arena as arena_mod
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    with STATE.lock:
        job = STATE.job
    if job is not None and job.active:
        return 409, {"ok": False, "detail": "A job is running. Wait for it "
                     "or press Stop."}
    arena_id = str(body.get("arena_id") or "").strip()
    if not arena_id:
        state = arena_mod.last_arena(root)
        arena_id = str((state or {}).get("arena_id") or "")
    if not arena_id:
        return 400, {"ok": False, "detail": "No arena to apply -- run one first."}
    winner = str(body.get("winner") or "a").strip().lower()
    try:
        workspace.acquire_lock(root)
    except workspace.ProjectBusy as e:
        return 409, {"ok": False, "detail": str(e)}
    try:
        try:
            out = arena_mod.apply_arena_winner(root, arena_id, winner)
        except arena_mod.ArenaError as e:
            return 400, {"ok": False, "detail": str(e)}
        except (checkpoints_mod.CheckpointError, OSError) as e:
            return 400, {"ok": False, "detail": str(e)}
        deleted = out.get("deleted") or []
        _reindex_after_restore([f for f in out.get("files_changed") or []
                                if f not in deleted], deleted)
    finally:
        workspace.release_lock(root)
    detail = (f"Arena winner applied: {out['model']} "
              f"({len(out['files_changed'])} file(s) changed).")
    STATE.add_message("system", detail, kind="arena")
    out["detail"] = detail
    return 200, out

@get("/api/runner/targets")
def _runner_targets(q, body=None):
    """Detected web previews and runnable commands for the workspace."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        targets = runner_mod.detect_runnable_targets(root)
    except OSError as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, {"ok": True, **targets}

@post("/api/runner/exec")
def _runner_exec(q, body):
    """Run one detected target or a custom command; never uses a shell."""
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    command = body.get("command") or body.get("cmd")
    target_id = str(body.get("id") or body.get("target") or "")
    if not command and target_id:
        try:
            targets = runner_mod.detect_runnable_targets(root)
        except OSError as e:
            return 400, {"ok": False, "detail": str(e)}
        for target in targets["commands"]:
            if target.get("id") == target_id:
                command = target
                break
        if not command:
            return 404, {"ok": False,
                         "detail": f"No runnable target {target_id!r}."}
    timeout = body.get("timeout") or runner_mod.DEFAULT_TIMEOUT
    try:
        result = runner_mod.run_project_command(root, command,
                                                timeout=timeout)
    except (OSError, ValueError) as e:
        return 400, {"ok": False, "detail": str(e)}
    return 200, result

@get("/api/preview")
def _preview_list(q, body=None):
    """The HTML pages the Live Preview tab can frame ([] when no project is
    open). Reuses the Files-tab listing so newly written pages show up too."""
    if STATE.root is None:
        return 200, {"files": []}
    try:
        listing = project_files()
    except Exception:
        listing = {"files": []}
    files = [f for f in listing.get("files", [])
             if str(f).lower().endswith((".html", ".htm"))]
    return 200, {"files": sorted(files)}

@get("/api/fs")
def _fs(q, body=None):
    return 200, list_dir(q.get("path", [""])[0],
                         q.get("files", ["0"])[0] == "1",
                         q.get("hidden", ["0"])[0] == "1")

