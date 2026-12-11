"""Optional native desktop shell for `pedacito gui` (WP-8304).

`pedacito[desktop]` ships the pure-Python **PySide6** (QtWebEngine) stack — LGPL
wheels on Windows, macOS and Linux, zero Node.js. `PySide6` is imported LAZILY
inside functions, never at module top level: importing `pedacito`,
`pedacito.cli` and `pedacito.gui.server` must never pull `PySide6` (or the old
`webview`) into `sys.modules`, so the cold-import budget stays green without the
extra installed. Availability probes use ``importlib.util.find_spec`` only.

`launch_desktop(...)` runs the 2-tier launch ladder:

  * **Tier 1** — `pedacito[desktop]` installed: a native `QMainWindow` +
    `QWebEngineView` shell over the loopback HTTP/SSE GUI (a blocking Qt event
    loop on the caller's thread).
  * **Tier 2** — fallback (or an explicit ``--browser``): the default system
    browser tab (`webbrowser.open` in `pedacito.gui.server`).

The shell preserves the legacy API surface for existing callers:
`launch`, `desktop_available`, `preflight_desktop`, `last_launch_error`,
`close_windows`, `DesktopBridge`, `validate_drop_paths` and `drag_drop_handler`.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any

__all__ = [
    "preflight_desktop",
    "desktop_available",
    "last_launch_error",
    "DesktopBridge",
    "launch",
    "launch_desktop",
    "close_windows",
    "drag_drop_handler",
    "validate_drop_paths",
]

# Pop-out views the bridge may open; anything else is refused.
_POPOUT_VIEWS = ("agent", "diff", "trace")

# Right-click edit actions the native context menu exposes; every other
# QtWebEngine action (Inspect Element / View Source / ...) stays suppressed.
_EDIT_ACTION_NAMES = ("Cut", "Copy", "Paste", "SelectAll")

_DESKTOP_APP_ID = "dev.pedacito.gui"

_LAST_LAUNCH_ERROR = ""

# Open native QMainWindow instances (plain Python refs; closed by close_windows).
_WINDOWS: list[Any] = []

# A tiny QObject created on the Qt main thread inside `_run_native_shell`.
# `close_windows()` marshals the close-and-quit onto it via
# `QMetaObject.invokeMethod(..., QueuedConnection)` when called from a worker
# thread, because touching QWidget/QWebEngineView from a non-GUI thread is
# undefined behaviour (it freezes the window and SIGABRTs on close). The bridge
# is ``None`` when no native shell is running, so unit tests with plain mock
# windows fall back to a direct close. `_QT_MAIN_THREAD` is the Python thread
# that created the QApplication and runs ``app.exec()``.
_SHUTDOWN_BRIDGE: Any = None
_QT_MAIN_THREAD: threading.Thread | None = None


_ORIG_FIND_SPEC = importlib.util.find_spec


def _submodule_exists_without_import(module: str) -> bool:
    """Check if dotted `pkg.sub` exists on disk without importing `pkg`."""
    parts = module.split(".")
    spec = importlib.util.find_spec(parts[0])
    if spec is None:
        return False
    locs = list(spec.submodule_search_locations or [])
    if not locs:
        return False
    cur_dirs = [Path(loc) for loc in locs]
    for idx, part in enumerate(parts[1:], start=1):
        is_last = idx == len(parts) - 1
        next_dirs: list[Path] = []
        found = False
        for d in cur_dirs:
            if not d.is_dir():
                continue
            pkg_dir = d / part
            if pkg_dir.is_dir():
                next_dirs.append(pkg_dir)
                if is_last:
                    found = True
            if is_last:
                if (d / f"{part}.py").is_file():
                    found = True
                else:
                    try:
                        for entry in d.iterdir():
                            n = entry.name
                            if n.startswith(part + ".") and n.endswith((".so", ".pyd", ".pyc")):
                                found = True
                                break
                    except OSError:
                        pass
        if is_last:
            return found
        if not next_dirs:
            return False
        cur_dirs = next_dirs
    return False


def _find_spec(module: str) -> bool:
    """True when `module` is importable, without importing it."""
    try:
        # Honor test monkeypatches of importlib.util.find_spec directly.
        if importlib.util.find_spec is not _ORIG_FIND_SPEC:
            return importlib.util.find_spec(module) is not None
        if "." in module and module.split(".", 1)[0] not in sys.modules:
            return _submodule_exists_without_import(module)
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def desktop_available() -> tuple[bool, str]:
    """``(available, reason)`` for the native PySide6 desktop shell."""
    if not _find_spec("PySide6.QtWebEngineWidgets"):
        return False, (
            "PySide6 is not installed; install it with "
            "`pip install \"pedacito[desktop]\"`")
    return True, ""


def preflight_desktop() -> tuple[bool, str]:
    """Honest per-OS preflight for the native PySide6 desktop shell.

    PySide6's QtWebEngine bundles its own Chromium engine on every platform, so
    there is no per-OS WebView runtime to check; only the package must be
    present. Returns ``(available, reason)`` with an actionable reason on
    failure.
    """
    if not _find_spec("PySide6.QtWebEngineWidgets"):
        return False, (
            "PySide6 is not installed; install it with "
            "`pip install \"pedacito[desktop]\"`")
    if sys.platform == "win32":
        return True, "Windows QtWebEngine (PySide6) detected"
    if sys.platform == "darwin":
        return True, "macOS QtWebEngine (PySide6) detected"
    if sys.platform.startswith("linux"):
        return True, "Linux QtWebEngine (PySide6) detected"
    return False, f"no desktop shell is supported on {sys.platform!r}"


def last_launch_error() -> str:
    """Concise single-line error from the most recent ``launch()`` failure."""
    return _LAST_LAUNCH_ERROR


# --- drop-path validation ------------------------------------------------------

def validate_drop_paths(files: Any) -> list[str]:
    """Resolve dropped filesystem paths to their full, canonical form.

    Accepts a list of paths (or a single path string, or a dict/event carrying
    a ``files`` / ``paths`` / ``dataTransfer`` payload). Each entry is
    canonicalised with ``Path(...).expanduser().resolve()`` (collapsing ``..``
    and symlinks), empty entries are dropped, and duplicates collapse to one.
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
    """Drag-and-drop handler: deliver full, validated filesystem paths.

    Kept for the legacy API contract (and any caller that still passes dropped
    files through it); the browser GUI itself reads dropped files in-page.
    """
    return validate_drop_paths(files)


