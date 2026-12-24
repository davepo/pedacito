"""Campaign cockpit routes: live DAG snapshot and one-click operator actions.

Every action delegates to :mod:`pedacito.campaign_cockpit`, the same code the
TUI ``/campaign`` command uses, so both surfaces stay in step.
"""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403
from ... import campaign_cockpit as cockpit
from ... import campaign_journal as _campaign_journal


def _campaign_root():
    with STATE.lock:
        return STATE.root


def _campaign_planner_profile() -> str:
    with STATE.lock:
        cfg = STATE.cfg
    if cfg is None:
        return ""
    roles = getattr(cfg, "roles", None) or {}
    return str(roles.get("planner") or getattr(cfg, "active_profile", "") or "")


def _branch_guidance(root, campaign_id: str, *, is_git: bool,
                     use_worktrees: bool) -> dict:
    branch = _campaign_journal.current_git_branch(root) if root else ""
    protected = bool(is_git and use_worktrees and branch in ("main", "master"))
    suggested = f"campaign/{campaign_id}" if campaign_id else ""
    return {
        "current_branch": branch,
        "protected_branch": protected,
        "suggested_branch": suggested,
    }


def _campaign_call(fn, *args, **kwargs):
    try:
        return 200, fn(*args, **kwargs)
    except cockpit.CockpitError as exc:
        return exc.status, {"ok": False, "detail": exc.detail}


def _campaign_id(q, body):
    raw = (body or {}).get("campaign_id") or (body or {}).get("id")
    if raw is None and q:
        # M5: accept both `?id=` and `?campaign_id=` (the web client posts the
        # latter), across every campaign endpoint that shares this helper.
        raw = (q.get("campaign_id") or q.get("id") or [""])[0]
    return str(raw or "").strip()


def _campaign_channels(body):
    raw = body.get("channels")
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, list):
        names = [str(item).strip() for item in raw if str(item).strip()]
        return names or None
    return None


@get("/api/campaign/list")
def _campaign_list(q, body=None):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open.", "campaigns": []}
    return _campaign_call(cockpit.list_payload, root)


@get("/api/campaign/detail")
def _campaign_detail(q, body=None):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    status, payload = _campaign_call(
        cockpit.detail_payload, root, _campaign_id(q, body))
    if status == 200 and isinstance(payload, dict):
        camp = payload.get("campaign")
        if isinstance(camp, dict):
            camp.update(_branch_guidance(
                root,
                str(camp.get("campaign_id") or ""),
                is_git=bool(camp.get("is_git")),
                use_worktrees=bool(camp.get("use_worktrees")),
            ))
            if not camp.get("planner_profile"):
                planner = _campaign_planner_profile()
                if planner:
                    camp["planner_profile"] = planner
    return status, payload


