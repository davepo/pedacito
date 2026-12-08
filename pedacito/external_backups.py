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
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import fileio, security

_BACKUP_ROOT_NAME = "external_backups"
_HISTORY_FILE = "history.json"


def _backup_store() -> Path:
    from .config import USER_STATE_DIR
    return Path(USER_STATE_DIR) / _BACKUP_ROOT_NAME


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
            fileio.write_bytes(d / "preimage.bin", data)
        except OSError:
            existed = False
            sha_before = ""

    meta = {
        "backup_id": backup_id,
        "project_root": key,
        "target_path": str(target),
        "existed": existed,
        "created_at": _now_iso(),
        "session_id": str(session_id or ""),
        "sha256_before": sha_before,
        "sha256_after": "",
        "restored": False,
    }
    fileio.write_bytes(
        d / "meta.json", json.dumps(meta, indent=2).encode("utf-8"))

    # Append to the ledger, keyed by normalized project root.
    history = _read_history()
    entries = history.get(key)
    if not isinstance(entries, list):
        entries = []
    entries.append(dict(meta))
    history[key] = entries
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
