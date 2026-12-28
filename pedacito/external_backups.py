"""External preimage backups and one-step `/undo` for external file writes.

When a model writes to a file OUTSIDE the project root (an approved external
write, WP-8501), the original bytes are captured here *before* the write so the
change can be reverted cleanly -- both the common case (modifying an existing
host-app config file) and the "brand-new file" case (deleting a file the model
just created). The store lives under ``USER_STATE_DIR / "external_backups"``,
never in the project, because the whole point is to be able to revert a broken
host-app config even after the project tree itself has been restored.

Layout::

    USER_STATE_DIR / external_backups /
        history.json                 # ledger keyed by normalized project_root
        <project_hash> / <backup_id>/
            preimage.bin             # exact original bytes (if it existed)
            meta.json                # backup_id, target_path, existed, hashes
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import fileio, recovery_store, security

_BACKUP_ROOT_NAME = "external_backups"
_HISTORY_FILE = "history.json"
_HISTORY_LOCK_FILE = "history.lock"

# Bounded retention: a runaway external-write session (or a host-app config the
# model keeps editing) must never grow the ledger without bound.  The cap drops
# the oldest already-restored entries first (they are no longer needed for
# undo), then the oldest un-restored entries.
_MAX_BACKUPS_PER_PROJECT = 200
_MAX_BACKUP_BYTES_PER_PROJECT = 64 * 1024 * 1024

# Reversible external delete limits (WP-9906B): a file or directory at or
# below BOTH limits is copied into `external_backups/` before deletion so
# `/undo` restores exact bytes/tree. Larger recursive deletes are permanent and
# must show the exact PERMANENT_DELETE_WARNING instead of claiming undo.
MAX_REVERSIBLE_DELETE_BYTES = 8 * 1024 * 1024          # 8 MiB
MAX_REVERSIBLE_DELETE_ITEMS = 1000                     # files + directories
PERMANENT_DELETE_WARNING = security.PERMANENT_DELETE_WARNING


def _history_lock():
    """The cross-process lock guarding the ``history.json`` read-modify-write."""
    store = _backup_store()
    store.mkdir(parents=True, exist_ok=True)
    return recovery_store.FileLock(store / _HISTORY_LOCK_FILE)


def _backup_store() -> Path:
    from . import instance_paths
    return instance_paths.user_state_dir() / _BACKUP_ROOT_NAME


def _project_key(project_root) -> str:
    return security.normalize_project_root(project_root)


def _project_hash(project_root) -> str:
    key = _project_key(project_root) or str(project_root or "")
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:16]


def _now_iso() -> str:
    return (datetime.now(timezone.utc).isoformat(timespec="seconds")
            .replace("+00:00", "Z"))


def _new_backup_id() -> str:
    return f"{int(time.time() * 1_000_000)}_{uuid.uuid4().hex[:8]}"


def _history_path() -> Path:
    return _backup_store() / _HISTORY_FILE


def _read_history() -> dict:
    try:
        data = json.loads(fileio.read_text(_history_path()))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_history(data: dict) -> None:
    path = _history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.write_bytes(
        path, json.dumps(data, indent=2, sort_keys=True).encode("utf-8"))


def _prune_history(history: dict, key: str) -> None:
    """Enforce the default bounded retention/size cap on one project's ledger."""
    _trim_entries(history, key, _MAX_BACKUPS_PER_PROJECT,
                  _MAX_BACKUP_BYTES_PER_PROJECT)


def _trim_entries(history: dict, key: str, max_count: int,
                  max_bytes: int) -> None:
    """Drop ledger entries until the count and byte budgets are satisfied.

    Drops the oldest already-restored entries first (their preimages are no
    longer needed for undo), then the oldest un-restored entries.  Removes the
    on-disk backup directory for every dropped entry, and mutates ``history``
    in place.
    """
    entries = history.get(key)
    if not isinstance(entries, list):
        return
    total = sum(int(e.get("preimage_size") or 0) for e in entries)

    def _drop(e: dict) -> None:
        nonlocal total
        total -= int(e.get("preimage_size") or 0)
        try:
            d = _backup_dir_from_entry(e)
            if d is not None:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass

    # Prefer dropping restored entries (oldest first).
    def _restored_first(e: dict) -> tuple:
        return (0 if e.get("restored") else 1, entries.index(e))

    # Remove oldest restored, then oldest un-restored, until within budget.
    removed_ids: set[str] = set()
    order = sorted(entries, key=lambda e: _restored_first(e))
    for e in order:
        if len(entries) - len(removed_ids) <= max_count \
                and total <= max_bytes:
            break
        _drop(e)
        removed_ids.add(str(e.get("backup_id") or ""))
    if removed_ids:
        history[key] = [e for e in entries
                        if str(e.get("backup_id") or "") not in removed_ids]