# --- context menu: Cut/Copy/Paste/Select All, DevTools suppressed --------------

def _is_devtools_action(name: Any) -> bool:
    """True for a QtWebEngine action that must never run (Inspect Element, View
    Source, ...). Accepts an enum member or its ``name`` string."""
    text = str(getattr(name, "name", name) or "").lower()
    return "inspect" in text or "viewsource" in text


def _context_menu_parent(view: Any) -> Any:
    """Return the top-level window for `view` so Wayland xdg_popup parenting
    attaches QMenu to the QMainWindow rather than QWebEngineView's child widget."""
    win_fn = getattr(view, "window", None)
    if callable(win_fn):
        try:
            top = win_fn()
            if top is not None:
                return top
        except Exception:
            pass
    return view


def _qt_namespace() -> Any:
    """The ``Qt`` enum namespace from an already-loaded Qt binding, else None."""
    for pkg in ("PySide6", "PyQt6", "PyQt5"):
        core = sys.modules.get(f"{pkg}.QtCore")
        if core is None:
            continue
        qt_ns = getattr(core, "Qt", None)
        if qt_ns is not None:
            return qt_ns
    return None


def _show_edit_menu(view: Any, actions: list[Any], pos: Any = None) -> None:
    """Pop `actions` up as a native menu (QMenu when available, else the view's
    ``show_context_menu`` hook so the logic unit-tests without PySide6)."""
    qmenu_cls = _qt_menu_class()
    if qmenu_cls is not None:
        parent = _context_menu_parent(view)
        menu = qmenu_cls(parent)
        qt_ns = _qt_namespace()
        if qt_ns is not None:
            set_flag = getattr(menu, "setWindowFlag", None)
            popup_flag = getattr(qt_ns, "Popup", None)
            if callable(set_flag) and popup_flag is not None:
                try:
                    set_flag(popup_flag, True)
                except Exception:
                    pass
            set_attr = getattr(menu, "setAttribute", None)
            del_attr = getattr(qt_ns, "WA_DeleteOnClose", None)
            if callable(set_attr) and del_attr is not None:
                try:
                    set_attr(del_attr, True)
                except Exception:
                    pass
        for idx, act in enumerate(actions):
            if idx == 3:
                add_sep = getattr(menu, "addSeparator", None)
                if callable(add_sep):
                    add_sep()
            menu.addAction(act)
        global_pos = (view.mapToGlobal(pos)
                      if pos is not None and callable(getattr(view, "mapToGlobal", None))
                      else pos)
        if global_pos is None:
            for pkg in ("PySide6", "PyQt6", "PyQt5"):
                gui = sys.modules.get(f"{pkg}.QtGui")
                qcursor = getattr(gui, "QCursor", None) if gui is not None else None
                if qcursor is not None and callable(getattr(qcursor, "pos", None)):
                    try:
                        global_pos = qcursor.pos()
                    except Exception:
                        pass
                    break
        exec_fn = getattr(menu, "exec", None) or getattr(menu, "exec_", None)
        if callable(exec_fn):
            exec_fn(global_pos)
    elif callable(getattr(view, "show_context_menu", None)):
        view.show_context_menu(actions, pos)


