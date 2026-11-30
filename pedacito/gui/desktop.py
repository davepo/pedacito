"""Optional native desktop shell for `pedacito gui` (WP-5204).

`pywebview` is a strictly optional extra (`pedacito[desktop]`) and is imported
LAZILY inside functions, never at module top level: importing `pedacito`,
`pedacito.cli` and `pedacito.gui.server` must never pull `webview` into
`sys.modules`, so cold-import budgets stay green without the extra installed.

The desktop shell wraps the exact same loopback HTTP GUI in a native OS WebView
window (Windows WebView2 / macOS WKWebView / Linux GTK-Qt) and adds the pieces
a browser cannot: native OS file/folder pickers, drag-and-drop full filesystem
paths, and pop-out secondary windows. When `pywebview` (or its WebView runtime)
is missing or fails to initialise, `pedacito gui` falls back to the legacy
browser GUI automatically.
"""

from __future__ import annotations

import importlib.util
import sys
import webbrowser
from pathlib import Path
from typing import Any

__all__ = [
    "desktop_available",
    "DesktopBridge",
    "launch",
    "close_windows",
    "drag_drop_handler",
    "validate_drop_paths",
]

# Pop-out views the bridge may open; anything else is refused.
_POPOUT_VIEWS = ("agent", "diff")


def _find_spec(module: str) -> bool:
    """True when `module` is importable, without importing it."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def desktop_available() -> tuple[bool, str]:
    """``(available, reason)`` for the pywebview desktop shell.

    Checks ``importlib.util.find_spec("webview")`` without importing it, and
    notes the OS prerequisites. The real WebView runtime (WebView2 on Windows,
    WKWebView on macOS, GTK/Qt on Linux) is only probed when ``webview.start``
    actually runs; a missing runtime surfaces as an init failure there and
    triggers the browser fallback in ``pedacito.gui.server.run``.
    """
    if not _find_spec("webview"):
        return False, (
            "pywebview is not installed; install it with "
            "`pip install \"pedacito[desktop]\"`")
    try:
        import webview  # noqa: F401  (lazy: only reached when installed)
        _ = webview
    except Exception as exc:  # a broken install: treat as unavailable
        return False, f"pywebview failed to import: {exc}"
    return True, ""


def _active_window(webview: Any):
    """The first live webview window, or None when none is open."""
    try:
        windows = webview.windows or []
        return windows[0] if windows else None
    except Exception:
        return None


def validate_drop_paths(files: Any) -> list[str]:
    """Resolve dropped filesystem paths to their full, canonical form.

    Accepts a list of paths (or a single path string, or a dict/event carrying
    a ``files`` / ``paths`` / ``dataTransfer`` payload). Each entry is
    canonicalised with ``Path(...).expanduser().resolve()`` (collapsing ``..``
    and symlinks), empty entries are dropped, and duplicates collapse to one,
    so a drag payload yields the real local paths the composer/project opener
    can open.
    """
    raw: list[str] = []
    if isinstance(files, str):
        raw = [files]
    elif isinstance(files, dict):
        for key in ("files", "paths"):
            value = files.get(key)
            if isinstance(value, (list, tuple)):
                raw.extend(str(v) for v in value)
            elif isinstance(value, str):
                raw.append(value)
        data = files.get("dataTransfer") or files.get("data")
        if isinstance(data, dict):
            raw.extend(validate_drop_paths(data))
    elif isinstance(files, (list, tuple)):
        for item in files:
            raw.extend(validate_drop_paths(item))
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item).strip().strip('"').strip("'")
        if not text:
            continue
        try:
            resolved = str(Path(text).expanduser().resolve())
        except (OSError, ValueError):
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        out.append(resolved)
    return out


def drag_drop_handler(files: Any) -> list[str]:
    """pywebview drag-and-drop handler: deliver full, validated filesystem paths.

    Bound via ``webview.start(drag_drop_handler, ...)`` (and, when supported by
    pywebview >= 5, through ``webview.dom.DOMEventHandler``) so a dropped file
    reaches the GUI composer/project opener as a real local path.
    """
    return validate_drop_paths(files)


class DesktopBridge:
    """The JS-visible API, exposed to the page as ``window.pywebview.api``."""

    def __init__(self, base_url: str = "") -> None:
        self.base_url = (base_url or "http://127.0.0.1/").rstrip("/")

    def get_capabilities(self) -> dict:
        """The desktop shell's capabilities, reported by the page."""
        return {
            "desktop": True,
            "native_pickers": True,
            "drag_drop_paths": True,
            "popouts": True,
        }

    def pick_folder(self, initial_dir: str = "") -> str | None:
        """Native OS folder dialog; ``None`` when cancelled or unavailable."""
        available, _reason = desktop_available()
        if not available:
            return None
        import webview

        window = _active_window(webview)
        if window is None:
            return None
        directory = str(initial_dir or "").strip() or None
        try:
            selected = window.create_file_dialog(
                webview.FOLDER_DIALOG, directory=directory)
        except Exception:
            return None
        return str(selected[0]) if selected else None

    def pick_files(self, initial_dir: str = "", multiple: bool = True) -> list[str]:
        """Native OS file picker; ``[]`` when cancelled or unavailable."""
        available, _reason = desktop_available()
        if not available:
            return []
        import webview

        window = _active_window(webview)
        if window is None:
            return []
        directory = str(initial_dir or "").strip() or None
        try:
            selected = window.create_file_dialog(
                webview.OPEN_DIALOG, directory=directory,
                allow_multiple=bool(multiple))
        except Exception:
            return []
        return [str(p) for p in (selected or [])]

    def popout_window(self, view: str, title: str = "") -> dict:
        """Open a secondary window for `view` ("agent" | "diff") on the same
        loopback server URL, requested as ``?view=<view>&popout=1``.

        A native secondary WebView window is attempted when webview is running;
        otherwise (and always as a safe fallback) the URL opens in the default
        browser. Unknown views are refused.
        """
        view = str(view or "").strip().lower()
        if view not in _POPOUT_VIEWS:
            return {"ok": False, "detail": f"unknown pop-out view {view!r}"}
        from urllib.parse import urlencode

        url = f"{self.base_url}/?{urlencode({'view': view, 'popout': '1'})}"
        title = str(title or "").strip() or f"Pedacito · {view}"
        opened_native = False
        try:
            available, _reason = desktop_available()
            if available:
                import webview

                if _active_window(webview) is not None:
                    webview.create_window(title, url)
                    opened_native = True
        except Exception:
            opened_native = False
        if not opened_native:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return {"ok": True, "url": url, "view": view, "title": title,
                "native": opened_native}

    def close_app(self) -> dict:
        """Close all native pywebview windows for this desktop session."""
        return {"ok": True, "closed": close_windows()}


