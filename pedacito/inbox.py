"""Unified Project Inbox (WP-9902 Part B).

Aggregates blocked work, pending approvals (durable/live staged reviews),
active agents/sessions, worktrees, notes, spend and results **inside** the
existing WP-9705 workspace folder hierarchy.  No new topbar concept exists in
this backend: the GUI/TUI/CLI simply consume the grouped hierarchy.

Chain of Recall: :func:`snapshot` returns compact summary cards with lazy
pointers/ids only -- never full diffs, logs or event traces.  Those are loaded
on demand through :func:`detail` (or the GUI/CLI detail commands).
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from . import review, safety, security, supervision

__all__ = [
    "CATEGORIES",
    "snapshot",
    "aggregate",
    "detail",
    "get_detail",
    "locate",
    "locate_requirement",
    "locate_failed_requirement",
    "revise_hunk",
    "revise",
    "resume",
    "redact_payload",
]

CATEGORIES = (
    "blocked", "approvals", "agents", "sessions", "worktrees", "notes",
    "spend", "results",
)

_REQ_RE = re.compile(r"\bR(\d+)\b", re.IGNORECASE)
_DETAIL_ENDPOINT = "/api/inbox/detail"


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _root_path(root: Any) -> Path:
    try:
        return Path(str(root)).expanduser().resolve() if root else Path(".").resolve()
    except (OSError, RuntimeError, ValueError):
        return Path(str(root or "."))


def _text(value: Any, limit: int = 400) -> str:
    raw = str(value or "")
    try:
        raw = safety.redact(raw)
        raw = security.redact_secrets_in_text(raw)
    except Exception:
        pass
    raw = "".join(ch if ch >= " " or ch in "\t\n\r" else " " for ch in raw)
    raw = " ".join(raw.split())
    if limit > 0 and len(raw) > limit:
        return raw[:limit] + "…"
    return raw


def redact_payload(value: Any, depth: int = 0) -> Any:
    """Recursively redact secrets from an inbox/supervision payload."""
    if depth > 8:
        return _text(value, 300)
    if isinstance(value, str):
        # Keep absolute/relative path readability while scrubbing secrets.
        out = safety.redact(value) if value else value
        out = security.redact_secrets_in_text(out) if out else out
        return out
    if isinstance(value, dict):
        return {str(k): redact_payload(v, depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [redact_payload(v, depth + 1) for v in list(value)]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _text(value, 300)


def _pointer(kind: str, item_id: str, *, label: str = "",
             query: dict[str, Any] | None = None) -> dict[str, Any]:
    q = {"item_id": str(item_id)}
    if query:
        q.update({str(k): str(v) for k, v in query.items() if v not in (None, "")})
    ptr = supervision.make_pointer(
        kind, item_id, label=label, endpoint=_DETAIL_ENDPOINT,
        hint="load full diff/log/event detail on demand")
    ptr["query"] = q
    return ptr


def _item_id(kind: str, ident: Any) -> str:
    return f"{kind}:{ident}"


def _normalize_req_id(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not text:
        return ""
    m = _REQ_RE.search(text)
    if m:
        return f"R{m.group(1)}"
    if re.fullmatch(r"\d+", text):
        return f"R{text}"
    return text


def _req_ids_in(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, dict):
        for key in ("requirement_id", "req_id", "clause", "clauses", "id",
                    "key", "name", "requirement"):
            if key in value:
                out.extend(_req_ids_in(value.get(key)))
        for key in ("text", "description", "criterion", "summary", "message"):
            if key in value and isinstance(value.get(key), str):
                out.extend(_req_ids_in(value.get(key)))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            out.extend(_req_ids_in(item))
    else:
        text = str(value or "")
        if re.fullmatch(r"(?i)r\d+", text.strip()):
            out.append(text.strip().upper())
        else:
            out.extend(f"R{m}" for m in _REQ_RE.findall(text))
    seen: list[str] = []
    for rid in out:
        norm = _normalize_req_id(rid)
        if norm and norm not in seen:
            seen.append(norm)
    return seen


def _read_json_safe(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _iter_queues(review_queues: Any, single_queue: Any = None):
    if single_queue is not None:
        yield single_queue
    if not review_queues:
        return
    if isinstance(review_queues, dict):
        for value in review_queues.values():
            if value is not None:
                yield value
        return
    if hasattr(review_queues, "pending_reviews"):
        yield review_queues
        return
    try:
        for value in review_queues:
            if value is not None:
                yield value
    except TypeError:
        return


def _live_staged_reviews(review_queues: Any, single_queue: Any = None):
    for queue in _iter_queues(review_queues, single_queue):
        try:
            rows = queue.pending_reviews()
        except Exception:
            try:
                rows = []
                for review_id in list(getattr(queue, "_reviews", {}).keys()):
                    rv = queue.get(review_id)
                    if rv is not None and not getattr(rv, "outcome", ""):
                        rows.append(rv)
            except Exception:
                rows = []
        for staged in rows or []:
            if staged is not None:
                yield queue, staged


def _review_record_from_live(staged: Any, root: Path) -> dict[str, Any]:
    try:
        rec = review.staged_review_record(
            staged, revision=int(getattr(staged, "revision", 1) or 1),
            root=root)
    except Exception:
        rec = {
            "review_id": str(getattr(staged, "review_id", "") or ""),
            "session_id": str(getattr(staged, "session_id", "") or ""),
            "task": str(getattr(staged, "task", "") or ""),
            "revision": int(getattr(staged, "revision", 1) or 1),
            "status": "pending" if not getattr(staged, "outcome", "") else
                      str(getattr(staged, "outcome", "")),
            "files": [],
            "clause_texts": dict(getattr(staged, "clause_texts", {}) or {}),
        }
    return rec


def _compact_review(record: dict[str, Any], *, session_id: str, review_id: str,
                    root: Path, folder: str = "",
                    status: str = "pending") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build one compact approval card + requirement contribution records."""
    files_out: list[dict[str, Any]] = []
    hunk_contrib: list[dict[str, Any]] = []
    task = _text(record.get("task") or "", 240)
    revision = int(record.get("revision") or 1)
    item_id = _item_id("approval", f"{session_id}:{review_id}" if session_id else review_id)
    ptr = _pointer("approval", item_id, label=review_id,
                   query={"review_id": review_id, "session_id": session_id})
    for item in record.get("files") or []:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("rel") or "")
        file_clauses = [_normalize_req_id(c) for c in (item.get("clauses") or [])]
        file_clauses = [c for c in file_clauses if c]
        hunks = list(item.get("hunks") or [])
        hunk_ids = list(item.get("hunk_ids") or [])
        hunk_rows: list[dict[str, Any]] = []
        for idx, h in enumerate(hunks):
            if not isinstance(h, dict):
                continue
            h_index = int(h.get("index", idx) if h.get("index") is not None else idx)
            h_clauses = [_normalize_req_id(c) for c in (h.get("clauses") or [])]
            h_clauses = [c for c in h_clauses if c] or list(file_clauses)
            hid = str(hunk_ids[idx]) if idx < len(hunk_ids) else ""
            if not hid:
                try:
                    # Best-effort deterministic id from compact hunk bounds.
                    seed = json.dumps([rel, h_index, h.get("a_start"),
                                       h.get("a_count"), h.get("b_start"),
                                       h.get("b_count")], sort_keys=True)
                    hid = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
                except Exception:
                    hid = f"{rel}:{h_index}"
            h_detail_id = _item_id(
                "hunk",
                f"{session_id}:{review_id}:{rel}:{h_index}")
            hunk_summary = {
                "hunk_id": hid,
                "review_id": review_id,
                "session_id": session_id,
                "rel": rel,
                "index": h_index,
                "a_start": int(h.get("a_start") or 0),
                "a_count": int(h.get("a_count") or 0),
                "b_start": int(h.get("b_start") or 0),
                "b_count": int(h.get("b_count") or 0),
                "added": int(h.get("added") or 0),
                "removed": int(h.get("removed") or 0),
                "clauses": h_clauses,
                "requirement_ids": h_clauses,
                "reversible": bool(record.get("partial_ok", True))
                and not bool(item.get("removed_source", False))
                and not bool(item.get("deleted", False)),
                "detail_ref": _pointer(
                    "hunk", h_detail_id,
                    label=f"{rel} #{h_index}",
                    query={"review_id": review_id, "session_id": session_id,
                           "rel": rel, "hunk_id": hid}),
            }
            hunk_rows.append(hunk_summary)
            for cid in h_clauses:
                hunk_contrib.append({
                    "requirement_id": cid,
                    "hunk": dict(hunk_summary),
                    "diff": {
                        "review_id": review_id,
                        "session_id": session_id,
                        "rel": rel,
                        "added": int(item.get("added") or 0),
                        "removed": int(item.get("removed") or 0),
                        "clauses": h_clauses,
                        "detail_ref": ptr,
                    },
                })
        files_out.append({
            "rel": rel,
            "added": int(item.get("added") or 0),
            "removed": int(item.get("removed") or 0),
            "deleted": bool(item.get("deleted", False)),
            "removed_source": bool(item.get("removed_source", False)),
            "edited": bool(item.get("edited", False)),
            "message": _text(item.get("message") or "", 160),
            "clauses": file_clauses,
            "requirement_ids": file_clauses,
            "hunks": hunk_rows,
            "detail_ref": ptr,
        })
    hunk_count = sum(len(f["hunks"]) for f in files_out)
    card = {
        "id": item_id,
        "item_id": item_id,
        "kind": "approval",
        "category": "approvals",
        "title": task or f"Review {review_id}",
        "summary": (f"{len(files_out)} file(s), {hunk_count} hunk(s)"
                    + (f" · rev {revision}" if revision else "")),
        "review_id": review_id,
        "session_id": session_id,
        "task": task,
        "revision": revision,
        "status": status,
        "outcome": str(record.get("outcome") or ""),
        "pending": status == "pending",
        "partial_ok": bool(record.get("partial_ok", True)),
        "created_at": float(record.get("created_at") or 0.0),
        "expires_at": float(record.get("expires_at") or 0.0),
        "folder": folder,
        "folder_name": folder,
        "file_count": len(files_out),
        "hunk_count": hunk_count,
        "files": files_out,
        "requirement_ids": sorted({c for f in files_out
                                   for c in f["clauses"]}),
        "clause_texts": {str(k): _text(v, 160)
                         for k, v in (record.get("clause_texts") or {}).items()},
        "detail_ref": ptr,
        "pointers": {"detail": ptr},
    }
    return card, hunk_contrib