def _qt_menu_class() -> Any:
    """The QMenu class from an already-loaded Qt binding, else ``None``."""
    for pkg in ("PySide6", "PyQt6", "PyQt5"):
        widgets = sys.modules.get(f"{pkg}.QtWidgets")
        if widgets is None:
            continue
        qmenu = getattr(widgets, "QMenu", None)
        if qmenu is not None:
            return qmenu
    return None


def _enable_native_context_menu(view: Any, *, debug: bool = False) -> bool:
    """Right-click Cut/Copy/Paste/Select All on a QWebEngineView, with every
    DevTools action (Inspect Element / View Source) suppressed.

    Duck-typed so it unit-tests without importing PySide6: `view` needs
    `setContextMenuPolicy`, a `customContextMenuRequested` signal, and `page()`
    returning a page whose `action(<WebAction>)` resolves the edit actions.
    In ``debug`` mode the default menu is left alone so DevTools stays reachable.
    """
    if view is None:
        return False
    if debug:
        return True
    try:
        custom_policy = getattr(view, "CustomContextMenu", 3)
        view.setContextMenuPolicy(custom_policy)
        if getattr(view, "_pedacito_ctx_connected", False):
            return True
        signal = getattr(view, "customContextMenuRequested", None)
        if signal is None or not callable(getattr(signal, "connect", None)):
            return False
        page = (view.page() if callable(getattr(view, "page", None))
                else getattr(view, "page", None))
        if page is None:
            return False
        web_action = (getattr(type(page), "WebAction", None)
                      or getattr(page, "WebAction", None))

        def _on_context_menu(pos: Any = None) -> list[Any]:
            actions: list[Any] = []
            for name in _EDIT_ACTION_NAMES:
                act_id = (getattr(web_action, name, None)
                          if web_action is not None else name)
                try:
                    act = page.action(act_id)
                except Exception:
                    act = None
                if act is not None:
                    actions.append(act)
            _show_edit_menu(view, actions, pos)
            return actions

        signal.connect(_on_context_menu)
        try:
            view._pedacito_ctx_connected = True
            view._pedacito_context_menu_cb = _on_context_menu
        except Exception:
            pass
        return True
    except Exception:
        return False


