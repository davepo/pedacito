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
import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any

__all__ = [
    "LINUX_QT_BACKENDS",
    "LINUX_GTK_BACKENDS",
    "probe_linux_backend",
    "preflight_desktop",
    "desktop_available",
    "last_launch_error",
    "DesktopBridge",
    "launch",
    "close_windows",
    "drag_drop_handler",
    "validate_drop_paths",
]

# Pop-out views the bridge may open; anything else is refused.
_POPOUT_VIEWS = ("agent", "diff", "trace")

LINUX_QT_BACKENDS: tuple[str, ...] = (
    "PyQt6.QtWebEngineWidgets",
    "PySide6.QtWebEngineWidgets",
    "PyQt5.QtWebEngineWidgets",
)
LINUX_GTK_BACKENDS: tuple[str, ...] = ("gi",)

_LAST_LAUNCH_ERROR: str = ""


def _find_spec(module: str) -> bool:
    """True when `module` is importable, without importing it."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def _linux_missing_backend_reason() -> str:
    return (
        "no Linux WebView backend found (PyQt6/PySide6/PyQt5 WebEngine or PyGObject `gi`); "
        "install one in this virtualenv with `pip install \"pywebview[qt]\"` "
        "(or `pip install \"pywebview[gtk]\"`), or recreate the venv with "
        "`--system-site-packages` to expose your distro's Qt/GTK Python packages"
    )


def probe_linux_backend() -> tuple[str | None, str]:
    """Probe for a usable Linux GUI backend without importing heavy toolkits.

    Checks ``LINUX_QT_BACKENDS`` then ``LINUX_GTK_BACKENDS`` via
    ``importlib.util.find_spec``. Returns ``("qt", module_name)``,
    ``("gtk", module_name)``, or ``(None, reason)``.
    """
    for mod in LINUX_QT_BACKENDS:
        if _find_spec(mod):
            return "qt", mod
    for mod in LINUX_GTK_BACKENDS:
        if _find_spec(mod):
            return "gtk", mod
    return None, _linux_missing_backend_reason()


def last_launch_error() -> str:
    """Concise single-line error from the most recent ``launch()`` failure."""
    return _LAST_LAUNCH_ERROR


def desktop_available() -> tuple[bool, str]:
    """``(available, reason)`` for the pywebview desktop shell.

    Checks ``importlib.util.find_spec("webview")`` without importing it, and
    on Linux probes ``probe_linux_backend()`` before ``webview`` is imported or
    ``webview.start`` is ever reached.
    """
    if not _find_spec("webview"):
        return False, (
            "pywebview is not installed; install it with "
            "`pip install \"pedacito[desktop]\"`")
    if sys.platform.startswith("linux"):
        backend, detail = probe_linux_backend()
        if backend is None:
            return False, detail or _linux_missing_backend_reason()
    try:
        import webview  # noqa: F401  (lazy: only reached when installed)
        _ = webview
    except Exception as exc:  # a broken install: treat as unavailable
        return False, f"pywebview failed to import: {exc}"
    return True, ""


_WEBVIEW2_RUNTIME_CLSID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def _webview2_runtime_available() -> bool:
    """True when the Microsoft Edge WebView2 Evergreen Runtime is installed.

    Only meaningful on Windows (WebView2 is pywebview's Windows backend);
    other platforms return True so the preflight is never wrongly refused.
    The check reads the WebView2 Runtime CLSID from HKLM (both registry views)
    and HKCU, exactly where the Evergreen installer registers itself.
    """
    if sys.platform != "win32":
        return True
    try:
        import winreg
    except ImportError:                      # pragma: no cover - non-Windows
        return True
    for hive, view in ((winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
                       (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
                       (winreg.HKEY_CURRENT_USER, 0)):
        for base in (r"SOFTWARE\Microsoft\EdgeUpdate\Clients",
                     r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients"):
            try:
                key = winreg.OpenKey(
                    hive, f"{base}\\{_WEBVIEW2_RUNTIME_CLSID}", 0,
                    winreg.KEY_READ | view)
                winreg.CloseKey(key)
                return True
            except OSError:
                continue
    return False


def preflight_desktop() -> tuple[bool, str]:
    """Honest per-OS preflight for the native desktop shell (WP-8109).

    Linux reuses ``desktop_available`` (Qt/GTK backend probe); Windows
    additionally checks the WebView2 Evergreen Runtime; macOS relies on the
    bundled WKWebView. Returns ``(available, reason)`` with an actionable
    reason on failure.
    """
    if not _find_spec("webview"):
        return False, (
            "pywebview is not installed; install it with "
            "`pip install \"pedacito[desktop]\"`")
    if sys.platform.startswith("linux"):
        backend, detail = probe_linux_backend()
        if backend is None:
            return False, detail or _linux_missing_backend_reason()
        return True, f"Linux {backend} backend detected"
    if sys.platform == "win32":
        if not _webview2_runtime_available():
            return False, (
                "the Microsoft Edge WebView2 Evergreen Runtime is not "
                "installed; download it from "
                "https://developer.microsoft.com/microsoft-edge/webview2/ "
                "(or `winget install Microsoft.EdgeWebView2Runtime`)")
        return True, "Windows WebView2 runtime detected"
    if sys.platform == "darwin":
        return True, "macOS WKWebView ships with the OS"
    return False, f"no desktop shell is supported on {sys.platform!r}"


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


def _read_clipboard_text() -> str | None:
    """Best-effort clipboard read without importing heavy GUI toolkits eagerly."""
    # 1. Reuse an already-running Qt GUI application if present.
    for pkg in ("PyQt6", "PySide6", "PyQt5"):
        if pkg in sys.modules:
            try:
                gui_mod = __import__(f"{pkg}.QtGui", fromlist=["QGuiApplication"])
                app = gui_mod.QGuiApplication.instance()
                if app is not None:
                    cb = app.clipboard()
                    if cb is not None:
                        return str(cb.text() or "")
            except Exception:
                pass

    # 2. Reuse an already-loaded GTK clipboard if present.
    if "gi" in sys.modules or "gi.repository.Gtk" in sys.modules:
        try:
            gtk_mod = __import__("gi.repository", fromlist=["Gtk", "Gdk"])
            gtk = getattr(gtk_mod, "Gtk", None)
            gdk = getattr(gtk_mod, "Gdk", None)
            if gtk is not None and gdk is not None and hasattr(gtk, "Clipboard"):
                cb = gtk.Clipboard.get(gdk.SELECTION_CLIPBOARD)
                if cb is not None:
                    val = cb.wait_for_text()
                    return "" if val is None else str(val)
        except Exception:
            pass

    # 3. Platform clipboard commands (shell=False, bounded timeout).
    cmds: list[list[str]] = []
    if sys.platform.startswith("linux"):
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            cmds.append(["wl-paste", "--no-newline"])
        if os.environ.get("DISPLAY"):
            if shutil.which("xclip"):
                cmds.append(["xclip", "-selection", "clipboard", "-o"])
            if shutil.which("xsel"):
                cmds.append(["xsel", "--clipboard", "--output"])
    elif sys.platform == "darwin" and shutil.which("pbpaste"):
        cmds.append(["pbpaste"])

    for argv in cmds:
        try:
            res = subprocess.run(
                argv, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=2.0, check=False
            )
            if res.returncode == 0:
                return res.stdout
        except Exception:
            continue

    # 4. Stdlib tkinter fallback when a display is present.
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return None
    try:
        import tkinter as tk

        root = tk.Tk()
        try:
            root.withdraw()
            return str(root.clipboard_get())
        finally:
            try:
                root.destroy()
            except Exception:
                pass
    except Exception:
        return None


def _write_clipboard_text(text: str) -> bool:
    """Best-effort clipboard write without importing heavy GUI toolkits eagerly."""
    # 1. Reuse an already-running Qt GUI application if present.
    for pkg in ("PyQt6", "PySide6", "PyQt5"):
        if pkg in sys.modules:
            try:
                gui_mod = __import__(f"{pkg}.QtGui", fromlist=["QGuiApplication"])
                app = gui_mod.QGuiApplication.instance()
                if app is not None:
                    cb = app.clipboard()
                    if cb is not None:
                        cb.setText(text)
                        return True
            except Exception:
                pass

    # 2. Reuse an already-loaded GTK clipboard if present.
    if "gi" in sys.modules or "gi.repository.Gtk" in sys.modules:
        try:
            gtk_mod = __import__("gi.repository", fromlist=["Gtk", "Gdk"])
            gtk = getattr(gtk_mod, "Gtk", None)
            gdk = getattr(gtk_mod, "Gdk", None)
            if gtk is not None and gdk is not None and hasattr(gtk, "Clipboard"):
                cb = gtk.Clipboard.get(gdk.SELECTION_CLIPBOARD)
                if cb is not None:
                    cb.set_text(text, -1)
                    if hasattr(cb, "store"):
                        cb.store()
                    return True
        except Exception:
            pass

    # 3. Platform clipboard commands (shell=False, bounded timeout).
    cmds: list[list[str]] = []
    if sys.platform.startswith("linux"):
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            cmds.append(["wl-copy"])
        if os.environ.get("DISPLAY"):
            if shutil.which("xclip"):
                cmds.append(["xclip", "-selection", "clipboard", "-i"])
            if shutil.which("xsel"):
                cmds.append(["xsel", "--clipboard", "--input"])
    elif sys.platform == "darwin" and shutil.which("pbcopy"):
        cmds.append(["pbcopy"])

    for argv in cmds:
        try:
            res = subprocess.run(
                argv, input=text, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=2.0, check=False
            )
            if res.returncode == 0:
                return True
        except Exception:
            continue

    # 4. Stdlib tkinter fallback when a display is present.
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return False
    try:
        import tkinter as tk

        root = tk.Tk()
        try:
            root.withdraw()
            root.clipboard_clear()
            root.clipboard_append(text)
            root.update()
            return True
        finally:
            try:
                root.destroy()
            except Exception:
                pass
    except Exception:
        return False


class DesktopBridge:
    """The JS-visible API, exposed to the page as ``window.pywebview.api``."""

    def __init__(self, base_url: str = "", debug: bool = False) -> None:
        self.base_url = (base_url or "http://127.0.0.1/").rstrip("/")
        self._debug = bool(debug)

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
        """Open a secondary window for `view` ("agent" | "diff" | "trace") on
        the same loopback server URL, requested as ``?view=<view>&popout=1``.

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
                    pop = webview.create_window(
                        title, url, text_select=True, zoomable=True)
                    is_debug = self._debug or bool(
                        getattr(getattr(webview, "_state", None), "get",
                                lambda *_: False)("debug")
                    )
                    if sys.platform == "win32" and not is_debug:
                        _enable_windows_context_menu(pop)
                    elif sys.platform.startswith("linux") and not is_debug:
                        _enable_linux_context_menu(pop)
                    _wire_desktop_taskbar_icon(pop, _desktop_icon_path())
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

    def clipboard_read(self) -> dict:
        """Optional clipboard read fallback; never raises when unavailable."""
        try:
            text = _read_clipboard_text()
            if text is not None:
                return {"ok": True, "text": text}
        except Exception:
            pass
        return {"ok": False, "text": "", "detail": "clipboard unavailable"}

    def clipboard_write(self, text: str) -> dict:
        """Optional clipboard write fallback; never raises when unavailable."""
        payload = "" if text is None else str(text)
        try:
            if _write_clipboard_text(payload):
                return {"ok": True}
        except Exception:
            pass
        return {"ok": False, "detail": "clipboard unavailable"}


_QT_EDIT_ACTION_NAMES = ("Cut", "Copy", "Paste", "SelectAll")
_GTK_EDIT_ACTION_NAMES = (
    "CUT",
    "COPY",
    "PASTE",
    "PASTE_AS_PLAIN_TEXT",
    "DELETE",
    "SELECT_ALL",
)


def _find_platform_browser_instance(window: Any, module_name: str) -> Any:
    """Look up pywebview's ``BrowserView.instances[window.uid]`` without
    triggering eager imports unless the platform module is already loaded or
    matches the current OS."""
    uid = getattr(window, "uid", None)
    if uid is None:
        return None
    try:
        mod = sys.modules.get(module_name)
        if mod is None:
            if module_name.endswith(".winforms") and sys.platform == "win32":
                mod = __import__(module_name, fromlist=["BrowserView"])
            elif (
                module_name.endswith((".gtk", ".qt"))
                and sys.platform.startswith("linux")
            ):
                mod = __import__(module_name, fromlist=["BrowserView"])
        if mod is not None:
            instances = getattr(
                getattr(mod, "BrowserView", None), "instances", None
            )
            if isinstance(instances, dict):
                return instances.get(uid)
    except Exception:
        return None
    return None


def _find_qt_view(window: Any) -> Any:
    browser = _find_platform_browser_instance(window, "webview.platforms.qt")
    native = getattr(window, "native", None)
    # In pywebview/platforms/qt.py, `window.native` is `BrowserView` (a
    # QMainWindow, which also implements setContextMenuPolicy), while the
    # actual QWebEngineView lives at `browser.webview` / `native.webview`.
    # Always prefer `.webview` / `.view` before falling back to `native`.
    for candidate in (
        getattr(browser, "webview", None),
        getattr(native, "webview", None),
        getattr(window, "webview", None),
        getattr(native, "view", None),
        getattr(window, "view", None),
        native,
        window,
    ):
        if candidate is not None and callable(
            getattr(candidate, "setContextMenuPolicy", None)
        ):
            return candidate
    return None


def _resolve_qt_classes(view: Any) -> tuple[Any, Any, Any]:
    mod_name = (getattr(type(view), "__module__", "") or "").split(".")[0]
    candidates = (
        (mod_name, "qtpy")
        if mod_name in ("PyQt6", "PySide6", "PyQt5", "qtpy")
        else ("qtpy", "PyQt6", "PySide6", "PyQt5")
    )
    for pkg in candidates:
        if pkg not in sys.modules and not _find_spec(pkg):
            continue
        try:
            qt_core = __import__(f"{pkg}.QtCore", fromlist=["Qt"])
            qt_widgets = __import__(f"{pkg}.QtWidgets", fromlist=["QMenu"])
            qt_web = None
            for sub in ("QtWebEngineCore", "QtWebEngineWidgets"):
                try:
                    qt_web = __import__(f"{pkg}.{sub}", fromlist=["QWebEnginePage"])
                    if getattr(qt_web, "QWebEnginePage", None) is not None:
                        break
                except Exception:
                    qt_web = None
            page_cls = getattr(qt_web, "QWebEnginePage", None) if qt_web else None
            return qt_core.Qt, qt_widgets.QMenu, page_cls
        except Exception:
            continue
    return None, None, None


def _enable_qt_context_menu(view: Any) -> bool:
    qt_cls, qmenu_cls, page_cls = _resolve_qt_classes(view)
    if qt_cls is not None:
        policy_enum = getattr(qt_cls, "ContextMenuPolicy", qt_cls)
        custom_policy = getattr(policy_enum, "CustomContextMenu", 3)
    else:
        custom_policy = getattr(view, "CustomContextMenu", 3)

    view.setContextMenuPolicy(custom_policy)

    if getattr(view, "_pedacito_qt_ctx_connected", False):
        return True

    signal = getattr(view, "customContextMenuRequested", None)
    if signal is not None and callable(getattr(signal, "connect", None)):

        def _on_qt_context_menu(pos: Any = None) -> list[Any]:
            page = (
                view.page()
                if callable(getattr(view, "page", None))
                else getattr(view, "page", None)
            )
            web_action = (
                getattr(page_cls, "WebAction", page_cls)
                if page_cls is not None
                else None
            )
            actions: list[Any] = []
            if page is not None and callable(getattr(page, "action", None)):
                for name in _QT_EDIT_ACTION_NAMES:
                    act_id = (
                        getattr(web_action, name, None)
                        if web_action is not None
                        else name
                    )
                    if act_id is None:
                        act_id = name
                    try:
                        act = page.action(act_id)
                    except Exception:
                        act = None
                    if act is not None:
                        actions.append(act)

            if qmenu_cls is not None:
                menu = qmenu_cls(view)
                for idx, act in enumerate(actions):
                    if idx == 3 and hasattr(menu, "addSeparator"):
                        menu.addSeparator()
                    menu.addAction(act)
                global_pos = (
                    view.mapToGlobal(pos)
                    if callable(getattr(view, "mapToGlobal", None))
                    else pos
                )
                exec_fn = getattr(menu, "exec", None) or getattr(menu, "exec_", None)
                if callable(exec_fn):
                    exec_fn(global_pos)
            elif callable(getattr(view, "show_context_menu", None)):
                view.show_context_menu(actions, pos)
            return actions

        signal.connect(_on_qt_context_menu)
        # Keep a reference on the view in case a signal wrapper uses weakrefs.
        try:
            view._pedacito_context_menu_cb = _on_qt_context_menu
            view._pedacito_qt_ctx_connected = True
        except Exception:
            pass
    return True


def _is_webkit_widget(obj: Any) -> bool:
    if obj is None or not callable(getattr(obj, "connect", None)):
        return False
    mod = getattr(type(obj), "__module__", "") or ""
    name = getattr(type(obj), "__name__", "") or ""
    return "WebKit" in mod or "WebKit" in name


def _walk_gtk_children_for_webkit(root: Any, *, max_depth: int = 8) -> Any:
    """Walk a GTK container hierarchy (Gtk.ApplicationWindow -> ScrolledWindow
    -> WebKit2.WebView) to locate the embedded WebKit WebView widget."""
    if root is None:
        return None
    queue: list[tuple[Any, int]] = [(root, 0)]
    seen: set[int] = set()
    while queue:
        node, depth = queue.pop(0)
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        if _is_webkit_widget(node):
            return node
        if depth >= max_depth:
            continue
        children: list[Any] = []
        get_children = getattr(node, "get_children", None)
        if callable(get_children):
            try:
                children.extend(get_children() or ())
            except Exception:
                pass
        get_child = getattr(node, "get_child", None)
        if callable(get_child):
            try:
                child = get_child()
                if child is not None:
                    children.append(child)
            except Exception:
                pass
        for child in children:
            if child is not None and id(child) not in seen:
                queue.append((child, depth + 1))
    return None


def _find_gtk_webview(window: Any) -> Any:
    # In pywebview/platforms/gtk.py, `window.native` is the
    # `Gtk.ApplicationWindow` (which has no `.webview` attribute), while the
    # `WebKit2.WebView` lives on `BrowserView.instances[window.uid].webview`
    # and inside `window.native`'s child `Gtk.ScrolledWindow`.
    browser = _find_platform_browser_instance(window, "webview.platforms.gtk")
    native = getattr(window, "native", None)
    for candidate in (
        getattr(browser, "webview", None),
        getattr(native, "webview", None),
        getattr(window, "webview", None),
    ):
        if candidate is not None and callable(getattr(candidate, "connect", None)):
            return candidate
    for container in (native, window):
        found = _walk_gtk_children_for_webkit(container)
        if found is not None:
            return found
    return None


def _disconnect_gtk_context_menu_blockers(webkit_view: Any) -> None:
    if "gi" in sys.modules or _find_spec("gi"):
        try:
            gi_repo = __import__("gi.repository", fromlist=["GObject"])
            gobject = getattr(gi_repo, "GObject", None)
            if gobject is not None:
                gtype = getattr(webkit_view, "__gtype__", None) or type(webkit_view)
                sig_id = gobject.signal_lookup("context-menu", gtype)
                if not sig_id and gtype is not type(webkit_view):
                    sig_id = gobject.signal_lookup("context-menu", type(webkit_view))
                if sig_id:
                    mask = gobject.SignalMatchType.ID
                    # Prefer disconnecting via signal_handler_find loop; some
                    # PyGObject builds expect `0` rather than `None` for C
                    # gpointer args so try both cleanly.
                    for ptr_null in (None, 0):
                        try:
                            while True:
                                hid = gobject.signal_handler_find(
                                    webkit_view,
                                    mask,
                                    sig_id,
                                    0,
                                    None,
                                    ptr_null,
                                    ptr_null,
                                )
                                if not hid:
                                    break
                                gobject.signal_handler_disconnect(webkit_view, hid)
                            return
                        except TypeError:
                            continue
                    # Secondary GObject path: disconnect all matching handlers
                    # in a single call.
                    disc_matched = getattr(
                        gobject, "signal_handlers_disconnect_matched", None
                    )
                    if callable(disc_matched):
                        for ptr_null in (None, 0):
                            try:
                                disc_matched(
                                    webkit_view,
                                    mask,
                                    sig_id,
                                    0,
                                    None,
                                    ptr_null,
                                    ptr_null,
                                )
                                return
                            except TypeError:
                                continue
                    return
        except Exception:
            pass

    # Fallback for test doubles that expose disconnect helpers.
    if callable(getattr(webkit_view, "disconnect_context_menu", None)):
        webkit_view.disconnect_context_menu()
        return
    for attr in ("handlers", "signal_handlers", "_handlers"):
        mapping = getattr(webkit_view, attr, None)
        if isinstance(mapping, dict) and "context-menu" in mapping:
            existing = list(mapping.get("context-menu") or [])
            disconnect = getattr(webkit_view, "disconnect", None)
            if callable(disconnect):
                for entry in existing:
                    hid = entry[0] if isinstance(entry, tuple) else entry
                    try:
                        disconnect(hid)
                    except Exception:
                        pass
            if isinstance(mapping.get("context-menu"), list):
                mapping["context-menu"].clear()
            return


def _resolve_gtk_webkit_action_enum(webkit_view: Any) -> Any:
    """Resolve ``WebKit2.ContextMenuAction`` (or WebKit 6 ``WebKit.ContextMenuAction``)
    without triggering a ``gi.require_version`` mismatch."""
    mod_name = getattr(type(webkit_view), "__module__", "") or ""
    if mod_name:
        mod = sys.modules.get(mod_name)
        action_enum = getattr(mod, "ContextMenuAction", None)
        if action_enum is not None:
            return action_enum
    for candidate in ("gi.repository.WebKit2", "gi.repository.WebKit"):
        mod = sys.modules.get(candidate)
        action_enum = getattr(mod, "ContextMenuAction", None)
        if action_enum is not None:
            return action_enum
    if "gi" in sys.modules or _find_spec("gi"):
        for attr in ("WebKit2", "WebKit"):
            try:
                gi_repo = __import__("gi.repository", fromlist=[attr])
                wk = getattr(gi_repo, attr, None)
                action_enum = getattr(wk, "ContextMenuAction", None)
                if action_enum is not None:
                    return action_enum
            except Exception:
                continue
    return None


def _enable_gtk_context_menu(webkit_view: Any) -> bool:
    if getattr(webkit_view, "_pedacito_gtk_ctx_enabled", False):
        return True
    _disconnect_gtk_context_menu_blockers(webkit_view)

    allowed_actions: set[Any] = set()
    inspect_action: Any = None
    action_enum = _resolve_gtk_webkit_action_enum(webkit_view)
    if action_enum is not None:
        for name in _GTK_EDIT_ACTION_NAMES:
            val = getattr(action_enum, name, None)
            if val is not None:
                allowed_actions.add(val)
        inspect_action = getattr(action_enum, "INSPECT_ELEMENT", None)

    def _on_gtk_context_menu(web_view: Any, context_menu: Any, *args: Any) -> bool:
        if context_menu is None:
            return True
        get_items = getattr(context_menu, "get_items", None)
        remove_item = getattr(context_menu, "remove", None)
        if not callable(get_items):
            return False
        items = list(get_items() or ())
        for item in items:
            stock = (
                item.get_stock_action()
                if callable(getattr(item, "get_stock_action", None))
                else getattr(item, "action", None)
            )
            if allowed_actions:
                keep = stock in allowed_actions and stock != inspect_action
            else:
                label = str(getattr(stock, "name", stock) or "").upper()
                keep = (
                    "INSPECT" not in label
                    and "DEVTOOLS" not in label
                    and any(
                        tok in label
                        for tok in (
                            "CUT",
                            "COPY",
                            "PASTE",
                            "DELETE",
                            "SELECT_ALL",
                            "SELECTALL",
                        )
                    )
                )
            if not keep and callable(remove_item):
                remove_item(item)
        remaining = list(get_items() or ())
        return len(remaining) == 0

    webkit_view.connect("context-menu", _on_gtk_context_menu)
    try:
        webkit_view._pedacito_context_menu_cb = _on_gtk_context_menu
        webkit_view._pedacito_gtk_ctx_enabled = True
    except Exception:
        pass
    return True


def _enable_linux_context_menu(window: Any) -> bool:
    """Enable Cut/Copy/Paste/Select All on Linux Qt/GTK WebViews while keeping
    DevTools (Inspect Element) suppressed.

    Because pywebview creates the native GTK/Qt ``BrowserView`` asynchronously
    during ``webview.start()`` (after pre-start setup and often after
    ``_on_started`` begins), this applies immediately when the view already
    exists and hooks ``before_show``, ``shown``, ``before_load``, and
    ``loaded`` so the blocker is stripped right after ``BrowserView.__init__``
    finishes on the GUI main thread. Returns True when configured."""
    if window is None:
        return False
    try:

        def _apply_now(*_args: Any, **_kwargs: Any) -> bool:
            try:
                qt_view = _find_qt_view(window)
                if qt_view is not None:
                    return _enable_qt_context_menu(qt_view)
                gtk_view = _find_gtk_webview(window)
                if gtk_view is not None:
                    return _enable_gtk_context_menu(gtk_view)
            except Exception:
                return False
            return False

        configured = _apply_now()

        def _on_linux_event(*_args: Any, **_kwargs: Any) -> None:
            _apply_now()

        try:
            refs = getattr(window, "_pedacito_linux_context_menu_cbs", None)
            if not isinstance(refs, list):
                refs = []
                window._pedacito_linux_context_menu_cbs = refs
            if _on_linux_event not in refs:
                refs.append(_on_linux_event)
        except Exception:
            pass

        events = getattr(window, "events", None)
        if events is not None:
            for ev_name, flag_name in (
                ("before_show", "_pedacito_linux_ctx_bshow_bound"),
                ("shown", "_pedacito_linux_ctx_shown_bound"),
                ("before_load", "_pedacito_linux_ctx_bload_bound"),
                ("loaded", "_pedacito_linux_ctx_loaded_bound"),
            ):
                try:
                    if getattr(window, flag_name, False):
                        continue
                    ev = getattr(events, ev_name, None)
                    if ev is None:
                        continue
                    attached = False
                    try:
                        ev += _on_linux_event
                        attached = True
                    except Exception:
                        connect = getattr(ev, "connect", None)
                        if callable(connect):
                            connect(_on_linux_event)
                            attached = True
                    if attached:
                        configured = True
                        try:
                            setattr(window, flag_name, True)
                        except Exception:
                            pass
                except Exception:
                    pass

        return configured
    except Exception:
        return False


def _enable_macos_context_menu(window: Any) -> bool:
    """Record macOS WKWebView context-menu parity.

    WKWebView ships a native Cut/Copy/Paste/Select All context menu and
    pywebview does not suppress it on macOS, so there is nothing to re-enable;
    DevTools is likewise unreachable through WKWebView's default menu. Returns
    True to record that the parity step was applied.
    """
    if window is None:
        return False
    try:
        window._pedacito_macos_ctx_enabled = True
    except Exception:
        pass
    return True


def _find_windows_webview2(window: Any) -> Any:
    """Locate the WinForms EdgeChromium WebView2 control for `window`, or None."""
    if window is None:
        return None
    form = None
    try:
        uid = getattr(window, "uid", None)
        winforms_mod = sys.modules.get("webview.platforms.winforms")
        if winforms_mod is None and sys.platform == "win32":
            try:
                import webview.platforms.winforms as winforms_mod
            except Exception:
                winforms_mod = None
        if winforms_mod is not None:
            instances = getattr(
                getattr(winforms_mod, "BrowserView", None), "instances", None
            )
            if isinstance(instances, dict):
                form = instances.get(uid)
    except Exception:
        form = None

    for container in (
        form,
        getattr(window, "native", None),
        getattr(window, "gui", None),
        window,
    ):
        if container is None:
            continue
        try:
            browser = getattr(container, "browser", None)
            for candidate in (
                getattr(browser, "webview", None),
                getattr(container, "webview", None),
            ):
                if candidate is not None:
                    return candidate
            if (
                hasattr(container, "CoreWebView2")
                or hasattr(container, "CoreWebView2InitializationCompleted")
            ):
                return container
        except Exception:
            continue
    return None


def _apply_webview2_context_menu(
    wv2_control: Any, *, reload_if_needed: bool = False
) -> bool:
    """Enable native right-click Cut/Copy/Paste/Select All on WebView2 while
    keeping DevTools suppressed. Dispatches onto the WinForms UI thread when
    ``InvokeRequired`` is True.

    In Microsoft WebView2, ``AreDefaultContextMenusEnabled`` changes made
    after ``NavigationStarting`` do not take effect until the next top-level
    navigation. When ``reload_if_needed=True`` (used only as a late fallback on
    ``loaded``) and the setting was still ``False``, triggers a one-shot
    ``CoreWebView2.Reload()`` so the active page picks up the enabled menu.
    Returns True when applied, False otherwise."""
    if wv2_control is None:
        return False
    try:
        applied = [False]

        def _apply() -> bool:
            core = getattr(wv2_control, "CoreWebView2", None)
            settings = getattr(core, "Settings", None)
            if settings is None:
                return False
            was_disabled = (
                getattr(settings, "AreDefaultContextMenusEnabled", None) is False
            )
            settings.AreDefaultContextMenusEnabled = True
            settings.AreBrowserAcceleratorKeysEnabled = True
            settings.AreDevToolsEnabled = False
            if (
                reload_if_needed
                and was_disabled
                and not getattr(wv2_control, "_pedacito_win_ctx_reloaded", False)
            ):
                reload_fn = getattr(core, "Reload", None)
                if callable(reload_fn):
                    try:
                        wv2_control._pedacito_win_ctx_reloaded = True
                    except Exception:
                        pass
                    try:
                        reload_fn()
                    except Exception:
                        pass
            applied[0] = True
            return True

        if getattr(wv2_control, "InvokeRequired", False) and callable(
            getattr(wv2_control, "Invoke", None)
        ):
            action: Any = _apply
            if "clr" in sys.modules:
                try:
                    import System  # type: ignore[import-not-found]

                    action = System.Action(lambda: _apply())
                except Exception:
                    action = _apply
            wv2_control.Invoke(action)
            return applied[0]
        return _apply()
    except Exception:
        return False


def _enable_windows_context_menu(window: Any) -> bool:
    """Restore native Cut/Copy/Paste/Select All on Windows WebView2 while
    keeping DevTools suppressed.

    Because pywebview's ``edgechromium.on_webview_ready`` disables
    ``AreDefaultContextMenusEnabled`` when ``debug=False`` and Microsoft
    WebView2 only applies ``AreDefaultContextMenusEnabled`` changes made
    before or during ``NavigationStarting`` (ignoring changes made only at
    ``loaded`` until the next navigation), this hooks ``before_show`` /
    ``shown`` (where ``window.native`` is first created before
    ``CoreWebView2InitializationCompleted`` fires) to attach both
    ``CoreWebView2InitializationCompleted`` and ``NavigationStarting`` on the
    underlying ``WebView2`` control, plus ``before_load`` and ``loaded`` as
    fallbacks. Never raises.
    """
    if window is None:
        return False
    try:
        configured = False

        def _keep_ref(obj: Any, cb: Any) -> None:
            try:
                refs = getattr(obj, "_pedacito_win_context_menu_cbs", None)
                if not isinstance(refs, list):
                    refs = []
                    obj._pedacito_win_context_menu_cbs = refs
                if cb not in refs:
                    refs.append(cb)
            except Exception:
                pass

        def _reapply(*_args: Any, **_kwargs: Any) -> None:
            try:
                target = _find_windows_webview2(window)
                if target is None and _args:
                    cand = _args[0]
                    if hasattr(cand, "CoreWebView2"):
                        target = cand
                if target is not None:
                    _apply_webview2_context_menu(target, reload_if_needed=False)
            except Exception:
                pass

        def _bind_wv2(target: Any, *, reload_if_needed: bool = False) -> bool:
            if target is None:
                return False
            bound_any = _apply_webview2_context_menu(
                target, reload_if_needed=reload_if_needed
            )
            _keep_ref(window, _reapply)
            for ev_name, flag_name in (
                (
                    "CoreWebView2InitializationCompleted",
                    "_pedacito_win_ctx_init_bound",
                ),
                ("NavigationStarting", "_pedacito_win_ctx_nav_bound"),
            ):
                try:
                    if getattr(target, flag_name, False):
                        continue
                    ev = getattr(target, ev_name, None)
                    if ev is None:
                        continue
                    attached = False
                    try:
                        if ev_name == "CoreWebView2InitializationCompleted":
                            target.CoreWebView2InitializationCompleted += _reapply
                        else:
                            target.NavigationStarting += _reapply
                        attached = True
                    except Exception:
                        connect = getattr(ev, "connect", None)
                        if callable(connect):
                            connect(_reapply)
                            attached = True
                    if attached:
                        bound_any = True
                        try:
                            setattr(target, flag_name, True)
                            _keep_ref(target, _reapply)
                        except Exception:
                            pass
                except Exception:
                    pass
            return bound_any

        def _on_window_ready(*_args: Any, **_kwargs: Any) -> None:
            try:
                _bind_wv2(_find_windows_webview2(window))
            except Exception:
                pass

        def _on_loaded(*_args: Any, **_kwargs: Any) -> None:
            try:
                target = _find_windows_webview2(window)
                if target is not None:
                    _bind_wv2(target, reload_if_needed=True)
            except Exception:
                pass

        _keep_ref(window, _reapply)
        _keep_ref(window, _on_window_ready)
        _keep_ref(window, _on_loaded)

        wv2 = _find_windows_webview2(window)
        if wv2 is not None and _bind_wv2(wv2):
            configured = True

        events = getattr(window, "events", None)
        if events is not None:
            for ev_name, handler, flag_name in (
                ("before_show", _on_window_ready, "_pedacito_win_ctx_bshow_bound"),
                ("shown", _on_window_ready, "_pedacito_win_ctx_shown_bound"),
                ("before_load", _on_window_ready, "_pedacito_win_ctx_bload_bound"),
                ("loaded", _on_loaded, "_pedacito_win_ctx_loaded_bound"),
            ):
                try:
                    if getattr(window, flag_name, False):
                        continue
                    ev = getattr(events, ev_name, None)
                    if ev is None:
                        continue
                    attached = False
                    try:
                        ev += handler
                        attached = True
                    except Exception:
                        connect = getattr(ev, "connect", None)
                        if callable(connect):
                            connect(handler)
                            attached = True
                    if attached:
                        configured = True
                        try:
                            setattr(window, flag_name, True)
                        except Exception:
                            pass
                except Exception:
                    pass

        return configured
    except Exception:
        return False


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


_DESKTOP_APP_ID = "dev.pedacito.gui"


def _desktop_icon_path(platform: str | None = None) -> str | None:
    """Return the OS-appropriate desktop window icon path, or ``None``."""
    try:
        plat = (platform or sys.platform).lower()
        icons_dir = Path(__file__).resolve().parent / "static" / "icons"
        if plat == "win32":
            candidates = ("pedacito.ico", "pedacito.png")
        elif plat == "darwin":
            candidates = ("pedacito.icns", "pedacito.png")
        else:
            candidates = ("pedacito.png",)
        for name in candidates:
            candidate = icons_dir / name
            if candidate.is_file():
                return str(candidate)
    except Exception:
        pass
    return None


def _ensure_linux_desktop_entry(icon_path: str | None) -> Path | None:
    """Write a user-local XDG icon and ``.desktop`` entry for ``_DESKTOP_APP_ID``
    so Wayland compositors (GNOME, KDE, Sway, Hyprland) and X11 docks resolve
    Pedacito's cake icon instead of falling back to the generic Python icon.

    Writes strictly inside ``$XDG_DATA_HOME`` (default ``~/.local/share``).
    Idempotent and never raises.
    """
    if not icon_path:
        return None
    try:
        src = Path(icon_path)
        if not src.is_file():
            return None
        xdg_data = Path(
            os.environ.get("XDG_DATA_HOME")
            or (Path.home() / ".local" / "share")
        )
        icons_dir = xdg_data / "icons" / "hicolor" / "256x256" / "apps"
        apps_dir = xdg_data / "applications"
        icons_dir.mkdir(parents=True, exist_ok=True)
        apps_dir.mkdir(parents=True, exist_ok=True)

        dst_icon = icons_dir / f"{_DESKTOP_APP_ID}.png"
        src_bytes = src.read_bytes()
        if not dst_icon.is_file() or dst_icon.read_bytes() != src_bytes:
            dst_icon.write_bytes(src_bytes)

        desktop_file = apps_dir / f"{_DESKTOP_APP_ID}.desktop"
        entry = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Pedacito\n"
            "Comment=Local-first AI coding harness\n"
            "Exec=pedacito gui\n"
            f"Icon={dst_icon}\n"
            "NoDisplay=true\n"
            "StartupNotify=true\n"
            f"StartupWMClass={_DESKTOP_APP_ID}\n"
        )
        if (
            not desktop_file.is_file()
            or desktop_file.read_text(encoding="utf-8", errors="ignore") != entry
        ):
            desktop_file.write_text(entry, encoding="utf-8")
        return desktop_file
    except Exception:
        return None