def _extract_spend(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    if isinstance(value, dict):
        for key in ("cost_usd", "usd", "total_cost_usd", "spent_usd",
                    "amount_usd", "amount", "cost", "spent", "total",
                    "actual_cost_usd", "total_usd", "settled_usd"):
            if key in value:
                try:
                    return max(0.0, float(value[key]))
                except (TypeError, ValueError):
                    pass
    return 0.0


def _read_event_log(root: Path, session_id: str = "", limit: int = 200) -> list[dict[str, Any]]:
    """Lazy full event-log trace for one item (only called from detail())."""
    try:
        from . import events as events_mod
        rows = events_mod.load(root, limit_files=8, max_events=5000)
    except Exception:
        rows = []
    if session_id:
        matched = [r for r in rows if isinstance(r, dict)
                   and str(r.get("session_id") or "") == session_id]
        rows = matched or rows
    rows = [r for r in rows if isinstance(r, dict)]
    if limit > 0:
        rows = rows[-limit:]
    return redact_payload(rows)


def _session_turns(root: Path, session_id: str, limit: int = 200) -> list[dict[str, Any]]:
    if not session_id:
        return []
    try:
        from . import session_store
        with session_store.SessionStore(root, read_only=True) as store:
            rec = store.get_session(session_id)
            if rec is None:
                return []
            turns = store.list_turns(rec.session_id)
    except Exception:
        return []
    out = []
    for turn in turns[-limit:]:
        out.append({
            "turn_id": str(getattr(turn, "turn_id", "") or ""),
            "role": str(getattr(turn, "role", "") or ""),
            "content": _text(getattr(turn, "content", "") or "", 4000),
            "model": str(getattr(turn, "model", "") or ""),
            "checkpoint_id": str(getattr(turn, "checkpoint_id", "") or ""),
            "cost_usd": float(getattr(turn, "cost_usd", 0.0) or 0.0),
            "created_at": float(getattr(turn, "created_at", 0.0) or 0.0),
        })
    return out


# ---------------------------------------------------------------------------
# snapshot aggregation
# ---------------------------------------------------------------------------
def snapshot(
    root: Any = None,
    *,
    folder: str | None = None,
    group_by: str = "folder",
    include_archived: bool = False,
    live_sessions: list[dict[str, Any]] | None = None,
    review_queues: Any = None,
    queue: Any = None,
) -> dict[str, Any]:
    """Aggregate the unified Project Inbox into compact, grouped summaries.

    Snapshot cards contain only compact summaries + lazy pointers/ids; no
    full diff body, log line or event trace is included.
    """
    rootp = _root_path(root)
    now = time.time()
    cats: dict[str, list[dict[str, Any]]] = {c: [] for c in CATEGORIES}
    req_groups: dict[str, dict[str, Any]] = {}
    folder_by_sid: dict[str, str] = {}
    section_cards: dict[str, list[dict[str, Any]]] = {c: [] for c in CATEGORIES}

    def ensure_req(rid: str) -> dict[str, Any]:
        rid = _normalize_req_id(rid)
        group = req_groups.get(rid)
        if group is None:
            ptr = _pointer("requirement", rid, label=rid,
                           query={"requirement_id": rid})
            group = {
                "requirement_id": rid,
                "clauses": [rid],
                "title": rid,
                "summary": "",
                "status": "pending",
                "failed": False,
                "verified": False,
                "diffs": [],
                "hunks": [],
                "verification_evidence": [],
                "unresolved_claims": [],
                "detail_ref": ptr,
                "pointers": {"detail": ptr},
            }
            req_groups[rid] = group
        return group

    def add_blocked(item: dict[str, Any]) -> None:
        cats["blocked"].append(item)
        section_cards["blocked"].append(item)

    # ---- load durable SessionStore facts (read-only) ---------------------
    sessions: list[Any] = []
    stats: dict[str, Any] = {}
    durable_reviews: list[dict[str, Any]] = []
    hunk_revisions: list[dict[str, Any]] = []
    root_tasks: dict[str, dict[str, Any]] = {}
    try:
        from . import session_store
        with session_store.SessionStore(rootp, read_only=True) as store:
            sessions = list(store.list_sessions(
                limit=5000, include_archived=include_archived))
            ids = [s.session_id for s in sessions]
            try:
                stats = store.session_stats(ids) if ids else {}
            except Exception:
                stats = {}
            try:
                durable_reviews = list(store.list_staged_reviews())
            except Exception:
                durable_reviews = []
            try:
                hunk_revisions = list(store.hunk_revisions())
            except Exception:
                hunk_revisions = []
            for rec in sessions:
                try:
                    rt = store.get_root_task(rec.session_id)
                except Exception:
                    rt = None
                if rt is not None:
                    try:
                        root_tasks[rec.session_id] = rt.to_dict()
                    except Exception:
                        pass
    except Exception:
        sessions = []

    live_by_sid = {}
    for live in live_sessions or []:
        if isinstance(live, dict) and live.get("session_id"):
            live_by_sid[str(live["session_id"])] = live

    # ---- pending approvals: live queues merged with durable records ------
    reviews_seen: dict[tuple[str, str], dict[str, Any]] = {}
    for _q, staged in _live_staged_reviews(review_queues, queue):
        sid = str(getattr(staged, "session_id", "") or "")
        rid = str(getattr(staged, "review_id", "") or "")
        if not rid:
            continue
        rec = _review_record_from_live(staged, rootp)
        rec = {"record": rec, "session_id": sid, "review_id": rid,
               "revision": int(getattr(staged, "revision", 1) or 1),
               "status": "pending"}
        reviews_seen[(sid, rid)] = rec
    for envelope in durable_reviews:
        if not isinstance(envelope, dict):
            continue
        status = str(envelope.get("status") or "pending")
        if status != "pending":
            continue
        sid = str(envelope.get("session_id") or "")
        rid = str(envelope.get("review_id") or "")
        record = envelope.get("record") if isinstance(envelope.get("record"), dict) else {}
        rec = {
            "record": record,
            "session_id": sid or str(record.get("session_id") or ""),
            "review_id": rid or str(record.get("review_id") or ""),
            "revision": int(envelope.get("revision")
                            or record.get("revision") or 1),
            "status": status,
        }
        key = (rec["session_id"], rec["review_id"])
        if key not in reviews_seen:
            reviews_seen[key] = rec
        else:
            # Keep live proposal content, advance revision bookkeeping.
            reviews_seen[key]["revision"] = max(
                int(reviews_seen[key].get("revision") or 1),
                int(rec.get("revision") or 1))

    # Session records -> folder map + session cards.
    for rec in sessions:
        sid = str(getattr(rec, "session_id", "") or "")
        folder_name = str(getattr(rec, "folder_name", "")
                          or getattr(rec, "folder", "") or "")
        folder_by_sid[sid] = folder_name
    if folder is not None:
        folder = str(folder).strip()
        if folder == "__unfiled__":
            folder = ""

    for (sid, rid), envelope in reviews_seen.items():
        rec = envelope["record"]
        card, hunk_contrib = _compact_review(
            rec, session_id=sid, review_id=rid, root=rootp,
            folder=folder_by_sid.get(sid, ""),
            status=str(envelope.get("status") or "pending"))
        card["revision"] = int(envelope.get("revision") or card.get("revision") or 1)
        if folder is not None and card.get("folder") != folder:
            continue
        cats["approvals"].append(card)
        section_cards["approvals"].append(card)
        for contrib in hunk_contrib:
            group = ensure_req(contrib["requirement_id"])
            if not any(h.get("hunk_id") == contrib["hunk"].get("hunk_id")
                       and h.get("review_id") == contrib["hunk"].get("review_id")
                       for h in group["hunks"]):
                group["hunks"].append(contrib["hunk"])
            if not any(d.get("review_id") == contrib["diff"].get("review_id")
                       and d.get("rel") == contrib["diff"].get("rel")
                       for d in group["diffs"]):
                group["diffs"].append(contrib["diff"])

    # ---- hunk revision history (requirement evidence) --------------------
    for row in hunk_revisions:
        if not isinstance(row, dict):
            continue
        req_ids = _req_ids_in(row.get("requirement_id"))
        if not req_ids:
            continue
        for rid in req_ids:
            group = ensure_req(rid)
            group["hunks"].append({
                "hunk_id": str(row.get("hunk_id") or ""),
                "session_id": str(row.get("session_id") or ""),
                "rel": str(row.get("file") or ""),
                "revision": int(row.get("revision") or 0),
                "status": str(row.get("status") or ""),
                "source": "hunk_revision",
                "requirement_id": rid,
                "detail_ref": _pointer(
                    "requirement", rid,
                    query={"requirement_id": rid,
                           "session_id": row.get("session_id") or ""}),
            })

    # ---- sessions + root-task evidence/claims ----------------------------
    for rec in sessions:
        sid = str(getattr(rec, "session_id", "") or "")
        folder_name = str(getattr(rec, "folder_name", "")
                          or getattr(rec, "folder", "") or "")
        if folder is not None and folder_name != folder:
            continue
        meta = getattr(rec, "metadata", None)
        meta = meta if isinstance(meta, dict) else {}
        st = stats.get(sid) if isinstance(stats.get(sid), dict) else {}
        live = live_by_sid.get(sid) or {}
        live_state = str(live.get("state") or "").strip().lower()
        persisted_status = str(
            live_state or meta.get("last_status") or meta.get("status") or ""
        ).strip().lower()
        badge = str(getattr(rec, "status_badge", "") or "")
        title = _text(getattr(rec, "title", "") or meta.get("title") or sid, 200)
        item_id = _item_id("session", sid)
        ptr = _pointer("session", item_id, label=sid,
                       query={"session_id": sid, "kind": "session"})
        card = {
            "id": item_id,
            "item_id": item_id,
            "kind": "session",
            "category": "sessions",
            "title": title or sid,
            "summary": (f"{getattr(rec, 'mode', '') or 'session'}"
                        f" · {folder_name or 'Unfiled'}"
                        f" · {persisted_status or badge or 'idle'}"),
            "session_id": sid,
            "folder": folder_name,
            "folder_name": folder_name,
            "mode": str(getattr(rec, "mode", "") or ""),
            "status": persisted_status or badge or "idle",
            "status_badge": badge,
            "pinned": bool(getattr(rec, "pinned", False)),
            "archived": bool(getattr(rec, "archived", False)),
            "git_branch": str(getattr(rec, "git_branch", "") or ""),
            "pr_url": str(getattr(rec, "pr_url", "") or ""),
            "tags": list(getattr(rec, "tags", ()) or ()),
            "parent_session_id": str(getattr(rec, "parent_session_id", "") or ""),
            "worktree_path": str(getattr(rec, "worktree_path", "") or ""),
            "worktree_status": str(getattr(rec, "worktree_status", "")
                                   or st.get("worktree_status") or ""),
            "model": str(st.get("model") or meta.get("model") or ""),
            "turn_count": int(st.get("turn_count") or 0),
            "updated_at": float(getattr(rec, "updated_at", 0.0) or 0.0),
            "created_at": float(getattr(rec, "created_at", 0.0) or 0.0),
            "active": bool(live),
            "task": _text(live.get("task") or "", 200),
            "error": _text(live.get("error") or "", 200),
            "detail_ref": ptr,
            "pointers": {"detail": ptr},
        }
        cats["sessions"].append(card)
        section_cards["sessions"].append(card)
        attention = (
            persisted_status in ("error", "failed", "blocked", "waiting_permission",
                                 "waiting_review", "needs_attention")
            or (badge and badge.strip().lower() not in
                ("ok", "none", "normal", "active"))
            or str(card["worktree_status"]).strip().lower() in
               ("dirty", "conflict", "error", "failed", "missing",
                "needs_attention", "attention")
        )
        if attention:
            add_blocked({
                "id": _item_id("blocked", f"session:{sid}"),
                "item_id": _item_id("blocked", f"session:{sid}"),
                "kind": "blocked",
                "category": "blocked",
                "title": title or sid,
                "summary": f"session {sid} needs attention: "
                           f"{persisted_status or badge or 'blocked'}",
                "reason": persisted_status or badge or "needs_attention",
                "session_id": sid,
                "folder": folder_name,
                "folder_name": folder_name,
                "status": persisted_status or badge or "blocked",
                "detail_ref": ptr,
                "pointers": {"detail": ptr},
            })

        rt = root_tasks.get(sid) or {}
        # criteria/objectives define requirement groups even without diffs.
        for key in ("criteria", "objectives"):
            for obj in rt.get(key) or []:
                req_ids = _req_ids_in(obj)
                for rid in req_ids:
                    group = ensure_req(rid)
                    if isinstance(obj, dict) and obj.get("text"):
                        group["title"] = _text(obj.get("text"), 120) or rid
                    if isinstance(obj, dict) and str(obj.get("status") or "").lower() in (
                            "failed", "blocked", "error"):
                        group["failed"] = True
        # verification evidence and unresolved claims.
        for check in rt.get("failing_checks") or []:
            req_ids = _req_ids_in(check) or [""]
            summary = _text(
                (check.get("summary") if isinstance(check, dict) else "")
                or (check.get("text") if isinstance(check, dict) else check)
                or "failing check", 200)
            failed_row = {
                "kind": "failing_check",
                "session_id": sid,
                "status": "failed",
                "summary": summary,
                "requirement_id": req_ids[0] if req_ids and req_ids[0] else "",
                "detail_ref": _pointer("session", _item_id("session", sid),
                                       query={"session_id": sid}),
            }
            if isinstance(check, dict) and check.get("unresolved"):
                failed_row["unresolved"] = True
            for rid in req_ids:
                if rid:
                    group = ensure_req(rid)
                    group["failed"] = True
                    group["status"] = "failed"
                    group["verification_evidence"].append(dict(failed_row))
                    if failed_row.get("unresolved") or (
                            isinstance(check, dict)
                                and str(check.get("status") or "").lower()
                                in ("unresolved", "open", "pending")):
                        group["unresolved_claims"].append({
                            "claim": summary,
                            "status": "unresolved",
                            "session_id": sid,
                            "requirement_id": rid,
                        })
            add_blocked({
                "id": _item_id("blocked", f"check:{sid}:{hashlib.sha256(summary.encode('utf-8')).hexdigest()[:10]}"),
                "item_id": _item_id("blocked", f"check:{sid}:{summary[:24]}"),
                "kind": "blocked",
                "category": "blocked",
                "title": summary,
                "summary": f"failing check in session {sid}: {summary}",
                "reason": "failing_check",
                "status": "failed",
                "session_id": sid,
                "requirement_id": req_ids[0] if req_ids and req_ids[0] else "",
                "folder": folder_name,
                "folder_name": folder_name,
                "detail_ref": _pointer(
                    "requirement", req_ids[0] if req_ids and req_ids[0] else
                    _item_id("session", sid),
                    query={"requirement_id": req_ids[0] if req_ids else "",
                           "session_id": sid}),
            })
        for item in rt.get("pending_approvals") or []:
            if not isinstance(item, dict):
                item = {"summary": str(item)}
            summary = _text(item.get("summary") or item.get("title")
                            or item.get("text") or "pending approval", 200)
            req_ids = _req_ids_in(item)
            aid = str(item.get("approval_id") or item.get("id")
                      or hashlib.sha256(summary.encode("utf-8")).hexdigest()[:10])
            ptr2 = _pointer("session", _item_id("session", sid),
                            query={"session_id": sid})
            approval_card = {
                "id": _item_id("approval", f"root:{sid}:{aid}"),
                "item_id": _item_id("approval", f"root:{sid}:{aid}"),
                "kind": "approval",
                "category": "approvals",
                "title": summary,
                "summary": f"pending approval in session {sid}",
                "status": "pending",
                "source": "root_task",
                "session_id": sid,
                "folder": folder_name,
                "folder_name": folder_name,
                "requirement_ids": req_ids,
                "detail_ref": ptr2,
                "pointers": {"detail": ptr2},
            }
            if folder is not None and folder_name != folder:
                pass
            else:
                cats["approvals"].append(approval_card)
                section_cards["approvals"].append(approval_card)
            for rid in req_ids:
                ensure_req(rid)["unresolved_claims"].append({
                    "claim": summary, "status": "pending_approval",
                    "session_id": sid, "requirement_id": rid,
                })
        raw_ev = rt.get("objective_evidence")
        if isinstance(raw_ev, dict):
            ev_rows = [
                ({"requirement_id": k, **v} if isinstance(v, dict)
                 else {"requirement_id": k, "status": str(v)})
                for k, v in raw_ev.items()
            ]
        elif isinstance(raw_ev, list):
            ev_rows = [ev for ev in raw_ev if isinstance(ev, dict)]
        else:
            ev_rows = []
        for ev in ev_rows:
            req_ids = _req_ids_in(ev)
            status = str(ev.get("status") or "").strip().lower()
            for rid in req_ids:
                group = ensure_req(rid)
                group["verification_evidence"].append({
                    "kind": "objective_evidence",
                    "session_id": sid,
                    "status": status or "recorded",
                    "summary": _text(ev.get("summary") or ev.get("text")
                                     or ev.get("evidence") or "", 200),
                    "requirement_id": rid,
                })
                if status in ("passed", "verified", "ok", "met", "complete"):
                    group["verified"] = True
                elif status in ("failed", "error", "blocked", "unverified"):
                    group["failed"] = True
        for met in rt.get("met_objectives") or []:
            for rid in _req_ids_in(met):
                ensure_req(rid)["verified"] = True
        # metadata claims/evidence (optional, additive).
        for key in ("unresolved_claims", "claims"):
            for claim in meta.get(key) or []:
                if not isinstance(claim, dict):
                    claim = {"claim": str(claim)}
                text = _text(claim.get("claim") or claim.get("text")
                             or claim.get("summary") or "", 200)
                req_ids = _req_ids_in(claim)
                row = {
                    "claim": text,
                    "status": str(claim.get("status") or "unresolved"),
                    "session_id": sid,
                    "requirement_ids": req_ids,
                }
                for rid in req_ids:
                    ensure_req(rid)["unresolved_claims"].append(row)
        # pending work that blocks.
        for item in rt.get("remaining_work") or []:
            status = str(item.get("status") if isinstance(item, dict) else "").lower()
            if status in ("blocked", "waiting", "pending_approval", "failed"):
                text = _text(item.get("summary") or item.get("text")
                             if isinstance(item, dict) else item, 200)
                req_ids = _req_ids_in(item)
                add_blocked({
                    "id": _item_id("blocked", f"work:{sid}:{text[:24]}"),
                    "item_id": _item_id("blocked", f"work:{sid}:{text[:24]}"),
                    "kind": "blocked",
                    "category": "blocked",
                    "title": text or "blocked work",
                    "summary": f"{status} work in session {sid}: {text}",
                    "reason": status or "blocked",
                    "status": status or "blocked",
                    "session_id": sid,
                    "requirement_id": req_ids[0] if req_ids else "",
                    "folder": folder_name,
                    "folder_name": folder_name,
                    "detail_ref": ptr,
                })

    # ---- active agents / live daemon sessions ----------------------------
    for live in live_sessions or []:
        if not isinstance(live, dict):
            continue
        sid = str(live.get("session_id") or "")
        if not sid:
            continue
        folder_name = folder_by_sid.get(sid, "")
        if folder is not None and folder_name != folder:
            continue
        state = str(live.get("state") or "unknown")
        item_id = _item_id("agent", sid)
        ptr = _pointer("agent", item_id, label=sid,
                       query={"session_id": sid, "kind": "agent"})
        card = {
            "id": item_id,
            "item_id": item_id,
            "kind": "agent",
            "category": "agents",
            "title": _text(live.get("task") or sid, 200) or sid,
            "summary": f"agent {sid} · {state}",
            "session_id": sid,
            "state": state,
            "status": state,
            "background": bool(live.get("background", True)),
            "task": _text(live.get("task") or "", 200),
            "error": _text(live.get("error") or "", 200),
            "cost_usd": float(live.get("cost_usd") or 0.0),
            "tokens": live.get("tokens") if isinstance(live.get("tokens"), dict)
            else {},
            "progress": live.get("progress") if isinstance(live.get("progress"), dict)
            else {},
            "folder": folder_name,
            "folder_name": folder_name,
            "updated_at": float(live.get("last_activity")
                                or live.get("created_at") or 0.0),
            "detail_ref": ptr,
            "pointers": {"detail": ptr},
        }
        cats["agents"].append(card)
        section_cards["agents"].append(card)
        if state in ("failed", "error", "waiting_permission", "blocked",
                     "cancelled"):
            add_blocked({
                "id": _item_id("blocked", f"agent:{sid}"),
                "item_id": _item_id("blocked", f"agent:{sid}"),
                "kind": "blocked",
                "category": "blocked",
                "title": card["title"],
                "summary": f"agent {sid} is {state}",
                "reason": state,
                "status": state,
                "session_id": sid,
                "folder": folder_name,
                "folder_name": folder_name,
                "detail_ref": ptr,
            })

    # ---- worktrees -------------------------------------------------------
    worktrees_seen: set[str] = set()
    try:
        from . import worktree as wt
        for path, branch in wt.list_paths(rootp):
            p = Path(path)
            name = p.name
            if not name or name in worktrees_seen:
                continue
            worktrees_seen.add(name)
            br = str(branch or "").replace("refs/heads/", "", 1)
            try:
                dirty = bool(wt.is_dirty(p))
            except Exception:
                dirty = False
            item_id = _item_id("worktree", name)
            ptr = _pointer("worktree", item_id, label=name,
                           query={"item_id": item_id, "kind": "worktree"})
            card = {
                "id": item_id,
                "item_id": item_id,
                "kind": "worktree",
                "category": "worktrees",
                "title": name,
                "summary": f"{br or 'worktree'}"
                           + (" · dirty" if dirty else ""),
                "name": name,
                "path": str(p),
                "branch": _text(br, 200),
                "dirty": dirty,
                "folder": "",
                "folder_name": "",
                "detail_ref": ptr,
                "pointers": {"detail": ptr},
            }
            cats["worktrees"].append(card)
            section_cards["worktrees"].append(card)
    except Exception:
        pass
    for rec in sessions:
        wt_path = str(getattr(rec, "worktree_path", "") or "")
        if not wt_path:
            continue
        name = Path(wt_path).name
        if not name or name in worktrees_seen:
            continue
        worktrees_seen.add(name)
        folder_name = str(getattr(rec, "folder_name", "") or "")
        item_id = _item_id("worktree", name)
        ptr = _pointer("worktree", item_id, label=name,
                       query={"item_id": item_id, "kind": "worktree"})
        card = {
            "id": item_id,
            "item_id": item_id,
            "kind": "worktree",
            "category": "worktrees",
            "title": name,
            "summary": str(getattr(rec, "worktree_status", "") or "worktree"),
            "name": name,
            "path": wt_path,
            "branch": _text(getattr(rec, "git_branch", "") or "", 200),
            "dirty": str(getattr(rec, "worktree_status", "")).lower() == "dirty",
            "session_id": str(getattr(rec, "session_id", "") or ""),
            "folder": folder_name,
            "folder_name": folder_name,
            "detail_ref": ptr,
            "pointers": {"detail": ptr},
        }
        cats["worktrees"].append(card)
        section_cards["worktrees"].append(card)

    # ---- notes (memory) --------------------------------------------------
    try:
        from . import memory as memory_mod
        entries = list(memory_mod.entries(rootp))
    except Exception:
        entries = []
    note_index = 0
    for scope, category, text in entries:
        if str(category or "") != "notes":
            continue
        note_index += 1
        item_id = _item_id("note", f"{scope}:{note_index}")
        ptr = _pointer("note", item_id, label=f"{scope} note {note_index}",
                       query={"item_id": item_id, "kind": "note"})
        cats["notes"].append({
            "id": item_id,
            "item_id": item_id,
            "kind": "note",
            "category": "notes",
            "title": _text(text, 80),
            "summary": _text(text, 160),
            "scope": str(scope),
            "note_category": str(category),
            "index": note_index,
            "folder": "",
            "folder_name": "",
            "detail_ref": ptr,
            "pointers": {"detail": ptr},
        })
        section_cards["notes"].append(cats["notes"][-1])

    # ---- spend -----------------------------------------------------------
    try:
        from . import instance_paths
        billing_dir = instance_paths.project_state_dir(rootp) / "billing"
    except Exception:
        billing_dir = rootp / ".pedacito" / "billing"
    if billing_dir.is_dir():
        for path in sorted(billing_dir.glob("*.json")):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                data = _read_json_safe(path)
            except OSError:
                continue
            if not isinstance(data, dict):
                continue
            entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
            total = 0.0
            for entry in entries:
                total += _extract_spend(entry)
            if not total:
                total = _extract_spend(data)
            item_id = _item_id("spend", f"ledger:{path.stem}")
            ptr = _pointer("spend", item_id, label=path.stem,
                           query={"item_id": item_id, "kind": "spend"})
            card = {
                "id": item_id,
                "item_id": item_id,
                "kind": "spend",
                "category": "spend",
                "title": f"spend · {path.stem}",
                "summary": f"${total:.4f} across {len(entries)} receipt(s)",
                "cost_usd": round(total, 6),
                "entry_count": len(entries),
                "ledger": path.name,
                "folder": "",
                "folder_name": "",
                "detail_ref": ptr,
                "pointers": {"detail": ptr},
            }
            cats["spend"].append(card)
            section_cards["spend"].append(card)
    for sid, rt in root_tasks.items():
        spend = rt.get("spend")
        amount = _extract_spend(spend)
        if not amount:
            continue
        folder_name = folder_by_sid.get(sid, "")
        item_id = _item_id("spend", f"session:{sid}")
        ptr = _pointer("spend", item_id, label=f"session {sid}",
                       query={"item_id": item_id, "kind": "spend"})
        cats["spend"].append({
            "id": item_id,
            "item_id": item_id,
            "kind": "spend",
            "category": "spend",
            "title": f"spend · session {sid}",
            "summary": f"${amount:.4f} recorded on root task",
            "cost_usd": round(amount, 6),
            "session_id": sid,
            "folder": folder_name,
            "folder_name": folder_name,
            "detail_ref": ptr,
            "pointers": {"detail": ptr},
        })
        section_cards["spend"].append(cats["spend"][-1])

    # ---- results: checkpoints, receipts, artifacts -----------------------
    try:
        from . import checkpoints as checkpoints_mod
        for cp in list(checkpoints_mod.list_checkpoints(rootp))[-25:][::-1]:
            if not isinstance(cp, dict):
                continue
            cid = str(cp.get("id") or "")
            if not cid:
                continue
            item_id = _item_id("result", f"checkpoint:{cid}")
            ptr = _pointer("result", item_id, label=cid,
                           query={"item_id": item_id, "kind": "result"})
            cats["results"].append({
                "id": item_id,
                "item_id": item_id,
                "kind": "result",
                "category": "results",
                "result_type": "checkpoint",
                "title": _text(cp.get("label") or cid, 160),
                "summary": f"checkpoint {cid}"
                           + (f" · {_text(cp.get('label'), 80)}"
                              if cp.get("label") else ""),
                "checkpoint_id": cid,
                "mode": str(cp.get("mode") or ""),
                "created_at": float(cp.get("created_at") or 0.0),
                "head": bool(cp.get("head") or cp.get("is_head")),
                "folder": "",
                "folder_name": "",
                "detail_ref": ptr,
                "pointers": {"detail": ptr},
            })
            section_cards["results"].append(cats["results"][-1])
    except Exception:
        pass
    try:
        from . import artifacts as artifacts_mod
        for art in artifacts_mod.list_artifacts(rootp)[-20:][::-1]:
            summary = artifacts_mod.summary(art) if hasattr(artifacts_mod, "summary") else {}
            aid = str(getattr(art, "artifact_id", "") or summary.get("artifact_id") or "")
            if not aid:
                continue
            item_id = _item_id("result", f"artifact:{aid}")
            ptr = _pointer("result", item_id, label=aid,
                           query={"item_id": item_id, "kind": "result"})
            cats["results"].append({
                "id": item_id,
                "item_id": item_id,
                "kind": "result",
                "category": "results",
                "result_type": "artifact",
                "title": _text(getattr(art, "title", "") or aid, 160),
                "summary": f"artifact {getattr(art, 'kind', '')} · {aid}",
                "artifact_id": aid,
                "created_at": float(getattr(art, "created_at", 0.0) or 0.0),
                "folder": "",
                "folder_name": "",
                "detail_ref": ptr,
                "pointers": {"detail": ptr},
            })
            section_cards["results"].append(cats["results"][-1])
    except Exception:
        pass
    for sid, rt in root_tasks.items():
        for idx, receipt in enumerate(rt.get("receipts") or []):
            text = _text(
                receipt.get("summary") if isinstance(receipt, dict)
                else receipt, 160)
            if not text:
                continue
            rid = str(receipt.get("receipt_id") or receipt.get("id")
                      if isinstance(receipt, dict) else idx)
            item_id = _item_id("result", f"receipt:{sid}:{rid}")
            folder_name = folder_by_sid.get(sid, "")
            ptr = _pointer("result", item_id,
                           query={"item_id": item_id, "kind": "result"})
            card = {
                "id": item_id,
                "item_id": item_id,
                "kind": "result",
                "category": "results",
                "result_type": "receipt",
                "title": text,
                "summary": text,
                "session_id": sid,
                "receipt": redact_payload(receipt) if isinstance(receipt, dict)
                else text,
                "folder": folder_name,
                "folder_name": folder_name,
                "detail_ref": ptr,
                "pointers": {"detail": ptr},
            }
            cats["results"].append(card)
            section_cards["results"].append(card)

    # ---- finalize requirement groups ------------------------------------
    requirements: list[dict[str, Any]] = []
    for rid in sorted(req_groups, key=lambda r: (
            int(r[1:]) if r.startswith("R") and r[1:].isdigit() else 9999, r)):
        group = req_groups[rid]
        if group["failed"]:
            group["status"] = "failed"
        elif group["verified"]:
            group["status"] = "verified"
        else:
            group["status"] = "pending"
        group["summary"] = (
            f"{rid}: {group['status']} · {len(group['hunks'])} hunk(s) · "
            f"{len(group['diffs'])} diff(s)"
            + (f" · {len(group['verification_evidence'])} evidence"
               if group["verification_evidence"] else "")
            + (f" · {len(group['unresolved_claims'])} unresolved"
               if group["unresolved_claims"] else ""))
        requirements.append(group)

    # ---- workspace/folder hierarchy (WP-9705 semantics) ------------------
    all_cards: list[dict[str, Any]] = []
    for cat in CATEGORIES:
        if folder is not None:
            cats[cat] = [c for c in cats[cat] if str(c.get("folder") or "") == folder]
            section_cards[cat] = [c for c in section_cards[cat]
                                  if str(c.get("folder") or "") == folder]
        all_cards.extend(cats[cat])
    buckets: dict[str, dict[str, Any]] = {}
    for card in all_cards:
        key = str(card.get("folder") or "")
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "key": key,
                "label": key or "Unfiled",
                "count": 0,
                "counts": {c: 0 for c in CATEGORIES},
                "items": [],
                "categories": {c: [] for c in CATEGORIES},
                "sessions": [],
            }
            buckets[key] = bucket
        bucket["items"].append(card)
        bucket["count"] += 1
        cat = str(card.get("category") or "")
        if cat in bucket["counts"]:
            bucket["counts"][cat] += 1
            bucket["categories"][cat].append(card)
        if cat == "sessions":
            bucket["sessions"].append(card)
    groups = [buckets[k] for k in sorted(buckets, key=lambda k: (k == "", k.casefold()))]
    counts = {cat: len(cats[cat]) for cat in CATEGORIES}
    total = sum(counts.values())
    payload: dict[str, Any] = {
        "ok": True,
        "root": str(rootp),
        "generated_at": now,
        "group_by": str(group_by or "folder"),
        "groups": groups,
        "hierarchy": {
            "group_by": str(group_by or "folder"),
            "groups": groups,
            "folders": [g["key"] for g in groups],
        },
        "categories": {
            cat: {"count": counts[cat], "items": cats[cat]}
            for cat in CATEGORIES
        },
        "counts": counts,
        "total": total,
        "summary": {
            "total": total,
            "counts": counts,
            "blocked": counts["blocked"],
            "approvals": counts["approvals"],
            "active_agents": counts["agents"],
            "failed_requirements": sum(
                1 for r in requirements if r["status"] == "failed"),
        },
        "requirements": requirements,
        "items": all_cards,
        "lazy": True,
        "chain_of_recall": {
            "compact": True,
            "lazy": True,
            "detail_endpoint": _DETAIL_ENDPOINT,
        },
        "pointers": {"detail_endpoint": _DETAIL_ENDPOINT, "lazy": True},
        "side_effects": 0,
    }
    for cat in CATEGORIES:
        payload[cat] = cats[cat]
    if folder is not None:
        payload["folder"] = folder
    return payload