# --- OS taskbar / dock identity ------------------------------------------------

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
    so Wayland compositors and X11 docks resolve Pedacito's cake icon instead of
    the generic Python icon. Idempotent and never raises."""
    if not icon_path:
        return None
    try:
        src = Path(icon_path)
        if not src.is_file():
            return None
        xdg_data = Path(os.environ.get("XDG_DATA_HOME")
                        or (Path.home() / ".local" / "share"))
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
        if (not desktop_file.is_file()
                or desktop_file.read_text(encoding="utf-8", errors="ignore")
                != entry):
            desktop_file.write_text(entry, encoding="utf-8")
        return desktop_file
    except Exception:
        return None


def _desktop_file_installed(app_id: str) -> bool:
    """True when an ``<app_id>.desktop`` file is visible to the host XDG portal.

    On Linux, ``QApplication.setDesktopFileName`` makes Qt register the app
    with ``org.freedesktop.portal.Desktop``; when no matching ``.desktop`` file
    exists in the XDG application directories the portal logs a ``QDBusError``
    ("App info not found for ..."). Check the user-local location (``~/.local/
    share`` or ``$XDG_DATA_HOME``) and every ``$XDG_DATA_DIRS`` entry (default
    ``/usr/local/share:/usr/share``); a file in any of them satisfies the
    portal.
    """
    filename = f"{app_id}.desktop"
    bases = [Path.home() / ".local" / "share"]
    xdg_home = os.environ.get("XDG_DATA_HOME")
    if xdg_home:
        bases.append(Path(xdg_home))
    raw = os.environ.get("XDG_DATA_DIRS") or os.pathsep.join(("/usr/local/share", "/usr/share"))
    bases.extend(Path(entry) for entry in raw.split(os.pathsep) if entry.strip())
    return any((base / "applications" / filename).is_file() for base in bases)


def _apply_desktop_file_name(app: Any) -> None:
    """Call ``app.setDesktopFileName`` only when the host portal can resolve it.

    On Linux this avoids the XDG portal ``QDBusError`` when no ``.desktop`` file
    is installed. The window icon is applied separately (always), so the
    taskbar/dock identity is unaffected. Never raises.
    """
    setter = getattr(app, "setDesktopFileName", None)
    if not callable(setter):
        return
    if sys.platform.startswith("linux") and not _desktop_file_installed(
            _DESKTOP_APP_ID):
        return
    try:
        setter(_DESKTOP_APP_ID)
    except Exception:
        pass


def _prepare_desktop_app_identity(icon_path: str | None,
                                  platform: str | None = None) -> bool:
    """Configure process-level OS desktop identity BEFORE any native window is
    created so the taskbar/dock does not override our icon with Python's.

    - Windows: ``SetCurrentProcessExplicitAppUserModelID`` detaches the taskbar
      button from ``python.exe`` / ``pdc.exe``.
    - Linux: registers a user-local XDG icon + ``.desktop`` entry.
    - macOS: the Dock icon is applied in the Qt shell via
      ``QApplication.setWindowIcon``, so this is a no-op there.
    Never raises.
    """
    plat = (platform or sys.platform).lower()
    try:
        if plat == "win32":
            import ctypes

            shell32 = getattr(getattr(ctypes, "windll", None), "shell32", None)
            setter = getattr(shell32,
                             "SetCurrentProcessExplicitAppUserModelID", None)
            if setter is not None:
                setter.argtypes = [ctypes.c_wchar_p]
                setter.restype = ctypes.c_long
                setter(_DESKTOP_APP_ID)
                return True
            return False
        if plat.startswith("linux"):
            return _ensure_linux_desktop_entry(icon_path) is not None
    except Exception:
        return False
    return False


# --- clipboard -----------------------------------------------------------------

def _clipboard_for(pkg: str) -> Any:
    """The Qt clipboard for an already-loaded binding, else ``None``."""
    gui = sys.modules.get(f"{pkg}.QtGui")
    if gui is None:
        return None
    try:
        app = gui.QGuiApplication.instance()
        if app is not None:
            return app.clipboard()
    except Exception:
        pass
    return None


def _clipboard_commands() -> list[list[str]]:
    """Platform clipboard command argv lists (``shell=False``)."""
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
    return cmds


def _read_clipboard_text() -> str | None:
    """Best-effort clipboard read without importing heavy GUI toolkits eagerly."""
    for pkg in ("PySide6", "PyQt6", "PyQt5"):
        cb = _clipboard_for(pkg)
        if cb is not None:
            try:
                return str(cb.text() or "")
            except Exception:
                return None
    for argv in _clipboard_commands():
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace",
                                 timeout=2.0, check=False)
            if res.returncode == 0:
                return res.stdout
        except Exception:
            continue
    return None


def _write_clipboard_text(text: str) -> bool:
    """Best-effort clipboard write without importing heavy GUI toolkits eagerly."""
    for pkg in ("PySide6", "PyQt6", "PyQt5"):
        cb = _clipboard_for(pkg)
        if cb is not None:
            try:
                cb.setText(text)
                return True
            except Exception:
                return False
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
            res = subprocess.run(argv, input=text, capture_output=True,
                                 text=True, encoding="utf-8",
                                 errors="replace", timeout=2.0, check=False)
            if res.returncode == 0:
                return True
        except Exception:
            continue
    return False


# --- the bridge and window registry -------------------------------------------

def _desktop_page_class(debug: bool):
    """A ``QWebEnginePage`` subclass that suppresses DevTools when not debugging.

    Imported lazily so this helper is only reached from an actual Qt launch.
    """
    from PySide6.QtWebEngineCore import QWebEnginePage

    class _DesktopPage(QWebEnginePage):
        def triggerAction(self, action, checked=False):  # noqa: N802
            if not debug and _is_devtools_action(action):
                return
            try:
                super().triggerAction(action, checked)
            except Exception:
                pass

    return _DesktopPage


def _install_desktop_page(view: Any, *, debug: bool = False) -> None:
    """Give `view` the DevTools-suppressing page when not in debug mode."""
    if debug:
        return
    try:
        view.setPage(_desktop_page_class(debug)(view))
    except Exception:
        pass


def _ensure_loopback_url(url: str, server: Any = None) -> str:
    """Ensure the desktop shell always loads the HTTP loopback origin rather than
    a file:// or opaque URL that would break static ES-module CORS."""
    raw = str(url or "").strip()
    if raw.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
        return raw
    addr = getattr(server, "server_address", None)
    if isinstance(addr, (tuple, list)) and len(addr) >= 2 and addr[1]:
        return f"http://127.0.0.1:{int(addr[1])}/"
    return raw or "http://127.0.0.1/"


