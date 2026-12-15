"""Checkpoint garbage collection under a project quota (§3.7 / WP-4105F).

`Config.checkpoint_quota_mb` caps the bytes held by the checkpoint stores:
the tree snapshots under ``.pedacito/checkpoints/snapshots/``, their integrity
manifests (``.pedacito/checkpoints/manifests/``), the conversation-checkpoint
JSONs (``.pedacito/checkpoints/*.json``), the green-ratchet step snapshots
(``.pedacito/checkpoints/step_<k>/``) and the pre-edit backups
(``.pedacito/backups/``).

`plan_checkpoint_gc` measures those bytes WITHOUT following links, marks every
protected item (the active head and its ancestors, an in-flight WAL/recovery
checkpoint, the green frontier, safety snapshots and authored files), and
proposes deletions oldest-first. When the quota cannot be met without deleting
protected history it says so instead of doing it. `apply_checkpoint_gc` then
performs the proposed deletions under a cross-process project lock, re-validates
every target against the plan before touching it, and journals the result so a
re-run is idempotent. Nothing is force-deleted: a target that cannot be removed
cleanly is skipped and reported.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from . import checkpoints, fileio, ratchet, security
from .index import BACKUP_DIR, state_dir

# Where the last applied GC plan/result is journaled (observability and
# idempotent re-run). Best effort.
GC_JOURNAL = "gc_journal.json"

KIND_SNAPSHOT = "snapshot"
KIND_RATCHET = "ratchet"
KIND_BACKUP = "backup"
# WP-8106: the quota also accounts for the integrity manifests beside the
# snapshots and the conversation-checkpoint JSONs (ask/chat resume records).
KIND_MANIFEST = "manifest"
KIND_CONVERSATION = "conversation"


def quota_bytes_from_cfg(cfg) -> int:
    """``checkpoint_quota_mb`` in bytes (0 = unlimited, legacy)."""
    try:
        mb = int(getattr(cfg, "checkpoint_quota_mb", 0) or 0)
    except (TypeError, ValueError):
        mb = 0
    return max(0, mb) * 1024 * 1024


# ``checkpoints.count_regular_bytes`` sums a store's bytes without following
# symlinks/junctions/reparse points; aliased here for readability.
_count_regular_bytes = checkpoints.count_regular_bytes


def external_store_bytes(root: Path) -> int:
    """The bytes held by the project's external-file preimage store.

    The external backup store lives under ``USER_STATE_DIR`` (outside the
    project), so it is invisible to the in-project ``plan_checkpoint_gc`` walk.
    This helper lets a caller account for it cleanly (WP-9003).
    """
    from . import external_backups
    try:
        return external_backups.count_backup_bytes(root)
    except Exception:
        return 0


def atomic_store_bytes(root: Path) -> int:
    """The bytes held by the project's atomic-edit preimage WAL
    (``.pedacito/atomic/``), which ``plan_checkpoint_gc`` does not walk."""
    base = Path(root) / ".pedacito" / "atomic"
    try:
        return _count_regular_bytes(base) if base.is_dir() else 0
    except OSError:
        return 0


def recovery_store_bytes(root: Path) -> int:
    """The bytes held by the content-addressed recovery blob store
    (``.pedacito/recovery/objects/``), which ``plan_checkpoint_gc`` does not
    walk."""
    try:
        return checkpoints._recovery_store(root).total_bytes()
    except Exception:
        return 0


def _protected_snapshot_ids(root: Path) -> dict[str, str]:
    """checkpoint id -> reason, for every tree snapshot that must never go."""
    protected: dict[str, str] = {}
    data = checkpoints._load_index(root)
    entries = {str(c.get("id") or ""): c for c in data.get("checkpoints") or []}
    # The active head and its whole ancestor chain are needed for restore.
    cur = str(data.get("head_id") or "")
    seen: set[str] = set()
    while cur and cur in entries and cur not in seen:
        protected[cur] = "head-or-ancestor"
        seen.add(cur)
        cur = str(entries[cur].get("parent_id") or "")
    # Safety snapshots (a restore-mode checkpoint) are never GC'd.
    for cid, c in entries.items():
        if str(c.get("mode") or "") == "restore":
            protected.setdefault(cid, "safety-snapshot")
    # R6-NEW-02: protect branch checkpoints -- non-head history that diverged
    # from an ancestor of the active head (e.g. cp3 created after restoring an
    # older cp1, then switching the head back to cp2; cp3 shares parent cp1
    # with the head chain but is NOT a descendant of cp2). An undone future
    # checkpoint that is a direct descendant of the current head remains
    # ordinary orphan history eligible for GC.
    head = str(data.get("head_id") or "")
    if head:
        def _descends_from_head(cid: str) -> bool:
            seen_c: set[str] = set()
            cur = str(entries.get(cid, {}).get("parent_id") or "")
            while cur and cur in entries and cur not in seen_c:
                if cur == head:
                    return True
                seen_c.add(cur)
                cur = str(entries[cur].get("parent_id") or "")
            return False
        for cid, c in entries.items():
            if cid in protected:
                continue
            if bool(c.get("branch")) or not _descends_from_head(cid):
                protected.setdefault(cid, "branch-checkpoint")
    # An in-flight WAL / recovery owns its bound checkpoint and its pre-run
    # checkpoint; deleting either would break rollback of an interrupted task.
    try:
        from . import journal
        inflight = journal.find_incomplete_tasks(root)
    except Exception:
        inflight = []
    inflight_wals = {str(t.get("wal_id") or "") for t in inflight
                     if t.get("wal_id")}
    inflight_cps = {str(t.get("checkpoint_id") or "") for t in inflight
                    if t.get("checkpoint_id")}
    for cid, c in entries.items():
        if cid in inflight_cps:
            protected.setdefault(cid, "in-flight-wal")
        elif str(c.get("wal_id") or "") and str(c.get("wal_id")) in inflight_wals:
            protected.setdefault(cid, "in-flight-wal")
    return protected


def _manifest_storage(path: Path) -> str | None:
    """A manifest file's ``storage`` field, or None when unreadable/invalid."""
    import json
    try:
        if not path.is_file() or path.is_symlink() \
                or security.is_junction_or_reparse(path):
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    storage = data.get("storage")
    return str(storage) if isinstance(storage, str) else None