def _backup_dir_from_entry(entry: dict) -> Path | None:
    """The on-disk backup directory for a ledger entry, when derivable."""
    root = entry.get("project_root")
    backup_id = entry.get("backup_id")
    if not root or not backup_id:
        return None
    return _backup_store() / _project_hash_from_key(str(root)) / str(backup_id)


def _project_hash_from_key(key: str) -> str:
    """The directory-name hash for a normalized project key (mirrors
    ``_project_hash`` without re-normalizing)."""
    return hashlib.sha256(str(key).encode("utf-8", "replace")).hexdigest()[:16]


def _backup_dir(project_root, backup_id: str) -> Path:
    return _backup_store() / _project_hash(project_root) / str(backup_id)


def _emit_session_event(kind: str, **fields) -> None:
    """Best-effort entry in the active session's history/event bus."""
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        if sess is None:
            return
        bus = getattr(sess, "event_bus", None)
        emit = getattr(bus, "emit", None)
        if callable(emit):
            emit(kind, **fields)
    except Exception:
        pass


def record_external_backup(project_root: Path, target_path: Path, *,
                           session_id: str = "") -> dict:
    """Capture the preimage of an external file BEFORE it is written.

    Handles both an existing file (``existed=True``: the exact original bytes
    are copied to ``preimage.bin`` and ``sha256_before`` recorded) and a
    brand-new file (``existed=False``: no preimage, ``sha256_before`` is '').
    ``sha256_after`` is filled in later by :func:`finalize_external_backup`.
    """
    key = _project_key(project_root)
    target = Path(str(target_path))
    backup_id = _new_backup_id()
    d = _backup_dir(project_root, backup_id)
    d.mkdir(parents=True, exist_ok=True)

    existed = False
    sha_before = ""
    pre_size = 0
    try:
        if target.is_file() and not target.is_symlink() \
                and not security.is_junction_or_reparse(target):
            existed = True
    except OSError:
        existed = False
    if existed:
        try:
            data = target.read_bytes()
            sha_before = hashlib.sha256(data).hexdigest()
            pre_size = len(data)
            fileio.write_bytes(d / "preimage.bin", data)
        except OSError:
            existed = False
            sha_before = ""
            pre_size = 0

    meta = {
        "backup_id": backup_id,
        "project_root": key,
        "kind": "external_write",
        "operation": "write",
        "target_path": str(target),
        "existed": existed,
        "created_at": _now_iso(),
        "session_id": str(session_id or ""),
        "sha256_before": sha_before,
        "sha256_after": "",
        "preimage_size": int(pre_size),
        "restored": False,
    }
    fileio.write_bytes(
        d / "meta.json", json.dumps(meta, indent=2).encode("utf-8"))

    # Append to the ledger, keyed by normalized project root, under the
    # cross-process history lock so two concurrent writers never clobber each
    # other's entry (WP-9003).
    with _history_lock():
        history = _read_history()
        entries = history.get(key)
        if not isinstance(entries, list):
            entries = []
        entries.append(dict(meta))
        history[key] = entries
        _prune_history(history, key)
        _write_history(history)

    _emit_session_event(
        "external_backup", backup_id=backup_id, target_path=str(target),
        existed=existed, session_id=str(session_id or ""))
    return dict(meta)


def finalize_external_backup(project_root: Path, backup_id: str, *,
                             sha256_after: str = "") -> None:
    """Record the post-write SHA-256 on an existing backup (best effort)."""
    key = _project_key(project_root)
    d = _backup_dir(project_root, backup_id)
    meta_path = d / "meta.json"
    try:
        meta = json.loads(fileio.read_text(meta_path))
    except (OSError, ValueError):
        return
    meta["sha256_after"] = str(sha256_after or "")
    fileio.write_bytes(
        meta_path, json.dumps(meta, indent=2).encode("utf-8"))
    with _history_lock():
        history = _read_history()
        entries = history.get(key)
        if isinstance(entries, list):
            for e in entries:
                if e.get("backup_id") == str(backup_id):
                    e["sha256_after"] = str(sha256_after or "")
                    break
            history[key] = entries
            _write_history(history)