aggregate = snapshot


# ---------------------------------------------------------------------------
# lazy detail fetch
# ---------------------------------------------------------------------------
def _find_live_review(review_queues: Any, queue: Any, session_id: str,
                      review_id: str):
    for q in _iter_queues(review_queues, queue):
        try:
            rv = q.get(review_id) if review_id else None
        except Exception:
            rv = None
        if rv is not None:
            if session_id and str(getattr(rv, "session_id", "") or "") != session_id:
                continue
            return q, rv
    return None, None


def _latest_review_envelope(rows: list[dict[str, Any]]
                            ) -> dict[str, Any] | None:
    """The live envelope for one review id out of (possibly superseded) rows.

    ``list_staged_reviews(include_superseded=True)`` returns rows oldest
    first, so a naive first-match scan would surface a STALE superseded
    revision after a hunk revise. Prefer the pending row with the highest
    revision; fall back to the highest revision overall (a decided review's
    latest terminal record). Superseded history stays retrievable through
    ``list_staged_reviews`` itself.
    """
    pending = [r for r in rows if isinstance(r, dict)
               and str(r.get("status") or "") == "pending"]
    pool = pending or [r for r in rows if isinstance(r, dict)]
    if not pool:
        return None
    return max(pool, key=lambda r: int(r.get("revision") or 0))


