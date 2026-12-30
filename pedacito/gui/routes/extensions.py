"""Extensions manager routes (WP-91002 Part A, Slice 7B).

The Settings -> Extensions manager talks to these endpoints. The
``pedacito.extensions`` capability layer behind them is imported lazily and
defensively: a missing or broken module must degrade to a clean
``{"ok": False, "available": False}`` answer so the GUI keeps starting and the
rest of Settings keeps working (Invariant: extensions can never block core
startup).
"""

# ruff: noqa: F401, F403, F405

from __future__ import annotations

from . import get, post
from ._context import *  # noqa: F403


def _extensions_module():
    """The ``pedacito.extensions`` module, or ``(None, detail)`` when the
    capability layer is missing or fails to import."""
    try:
        # Two dots, matching the sibling route modules: these functions are
        # rebound into gui.server's namespace (a module, not a package), so a
        # three-dot relative import would escape the top-level package.
        from .. import extensions as ext_mod
        return ext_mod, ""
    except Exception as exc:  # import failure must never break the GUI
        return None, f"{type(exc).__name__}: {exc}"


def _extensions_scope(body=None) -> str:
    """The requested install scope: the user config (default) or the
    open project's ``.pedacito`` scope."""
    raw = ""
    if isinstance(body, dict):
        raw = str(body.get("scope") or "")
    return "project" if str(raw).strip().lower() == "project" else "user"


def _extensions_manager(scope: str = "user"):
    """A ready ``ExtensionManager`` for the requested scope, or
    ``(None, detail)`` on failure.

    ``user`` scope uses the per-user state directory (never the open project
    root); ``project`` scope is anchored at the open project's root so its
    store resolves to ``<project>/.pedacito/extensions``.
    """
    ext_mod, err = _extensions_module()
    if ext_mod is None:
        return None, err
    try:
        with STATE.lock:
            cfg = STATE.cfg
        root = _effective_root() if scope == "project" else None
        mgr = ext_mod.ExtensionManager(root, scope=scope, cfg=cfg)
        return mgr, ""
    except TypeError:
        # Older contract: ExtensionManager(root=None, *, scope="user").
        try:
            with STATE.lock:
                cfg = STATE.cfg
            mgr = ext_mod.ExtensionManager(root=None, scope=scope, cfg=cfg)
            return mgr, ""
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _extension_row(item) -> dict:
    """One normalized row for the GUI list, tolerant of dict- or object-shaped
    ``list_installed()`` entries."""
    if isinstance(item, dict):
        row = dict(item)
        row.setdefault("name", str(item.get("name") or ""))
        row.setdefault("version", str(item.get("version") or ""))
        row.setdefault("enabled", bool(item.get("enabled")))
        row.setdefault("source", str(item.get("source") or ""))
        row.setdefault("description", str(item.get("description") or ""))
        row.setdefault("runtime", str(item.get("runtime") or ""))
        return row
    return {
        "name": str(getattr(item, "name", "") or ""),
        "version": str(getattr(item, "version", "") or ""),
        "enabled": bool(getattr(item, "enabled", False)),
        "source": str(getattr(item, "source", "") or ""),
        "description": str(getattr(item, "description", "") or ""),
        "runtime": str(getattr(item, "runtime", "") or ""),
    }


def _extensions_payload(scope: str = "user") -> dict:
    """The full manager state for GET /api/extensions and after every
    mutation, so one round trip repaints the whole list."""
    mgr, err = _extensions_manager(scope)
    if mgr is None:
        return {"ok": False, "available": False, "extensions": [],
                "detail": err or "extensions module unavailable"}
    try:
        installed = mgr.list_installed()
        if not isinstance(installed, (list, tuple)):
            installed = []
    except Exception as exc:
        return {"ok": False, "available": True, "extensions": [],
                "detail": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "available": True, "scope": scope,
            "extensions": [_extension_row(item) for item in installed]}