def _append_entry(project_root: Path, key: str, meta: dict, d: Path) -> None:
    fileio.write_bytes(
        d / "meta.json", json.dumps(meta, indent=2).encode("utf-8"))
    with _history_lock():
        history = _read_history()
        entries = history.get(key)
        if not isinstance(entries, list):
            entries = []
        entries.append(dict(meta))
        history[key] = entries
        _prune_history(history, key)
        _write_history(history)


def discard_external_entry(project_root: Path, backup_id: str) -> None:
    """Remove one recorded entry and its on-disk backup (rollback helper).

    Used when a brokered external move/delete records its intent first and
    then fails before the filesystem mutation lands, so no stale undo entry
    remains. Best effort and never raises for a missing entry.
    """
    key = _project_key(project_root)
    bid = str(backup_id or "")
    if not bid:
        return
    try:
        with _history_lock():
            history = _read_history()
            entries = history.get(key)
            if isinstance(entries, list):
                kept = [e for e in entries
                        if str(e.get("backup_id") or "") != bid]
                if len(kept) != len(entries):
                    history[key] = kept
                    _write_history(history)
        d = _backup_dir(project_root, bid)
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


def record_external_move(project_root: Path, src_path: Path, dst_path: Path, *,
                         size: int = 0, sha256: str = "", is_dir: bool = False,
                         item_count: int = 1, session_id: str = "") -> dict:
    """Record an approved external move BEFORE it happens so `/undo` can
    reverse it cleanly (`dst_path` moves back to `src_path`).

    No payload bytes are copied -- a rename/move is its own reversible record
    -- so `preimage_size` is 0 for retention accounting. The entry is
    ``kind="external_move"`` with ``src_path``/``dst_path``/``size``/``sha``
    fields, backward-compatible with the existing `history.json` ledger.
    """
    key = _project_key(project_root)
    src = Path(str(src_path))
    dst = Path(str(dst_path))
    backup_id = _new_backup_id()
    d = _backup_dir(project_root, backup_id)
    d.mkdir(parents=True, exist_ok=True)
    meta = {
        "backup_id": backup_id,
        "project_root": key,
        "kind": "external_move",
        "operation": "move",
        "target_path": str(src),
        "src_path": str(src),
        "dst_path": str(dst),
        "existed": True,
        "created_at": _now_iso(),
        "session_id": str(session_id or ""),
        "size": int(size or 0),
        "sha256": str(sha256 or ""),
        "sha256_before": str(sha256 or ""),
        "sha256_after": "",
        "is_dir": bool(is_dir),
        "item_count": max(0, int(item_count or 0)),
        "preimage_size": 0,
        "restored": False,
        "undo_available": True,
        "permanent_delete": False,
    }
    _append_entry(project_root, key, meta, d)
    _emit_session_event(
        "external_move", backup_id=backup_id, src_path=str(src),
        dst_path=str(dst), size=int(size or 0), session_id=str(session_id or ""))
    return dict(meta)


def _copy_tree_exact(src: Path, dest: Path) -> None:
    """Copy a directory tree byte-exact into `dest`, rejecting any link."""
    dest.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src, topdown=True,
                                               followlinks=False):
        base = Path(dirpath)
        rel = base.relative_to(src)
        out_dir = dest / rel
        out_dir.mkdir(parents=True, exist_ok=True)
        for name in list(dirnames):
            child = base / name
            if child.is_symlink() or security.is_junction_or_reparse(child):
                raise ValueError(f"refusing link/junction in tree: {child}")
            (dest / rel / name).mkdir(parents=True, exist_ok=True)
        for name in filenames:
            child = base / name
            if child.is_symlink() or security.is_junction_or_reparse(child):
                raise ValueError(f"refusing link/junction in tree: {child}")
            data = child.read_bytes()
            dst_file = dest / rel / name
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            fileio.write_bytes(dst_file, data)


