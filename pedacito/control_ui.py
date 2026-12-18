"""Session controls shared by HTTP owners and terminal clients.

The owner admits work once, under the plane's idempotency lock. Clients keep
only the last *observed* snapshot; a conflict never silently rebases a command.
"""

from __future__ import annotations

import copy
import difflib
import json
import re
import time
import uuid
from difflib import SequenceMatcher
from pathlib import Path

from .steering import CONTROL_EXTENDED_KINDS, ControlCommand


# --------------------------------------------------------------------------- #
# WP08: staged review / genuine revision targets
# --------------------------------------------------------------------------- #

def _review_mod():
    from . import review as review_mod
    return review_mod


def _before_text(fd) -> str:
    stored = str(getattr(fd, "before_text", "") or "")
    if stored:
        return stored
    return "\n".join(
        str(getattr(r, "a", "") or "")
        for r in (getattr(fd, "rows", None) or ())
        if getattr(r, "kind", "") not in ("insert", "skip"))


def _hunk_parts(before: str, after: str, index: int) -> dict | None:
    review_mod = _review_mod()
    a = str(before or "").split("\n")
    b = str(after or "").split("\n")
    sm = SequenceMatcher(None, a, b, autojunk=False)
    opcodes = sm.get_opcodes()
    groups = review_mod._hunk_groups(opcodes)
    try:
        idx = int(index)
    except (TypeError, ValueError):
        return None
    if idx < 0 or idx >= len(groups):
        return None
    s, e, a_lo, a_hi, b_lo, b_hi = groups[idx]
    a1, a2 = opcodes[s][1], opcodes[e][2]
    b1, b2 = opcodes[s][3], opcodes[e][4]
    return {
        "index": idx,
        "a_lines": a,
        "b_lines": b,
        "groups": groups,
        "opcodes": opcodes,
        "group": groups[idx],
        "changed_b1": b1,
        "changed_b2": b2,
        "full_before": "\n".join(a[a_lo:a_hi]),
        "full_after": "\n".join(b[b_lo:b_hi]),
        "changed_before": "\n".join(a[a1:a2]),
        "changed_after": "\n".join(b[b1:b2]),
    }


def _replacement_lines(text) -> list[str]:
    raw = str(text if text is not None else "")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    if raw.endswith("\n"):
        raw = raw[:-1]
    if raw == "":
        return []
    return raw.split("\n")


def _replace_hunk_after(before: str, after: str, index: int,
                        revised) -> str | None:
    parts = _hunk_parts(before, after, index)
    if parts is None:
        return None
    b = parts["b_lines"]
    j1 = parts["changed_b1"]
    j2 = parts["changed_b2"]
    new_b = list(b[:j1]) + _replacement_lines(revised) + list(b[j2:])
    return "\n".join(new_b)


def _unified_file_diff(rel: str, before: str, after: str) -> str:
    return "".join(difflib.unified_diff(
        str(before or "").splitlines(keepends=True),
        str(after or "").splitlines(keepends=True),
        fromfile=f"a/{rel}", tofile=f"b/{rel}"))


def _norm_root(value) -> str:
    if value is None or str(value).strip() == "":
        return ""
    try:
        return str(Path(str(value)).expanduser().resolve())
    except (OSError, ValueError, TypeError):
        return str(value)