def _configure_web_settings(view: Any) -> None:
    """Configure QWebEngineSettings safely for loopback ES-module loads without
    relaxing file:// access."""
    try:
        settings_fn = getattr(view, "settings", None)
        settings = settings_fn() if callable(settings_fn) else None
        if settings is None:
            page_fn = getattr(view, "page", None)
            page = page_fn() if callable(page_fn) else None
            p_settings = getattr(page, "settings", None) if page is not None else None
            settings = p_settings() if callable(p_settings) else None
        if settings is None:
            return
        web_core = sys.modules.get("PySide6.QtWebEngineCore")
        attr_cls = (getattr(web_core, "QWebEngineSettings", None)
                    if web_core is not None else None)
        web_attr = getattr(attr_cls, "WebAttribute", None) if attr_cls else None
        if web_attr is None:
            return
        setter = getattr(settings, "setAttribute", None)
        if not callable(setter):
            return
        remote_ok = getattr(web_attr, "LocalContentCanAccessRemoteUrls", None)
        if remote_ok is not None:
            setter(remote_ok, True)
        file_ok = getattr(web_attr, "LocalContentCanAccessFileUrls", None)
        if file_ok is not None:
            setter(file_ok, False)
    except Exception:
        pass


def _open_popout(url: str, title: str, *, debug: bool = False) -> bool:
    """Open `url` in a secondary native QWebEngineView window, or False."""
    if not _find_spec("PySide6.QtWebEngineWidgets"):
        return False
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtWidgets import QMainWindow
        from PySide6.QtWebEngineWidgets import QWebEngineView

        _ensure_qapplication()
        win = QMainWindow()
        win.setWindowTitle(title)
        view = QWebEngineView(win)
        win.setCentralWidget(view)
        _install_desktop_page(view, debug=debug)
        _configure_web_settings(view)
        view.setUrl(QUrl(_ensure_loopback_url(url)))
        _enable_native_context_menu(view, debug=debug)
        _WINDOWS.append(win)
        win.resize(1180, 820)
        win.show()
        return True
    except Exception:
        return False