def _content_addressed_snapshot_ids(root: Path) -> set[str]:
    """Checkpoint ids whose snapshot is content-addressed (no directory tree).

    A content-addressed snapshot's on-disk record is its manifest (the bytes
    live in the shared recovery store, keyed by SHA-256). GC treats the
    manifest as the deletable snapshot record, so the id is excluded from the
    ordinary manifest quota accounting to avoid double counting.
    """
    base = checkpoints.checkpoint_root(root) / checkpoints.MANIFEST_DIR
    out: set[str] = set()
    try:
        entries = sorted(base.glob("*.json")) if base.is_dir() else []
    except OSError:
        return out
    for p in entries:
        if _manifest_storage(p) == "content_addressed":
            out.add(p.stem)
    return out


def _snapshot_targets(root: Path, protected: dict[str, str],
                      ca_ids: set[str] | None = None
                      ) -> tuple[list[dict], list[dict]]:
    """(eligible, protected) snapshot targets, oldest (index) first.

    A legacy directory snapshot targets its ``snapshots/<cid>/`` tree; a
    content-addressed snapshot targets its ``manifests/<cid>.json`` record
    (the shared blobs are accounted separately via ``recovery_store_bytes``).
    """
    ca_ids = ca_ids if ca_ids is not None else _content_addressed_snapshot_ids(root)
    data = checkpoints._load_index(root)
    eligible: list[dict] = []
    kept: list[dict] = []
    for c in data.get("checkpoints") or []:
        cid = str(c.get("id") or "")
        if not cid:
            continue
        sdir = checkpoints.snapshot_dir(root, cid)
        is_dir = False
        try:
            is_dir = sdir.is_dir() and not sdir.is_symlink() \
                and not security.is_junction_or_reparse(sdir)
        except OSError:
            is_dir = False
        if is_dir:
            rec = {"kind": KIND_SNAPSHOT, "id": cid,
                   "rel": sdir.relative_to(root).as_posix(),
                   "bytes": _count_regular_bytes(sdir)}
        elif cid in ca_ids:
            mpath = checkpoints.snapshot_manifest_path(root, cid)
            rec = {"kind": KIND_SNAPSHOT, "id": cid,
                   "rel": mpath.relative_to(root).as_posix(),
                   "bytes": _count_regular_bytes(mpath),
                   "content_addressed": True}
        else:
            # Neither a directory tree nor a content-addressed manifest: a
            # broken/dangling checkpoint. Leave it out of the quota walk.
            continue
        if cid in protected:
            rec["reason"] = protected[cid]
            kept.append(rec)
        else:
            eligible.append(rec)
    return eligible, kept