def _mutation_result(payload: dict, scope: str, ok: bool, detail: str) -> dict:
    out = _extensions_payload(scope)
    out["ok"] = bool(ok) and out.get("available", False)
    out["detail"] = detail
    if payload and isinstance(payload, dict):
        out["result"] = payload
    return out


def _run_action(scope: str, action: str, *args, **kwargs) -> dict:
    """Run one manager mutation and return the refreshed list payload."""
    mgr, err = _extensions_manager(scope)
    if mgr is None:
        return {"ok": False, "available": False, "extensions": [],
                "detail": err or "extensions module unavailable"}
    try:
        fn = getattr(mgr, action)
        result = fn(*args, **kwargs)
    except Exception as exc:
        return _mutation_result({}, scope, False,
                                f"{type(exc).__name__}: {exc}")
    detail = ""
    if isinstance(result, dict):
        detail = str(result.get("detail") or result.get("message") or "")
        if result.get("ok") is False:
            return _mutation_result(result, scope, False,
                                    detail or "the action failed")
    return _mutation_result(
        result if isinstance(result, dict) else {}, scope, True,
        detail or "done")


@get("/api/extensions")
def _extensions_get(q, body=None):
    """Installed extensions + manager availability (never raises)."""
    scope = _extensions_scope(None)
    if q is not None:
        raw = q.get("scope")
        raw = raw[0] if isinstance(raw, (list, tuple)) else raw
        if raw:
            scope = _extensions_scope({"scope": raw})
    return 200, _extensions_payload(scope)


@post("/api/extensions/install")
def _extensions_install(q, body):
    """Install one extension from a local path or known name."""
    scope = _extensions_scope(body)
    source = str((body or {}).get("source") or "").strip()
    if not source:
        return 400, {"ok": False, "available": True, "extensions": [],
                     "detail": "a source path or name is required"}
    trust = bool((body or {}).get("trust"))
    return 200, _run_action(scope, "install", source, trust=trust)


@post("/api/extensions/enable")
def _extensions_enable(q, body):
    scope = _extensions_scope(body)
    name = str((body or {}).get("name") or "").strip()
    if not name:
        return 400, {"ok": False, "available": True, "extensions": [],
                     "detail": "an extension name is required"}
    return 200, _run_action(scope, "enable", name)


@post("/api/extensions/disable")
def _extensions_disable(q, body):
    scope = _extensions_scope(body)
    name = str((body or {}).get("name") or "").strip()
    if not name:
        return 400, {"ok": False, "available": True, "extensions": [],
                     "detail": "an extension name is required"}
    return 200, _run_action(scope, "disable", name)


@post("/api/extensions/rollback")
def _extensions_rollback(q, body):
    scope = _extensions_scope(body)
    name = str((body or {}).get("name") or "").strip()
    if not name:
        return 400, {"ok": False, "available": True, "extensions": [],
                     "detail": "an extension name is required"}
    return 200, _run_action(scope, "rollback", name)


@post("/api/extensions/remove")
def _extensions_remove(q, body):
    scope = _extensions_scope(body)
    name = str((body or {}).get("name") or "").strip()
    if not name:
        return 400, {"ok": False, "available": True, "extensions": [],
                     "detail": "an extension name is required"}
    return 200, _run_action(scope, "remove", name)


@post("/api/extensions/test")
def _extensions_test(q, body):
    """Run the offline extension test harness against one path."""
    ext_mod, err = _extensions_module()
    if ext_mod is None:
        return 200, {"ok": False, "available": False, "detail": err}
    path = str((body or {}).get("path") or "").strip()
    if not path:
        return 400, {"ok": False, "detail": "a path is required"}
    try:
        result = ext_mod.test_extension(path)
    except Exception as exc:
        return 200, {"ok": False, "available": True,
                     "detail": f"{type(exc).__name__}: {exc}"}
    if isinstance(result, dict):
        ok = result.get("ok") is not False
        detail = str(result.get("detail") or result.get("message") or "")
        return 200, {"ok": ok, "available": True, "detail": detail,
                     "result": result}
    return 200, {"ok": bool(result), "available": True, "detail": ""}