def _prepare_desktop_app_identity(
    icon_path: str | None, platform: str | None = None
) -> bool:
    """Configure process-level OS desktop identity BEFORE any native window is
    created so the OS taskbar/dock does not override our icon with Python's.

    - Windows: ``SetCurrentProcessExplicitAppUserModelID`` detaches the taskbar
      button from ``python.exe`` / ``pdc.exe``.
    - Linux: registers user-local XDG icon + ``.desktop`` file and sets
      ``GLib.set_prgname`` / ``GLib.set_application_name`` when ``gi`` is
      available so Wayland ``app_id`` and X11 ``WM_CLASS`` match
      ``dev.pedacito.desktop``.
    - macOS: eagerly applies ``NSApplication.setApplicationIconImage_`` if
      AppKit is already loaded.
    Never raises.
    """
    plat = (platform or sys.platform).lower()
    try:
        if plat == "win32":
            import ctypes

            shell32 = getattr(getattr(ctypes, "windll", None), "shell32", None)
            setter = getattr(
                shell32, "SetCurrentProcessExplicitAppUserModelID", None
            )
            if setter is not None:
                setter.argtypes = [ctypes.c_wchar_p]
                setter.restype = ctypes.c_long
                setter(_DESKTOP_APP_ID)
                return True
            return False

        if plat.startswith("linux"):
            ok = _ensure_linux_desktop_entry(icon_path) is not None
            if "gi" in sys.modules or _find_spec("gi"):
                try:
                    gi_repo = __import__("gi.repository", fromlist=["GLib"])
                    glib = getattr(gi_repo, "GLib", None)
                    if glib is not None:
                        if callable(getattr(glib, "set_prgname", None)):
                            glib.set_prgname(_DESKTOP_APP_ID)
                            ok = True
                        if callable(getattr(glib, "set_application_name", None)):
                            glib.set_application_name("Pedacito")
                except Exception:
                    pass
            return ok

        if plat == "darwin" and icon_path and "AppKit" in sys.modules:
            return _apply_macos_dock_icon(None, icon_path)
    except Exception:
        return False
    return False