def _ratchet_targets(root: Path) -> tuple[list[dict], list[dict]]:
    """(eligible, protected) green-ratchet step snapshots, oldest step first."""
    base = ratchet.checkpoint_root(root)
    frontier = ratchet.frontier(root)
    eligible: list[dict] = []
    kept: list[dict] = []
    try:
        entries = sorted(base.iterdir()) if base.is_dir() else []
    except OSError:
        return eligible, kept
    for p in entries:
        if not p.name.startswith(ratchet._STEP_PREFIX):
            continue
        try:
            step = int(p.name[len(ratchet._STEP_PREFIX):])
        except ValueError:
            continue
        try:
            if not p.is_dir() or p.is_symlink() \
                    or security.is_junction_or_reparse(p):
                continue
        except OSError:
            continue
        rec = {"kind": KIND_RATCHET, "step": step,
               "rel": p.relative_to(root).as_posix(),
               "bytes": _count_regular_bytes(p)}
        # The frontier and anything not yet verified-green are in use.
        if frontier and step >= frontier:
            rec["reason"] = "green-frontier-or-later"
            kept.append(rec)
        else:
            eligible.append(rec)
    return eligible, kept


def _backup_targets(root: Path) -> tuple[list[dict], list[dict]]:
    """(eligible, protected) pre-edit backup directories, oldest first."""
    base = state_dir(root, BACKUP_DIR)
    eligible: list[dict] = []
    try:
        entries = sorted(base.iterdir()) if base.is_dir() else []
    except OSError:
        return eligible, []
    for p in entries:
        try:
            if not p.is_dir() or p.is_symlink() \
                    or security.is_junction_or_reparse(p):
                continue
        except OSError:
            continue
        eligible.append({"kind": KIND_BACKUP,
                         "rel": p.relative_to(root).as_posix(),
                         "bytes": _count_regular_bytes(p)})
    return eligible, []


def _manifest_targets(root: Path, protected: dict[str, str],
                      ca_ids: set[str] | None = None
                      ) -> tuple[list[dict], list[dict]]:
    """(eligible, protected) snapshot integrity manifests, oldest id first.

    A manifest lives beside (not inside) its snapshot tree, so it was invisible
    to the quota before WP-8106. It mirrors its checkpoint's protection: a
    protected head/ancestor/in-flight/safety snapshot keeps its manifest too.
    An orphan manifest (its snapshot already gone) is eligible.

    A content-addressed snapshot's manifest is the snapshot record itself and
    is accounted (and deleted) as a ``snapshot`` target, so it is excluded here
    to avoid double counting.
    """
    ca_ids = ca_ids if ca_ids is not None else _content_addressed_snapshot_ids(root)
    base = checkpoints.checkpoint_root(root) / checkpoints.MANIFEST_DIR
    eligible: list[dict] = []
    kept: list[dict] = []
    try:
        entries = sorted(base.glob("*.json")) if base.is_dir() else []
    except OSError:
        return eligible, kept
    for p in entries:
        try:
            if not p.is_file() or p.is_symlink() \
                    or security.is_junction_or_reparse(p):
                continue
        except OSError:
            continue
        cid = p.stem
        if cid in ca_ids:
            continue
        rec = {"kind": KIND_MANIFEST, "id": cid,
               "rel": p.relative_to(root).as_posix(),
               "bytes": _count_regular_bytes(p)}
        if cid in protected:
            rec["reason"] = protected[cid]
            kept.append(rec)
        else:
            eligible.append(rec)
    return eligible, kept


