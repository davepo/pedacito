"""Sessions routes and their domain helpers."""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

import uuid

from . import get, post
from ._context import *  # noqa: F403
from ..core import MAX_QUEUED_PROMPTS

def _daemon_sessions() -> list:
    """Live daemon sessions, or [] when no daemon is running. Never raises and
    never blocks for long (2 s timeout): the GUI poll must stay responsive."""
    try:
        from .. import daemon as daemon_mod
        code, body = daemon_mod.daemon_request("GET", "/v1/sessions",
                                               timeout=2.0)
        if code != 200:
            return []
        return list(body.get("sessions") or [])
    except Exception:
        return []

def _agent_call(method: str, path: str, body=None):
    """Call the loopback daemon; (None, None) when no daemon is running."""
    from .. import daemon as daemon_mod
    code, res = daemon_mod.daemon_request(method, path, body, timeout=3.0)
    if code == 0:
        return None, {"ok": False, "detail": "daemon not running"}
    return code, res

_AGENT_SID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")

_AGENT_DIFF_CAP = 200_000

def _agent_sid_ok(sid: str) -> bool:
    """A session id is spliced into a daemon URL, so only plain id characters
    pass; `..` and separators never reach the loopback request."""
    return bool(_AGENT_SID_RE.match(sid or "")) and ".." not in sid

def _agent_text(value, limit: int) -> str:
    """Session text (task, errors, file names) as the page may show it."""
    text = security.redact_secrets_in_text(safety.redact(str(value or "")))
    return text[:limit]

def _agent_row(row: dict) -> dict:
    out = dict(row)
    if "task" in row:
        out["task"] = _agent_text(row.get("task"), 400)
    if "error" in row:
        out["error"] = _agent_text(row.get("error"), 1000)
    if "changed_files" in row:
        out["changed_files"] = [_agent_text(f, 300)
                                for f in (row.get("changed_files") or [])][:500]
    return out

def _agents_list(q, body=None):
    rows = [_agent_row(r) for r in _daemon_sessions() if isinstance(r, dict)]
    return 200, {"ok": True, "agents": rows}

def _agent_attach(sid, body=None):
    code, res = _agent_call(
        "POST", "/v1/sessions", {"session_id": sid, "client_id": "gui"})
    if code is None:
        return 503, res
    if code not in (200, 201):
        return code, {"ok": False,
                      "detail": res.get("error") or f"status {code}"}
    return 200, {"ok": True, "agent": _agent_row(res)}

def _agent_steer(sid, body=None):
    message = str((body or {}).get("message")
                  or (body or {}).get("text") or "").strip()
    if not message:
        return 400, {"ok": False, "detail": "message is required"}
    code, res = _agent_call("POST", f"/v1/sessions/{sid}/steer",
                            {"message": message})
    if code is None:
        return 503, res
    if code != 200:
        return code, {"ok": False,
                      "detail": res.get("error") or f"status {code}"}
    return 200, {"ok": True, "steered": True, **res}

def _agent_cancel(sid, body=None):
    code, res = _agent_call("POST", f"/v1/sessions/{sid}/cancel", {})
    if code is None:
        return 503, res
    if code != 200:
        return code, {"ok": False,
                      "detail": res.get("error") or f"status {code}"}
    return 200, {"ok": True, "cancelled": True, **res}

def _agent_diff(sid, body=None):
    code, res = _agent_call("GET", f"/v1/sessions/{sid}/diff")
    if code is None:
        return 503, res
    if code != 200:
        return code, {"ok": False,
                      "detail": res.get("error") or f"status {code}"}
    diff = security.redact_secrets_in_text(safety.redact(str(res.get("diff") or "")))
    return 200, {"ok": True, "session_id": sid,
                 "changed_files": [_agent_text(f, 300)
                                   for f in (res.get("changed_files") or [])][:500],
                 "diff": diff[:_AGENT_DIFF_CAP],
                 "truncated": len(diff) > _AGENT_DIFF_CAP}

def _agents_route(method: str, path: str, query, body):
    """Dispatch `/api/agents` (list) and `/api/agents/<id>/<action>` routes."""
    parts = [p for p in path.split("/") if p]
    if len(parts) == 4 and parts[3] == "control" and method in ("POST", "GET"):
        if not _agent_sid_ok(parts[2]):
            return 400, {"ok": False, "detail": "bad session id"}
        code, res = _agent_call(method, f"/v1/sessions/{parts[2]}/control", body)
        return code or 503, res
    if method == "GET":
        if len(parts) == 2:
            return _agents_list(query, body)
        if len(parts) == 4 and parts[3] == "diff":
            if not _agent_sid_ok(parts[2]):
                return 400, {"ok": False, "detail": "bad session id"}
            return _agent_diff(parts[2])
        return 404, {"ok": False, "detail": "not found"}
    if len(parts) != 4:
        return 404, {"ok": False, "detail": "not found"}
    sid, action = parts[2], parts[3]
    if not _agent_sid_ok(sid):
        return 400, {"ok": False, "detail": "bad session id"}
    if action == "attach":
        return _agent_attach(sid, body)
    if action == "steer":
        return _agent_steer(sid, body)
    if action == "cancel":
        return _agent_cancel(sid, body)
    return 404, {"ok": False, "detail": f"unknown agent action {action!r}"}

def _parse_archived_filter(raw: str) -> tuple[str, bool, bool]:
    """Return ``(mode, include_archived, only_archived)`` for `?archived=`."""
    val = str(raw or "").strip().lower()
    if val in ("only", "archived"):
        return "only", True, True
    if val in ("1", "true", "yes", "all"):
        return "all", True, False
    return "active", False, False


def _parse_int_param(raw: str, default: int, *, minimum: int, maximum: int) -> int:
    try:
        v = int(str(raw or "").strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, v))


def _q_opt(query, key: str) -> str | None:
    """Return the raw first value for `key` when the parameter is present."""
    if not query or key not in query:
        return None
    vals = query.get(key)
    if vals is None:
        return ""
    if isinstance(vals, (list, tuple)):
        return str(vals[0]) if vals else ""
    return str(vals)