def record_external_delete(project_root: Path, target_path: Path, *,
                           size: int = 0, sha256: str = "", is_dir: bool = False,
                           item_count: int = 1, reversible: bool = True,
                           session_id: str = "") -> dict:
    """Record an approved external delete BEFORE it happens.

    `reversible=True` (files and small directories within
    ``MAX_REVERSIBLE_DELETE_BYTES`` / ``MAX_REVERSIBLE_DELETE_ITEMS``) copies
    exact bytes (or the exact tree) into the backup directory so `/undo` can
    restore it. Copy failure raises (fail closed: the caller refuses the
    delete). `reversible=False` records a permanent delete (no preimage,
    ``undo_available=False``, ``permanent_delete=True``) carrying the exact
    ``PERMANENT_DELETE_WARNING``; `/undo` refuses to claim restoration.
    """
    key = _project_key(project_root)
    target = Path(str(target_path))
    backup_id = _new_backup_id()
    d = _backup_dir(project_root, backup_id)
    d.mkdir(parents=True, exist_ok=True)
    backup_kind = ""
    pre_size = 0
    sha_before = str(sha256 or "")
    try:
        if reversible:
            if target.is_symlink() or security.is_junction_or_reparse(target):
                raise ValueError(f"refusing to back up link/junction: {target}")
            if target.is_dir():
                backup_kind = "tree"
                _copy_tree_exact(target, d / "tree")
                pre_size = int(size or 0)
            else:
                backup_kind = "file"
                data = target.read_bytes()
                pre_size = len(data)
                if not sha_before:
                    sha_before = hashlib.sha256(data).hexdigest()
                fileio.write_bytes(d / "preimage.bin", data)
        meta = {
            "backup_id": backup_id,
            "project_root": key,
            "kind": "external_delete",
            "operation": "delete",
            "target_path": str(target),
            "existed": True,
            "created_at": _now_iso(),
            "session_id": str(session_id or ""),
            "size": int(size or pre_size),
            "sha256": sha_before,
            "sha256_before": sha_before,
            "sha256_after": "",
            "is_dir": bool(is_dir),
            "item_count": max(0, int(item_count or 0)),
            "backup_kind": backup_kind,
            "preimage_size": int(pre_size),
            "restored": False,
            "undo_available": bool(reversible),
            "permanent_delete": not reversible,
            "warning": "" if reversible else PERMANENT_DELETE_WARNING,
        }
        _append_entry(project_root, key, meta, d)
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    _emit_session_event(
        "external_delete", backup_id=backup_id, target_path=str(target),
        reversible=bool(reversible), session_id=str(session_id or ""))
    return dict(meta)


def list_external_backups(project_root: Path) -> list[dict]:
    """Every recorded external backup for `project_root`, oldest first."""
    key = _project_key(project_root)
    entries = _read_history().get(key)
    return [dict(e) for e in entries] if isinstance(entries, list) else []


def _tree_has_link(root: Path) -> bool:
    try:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            base = Path(dirpath)
            for name in list(dirnames) + list(filenames):
                child = base / name
                if child.is_symlink() or security.is_junction_or_reparse(child):
                    return True
    except OSError:
        return True
    return False


def _move_path(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dst)
        return
    except OSError:
        pass
    shutil.move(str(src), str(dst))


def _verify_no_symlink_swap(target: Path) -> tuple[bool, str]:
    """Refuse a restore onto a path that has become (or has a parent that has
    become) a symlink or Windows junction since the backup was recorded."""
    try:
        if target.is_symlink() or security.is_junction_or_reparse(target):
            return False, "target is now a symlink/junction (symlink swap)"
        for parent in target.parents:
            if parent == Path(parent.anchor):
                break
            if parent.is_symlink() or security.is_junction_or_reparse(parent):
                return False, "a parent directory is now a symlink/junction"
    except OSError:
        pass
    return True, ""


def _mark_restored(project_root: Path, key: str, entries: list,
                   meta: dict, backup_id: str, d: Path) -> str:
    restored_at = _now_iso()
    meta["restored"] = True
    meta["restored_at"] = restored_at
    try:
        meta_path = d / "meta.json"
        fileio.write_bytes(
            meta_path, json.dumps(meta, indent=2).encode("utf-8"))
    except OSError:
        pass
    for e in entries:
        if e.get("backup_id") == backup_id:
            e["restored"] = True
            e["restored_at"] = restored_at
            break
    return restored_at


