"""Review routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

@get("/api/review")
def _review(q, body=None):
    sid, rid = _review_params(q)
    if sid or rid:
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, rid)
        if staged is None:
            if rid:
                return 404, {"ok": False,
                             "detail": f"unknown review {rid!r}"}
            target = REGISTRY.get(sid, create=False) if sid else REGISTRY.resolve()
            return 200, {"review": target.review_meta() if target else None}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        return 200, {"review": gui_core.staged_review_meta(staged)}
    return 200, {"review": STATE.review_meta()}

def _review_params(q, body=None):
    """Optional `(session_id, review_id)` from a JSON body or query string."""
    body = body or {}
    sid = str(body.get("session_id")
              or (q.get("session_id") or [""])[0] or "").strip()
    rid = str(body.get("review_id")
              or (q.get("review_id") or [""])[0] or "").strip()
    if not rid:
        raw = body.get("id") if body else (q.get("id") or [""])[0]
        if isinstance(raw, str) and raw.startswith("rev_"):
            rid = raw.strip()
    return sid, rid

def _review_queue_for(session_id):
    if session_id:
        target = REGISTRY.get(session_id, create=False)
        return getattr(target, "review_queue", None) if target else None
    target = REGISTRY.resolve()
    return getattr(target, "review_queue", None)

def _staged_for(queue, review_id):
    if queue is None:
        return None
    if review_id:
        return queue.get(review_id)
    pending = queue.pending_reviews()
    return pending[-1] if pending else None

@get("/api/review/file")
def _review_file(q, body=None):
    sid, rid = _review_params(q)
    if rid or (sid and not q.get("id")):
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, rid)
        if staged is None:
            return 404, {"ok": False, "detail": "no such review"}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        out = gui_core.staged_review_file(staged, q.get("rel", [""])[0])
        return (200, out) if out else (404, {"ok": False,
                                             "detail": "no such file"})
    try:
        rid_int = int(q.get("id", ["0"])[0])
    except ValueError:
        rid_int = 0
    target = REGISTRY.get(sid, create=False) if sid else STATE
    if target is None:
        return 404, {"ok": False, "detail": "unknown session"}
    out = target.review_file(rid_int, q.get("rel", [""])[0])
    return (200, out) if out else (404, {"ok": False, "detail": "no such file"})

@get("/api/artifacts")
def _artifacts_list(q, body=None):
    root = STATE.root
    if root is None:
        return 200, {"ok": True, "artifacts": []}
    items = artifacts_mod.list_artifacts(root)
    return 200, {"ok": True,
                 "artifacts": [artifacts_mod.summary(a) for a in items]}

@get("/api/plan")
def _plan(q, body=None):
    return 200, plan_payload()

@get("/api/plan/diff")
def _plan_diff(q, body=None):
    from .. import plan as plan_mod
    info = plan_payload()
    if not info.get("exists"):
        return 404, {"ok": False, "detail": _plan_message("missing")}
    old = (q.get("old") or [""])[0]
    new = (q.get("new") or [info.get("text", "")])[0]
    if len(str(old)) + len(str(new)) > 1_000_000:
        return 413, {"ok": False, "detail": _plan_message("diff_too_large")}
    return 200, {"ok": True, "diff": plan_mod.diff_plan_text(old, new)}

@post("/api/plan/toggle-mode")
def _plan_toggle_mode(q, body):
    with STATE.lock:
        cfg = STATE.cfg
        busy = STATE.job is not None and STATE.job.active
    if cfg is None:
        return 409, {"ok": False, "detail": _plan_message("no_project")}
    if busy:
        return 409, {"ok": False, "detail": _plan_message("busy")}
    requested = str(body.get("mode") or "").strip().lower()
    current = str(getattr(cfg, "permission_mode", "ask") or "ask").lower()
    if requested not in ("plan", "code", "toggle", ""):
        return 400, {"ok": False,
                     "detail": _plan_message("invalid_mode")}
    if requested == "toggle" or not requested:
        requested = "code" if current == "plan" else "plan"
    if requested == "plan":
        if current != "plan":
            cfg._permission_mode_before_plan = current
        cfg.permission_mode = "plan"
    else:
        cfg.permission_mode = (
            str(getattr(cfg, "_permission_mode_before_plan", "") or "ask")
            if current == "plan" else current)
    mode = str(getattr(cfg, "permission_mode", "ask") or "ask")
    STATE.bus.publish("plan_mode", permission_mode=mode)
    return 200, {"ok": True, "permission_mode": mode}

@get("/api/prompt/report")
def _prompt_report(q, body=None):
    """Read-only provenance for this session's latest prompt report.

    Reports are project-local and session-tagged: a report written by another
    session (or another project) is never returned here. Only hashes, counts,
    IDs and dispositions are exposed -- the inspector stores no prompt text.
    """
    with STATE.lock:
        root = STATE.root
        session_id = STATE.session_id
    if root is None:
        return 200, {"ok": True, "report": None, "reports": [],
                     "detail": "No project is open."}
    run_id = str((q.get("run_id") or [""])[0] or "").strip()
    compare_id = str((q.get("compare") or [""])[0] or "").strip()
    reports = prompt_inspect_mod.list_reports(root, session_id=session_id,
                                              limit=20)
    if run_id:
        if not prompt_inspect_mod.valid_run_id(run_id):
            return 400, {"ok": False, "detail": "Invalid run id."}
        report = prompt_inspect_mod.load_report(
            root, run_id, session_id=session_id)
        if report is None:
            return 404, {"ok": False,
                         "detail": f"No prompt report {run_id!r} in this session."}
    else:
        report = prompt_inspect_mod.latest_report(
            root, session_id=session_id)
    payload = {
        "ok": True,
        "session_id": session_id,
        "reports": reports,
        "report": (prompt_inspect_mod.report_to_dict(report)
                   if report is not None else None),
    }
    if report is None:
        payload["detail"] = ("No prompt report for this session yet; run a "
                             "task first.")
        return 200, payload
    if compare_id:
        other = (prompt_inspect_mod.load_report(root, compare_id,
                                                session_id=session_id)
                 if prompt_inspect_mod.valid_run_id(compare_id) else None)
        if other is None:
            payload["detail"] = (f"No prompt report {compare_id!r} in this "
                                 "session to compare with.")
        else:
            payload["compare"] = prompt_inspect_mod.report_to_dict(other)
            payload["diff"] = prompt_inspect_mod.compare_reports(report, other)
    return 200, payload

@post("/api/review/decide")
def _decide(q, body):
    sid, _review_id = _review_params(q, body)
    raw_id = body.get("review_id") or body.get("id")
    is_queue_review = bool(
        _review_id
        or (isinstance(raw_id, str) and raw_id.startswith("rev_"))
        or (sid and raw_id in (None, "", 0)))
    files = body.get("files")
    raw_hunks = body.get("accepted_hunks")
    if files is not None and (not isinstance(files, list)
                              or not all(isinstance(f, str) for f in files)):
        return 400, {"ok": False, "detail": "files must be a list of paths."}
    if raw_hunks is not None and not isinstance(raw_hunks, dict):
        return 400, {"ok": False, "detail": "accepted_hunks must be an object."}
    hunks = None
    if isinstance(raw_hunks, dict):
        hunks = {}
        for rel, ids in raw_hunks.items():
            if not isinstance(ids, list) or any(
                    not isinstance(i, int) or isinstance(i, bool)
                    for i in ids):
                return 400, {"ok": False, "detail":
                             "accepted_hunks must map file paths to lists "
                             "of hunk indices."}
            hunks[str(rel)] = ids
    if is_queue_review:
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, _review_id or str(raw_id or ""))
        if staged is None:
            return 404, {"ok": False, "detail": "unknown review"}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        ok, detail = queue.decide(
            staged.review_id, str(body.get("action", "")),
            files=list(files) if isinstance(files, list) else None,
            accepted_hunks=hunks)
        return _decision_response(ok, detail)
    try:
        rid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "id must be an integer."}
    target = REGISTRY.get(sid, create=False) if sid else STATE
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    ok, detail = target.decide_review(
        rid, str(body.get("action", "")),
        list(files) if isinstance(files, list) else None,
        accepted_hunks=hunks)
    return _decision_response(ok, detail)


def _decision_response(ok, detail):
    dl = str(detail or "").lower()
    conflict = (not ok) and (
        "review preimage conflict" in dl
        or "changed on disk" in dl
        or "was created by something else" in dl
        or "(deleted)" in dl
    )
    if conflict:
        return 409, {"ok": False, "detail": detail, "conflict": True,
                     "code": "stale_review", "recoverable": True,
                     "pending": True, "reload": "/api/review/reload"}
    return (200 if ok else 409), {"ok": ok, "detail": detail,
                                  "conflict": conflict}

@post("/api/review/rediff")
def _rediff(q, body):
    sid, rid = _review_params(q, body)
    if rid or (sid and not body.get("id")):
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, rid)
        if staged is None:
            return 404, {"ok": False, "detail": "unknown review"}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        rel, text = str(body.get("rel", "")), str(body.get("text", ""))
        if isinstance(staged, gui_core.Review):
            target = REGISTRY.get(sid, create=False) if sid else REGISTRY.resolve()
            out = target.review_rediff(staged.id, rel, text)
        else:
            out = gui_core.staged_review_rediff(staged, rel, text)
        return (200, out) if out else (
            409, {"ok": False, "detail": "This file can't be edited."})
    try:
        rid_int = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "id must be an integer."}
    target = REGISTRY.get(sid, create=False) if sid else STATE
    if target is None:
        return 404, {"ok": False, "detail": "unknown session"}
    out = target.review_rediff(rid_int, str(body.get("rel", "")),
                               str(body.get("text", "")))
    return (200, out) if out else (409, {"ok": False,
                                         "detail": "This file can't be edited."})

@post("/api/review/reload")
def _review_reload(q, body):
    """Recompute the pending review's diffs and SHA baselines against current
    disk state so external-edit conflicts can be resolved cleanly."""
    sid, rid = _review_params(q, body)
    raw_id = body.get("review_id") or body.get("id")
    is_queue_review = bool(
        rid
        or (isinstance(raw_id, str) and raw_id.startswith("rev_"))
        or (sid and raw_id in (None, "", 0)))
    if is_queue_review:
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, rid or str(raw_id or ""))
        if staged is None:
            return 404, {"ok": False, "detail": "unknown review"}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        target = REGISTRY.get(sid, create=False) if sid else REGISTRY.resolve()
        root = getattr(target, "root", None) if target is not None else STATE.root
        if isinstance(staged, gui_core.Review):
            out = target.review_reload(staged.id)
            if out:
                out["review"] = gui_core.staged_review_meta(staged)
        else:
            out = gui_core.staged_review_reload(staged, root)
        if out is None:
            return 409, {"ok": False, "detail": "This review can't be reloaded."}
        return 200, {"ok": True, **out}
    try:
        rid_int = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "id must be an integer."}
    target = REGISTRY.get(sid, create=False) if sid else STATE
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    out = target.review_reload(rid_int)
    if out is None:
        return 409, {"ok": False, "detail": "This review can't be reloaded."}
    return 200, {"ok": True, **out}


@post("/api/review/request-revision")
def _review_request_revision(q, body):
    """Reject a pending review while preserving structured per-hunk comments
    and spawning (or queuing) a targeted revision Task turn."""
    body = body or {}
    sid, rid = _review_params(q, body)
    raw_id = body.get("review_id") or body.get("id")
    raw_comments = body.get("comments")
    if raw_comments is not None and not isinstance(raw_comments, list):
        return 400, {"ok": False, "detail": "comments must be a list."}
    comments: list[dict] = []
    for item in (raw_comments or []):
        if not isinstance(item, dict):
            continue
        txt = str(item.get("text") or "").strip()
        if not txt:
            continue
        rel = str(item.get("file") or item.get("rel") or "").strip()
        hunk_val = item.get("hunk")
        try:
            hunk_num = None if hunk_val in (None, "") else int(hunk_val)
        except (TypeError, ValueError):
            hunk_num = None
        comments.append({"file": rel, "hunk": hunk_num, "text": txt[:2000]})
    summary = str(body.get("summary") or "").strip()[:2000]
    if not comments and not summary:
        return 400, {
            "ok": False,
            "detail": "Add at least one review comment before requesting a revision.",
        }

    is_queue_review = bool(
        rid
        or (isinstance(raw_id, str) and raw_id.startswith("rev_"))
        or (sid and raw_id in (None, "", 0)))
    target = REGISTRY.get(sid, create=False) if sid else STATE
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}

    original_task = ""
    if is_queue_review:
        queue = _review_queue_for(sid)
        staged = _staged_for(queue, rid or str(raw_id or ""))
        if staged is None:
            return 404, {"ok": False, "detail": "unknown review"}
        if sid and staged.session_id != sid:
            return 403, {"ok": False, "detail": "session mismatch"}
        if getattr(staged, "outcome", ""):
            return 409, {"ok": False, "detail": "This review is already closed."}
        original_task = str(getattr(staged, "task", "") or "")
        ok, detail = queue.decide(staged.review_id, "reject")
        if not ok:
            return 409, {"ok": False, "detail": detail}
    else:
        try:
            rid_int = int(body.get("id") or 0)
        except (TypeError, ValueError):
            return 400, {"ok": False, "detail": "id must be an integer."}
        with target.lock:
            rv = target.review
            if rv is None or rv.id != rid_int or rv.outcome:
                return 409, {"ok": False, "detail": "This review is no longer valid."}
            original_task = str(getattr(rv, "task", "") or "")
        ok, detail = target.decide_review(rid_int, "reject", None)
        if not ok:
            return 409, {"ok": False, "detail": detail}

    lines = ["Revise the rejected patch using these inline review comments:"]
    if original_task:
        lines.append(f"Original request: {original_task[:400]}")
    if summary:
        lines.append(f"Summary note: {summary}")
    for c in comments[:40]:
        where = c["file"] or "(general)"
        if c["hunk"] is not None:
            where = f"{where} (Hunk #{c['hunk'] + 1})"
        lines.append(f"- {where}: {c['text']}")
    lines.append("Apply the requested changes cleanly and stage the updated diff for review.")
    rev_prompt = "\n".join(lines)

    # Give a just-unblocked review job a brief moment to release its job slot.
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        with target.lock:
            busy = target.job is not None and target.job.active
        if not busy:
            break
        time.sleep(0.05)

    opts = {"text": rev_prompt, "mode": "task", "write": "review", "_echoed": True}
    with gui_core.use_session_scope(target.session_id):
        spawned = jobs.spawn(
            "task", "revising patch from review comments",
            lambda j: jobs.run_task(j, opts),
            echo=lambda: jobs.echo_submission("task", {"text": rev_prompt}),
        )
    if spawned is not None:
        return 200, {
            "ok": True,
            "rejected": True,
            "started": True,
            "queued": False,
            "job": spawned.id,
            "comments_count": len(comments),
            "prompt": rev_prompt,
        }
    try:
        target.enqueue_prompt(rev_prompt, mode="task")
        return 200, {
            "ok": True,
            "rejected": True,
            "started": False,
            "queued": True,
            "comments_count": len(comments),
            "prompt": rev_prompt,
        }
    except (ValueError, QueueFullError) as exc:
        return 409, {"ok": False, "rejected": True, "detail": str(exc),
                     "prompt": rev_prompt}