class DesktopBridge:
    """The desktop shell's native-picker/pop-out/clipboard API.

    The browser GUI drives the app over HTTP; this class preserves the legacy
    desktop bridge surface (native file/folder pickers, pop-out windows and
    the clipboard) for existing callers and tests.
    """

    def __init__(self, base_url: str = "", debug: bool = False) -> None:
        self.base_url = (base_url or "http://127.0.0.1/").rstrip("/")
        self._debug = bool(debug)

    def get_capabilities(self) -> dict:
        """The desktop shell's capabilities, reported by the page."""
        return {"desktop": True, "native_pickers": True,
                "drag_drop_paths": True, "popouts": True}

    def pick_folder(self, initial_dir: str = "") -> str | None:
        """Native OS folder dialog; ``None`` when cancelled or unavailable."""
        available, _ = desktop_available()
        if not available:
            return None
        try:
            from PySide6.QtWidgets import QFileDialog

            directory = str(initial_dir or "").strip() or None
            selected = QFileDialog.getExistingDirectory(
                None, "Choose folder", directory or "")
            return str(selected) if selected else None
        except Exception:
            return None

    def pick_files(self, initial_dir: str = "", multiple: bool = True) -> list[str]:
        """Native OS file picker; ``[]`` when cancelled or unavailable."""
        available, _ = desktop_available()
        if not available:
            return []
        try:
            from PySide6.QtWidgets import QFileDialog

            directory = str(initial_dir or "").strip() or None
            if multiple:
                selected, _ = QFileDialog.getOpenFileNames(
                    None, "Choose files", directory or "")
            else:
                selected, _ = QFileDialog.getOpenFileName(
                    None, "Choose file", directory or "")
            return [str(p) for p in (selected or []) if p]
        except Exception:
            return []

    def popout_window(self, view: str, title: str = "") -> dict:
        """Open a secondary window for `view` ("agent" | "diff" | "trace") on
        the same loopback server URL, requested as ``?view=<view>&popout=1``.

        A native secondary QWebEngineView window is attempted when PySide6 is
        running; otherwise (and always as a safe fallback) the URL opens in the
        default browser. Unknown views are refused.
        """
        view = str(view or "").strip().lower()
        if view not in _POPOUT_VIEWS:
            return {"ok": False, "detail": f"unknown pop-out view {view!r}"}
        from urllib.parse import urlencode

        url = f"{self.base_url}/?{urlencode({'view': view, 'popout': '1'})}"
        title = str(title or "").strip() or f"Pedacito · {view}"
        opened_native = _open_popout(url, title, debug=self._debug)
        if not opened_native:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return {"ok": True, "url": url, "view": view, "title": title,
                "native": opened_native}

    def close_app(self) -> dict:
        """Close all native desktop windows for this desktop session."""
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


def _running_qapplication() -> Any:
    """The running ``QApplication`` from an already-imported binding, or None."""
    widgets = sys.modules.get("PySide6.QtWidgets")
    if widgets is None:
        return None
    app_cls = getattr(widgets, "QApplication", None)
    if app_cls is None or not callable(getattr(app_cls, "instance", None)):
        return None
    try:
        return app_cls.instance()
    except Exception:
        return None


def _quit_running_app() -> None:
    """Ask the running Qt event loop to exit (safe to post from any thread)."""
    app = _running_qapplication()
    if app is not None:
        try:
            app.quit()
        except Exception:
            pass