def _truthy(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "apply", "all", "only", "archived"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _annotate_fork_links(rows: list[dict]) -> None:
    """Add nested parent/fork linkage fields to summary rows (additive)."""
    by_id = {str(r.get("session_id") or ""): r for r in rows}
    children: dict[str, list[str]] = {}
    for row in rows:
        parent = str(row.get("parent_session_id") or "").strip()
        if parent:
            children.setdefault(parent, []).append(str(row.get("session_id") or ""))
    for row in rows:
        sid = str(row.get("session_id") or "")
        child_ids = [cid for cid in children.get(sid, []) if cid]
        row["child_session_ids"] = child_ids
        row["child_count"] = len(child_ids)
        row["children"] = [by_id[cid] for cid in child_ids if cid in by_id]
        parent = str(row.get("parent_session_id") or "").strip()
        row["is_child"] = bool(parent)
        row["is_fork"] = bool(parent) and not bool(row.get("is_subagent"))


def _sessions_list_payload(query, *, force_group: str | None = None):
    from .. import session_store
    root = _project_root()
    archived_mode, include_archived, only_archived = _parse_archived_filter(
        _q1(query, "archived", "0"))
    limit = _parse_int_param(_q1(query, "limit", "100"), 100, minimum=1, maximum=1000)
    offset_raw = _q1(query, "offset", "")
    if offset_raw:
        offset = _parse_int_param(offset_raw, 0, minimum=0, maximum=100_000)
    else:
        page = _parse_int_param(_q1(query, "page", "1"), 1, minimum=1, maximum=10_000)
        offset = (page - 1) * limit
    group_raw = (_q1(query, "group").strip()
                 or _q1(query, "group_by").strip())
    if force_group is not None:
        group_name = group_raw.lower() or force_group
    else:
        group_name = group_raw.lower()
    if group_name and group_name not in ("folder", "project", "status", "tag"):
        return 400, {"ok": False,
                     "detail": f"unknown group_by {group_name!r}; "
                               "use folder, project, status or tag"}
    folder_opt = _q_opt(query, "folder")
    if folder_opt is not None:
        folder_opt = folder_opt.strip()
        if folder_opt == "__unfiled__":
            folder_opt = ""
    tag = _q1(query, "tag").strip()
    branch = (_q1(query, "branch").strip()
              or _q1(query, "git_branch").strip())
    model = _q1(query, "model").strip()
    qtext = _q1(query, "q").strip()
    pinned_present = bool(query and query.get("pinned"))
    pinned_true = pinned_present and _truthy(_q1(query, "pinned", "0"))
    pinned_false = pinned_present and not pinned_true
    try:
        with session_store.SessionStore(root, read_only=True) as store:
            sid = str((((query or {}).get("id")
                        or (query or {}).get("session") or [""])[0]) or "")
            fetch_cap = max(offset + limit + 1, 10000 if only_archived else 5000)
            all_sessions = store.list_sessions(
                limit=fetch_cap, include_archived=include_archived,
                pinned_only=pinned_true, git_branch=branch,
                folder=folder_opt, tag=tag, model=model)
            if pinned_false:
                all_sessions = [s for s in all_sessions if not s.pinned]
            if only_archived:
                all_sessions = [s for s in all_sessions if s.archived]
            if qtext:
                hits = store.search(
                    qtext, limit=10000,
                    include_archived=(include_archived or only_archived),
                    git_branch=branch, folder=folder_opt, tag=tag,
                    model=model)
                hit_ids = {h.session_id for h in hits}
                all_sessions = [s for s in all_sessions
                                if s.session_id in hit_ids]
            total = len(all_sessions)
            sessions = all_sessions[offset:offset + limit]
            has_more = (offset + limit) < total
            tree = ""
            target = ""
            if sid:
                rec = store.get_session(sid)
                if rec is not None:
                    target = rec.session_id
                    tree = store.render_tree(target, ascii_only=True)
            elif sessions:
                latest = sessions[0]
                target = latest.session_id
                tree = store.render_tree(target, ascii_only=True)
            stats = (store.session_stats([s.session_id for s in sessions])
                     if sessions else {})
            session_rows = [
                _session_summary_dict(s, stats.get(s.session_id))
                for s in sessions
            ]
            _resolve_legacy_subagent_parents(session_rows, sessions)
            _annotate_fork_links(session_rows)
            payload = {
                "ok": True,
                "root": "" if root is None else str(root),
                "session_id": target,
                "tree": tree,
                "sessions": session_rows,
                "count": len(session_rows),
                "total": total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
                "next_offset": (offset + limit) if has_more else None,
                "archived": archived_mode,
            }
            if group_name:
                groups = session_store.group_sessions(sessions, group_name)
                row_by_id = {r["session_id"]: r for r in session_rows}
                payload["groups"] = [
                    {
                        "key": g["key"],
                        "label": g["label"],
                        "count": len(g["sessions"]),
                        "sessions": [
                            row_by_id[s.session_id]
                            for s in g["sessions"]
                            if s.session_id in row_by_id
                        ],
                    }
                    for g in groups
                ]
                payload["group_by"] = group_name
            return 200, payload
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_tree(q, body=None):
    """`GET /api/sessions`: the SessionStore session tree (or list) with
    archived filtering, organization filters and pagination beyond 100."""
    return _sessions_list_payload(q)


def _sessions_grouped(q, body=None):
    """`GET /api/sessions/grouped`: grouped listing (default group=folder)."""
    return _sessions_list_payload(q, force_group="folder")

def _subagent_meta_fields(meta: dict | None) -> dict:
    """Structured subagent/parent metadata extracted from `metadata_json`."""
    from .. import session_store
    m = meta if isinstance(meta, dict) else {}
    is_sub = bool(m.get("subagent"))
    raw_parent_store = str(m.get("parent_store_id") or "").strip()
    raw_parent_sid = str(m.get("parent_session_id") or "").strip()
    parent_sid = raw_parent_store or raw_parent_sid
    parent_tab = str(m.get("parent_tab_id") or "").strip()
    if not parent_tab and raw_parent_sid.startswith("gui-"):
        parent_tab = raw_parent_sid
    try:
        seq = int(m.get("subagent_seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    return {
        "is_subagent": is_sub,
        "parent_session_id": parent_sid if is_sub else "",
        "parent_tab_id": parent_tab if is_sub else "",
        "subagent_role": str(m.get("role") or "").strip() if is_sub else "",
        "subagent_seq": seq if is_sub else 0,
        "subagent_model": (
            session_store.short_model_tag(
                str(m.get("model") or ""), str(m.get("profile") or "")
            )
            if is_sub
            else ""
        ),
    }


def _resolve_legacy_subagent_parents(
    rows: list[dict], records: list | None = None
) -> None:
    """Attach legacy subagent rows whose `parent_session_id` is a GUI tab id
    (`gui-default` / `gui-...`) to the closest parent GUI session in `rows`."""
    if not rows:
        return
    tab_by_sid: dict[str, str] = {}
    for rec in (records or ()):
        meta = getattr(rec, "metadata", None)
        if isinstance(meta, dict):
            tab = str(meta.get("gui_tab_id") or "").strip()
            if tab:
                tab_by_sid[str(rec.session_id)] = tab
    known_parent_ids = {
        str(r.get("session_id") or "")
        for r in rows
        if not r.get("is_subagent") and r.get("session_id")
    }
    gui_parents = [
        r for r in rows
        if not r.get("is_subagent") and str(r.get("mode") or "") == "gui"
    ]
    if not gui_parents:
        return
    for r in rows:
        if not r.get("is_subagent"):
            continue
        psid = str(r.get("parent_session_id") or "").strip()
        if psid in known_parent_ids:
            continue
        ptab = str(r.get("parent_tab_id") or "").strip()
        if not ptab and psid.startswith("gui-"):
            ptab = psid
        if not ptab or (psid and not psid.startswith("gui-")):
            continue
        pool = [
            p for p in gui_parents
            if tab_by_sid.get(str(p.get("session_id") or "")) == ptab
        ] or gui_parents
        sub_ts = float(r.get("created_at") or r.get("updated_at") or 0.0)
        spanning = [
            p for p in pool
            if (float(p.get("created_at") or p.get("updated_at") or 0.0) - 5.0)
            <= sub_ts
            <= (float(p.get("updated_at") or 0.0) + 60.0)
        ]
        if spanning:
            best = min(
                spanning,
                key=lambda p: abs(float(p.get("updated_at") or 0.0) - sub_ts),
            )
        else:
            earlier = [
                p for p in pool
                if float(p.get("created_at") or p.get("updated_at") or 0.0)
                <= sub_ts + 60.0
            ]
            cand = earlier or pool
            best = min(
                cand,
                key=lambda p: abs(float(p.get("updated_at") or 0.0) - sub_ts),
            )
        r["parent_session_id"] = str(best.get("session_id") or psid)
        r["parent_tab_id"] = ptab


def _resolve_session_status(session_id: str, meta: dict | None) -> str:
    """Resolve the normalized status string for a saved session row: live
    in-flight state from ``REGISTRY`` first, then persisted metadata, else
    ``'idle'``."""
    live = ""
    try:
        live = REGISTRY.live_status_for_session(session_id)
    except Exception:
        live = ""
    if live:
        return gui_core.normalize_session_status(live)
    m = meta if isinstance(meta, dict) else {}
    raw = str(m.get("last_status") or m.get("status") or "").strip()
    return gui_core.normalize_session_status(raw)


def _session_summary_dict(s, stats: dict | None = None) -> dict:
    """One SessionStore session as the GUI picker renders it (additive)."""
    meta = getattr(s, "metadata", None)
    st = stats if isinstance(stats, dict) else {}
    raw_tags = getattr(s, "tags", ()) or ()
    if isinstance(raw_tags, str):
        tags = [t for t in (raw_tags.split(",") if "," in raw_tags
                            else [raw_tags]) if str(t).strip()]
    else:
        try:
            tags = [str(t) for t in raw_tags]
        except TypeError:
            tags = []
    folder_name = str(getattr(s, "folder_name", "")
                      or getattr(s, "folder", "") or "")
    sub = _subagent_meta_fields(meta)
    parent_sid = str(getattr(s, "parent_session_id", "") or "")
    if not parent_sid:
        parent_sid = str(sub.get("parent_session_id") or "")
    meta_model = ""
    if isinstance(meta, dict):
        meta_model = str(meta.get("model") or "")
    worktree_path = str(getattr(s, "worktree_path", "") or "")
    worktree_status = str(
        st.get("worktree_status")
        or getattr(s, "worktree_status", "") or "")
    status_badge = str(
        st.get("status_badge")
        or getattr(s, "status_badge", "") or "")
    model = str(st.get("model") or meta_model or "")
    try:
        turn_count = int(st.get("turn_count") or 0)
    except (TypeError, ValueError):
        turn_count = 0
    row = {
        "session_id": s.session_id,
        "title": s.title,
        "mode": s.mode,
        "active_branch": s.active_branch,
        "head_turn_id": s.head_turn_id,
        "created_at": getattr(s, "created_at", s.updated_at),
        "updated_at": s.updated_at,
        "pinned": bool(s.pinned),
        "archived": bool(s.archived),
        "git_branch": s.git_branch,
        "pr_url": s.pr_url,
        "status": _resolve_session_status(s.session_id, meta),
        "review_ref": str((meta or {}).get("review_ref") or ""),
        "folder": folder_name,
        "folder_name": folder_name,
        "tags": tags,
        "parent_session_id": parent_sid,
        "worktree_path": worktree_path,
        "worktree_status": worktree_status,
        "status_badge": status_badge,
        "turn_count": turn_count,
        "model": model,
    }
    for key, value in sub.items():
        if key == "parent_session_id":
            continue
        row[key] = value
    return row

def _sessions_handoff(sid: str, body: dict):
    """`POST /api/sessions/<id>/handoff`: build the Ask/Scratchpad handoff."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    target_mode = str(body.get("target_mode") or "task").strip().lower()
    if target_mode not in ("task", "auto"):
        return 400, {"ok": False,
                     "detail": "target_mode must be 'task' or 'auto'."}
    root = _project_root()
    try:
        with session_store.SessionStore(root, read_only=True) as store:
            rec = store.get_session(sid)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
            payload = store.handoff_payload(rec.session_id,
                                            target_mode=target_mode)
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    payload["ok"] = True
    return 200, payload

def _q1(query, key: str, default: str = "") -> str:
    """First value of a `parse_qs` list parameter ('' when absent).

    Also accepts a plain scalar value so direct route invocations (tests and
    embedded clients) behave the same as HTTP parse_qs dictionaries.
    """
    vals = (query or {}).get(key)
    if vals is None:
        return default
    if isinstance(vals, (list, tuple)):
        return str(vals[0]) if vals else default
    return str(vals)

def _sessions_search(query, body=None):
    """`GET /api/sessions/search`: FTS5 search over turn content + titles."""
    from .. import session_store
    q = _q1(query, "q").strip()
    if not q:
        return 400, {"ok": False, "detail": "A ?q= search query is required."}
    scope = _q1(query, "scope", "repo").strip() or "repo"
    branch = (_q1(query, "branch").strip()
              or _q1(query, "git_branch").strip())
    pr = _q1(query, "pr").strip()
    folder = _q_opt(query, "folder")
    if folder is not None:
        folder = folder.strip()
        if folder == "__unfiled__":
            folder = ""
    tag = _q1(query, "tag").strip()
    model = _q1(query, "model").strip()
    project_root_raw = _q1(query, "project_root").strip()
    archived_mode, include_archived, only_archived = _parse_archived_filter(
        _q1(query, "archived", "0"))
    limit = _parse_int_param(_q1(query, "limit", "100"), 100, minimum=1, maximum=1000)
    offset = _parse_int_param(_q1(query, "offset", "0"), 0, minimum=0, maximum=100_000)
    root = _project_root()
    want_root = None
    if project_root_raw:
        try:
            root = Path(project_root_raw).expanduser().resolve()
            want_root = root.resolve().as_posix()
        except OSError:
            root = project_root_raw
    try:
        roots = session_store.discover_stores(root, scope=scope)
        hits: list[dict] = []
        seen: set[tuple] = set()
        fetch_cap = max(offset + limit + 1, 2000 if only_archived else 500)
        for r in roots:
            with session_store.SessionStore(r, read_only=True) as store:
                raw_hits = []
                for h in store.search(
                        q, limit=fetch_cap,
                        include_archived=include_archived,
                        git_branch=branch, pr_url=pr,
                        folder=folder, tag=tag, model=model):
                    if only_archived and not h.archived:
                        continue
                    if want_root:
                        try:
                            hit_root = Path(h.project_root).resolve().as_posix()
                        except (OSError, TypeError, ValueError):
                            hit_root = str(h.project_root or "")
                        if hit_root != want_root:
                            continue
                    raw_hits.append(h)
                stats = (store.session_stats(
                    list({h.session_id for h in raw_hits}))
                    if raw_hits else {})
                for h in raw_hits:
                    key = (h.session_id, h.turn_id, h.role)
                    if key in seen:
                        continue
                    seen.add(key)
                    h_meta = getattr(h, "metadata", None)
                    sub = _subagent_meta_fields(h_meta)
                    parent_sid = str(getattr(h, "parent_session_id", "") or "")
                    if not parent_sid:
                        parent_sid = str(sub.get("parent_session_id") or "")
                    st = stats.get(h.session_id) or {}
                    row = {
                        "session_id": h.session_id,
                        "title": h.title,
                        "mode": h.mode,
                        "project_root": h.project_root,
                        "git_branch": h.git_branch,
                        "pr_url": h.pr_url,
                        "pinned": h.pinned,
                        "archived": h.archived,
                        "updated_at": h.updated_at,
                        "turn_id": h.turn_id,
                        "role": h.role,
                        "snippet": h.snippet,
                        "rank": h.rank,
                        "status": _resolve_session_status(h.session_id, h_meta),
                        "folder": getattr(h, "folder_name", ""),
                        "folder_name": getattr(h, "folder_name", ""),
                        "tags": list(getattr(h, "tags", ()) or ()),
                        "model": (str(getattr(h, "model", "") or "")
                                  or str(st.get("model") or "")),
                        "parent_session_id": parent_sid,
                        "worktree_path": str(getattr(h, "worktree_path", "") or ""),
                        "worktree_status": (
                            str(getattr(h, "worktree_status", "") or "")
                            or str(st.get("worktree_status") or "")),
                        "status_badge": (
                            str(getattr(h, "status_badge", "") or "")
                            or str(st.get("status_badge") or "")),
                        "turn_count": int(st.get("turn_count") or 0),
                    }
                    for k, v in sub.items():
                        if k == "parent_session_id":
                            continue
                        row[k] = v
                    hits.append(row)
        total = len(hits)
        page_hits = hits[offset:offset + limit]
        _resolve_legacy_subagent_parents(page_hits)
        _annotate_fork_links(page_hits)
        has_more = (offset + limit) < total
        return 200, {
            "ok": True,
            "query": q,
            "hits": page_hits,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
            "next_offset": (offset + limit) if has_more else None,
            "archived": archived_mode,
        }
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}

def _sessions_folders_get(query, body=None):
    """`GET /api/sessions/folders`: folder names + session counts (read-only)."""
    from .. import session_store
    root = _project_root()
    try:
        with session_store.SessionStore(root, read_only=True) as store:
            folders = store.folder_counts()
        return 200, {"ok": True, "folders": folders, "count": len(folders)}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_folders_post(body: dict):
    """`POST /api/sessions/folders`: create/rename/delete/list folders."""
    from .. import session_store
    body = body or {}
    action = str(body.get("action") or "list").strip().lower() or "list"
    root = _project_root()
    if action == "list":
        return _sessions_folders_get({}, body)
    try:
        with session_store.SessionStore(root) as store:
            if action == "create":
                name = str(body.get("name") or body.get("folder")
                           or body.get("folder_name") or "").strip()
                if not name:
                    return 400, {"ok": False,
                                 "detail": "A folder name is required."}
                ok = store.create_folder(name)
                folders = store.folder_counts()
                return 200, {"ok": True, "action": action, "created": bool(ok),
                             "name": name, "folders": folders,
                             "count": len(folders)}
            if action == "rename":
                old = str(body.get("name") or body.get("old")
                          or body.get("old_name") or "").strip()
                new = str(body.get("new_name") or body.get("new")
                          or "").strip()
                if not old or not new:
                    return 400, {"ok": False,
                                 "detail": "name and new_name are required."}
                ok = store.rename_folder(old, new)
                folders = store.folder_counts()
                if not ok:
                    return 404, {"ok": False,
                                 "detail": f"no such folder {old!r}",
                                 "folders": folders, "count": len(folders)}
                return 200, {"ok": True, "action": action,
                             "renamed": True, "name": new,
                             "folders": folders, "count": len(folders)}
            if action == "delete":
                name = str(body.get("name") or body.get("folder")
                           or body.get("folder_name") or "").strip()
                if not name:
                    return 400, {"ok": False,
                                 "detail": "A folder name is required."}
                ok = store.delete_folder(name)
                folders = store.folder_counts()
                return 200, {"ok": True, "action": action,
                             "deleted": bool(ok), "name": name,
                             "folders": folders, "count": len(folders)}
        return 400, {"ok": False,
                     "detail": f"unknown folder action {action!r}"}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_folder_post(sid: str, body: dict):
    """`POST /api/sessions/<id>/folder`: set or clear a session's folder."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    body = body or {}
    if "folder" in body:
        folder = body.get("folder")
    elif "folder_name" in body:
        folder = body.get("folder_name")
    else:
        return 400, {"ok": False, "detail": "folder or folder_name is required."}
    folder = "" if folder is None else str(folder)
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.set_folder(sid, folder)
            if rec is None:
                return 404, {"ok": False,
                             "detail": f"no such session {sid!r}"}
            stats = store.session_stats([rec.session_id])
        return 200, {"ok": True,
                     "session": _session_summary_dict(
                         rec, stats.get(rec.session_id))}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_tags_post(sid: str, body: dict):
    """`POST /api/sessions/<id>/tags`: `{add, remove, tags}` tag updates."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    body = body or {}
    has_add = "add" in body
    has_remove = "remove" in body
    has_set = "tags" in body
    if not (has_add or has_remove or has_set):
        return 400, {"ok": False,
                     "detail": "tags, add or remove is required."}
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.get_session(sid)
            if rec is None:
                return 404, {"ok": False,
                             "detail": f"no such session {sid!r}"}
            sid = rec.session_id
            if has_set:
                rec = store.set_tags(sid, body.get("tags") or [])
            if has_add and not has_set:
                rec = store.add_tags(sid, body.get("add") or [])
            elif has_add and has_set:
                rec = store.add_tags(sid, body.get("add") or [])
            if has_remove:
                rec = store.remove_tags(sid, body.get("remove") or [])
            if rec is None:
                rec = store.get_session(sid)
            if rec is None:
                return 404, {"ok": False,
                             "detail": f"no such session {sid!r}"}
            stats = store.session_stats([sid])
        return 200, {"ok": True,
                     "session": _session_summary_dict(
                         rec, stats.get(sid))}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_tag_post(sid: str, body: dict):
    """`POST /api/sessions/<id>/tag` alias: `{action, tag}` or `{tags}`."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    body = body or {}
    action = str(body.get("action") or "").strip().lower()
    tag_single = body.get("tag")
    tags_val = body.get("tags")
    values: list = []
    if tags_val is not None:
        values = list(tags_val) if isinstance(tags_val, (list, tuple, set)) \
            else [tags_val]
    if not values and tag_single is not None:
        values = [tag_single]
    if not action:
        if tags_val is not None:
            action = "set"
        elif tag_single is not None:
            action = "set"
        else:
            return 400, {"ok": False, "detail": "tag or tags is required."}
    if action not in ("add", "rm", "remove", "set"):
        return 400, {"ok": False,
                     "detail": f"unknown tag action {action!r}"}
    if not values and action != "set":
        return 400, {"ok": False, "detail": "A tag is required."}
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            if action == "add":
                rec = store.add_tags(sid, values)
            elif action in ("rm", "remove"):
                rec = store.remove_tags(sid, values)
            else:
                rec = store.set_tags(
                    sid, values if tags_val is not None
                    else ([tag_single] if tag_single is not None else []))
            if rec is None:
                return 404, {"ok": False,
                             "detail": f"no such session {sid!r}"}
            stats = store.session_stats([rec.session_id])
        return 200, {"ok": True,
                     "session": _session_summary_dict(
                         rec, stats.get(rec.session_id))}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_bulk_post(body: dict):
    """`POST /api/sessions/bulk`: bulk archive/delete/pin/folder/tag."""
    from .. import session_store
    body = body or {}
    action = str(body.get("action") or "").strip().lower()
    if not action:
        return 400, {"ok": False, "detail": "An action is required."}
    ids = body.get("session_ids")
    if ids is None:
        ids = body.get("ids") or []
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, (list, tuple, set)):
        return 400, {"ok": False,
                     "detail": "session_ids must be a list."}
    kw: dict = {}
    for key in ("folder", "folder_name", "tag", "tags"):
        if key in body:
            kw[key] = body.get(key)
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            result = store.bulk_action(ids, action, **kw)
        return 200, {**result, "ok": True}
    except ValueError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_hygiene_get(query, body=None):
    """`GET /api/sessions/hygiene`: read-only `.pedacito/` hygiene report."""
    from .. import session_store
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project first."}
    session_ids = None
    raw_ids = _q1(query, "session_ids").strip()
    if raw_ids:
        session_ids = [s.strip() for s in raw_ids.split(",") if s.strip()]
    scratch_days = _q1(query, "scratch_max_age_days", "7")
    try:
        scratch_val = float(scratch_days) if str(scratch_days).strip() else 7
    except ValueError:
        scratch_val = 7
    try:
        report = session_store.hygiene_cleanup(
            root, dry_run=True, session_ids=session_ids,
            scratch_max_age_days=scratch_val)
        return 200, {"ok": True, "root": str(root), **report}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _int_or_float(value, default):
    try:
        if isinstance(default, int) and not isinstance(default, bool):
            return int(value)
        return float(value)
    except (TypeError, ValueError):
        return default


def _sessions_gc_post(body: dict):
    """`POST /api/sessions/gc`: safe combined DB gc + hygiene cleanup.

    Default is a non-mutating dry run. Apply happens only when `dry_run` is
    false AND `confirm` is true (or `apply` is true).
    """
    from .. import session_store
    body = body or {}
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project first."}
    apply_flag = "apply" in body and _truthy(body.get("apply"))
    confirm = "confirm" in body and _truthy(body.get("confirm"))
    if "dry_run" in body:
        dry_run = _truthy(body.get("dry_run"), default=True)
    else:
        dry_run = not apply_flag
    do_apply = (not dry_run) and (confirm or apply_flag)
    gc_kwargs: dict = {}
    for key, default in (
        ("auto_archive_days", 30),
        ("tool_output_gc_days", 14),
        ("scratch_max_age_days", 7),
        ("tool_output_max_chars", 400),
    ):
        if key in body and body.get(key) is not None:
            gc_kwargs[key] = _int_or_float(body.get(key), default)
    scratch_days = gc_kwargs.get("scratch_max_age_days", 7)
    session_ids = body.get("session_ids")
    if isinstance(session_ids, str):
        session_ids = [s.strip() for s in session_ids.split(",") if s.strip()]
    try:
        if do_apply:
            with session_store.SessionStore(root) as store:
                gc_report = store.gc(dry_run=False, **gc_kwargs)
        else:
            sidecars: list[Path] = []
            sidecars_existed: dict[Path, bool] = {}
            try:
                db_path = session_store.state_dir(root, session_store.DB_NAME)
                sidecars = [Path(str(db_path) + s) for s in ("-wal", "-shm")]
                sidecars_existed = {p: p.exists() for p in sidecars}
            except Exception:
                sidecars = []
            try:
                with session_store.SessionStore(root, read_only=True) as store:
                    gc_report = store.gc(dry_run=True, **gc_kwargs)
            finally:
                for path in sidecars:
                    if sidecars_existed.get(path):
                        continue
                    try:
                        if path.exists():
                            path.unlink()
                    except OSError:
                        pass
        hygiene_report = session_store.hygiene_cleanup(
            root, dry_run=not do_apply, session_ids=session_ids,
            scratch_max_age_days=scratch_days)
        gc_dict = dataclasses.asdict(gc_report)
        payload: dict = {
            "ok": True,
            "dry_run": not do_apply,
            "applied": bool(do_apply),
            "gc": gc_dict,
            "hygiene": hygiene_report,
        }
        if "dry_run" in body and not dry_run and not do_apply:
            payload["confirm_required"] = True
        payload.update(gc_dict)
        payload["dry_run"] = not do_apply
        for key, value in hygiene_report.items():
            if key == "dry_run":
                continue
            payload[key] = value
        return 200, payload
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _sessions_rename(sid: str, body: dict):
    """`POST /api/sessions/<id>/rename`: `{"title": "..."}`."""
    from .. import session_store
    title = str((body or {}).get("title") or "").strip()
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    if not title:
        return 400, {"ok": False, "detail": "A title is required."}
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.rename_session(sid, title)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
            stats = store.session_stats([rec.session_id])
        return 200, {"ok": True, "session": _session_summary_dict(
            rec, stats.get(rec.session_id))}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}