def _undo_external_move(project_root: Path, key: str, history: dict,
                        entries: list, meta: dict, backup_id: str,
                        d: Path) -> dict:
    src = Path(str(meta.get("src_path") or meta.get("target_path") or ""))
    dst = Path(str(meta.get("dst_path") or ""))
    if not str(src) or not str(dst):
        return {"ok": False, "detail": "move backup is missing src/dst paths",
                "external_restored": []}
    ok_swap, swap_reason = _verify_no_symlink_swap(src)
    if not ok_swap:
        return {"ok": False,
                "detail": f"refused to undo move to {src}: {swap_reason}",
                "external_restored": []}
    ok_swap, swap_reason = _verify_no_symlink_swap(dst)
    if not ok_swap:
        return {"ok": False,
                "detail": f"refused to undo move from {dst}: {swap_reason}",
                "external_restored": []}
    if dst.is_symlink() or security.is_junction_or_reparse(dst):
        return {"ok": False,
                "detail": f"refused to undo move: {dst} is a symlink/junction",
                "external_restored": []}
    if not dst.exists():
        return {"ok": False,
                "detail": f"refused to undo move: destination {dst} is missing",
                "external_restored": []}
    if dst.is_dir() and _tree_has_link(dst):
        return {"ok": False,
                "detail": f"refused to undo move: {dst} contains a "
                          "symlink/junction",
                "external_restored": []}
    if src.exists() or src.is_symlink():
        return {"ok": False,
                "detail": f"refused to undo move: source path {src} now "
                          "exists (would overwrite)",
                "external_restored": []}
    try:
        _move_path(dst, src)
    except OSError as exc:
        return {"ok": False,
                "detail": f"could not undo move {dst} -> {src}: {exc}",
                "external_restored": []}
    if not src.exists() or dst.exists():
        return {"ok": False,
                "detail": f"could not verify move undo {dst} -> {src}",
                "external_restored": []}
    _mark_restored(project_root, key, entries, meta, backup_id, d)
    history[key] = entries
    _write_history(history)
    _emit_session_event(
        "external_restore", backup_id=backup_id, target_path=str(src),
        entry_kind="external_move", src_path=str(src), dst_path=str(dst))
    return {
        "ok": True,
        "target_path": str(src),
        "src_path": str(src),
        "dst_path": str(dst),
        "backup_id": backup_id,
        "existed": True,
        "restored": True,
        "kind": "external_move",
        "external_restored": [str(src)],
        "moved_back": [f"{dst} -> {src}"],
    }


def _undo_external_delete(project_root: Path, key: str, history: dict,
                          entries: list, meta: dict, backup_id: str,
                          d: Path) -> dict:
    target = Path(str(meta.get("target_path") or ""))
    if not str(target):
        return {"ok": False, "detail": "delete backup is missing target path",
                "external_restored": []}
    if meta.get("permanent_delete") or not meta.get("undo_available", True):
        warning = str(meta.get("warning") or PERMANENT_DELETE_WARNING)
        return {"ok": False, "detail": warning, "warning": warning,
                "permanent_delete": True, "external_restored": []}
    ok_swap, swap_reason = _verify_no_symlink_swap(target)
    if not ok_swap:
        return {"ok": False,
                "detail": f"refused to restore {target}: {swap_reason}",
                "external_restored": []}
    if target.is_symlink() or security.is_junction_or_reparse(target):
        return {"ok": False,
                "detail": f"refused to restore {target}: target is a "
                          "symlink/junction (symlink swap)",
                "external_restored": []}
    if target.exists():
        return {"ok": False,
                "detail": f"refused to restore {target}: target path now "
                          "exists (would overwrite)",
                "external_restored": []}
    is_dir = bool(meta.get("is_dir"))
    preimage = d / "preimage.bin"
    tree = d / "tree"
    try:
        if is_dir or meta.get("backup_kind") == "tree":
            if not tree.is_dir():
                return {"ok": False,
                        "detail": f"delete backup tree missing for {target}",
                        "external_restored": []}
            if _tree_has_link(tree):
                return {"ok": False,
                        "detail": f"refusing to restore {target}: backup tree "
                                  "contains a symlink/junction",
                        "external_restored": []}
            target.parent.mkdir(parents=True, exist_ok=True)
            _copy_tree_exact(tree, target)
        else:
            if not preimage.is_file():
                return {"ok": False,
                        "detail": f"delete backup preimage missing for {target}",
                        "external_restored": []}
            target.parent.mkdir(parents=True, exist_ok=True)
            fileio.write_bytes(target, preimage.read_bytes())
    except (OSError, ValueError) as exc:
        return {"ok": False,
                "detail": f"could not restore deleted path {target}: {exc}",
                "external_restored": []}
    _mark_restored(project_root, key, entries, meta, backup_id, d)
    history[key] = entries
    _write_history(history)
    _emit_session_event(
        "external_restore", backup_id=backup_id, target_path=str(target),
        entry_kind="external_delete")
    return {
        "ok": True,
        "target_path": str(target),
        "backup_id": backup_id,
        "existed": True,
        "restored": True,
        "kind": "external_delete",
        "external_restored": [str(target)],
    }


