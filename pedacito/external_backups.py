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


def list_external_backups(project_root: Path) -> list[dict]:
    """Every recorded external backup for `project_root`, oldest first."""
    key = _project_key(project_root)
    entries = _read_history().get(key)
    return [dict(e) for e in entries] if isinstance(entries, list) else []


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


def undo_last_external_write(project_root: Path) -> dict:
    """Revert the most recent un-restored external edit for `project_root`.

    If the file existed before the edit, its exact ``preimage.bin`` bytes are
    restored atomically; if it was brand-new, the newly created file is
    unlinked. The entry is marked ``restored=True`` and a symlink/junction swap
    (on the target or any parent) is refused.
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
            target = Path(str(meta.get("target_path") or ""))
            existed = bool(meta.get("existed"))
            d = _backup_dir(project_root, backup_id)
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
            meta["restored"] = True
            meta["restored_at"] = _now_iso()
            try:
                meta_path = d / "meta.json"
                fileio.write_bytes(
                    meta_path, json.dumps(meta, indent=2).encode("utf-8"))
            except OSError:
                pass
            for e in entries:
                if e.get("backup_id") == backup_id:
                    e["restored"] = True
                    e["restored_at"] = meta.get("restored_at")
                    break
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