def close_windows() -> int:
    """Destroy every open pywebview window without importing webview eagerly.

    Called by ``pedacito.gui.server.shutdown_server`` when the user clicks Exit
    inside the standalone desktop shell so the native window closes together
    with the loopback server. Returns the number of windows destroyed.
    """
    webview = sys.modules.get("webview")
    if webview is None:
        return 0
    windows = list(getattr(webview, "windows", None) or ())
    closed = 0
    for win in windows:
        destroy = getattr(win, "destroy", None)
        if not callable(destroy):
            continue
        try:
            destroy()
            closed += 1
        except Exception:
            pass
    return closed


def launch(server, url: str, *, project: str | None = None,
           profile: str | None = None) -> str:
    """Run the native desktop shell for the already-bound `server`.

    ``server.serve_forever()`` runs on a daemon thread while ``webview.start``
    runs on the caller's (main) thread, as pywebview requires. When the main
    native window closes, the server is shut down cleanly.

    Returns ``"started"`` when the window opened and closed cleanly, or
    ``"failed"`` when ``webview.start`` raised a WebView init error (the caller
    then falls back to the browser GUI). Never raises.
    """
    import threading

    import webview  # lazy: only reached after desktop_available() passed

    bridge = DesktopBridge(base_url=url)
    window = webview.create_window(
        "Pedacito", url, js_api=bridge, width=1180, height=820,
        min_size=(720, 480))
    # Serve HTTP on a daemon thread so the main thread is free for WebView.
    serve_thread = threading.Thread(
        target=server.serve_forever, name="pedacito-desktop-server",
        daemon=True)
    serve_thread.start()
    try:
        webview.start(drag_drop_handler, window)
    except Exception:
        # WebView runtime missing or failed to initialise: stop the HTTP thread
        # but leave the socket bound so the caller can fall back to browser
        # serving on the same server.
        try:
            server.shutdown()
        except Exception:
            pass
        return "failed"
    # The main native window closed: shut the HTTP server down cleanly.
    try:
        server.shutdown()
    except Exception:
        pass
    try:
        server.server_close()
    except Exception:
        pass
    return "started"