def _stop_window_views(win: Any) -> None:
    """Best-effort ``stop()`` of any QWebEngineView inside `win` (its central
    widget, or a ``.view`` / ``._view`` attribute) so Chromium tears down
    cleanly before the window closes."""
    candidates: list[Any] = []
    central = getattr(win, "centralWidget", None)
    if callable(central):
        try:
            central = central()
        except Exception:
            central = None
    if central is not None:
        candidates.append(central)
    for attr in ("view", "_view"):
        value = getattr(win, attr, None)
        if value is not None:
            candidates.append(value)
    for view in candidates:
        stop = getattr(view, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass


def _close_all_windows_direct(windows: list[Any]) -> int:
    """Close `windows` on the current (Qt main) thread and quit the app.

    This is the only place ``QWidget.close()`` may run. It clears ``_WINDOWS``
    and asks the running event loop to exit; it never raises.
    """
    closed = 0
    for win in windows:
        _stop_window_views(win)
        close_fn = getattr(win, "close", None)
        if callable(close_fn):
            try:
                close_fn()
                closed += 1
            except Exception:
                pass
    _WINDOWS.clear()
    _quit_running_app()
    return closed


def _current_is_qt_main_thread() -> bool:
    """True when the caller is the thread that runs the Qt event loop."""
    return (_QT_MAIN_THREAD is not None
            and threading.current_thread() is _QT_MAIN_THREAD)


def close_windows() -> int:
    """Close every open native desktop window without importing PySide6 eagerly.

    Called by ``pedacito.gui.server.shutdown_server`` (and the legacy
    ``DesktopBridge.close_app``) when the user clicks Exit inside the desktop
    shell. When a native shell is running and this is NOT the Qt main thread,
    the close-and-quit is marshalled onto the main thread via a queued
    ``QMetaObject.invokeMethod`` — never calling ``QWidget.close()`` directly
    from a worker thread (which corrupts Qt/QWebEngine state and SIGABRTs).
    When no native shell is running (plain Python mock windows in tests, or no
    ``QApplication``), the windows are closed directly. Returns the number of
    windows closed synchronously (0 when the close was deferred).
    """
    windows = list(_WINDOWS)
    if not windows:
        _WINDOWS.clear()
        _quit_running_app()
        return 0

    bridge = _SHUTDOWN_BRIDGE
    if (bridge is not None and _running_qapplication() is not None
            and not _current_is_qt_main_thread()):
        # A worker thread must not touch QWidget/QWebEngineView. Queue the
        # close-and-quit onto the Qt main thread and return immediately.
        try:
            from PySide6.QtCore import QMetaObject, Qt
            QMetaObject.invokeMethod(bridge, "close_all", Qt.QueuedConnection)
            return 0
        except Exception:
            # A mock/missing Qt binding (no real QMetaObject) has no real Qt
            # main thread running, so a direct close is the clean fallback.
            pass

    return _close_all_windows_direct(windows)


def _make_shutdown_bridge() -> Any:
    """A main-thread ``QObject`` whose ``close_all`` slot runs the teardown."""
    from PySide6.QtCore import QObject, Slot

    class _ShutdownBridge(QObject):
        @Slot()
        def close_all(self) -> None:
            _close_all_windows_direct(list(_WINDOWS))

    return _ShutdownBridge()


# --- Tier 1: the native PySide6 shell ------------------------------------------

# Chromium flags that keep QtWebEngine off the GPU on Linux: its compositor can
# abort the whole process with an eglDupNativeFenceFDANDROID SIGTRAP when the
# local LLM has saturated VRAM, and leaving the GPU free also gives the model
# the full VRAM budget.
_QT_GPU_DISABLE_FLAGS = ("--disable-gpu", "--disable-gpu-compositing")
_QT_GPU_OPTOUT_VALUES = ("1", "true", "yes")


def _configure_qtwebengine_env(platform: str | None = None) -> None:
    """Keep QtWebEngine off the GPU on Linux unless explicitly opted out.

    Chromium's GPU compositor can fail ``eglDupNativeFenceFDANDROID`` with
    error=-1 (notably AMD Mesa/ROCm under heavy VRAM load from a local LLM) and
    abort the entire ``pdc gui`` process with SIGTRAP. Disabling the GPU for the
    embedded browser both avoids that crash and keeps all VRAM available to the
    model. An existing ``QTWEBENGINE_CHROMIUM_FLAGS`` value is preserved; set
    ``PEDACITO_DESKTOP_GPU=1`` (or include ``--enable-gpu`` yourself) to opt out.
    Non-Linux platforms are untouched.
    """
    plat = (platform or sys.platform).lower()
    if not plat.startswith("linux"):
        return
    if os.environ.get("PEDACITO_DESKTOP_GPU", "").strip().lower() \
            in _QT_GPU_OPTOUT_VALUES:
        return
    current = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    tokens = current.split()
    if "--enable-gpu" in tokens:
        return
    missing = [flag for flag in _QT_GPU_DISABLE_FLAGS if flag not in tokens]
    if not missing:
        return
    updated = current.rstrip()
    for flag in missing:
        updated = f"{updated} {flag}" if updated else flag
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = updated


def _ensure_qapplication() -> Any:
    """The running QApplication (created on first use)."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    return app


def _run_native_shell(server: Any, url: str, *, debug: bool = False,
                      icon_path: str | None = None) -> str:
    """Run the blocking native PySide6 QWebEngineView shell (Tier 1).

    The HTTP server is served on a daemon thread while the Qt event loop runs on
    the caller's thread. Returns ``"started"`` or ``"failed"``; never raises.
    """
    global _LAST_LAUNCH_ERROR, _SHUTDOWN_BRIDGE, _QT_MAIN_THREAD
    _SHUTDOWN_BRIDGE = None
    _QT_MAIN_THREAD = None
    # Must run before PySide6/QtWebEngine is imported (it reads the env at
    # module load) and before QApplication exists.
    _configure_qtwebengine_env()
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QMainWindow
        from PySide6.QtWebEngineWidgets import QWebEngineView
    except Exception as exc:
        _LAST_LAUNCH_ERROR = " ".join(str(exc).splitlines()).strip()
        return "failed"

    try:
        app = _ensure_qapplication()
        app.setApplicationName("Pedacito")
        _apply_desktop_file_name(app)
        if callable(getattr(app, "setQuitOnLastWindowClosed", None)):
            # Clicking the window's X button must close the app cleanly: quit
            # the event loop as soon as the last native window closes.
            app.setQuitOnLastWindowClosed(True)
        if icon_path:
            app.setWindowIcon(QIcon(icon_path))

        # The shutdown bridge lives on the Qt main thread (this thread), so a
        # worker-thread `close_windows()` can queue its teardown here.
        _SHUTDOWN_BRIDGE = _make_shutdown_bridge()
        _QT_MAIN_THREAD = threading.current_thread()

        window = QMainWindow()
        window.setWindowTitle("Pedacito")

        view = QWebEngineView(window)
        _install_desktop_page(view, debug=debug)
        _configure_web_settings(view)
        window.setCentralWidget(view)
        # Start serving before the page navigates, so the first request cannot
        # race a not-yet-running HTTP thread.
        serve_thread = threading.Thread(target=server.serve_forever,
                                        name="pedacito-desktop-server",
                                        daemon=True)
        serve_thread.start()
        view.setUrl(QUrl(_ensure_loopback_url(url, server)))
        _enable_native_context_menu(view, debug=debug)
        _WINDOWS.append(window)
        window.resize(1180, 820)
        window.setMinimumSize(720, 480)
        if icon_path:
            window.setWindowIcon(QIcon(icon_path))
        window.show()
    except Exception as exc:
        _LAST_LAUNCH_ERROR = " ".join(str(exc).splitlines()).strip()
        return "failed"

    try:
        app.exec()
    except Exception as exc:
        _LAST_LAUNCH_ERROR = " ".join(str(exc).splitlines()).strip()
        try:
            server.shutdown()
        except Exception:
            pass
        return "failed"
    try:
        server.shutdown()
    except Exception:
        pass
    try:
        server.server_close()
    except Exception:
        pass
    return "started"


def launch(server: Any, url: str, *, project: str | None = None,
           profile: str | None = None, debug: bool = False) -> str:
    """Run the native Tier-1 PySide6 desktop shell for the already-bound `server`.

    Returns ``"started"`` when the window opened and closed cleanly, or
    ``"failed"`` when PySide6 is missing or Qt failed to initialise (the caller
    then falls back to the browser GUI). Never raises.
    """
    global _LAST_LAUNCH_ERROR
    _LAST_LAUNCH_ERROR = ""
    icon_path = _desktop_icon_path()
    _prepare_desktop_app_identity(icon_path)
    return _run_native_shell(server, url, debug=debug, icon_path=icon_path)


def launch_desktop(server: Any, url: str, *, project: str | None = None,
                   profile: str | None = None, debug: bool = False,
                   browser_only: bool = False) -> dict:
    """The 2-tier desktop launch ladder (see the module docstring).

    Returns structured info::

        {"tier": 1|2, "native": bool, "opened": bool, "blocking": bool,
         "reason": str}

    Tier 1 blocks until the window closes and has already shut the server down
    (``blocking=True``); Tier 2 is non-blocking and the caller keeps serving on
    its own thread (opening the default browser unless ``--no-open``). Never
    raises.
    """
    detail = ""
    if not browser_only:
        available, reason = desktop_available()
        if available:
            result = launch(server, url, project=project, profile=profile,
                            debug=debug)
            if result == "started":
                return {"tier": 1, "native": True, "opened": True,
                        "blocking": True, "reason": ""}
            detail = last_launch_error() or reason
        else:
            detail = reason
    else:
        detail = "explicit --browser"
    return {"tier": 2, "native": False, "opened": False,
            "blocking": False, "reason": detail}