def _conversation_targets(root: Path) -> tuple[list[dict], list[dict]]:
    """(eligible, protected) conversation-checkpoint JSONs, oldest first.

    These are the small ``ask``/``chat`` resume records written directly under
    ``.pedacito/checkpoints/`` (``index.json`` belongs to the time-travel tree
    and is never a conversation checkpoint). They are independent conveniences,
    not protected history, so they are eligible oldest-first like backups.
    """
    base = checkpoints.checkpoint_root(root)
    eligible: list[dict] = []
    try:
        entries = sorted(base.glob("*.json")) if base.is_dir() else []
    except OSError:
        return eligible, []
    for p in entries:
        if p.name == checkpoints.INDEX_FILE:
            continue
        try:
            if not p.is_file() or p.is_symlink() \
                    or security.is_junction_or_reparse(p):
                continue
        except OSError:
            continue
        eligible.append({"kind": KIND_CONVERSATION,
                         "rel": p.relative_to(root).as_posix(),
                         "bytes": _count_regular_bytes(p)})
    return eligible, []


def plan_checkpoint_gc(root: Path, quota_bytes: int) -> dict[str, Any]:
    """Measure every snapshot/ratchet/backup byte and propose deletions.

    Returns a dict with ``quota_bytes``, ``total_bytes``, ``protected``,
    ``eligible`` (oldest first), ``to_delete`` (the oldest-first prefix that
    would bring the store under quota, or every eligible item when the quota
    cannot be met), ``satisfiable`` and a human ``reason``. The plan is a pure
    preview: nothing is deleted.
    """
    root = Path(root).resolve()
    quota = max(0, int(quota_bytes))
    protected_ids = _protected_snapshot_ids(root)
    ca_ids = _content_addressed_snapshot_ids(root)
    snap_eligible, snap_kept = _snapshot_targets(root, protected_ids, ca_ids)
    rat_eligible, rat_kept = _ratchet_targets(root)
    bak_eligible, _ = _backup_targets(root)
    man_eligible, man_kept = _manifest_targets(root, protected_ids, ca_ids)
    conv_eligible, _ = _conversation_targets(root)
    eligible = (snap_eligible + rat_eligible + bak_eligible
                + man_eligible + conv_eligible)
    kept = snap_kept + rat_kept + man_kept
    total = sum(int(t["bytes"]) for t in eligible) + \
        sum(int(k["bytes"]) for k in kept)

    plan: dict[str, Any] = {
        "quota_bytes": quota,
        "total_bytes": total,
        "protected": kept,
        "eligible": eligible,
        "to_delete": [],
        "satisfiable": True,
        "reason": "",
        # WP-9003: the external-file preimage store (under USER_STATE_DIR), the
        # atomic-edit preimage WAL and the content-addressed recovery blob store
        # live outside the in-project walk above. They are reported here so a
        # caller (the loop's quota enforcement, `pdc prune`, the GUI state poll)
        # can account for them without a second measurement.
        "external_store_bytes": external_store_bytes(root),
        "atomic_store_bytes": atomic_store_bytes(root),
        "recovery_store_bytes": recovery_store_bytes(root),
    }
    if quota == 0:
        plan["reason"] = "quota is 0 (unlimited); nothing to delete"
        return plan
    if total <= quota:
        return plan

    remaining = total
    for t in eligible:
        plan["to_delete"].append(t)
        remaining -= int(t["bytes"])
        if remaining <= quota:
            break
    plan["satisfiable"] = remaining <= quota
    if not plan["satisfiable"]:
        plan["reason"] = (
            f"the {quota} byte checkpoint quota cannot be met safely: "
            f"{remaining - quota} bytes would remain over quota even after "
            "deleting every eligible snapshot/ratchet/backup; protected "
            "history is never deleted to satisfy a quota")
    return plan