def _gui_tab_rename(sid: str, body: dict):
    """`POST /api/sessions/gui-tab/<id>/rename`: `{"title": "..."}`.

    WP-9902 Part A: inline rename for the horizontal session tab bar. GUI tab
    ids live in the in-memory GUI SessionRegistry (`gui-*`), a different id
    space from SessionStore sessions, so they get their own additive route
    instead of being 404'd by the store rename. The title is kept on the
    registry State, so `/api/gui/sessions` keeps serving it across page
    reloads (browser and the PySide6 desktop webview share this route)."""
    title = str((body or {}).get("title") or "").strip()[:120]
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    if not title:
        return 400, {"ok": False, "detail": "A title is required."}
    if not _agent_sid_ok(sid):
        return 400, {"ok": False, "detail": "bad session id"}
    st = REGISTRY.get(sid, create=False)
    if st is None:
        return 404, {"ok": False, "detail": f"no such open tab {sid!r}"}
    st.title = title
    return 200, {"ok": True, "session_id": sid, "title": title,
                 "active_session_id": REGISTRY.active_id(),
                 "sessions": REGISTRY.list_summaries()}

def _sessions_pin(sid: str, body: dict):
    """`POST /api/sessions/<id>/pin`: `{"pinned": true|false}`."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    pinned = bool((body or {}).get("pinned", False))
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.set_pinned(sid, pinned)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
            stats = store.session_stats([rec.session_id])
        return 200, {"ok": True, "session": _session_summary_dict(
            rec, stats.get(rec.session_id))}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}

def _sessions_archive(sid: str, body: dict):
    """`POST /api/sessions/<id>/archive`: `{"archived": true|false}`."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    archived = bool((body or {}).get("archived", False))
    root = _project_root()
    try:
        with session_store.SessionStore(root) as store:
            rec = store.set_archived(sid, archived)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
            stats = store.session_stats([rec.session_id])
        return 200, {"ok": True, "session": _session_summary_dict(
            rec, stats.get(rec.session_id))}
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}

def _sessions_profile(sid: str, body: dict):
    """`POST /api/sessions/<id>/profile`: per-session 1-click profile/model
    override, isolated to that tab (never sibling tabs or USER_CONFIG)."""
    target = REGISTRY.get(sid, create=False)
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    profile = str((body or {}).get("profile") or "").strip()
    model = str((body or {}).get("model") or "").strip()
    # Absolute import: bind_routes() rebinds this function with the server
    # namespace, so a relative import would not resolve here.
    from pedacito import model_policy as _model_policy
    try:
        result = jobs.switch_session_profile(target, profile, model=model)
    except ConfigError as exc:
        return 400, {"ok": False, "detail": str(exc)}
    except _model_policy.ModelPolicyError as exc:
        # WP-9701: a hard-invariant refusal (local_only vs hosted, spend cap,
        # fixed-model pin) is a blocked-before-dispatch refusal: clean 400
        # with predispatch metadata, never a 500 traceback, never a silent
        # success. The invariant still refuses.
        from pedacito import predispatch as _predispatch
        detail = str(exc).strip() or "model policy denied this profile switch"
        return 400, {"ok": False, "detail": detail,
                     **_predispatch.banner_fields()}
    return 200, result