def _extract_win32_hwnd(form: Any) -> int:
    """Return an integer Win32 HWND from a WinForms Form, or 0."""
    if form is None:
        return 0
    handle = getattr(form, "Handle", None)
    if handle is None:
        return 0
    for meth in ("ToInt64", "ToInt32"):
        fn = getattr(handle, meth, None)
        if callable(fn):
            try:
                val = int(fn())
                if val:
                    return val
            except Exception:
                pass
    try:
        return int(handle)
    except Exception:
        return 0


def _apply_windows_taskbar_icon(window: Any, icon_path: str | None) -> bool:
    """Force Windows titlebar, high-DPI taskbar, and Alt+Tab icons via Win32
    ``LoadImageW`` + ``WM_SETICON`` (``ICON_BIG`` & ``ICON_SMALL``) +
    ``SetClassLongPtrW`` (``GCLP_HICON`` & ``GCLP_HICONSM``). Never raises."""
    if window is None or not icon_path:
        return False
    try:
        form = _find_platform_browser_instance(
            window, "webview.platforms.winforms"
        ) or getattr(window, "native", None)
        hwnd = _extract_win32_hwnd(form)
        if not hwnd:
            return False

        import ctypes

        user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
        if user32 is None:
            return False

        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        LR_DEFAULTSIZE = 0x0040
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        SM_CXICON = 11
        SM_CYICON = 12
        SM_CXSMICON = 49
        SM_CYSMICON = 50
        GCLP_HICON = -14
        GCLP_HICONSM = -34

        load_image = user32.LoadImageW
        load_image.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        load_image.restype = ctypes.c_void_p

        send_msg = user32.SendMessageW
        send_msg.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        send_msg.restype = ctypes.c_ssize_t

        get_metric = getattr(user32, "GetSystemMetrics", None)
        cx_big = int(get_metric(SM_CXICON)) if callable(get_metric) else 0
        cy_big = int(get_metric(SM_CYICON)) if callable(get_metric) else 0
        cx_sm = int(get_metric(SM_CXSMICON)) if callable(get_metric) else 0
        cy_sm = int(get_metric(SM_CYSMICON)) if callable(get_metric) else 0

        big_flags = LR_LOADFROMFILE | (0 if (cx_big and cy_big) else LR_DEFAULTSIZE)
        sm_flags = LR_LOADFROMFILE | (0 if (cx_sm and cy_sm) else LR_DEFAULTSIZE)
        hicon_big = load_image(
            None, icon_path, IMAGE_ICON, cx_big or 0, cy_big or 0, big_flags
        )
        hicon_small = load_image(
            None, icon_path, IMAGE_ICON, cx_sm or 0, cy_sm or 0, sm_flags
        )
        if not hicon_big and not hicon_small:
            return False

        # Keep handles alive on the window so Windows can draw them until close.
        try:
            window._pedacito_win_hicons = (hicon_big, hicon_small)
        except Exception:
            pass

        set_class_long = getattr(user32, "SetClassLongPtrW", None) or getattr(
            user32, "SetClassLongW", None
        )
        if set_class_long is not None:
            set_class_long.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_ssize_t,
            ]
            set_class_long.restype = ctypes.c_ssize_t

        if hicon_big:
            send_msg(hwnd, WM_SETICON, ICON_BIG, int(hicon_big))
            if set_class_long is not None:
                set_class_long(hwnd, GCLP_HICON, int(hicon_big))
        if hicon_small:
            send_msg(hwnd, WM_SETICON, ICON_SMALL, int(hicon_small))
            if set_class_long is not None:
                set_class_long(hwnd, GCLP_HICONSM, int(hicon_small))
        return True
    except Exception:
        return False