def _durable_pending_records(review_queue, *, root=None) -> list[dict]:
    """Read-only durable pending staged-review records for this session.

    The review queue owns the live proposal objects; the project's
    SessionStore owns the durable lifecycle.  A pending record that is not in
    memory (for example after a restart or when a host has not re-attached it
    yet) is still actionable pending state and must be derived here.  Opening
    the store read-only means inspecting pending state never creates a DB.
    """
    if review_queue is None:
        return []
    sid = str(getattr(review_queue, "session_id", "") or "")
    if not sid:
        return []
    store = getattr(review_queue, "_store", None)
    rows: list[dict] = []
    if store is not None:
        try:
            rows = list(store.list_staged_reviews(sid, status="pending") or [])
        except Exception:
            rows = []
    else:
        qroot = getattr(review_queue, "root", None) or root
        if qroot is None:
            try:
                qroot = review_queue._durable_root()
            except Exception:
                qroot = None
        if qroot is None:
            return []
        try:
            from . import session_store
            with session_store.SessionStore(qroot, read_only=True) as st:
                rows = list(st.list_staged_reviews(sid, status="pending") or [])
        except Exception:
            rows = []
    root_text = _norm_root(root or getattr(review_queue, "root", None))
    if not root_text:
        qroot = getattr(review_queue, "root", None)
        if qroot is None:
            try:
                qroot = review_queue._durable_root()
            except Exception:
                qroot = None
        root_text = _norm_root(qroot)
    now = time.time()
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rec = row.get("record")
        if not isinstance(rec, dict):
            continue
        if str(row.get("status") or "") not in ("", "pending"):
            continue
        rid = str(row.get("review_id") or rec.get("review_id") or "")
        if not rid or str(rec.get("review_id") or rid) != rid:
            continue
        if str(rec.get("session_id") or sid) != sid:
            continue
        rec_root = _norm_root(rec.get("root"))
        if rec_root and root_text and rec_root != root_text:
            continue
        try:
            exp = float(row.get("expires_at")
                        or rec.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            exp = 0.0
        if exp and now >= exp:
            continue
        out.append(rec)
    return out


def _pending_reviews(review_queue, *, root=None) -> list:
    if review_queue is None:
        return []
    out: list = []
    seen: set[str] = set()
    registry = review_queue
    try:
        read_registry = getattr(review_queue, "control_reviews", None)
        if callable(read_registry):
            registry = read_registry()
            pending = list(registry.values())
        else:
            pending = review_queue.pending_reviews()
        if isinstance(pending, list):
            for item in pending:
                if getattr(item, "outcome", ""):
                    continue
                # ignore expired-but-not-yet-collected proposals
                try:
                    exp = float(getattr(item, "expires_at", 0.0) or 0.0)
                    if exp and time.time() >= exp:
                        continue
                except (TypeError, ValueError):
                    pass
                rid = str(getattr(item, "review_id", "") or "")
                if rid and rid in seen:
                    continue
                if rid:
                    seen.add(rid)
                out.append(item)
    except Exception:
        pending = None
    if not out and pending is None:
        try:
            for item in (review_queue._reviews or {}).values():
                if getattr(item, "outcome", ""):
                    continue
                try:
                    exp = float(getattr(item, "expires_at", 0.0) or 0.0)
                    if exp and time.time() >= exp:
                        continue
                except (TypeError, ValueError):
                    pass
                rid = str(getattr(item, "review_id", "") or "")
                if rid and rid in seen:
                    continue
                if rid:
                    seen.add(rid)
                out.append(item)
        except Exception:
            pass
    # Merge durable staged state without resurrecting a live/decided proposal.
    try:
        review_mod = _review_mod()
        records = _durable_pending_records(review_queue, root=root)
    except Exception:
        records = []
    for rec in records:
        rid = str(rec.get("review_id") or "")
        if not rid or rid in seen:
            continue
        try:
            if registry.get(rid) is not None:
                continue
        except Exception:
            pass
        try:
            item = review_mod.staged_review_from_record(rec)
        except Exception:
            continue
        if getattr(item, "outcome", ""):
            continue
        seen.add(rid)
        out.append(item)
    out.sort(key=lambda r: (
        float(getattr(r, "created_at", 0.0) or 0.0),
        str(getattr(r, "review_id", "") or "")))
    return out


def _stable_target_id(review, fd, hunk, base_id: str,
                      history: dict | None) -> str:
    for hid, rows in (history or {}).items():
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            if (str(row.get("review_id") or "") == str(review.review_id)
                    and str(row.get("file") or "") == str(fd.rel)
                    and _safe_int(row.get("hunk_index"), -1) == int(hunk.index)):
                return str(hid)
    return base_id


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _collect_targets(review_queue, *, history: dict | None = None,
                     root=None
                     ) -> tuple[list[dict], dict[str, dict], list[dict]]:
    review_mod = _review_mod()
    raw_targets: list[dict] = []
    aliases: dict[str, dict] = {}
    reviews: list[dict] = []
    for review in _pending_reviews(review_queue, root=root):
        review_targets: list[dict] = []
        review_files: list[dict] = []
        review_diff_parts: list[str] = []
        for fd in list(getattr(review, "diffs", None) or ()):
            if getattr(fd, "removed_source", False):
                continue
            before = _before_text(fd)
            after = str(getattr(fd, "after_text", "") or "")
            hunks = list(getattr(fd, "hunks", None) or ())
            file_diff = _unified_file_diff(fd.rel, before, after)
            review_diff_parts.append(file_diff)
            file_targets: list[dict] = []
            for hunk in hunks:
                parts = _hunk_parts(before, after, getattr(hunk, "index", 0))
                if parts is None:
                    continue
                base_id = review_mod.hunk_id(fd.rel, hunk, before, after)
                target_id = _stable_target_id(review, fd, hunk, base_id,
                                              history)
                preimage = (parts["full_before"]
                            if parts["full_before"] else parts["changed_before"])
                replacement = parts["changed_after"]
                rows = list((history or {}).get(target_id, ()) or ())
                target = {
                    "_review": review,
                    "_fd": fd,
                    "_hunk": hunk,
                    "_base_id": base_id,
                    "hunk_id": str(target_id),
                    "review_id": str(review.review_id),
                    "session_id": str(review.session_id),
                    "file": str(fd.rel),
                    "rel": str(fd.rel),
                    "index": int(hunk.index),
                    "hunk_index": int(hunk.index),
                    "a_start": int(getattr(hunk, "a_start", 0) or 0),
                    "a_count": int(getattr(hunk, "a_count", 0) or 0),
                    "b_start": int(getattr(hunk, "b_start", 0) or 0),
                    "b_count": int(getattr(hunk, "b_count", 0) or 0),
                    "added": int(getattr(hunk, "added", 0) or 0),
                    "removed": int(getattr(hunk, "removed", 0) or 0),
                    "clauses": list(getattr(hunk, "clauses", ()) or ()),
                    "original": preimage,
                    "before": preimage,
                    "preimage": preimage,
                    "changed_preimage": parts["changed_before"],
                    "revised": replacement,
                    "after": replacement,
                    "replacement": replacement,
                    "full_after": parts["full_after"],
                    "base_sha": str(getattr(fd, "sha", "") or ""),
                    "sha": str(getattr(fd, "sha", "") or ""),
                    "review_revision": _safe_int(
                        getattr(review, "revision", 1), 1),
                    "revision": len(rows),
                    "base_revision": len(rows),
                    "current_revision": len(rows),
                    "status": "pending_review",
                }
                raw_targets.append(target)
                review_targets.append(target)
                file_targets.append(target)
                aliases[str(target_id)] = target
                aliases[str(base_id)] = target
            review_files.append({
                "rel": str(fd.rel),
                "file": str(fd.rel),
                "review_id": str(review.review_id),
                "added": int(getattr(fd, "added", 0) or 0),
                "removed": int(getattr(fd, "removed", 0) or 0),
                "sha": str(getattr(fd, "sha", "") or ""),
                "base_sha": str(getattr(fd, "sha", "") or ""),
                "before_text": before,
                "after_text": after,
                "diff": file_diff,
                "hunks": file_targets,
                "targets": file_targets,
                "hunk_ids": [t["hunk_id"] for t in file_targets],
            })
        reviews.append({
            "id": str(review.review_id),
            "review_id": str(review.review_id),
            "session_id": str(review.session_id),
            "task": str(review.task or ""),
            "revision": _safe_int(getattr(review, "revision", 1), 1),
            "status": "pending",
            "pending": True,
            "partial_ok": bool(getattr(review, "partial_ok", True)),
            "files": review_files,
            "hunks": review_targets,
            "targets": review_targets,
            "diff": "".join(review_diff_parts),
        })
    return raw_targets, aliases, reviews


def _public_target(target: dict) -> dict:
    return {
        key: copy.deepcopy(value)
        for key, value in target.items()
        if not str(key).startswith("_")
    }


def staged_snapshot(review_queue, *, history: dict | None = None,
                    root=None) -> dict:
    """The authoritative staged-review diff and genuine revision targets."""
    raw_targets, _aliases, reviews = _collect_targets(
        review_queue, history=history, root=root)
    public_targets = [_public_target(t) for t in raw_targets]
    # Attach the public target view to each review/file as well.
    by_review: dict[str, list[dict]] = {}
    by_file: dict[tuple[str, str], list[dict]] = {}
    for target in public_targets:
        by_review.setdefault(str(target["review_id"]), []).append(target)
        by_file.setdefault(
            (str(target["review_id"]), str(target["file"])), []).append(target)
    for review in reviews:
        review["hunks"] = list(by_review.get(review["review_id"], []))
        review["targets"] = list(review["hunks"])
        for item in review["files"]:
            file_targets = list(by_file.get(
                (review["review_id"], item["rel"]), []))
            item["hunks"] = file_targets
            item["targets"] = file_targets
            item["hunk_ids"] = [t["hunk_id"] for t in file_targets]
    files = [f for review in reviews for f in review["files"]]
    targets_map = {str(t["hunk_id"]): t for t in public_targets}
    diff_text = "".join(str(r.get("diff") or "") for r in reviews)
    return {
        "reviews": reviews,
        "files": files,
        "hunks": public_targets,
        "targets": targets_map,
        "target_list": public_targets,
        "diff": diff_text,
        "text": diff_text,
        "root": str(root) if root is not None else "",
    }


def _norm_preimage(value) -> str:
    return str(value if value is not None else "").replace(
        "\r\n", "\n").replace("\r", "\n")


def _preimage_matches(provided, candidates) -> bool:
    p = _norm_preimage(provided)
    if not p.strip():
        return False
    for candidate in candidates:
        if candidate is None:
            continue
        c = _norm_preimage(candidate)
        if p == c:
            return True
        if p.rstrip("\n") == c.rstrip("\n"):
            return True
    return False


def _disk_stale_reason(review, fd, root) -> str:
    if root is None:
        return ""
    review_mod = _review_mod()
    root_path = Path(root).expanduser()
    rel = str(getattr(fd, "rel", "") or "")
    if not rel:
        return ""
    try:
        from . import security
        try:
            path = security.resolve_safe_path(root_path, rel)
        except (security.SecurityError, OSError, ValueError):
            p = Path(rel)
            path = p if p.is_absolute() else root_path / rel
    except Exception:
        path = root_path / rel
    before = _before_text(fd)
    base_sha = str(getattr(fd, "sha", "") or "")
    empty_sha = review_mod._sha("")
    try:
        exists = path.exists()
    except OSError:
        return f"{rel} changed on disk (unreadable)"
    if not exists:
        if getattr(fd, "deleted", False):
            return ""
        if base_sha and base_sha != empty_sha:
            return f"{rel} changed on disk (missing preimage)"
        if before and before != "":
            # A non-empty recorded preimage whose file vanished is stale even
            # when the caller did not fill `sha`.
            return f"{rel} changed on disk (missing preimage)"
        return ""
    try:
        digest = review_mod._disk_digest(path)
    except OSError:
        return f"{rel} changed on disk (unreadable)"
    expected = {review_mod._sha(before or "")}
    if base_sha:
        expected.add(base_sha)
    if before == "" and not base_sha:
        expected.add(empty_sha)
    if digest not in expected:
        return (f"{rel} changed on disk; re-run the review before revising "
                "this hunk")
    # The staged review's own durable revalidation is authoritative when the
    # review was staged with an after-image (creation / delete semantics).
    try:
        stale = review_mod.revalidate_staged_review(review, root_path)
    except Exception:
        stale = []
    for reason in stale:
        if str(reason).startswith(rel + " ") or str(reason) == rel:
            return f"{reason}; re-run the review before revising this hunk"
    return ""


def stage_hunk_revision(review_queue, context: dict, *, root=None) -> dict:
    """Validate a control-plane hunk revision against a real staged review.

    Returns ``{"ok": True, ...}`` only after the replacement has actually been
    staged into the pending review (awaiting explicit acceptance).  A
    standalone/legacy control plane with no staged review keeps the historical
    synthetic ``h1``/``h2`` behaviour so existing local controls remain valid.
    """
    payload = dict(context.get("payload") or {})
    hunk_id = str(context.get("hunk_id")
                  or payload.get("hunk_id") or payload.get("id") or "").strip()
    history = context.get("history") or {}
    reviews = _pending_reviews(review_queue, root=root)
    if not reviews:
        # No staged review exists.  Explicit review/preimage fields still
        # cannot conjure a hunk into existence; only the legacy synthetic
        # `hN` control-plane ids remain accepted (R08 compatibility).
        explicit = any(k in payload for k in (
            "review_id", "review", "file", "original", "before"))
        if explicit or not re.fullmatch(r"h\d+", hunk_id or ""):
            return {
                "ok": False,
                "detail": (f"unknown hunk {hunk_id!r}: no staged review hunk "
                           "has that id"),
            }
        return {"ok": True, "legacy": True}

    raw_targets, aliases, _reviews = _collect_targets(
        review_queue, history=history, root=root)
    target = aliases.get(hunk_id)
    if target is None:
        return {
            "ok": False,
            "detail": (f"unknown hunk {hunk_id!r}: no staged review hunk "
                       "has that id"),
        }
    review = target["_review"]
    fd = target["_fd"]
    hunk = target["_hunk"]

    payload_review_id = str(
        payload.get("review_id") or payload.get("review") or "").strip()
    if payload_review_id and payload_review_id != str(review.review_id):
        return {
            "ok": False,
            "detail": (f"unknown review {payload_review_id!r}: hunk "
                       f"{hunk_id!r} belongs to {review.review_id!r}"),
        }

    raw_base = context.get("base_revision")
    if raw_base is None:
        raw_base = payload.get("base_revision",
                               payload.get("revision",
                                           payload.get("expected_revision")))
    if raw_base is None:
        return {
            "ok": False,
            "detail": "Provide the hunk's base revision before revising it",
        }

    file_name = str(payload.get("file") or payload.get("rel") or "").strip()
    if not file_name:
        return {
            "ok": False,
            "detail": "Provide the existing hunk file path (empty file is "
                      "not a revision target)",
        }
    if file_name != str(fd.rel):
        return {
            "ok": False,
            "detail": (f"hunk file mismatch: hunk {hunk_id!r} belongs to "
                       f"{fd.rel!r}, not {file_name!r}"),
        }

    has_original = ("original" in payload or "before" in payload)
    original = (payload.get("original")
                if "original" in payload else payload.get("before"))
    if not has_original or original is None or not str(original).strip():
        return {
            "ok": False,
            "detail": "Provide the hunk's original preimage (empty original "
                      "is not a valid preimage)",
        }
    preimage_candidates = [
        target.get("original"), target.get("preimage"),
        target.get("changed_preimage"), target.get("revised"),
        target.get("replacement"),
    ]
    for row in (context.get("revisions") or ()):
        if isinstance(row, dict):
            preimage_candidates.extend([row.get("revised"),
                                        row.get("original")])
    if not _preimage_matches(original, preimage_candidates):
        return {
            "ok": False,
            "detail": (f"hunk preimage mismatch for {hunk_id!r}: the supplied "
                       "original does not match the staged hunk"),
        }

    if "revised" not in payload and "after" not in payload:
        return {
            "ok": False,
            "detail": "Provide the replacement text for the hunk",
        }
    revised = (payload.get("revised")
               if "revised" in payload else payload.get("after"))
    if revised is None:
        revised = ""

    stale = _disk_stale_reason(review, fd, root)
    if stale:
        return {"ok": False, "detail": stale}

    before = _before_text(fd)
    new_after = _replace_hunk_after(before, fd.after_text,
                                    int(hunk.index), revised)
    if new_after is None:
        return {
            "ok": False,
            "detail": (f"unknown hunk index {int(hunk.index)} for "
                       f"{fd.rel!r}"),
        }
    review_mod = _review_mod()
    rows, added, removed, hunks = review_mod.build_diff(before, new_after)
    new_diffs = []
    replaced = False
    for existing in list(getattr(review, "diffs", None) or ()):
        if not replaced and existing is fd:
            replacement = copy.copy(existing)
            replacement.rows = rows
            replacement.added = added
            replacement.removed = removed
            replacement.after_text = new_after
            replacement.hunks = hunks
            replacement.hunk_selection = None
            new_diffs.append(replacement)
            replaced = True
        else:
            new_diffs.append(copy.copy(existing))
    if not replaced:
        return {
            "ok": False,
            "detail": f"staged file {fd.rel!r} disappeared before revision",
        }
    revise = getattr(review_queue, "revise", None)
    if callable(revise):
        try:
            ok, detail = revise(review.review_id, diffs=new_diffs)
        except Exception as exc:  # noqa: BLE001 - fail closed
            return {
                "ok": False,
                "detail": f"could not stage hunk revision: {exc}",
            }
        if not ok:
            return {
                "ok": False,
                "detail": str(detail or "could not stage hunk revision"),
            }
    else:
        review.diffs[:] = new_diffs
        review.revision = int(getattr(review, "revision", 1) or 1) + 1
    read_registry = getattr(review_queue, "control_reviews", None)
    registry = read_registry() if callable(read_registry) else review_queue
    staged = getattr(registry, "get", lambda _rid: None)(review.review_id)
    return {
        "ok": True,
        "file": str(fd.rel),
        "original": str(original),
        "revised": str(revised),
        "review_id": str(review.review_id),
        "hunk_index": int(hunk.index),
        "staged_revision": _safe_int(
            getattr(staged or review, "revision", 1), 1),
        "preimage": preimage_candidates[0],
    }


def _find_target(state: dict, hunk_id: str) -> dict | None:
    hid = str(hunk_id or "")
    for key in ("revision_targets", "revision_target_map", "targets"):
        raw = state.get(key)
        if isinstance(raw, dict):
            target = raw.get(hid)
            if isinstance(target, dict):
                return target
        elif isinstance(raw, list):
            for target in raw:
                if isinstance(target, dict) and str(
                        target.get("hunk_id") or "") == hid:
                    return target
    staged = state.get("staged_diff")
    if isinstance(staged, dict):
        for key in ("hunks", "target_list"):
            for target in staged.get(key) or ():
                if isinstance(target, dict) and str(
                        target.get("hunk_id") or "") == hid:
                    return target
        targets = staged.get("targets")
        if isinstance(targets, dict) and isinstance(targets.get(hid), dict):
            return targets[hid]
    return None


def _permission_entry(item) -> dict | None:
    if item is None:
        return None
    if isinstance(item, dict):
        entry = copy.deepcopy(item)
        ident = str(entry.get("request_id") or entry.get("id")
                    or entry.get("approval_id") or "")
        if not ident:
            ident = str(entry.get("action") or entry.get("action_summary")
                        or "").strip()
        entry.setdefault("kind", "permission")
        if ident:
            entry.setdefault("id", ident)
            if not entry.get("request_id"):
                entry["request_id"] = ident
        entry.setdefault("status", "pending")
        entry.setdefault("action_summary",
                         str(entry.get("action") or ident or "permission"))
        return entry
    text = str(item or "").strip()
    if not text:
        return None
    return {
        "kind": "permission",
        "id": text,
        "request_id": text,
        "status": "pending",
        "action": text,
        "action_summary": text,
    }


def _review_entry(review) -> dict | None:
    if isinstance(review, dict):
        rid = str(review.get("review_id") or review.get("id") or "")
        if not rid:
            return None
        files = []
        for item in review.get("files") or ():
            if isinstance(item, dict):
                rel = str(item.get("rel") or item.get("file") or "")
            else:
                rel = str(item or "")
            if rel:
                files.append(rel)
        return {
            "kind": "review",
            "id": rid,
            "review_id": rid,
            "session_id": str(review.get("session_id") or ""),
            "task": str(review.get("task") or ""),
            "revision": _safe_int(review.get("revision", 1), 1),
            "status": "pending",
            "pending": True,
            "files": files,
            "action": "review",
            "action_summary": str(review.get("action_summary")
                                  or f"Review {rid}"),
        }
    rid = str(getattr(review, "review_id", "") or "")
    if not rid:
        return None
    files = [str(getattr(d, "rel", "") or "")
             for d in (getattr(review, "diffs", None) or ())
             if not getattr(d, "removed_source", False)
             and str(getattr(d, "rel", "") or "")]
    return {
        "kind": "review",
        "id": rid,
        "review_id": rid,
        "session_id": str(getattr(review, "session_id", "") or ""),
        "task": str(getattr(review, "task", "") or ""),
        "revision": _safe_int(getattr(review, "revision", 1), 1),
        "status": "pending",
        "pending": True,
        "files": files,
        "action": "review",
        "action_summary": f"Review {rid}",
    }


def pending_state(*, approvals=(), permission_broker=None, permissions=None,
                  review_queue=None, root=None, staged=None) -> dict:
    """Canonical separate permission and review pending state for clients.

    Permissions come from the session's permission broker (and any explicit
    approval gates); reviews come from the live review queue plus durable
    pending staged records.  Counts always mirror the identity lists, and the
    lists are ordered oldest-first by their authoritative source.
    """
    raw_permissions: list = []
    if permission_broker is not None:
        pending_fn = getattr(permission_broker, "pending", None)
        if callable(pending_fn):
            try:
                raw_permissions.extend(list(pending_fn() or []))
            except Exception:
                pass
    if permissions is not None:
        if isinstance(permissions, dict):
            raw_permissions.extend(
                v for v in permissions.values() if v is not None)
        elif isinstance(permissions, (list, tuple, set)):
            raw_permissions.extend(permissions)
        else:
            raw_permissions.append(permissions)
    legacy_reviews: list = []
    for item in approvals or ():
        if not item:
            continue
        if isinstance(item, str) and item.strip().lower().startswith("review"):
            legacy_reviews.append(item)
            continue
        if isinstance(item, dict):
            kind = str(item.get("kind") or "").strip().lower()
            if kind == "review" or (
                    item.get("review_id")
                    and not item.get("request_id")
                    and not item.get("approval_id")
                    and not item.get("category")):
                legacy_reviews.append(item)
                continue
        raw_permissions.append(item)
    perm_entries: list[dict] = []
    seen_perm: set[str] = set()
    for raw in raw_permissions:
        entry = _permission_entry(raw)
        if entry is None:
            continue
        ident = str(entry.get("request_id") or entry.get("id")
                    or entry.get("action_summary") or "")
        key = ident or json.dumps(entry, sort_keys=True, default=str)
        if key in seen_perm:
            continue
        seen_perm.add(key)
        perm_entries.append(entry)
    if isinstance(staged, dict):
        review_source = list(staged.get("reviews") or [])
    elif review_queue is not None:
        review_source = _pending_reviews(review_queue, root=root)
    else:
        review_source = []
    review_entries: list[dict] = []
    seen_review: set[str] = set()
    for raw in review_source:
        entry = _review_entry(raw)
        if entry is None:
            continue
        rid = entry["review_id"]
        if rid in seen_review:
            continue
        seen_review.add(rid)
        review_entries.append(entry)
    legacy_entries = []
    for raw in legacy_reviews:
        entry = _review_entry(raw)
        if entry is not None and entry["review_id"] not in seen_review:
            legacy_entries.append(entry)
        elif not isinstance(raw, dict):
            legacy_entries.append(raw)
    perm_ids = [str(e.get("request_id") or e.get("id") or "")
                for e in perm_entries]
    rev_ids = [e["review_id"] for e in review_entries]
    combined_approvals = ([copy.deepcopy(e) for e in perm_entries]
                          + [copy.deepcopy(e) for e in review_entries]
                          + list(legacy_entries))
    return {
        "pending_approvals": combined_approvals,
        "pending_permissions": perm_entries,
        "pending_permission_ids": perm_ids,
        "pending_permission_count": len(perm_entries),
        "permission_ids": list(perm_ids),
        "permission_count": len(perm_entries),
        "pending_reviews": review_entries,
        "pending_review_ids": rev_ids,
        "pending_review_count": len(review_entries),
        "review_ids": list(rev_ids),
        "review_count": len(review_entries),
    }


def snapshot(plane, *, cfg=None, progress=None, tokens=None, queued=0,
             branch="", checkpoint="", blockers=(), approvals=(),
             review_queue=None, root=None, staged=None,
             permission_broker=None, permissions=None):
    state = plane.snapshot()
    if staged is None:
        staged = staged_snapshot(review_queue, history=state.get("hunks") or {},
                                 root=root)
    elif not isinstance(staged, dict):
        staged = {"reviews": [], "files": [], "hunks": [], "targets": {},
                  "target_list": [], "diff": ""}
    plane_pending = [a for a in state["approvals"]
                     if isinstance(a, dict) and a.get("status") == "pending"]
    pending = pending_state(
        approvals=list(plane_pending) + list(approvals),
        permission_broker=permission_broker,
        permissions=permissions,
        review_queue=review_queue,
        root=root,
        staged=staged,
    )
    state.update(
        boundary="atomic operation" if state["in_flight"] else "safe step",
        progress=progress or {},
        context={"model": str(getattr(cfg, "model", "") or ""),
                 "profile": str(getattr(cfg, "active_profile", "") or ""),
                 "tokens": tokens or {}},
        queued=queued,
        blockers=[str(b) for b in blockers if b],
        active_branch=state["active_branch"] or branch or "main",
        checkpoint_id=state["checkpoint_id"] or checkpoint,
    )
    state.update(pending)
    state["pending_approval_count"] = len(pending["pending_approvals"])
    state["staged_diff"] = staged
    state["staged"] = staged
    state["staged_reviews"] = list(staged.get("reviews") or [])
    state["revision_targets"] = list(staged.get("target_list")
                                     or staged.get("hunks") or [])
    state["revision_target_map"] = dict(staged.get("targets") or {})
    state["targets"] = dict(staged.get("targets") or {})
    state["staged_diff_text"] = str(staged.get("diff") or "")
    hunks = dict(state.get("hunks") or {})
    for target in state["revision_targets"]:
        if isinstance(target, dict) and target.get("hunk_id"):
            hunks.setdefault(str(target["hunk_id"]), [])
    state["hunks"] = hunks
    return state


def submit(plane, sid, body, *, cfg, enqueue, cancel, retry, branch=None,
           review_queue=None, root=None):
    """Called with the session slot locked. Queue admission can fail, in
    which case we must store a rejection, not a successful phantom enqueue."""
    if body == {"query": "command_context"}:
        # Observe the same fences as a full snapshot without rendering staged
        # diffs. The subsequent command still has to pass plane.submit().
        state = plane.snapshot()
        return 200, {"ok": True, "session_id": sid, "control": {
            key: state[key] for key in (
                "version", "attempt_id", "root_task_id", "revision")}}

    cmd = ControlCommand.from_dict(body)
    if cmd.kind not in CONTROL_EXTENDED_KINDS:
        return 400, {"ok": False, "detail": "Unknown control command",
                     "allowed": list(CONTROL_EXTENDED_KINDS)}
    cmd.root_task_id = cmd.root_task_id or plane.root_task_id
    if (review_queue is not None
            and getattr(plane, "_stage_hunk", None) is None):
        plane.set_hunk_stager(
            lambda context: stage_hunk_revision(
                review_queue, context, root=root))
    extra = {}
    fresh = False

    def admit(command):
        nonlocal fresh
        fresh = True
        data = command.payload
        if command.kind == "steer":
            if not getattr(cfg, "allow_steering", True):
                return "Steering is disabled"
            if not str(data.get("text") or data.get("note") or "").strip():
                return "A steering note is required"
        if command.kind == "queue_next":
            text = str(data.get("text") or data.get("prompt") or "").strip()
            if not text and not data.get("attachments"):
                return "A prompt is required"
            try:
                extra["item"] = enqueue({**data, "text": text})
            except ValueError as exc:
                return str(exc)
        if command.kind == "revise_hunk" and not (
                data.get("hunk_id") and "revised" in data and "base_revision" in data):
            return "Provide a hunk id, base revision and replacement"
        if command.kind == "branch":
            if not data.get("branch"):
                return "Provide a branch name"
            if branch:
                return branch(data)
        if command.kind == "retry":
            if plane.in_flight or plane.paused:
                return "Finish the current attempt before retrying"
            if data.get("route") or data.get("model") not in (
                    None, "", getattr(cfg, "model", "")):
                return "Select an available profile before retrying on that model"
            return retry(str(data.get("strategy") or "").strip())
        return ""

    result = plane.submit(cmd, expected_version=body.get("expected_version"), admit=admit)
    if fresh and result.ok and cmd.kind == "cancel":
        cancel()
    if fresh and result.ok and cmd.kind == "retry":
        plane.take_retries()
    return (200 if result.ok else 409), {
        "ok": result.ok, "session_id": sid, "status": result.status,
        "command_id": result.command_id, "detail": result.detail,
        "result": result.to_dict(), **extra}


def command(state, action, text="", *, command_id=""):
    """Construct a version-bound command from the CLI/TUI action syntax."""
    kind = action.replace("-", "_")
    text = text.strip()
    payload = {}
    if kind in ("steer", "queue_next"):
        if not text:
            raise ValueError(f"{action} requires a message")
        payload = {"text": text}
    elif kind == "retry":
        if not text:
            raise ValueError("retry requires an explicit strategy")
        payload = {"strategy": text, "model": state["context"]["model"],
                   "from_checkpoint": state["checkpoint_id"]}
    elif kind == "revise_hunk":
        parts = text.split(maxsplit=2)
        if len(parts) != 3:
            raise ValueError("revise-hunk HUNK_ID BASE_REVISION REPLACEMENT")
        try:
            base_revision = int(parts[1])
        except ValueError:
            raise ValueError("revise-hunk BASE_REVISION must be an integer")
        payload = {"hunk_id": parts[0], "base_revision": base_revision,
                   "revised": parts[2]}
        target = _find_target(state, parts[0])
        previous = state["hunks"].get(parts[0])
        if isinstance(target, dict):
            if target.get("review_id"):
                payload["review_id"] = target["review_id"]
            file_name = target.get("file") or target.get("rel") or ""
            if file_name:
                payload["file"] = file_name
            original = target.get("original",
                                  target.get("preimage", ""))
            if original:
                payload["original"] = original
            if target.get("hunk_index") is not None:
                payload["hunk_index"] = target["hunk_index"]
        elif previous:
            payload.update(original=previous[-1]["revised"],
                           file=previous[-1]["file"])
            if previous[-1].get("review_id"):
                payload["review_id"] = previous[-1]["review_id"]
    elif kind == "branch":
        name, _, checkpoint = text.partition(" ")
        payload = {"branch": name, "checkpoint_id": checkpoint}
    elif kind == "compare":
        payload = {"attempts": [int(n) for n in text.split()]}
    elif kind == "update_criteria":
        payload = {"criteria": text.splitlines()}
    elif kind not in ("pause", "resume", "cancel"):
        raise ValueError(f"Unknown control action: {action}")
    return {"kind": kind, "command_id": command_id or uuid.uuid4().hex,
            "expected_version": state["version"], "attempt_id": state["attempt_id"],
            "root_task_id": state["root_task_id"], "revision": state["revision"],
            "payload": payload}


def remote(sid, body=None, *, state_dir=None):
    from .daemon import daemon_request
    if not re.fullmatch(r"[\w.-]{1,96}", sid, re.ASCII) or ".." in sid:
        raise ValueError("Invalid session id")
    return daemon_request("GET" if body is None else "POST",
                          f"/v1/sessions/{sid}/control", body,
                          state_dir=state_dir, timeout=3.0)


def command_context(sid, action, *, state_dir=None):
    """Fetch only the state needed to compose a version-bound CLI command."""
    if action not in ("status", "revise-hunk", "retry"):
        code, body = remote(sid, {"query": "command_context"}, state_dir=state_dir)
        # Older owners only understand the full snapshot.
        if code != 400 or body.get("detail") != "Unknown control command":
            return code, body
    return remote(sid, state_dir=state_dir)


def resolve_session(session_id="", root=None, *, state_dir=None,
                    client_id="", timeout=3.0):
    """Resolve an authenticated daemon session by id or workspace match."""
    from .daemon import daemon_request
    body: dict = {}
    if session_id:
        body["session_id"] = str(session_id)
    if root is not None:
        body["root"] = str(root)
    if client_id:
        body["client_id"] = str(client_id)
    if not body.get("session_id") and "root" not in body:
        body["root"] = str(Path.cwd())
    return daemon_request("POST", "/v1/sessions/resolve", body,
                          state_dir=state_dir, timeout=timeout)


attach_session = resolve_session
resolve = resolve_session


def resolve_attachment(session_id="", root=None, *, state_dir=None,
                       client_id="", local=False, timeout=3.0):
    """Resolve a deliberate daemon or local attachment target.

    ``local=True`` (or ``session_id='local'``) explicitly selects the
    local-session path; a daemon attach never silently falls back to local.
    """
    if local or str(session_id or "").strip().lower() == "local":
        return 200, {"ok": True, "mode": "local", "local": True,
                     "attached": False, "session_id": ""}
    code, body = resolve_session(session_id, root=root, state_dir=state_dir,
                                 client_id=client_id, timeout=timeout)
    if code == 200 and isinstance(body, dict):
        body = dict(body)
        body["mode"] = "daemon"
        body["local"] = False
    return code, body


attachment = resolve_attachment
resolve_target = resolve_attachment


def describe(state):
    phase = "cancelled" if state["fenced"] else "paused" if state["paused"] else "ready"
    if phase == "ready" and state["in_flight"]:
        phase = "running"
    lines = [
        f"{phase} · {state['boundary']} · pending {len(state['pending'])} · "
        f"queued {state['queued']} · version {state['version']}",
        f"Branch {state['active_branch']} · checkpoint {state['checkpoint_id'] or '—'}"
        f" · attempt {state['attempt_id']} · criteria v{state['criteria_version']}",
    ]
    for key in ("progress", "context", "pending_approvals", "blockers",
                "criteria_diff", "attempts", "comparison", "hunks",
                "staged_diff", "revision_targets"):
        if state.get(key):
            lines.append(f"{key.replace('_', ' ').capitalize()}: "
                         + json.dumps(state[key], ensure_ascii=False, default=str))
    for row in sorted(state["commands"], key=lambda r: r["seq"])[-5:]:
        lines.append(f"{row['kind']} · {row['status']} · {row['detail']}")
    return "\n".join(lines)