def _sessions_queue_get(sid: str):
    """`GET /api/sessions/<id>/queue`: the tab's queued prompts (redacted)."""
    target = REGISTRY.get(sid, create=False)
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    return 200, {"ok": True, "session_id": sid,
                 "queue": target.list_prompt_queue()}

_QUEUEABLE_MODES = frozenset({"auto-route", "ask", "task", "auto", "plan"})


def _normalize_queue_mode(mode) -> str:
    """Canonical queued mode; `explain`/`ask` are read-only Q&A. Raises
    ``ValueError`` for anything else -- a queued request is NEVER silently
    coerced to Task, and `new` (a workspace switch, not a follow-up) is refused
    visibly (WP-9103 item 7)."""
    mode = str(mode or "task").strip().lower() or "task"
    if mode == "explain":
        mode = "ask"
    if mode not in _QUEUEABLE_MODES:
        raise ValueError(
            f"Unsupported queued mode {mode!r}. Use Ask, Task, Auto or Plan.")
    return mode


def _validate_queue_attachments(attachments) -> None:
    """Reject invalid image attachments at enqueue with a recoverable error.

    Reuses the same strict image splitter dispatch runs, so a queued request
    can never hold a broken image that later disappears silently."""
    jobs._split_queued_attachments(list(attachments or []))


def _queue_options(options, mode: str) -> dict:
    """The complete, JSON-safe option set carried by one queued request.

    ``plan`` is always read-only; ``auto`` canonicalises ``plan_only``/``apply``
    at enqueue so dispatch can never flip a Plan-only request back to writing."""
    out: dict = {}
    for key, value in (options or {}).items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            out[str(key)] = value
        elif isinstance(value, (list, tuple)):
            out[str(key)] = [v for v in value
                             if isinstance(v, (str, int, float, bool))]
    if mode == "plan":
        out["plan_only"] = True
        out["apply"] = False
    elif mode == "auto":
        out["plan_only"] = bool(out.get("plan_only"))
        out["apply"] = not out["plan_only"]
    return out


def _enqueue_immutable(target, sid: str, text: str, mode: str, body: dict) -> dict:
    """Enqueue ONE complete, immutable request in a single locked operation.

    Bound to project/root, session, thread and active profile (the context
    fingerprint), plus the full option set, pins and validated attachments.
    Nothing is published before the whole item is in place, so a finishing
    worker can never take a half-built request."""
    pinned = [str(p) for p in (body.get("pinned") or []) if p]
    attachments = [dict(a) for a in (body.get("attachments") or [])
                   if isinstance(a, dict)]
    creative = bool(body.get("creative", False))
    options = _queue_options(body.get("options") or {}, mode)
    profile = str(body.get("profile") or "").strip()
    context = jobs.queue_context_fingerprint(target)
    with target.lock:
        if len(target.prompt_queue) >= MAX_QUEUED_PROMPTS:
            raise QueueFullError(
                f"Queue is full ({MAX_QUEUED_PROMPTS} prompts).")
        item = {
            "id": f"q_{uuid.uuid4().hex[:8]}",
            "text": text,
            "mode": mode,
            "created_at": time.time(),
            "pinned": pinned,
            "attachments": attachments,
            "creative": creative,
            "options": options,
            "profile": profile,
            "context": context,
        }
        target.prompt_queue.append(item)
    target._publish_queue()
    return target._queue_item_view(item)


def _sessions_queue_post(sid: str, body: dict):
    """`POST /api/sessions/<id>/queue`: enqueue (default) / edit / cancel / clear."""
    target = REGISTRY.get(sid, create=False)
    if target is None:
        return 404, {"ok": False, "detail": f"unknown session {sid!r}"}
    action = str((body or {}).get("action") or "enqueue").strip().lower() \
        or "enqueue"
    if action == "enqueue":
        text = str((body or {}).get("text") or "").strip()
        attachments = list((body or {}).get("attachments") or [])
        if not text and not attachments:
            return 400, {"ok": False,
                         "detail": "A non-empty prompt or an attachment is "
                                   "required."}
        try:
            mode = _normalize_queue_mode((body or {}).get("mode"))
            _validate_queue_attachments(attachments)
            item = _enqueue_immutable(target, sid, text, mode, body or {})
        except QueueFullError as exc:
            return 429, {"ok": False, "detail": str(exc)}
        except (ValueError, OSError) as exc:
            return 400, {"ok": False, "detail": str(exc)}
        return 200, {"ok": True, "session_id": sid, "item": item,
                     "queue": target.list_prompt_queue()}
    if action == "edit":
        item_id = str((body or {}).get("item_id")
                      or (body or {}).get("id") or "").strip()
        text = str((body or {}).get("text") or "").strip()
        if not item_id:
            return 400, {"ok": False, "detail": "An item_id is required."}
        if not text:
            return 400, {"ok": False, "detail": "A non-empty text is required."}
        item = target.edit_queued_prompt(item_id, text)
        if item is None:
            return 404, {"ok": False,
                         "detail": f"no such queued prompt {item_id!r}"}
        return 200, {"ok": True, "session_id": sid, "item": item,
                     "queue": target.list_prompt_queue()}
    if action == "cancel":
        item_id = str((body or {}).get("item_id")
                      or (body or {}).get("id") or "").strip()
        if not item_id:
            return 400, {"ok": False, "detail": "An item_id is required."}
        if not target.cancel_queued_prompt(item_id):
            return 404, {"ok": False,
                         "detail": f"no such queued prompt {item_id!r}"}
        return 200, {"ok": True, "session_id": sid,
                     "queue": target.list_prompt_queue()}
    if action == "clear":
        n = target.clear_prompt_queue()
        return 200, {"ok": True, "session_id": sid, "cleared": n,
                     "queue": target.list_prompt_queue()}
    if action in ("reorder", "move"):
        item_id = str((body or {}).get("item_id")
                      or (body or {}).get("id") or "").strip()
        if not item_id:
            return 400, {"ok": False, "detail": "An item_id is required."}
        if not any(str(i.get("id") or i.get("item_id")) == item_id
                   for i in target.list_prompt_queue()):
            return 404, {"ok": False,
                         "detail": f"no such queued prompt {item_id!r}"}
        direction = (body or {}).get("direction")
        to_index = (body or {}).get("to_index")
        index = (body or {}).get("index")
        try:
            if to_index is not None:
                to_index = int(to_index)
            if index is not None:
                index = int(index)
        except (TypeError, ValueError):
            return 400, {"ok": False, "detail": "index must be an integer."}
        changed = target.reorder_prompt_queue(
            item_id, direction, index=index, to_index=to_index)
        return 200, {"ok": True, "session_id": sid, "reordered": bool(changed),
                     "queue": target.list_prompt_queue()}
    return 400, {"ok": False, "detail": f"unknown queue action {action!r}"}

def _sessions_import_summary(sid: str, body: dict):
    """`POST /api/sessions/<id>/import-summary`: the bounded, redacted summary
    a `@session:<id>` pin injects. Looks in the project store, then the global
    store; never returns raw turns."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    limit = (body or {}).get("max_chars", session_store.SUMMARY_DEFAULT_CHARS)
    root = _project_root()
    try:
        with session_store.SessionStore(root, read_only=True) as store:
            res = store.distill_summary(sid, max_chars=limit)
        if not res.get("ok"):
            with session_store.SessionStore(None, read_only=True) as store:
                res = store.distill_summary(sid, max_chars=limit)
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    if not res.get("ok"):
        return 404, {"ok": False, "detail": f"no such session {sid!r}"}
    return 200, {
        "ok": True,
        "session_id": res["session_id"],
        "title": res["title"],
        "mode": res["mode"],
        "git_branch": res["git_branch"],
        "summary": res["summary"],
        "char_count": res["char_count"],
        "truncated": res["truncated"],
    }

def _sessions_open(sid: str, body: dict):
    """`POST /api/sessions/<id>/open`: load a session's turns into a matching
    or fresh GUI thread so the user can resume it without clobbering the old
    conversation (CORE-05 / F-02)."""
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    branch = str((body or {}).get("branch") or "").strip()
    result = STATE.import_session_turns(sid, branch=branch)
    if not result.get("ok"):
        if result.get("busy"):
            return 409, result
        code = 404 if "no such session" in str(result.get("detail") or "") \
            else 400
        return code, result
    if STATE.review is not None and not STATE.review.outcome:
        result["review"] = STATE.review_meta_brief()
        result["status"] = "waiting_review"
    return 200, result

def _sessions_fork(sid: str, body: dict):
    """`POST /api/sessions/<id>/fork`: fork a branch from a turn (or head)."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    from_turn = str((body or {}).get("from_turn")
                    or (body or {}).get("turn_id") or "").strip()
    branch = str((body or {}).get("branch") or "").strip()
    want_open = bool((body or {}).get("open", False))
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project first."}
    with STATE.lock:
        active_job = STATE.job is not None and STATE.job.active
        active_rec = STATE.threads.get(STATE.thread_id) or {}
        active_linked = str(active_rec.get("session_store_id") or "") == sid
    if active_job and (active_linked or want_open):
        return 409, {"ok": False,
                     "detail": "A job is running on this session. Stop it before forking."}
    try:
        with session_store.SessionStore(root) as store:
            rec = store.get_session(sid)
            if rec is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
            if not branch:
                branch = f"fork-{int(time.time())}-{uuid.uuid4().hex[:4]}"
            branch = store.fork_branch(
                rec.session_id, branch, from_turn_id=from_turn or None,
                checkpoint_id=str(body.get("checkpoint_id") or ""))
            store.switch_branch(rec.session_id, branch.branch_name)
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    payload = {"ok": True, "session_id": rec.session_id,
               "branch": branch.branch_name,
               "head_turn_id": branch.head_turn_id,
               "fork_turn_id": branch.fork_turn_id}
    if active_linked or want_open:
        reopened = STATE.import_session_turns(
            rec.session_id, branch=branch.branch_name)
        if reopened.get("ok"):
            payload["reopened"] = True
            payload["thread_id"] = reopened.get("thread_id", "")
            payload["turns"] = reopened.get("turns", 0)
    return 200, payload

def _sessions_delete(sid: str, body: dict):
    """`POST /api/sessions/<id>/delete`: delete via `SessionStore.delete_session`
    and reconcile linked GUI thread JSONs and pending mirrors."""
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    root = _project_root()
    with STATE.lock:
        active_job = STATE.job is not None and STATE.job.active
        active_rec = STATE.threads.get(STATE.thread_id) or {}
        if active_job and str(active_rec.get("session_store_id") or "") == sid:
            return 409, {"ok": False,
                         "detail": "Stop the running job before deleting this session."}
    try:
        deleted, removed_threads = gui_core.delete_store_session_and_reconcile(
            root, sid)
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    if not deleted:
        return 404, {"ok": False, "detail": f"no such session {sid!r}"}
    return 200, {"ok": True, "deleted": sid, "removed_threads": removed_threads}

