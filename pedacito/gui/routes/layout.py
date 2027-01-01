"""WP-91102A workspace layout persistence (collapsible drawer + maximize).

The calm-workspace shell keeps the right-hand drawer collapsed state and the
independently maximized panel on `S.ui`; the browser mirrors both into
localStorage (so a reload is instant) and here (so a second tab or a fresh
browser profile picks the same layout). Storage lives in the per-instance
project state dir and every failure degrades to the defaults silently.
"""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403

_LAYOUT_FILE = "gui_layout.json"
_LAYOUT_MAX_PANELS = ("", "activity", "plan", "workspace")
_LAYOUT_DEFAULT = {"drawer_collapsed": False, "maximized_panel": ""}
_layout_lock = threading.RLock()


def _layout_root():
    with STATE.lock:
        return STATE.root


def _layout_sanitize(raw) -> dict:
    out = dict(_LAYOUT_DEFAULT)
    if isinstance(raw, dict):
        out["drawer_collapsed"] = bool(raw.get("drawer_collapsed"))
        panel = str(raw.get("maximized_panel") or "").strip().lower()
        out["maximized_panel"] = panel if panel in _LAYOUT_MAX_PANELS else ""
    return out


def _layout_path(root):
    # NOTE: route functions are rebound into the server namespace, so the
    # project state dir must come from a name that is already in scope there
    # (`workspace` from ._context); a relative import of `...index` inside
    # this function would resolve against the server package and fail.
    if root is None:
        return None
    try:
        return workspace.state_dir(Path(root), _LAYOUT_FILE)
    except Exception:
        return None


def _layout_read(root) -> dict:
    path = _layout_path(root)
    if path is None:
        return dict(_LAYOUT_DEFAULT)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return _layout_sanitize(json.load(fh))
    except (OSError, ValueError):
        return dict(_LAYOUT_DEFAULT)


def _layout_write(root, layout: dict) -> dict:
    path = _layout_path(root)
    clean = _layout_sanitize(layout)
    if path is None:
        return clean
    try:
        with _layout_lock:
            # `workspace.atomic_update_json` owns the cross-platform atomic
            # write (temp file + Windows retry) and the advisory file lock.
            workspace.atomic_update_json(path, lambda _current: dict(clean))
    except OSError:
        pass
    return clean


@get("/api/gui/layout")
def _gui_layout(q, body=None):
    """The persisted workspace layout for the open project (calm defaults)."""
    root = _layout_root()
    if root is None:
        return 200, {"ok": True, "root": "", **_LAYOUT_DEFAULT}
    return 200, {"ok": True, "root": str(root), **_layout_read(root)}


@post("/api/gui/layout")
def _gui_layout_save(q, body):
    """Merge the drawer/maximize preferences; unknown panels are refused."""
    root = _layout_root()
    payload = body if isinstance(body, dict) else {}
    if root is None:
        return 200, {"ok": True, "root": "", **_layout_sanitize(payload)}
    with _layout_lock:
        merged = dict(_layout_read(root))
        if "drawer_collapsed" in payload:
            merged["drawer_collapsed"] = bool(payload.get("drawer_collapsed"))
        if "maximized_panel" in payload:
            merged["maximized_panel"] = payload.get("maximized_panel")
        saved = _layout_write(root, merged)
    return 200, {"ok": True, "root": str(root), **saved}