@post("/api/campaign/plan")
def _campaign_plan(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    use_worktrees = body.get("use_worktrees", True) is not False
    status, payload = _campaign_call(
        cockpit.plan_campaign_action, root, body.get("goal"),
        body.get("work_packages"), max_cost=body.get("max_cost"),
        max_minutes=body.get("max_minutes"),
        use_worktrees=use_worktrees,
        campaign_id=str(body.get("campaign_id") or ""),
        spec=body.get("spec"))
    if status == 200 and isinstance(payload, dict):
        is_git = (Path(root) / ".git").exists()
        guide = _branch_guidance(
            root,
            str(payload.get("campaign_id") or ""),
            is_git=is_git,
            use_worktrees=use_worktrees,
        )
        payload.update(guide)
        if guide["protected_branch"]:
            payload["branch_warning"] = (
                f"Checked out on protected branch '{guide['current_branch']}'. "
                f"Create and switch to '{guide['suggested_branch']}' before running with worktrees."
            )
    return status, payload


@post("/api/campaign/approve")
def _campaign_approve(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    return _campaign_call(cockpit.approve_campaign, root, _campaign_id(q, body))


@post("/api/campaign/pause")
def _campaign_pause(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        result = cockpit.pause_campaign(root, _campaign_id(q, body))
    except cockpit.CockpitError as exc:
        return exc.status, {"ok": False, "detail": exc.detail}
    _signal_campaign_job()
    return 200, result


def _release_stale_campaign_job(timeout: float = 5.0) -> None:
    """Clear a cancelled campaign job slot so a resume never permanently 409s.

    A ``/api/stop`` on a campaign marks ``job.cancelled`` and raises a
    KeyboardInterrupt; the worker normally ends a tick later, but a resume
    racing it (or a worker stuck in a long WP) must not block forever. Wait
    briefly for the worker, then release the slot if it is still marked active.
    """
    with STATE.lock:
        job = STATE.job
        if job is None or not job.active or job.kind != "campaign":
            return
        if not job.cancelled:
            return
        thread = job.thread
    if thread is not None and thread.is_alive():
        thread.join(timeout)
    with STATE.lock:
        if STATE.job is job and job.active and job.cancelled:
            job.active = False


def _signal_campaign_job() -> None:
    """Signal a running campaign worker to stop promptly (H4).

    ``pause_campaign`` / ``takeover_campaign`` only flip the on-disk journal;
    the background worker keeps its current WP alive until it finishes, so an
    immediate resume used to answer 409 (``job.active`` stayed True). Mark the
    job cancelled and set its cancel_event/client so the in-flight LLM call
    stops, and ``_release_stale_campaign_job`` can join/release the slot cleanly
    on the next resume instead of 409.

    Deliberately no KeyboardInterrupt: a pause takes effect at the next
    work-package boundary, so the WP already in flight still completes (and is
    recorded "applied") while the cancelled flag releases the slot.
    """
    with STATE.lock:
        job = STATE.job
        if job is None or not job.active or job.kind != "campaign" or job.cancelled:
            return
        job.cancelled = True
        job.stop_reason = job.stop_reason or "Paused by campaign operator"
        event = getattr(job, "cancel_event", None)
        if event is not None:
            try:
                event.set()
            except (RuntimeError, ValueError, AttributeError):
                pass
        client = getattr(job, "client", None)
        if client is not None and hasattr(client, "cancel_event"):
            try:
                client.cancel_event = event
            except (AttributeError, TypeError, ValueError):
                pass
    try:
        if client is not None:
            client.cancel()
    except (OSError, RuntimeError, ValueError, AttributeError):
        pass


def _spawn_campaign_job(root, journal, run_cfg, *, channels=None,
                        allow_unsafe: bool = False):
    def _mark_running():
        journal.status = "running"
        try:
            journal.save()
        except Exception:  # noqa: BLE001 - worker updates status too
            pass

    def _run_job(_job):
        # WP-9103: propagate the job's Stop token into the campaign worker's
        # config so every LLM call the per-WP executor makes aborts on Stop.
        if run_cfg is not None:
            try:
                run_cfg._cancel_event = _job.cancel_event
            except (AttributeError, TypeError, ValueError):
                pass
        cockpit.run_campaign(
            root, journal.campaign_id, cfg=run_cfg,
            channels=channels, allow_unsafe_self_edit=allow_unsafe)

    return jobs.spawn(
        "campaign", f"campaign {journal.campaign_id}", _run_job,
        echo=_mark_running)


@post("/api/campaign/resume")
def _campaign_resume(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    cid = _campaign_id(q, body)
    channels = _campaign_channels(body)
    allow_unsafe = bool(body.get("allow_unsafe_self_edit") or False)
    auto_run = body.get("auto_run") is not False
    if auto_run:
        # H1: a pause/cancel just signalled the campaign worker to stop; give it
        # a moment and release its slot instead of permanently returning 409.
        _release_stale_campaign_job()
        with STATE.lock:
            busy = STATE.job is not None and STATE.job.active
            cfg = STATE.cfg
        if busy:
            return 409, {"ok": False,
                         "detail": "A job is running. Wait for it or press Stop."}
    else:
        cfg = None
    try:
        res = cockpit.resume_campaign(root, cid)
    except cockpit.CockpitError as exc:
        return exc.status, {"ok": False, "detail": exc.detail}
    if not auto_run or res.get("budget_exceeded") or res.get("status") != "pending":
        return 200, {**res, "started": False, "async": False}
    try:
        journal, run_cfg = cockpit.validate_run_campaign(
            root, cid, cfg=cfg, allow_unsafe_self_edit=allow_unsafe)
    except cockpit.CockpitError:
        return 200, {**res, "started": False, "async": False}
    job = _spawn_campaign_job(
        root, journal, run_cfg, channels=channels, allow_unsafe=allow_unsafe)
    if job is None:
        return 409, {"ok": False,
                     "detail": "A job is running. Wait for it or press Stop."}
    return 200, {
        **res,
        "started": True,
        "async": True,
        "campaign_id": journal.campaign_id,
        "job_id": job.id,
        "status": journal.status,
    }


@post("/api/campaign/run")
def _campaign_run(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    body = body or {}
    cid = _campaign_id(q, body)
    channels = _campaign_channels(body)
    allow_unsafe = bool(body.get("allow_unsafe_self_edit") or False)
    with STATE.lock:
        busy = STATE.job is not None and STATE.job.active
        cfg = STATE.cfg
    if busy:
        return 409, {"ok": False,
                     "detail": "A job is running. Wait for it or press Stop."}
    try:
        journal, run_cfg = cockpit.validate_run_campaign(
            root, cid, cfg=cfg, allow_unsafe_self_edit=allow_unsafe)
    except cockpit.CockpitError as exc:
        return exc.status, {"ok": False, "detail": exc.detail}

    job = _spawn_campaign_job(
        root, journal, run_cfg, channels=channels, allow_unsafe=allow_unsafe)
    if job is None:
        return 409, {"ok": False,
                     "detail": "A job is running. Wait for it or press Stop."}
    return 200, {
        "ok": True,
        "started": True,
        "async": True,
        "campaign_id": journal.campaign_id,
        "job_id": job.id,
        "status": journal.status,
    }


@post("/api/campaign/steer")
def _campaign_steer(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    return _campaign_call(cockpit.steer_campaign, root, _campaign_id(q, body),
                          body.get("wp_id"), body.get("note"))


@post("/api/campaign/reassign")
def _campaign_reassign(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    return _campaign_call(cockpit.reassign_campaign, root, _campaign_id(q, body),
                          body.get("wp_id"), body.get("profile"))


@post("/api/campaign/gate")
def _campaign_gate(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    with STATE.lock:
        cfg = STATE.cfg
    return _campaign_call(
        cockpit.gate_campaign, root, _campaign_id(q, body), body.get("wp_id"),
        body.get("decision"), reason=body.get("reason") or "",
        channels=_campaign_channels(body), cfg=cfg)


@post("/api/campaign/restore")
def _campaign_restore(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    with STATE.lock:
        busy = STATE.job is not None and STATE.job.active
    if busy:
        return 409, {"ok": False,
                     "detail": "A job is running. Wait for it or press Stop."}
    return _campaign_call(cockpit.restore_campaign_checkpoint, root,
                          _campaign_id(q, body), body.get("wp_id"))


@post("/api/campaign/takeover")
def _campaign_takeover(q, body):
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    try:
        result = cockpit.takeover_campaign(root, _campaign_id(q, body),
                                           body.get("wp_id"))
    except cockpit.CockpitError as exc:
        return exc.status, {"ok": False, "detail": exc.detail}
    _signal_campaign_job()
    return 200, result


@post("/api/campaign/rescue")
def _campaign_rescue(q, body):
    """WP-9613 scoped rescue workflow (same cockpit implementation as CLI/TUI)."""
    root = _campaign_root()
    if root is None:
        return 400, {"ok": False, "detail": "No project is open."}
    with STATE.lock:
        cfg = STATE.cfg
    if not isinstance(body, dict):
        return 400, {"ok": False, "detail": "request body must be a JSON object"}
    body = body or {}
    action = str(body.get("action") or body.get("rescue_action") or "").strip()
    if "params" in body:
        if not isinstance(body.get("params"), dict):
            return 400, {"ok": False, "detail": "params must be a JSON object"}
        params = body.get("params")
    else:
        params = {k: v for k, v in body.items()
                  if k not in ("action", "rescue_action")}
    try:
        result = cockpit.rescue_action(root, cfg, action, params)
    except cockpit.CockpitError as exc:
        return exc.status, {"ok": False, "detail": exc.detail}
    return 200, result