def _render_export(sess, turns, fmt: str) -> str:
    """Shareable Markdown or JSON transcript for `_sessions_export`.

    WP-9704: sessions.db now preserves the user's own filesystem paths for
    local readability/searchability, so every exported string must pass the
    export scrubber (secrets + private paths) here rather than relying on the
    storage copy to be pre-masked."""
    from pedacito import safety as safety_mod

    def clean(value):
        if isinstance(value, str):
            return safety_mod.redact_for_export(value)
        if isinstance(value, dict):
            return {clean(str(k)): clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        return value

    if fmt == "json":
        rows = [{"role": t.role, "content": clean(t.content),
                 "turn_id": t.turn_id, "model": clean(t.model),
                 "profile": clean(t.profile),
                 "created_at": t.created_at,
                 "checkpoint_id": t.checkpoint_id}
                for t in turns]
        data = {"session_id": sess.session_id, "title": clean(sess.title),
                "mode": clean(sess.mode),
                "git_branch": clean(sess.git_branch),
                "active_branch": clean(sess.active_branch), "turns": rows}
        return json.dumps(data, ensure_ascii=False, indent=2)
    lines = [f"# {clean(sess.title) or '(untitled)'}", "",
             f"session: {sess.session_id}  mode: {clean(sess.mode)}", ""]
    for t in turns:
        label = {"user": "User", "assistant": "Assistant", "system": "System",
                 "tool": "Tool", "summary": "Summary"}.get(t.role, t.role)
        lines.append(f"## {label}")
        lines.append("")
        lines.append(clean(t.content))
        lines.append("")
    return "\n".join(lines)

def _sessions_export(sid: str, query):
    """`GET /api/sessions/<id>/export?format=md|json`: redacted transcript."""
    from .. import session_store
    if not sid:
        return 400, {"ok": False, "detail": "A session id is required."}
    fmt = _q1(query, "format", "md").strip().lower() or "md"
    if fmt not in ("md", "json"):
        fmt = "md"
    branch = _q1(query, "branch").strip()
    root = _project_root()
    try:
        with session_store.SessionStore(root, read_only=True) as store:
            sess = store.get_session(sid)
            if sess is None:
                return 404, {"ok": False, "detail": f"no such session {sid!r}"}
            turns = store.lineage(sess.session_id, branch_name=branch or None)
            content = _render_export(sess, turns, fmt)
    except Exception as exc:
        return 400, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    return 200, {"ok": True, "session_id": sess.session_id, "format": fmt,
                 "filename": f"session-{sid}.{fmt}", "content": content}

def _usage_daemon_report(sid: str, query) -> tuple[int, dict]:
    """Use the daemon's own authenticated session authorization."""
    scope = _q1(query, "scope", "session").strip().lower() or "session"
    if scope != "session":
        return 403, {"ok": False,
                     "detail": "daemon usage export is limited to its authorized session scope"}
    timezone = _q1(query, "timezone", "UTC") or "UTC"
    code, res = _agent_call(
        "GET", f"/v1/sessions/{quote(sid, safe='')}/usage"
        f"?scope=session&timezone={quote(timezone, safe='')}")
    if code is None:
        return 503, res
    if code != 200:
        return code or 503, {"ok": False,
                             "detail": (res or {}).get("error")
                             or (res or {}).get("detail") or f"status {code}"}
    report = {k: v for k, v in (res or {}).items() if k != "ok"}
    return 200, report


def _usage_authorized_sessions(root, sid: str) -> set[str]:
    """Active GUI thread plus its durable descendants; never sibling tabs."""
    from .. import session_store, usage_reporting as ur
    with STATE.lock:
        if STATE.root != root:
            raise ur.UsageAuthorizationError("requested project is not active")
        active = STATE.threads.get(STATE.thread_id) or {}
        owner = str(active.get("session_store_id") or STATE.session_id or "")
    with session_store.SessionStore(root, read_only=True) as store:
        records = store.list_sessions(limit=10000, include_archived=True)
        if store.get_session(sid) is None:
            raise LookupError("no such session")
    parents = {}
    for rec in records:
        meta = getattr(rec, "metadata", None) or {}
        parents[str(rec.session_id)] = str(
            meta.get("parent_store_id") or meta.get("parent_session_id") or "")
    authorized = {owner} if owner else set()
    changed = True
    while changed:
        changed = False
        for child, parent in parents.items():
            if parent in authorized and child not in authorized:
                authorized.add(child)
                changed = True
    if sid not in authorized:
        raise ur.UsageAuthorizationError(
            "requested session is not the active thread or its descendant")
    return authorized


def _usage_local_report(sid: str, query) -> tuple[int, dict]:
    """Authorize a SessionStore session, then project its own ledger rows."""
    from .. import instance_paths, session_store, usage_reporting as ur
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project first."}
    scope = _q1(query, "scope", "session").strip().lower() or "session"
    if scope in ("project", "campaign"):
        return 403, {"ok": False,
                     "detail": f"{scope} scope is not authorized for this session"}
    if scope not in ("session", "tree"):
        return 400, {"ok": False, "detail": "scope must be session or tree"}
    timezone = _q1(query, "timezone", "UTC") or "UTC"
    tree = _q1(query, "tree", "").strip()
    try:
        authorized = _usage_authorized_sessions(root, sid)
        with session_store.SessionStore(root, read_only=True) as store:
            store_session_ids = {
                str(rec.session_id)
                for rec in store.list_sessions(limit=10000, include_archived=True)
            }
        foreign_store_ids = store_session_ids - authorized
        billing_dir = (instance_paths.project_state_dir(root) / "billing").resolve()
        if not billing_dir.is_dir():
            return 404, {"ok": False, "detail": "no authorized usage ledger"}
        candidates = []
        for path in sorted(billing_dir.glob("*.json")):
            try:
                real = path.resolve()
                if not real.is_relative_to(billing_dir) or not real.is_file():
                    continue
                data = json.loads(real.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
            root_id = str(data.get("root_task_id") or "")
            owned = (root_id == sid or str(data.get("session_id") or "") == sid
                     or any(sid in (str(e.get("session_id") or ""),
                                    str(e.get("child_id") or ""),
                                    str(e.get("root_task_id") or ""))
                            for e in entries))
            if owned:
                # SessionStore contains GUI threads, not SessionContext
                # subagents.  Authorize the latter only through durable
                # root/parent/retry lineage rooted at an authorized thread.
                # The fixed point also covers grandchildren and retries.
                active_entry = next((entry for entry in entries if sid in {
                    str(entry.get("session_id") or ""),
                    str(entry.get("child_id") or ""),
                }), None)
                active_project = str(
                    data.get("project_id")
                    or (active_entry or {}).get("project_id") or "")
                active_campaign = str(
                    data.get("campaign_id")
                    or (active_entry or {}).get("campaign_id") or "")
                lineage_nodes = set(authorized) | {sid}
                lineage_roots: set[str] = set()
                authorized_entries: set[int] = set()
                changed = True
                while changed:
                    changed = False
                    for index, entry in enumerate(entries):
                        direct = {
                            str(entry.get(key) or "")
                            for key in ("session_id", "child_id")
                        } - {""}
                        entry_root = str(entry.get("root_task_id") or root_id)
                        parent = str(entry.get("parent_task_id") or "")
                        retry = str(entry.get("retry_of") or "")
                        project = str(entry.get("project_id") or "")
                        campaign = str(entry.get("campaign_id") or "")
                        scope_ok = (
                            (not active_project or not project
                             or project == active_project)
                            and (not active_campaign or not campaign
                                 or campaign == active_campaign)
                        )
                        foreign_store = bool(direct & foreign_store_ids)
                        direct_ok = (scope_ok and not foreign_store
                                     and bool(direct & lineage_nodes))
                        descendant_ok = (scope_ok and not foreign_store
                                         and bool(direct) and (
                            entry_root in lineage_nodes
                            or parent in lineage_nodes
                            or retry in lineage_nodes
                            or parent in lineage_roots
                            or retry in lineage_roots
                        ))
                        # Pre-dispatch refusals and other anonymous/root-owned
                        # rows carry no direct session/child identifier, so
                        # they cannot expose another session's totals.  They
                        # belong to the same root/project/campaign and are
                        # allowed for both session and tree scopes.  Rows with
                        # direct foreign ids or foreign store sessions are
                        # still refused by direct_ok/descendant_ok above.
                        anonymous_ok = (
                            not direct and scope_ok
                            and entry_root in (root_id, sid)
                            and entry_root in (lineage_nodes | lineage_roots)
                        )
                        if not (direct_ok or descendant_ok or anonymous_ok):
                            continue
                        if index not in authorized_entries:
                            authorized_entries.add(index)
                            changed = True
                        new_nodes = direct - lineage_nodes
                        if new_nodes:
                            lineage_nodes.update(new_nodes)
                            changed = True
                        # A root becomes a parent-lineage anchor only when an
                        # authorized direct row establishes that relationship;
                        # a foreign row merely sharing the root is not enough.
                        if direct_ok and entry_root and entry_root not in lineage_roots:
                            lineage_roots.add(entry_root)
                            changed = True
                if len(authorized_entries) != len(entries):
                    raise ur.UsageAuthorizationError(
                        "shared ledger contains unauthorized session totals; "
                        "use an authorized tree export")
                candidates.append((real.stat().st_mtime, real, root_id))
        if not candidates:
            return 404, {"ok": False,
                         "detail": "no authorized usage ledger for this session"}
        _mtime, ledger_path, root_id = sorted(candidates)[-1]
        root_id = root_id or sid
        if scope == "tree":
            selected = tree or root_id
            # A tree report can contain descendants/siblings.  Never allow a
            # caller to select a root merely because it appears in the ledger.
            if selected not in (sid, root_id):
                return 403, {"ok": False,
                             "detail": "requested tree is not authorized for this session"}
            root_id = selected
        ledger = session_ctx.read_only_ledger(ledger_path)
        report = ur.project_usage(
            ledger,
            ur.UsageQuery(
                session_id=sid if scope == "session" else "",
                root_task_id=root_id,
                scope=scope,
                timezone=timezone,
            ))
        # Defense in depth: detail/export is the allowlisted public projection,
        # never the raw ledger (which can contain prompts and private paths).
        return 200, json.loads(ur.export_usage_json(report))
    except LookupError:
        return 404, {"ok": False, "detail": "no such session"}
    except ur.UsageAuthorizationError as exc:
        return 403, {"ok": False, "detail": str(exc)}
    except (ur.UsageReportError, ValueError, OSError) as exc:
        return 400, {"ok": False, "detail": str(exc)}


def _sessions_usage(sid: str, query, *, export: bool = False):
    """Authorized read-only UsageReport detail and JSON/CSV export."""
    from .. import usage_reporting as ur
    if not _agent_sid_ok(sid):
        return 400, {"ok": False, "detail": "bad session id"}
    for key in ("root", "path", "ledger_path", "receipt_path",
                "project_id", "campaign_id"):
        if _q1(query, key, "").strip():
            return 403, {"ok": False,
                         "detail": f"arbitrary {key} is not authorized"}
    # Detail/export is an explicit user action, so always reproject the
    # requested scope/timezone.  Routine state polls use only their compact
    # cache and never call this route implicitly.
    code, report = _usage_local_report(sid, query)
    if code == 404 and str(report.get("detail") or "") == "no such session":
        code, report = _usage_daemon_report(sid, query)
    if code != 200:
        return code, report
    report = json.loads(ur.export_usage_json(report))
    if not export:
        return 200, {"ok": True, "session_id": sid, "report": report}
    fmt = _q1(query, "format", "json").strip().lower() or "json"
    if fmt not in ("json", "csv"):
        return 400, {"ok": False, "detail": "format must be json or csv"}
    content = (ur.export_usage_json(report) if fmt == "json"
               else ur.export_usage_csv(report))
    return 200, {"ok": True, "session_id": sid, "format": fmt,
                 "filename": f"usage-{sid}.{fmt}", "content": content}


def _sessions_cutover(sid: str, query, body, method: str):
    """Active-owner cutover status and draft/confirm journeys (WP-9621)."""
    from .. import session_cutover as sc
    params = dict(body or {})
    for key in ("actor", "delegated", "read_only", "project_controlled"):
        values = (query or {}).get(key) or []
        if values:
            raw = str(values[0]).strip().lower()
            params[key] = (raw in ("1", "true", "yes", "on")
                           if key != "actor" else str(values[0]))
    try:
        if method == "GET":
            refresh = str((query or {}).get("refresh", ["0"])[0]).lower() in (
                "1", "true", "yes", "on")
            status = jobs.cutover_status(
                STATE, sid, params, refresh=refresh)
            return 200, {"ok": True, "action": "status", "status": status,
                         "inference_calls": 0}
        result = jobs.cutover_action(STATE, sid, params)
        return 200, result
    except sc.CutoverError as exc:
        return jobs.cutover_error_response(exc)
    except (ValueError, OSError) as exc:
        error = sc.CutoverValidationError(str(exc))
        return jobs.cutover_error_response(error)


def _sessions_route(method: str, path: str, query, body):
    """Dispatch `/api/sessions` (tree) and `/api/sessions/<id>/{...}`."""
    parts = [p for p in path.split("/") if p]
    if method == "GET":
        if len(parts) == 2 or (len(parts) == 3 and parts[2] == "tree"):
            return _sessions_tree(query, body)
        if len(parts) == 3 and parts[2] == "search":
            return _sessions_search(query, body)
        if len(parts) == 3 and parts[2] == "grouped":
            return _sessions_grouped(query, body)
        if len(parts) == 3 and parts[2] == "folders":
            return _sessions_folders_get(query, body)
        if len(parts) == 3 and parts[2] == "hygiene":
            return _sessions_hygiene_get(query, body)
        if len(parts) == 4 and parts[3] == "cutover":
            return _sessions_cutover(parts[2], query, None, "GET")
        if len(parts) == 4 and parts[3] == "usage":
            return _sessions_usage(parts[2], query)
        if (len(parts) == 5 and parts[3] == "usage"
                and parts[4] == "export"):
            return _sessions_usage(parts[2], query, export=True)
        if len(parts) == 4 and parts[3] == "queue":
            return _sessions_queue_get(parts[2])
        if len(parts) == 4 and parts[3] == "export":
            return _sessions_export(parts[2], query)
        return 404, {"ok": False, "detail": "not found"}
    if method == "POST":
        # WP-9902: inline rename of an open GUI tab (`gui-*` registry id),
        # mounted under /api/sessions/gui-tab/<id>/rename.
        if (len(parts) == 5 and parts[2] == "gui-tab"
                and parts[4] == "rename"):
            return _gui_tab_rename(parts[3], body or {})
        if len(parts) == 3:
            if parts[2] == "handoff":
                return _sessions_handoff(
                    str((body or {}).get("session_id") or ""), body or {})
            if parts[2] == "folders":
                return _sessions_folders_post(body or {})
            if parts[2] == "bulk":
                return _sessions_bulk_post(body or {})
            if parts[2] == "gc":
                return _sessions_gc_post(body or {})
        if len(parts) == 4:
            sid, sub = parts[2], parts[3]
            if sub == "handoff":
                return _sessions_handoff(sid, body or {})
            if sub == "cutover":
                return _sessions_cutover(sid, query, body or {}, "POST")
            if sub == "rename":
                return _sessions_rename(sid, body or {})
            if sub == "pin":
                return _sessions_pin(sid, body or {})
            if sub == "archive":
                return _sessions_archive(sid, body or {})
            if sub == "folder":
                return _sessions_folder_post(sid, body or {})
            if sub == "tags":
                return _sessions_tags_post(sid, body or {})
            if sub == "tag":
                return _sessions_tag_post(sid, body or {})
            if sub == "profile":
                return _sessions_profile(sid, body or {})
            if sub == "queue":
                return _sessions_queue_post(sid, body or {})
            if sub == "import-summary":
                return _sessions_import_summary(sid, body or {})
            if sub == "open":
                return _sessions_open(sid, body or {})
            if sub == "fork":
                return _sessions_fork(sid, body or {})
            if sub == "delete":
                return _sessions_delete(sid, body or {})
        return 404, {"ok": False, "detail": "not found"}
    return 404, {"ok": False, "detail": "not found"}

_WT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")

def _wt_name_ok(name: str) -> bool:
    """A worktree name is spliced into a filesystem path and a git argv, so
    only plain name characters pass; `..` and separators never get through."""
    return bool(_WT_NAME_RE.match(name or "")) and ".." not in name

def _worktree_rows(root) -> list:
    """Pedacito-owned worktrees (direct children of .pedacito/worktrees)."""
    from .. import worktree as wt
    base = (Path(root) / ".pedacito" / "worktrees").resolve()
    rows = []
    for path, branch in wt.list_paths(root):
        p = Path(path)
        try:
            if p.resolve().parent != base:
                continue
        except OSError:
            continue
        if not _wt_name_ok(p.name):
            continue
        try:
            dirty = bool(wt.is_dirty(p))
        except (wt.WorktreeError, OSError):
            dirty = False
        rows.append({
            "name": p.name,
            "path": str(p),
            "branch": _agent_text(branch.replace("refs/heads/", "", 1), 200),
            "dirty": dirty,
        })
    return rows

def _worktrees_list(q, body=None):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    # A non-git project simply has no worktrees; return an empty list instead
    # of a 400 so passive GUI refreshes on plain folders do not log errors.
    try:
        gitops._require_repo(root)
    except gitops.GitOpsError:
        return 200, {"ok": True, "worktrees": [], "count": 0}
    try:
        rows = _worktree_rows(root)
    except wt.WorktreeError as exc:
        return 400, {"ok": False, "detail": _agent_text(exc, 500)}
    return 200, {"ok": True, "worktrees": rows, "count": len(rows)}

def _worktrees_diff(name: str):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    res = wt.diff_worktree(root, name)
    if not res.get("ok"):
        detail = _agent_text(res.get("detail") or "", 500)
        code = 404 if "does not exist" in detail else 400
        return code, {"ok": False, "detail": detail}
    return 200, {
        "ok": True,
        "name": res["name"],
        "branch": _agent_text(res.get("branch"), 200),
        "base_branch": _agent_text(res.get("base_branch"), 200),
        "files_changed": [_agent_text(f, 300) for f in res.get("files_changed") or []][:500],
        "commits": [_agent_text(c, 300) for c in res.get("commits") or []][:200],
        "diff": res.get("diff") or "",
        "truncated": bool(res.get("truncated")),
        "dirty": bool(res.get("dirty")),
    }

def _worktrees_merge(name: str, body: dict):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    strategy = str(body.get("strategy") or "merge").strip().lower()
    if strategy not in ("merge", "cherry-pick"):
        return 400, {"ok": False,
                     "detail": "strategy must be 'merge' or 'cherry-pick'."}
    try:
        res = wt.merge_worktree(
            root, name, strategy=strategy,
            delete_after=body.get("delete_after") is True,
            allow_secrets=False, target_branch="")
    except wt.WorktreeError as exc:
        return 409, {"ok": False, "detail": _agent_text(exc, 500)}
    payload = dataclasses.asdict(res)
    payload["conflict_files"] = [_agent_text(f, 300) for f in res.conflict_files]
    payload["detail"] = _agent_text(res.detail, 1000)
    payload["ok"] = bool(res.ok)
    return (200 if res.ok else 409), payload

def _worktrees_delete(name: str, body: dict):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    ok, detail = wt.delete_worktree_safe(
        root, name, force=body.get("force") is True,
        delete_branch=body.get("delete_branch", True) is not False)
    detail = _agent_text(detail, 1000)
    return (200 if ok else 409), {"ok": bool(ok), "name": name, "detail": detail}

def _worktrees_prune(body: dict):
    from .. import worktree as wt
    root = _project_root()
    if root is None:
        return 400, {"ok": False, "detail": "Open a project to manage its worktrees."}
    try:
        res = wt.prune_orphaned_worktrees(
            root, dry_run=body.get("dry_run") is True,
            force=body.get("force") is True)
    except wt.WorktreeError as exc:
        return 400, {"ok": False, "detail": _agent_text(exc, 500)}
    payload = dataclasses.asdict(res)
    payload["ok"] = True
    return 200, payload

def _worktrees_route(method: str, path: str, query, body):
    """Dispatch `/api/worktrees` and `/api/worktrees/<name>/{diff,merge,delete}`
    plus `POST /api/worktrees/prune`."""
    parts = [p for p in path.split("/") if p]
    body = body or {}
    if method == "GET":
        if len(parts) == 2:
            return _worktrees_list(query, body)
        if len(parts) == 4 and parts[3] == "diff":
            if not _wt_name_ok(parts[2]):
                return 400, {"ok": False, "detail": "bad worktree name"}
            return _worktrees_diff(parts[2])
        return 404, {"ok": False, "detail": "not found"}
    if method == "POST":
        if len(parts) == 3 and parts[2] == "prune":
            return _worktrees_prune(body)
        if len(parts) == 4 and parts[3] in ("merge", "delete"):
            if not _wt_name_ok(parts[2]):
                return 400, {"ok": False, "detail": "bad worktree name"}
            if parts[3] == "merge":
                return _worktrees_merge(parts[2], body)
            return _worktrees_delete(parts[2], body)
        return 404, {"ok": False, "detail": "not found"}
    return 404, {"ok": False, "detail": "not found"}

@post("/api/session/consolidate")
def _session_consolidate(q, body):
    """Compact the live chat transcript into a structured handoff checkpoint
    (.pedacito/consolidated_session.md), then reset the transcript to that
    handoff alone so the next turn starts small. The Context Meter follows
    immediately via the client's last-call token numbers."""
    from .. import memory
    with STATE.lock:
        cfg, client = STATE.cfg, STATE.client
        job = STATE.job if STATE.job is not None and STATE.job.active else None
    root = _effective_root()
    if job is not None:
        return 409, {"ok": False,
                     "detail": "A job is running. Stop it before "
                               "consolidating the session."}
    msgs = [m for m in jobs.model_transcript_snapshot(
        STATE.messages_snapshot())
            if m.get("role") in ("user", "assistant", "receipt",
                                 "system", "diff", "activity", "error")
            and (m.get("text") or m.get("results") or m.get("files"))]
    try:
        res = memory.consolidate_session(root, cfg, msgs or None)
    except OSError as e:
        return 400, {"ok": False, "detail": f"consolidate failed: {e}"}
    # Reset the live buffer to the handoff: one visible system card replaces
    # the compacted transcript (the thread file keeps the full history until
    # this save, so nothing is lost that wasn't distilled).
    STATE.clear_messages()
    STATE.add_message("system", res["summary"], kind="handoff",
                      consolidated=True)
    if client is not None:
        try:
            client.last_prompt_tokens = int(res["after_tokens"])
        except (AttributeError, TypeError, ValueError):
            pass
    STATE.bus.publish("status")
    return 200, {"ok": True, **res, "status": STATE.status()}



# ---------------------------------------------------------------------------
# WP-9902 Part B: Unified Project Inbox, supervision, attempt comparison
# ---------------------------------------------------------------------------
def _inbox_review_queues():
    """Live GUI review queues keyed by session id (best effort)."""
    queues = {}
    try:
        ids = list(REGISTRY.list_ids())
    except Exception:
        ids = []
    for sid in ids:
        try:
            target = REGISTRY.get(sid, create=False)
        except Exception:
            target = None
        q = getattr(target, "review_queue", None) if target is not None else None
        if q is not None:
            queues[str(sid)] = q
    try:
        q = getattr(STATE, "review_queue", None)
        sid = str(getattr(STATE, "session_id", "") or "active")
        if q is not None and sid not in queues:
            queues[sid] = q
    except Exception:
        pass
    return queues


def _inbox_require_root():
    root = _project_root()
    if root is None:
        return None, (400, {"ok": False, "detail": "Open a project first."})
    return root, None


def _inbox_empty_payload():
    from .. import inbox
    return {
        "ok": True,
        "root": "",
        "generated_at": time.time(),
        "groups": [],
        "hierarchy": {"group_by": "folder", "groups": [], "folders": []},
        "categories": {cat: {"count": 0, "items": []} for cat in inbox.CATEGORIES},
        "counts": {cat: 0 for cat in inbox.CATEGORIES},
        "total": 0,
        "summary": {"total": 0,
                    "counts": {cat: 0 for cat in inbox.CATEGORIES},
                    "blocked": 0, "approvals": 0, "active_agents": 0,
                    "failed_requirements": 0},
        "requirements": [],
        "items": [],
        "lazy": True,
        "chain_of_recall": {"compact": True, "lazy": True,
                            "detail_endpoint": "/api/inbox/detail"},
        **{cat: [] for cat in inbox.CATEGORIES},
        "side_effects": 0,
    }


@get("/api/inbox")
def _inbox_get(q, body=None):
    """`GET /api/inbox`: unified Project Inbox snapshot (compact, lazy)."""
    from .. import inbox
    root = _project_root()
    if root is None:
        return 200, _inbox_empty_payload()
    folder = _q1(q, "folder", "").strip() or None
    group_by = _q1(q, "group_by", "") or _q1(q, "group", "") or "folder"
    include_archived = _truthy(_q1(q, "archived", "0"))
    payload = inbox.snapshot(
        root, folder=folder, group_by=group_by,
        include_archived=include_archived,
        live_sessions=_daemon_sessions(),
        review_queues=_inbox_review_queues())
    return 200, inbox.redact_payload(payload)


@get("/api/inbox/detail")
def _inbox_detail(q, body=None):
    """`GET /api/inbox/detail`: explicit lazy full diff/log/event detail."""
    from .. import inbox
    root = _project_root()
    if root is None:
        return 200, {"ok": False, "loaded": False,
                     "detail": "Open a project first."}
    item_id = (_q1(q, "item_id", "") or _q1(q, "id", "")
               or _q1(q, "item", "")).strip()
    kind = _q1(q, "kind", "").strip()
    session_id = _q1(q, "session_id", "") or _q1(q, "session", "")
    review_id = _q1(q, "review_id", "") or _q1(q, "review", "")
    requirement_id = (_q1(q, "requirement_id", "")
                      or _q1(q, "requirement", "") or _q1(q, "clause", ""))
    rel = _q1(q, "rel", "") or _q1(q, "file", "")
    payload = inbox.detail(
        root, item_id=item_id, kind=kind, session_id=session_id,
        review_id=review_id, requirement_id=requirement_id, rel=rel,
        live_sessions=_daemon_sessions(),
        review_queues=_inbox_review_queues())
    if not payload.get("ok"):
        return 404, {"ok": False, "detail": _agent_text(
            payload.get("detail") or "inbox item not found", 300)}
    return 200, inbox.redact_payload(payload)


@post("/api/inbox/requirement/locate")
def _inbox_locate(q, body):
    """`POST /api/inbox/requirement/locate`: locate a failed requirement."""
    from .. import inbox
    root, err = _inbox_require_root()
    if err is not None:
        return err
    body = body or {}
    requirement_id = str(body.get("requirement_id") or body.get("requirement")
                         or body.get("clause") or "").strip()
    session_id = str(body.get("session_id") or body.get("session") or "").strip()
    review_id = str(body.get("review_id") or body.get("review") or "").strip()
    item_id = str(body.get("item_id") or body.get("id") or "").strip()
    if not (requirement_id or session_id or review_id or item_id):
        return 400, {"ok": False,
                     "detail": "requirement_id, session_id, review_id or item_id is required"}
    payload = inbox.locate(
        root, requirement_id=requirement_id, session_id=session_id,
        review_id=review_id, item_id=item_id,
        live_sessions=_daemon_sessions(),
        review_queues=_inbox_review_queues())
    return 200, inbox.redact_payload(payload)


@post("/api/inbox/hunk/revise")
def _inbox_revise(q, body):
    """`POST /api/inbox/hunk/revise`: revise one hunk of a staged review."""
    from .. import inbox
    root, err = _inbox_require_root()
    if err is not None:
        return err
    body = body or {}
    review_id = str(body.get("review_id") or body.get("review") or "").strip()
    if not review_id and str(body.get("id") or "").startswith("rev_"):
        review_id = str(body.get("id"))
    session_id = str(body.get("session_id") or body.get("session") or "").strip()
    rel = str(body.get("rel") or body.get("file") or "").strip()
    hunk_id = str(body.get("hunk_id") or "").strip()
    raw_hunk = body.get("hunk_index", body.get("hunk"))
    hunk_index = None
    if isinstance(raw_hunk, int) and not isinstance(raw_hunk, bool):
        hunk_index = raw_hunk
    elif isinstance(raw_hunk, str) and raw_hunk.strip():
        if raw_hunk.strip().isdigit():
            hunk_index = int(raw_hunk.strip())
        elif not hunk_id:
            hunk_id = raw_hunk.strip()
    replacement = body.get("replacement", body.get("text",
                                                   body.get("after")))
    if not review_id:
        return 400, {"ok": False, "detail": "review_id is required"}
    if replacement is None:
        return 400, {"ok": False, "detail": "replacement text is required"}
    base_revision = body.get("base_revision")
    try:
        base_revision = int(base_revision) if base_revision not in (None, "") else None
    except (TypeError, ValueError):
        return 400, {"ok": False, "detail": "base_revision must be an integer"}
    queues = _inbox_review_queues()
    payload = inbox.revise_hunk(
        root, review_id, session_id=session_id, hunk_id=hunk_id, rel=rel,
        hunk_index=hunk_index, replacement=replacement,
        base_revision=base_revision,
        requirement_id=str(body.get("requirement_id") or ""),
        reason=str(body.get("reason") or ""),
        review_queues=queues,
        queue=queues.get(session_id) if session_id else None)
    if not payload.get("ok"):
        code = 404 if payload.get("error_code") == "not_found" else 409
        return code, {"ok": False, "detail": _agent_text(
            payload.get("detail") or "revision failed", 500)}
    return 200, inbox.redact_payload(payload)


@post("/api/inbox/resume")
def _inbox_resume(q, body):
    """`POST /api/inbox/resume`: re-arm/return a resume descriptor (0 side effects)."""
    from .. import inbox
    root, err = _inbox_require_root()
    if err is not None:
        return err
    body = body or {}
    payload = inbox.resume(
        root,
        session_id=str(body.get("session_id") or body.get("session") or "").strip(),
        requirement_id=str(body.get("requirement_id")
                           or body.get("requirement")
                           or body.get("clause") or "").strip(),
        review_id=str(body.get("review_id") or body.get("review") or "").strip(),
        item_id=str(body.get("item_id") or body.get("id") or "").strip(),
        live_sessions=_daemon_sessions(),
        review_queues=_inbox_review_queues())
    if not payload.get("ok"):
        return 404, {"ok": False, "detail": _agent_text(
            payload.get("detail") or "nothing to resume", 300)}
    return 200, inbox.redact_payload(payload)


@get("/api/supervision")
def _supervision_get(q, body=None):
    """`GET /api/supervision`: status, modes and observe-mode log."""
    from .. import supervision
    root = _project_root()
    action = (_q1(q, "action", "") or "status").strip().lower()
    trigger = (_q1(q, "trigger_id", "") or _q1(q, "trigger", "")
               or _q1(q, "id", "")).strip()
    kind = _q1(q, "kind", "").strip()
    try:
        limit = max(0, min(500, int(_q1(q, "limit", "50") or "50")))
    except (TypeError, ValueError):
        limit = 50
    root_s = "" if root is None else str(root)
    status = supervision.supervision_status(
        root=root_s, trigger_id=trigger, observe_limit=limit)
    if action in ("log", "observe", "observe-log", "observe_log", "records"):
        rows = supervision.observe_log(
            trigger_kind=kind, trigger_id=trigger, limit=limit)
        payload = {"ok": True, "records": rows, "observe_log": rows,
                   "entries": rows, "count": len(rows), "status": status}
    else:
        payload = status
    return 200, _inbox_redact(payload)


def _inbox_redact(payload):
    from .. import inbox
    return inbox.redact_payload(payload)


@post("/api/supervision")
def _supervision_post(q, body):
    """`POST /api/supervision`: status / promote / set mode / observe log / clear."""
    from .. import supervision
    root = _project_root()
    body = body or {}
    action = str(body.get("action") or "").strip().lower()
    trigger = str(body.get("trigger_id") or body.get("trigger")
                  or body.get("id") or body.get("target") or "").strip()
    kind = str(body.get("kind") or "").strip()
    if not action:
        if str(body.get("mode") or "").strip():
            action = "mode"
        elif trigger:
            action = "promote"
        else:
            action = "status"
    if action in ("status", "observe-log", "observe_log", "log", "records"):
        try:
            limit = max(0, min(500, int(body.get("limit", 50) or 50)))
        except (TypeError, ValueError):
            limit = 50
        status = supervision.supervision_status(
            root="" if root is None else str(root), trigger_id=trigger,
            observe_limit=limit)
        if action == "status":
            return 200, _inbox_redact(status)
        rows = supervision.observe_log(
            trigger_kind=kind, trigger_id=trigger, limit=limit)
        return 200, _inbox_redact({
            "ok": True, "records": rows, "observe_log": rows,
            "entries": rows, "count": len(rows), "status": status})
    if action == "clear":
        return 200, _inbox_redact(supervision.clear_observe_log())
    if action in ("promote", "activate"):
        if not trigger:
            return 400, {"ok": False, "detail": "trigger_id is required"}
        res = supervision.promote_trigger(
            trigger, kind=kind, root="" if root is None else str(root),
            reason=str(body.get("reason") or ""), by=str(body.get("by") or "owner"))
        return (200 if res.get("ok") else 400), _inbox_redact(res)
    if action in ("mode", "set_mode", "set-mode", "demote", "observe", "set"):
        mode = str(body.get("mode") or body.get("set") or "").strip().lower()
        if action == "demote":
            mode = supervision.OBSERVE_MODE
        elif action == "observe" and not mode and not trigger:
            rows = supervision.observe_log(trigger_kind=kind, limit=200)
            return 200, _inbox_redact({
                "ok": True, "records": rows, "observe_log": rows,
                "entries": rows, "count": len(rows),
                "status": supervision.supervision_status(
                    root="" if root is None else str(root))})
        if not mode:
            mode = supervision.OBSERVE_MODE if action != "mode" else ""
        if not mode:
            return 400, {"ok": False, "detail": "mode must be observe or active"}
        res = supervision.set_trigger_mode(
            trigger or "*", mode, kind=kind,
            root="" if root is None else str(root),
            reason=str(body.get("reason") or ""), by=str(body.get("by") or "owner"))
        return (200 if res.get("ok") else 400), _inbox_redact(res)
    return 400, {"ok": False, "detail": f"unknown supervision action {action!r}"}


@get("/api/attempt-compare")
def _attempt_compare_get(q, body=None):
    """`GET /api/attempt-compare`: comparison history/status (lazy detail)."""
    from .. import attempt_compare as ac
    root, err = _inbox_require_root()
    if err is not None:
        return err
    action = (_q1(q, "action", "") or "status").strip().lower()
    compare_id = (_q1(q, "compare_id", "") or _q1(q, "run_id", "")
                  or _q1(q, "id", "") or _q1(q, "target", "")).strip()
    if action in ("preview",):
        raw = _q1(q, "attempts", "")
        attempts = None
        if raw:
            try:
                attempts = json.loads(raw)
            except ValueError:
                return 400, {"ok": False, "detail": "attempts must be JSON"}
        models = [m for m in (_q1(q, "models", "") or "").split(",") if m.strip()]
        try:
            count = int(_q1(q, "count", "0") or "0")
        except ValueError:
            count = 0
        payload = ac.preview_attempts(
            root, attempts, task=_q1(q, "task", ""),
            max_cost_per_attempt=(float(_q1(q, "max_cost", ""))
                                  if _q1(q, "max_cost", "") else None),
            max_combined_usd=(float(_q1(q, "max_combined", ""))
                              if _q1(q, "max_combined", "") else None),
            count=count, models=models or None)
        return 200, _inbox_redact(payload)
    payload = ac.compare_status(root, compare_id)
    if not payload.get("ok"):
        return 404, {"ok": False, "detail": _agent_text(
            payload.get("detail") or "not found", 300)}
    return 200, _inbox_redact(payload)


@post("/api/attempt-compare")
def _attempt_compare_post(q, body):
    """`POST /api/attempt-compare`: preview / run / status / select / integrate."""
    from .. import attempt_compare as ac
    root, err = _inbox_require_root()
    if err is not None:
        return err
    body = body or {}
    action = str(body.get("action") or "status").strip().lower()
    if action in ("dispatch", "dispatch-run"):
        action = "run"
    if action in ("select_winner", "winner"):
        action = "select"
    if action in ("request_integration", "request_integration_verified",
                  "verified_integration", "verify"):
        action = "integrate"
    compare_id = str(body.get("compare_id") or body.get("run_id")
                     or body.get("id") or body.get("target") or "").strip()
    attempt_id = str(body.get("attempt_id") or body.get("winner")
                     or body.get("attempt") or "").strip()
    task = str(body.get("task") or body.get("prompt") or "")
    attempts = body.get("attempts")
    if attempts is None and body.get("attempt_specs") is not None:
        attempts = body.get("attempt_specs")
    raw_models = body.get("models")
    if isinstance(raw_models, str):
        raw_models = [raw_models]
    models = raw_models if isinstance(raw_models, list) else None
    model_single = body.get("model")
    if models is None and isinstance(model_single, str) and model_single.strip():
        models = [model_single]
    try:
        count = int(body.get("count") or body.get("n")
                    or body.get("n_attempts") or 0)
    except (TypeError, ValueError):
        count = 0
    max_cost = body.get("max_cost_per_attempt", body.get("max_cost",
                      body.get("budget_per_attempt")))
    if max_cost is None and isinstance(body.get("attempts"), dict):
        max_cost = None
    try:
        max_cost_f = float(max_cost) if max_cost not in (None, "") else None
    except (TypeError, ValueError):
        max_cost_f = None
    max_combined = body.get("max_combined_usd",
                            body.get("max_combined",
                                     body.get("combined_cap_usd")))
    try:
        max_combined_f = (float(max_combined)
                          if max_combined not in (None, "") else None)
    except (TypeError, ValueError):
        max_combined_f = None
    with STATE.lock:
        cfg = STATE.cfg

    if action == "preview":
        payload = ac.preview_attempts(
            root, attempts, cfg=cfg, task=task,
            max_cost_per_attempt=max_cost_f,
            max_combined_usd=max_combined_f, count=count, models=models)
        return 200, _inbox_redact(payload)
    if action == "run":
        # WP-9902 ceiling guard: the generic action route enforces the same
        # acknowledged-ceiling gate as the dedicated /dispatch alias, so
        # action="run"/"dispatch" can never bypass the pre-dispatch preview
        # acknowledgement (budget-ceiling bypass).
        if not (_truthy(body.get("confirmed"), False)
                and _truthy(body.get("ceiling_ack"), False)):
            return 400, {"ok": False,
                         "detail": "combined maximum spend must be previewed "
                                   "and acknowledged before dispatch"}
        payload = ac.run_compare(
            root, attempts, task=task, cfg=cfg,
            max_cost_per_attempt=max_cost_f,
            max_combined_usd=max_combined_f, count=count, models=models,
            compare_id=compare_id)
        if not payload.get("ok"):
            code = 409 if payload.get("refused") else 400
            return code, _inbox_redact({
                "ok": False,
                "detail": _agent_text(payload.get("detail")
                                      or "comparison failed", 500),
                **{k: v for k, v in payload.items()
                   if k not in ("ok", "detail")}})
        return 200, _inbox_redact(payload)
    if action == "status":
        payload = ac.compare_status(root, compare_id)
        if not payload.get("ok"):
            return 404, {"ok": False, "detail": _agent_text(
                payload.get("detail") or "not found", 300)}
        return 200, _inbox_redact(payload)
    if action == "select":
        if not compare_id or not attempt_id:
            return 400, {"ok": False,
                         "detail": "compare_id and attempt_id are required"}
        payload = ac.select_winner(
            root, compare_id, attempt_id,
            note=str(body.get("note") or ""))
        if not payload.get("ok"):
            return 404, {"ok": False, "detail": _agent_text(
                payload.get("detail") or "select failed", 300)}
        return 200, _inbox_redact(payload)
    if action == "integrate":
        if not compare_id:
            return 400, {"ok": False, "detail": "compare_id is required"}
        if "verify" in body:
            verify = _truthy(body.get("verify"), True)
        else:
            verify = not bool(body.get("no_verify"))
        payload = ac.integrate(
            root, compare_id, attempt_id,
            apply=_truthy(body.get("apply", False)),
            verify=verify,
            verify_command=(body.get("verify_command")
                            or body.get("test_command") or None),
            note=str(body.get("note") or ""))
        if not payload.get("ok"):
            return 409, _inbox_redact({
                "ok": False,
                "detail": _agent_text(payload.get("detail")
                                      or "integration failed", 500),
                **{k: v for k, v in payload.items()
                   if k not in ("ok", "detail")}})
        return 200, _inbox_redact(payload)
    return 400, {"ok": False,
                 "detail": f"unknown attempt-compare action {action!r}"}


# --- GUI/Desktop compatibility aliases for the inbox drawer callers ---------
@get("/api/supervision/status")
def _supervision_status_alias(q, body=None):
    """`GET /api/supervision/status`: compact supervision status (+ nested)."""
    from .. import supervision
    root = _project_root()
    try:
        limit = max(0, min(500, int(_q1(q, "limit", "50") or "50")))
    except (TypeError, ValueError):
        limit = 50
    status = supervision.supervision_status(
        root="" if root is None else str(root), observe_limit=limit)
    payload = dict(status)
    payload["supervision"] = dict(status)
    return 200, _inbox_redact(payload)


@get("/api/supervision/log")
def _supervision_log_alias(q, body=None):
    """`GET /api/supervision/log`: durable observe-mode proposals."""
    from .. import supervision
    root = _project_root()
    trigger = (_q1(q, "trigger_id", "") or _q1(q, "trigger", "")).strip()
    kind = _q1(q, "kind", "").strip()
    try:
        limit = max(0, min(500, int(_q1(q, "limit", "50") or "50")))
    except (TypeError, ValueError):
        limit = 50
    rows = supervision.observe_log(
        trigger_kind=kind, trigger_id=trigger, limit=limit)
    status = supervision.supervision_status(
        root="" if root is None else str(root), observe_limit=limit)
    return 200, _inbox_redact({
        "ok": True, "records": rows, "observe_log": rows,
        "entries": rows, "count": len(rows), "status": status})


@post("/api/supervision/promote")
def _supervision_promote_alias(q, body):
    """`POST /api/supervision/promote`: explicit owner promotion to active.

    A specific ``trigger_id`` promotes only that trigger. With no trigger the
    panel's confirm action promotes the default mode for every background /
    watch / scheduled trigger after an explicit confirmation.
    """
    from .. import supervision
    root = _project_root()
    body = body or {}
    trigger = str(body.get("trigger_id") or body.get("trigger")
                  or body.get("id") or "").strip()
    kind = str(body.get("kind") or "").strip()
    if trigger:
        res = supervision.promote_trigger(
            trigger, kind=kind,
            root="" if root is None else str(root),
            reason=str(body.get("reason") or ""),
            by=str(body.get("by") or "owner"))
    else:
        if not _truthy(body.get("confirm"), False):
            return 400, {"ok": False,
                         "detail": "confirm is required to promote supervision "
                                   "to active"}
        res = supervision.set_trigger_mode(
            "*", supervision.ACTIVE_MODE, kind=kind,
            root="" if root is None else str(root),
            reason=str(body.get("reason") or ""),
            by=str(body.get("by") or "owner"))
    if not res.get("ok"):
        return 400, _inbox_redact(res)
    status = supervision.supervision_status(
        root="" if root is None else str(root), observe_limit=50)
    payload = dict(res)
    payload.update({"ok": True, "supervision": status, "status": status})
    return 200, _inbox_redact(payload)


def _compare_attempts_input(body: dict):
    """Shared body parsing for the compare drawer alias routes."""
    raw = body.get("attempts")
    if raw is None and body.get("attempt_specs") is not None:
        raw = body.get("attempt_specs")
    raw_models = body.get("models")
    if isinstance(raw_models, str):
        raw_models = [raw_models]
    models = raw_models if isinstance(raw_models, list) else None
    model_single = body.get("model")
    if models is None and isinstance(model_single, str) and model_single.strip():
        models = [model_single]
    try:
        count = int(body.get("count") or body.get("n") or 0)
    except (TypeError, ValueError):
        count = 0
    max_cost = body.get("max_cost_per_attempt", body.get("max_cost",
                      body.get("budget_per_attempt")))
    try:
        max_cost_f = float(max_cost) if max_cost not in (None, "") else None
    except (TypeError, ValueError):
        max_cost_f = None
    max_combined = body.get("max_combined_usd",
                            body.get("max_combined",
                                     body.get("combined_cap_usd")))
    try:
        max_combined_f = (float(max_combined)
                          if max_combined not in (None, "") else None)
    except (TypeError, ValueError):
        max_combined_f = None
    return {
        "attempts": raw,
        "models": models,
        "count": count,
        "max_cost_f": max_cost_f,
        "max_combined_f": max_combined_f,
        "task": str(body.get("task") or body.get("prompt") or ""),
        "compare_id": str(body.get("compare_id") or body.get("run_id")
                          or body.get("id") or "").strip(),
        "attempt_id": str(body.get("attempt_id") or body.get("winner")
                          or body.get("attempt") or "").strip(),
    }


@get("/api/attempt-compare/status")
def _attempt_compare_status_alias(q, body=None):
    """`GET /api/attempt-compare/status?run_id=`: one comparison or history."""
    from .. import attempt_compare as ac
    root, err = _inbox_require_root()
    if err is not None:
        return err
    compare_id = (_q1(q, "run_id", "") or _q1(q, "compare_id", "")
                  or _q1(q, "id", "")).strip()
    payload = ac.compare_status(root, compare_id)
    if not payload.get("ok"):
        return 404, {"ok": False, "detail": _agent_text(
            payload.get("detail") or "not found", 300)}
    return 200, _inbox_redact(payload)


@post("/api/attempt-compare/preview")
def _attempt_compare_preview_alias(q, body):
    """`POST /api/attempt-compare/preview`: worst-case ceiling before dispatch."""
    from .. import attempt_compare as ac
    root, err = _inbox_require_root()
    if err is not None:
        return err
    parsed = _compare_attempts_input(body or {})
    with STATE.lock:
        cfg = STATE.cfg
    payload = ac.preview_attempts(
        root, parsed["attempts"], cfg=cfg, task=parsed["task"],
        max_cost_per_attempt=parsed["max_cost_f"],
        max_combined_usd=parsed["max_combined_f"],
        count=parsed["count"], models=parsed["models"])
    return 200, _inbox_redact(payload)


@post("/api/attempt-compare/dispatch")
def _attempt_compare_dispatch_alias(q, body):
    """`POST /api/attempt-compare/dispatch`: acknowledged isolated attempts."""
    from .. import attempt_compare as ac
    root, err = _inbox_require_root()
    if err is not None:
        return err
    body = body or {}
    if not (_truthy(body.get("confirmed"), False)
            and _truthy(body.get("ceiling_ack"), False)):
        return 400, {"ok": False,
                     "detail": "combined maximum spend must be previewed and "
                               "acknowledged before dispatch"}
    parsed = _compare_attempts_input(body)
    with STATE.lock:
        cfg = STATE.cfg
    payload = ac.run_compare(
        root, parsed["attempts"], task=parsed["task"], cfg=cfg,
        max_cost_per_attempt=parsed["max_cost_f"],
        max_combined_usd=parsed["max_combined_f"],
        count=parsed["count"], models=parsed["models"],
        compare_id=parsed["compare_id"])
    if not payload.get("ok"):
        code = 409 if payload.get("refused") else 400
        return code, _inbox_redact({
            "ok": False,
            "detail": _agent_text(payload.get("detail") or "comparison failed",
                                  500),
            **{k: v for k, v in payload.items() if k not in ("ok", "detail")}})
    return 200, _inbox_redact(payload)


@post("/api/attempt-compare/select")
def _attempt_compare_select_alias(q, body):
    """`POST /api/attempt-compare/select`: choose a winner, keep history."""
    from .. import attempt_compare as ac
    root, err = _inbox_require_root()
    if err is not None:
        return err
    parsed = _compare_attempts_input(body or {})
    if not parsed["compare_id"] or not parsed["attempt_id"]:
        return 400, {"ok": False,
                     "detail": "compare_id and attempt_id are required"}
    payload = ac.select_winner(
        root, parsed["compare_id"], parsed["attempt_id"],
        note=str((body or {}).get("note") or ""))
    if not payload.get("ok"):
        return 404, {"ok": False, "detail": _agent_text(
            payload.get("detail") or "select failed", 300)}
    return 200, _inbox_redact(payload)


@post("/api/attempt-compare/integrate")
def _attempt_compare_integrate_alias(q, body):
    """`POST /api/attempt-compare/integrate`: separately verified integration."""
    from .. import attempt_compare as ac
    root, err = _inbox_require_root()
    if err is not None:
        return err
    body = body or {}
    parsed = _compare_attempts_input(body)
    if not parsed["compare_id"]:
        return 400, {"ok": False, "detail": "compare_id is required"}
    if "verify" in body:
        verify = _truthy(body.get("verify"), True)
    elif "verified" in body:
        verify = _truthy(body.get("verified"), True)
    else:
        verify = not bool(body.get("no_verify"))
    payload = ac.integrate(
        root, parsed["compare_id"], parsed["attempt_id"],
        apply=_truthy(body.get("apply", False)),
        verify=verify,
        verify_command=(body.get("verify_command")
                        or body.get("test_command") or None),
        note=str(body.get("note") or ""))
    if not payload.get("ok"):
        return 409, _inbox_redact({
            "ok": False,
            "detail": _agent_text(payload.get("detail")
                                  or "integration failed", 500),
            **{k: v for k, v in payload.items() if k not in ("ok", "detail")}})
    return 200, _inbox_redact(payload)