def _rel_kind(rel: str) -> str | None:
    """The GC kind of a project-relative path, or None when it is not a
    recognized (and therefore deletable) store path."""
    parts = Path(str(rel)).parts
    if len(parts) < 2 or parts[0] != ".pedacito":
        return None
    sub = parts[1]
    if sub == "checkpoints" and len(parts) == 3 \
            and parts[2].startswith(ratchet._STEP_PREFIX):
        return KIND_RATCHET
    if sub == "checkpoints" and len(parts) >= 4 and parts[2] == "snapshots":
        return KIND_SNAPSHOT
    if sub == "checkpoints" and len(parts) == 4 \
            and parts[2] == checkpoints.MANIFEST_DIR \
            and parts[3].endswith(".json"):
        return KIND_MANIFEST
    if sub == "checkpoints" and len(parts) == 3 \
            and parts[2].endswith(".json") \
            and parts[2] != checkpoints.INDEX_FILE:
        return KIND_CONVERSATION
    if sub == BACKUP_DIR and len(parts) == 3:
        return KIND_BACKUP
    return None


def _validate_target(root: Path, t: dict, protected_ids: dict[str, str],
                     frontier: int) -> tuple[bool, str]:
    """Whether ``t`` still matches the plan and may be deleted now."""
    rel = t.get("rel")
    if not isinstance(rel, str):
        return False, "missing rel"
    kind = t.get("kind")
    if bool(t.get("content_addressed")) and kind == KIND_SNAPSHOT:
        # A content-addressed snapshot's rel is its manifest file (no directory
        # tree). Validate containment like any other store path, then treat it
        # as a deletable file.
        path = root / rel
        try:
            if path.is_symlink() or security.is_junction_or_reparse(path):
                return False, "link-or-junction"
            resolved = path.resolve()
            if not resolved.is_relative_to((root / ".pedacito").resolve()):
                return False, "escapes .pedacito"
        except OSError:
            return False, "unresolvable"
        cid = str(t.get("id") or "")
        if not cid:
            return False, "missing id"
        # The rel must be THIS snapshot's own manifest under
        # `.pedacito/checkpoints/manifests/` -- never an arbitrary store path
        # such as `.pedacito/index.db` (WP-9102.2C P2).
        if _rel_kind(rel) != KIND_MANIFEST or Path(rel).stem != cid:
            return False, "unsafe or mismatched store path"
        if cid in protected_ids:
            return False, "became protected"
        return (True, "") if path.is_file() else (False, "already-absent")
    if _rel_kind(rel) is None or _rel_kind(rel) != kind:
        return False, "unsafe or mismatched store path"
    path = root / rel
    try:
        if path.is_symlink() or security.is_junction_or_reparse(path):
            return False, "link-or-junction"
        resolved = path.resolve()
        if not resolved.is_relative_to((root / ".pedacito").resolve()):
            return False, "escapes .pedacito"
    except OSError:
        return False, "unresolvable"
    if kind == KIND_SNAPSHOT:
        cid = str(t.get("id") or "")
        if not cid:
            return False, "missing id"
        if cid in protected_ids:
            return False, "became protected"
        return (True, "") if path.is_dir() else (False, "already-absent")
    if kind == KIND_RATCHET:
        step = t.get("step")
        if step is None:
            return False, "missing step"
        if frontier and int(step) >= int(frontier):
            return False, "became frontier-or-later"
        return (True, "") if path.is_dir() else (False, "already-absent")
    if kind == KIND_MANIFEST:
        cid = str(t.get("id") or "")
        if cid and cid in protected_ids:
            return False, "became protected"
        return (True, "") if path.is_file() else (False, "already-absent")
    if kind == KIND_CONVERSATION:
        return (True, "") if path.is_file() else (False, "already-absent")
    # backup
    return (True, "") if path.is_dir() else (False, "already-absent")