def _apply_macos_dock_icon(window: Any, icon_path: str | None) -> bool:
    """Force the macOS Dock icon via AppKit ``NSApplication.setApplicationIconImage_``
    and ``dockTile().display()`` so running under Python/CLI does not show the
    default Python rocket icon. Never raises."""
    if not icon_path:
        return False
    try:
        appkit = sys.modules.get("AppKit")
        if appkit is None:
            appkit = __import__("AppKit")
        ns_app_cls = getattr(appkit, "NSApplication", None)
        ns_img_cls = getattr(appkit, "NSImage", None)
        if ns_app_cls is None or ns_img_cls is None:
            return False
        app = ns_app_cls.sharedApplication()
        if app is None:
            return False
        if callable(getattr(app, "setActivationPolicy_", None)):
            regular = getattr(appkit, "NSApplicationActivationPolicyRegular", 0)
            try:
                app.setActivationPolicy_(regular)
            except Exception:
                pass
        alloc = ns_img_cls.alloc()
        ns_image = None
        if callable(getattr(alloc, "initWithContentsOfFile_", None)):
            ns_image = alloc.initWithContentsOfFile_(icon_path)
        elif callable(getattr(alloc, "initByReferencingFile_", None)):
            ns_image = alloc.initByReferencingFile_(icon_path)
        if ns_image is None:
            return False
        app.setApplicationIconImage_(ns_image)
        dock = app.dockTile() if callable(getattr(app, "dockTile", None)) else None
        if dock is not None and callable(getattr(dock, "display", None)):
            dock.display()
        if window is not None:
            try:
                window._pedacito_macos_icon = ns_image
            except Exception:
                pass
        return True
    except Exception:
        return False