def undo_last_external_write(project_root: Path) -> dict:
    """Revert the most recent un-restored external edit/move/delete for `root`.

    Dispatches on the ledger entry's ``kind`` (missing ``kind`` = legacy
    ``external_write``):

    * ``external_write``: restores exact ``preimage.bin`` bytes (or unlinks a
      brand-new file);
    * ``external_move``: moves ``dst_path`` back to ``src_path``, refusing if
      the destination is missing or the source now exists / is a symlink swap;
    * ``external_delete``: restores exact bytes/tree from the backup for small
      reversible deletes; a permanent delete returns the exact warning and
      restores nothing.

    A symlink/junction swap on the target or any parent is always refused.
    """
    key = _project_key(project_root)
    with _history_lock():
        history = _read_history()
        entries = history.get(key)
        if not isinstance(entries, list) or not entries:
            return {"ok": False, "detail": "No external backups recorded yet.",
                    "external_restored": []}

        for meta in reversed(entries):
            if meta.get("restored"):
                continue
            backup_id = str(meta.get("backup_id") or "")
            kind = str(meta.get("kind") or "external_write")
            d = _backup_dir(project_root, backup_id)
            if kind == "external_move":
                return _undo_external_move(
                    project_root, key, history, entries, meta, backup_id, d)
            if kind == "external_delete":
                return _undo_external_delete(
                    project_root, key, history, entries, meta, backup_id, d)

            target = Path(str(meta.get("target_path") or ""))
            existed = bool(meta.get("existed"))
            preimage = d / "preimage.bin"

            ok_swap, swap_reason = _verify_no_symlink_swap(target)
            if not ok_swap:
                return {"ok": False, "detail": f"refused to restore {target}: "
                        f"{swap_reason}", "external_restored": []}

            if existed:
                if not preimage.is_file():
                    return {"ok": False,
                            "detail": f"preimage missing for {target}",
                            "external_restored": []}
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    fileio.write_bytes(target, preimage.read_bytes())
                except OSError as exc:
                    return {"ok": False,
                            "detail": f"could not restore {target}: {exc}",
                            "external_restored": []}
            else:
                # Brand-new file: undo is simply removing what the model created.
                try:
                    if target.is_dir():
                        return {"ok": False,
                                "detail": f"refusing to unlink directory {target}",
                                "external_restored": []}
                    if target.exists() or target.is_symlink():
                        target.unlink()
                except OSError as exc:
                    return {"ok": False,
                            "detail": f"could not remove {target}: {exc}",
                            "external_restored": []}

            # Mark restored on disk and in the ledger.
            _mark_restored(project_root, key, entries, meta, backup_id, d)
            history[key] = entries
            _write_history(history)
            _emit_session_event(
                "external_restore", backup_id=backup_id, target_path=str(target),
                existed=existed)
            return {
                "ok": True,
                "target_path": str(target),
                "backup_id": backup_id,
                "existed": existed,
                "restored": True,
                "external_restored": [str(target)],
            }

        return {"ok": False, "detail": "No un-restored external backups.",
                "external_restored": []}


def count_backup_bytes(project_root: Path) -> int:
    """The total on-disk bytes of `project_root`'s external backup store.

    Exposed for ``checkpoint_gc`` so the quota can account for the external
    preimage store alongside the in-project snapshot/ratchet/backup stores.
    """
    d = _backup_store() / _project_hash(project_root)
    total = 0
    try:
        if not d.is_dir():
            return 0
        for dirpath, dirnames, filenames in os.walk(d, followlinks=False):
            dp = Path(dirpath)
            for name in list(dirnames):
                child = dp / name
                try:
                    if child.is_symlink() or security.is_junction_or_reparse(child):
                        dirnames.remove(name)
                except OSError:
                    dirnames.remove(name)
            for name in filenames:
                p = dp / name
                try:
                    if p.is_symlink() or security.is_junction_or_reparse(p):
                        continue
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        return 0
    return total


def prune_external_backups(project_root: Path,
                           max_count: int = _MAX_BACKUPS_PER_PROJECT,
                           max_bytes: int = _MAX_BACKUP_BYTES_PER_PROJECT
                           ) -> int:
    """Force a retention trim of `project_root`'s external backup ledger.

    Drops the oldest already-restored entries first, then the oldest
    un-restored entries, until the count and byte budgets are satisfied.
    Returns the number of entries dropped.
    """
    key = _project_key(project_root)
    with _history_lock():
        history = _read_history()
        entries = history.get(key)
        if not isinstance(entries, list):
            return 0
        before = len(entries)
        _trim_entries(history, key, max_count, max_bytes)
        return before - len(history.get(key) or [])