def apply_checkpoint_gc(root: Path, plan: dict) -> dict[str, Any]:
    """Delete the plan's ``to_delete`` targets under a cross-process lock.

    Each target is re-validated against the live store before it is touched, so
    a target that became protected (or changed identity) since planning is
    skipped, never force-deleted. ``already-absent`` targets are idempotent
    no-ops. Returns ``{deleted, skipped, error}`` and journals the result.

    WP-9003 (ARCH-01): the whole deletion runs under ``checkpoints._ckpt_index_lock``
    (the canonical per-root cross-process ``index.lock``), NOT just ``run.lock``,
    and every deleted tree snapshot is *atomically* removed from
    ``index.json`` (its manifest goes with it), so a later ``restore_checkpoint``
    can never resolve a GC'd checkpoint entry and mistake its missing snapshot
    for an empty file map that deletes every tracked workspace file.
    """
    root = Path(root).resolve()
    result: dict[str, Any] = {"deleted": [], "skipped": [], "error": None}
    targets = list((plan or {}).get("to_delete") or [])
    if not targets:
        return result
    with checkpoints._ckpt_index_lock(root):
        protected_ids = _protected_snapshot_ids(root)
        frontier = ratchet.frontier(root)
        deleted_snapshot_ids: set[str] = set()
        for t in targets:
            ok, reason = _validate_target(root, t, protected_ids, frontier)
            if not ok:
                if reason == "already-absent":
                    continue               # idempotent re-run
                result["skipped"].append(dict(t, reason=reason))
                continue
            path = root / str(t["rel"])
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                elif path.is_file():
                    path.unlink()
                else:
                    continue
                result["deleted"].append(dict(t))
            except OSError as exc:
                result["skipped"].append(
                    dict(t, reason=f"could not remove: {exc}"))
                continue
            # A deleted snapshot's integrity manifest goes with it (the pair is
            # one logical checkpoint); best-effort, and the manifest's own
            # target re-validates as already-absent.  Its index entry is pruned
            # atomically below, once every deletion has succeeded.
            if t.get("kind") == KIND_SNAPSHOT and t.get("id"):
                deleted_snapshot_ids.add(str(t["id"]))
                try:
                    mpath = checkpoints.snapshot_manifest_path(
                        root, str(t["id"]))
                    if mpath.is_file() and not mpath.is_symlink() \
                            and not security.is_junction_or_reparse(mpath):
                        mpath.unlink()
                except (OSError, ValueError):
                    pass
        # ARCH-01: prune the deleted snapshots from index.json atomically (and
        # under the same index lock), so a GC'd checkpoint never survives as a
        # dangling entry.
        if deleted_snapshot_ids:
            checkpoints.remove_checkpoint_entries(root, deleted_snapshot_ids)
    _journal(root, result)
    return result


def _journal(root: Path, result: dict[str, Any]) -> None:
    """Record the last applied GC outcome (best effort, idempotent overwrite)."""
    try:
        import json
        payload = {
            "deleted": [t.get("rel") for t in result["deleted"]],
            "skipped": [t.get("rel") for t in result["skipped"]],
            "error": result["error"],
        }
        path = state_dir(root, GC_JOURNAL)
        fileio.write_bytes(path, (json.dumps(payload, indent=1) + "\n").encode(
            "utf-8"))
    except OSError:
        pass


def prune_external_backup_store(root: Path) -> int:
    """Best-effort retention trim of the external-file preimage ledger (WP-9003).

    Returns the number of ledger entries dropped (0 when already under budget).
    The ledger already self-trims on write; this forces the same trim during a
    quota-enforcement pass so the external store cannot grow past its caps
    without a new backup write. Never raises."""
    try:
        from . import external_backups
        return int(external_backups.prune_external_backups(root) or 0)
    except Exception:
        return 0


def enforce_quota(root: Path, cfg) -> tuple[bool, str]:
    """Free eligible checkpoint bytes under the configured quota, then report.

    ``(satisfiable, reason)``: ``True`` when no quota is set, the store is
    under quota, or deletion brought it under quota; ``False`` when the quota
    cannot be met without deleting protected history. The loop uses the False
    case to stop new snapshot-dependent writes and explain why.
    """
    quota = quota_bytes_from_cfg(cfg)
    if quota <= 0:
        return True, ""
    plan = plan_checkpoint_gc(root, quota)
    if plan["total_bytes"] > quota and plan["to_delete"]:
        try:
            result = apply_checkpoint_gc(root, plan)
        except Exception as exc:          # fail closed: report, never crash
            return False, f"checkpoint GC failed ({type(exc).__name__})"
        if result.get("error"):
            return False, f"checkpoint GC could not run: {result['error']}"
        plan = plan_checkpoint_gc(root, quota)
    # WP-9003: trim the external-file preimage ledger under its own retention
    # caps alongside the in-project quota enforcement (best effort).
    prune_external_backup_store(root)
    return plan["satisfiable"], plan["reason"]