def _apply_linux_taskbar_icon(window: Any, icon_path: str | None) -> bool:
    """Force the Linux taskbar/dock icon on both Wayland and X11 for Qt and
    GTK backends (setting desktop file name / prgname / WM_CLASS / window icon
    and user-local XDG ``.desktop`` entry). Never raises."""
    if window is None or not icon_path:
        return False
    applied = False
    try:
        _ensure_linux_desktop_entry(icon_path)

        # Qt backend (Wayland desktopFileName + app-wide & window QIcon)
        qt_browser = _find_platform_browser_instance(
            window, "webview.platforms.qt"
        )
        native = getattr(window, "native", None)
        qt_win = qt_browser or (
            native if callable(getattr(native, "setWindowIcon", None)) else None
        )
        if qt_win is not None:
            qapp = None
            qicon = None
            for pkg in ("qtpy", "PyQt6", "PySide6", "PyQt5"):
                if pkg not in sys.modules and not _find_spec(pkg):
                    continue
                try:
                    qt_widgets = __import__(
                        f"{pkg}.QtWidgets", fromlist=["QApplication"]
                    )
                    qt_gui = __import__(f"{pkg}.QtGui", fromlist=["QIcon"])
                    qapp_cls = getattr(qt_widgets, "QApplication", None)
                    qicon_cls = getattr(qt_gui, "QIcon", None)
                    if qapp_cls is not None and callable(
                        getattr(qapp_cls, "instance", None)
                    ):
                        qapp = qapp_cls.instance()
                    if qicon_cls is not None:
                        qicon = qicon_cls(icon_path)
                    if qapp is not None or qicon is not None:
                        break
                except Exception:
                    continue
            if qapp is not None:
                for meth, val in (
                    ("setDesktopFileName", _DESKTOP_APP_ID),
                    ("setApplicationName", "Pedacito"),
                    ("setApplicationDisplayName", "Pedacito"),
                ):
                    fn = getattr(qapp, meth, None)
                    if callable(fn):
                        try:
                            fn(val)
                            applied = True
                        except Exception:
                            pass
                if qicon is not None and callable(
                    getattr(qapp, "setWindowIcon", None)
                ):
                    try:
                        qapp.setWindowIcon(qicon)
                        applied = True
                    except Exception:
                        pass
            if qicon is not None and callable(
                getattr(qt_win, "setWindowIcon", None)
            ):
                try:
                    qt_win.setWindowIcon(qicon)
                    applied = True
                except Exception:
                    pass
            elif callable(getattr(qt_win, "setWindowIcon", None)):
                try:
                    qt_win.setWindowIcon(icon_path)
                    applied = True
                except Exception:
                    pass

        # GTK backend (Wayland prgname -> dev.pedacito.desktop + X11 icon/wmclass)
        gtk_browser = _find_platform_browser_instance(
            window, "webview.platforms.gtk"
        )
        gtk_win = getattr(gtk_browser, "window", None) or (
            native
            if callable(getattr(native, "set_icon_from_file", None))
            else None
        )
        if gtk_win is not None:
            if "gi" in sys.modules or _find_spec("gi"):
                try:
                    gi_repo = __import__(
                        "gi.repository", fromlist=["GLib", "Gtk"]
                    )
                    glib = getattr(gi_repo, "GLib", None)
                    if glib is not None:
                        if callable(getattr(glib, "set_prgname", None)):
                            glib.set_prgname(_DESKTOP_APP_ID)
                            applied = True
                        if callable(getattr(glib, "set_application_name", None)):
                            glib.set_application_name("Pedacito")
                    gtk_mod = getattr(gi_repo, "Gtk", None)
                    gtk_win_cls = getattr(gtk_mod, "Window", None)
                    set_def = getattr(
                        gtk_win_cls, "set_default_icon_from_file", None
                    )
                    if callable(set_def):
                        set_def(icon_path)
                        applied = True
                except Exception:
                    pass
            if callable(getattr(gtk_win, "set_wmclass", None)):
                try:
                    gtk_win.set_wmclass(_DESKTOP_APP_ID, "Pedacito")
                    applied = True
                except Exception:
                    pass
            for meth in ("set_default_icon_from_file", "set_icon_from_file"):
                fn = getattr(gtk_win, meth, None)
                if callable(fn):
                    try:
                        fn(icon_path)
                        applied = True
                    except Exception:
                        pass
    except Exception:
        return applied
    return applied