def _load_review_record(root: Path, session_id: str, review_id: str,
                        review_queues: Any = None, queue: Any = None
                        ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return (record, meta) for a live or durable staged review."""
    q, rv = _find_live_review(review_queues, queue, session_id, review_id)
    if rv is not None:
        rec = _review_record_from_live(rv, root)
        rec["session_id"] = str(getattr(rv, "session_id", "") or session_id)
        rec["review_id"] = str(getattr(rv, "review_id", "") or review_id)
        return rec, {
            "source": "live",
            "session_id": rec["session_id"],
            "review_id": rec["review_id"],
            "revision": int(getattr(rv, "revision", 1) or 1),
            "status": "pending" if not getattr(rv, "outcome", "") else
                      str(getattr(rv, "outcome", "")),
        }
    try:
        from . import session_store
        with session_store.SessionStore(root, read_only=True) as store:
            envelope = None
            if session_id and review_id:
                envelope = store.get_staged_review(session_id, review_id)
            if envelope is None and review_id:
                rows = [row for row in store.list_staged_reviews(
                        session_id=session_id, include_superseded=True)
                        if str(row.get("review_id") or "") == review_id]
                envelope = _latest_review_envelope(rows)
            if not isinstance(envelope, dict):
                return None, {}
            record = envelope.get("record")
            if not isinstance(record, dict):
                return None, {}
            rec = copy.deepcopy(record)
            rec["session_id"] = str(envelope.get("session_id")
                                    or rec.get("session_id") or session_id)
            rec["review_id"] = str(envelope.get("review_id")
                                   or rec.get("review_id") or review_id)
            rec["revision"] = int(envelope.get("revision")
                                  or rec.get("revision") or 1)
            rec["status"] = str(envelope.get("status") or "pending")
            return rec, {
                "source": "durable",
                "session_id": rec["session_id"],
                "review_id": rec["review_id"],
                "revision": rec["revision"],
                "status": rec["status"],
            }
    except Exception:
        return None, {}
    return None, {}


def _full_review_files(record: dict[str, Any], rel_filter: str = "") -> tuple[list[dict[str, Any]], str]:
    files_out: list[dict[str, Any]] = []
    combined: list[str] = []
    for item in record.get("files") or []:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("rel") or "")
        if rel_filter and rel != rel_filter:
            continue
        before = str(item.get("before_text") or "")
        after = str(item.get("after_text") or "")
        diff = "".join(difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{rel}", tofile=f"b/{rel}"))
        if not diff and before == after:
            diff = ""
        diff = security.redact_secrets_in_text(safety.redact(diff))
        combined.append(diff)
        hunks = []
        hunk_ids = list(item.get("hunk_ids") or [])
        for idx, h in enumerate(item.get("hunks") or []):
            if not isinstance(h, dict):
                continue
            hunk_row = dict(h)
            hunk_row.setdefault("hunk_id", hunk_ids[idx] if idx < len(hunk_ids) else "")
            hunk_row.setdefault("index", idx)
            hunks.append(hunk_row)
        files_out.append({
            "rel": rel,
            "added": int(item.get("added") or 0),
            "removed": int(item.get("removed") or 0),
            "deleted": bool(item.get("deleted", False)),
            "removed_source": bool(item.get("removed_source", False)),
            "clauses": list(item.get("clauses") or []),
            "requirement_ids": _req_ids_in(item.get("clauses") or []),
            "message": _text(item.get("message") or "", 300),
            "sha": str(item.get("sha") or ""),
            "before_text": security.redact_secrets_in_text(
                safety.redact(before)) if before else "",
            "after_text": security.redact_secrets_in_text(
                safety.redact(after)) if after else "",
            "diff": diff,
            "hunks": redact_payload(hunks),
            "hunk_ids": list(hunk_ids),
            "hunk_selection": item.get("hunk_selection"),
            "edited": bool(item.get("edited", False)),
        })
    return files_out, "\n".join(d for d in combined if d)


def _review_revisions(root: Path, session_id: str, review_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        from . import session_store
        with session_store.SessionStore(root, read_only=True) as store:
            for row in store.list_staged_reviews(
                    session_id=session_id, include_superseded=True):
                if str(row.get("review_id") or "") != review_id:
                    continue
                out.append({
                    "revision": int(row.get("revision") or 0),
                    "status": str(row.get("status") or ""),
                    "created_at": float(row.get("created_at") or 0.0),
                    "updated_at": float(row.get("updated_at") or 0.0),
                    "decided_at": row.get("decided_at"),
                })
    except Exception:
        pass
    return sorted(out, key=lambda r: r.get("revision", 0))


def _review_detail_payload(root: Path, session_id: str, review_id: str, *,
                           rel: str = "", review_queues: Any = None,
                           queue: Any = None) -> dict[str, Any] | None:
    rec, meta = _load_review_record(
        root, session_id, review_id, review_queues, queue)
    if rec is None:
        return None
    sid = str(meta.get("session_id") or rec.get("session_id") or session_id)
    rid = str(meta.get("review_id") or rec.get("review_id") or review_id)
    files, diff = _full_review_files(rec, rel_filter=rel)
    item_id = _item_id("approval", f"{sid}:{rid}" if sid else rid)
    ptr = _pointer("approval", item_id, label=rid,
                   query={"review_id": rid, "session_id": sid})
    turns = _session_turns(root, sid, limit=200)
    events = _read_event_log(root, sid, limit=200)
    return {
        "ok": True,
        "loaded": True,
        "kind": "approval",
        "item_id": item_id,
        "review_id": rid,
        "session_id": sid,
        "task": _text(rec.get("task") or "", 400),
        "revision": int(meta.get("revision") or rec.get("revision") or 1),
        "status": str(meta.get("status") or rec.get("status") or "pending"),
        "outcome": str(rec.get("outcome") or ""),
        "partial_ok": bool(rec.get("partial_ok", True)),
        "clause_texts": {str(k): _text(v, 200)
                         for k, v in (rec.get("clause_texts") or {}).items()},
        "files": files,
        "diff": security.redact_secrets_in_text(safety.redact(diff)),
        "hunks": [h for f in files for h in f.get("hunks") or []],
        "logs": events,
        "log": events,
        "events": turns,
        "event_trace": turns,
        "revisions": _review_revisions(root, sid, rid),
        "detail_ref": ptr,
        "pointers": {
            "detail": ptr,
            "log": supervision.make_pointer(
                "log", f"{sid}:log",
                hint="full event log lazy pointer"),
            "events": supervision.make_pointer(
                "events", f"{sid}:events",
                hint="session turn trace lazy pointer"),
        },
        "side_effects": 0,
    }


def _requirement_detail(root: Path, requirement_id: str, *,
                        review_queues: Any = None, queue: Any = None,
                        live_sessions: list[dict[str, Any]] | None = None
                        ) -> dict[str, Any] | None:
    rid = _normalize_req_id(requirement_id)
    snap = snapshot(root, review_queues=review_queues, queue=queue,
                    live_sessions=live_sessions)
    group = next((r for r in snap.get("requirements") or []
                  if r.get("requirement_id") == rid), None)
    if group is None:
        return None
    out = copy.deepcopy(group)
    review_details: list[dict[str, Any]] = []
    seen_reviews: set[tuple[str, str]] = set()
    for h in group.get("hunks") or []:
        key = (str(h.get("session_id") or ""), str(h.get("review_id") or ""))
        if not key[1] or key in seen_reviews:
            continue
        seen_reviews.add(key)
        det = _review_detail_payload(
            root, key[0], key[1], rel=str(h.get("rel") or ""),
            review_queues=review_queues, queue=queue)
        if det:
            review_details.append(det)
    out.update({
        "ok": True,
        "loaded": True,
        "kind": "requirement",
        "item_id": _item_id("requirement", rid),
        "requirement_id": rid,
        "review_details": review_details,
        "logs": [r for d in review_details for r in (d.get("logs") or [])][:200],
        "events": [r for d in review_details for r in (d.get("events") or [])][:200],
        "side_effects": 0,
    })
    out["event_trace"] = out["events"]
    out["detail_ref"] = _pointer("requirement", rid, label=rid,
                                 query={"requirement_id": rid})
    return out


def _item_prefix(item_id: str) -> tuple[str, str]:
    text = str(item_id or "")
    if ":" in text:
        head, _, rest = text.partition(":")
        return head, rest
    return "", text


def detail(
    root: Any = None,
    *,
    item_id: str = "",
    kind: str = "",
    item_kind: str = "",
    id: str = "",
    session_id: str = "",
    review_id: str = "",
    requirement_id: str = "",
    rel: str = "",
    queue: Any = None,
    review_queues: Any = None,
    live_sessions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Explicit lazy fetch of full diff/log/event detail for one inbox item."""
    rootp = _root_path(root)
    raw_item_id = str(item_id or id or "").strip()
    prefix, rest = _item_prefix(raw_item_id)
    kind_name = str(kind or item_kind or prefix or "").strip().lower()
    if not kind_name and raw_item_id:
        if raw_item_id.startswith("rev_"):
            kind_name = "approval"
            review_id = review_id or raw_item_id
        elif raw_item_id.startswith("ses_"):
            kind_name = "session"
            session_id = session_id or raw_item_id
        elif re.fullmatch(r"(?i)R\d+", raw_item_id):
            kind_name = "requirement"
            requirement_id = requirement_id or raw_item_id.upper()
    if kind_name in ("review", "approval", "hunk"):
        if not review_id and rest:
            parts = rest.split(":")
            if len(parts) >= 2:
                session_id = session_id or parts[0]
                review_id = review_id or parts[1]
            else:
                review_id = rest
        if not review_id:
            review_id = str(rest or raw_item_id)
        if kind_name == "hunk" and not rel and len(rest.split(":")) >= 3:
            rel = rest.split(":")[2]
        payload = _review_detail_payload(
            rootp, session_id, review_id, rel=rel,
            review_queues=review_queues, queue=queue)
        if payload is None:
            return {"ok": False, "loaded": False,
                    "detail": "inbox item not found", "item_id": raw_item_id}
        return payload
    if kind_name == "requirement" or requirement_id:
        req = requirement_id or rest or raw_item_id
        if req.startswith("requirement:"):
            req = req.partition(":")[2]
        payload = _requirement_detail(
            rootp, req, review_queues=review_queues, queue=queue,
            live_sessions=live_sessions)
        if payload is None:
            return {"ok": False, "loaded": False,
                    "detail": f"requirement {req!r} not found",
                    "item_id": raw_item_id}
        return payload
    if kind_name in ("session", "agent"):
        sid = session_id or rest or raw_item_id
        if sid.startswith(("session:", "agent:")):
            sid = sid.split(":", 1)[1]
        session_data = None
        try:
            from . import session_store
            with session_store.SessionStore(rootp, read_only=True) as store:
                rec = store.get_session(sid)
                if rec is not None:
                    rt = store.get_root_task(rec.session_id)
                    session_data = {
                        "session_id": rec.session_id,
                        "title": _text(rec.title, 240),
                        "mode": rec.mode,
                        "project_root": str(rec.project_root),
                        "folder": str(rec.folder_name or ""),
                        "tags": list(rec.tags or ()),
                        "git_branch": rec.git_branch,
                        "pr_url": rec.pr_url,
                        "worktree_path": rec.worktree_path,
                        "worktree_status": rec.worktree_status,
                        "status_badge": rec.status_badge,
                        "pinned": bool(rec.pinned),
                        "archived": bool(rec.archived),
                        "created_at": rec.created_at,
                        "updated_at": rec.updated_at,
                        "root_task": redact_payload(rt.to_dict())
                        if rt is not None else {},
                    }
        except Exception:
            session_data = None
        live = next((s for s in (live_sessions or [])
                     if isinstance(s, dict)
                     and str(s.get("session_id") or "") == sid), None)
        if session_data is None and live is None:
            return {"ok": False, "loaded": False,
                    "detail": "inbox item not found", "item_id": raw_item_id}
        turns = _session_turns(rootp, sid, limit=200)
        events = _read_event_log(rootp, sid, limit=200)
        wt_diff = None
        wt_path = (session_data or {}).get("worktree_path") or ""
        if wt_path:
            try:
                from . import worktree as wt
                res = wt.diff_worktree(rootp, Path(wt_path).name)
                if isinstance(res, dict):
                    wt_diff = redact_payload(res)
            except Exception:
                wt_diff = None
        ptr = _pointer("session", _item_id("session", sid), label=sid,
                       query={"session_id": sid})
        return {
            "ok": True,
            "loaded": True,
            "kind": kind_name or "session",
            "item_id": raw_item_id or _item_id(kind_name or "session", sid),
            "session_id": sid,
            "session": session_data,
            "live": redact_payload(live) if live else None,
            "turns": turns,
            "events": turns,
            "event_trace": turns,
            "logs": events,
            "log": events,
            "worktree_diff": wt_diff,
            "detail_ref": ptr,
            "pointers": {"detail": ptr},
            "side_effects": 0,
        }
    if kind_name == "worktree":
        name = rest or raw_item_id
        if name.startswith("worktree:"):
            name = name.split(":", 1)[1]
        try:
            from . import worktree as wt
            res = wt.diff_worktree(rootp, name)
        except Exception as exc:
            return {"ok": False, "loaded": False,
                    "detail": f"worktree {name!r} not available: {exc}",
                    "item_id": raw_item_id}
        if not isinstance(res, dict) or not res.get("ok"):
            return {"ok": False, "loaded": False,
                    "detail": _text((res or {}).get("detail")
                                    if isinstance(res, dict) else
                                    f"worktree {name!r} not found", 300),
                    "item_id": raw_item_id}
        payload = redact_payload(res)
        payload.update({
            "ok": True, "loaded": True, "kind": "worktree",
            "item_id": raw_item_id or _item_id("worktree", name),
            "logs": [], "events": [], "event_trace": [],
            "side_effects": 0,
        })
        return payload
    if kind_name == "note":
        try:
            from . import memory as memory_mod
            entries = list(memory_mod.entries(rootp))
        except Exception:
            entries = []
        idx = 0
        for scope, category, text in entries:
            if str(category) != "notes":
                continue
            idx += 1
            nid = _item_id("note", f"{scope}:{idx}")
            if raw_item_id == nid or (rest and rest == f"{scope}:{idx}"):
                return {
                    "ok": True, "loaded": True, "kind": "note",
                    "item_id": nid, "scope": str(scope),
                    "category": str(category),
                    "text": _text(text, 2000), "full_text": str(text),
                    "logs": [], "events": [], "event_trace": [],
                    "side_effects": 0,
                }
        return {"ok": False, "loaded": False,
                "detail": "inbox note not found", "item_id": raw_item_id}
    if kind_name == "spend":
        key = rest or raw_item_id
        if key.startswith("spend:"):
            key = key.split(":", 1)[1]
        try:
            from . import instance_paths
            billing_dir = instance_paths.project_state_dir(rootp) / "billing"
        except Exception:
            billing_dir = rootp / ".pedacito" / "billing"
        if key.startswith("ledger:"):
            stem = key.split(":", 1)[1]
            path = billing_dir / f"{stem}.json"
            data = _read_json_safe(path) if path.is_file() else None
            if isinstance(data, dict):
                return {
                    "ok": True, "loaded": True, "kind": "spend",
                    "item_id": raw_item_id or _item_id("spend", key),
                    "ledger": redact_payload(data),
                    "logs": [], "events": [], "event_trace": [],
                    "side_effects": 0,
                }
        if key.startswith("session:"):
            sid = key.split(":", 1)[1]
            try:
                from . import session_store
                with session_store.SessionStore(rootp, read_only=True) as store:
                    rt = store.get_root_task(sid)
                if rt is not None:
                    return {
                        "ok": True, "loaded": True, "kind": "spend",
                        "item_id": raw_item_id or _item_id("spend", key),
                        "session_id": sid,
                        "spend": redact_payload(rt.to_dict().get("spend")),
                        "root_task": redact_payload(rt.to_dict()),
                        "logs": [], "events": [], "event_trace": [],
                        "side_effects": 0,
                    }
            except Exception:
                pass
        return {"ok": False, "loaded": False,
                "detail": "spend item not found", "item_id": raw_item_id}
    if kind_name in ("result", "blocked"):
        # Blocked items that reference a requirement delegate to requirement detail.
        if kind_name == "blocked":
            snap = snapshot(rootp, review_queues=review_queues, queue=queue,
                            live_sessions=live_sessions)
            card = next((c for c in snap.get("blocked") or []
                         if c.get("item_id") == raw_item_id
                         or c.get("id") == raw_item_id), None)
            if card is None and rest:
                card = next((c for c in snap.get("blocked") or []
                             if rest in str(c.get("item_id") or "")
                             or rest in str(c.get("requirement_id") or "")), None)
            if card is None:
                return {"ok": False, "loaded": False,
                        "detail": "blocked item not found",
                        "item_id": raw_item_id}
            rid = str(card.get("requirement_id") or "")
            if rid:
                det = _requirement_detail(rootp, rid,
                                          review_queues=review_queues,
                                          queue=queue,
                                          live_sessions=live_sessions)
                if det is not None:
                    det["blocked_item"] = card
                    det["item_id"] = raw_item_id
                    return det
            sid = str(card.get("session_id") or "")
            if sid:
                return detail(rootp, item_id=_item_id("session", sid),
                              queue=queue, review_queues=review_queues,
                              live_sessions=live_sessions)
            return {"ok": True, "loaded": True, "kind": "blocked",
                    "item_id": raw_item_id, "item": redact_payload(card),
                    "logs": [], "events": [], "event_trace": [],
                    "side_effects": 0}
        # result detail (checkpoint/artifact/receipt)
        if rest.startswith("checkpoint:"):
            cid = rest.split(":", 1)[1]
            try:
                from . import checkpoints as checkpoints_mod
                cp = next((c for c in checkpoints_mod.list_checkpoints(rootp)
                           if isinstance(c, dict) and str(c.get("id")) == cid),
                          None)
            except Exception:
                cp = None
            if cp is None:
                return {"ok": False, "loaded": False,
                        "detail": "inbox item not found", "item_id": raw_item_id}
            return {
                "ok": True, "loaded": True, "kind": "result",
                "result_type": "checkpoint", "item_id": raw_item_id,
                "checkpoint": redact_payload(cp),
                "logs": [], "events": [], "event_trace": [],
                "side_effects": 0,
            }
        if rest.startswith("artifact:"):
            aid = rest.split(":", 1)[1]
            try:
                from . import artifacts as artifacts_mod
                art = next((a for a in artifacts_mod.list_artifacts(rootp)
                            if str(getattr(a, "artifact_id", "")) == aid), None)
            except Exception:
                art = None
            if art is None:
                return {"ok": False, "loaded": False,
                        "detail": "inbox item not found", "item_id": raw_item_id}
            return redact_payload({
                "ok": True, "loaded": True, "kind": "result",
                "result_type": "artifact", "item_id": raw_item_id,
                "artifact": artifacts_mod.summary(art),
                "body": getattr(art, "body", ""),
                "logs": [], "events": [], "event_trace": [],
                "side_effects": 0,
            })
        if rest.startswith("receipt:"):
            return {
                "ok": True, "loaded": True, "kind": "result",
                "result_type": "receipt", "item_id": raw_item_id,
                "receipt_id": rest.split(":", 1)[1],
                "logs": [], "events": [], "event_trace": [],
                "side_effects": 0,
            }
    # fallback: try to resolve by review id / requirement id / session id.
    if review_id:
        det = _review_detail_payload(rootp, session_id, review_id, rel=rel,
                                     review_queues=review_queues, queue=queue)
        if det:
            return det
    return {"ok": False, "loaded": False,
            "detail": "inbox item not found", "item_id": raw_item_id}


get_detail = detail


# ---------------------------------------------------------------------------
# locate a failed requirement from a second client
# ---------------------------------------------------------------------------
def locate(
    root: Any = None,
    requirement_id: str = "",
    *,
    clause: str = "",
    session_id: str = "",
    review_id: str = "",
    item_id: str = "",
    queue: Any = None,
    review_queues: Any = None,
    live_sessions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Locate a failed requirement / review / session by id from any client.

    Uses only durable state when no live review queue is supplied, so a second
    client (CLI while GUI holds the live queue) finds the same requirement,
    review and hunk pointers.
    """
    rootp = _root_path(root)
    req = _normalize_req_id(requirement_id or clause)
    snap = snapshot(rootp, review_queues=review_queues, queue=queue,
                    live_sessions=live_sessions)
    matches: list[dict[str, Any]] = []
    requirement_group: dict[str, Any] | None = None
    if req:
        requirement_group = next(
            (r for r in snap.get("requirements") or []
             if r.get("requirement_id") == req), None)
        if requirement_group is not None:
            matches.append({
                "kind": "requirement",
                "requirement_id": req,
                "status": requirement_group.get("status"),
                "session_id": session_id or "",
                "title": requirement_group.get("title") or req,
                "summary": requirement_group.get("summary") or "",
                "hunk_ids": [h.get("hunk_id") for h in requirement_group.get("hunks") or []
                             if h.get("hunk_id")],
                "review_ids": sorted({h.get("review_id")
                                      for h in requirement_group.get("hunks") or []
                                      if h.get("review_id")}),
                "detail_ref": requirement_group.get("detail_ref"),
                "pointers": requirement_group.get("pointers") or {},
            })
            for h in requirement_group.get("hunks") or []:
                matches.append({
                    "kind": "hunk",
                    "requirement_id": req,
                    "hunk_id": h.get("hunk_id"),
                    "review_id": h.get("review_id"),
                    "session_id": h.get("session_id"),
                    "rel": h.get("rel"),
                    "index": h.get("index"),
                    "reversible": h.get("reversible", True),
                    "clauses": h.get("clauses") or [],
                    "detail_ref": h.get("detail_ref"),
                })
        # Also match approvals/diffs even if requirement group missing.
        for card in snap.get("approvals") or []:
            if req in (card.get("requirement_ids") or []):
                if not any(m.get("review_id") == card.get("review_id")
                           for m in matches):
                    matches.insert(0, {
                        "kind": "approval",
                        "requirement_id": req,
                        "review_id": card.get("review_id"),
                        "session_id": card.get("session_id"),
                        "title": card.get("title"),
                        "summary": card.get("summary"),
                        "detail_ref": card.get("detail_ref"),
                    })
    if review_id:
        found_review = None
        for card in snap.get("approvals") or []:
            if str(card.get("review_id") or "") == str(review_id):
                found_review = card
                break
        if found_review is None:
            rec, meta = _load_review_record(
                rootp, session_id, review_id, review_queues, queue)
            if rec is not None:
                card, _ = _compact_review(
                    rec, session_id=meta.get("session_id") or session_id,
                    review_id=meta.get("review_id") or review_id,
                    root=rootp, folder="", status=str(meta.get("status") or "pending"))
                found_review = card
        if found_review is not None:
            matches.insert(0, {
                "kind": "approval",
                "review_id": found_review.get("review_id"),
                "session_id": found_review.get("session_id"),
                "title": found_review.get("title"),
                "summary": found_review.get("summary"),
                "files": found_review.get("files") or [],
                "detail_ref": found_review.get("detail_ref"),
            })
    if session_id:
        card = next((c for c in snap.get("sessions") or []
                     if str(c.get("session_id") or "") == str(session_id)), None)
        if card is not None:
            matches.append({
                "kind": "session",
                "session_id": session_id,
                "title": card.get("title"),
                "summary": card.get("summary"),
                "detail_ref": card.get("detail_ref"),
            })
        for card in snap.get("approvals") or []:
            if str(card.get("session_id") or "") == str(session_id):
                if not any(m.get("review_id") == card.get("review_id")
                           for m in matches):
                    matches.append({
                        "kind": "approval",
                        "review_id": card.get("review_id"),
                        "session_id": session_id,
                        "title": card.get("title"),
                        "summary": card.get("summary"),
                        "detail_ref": card.get("detail_ref"),
                    })
        for card in snap.get("blocked") or []:
            if str(card.get("session_id") or "") == str(session_id):
                matches.append({
                    "kind": "blocked",
                    "session_id": session_id,
                    "requirement_id": card.get("requirement_id") or "",
                    "title": card.get("title"),
                    "summary": card.get("summary"),
                    "detail_ref": card.get("detail_ref"),
                })
    if item_id:
        match = next((c for c in snap.get("items") or []
                      if c.get("item_id") == item_id or c.get("id") == item_id),
                     None)
        if match is not None:
            matches.insert(0, dict(match))
    # De-duplicate matches by (kind, review_id/hunk_id/item_id/title).
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in matches:
        key = "|".join(str(m.get(k) or "") for k in
                       ("kind", "review_id", "hunk_id", "session_id",
                        "requirement_id", "item_id", "title"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(m)
    first = deduped[0] if deduped else {}
    hunk_ids = sorted({str(m.get("hunk_id")) for m in deduped
                       if m.get("hunk_id")})
    review_ids = sorted({str(m.get("review_id")) for m in deduped
                         if m.get("review_id")})
    found = bool(deduped)
    return {
        "ok": True,
        "found": found,
        "root": str(rootp),
        "query": {
            "requirement_id": req,
            "session_id": str(session_id or ""),
            "review_id": str(review_id or ""),
            "item_id": str(item_id or ""),
        },
        "matches": deduped,
        "match_count": len(deduped),
        "requirement": requirement_group,
        "requirement_id": req,
        "session_id": str(session_id or first.get("session_id") or ""),
        "review_id": str(review_id or first.get("review_id")
                         or (review_ids[0] if review_ids else "")),
        "hunk_ids": hunk_ids,
        "item": first,
        "detail_ref": first.get("detail_ref"),
        "pointers": first.get("pointers") or {
            "detail": first.get("detail_ref")} if first else {},
    }


locate_requirement = locate
locate_failed_requirement = locate


# ---------------------------------------------------------------------------
# revise one hunk of a staged review (durable via review.Queue.revise)
# ---------------------------------------------------------------------------
def _replacement_lines(replacement: Any) -> list[str]:
    text = str(replacement if replacement is not None else "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text == "":
        return []
    if text.endswith("\n"):
        text = text[:-1]
    return text.split("\n")


def _revised_after_text(fd, hunk_index: int, replacement: Any) -> tuple[bool, str, str]:
    """Replace one hunk's changed range in the file's after-text."""
    before = str(getattr(fd, "before_text", "") or "")
    if not before:
        try:
            before = review._before_from_rows(fd)
        except Exception:
            before = ""
    after = str(getattr(fd, "after_text", "") or "")
    a = before.split("\n")
    b = after.split("\n")
    try:
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
        opcodes = sm.get_opcodes()
        groups = review._hunk_groups(opcodes)
    except Exception:
        return False, after, "could not rebuild diff hunks"
    if hunk_index < 0 or hunk_index >= len(groups):
        return False, after, f"unknown hunk index {hunk_index}"
    s, e = groups[hunk_index][0], groups[hunk_index][1]
    start_b = opcodes[s][3]
    end_b = opcodes[e][4]
    if end_b < start_b:
        end_b = start_b
    repl = _replacement_lines(replacement)
    b_new = b[:start_b] + repl + b[end_b:]
    new_after = "\n".join(b_new)
    return True, new_after, ""


def _queue_for_durable_revision(root: Path, session_id: str, review_id: str):
    """Open a writable store-backed ReviewQueue with the durable review loaded."""
    from . import session_store
    store = session_store.SessionStore(root)
    sid = str(session_id or "")
    envelope = None
    if sid:
        envelope = store.get_staged_review(sid, review_id)
    if envelope is None:
        rows = [row for row in store.list_staged_reviews(
            include_superseded=True)
            if str(row.get("review_id") or "") == str(review_id)]
        envelope = _latest_review_envelope(rows)
    if not isinstance(envelope, dict):
        store.close()
        return None, None, None, "unknown review"
    sid = str(envelope.get("session_id") or sid)
    record = envelope.get("record")
    if not isinstance(record, dict):
        store.close()
        return None, None, None, "review record unavailable"
    try:
        staged = review.staged_review_from_record(record)
    except Exception as exc:
        store.close()
        return None, None, None, f"could not load review: {exc}"
    staged.revision = int(envelope.get("revision") or staged.revision or 1)
    if str(envelope.get("status") or "pending") not in ("pending", "stale"):
        store.close()
        return None, None, None, f"this review was already {envelope.get('status')}"
    queue = review.ReviewQueue(
        sid, root=root, store=store, durable=True)
    queue._reviews[str(review_id)] = staged
    return queue, staged, store, ""


def revise_hunk(
    root: Any = None,
    review_id: str = "",
    *,
    session_id: str = "",
    hunk_id: str = "",
    rel: str = "",
    file: str = "",
    hunk_index: int | None = None,
    hunk: Any = None,
    replacement: Any = None,
    text: Any = None,
    after: Any = None,
    base_revision: int | None = None,
    queue: Any = None,
    review_queues: Any = None,
    reason: str = "",
    requirement_id: str = "",
    record_hunk_revision: bool = True,
) -> dict[str, Any]:
    """Revise exactly one hunk of a pending staged review.

    Uses the live :class:`review.ReviewQueue` when supplied (GUI) or the
    durable ``SessionStore`` record (second client/CLI), always going through
    ``ReviewQueue.revise`` so the revision history is append-only durable.
    """
    rootp = _root_path(root)
    rid = str(review_id or "").strip()
    if not rid:
        return {"ok": False, "detail": "review_id is required"}
    repl = replacement if replacement is not None else (
        text if text is not None else after)
    if repl is None:
        return {"ok": False, "detail": "replacement text is required"}
    rel = str(rel or file or "").strip()
    hunk_sel = hunk if hunk is not None else hunk_index
    if hunk_sel is None and hunk_id:
        hunk_sel = None

    # Find a live review queue + staged review.
    target_queue = None
    staged = None
    store = None
    if queue is not None:
        try:
            staged = queue.get(rid)
        except Exception:
            staged = None
        if staged is not None:
            target_queue = queue
    if staged is None and review_queues:
        q, rv = _find_live_review(review_queues, None, session_id, rid)
        if rv is not None:
            target_queue, staged = q, rv
    if staged is None:
        target_queue, staged, store, err = _queue_for_durable_revision(
            rootp, session_id, rid)
        if err:
            code = "not_found" if err == "unknown review" else "conflict"
            return {"ok": False, "detail": err, "error_code": code,
                    "review_id": rid}
    else:
        if session_id and str(getattr(staged, "session_id", "") or "") != session_id:
            return {"ok": False, "detail": "session mismatch",
                    "review_id": rid}
    try:
        sid = str(getattr(staged, "session_id", "") or session_id)
        if getattr(staged, "outcome", ""):
            return {"ok": False, "review_id": rid,
                    "detail": f"this review was already {staged.outcome}"}
        old_revision = int(getattr(staged, "revision", 1) or 1)
        # Locate target file.
        fd = None
        if rel:
            fd = next((d for d in staged.diffs if str(d.rel) == rel), None)
        if fd is None and hunk_id and not rel:
            for cand in staged.diffs:
                before = str(getattr(cand, "before_text", "") or
                             review._before_from_rows(cand))
                after = str(getattr(cand, "after_text", "") or "")
                for h in getattr(cand, "hunks", ()) or []:
                    if review.hunk_id(cand.rel, h, before, after) == hunk_id:
                        fd = cand
                        rel = str(cand.rel)
                        hunk_sel = int(h.index)
                        break
                if fd is not None:
                    break
        if fd is None and not rel and hunk_sel is not None:
            try:
                want_idx = int(hunk_sel)
            except (TypeError, ValueError):
                want_idx = None
            if want_idx is not None:
                matches = [cand for cand in staged.diffs
                           if 0 <= want_idx < len(getattr(cand, "hunks", ()) or ())]
                if len(matches) == 1:
                    fd = matches[0]
                    rel = str(fd.rel)
        if fd is None:
            return {"ok": False, "review_id": rid,
                    "detail": f"file {rel!r} is not in review {rid}"}
        rel = str(fd.rel or rel)
        hl = list(getattr(fd, "hunks", ()) or [])
        if not hl:
            return {"ok": False, "review_id": rid,
                    "detail": f"file {rel!r} has no independently revisable hunks"}
        target_index: int | None = None
        target_hunk_id = str(hunk_id or "")
        if hunk_sel is not None and not str(hunk_sel).strip() == "":
            if isinstance(hunk_sel, str) and re.fullmatch(r"\d+", hunk_sel.strip()):
                target_index = int(hunk_sel.strip())
            elif isinstance(hunk_sel, int) and not isinstance(hunk_sel, bool):
                target_index = int(hunk_sel)
            elif isinstance(hunk_sel, str):
                # Try hunk id or index inside id suffix.
                before = str(getattr(fd, "before_text", "") or
                             review._before_from_rows(fd))
                after = str(getattr(fd, "after_text", "") or "")
                for h in hl:
                    if review.hunk_id(fd.rel, h, before, after) == hunk_sel:
                        target_index = int(h.index)
                        target_hunk_id = hunk_sel
                        break
                if target_index is None:
                    m = re.search(r"(\d+)$", hunk_sel)
                    if m and int(m.group(1)) < len(hl):
                        target_index = int(m.group(1))
        elif target_hunk_id:
            before = str(getattr(fd, "before_text", "") or
                         review._before_from_rows(fd))
            after = str(getattr(fd, "after_text", "") or "")
            for h in hl:
                if review.hunk_id(fd.rel, h, before, after) == target_hunk_id:
                    target_index = int(h.index)
                    break
            if target_index is None and target_hunk_id.isdigit():
                cand = int(target_hunk_id)
                if 0 <= cand < len(hl):
                    target_index = cand
        if target_index is None:
            if len(hl) == 1:
                target_index = int(getattr(hl[0], "index", 0))
            else:
                return {"ok": False, "review_id": rid,
                        "detail": "hunk_id or hunk index is required for a multi-hunk file"}
        if target_index < 0 or target_index >= len(hl):
            return {"ok": False, "review_id": rid,
                    "detail": f"unknown hunk {target_index} for {rel}"}
        before = str(getattr(fd, "before_text", "") or
                     review._before_from_rows(fd))
        old_after = str(getattr(fd, "after_text", "") or "")
        target_hunk = hl[target_index]
        if not target_hunk_id:
            try:
                target_hunk_id = review.hunk_id(fd.rel, target_hunk, before, old_after)
            except Exception:
                target_hunk_id = f"{rel}:{target_index}"
        ok, new_after, err = _revised_after_text(fd, target_index, repl)
        if not ok:
            return {"ok": False, "review_id": rid, "detail": err}
        new_diffs = []
        for d in staged.diffs:
            if d is fd:
                nd = copy.deepcopy(d)
                nd.after_text = new_after
                rows, added, removed, hunks = review.build_diff(before, new_after)
                nd.rows, nd.added, nd.removed, nd.hunks = rows, added, removed, hunks
                nd.hunk_selection = None
                new_diffs.append(nd)
            else:
                new_diffs.append(copy.deepcopy(d))
        # Durable/live revision via ReviewQueue.revise (append-only history).
        ok, detail = target_queue.revise(rid, diffs=new_diffs)
        if not ok:
            return {"ok": False, "review_id": rid, "detail": detail}
        new_revision = int(getattr(staged, "revision", old_revision + 1)
                           or old_revision + 1)
        # If a live non-durable queue revised, mirror the durable record when
        # one exists so a second client sees the same revision.
        if (record_hunk_revision and not getattr(target_queue, "durable", False)
                and getattr(staged, "on_discard", None) is None):
            try:
                from . import session_store
                with session_store.SessionStore(rootp) as store2:
                    latest = store2.get_staged_review(sid, rid)
                    if isinstance(latest, dict) and latest.get("status") == "pending":
                        rec = review.staged_review_record(
                            staged, revision=new_revision, root=rootp)
                        out = store2.revise_staged_review(
                            sid, rid, rec,
                            base_revision=int(latest.get("revision") or 1))
                        if out.get("ok"):
                            if out.get("status") == "unchanged":
                                new_revision = int(latest.get("revision")
                                                   or new_revision)
                            else:
                                new_revision = int(out.get("revision")
                                                   or new_revision)
                            staged.revision = new_revision
            except Exception:
                pass
        # Also append a durable per-hunk revision in SessionStore.
        hunk_record = None
        if record_hunk_revision:
            try:
                from . import session_store
                req_id = (requirement_id
                          or next((c for c in _req_ids_in(
                              getattr(fd, "clauses", ()) or ())), ""))
                # Persist in the same durable store used by the queue when it
                # owns one, otherwise a fresh writer.
                owned_store = None
                if store is not None:
                    use_store = store
                elif getattr(target_queue, "_store", None) is not None:
                    use_store = target_queue._store
                else:
                    owned_store = session_store.SessionStore(rootp)
                    use_store = owned_store
                try:
                    hunk_record = use_store.revise_hunk(
                        target_hunk_id, session_id=sid, before=old_after,
                        after=str(repl), file=rel, reason=(
                            reason or "inbox hunk revise"),
                        requirement_id=req_id,
                        metadata={
                            "review_id": rid,
                            "review_revision": new_revision,
                            "hunk_index": target_index,
                            "base_revision": base_revision,
                        })
                finally:
                    if owned_store is not None:
                        owned_store.close()
            except Exception:
                hunk_record = None
        payload = {
            "ok": True,
            "review_id": rid,
            "session_id": sid,
            "revision": new_revision,
            "previous_revision": old_revision,
            "detail": detail,
            "file": rel,
            "rel": rel,
            "hunk_id": target_hunk_id,
            "hunk_index": target_index,
            "requirement_id": requirement_id or "",
            "hunk_revision": hunk_record,
            "review": {
                "review_id": rid,
                "session_id": sid,
                "revision": new_revision,
                "status": "pending",
                "task": _text(getattr(staged, "task", "") or "", 240),
                "file_count": len(new_diffs),
            },
            "detail_ref": _pointer(
                "approval", _item_id("approval", f"{sid}:{rid}"),
                label=rid, query={"review_id": rid, "session_id": sid}),
            "side_effects": 0,
        }
        # Return a revised-diff summary (compact) without leaking full file.
        try:
            new_fd = next((d for d in staged.diffs if d.rel == rel), None)
            if new_fd is not None:
                new_hunk = (list(getattr(new_fd, "hunks", ()) or [])
                            [target_index] if target_index < len(
                                getattr(new_fd, "hunks", ()) or []) else None)
                if new_hunk is not None:
                    payload["hunk"] = {
                        "hunk_id": target_hunk_id,
                        "index": int(getattr(new_hunk, "index", target_index)),
                        "a_start": int(getattr(new_hunk, "a_start", 0)),
                        "a_count": int(getattr(new_hunk, "a_count", 0)),
                        "b_start": int(getattr(new_hunk, "b_start", 0)),
                        "b_count": int(getattr(new_hunk, "b_count", 0)),
                        "added": int(getattr(new_hunk, "added", 0)),
                        "removed": int(getattr(new_hunk, "removed", 0)),
                    }
        except Exception:
            pass
        return payload
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


revise = revise_hunk


# ---------------------------------------------------------------------------
# resume descriptor (re-arm pointer with no unsafe side effects)
# ---------------------------------------------------------------------------
def resume(
    root: Any = None,
    *,
    session_id: str = "",
    requirement_id: str = "",
    review_id: str = "",
    item_id: str = "",
    queue: Any = None,
    review_queues: Any = None,
    live_sessions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a compact resume descriptor (re-arm/return only).

    Never applies diffs, runs commands, or mutates project files; the caller
    can inspect the descriptor and explicitly continue later.
    """
    rootp = _root_path(root)
    located = locate(
        rootp, requirement_id, session_id=session_id, review_id=review_id,
        item_id=item_id, queue=queue, review_queues=review_queues,
        live_sessions=live_sessions)
    sid = str(session_id or located.get("session_id") or "")
    rid = str(review_id or located.get("review_id") or "")
    req_ids = [_normalize_req_id(requirement_id)] if requirement_id else []
    req_ids = [r for r in req_ids if r]
    snap = snapshot(rootp, review_queues=review_queues, queue=queue,
                    live_sessions=live_sessions)
    pending_reviews = []
    for card in snap.get("approvals") or []:
        if sid and str(card.get("session_id") or "") != sid:
            if not rid or str(card.get("review_id") or "") != rid:
                continue
        if rid and str(card.get("review_id") or "") != rid:
            continue
        if card.get("source") == "root_task":
            continue
        pending_reviews.append({
            "review_id": card.get("review_id"),
            "session_id": card.get("session_id"),
            "revision": card.get("revision", 1),
            "title": card.get("title"),
            "summary": card.get("summary"),
            "detail_ref": card.get("detail_ref"),
        })
    session_row = next(
        (c for c in snap.get("sessions") or []
         if str(c.get("session_id") or "") == sid), None)
    failed_reqs = [r.get("requirement_id") for r in snap.get("requirements") or []
                   if r.get("status") == "failed"]
    if not sid and not rid and not req_ids and not located.get("found"):
        return {"ok": False, "detail": "no resumable session, review or requirement found",
                "resumed": False, "side_effects": 0}
    root_task: dict[str, Any] = {}
    checkpoint_id = ""
    task = str((session_row or {}).get("title") or "")
    if sid:
        try:
            from . import session_store
            with session_store.SessionStore(rootp, read_only=True) as store:
                rec = store.get_session(sid)
                if rec is not None:
                    task = str(rec.title or task)
                rt = store.get_root_task(sid)
                if rt is not None:
                    root_task = redact_payload(rt.to_dict())
        except Exception:
            pass
    try:
        from . import checkpoints as checkpoints_mod
        cps = list(checkpoints_mod.list_checkpoints(rootp))
        if cps:
            head = next((c for c in cps if c.get("head") or c.get("is_head")), cps[-1])
            checkpoint_id = str(head.get("id") or "")
    except Exception:
        pass
    worktree_card = next(
        (w for w in snap.get("worktrees") or []
         if sid and str(w.get("session_id") or "") == sid),
        (session_row or {}).get("worktree_path") and {
            "path": (session_row or {}).get("worktree_path"),
            "name": Path(str((session_row or {}).get("worktree_path"))).name,
        } or None)
    pointer = located.get("detail_ref") or (
        session_row or {}).get("detail_ref") if session_row else located.get("detail_ref")
    descriptor = {
        "session_id": sid,
        "review_id": rid,
        "requirement_ids": req_ids,
        "failed_requirements": failed_reqs,
        "pending_review_ids": [p.get("review_id") for p in pending_reviews
                               if p.get("review_id")],
        "checkpoint_id": checkpoint_id,
        "worktree": worktree_card,
        "task": _text(task, 240),
        "mode": supervision.OBSERVE_MODE,
        "resume_token": hashlib.sha256(
            f"{rootp}:{sid}:{rid}:{','.join(req_ids)}".encode("utf-8")
        ).hexdigest()[:16],
    }
    next_steps = []
    if pending_reviews:
        next_steps.append("review pending staged review(s) via inbox show")
    if req_ids or failed_reqs:
        next_steps.append("inspect failed requirement evidence via inbox show")
    if checkpoint_id:
        next_steps.append(f"resume from checkpoint {checkpoint_id}")
    if not next_steps:
        next_steps.append("continue session from its last checkpoint")
    return {
        "ok": True,
        "action": "resume",
        "resumed": False,
        "rearmed": True,
        "mode": supervision.OBSERVE_MODE,
        "root": str(rootp),
        "session_id": sid,
        "review_id": rid,
        "requirement_id": req_ids[0] if req_ids else "",
        "requirement_ids": req_ids,
        "failed_requirements": failed_reqs,
        "pending_reviews": pending_reviews,
        "pending_review_ids": descriptor["pending_review_ids"],
        "checkpoint_id": checkpoint_id,
        "worktree": worktree_card,
        "task": descriptor["task"],
        "root_task": root_task,
        "resume_descriptor": descriptor,
        "descriptor": descriptor,
        "resume": descriptor,
        "next_steps": next_steps,
        "located": located,
        "detail_ref": pointer,
        "pointers": {"detail": pointer} if pointer else {},
        "side_effects": 0,
    }