def _wire_desktop_taskbar_icon(
    window: Any, icon_path: str | None, platform: str | None = None
) -> bool:
    """Force-apply the OS taskbar/dock icon immediately (if the native window
    already exists) and on ``before_show`` / ``shown`` lifecycle events so it
    always beats the OS's default Python logo. Never raises."""
    if window is None or not icon_path:
        return False
    plat = (platform or sys.platform).lower()
    try:

        def _apply_now(*_args: Any, **_kwargs: Any) -> bool:
            if plat == "win32":
                return _apply_windows_taskbar_icon(window, icon_path)
            if plat == "darwin":
                return _apply_macos_dock_icon(window, icon_path)
            if plat.startswith("linux"):
                return _apply_linux_taskbar_icon(window, icon_path)
            return False

        configured = _apply_now()

        def _on_icon_event(*_args: Any, **_kwargs: Any) -> None:
            _apply_now()

        try:
            refs = getattr(window, "_pedacito_icon_cbs", None)
            if not isinstance(refs, list):
                refs = []
                window._pedacito_icon_cbs = refs
            if _on_icon_event not in refs:
                refs.append(_on_icon_event)
        except Exception:
            pass

        events = getattr(window, "events", None)
        if events is not None:
            for ev_name, flag_name in (
                ("before_show", "_pedacito_icon_bshow_bound"),
                ("shown", "_pedacito_icon_shown_bound"),
            ):
                try:
                    if getattr(window, flag_name, False):
                        continue
                    ev = getattr(events, ev_name, None)
                    if ev is None:
                        continue
                    attached = False
                    try:
                        ev += _on_icon_event
                        attached = True
                    except Exception:
                        connect = getattr(ev, "connect", None)
                        if callable(connect):
                            connect(_on_icon_event)
                            attached = True
                    if attached:
                        configured = True
                        try:
                            setattr(window, flag_name, True)
                        except Exception:
                            pass
                except Exception:
                    pass

        return configured
    except Exception:
        return False


def launch(server, url: str, *, project: str | None = None,
           profile: str | None = None, debug: bool = False) -> str:
    """Run the native desktop shell for the already-bound `server`.

    ``server.serve_forever()`` runs on a daemon thread while ``webview.start``
    runs on the caller's (main) thread, as pywebview requires. When the main
    native window closes, the server is shut down cleanly.

    Returns ``"started"`` when the window opened and closed cleanly, or
    ``"failed"`` when ``webview.start`` raised a WebView init error (the caller
    then falls back to the browser GUI). Never raises.
    """
    global _LAST_LAUNCH_ERROR
    import threading

    _LAST_LAUNCH_ERROR = ""
    icon_path = _desktop_icon_path()
    # Set OS process identity BEFORE creating any native window so Windows
    # Explorer, macOS Dock, and Linux Wayland/X11 do not override our icon
    # with the default Python interpreter logo.
    _prepare_desktop_app_identity(icon_path)
    try:
        import webview  # lazy: only reached after desktop_available() passed

        bridge = DesktopBridge(base_url=url, debug=debug)
        window = webview.create_window(
            "Pedacito", url, js_api=bridge, width=1180, height=820,
            min_size=(720, 480), text_select=True, zoomable=True)
    except Exception as exc:
        _LAST_LAUNCH_ERROR = " ".join(str(exc).splitlines()).strip()
        return "failed"

    _wire_desktop_taskbar_icon(window, icon_path)
    if sys.platform == "win32" and not debug:
        _enable_windows_context_menu(window)
    elif sys.platform.startswith("linux") and not debug:
        _enable_linux_context_menu(window)
    elif sys.platform == "darwin" and not debug:
        _enable_macos_context_menu(window)

    def _on_started(win: Any = None) -> None:
        target = window if win is None else win
        drag_drop_handler(target)
        _wire_desktop_taskbar_icon(target, icon_path)
        if sys.platform.startswith("linux") and not debug:
            _enable_linux_context_menu(target)
        elif sys.platform == "win32" and not debug:
            _enable_windows_context_menu(target)
        elif sys.platform == "darwin" and not debug:
            _enable_macos_context_menu(target)

    # Serve HTTP on a daemon thread so the main thread is free for WebView.
    serve_thread = threading.Thread(
        target=server.serve_forever, name="pedacito-desktop-server",
        daemon=True)
    serve_thread.start()
    try:
        start_kwargs: dict[str, Any] = {"debug": debug}
        if icon_path is not None:
            try:
                import inspect

                params = inspect.signature(webview.start).parameters
                if "icon" in params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD
                    for p in params.values()
                ):
                    start_kwargs["icon"] = icon_path
            except Exception:
                pass
        webview.start(_on_started, window, **start_kwargs)
    except Exception as exc:
        # WebView runtime missing or failed to initialise: stop the HTTP thread
        # but leave the socket bound so the caller can fall back to browser
        # serving on the same server.
        _LAST_LAUNCH_ERROR = " ".join(str(exc).splitlines()).strip()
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
