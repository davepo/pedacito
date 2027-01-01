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
    loop on the caller's thread).  Its embedded QtWebEngine persistent storage
    and cache live under the active identity's ``browser_data_dir``; profile
    setup fails closed to Tier 2 instead of using a shared default profile.
  * **Tier 2** — fallback (or an explicit ``--browser``): the default system
    browser tab (`webbrowser.open` in `pedacito.gui.server`).  The system
    browser's own profile remains user-owned; Pedacito does not read, move or
    delete it.

The shell preserves the legacy API surface for existing callers:
`launch`, `desktop_available`, `preflight_desktop`, `last_launch_error`,
`close_windows`, `DesktopBridge`, `validate_drop_paths` and `drag_drop_handler`.
"""

from __future__ import annotations

import importlib.util
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import warnings
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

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
# Standalone workspace panel pop-outs (`/?popout=<panel>`).
_POPOUT_PANELS = ("activity", "plan", "workspace")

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
_QT_LOOP_RUNNING: bool = False
_MAIN_THREAD_TASKS: queue.Queue = queue.Queue()
_ACTIVE_BRIDGE: Any = None
_ACTIVE_CAPABILITIES: dict[str, bool] | None = None
_ACTIVE_BROWSER_PROFILE: Any = None
_BROWSER_DATA_SUBDIRS = ("storage", "cache")
_LAST_DOWNLOAD_DIR: str = ""


def active_capabilities() -> dict[str, bool] | None:
    """Live capability flags for the active native desktop shell, or ``None``."""
    return dict(_ACTIVE_CAPABILITIES) if _ACTIVE_CAPABILITIES is not None else None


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


def _resolve_custom_context_menu_policy(view: Any) -> Any:
    """Resolve ``Qt.ContextMenuPolicy.CustomContextMenu`` from ``_qt_namespace()``.

    Never falls back to bare ``int(3)`` when a real Qt binding is present
    (PySide6 strict enums reject bare ints with ``TypeError``).
    """
    qt_ns = _qt_namespace()
    if qt_ns is None and getattr(type(view), "__module__", "").startswith("PySide6"):
        try:
            from PySide6.QtCore import Qt
            qt_ns = Qt
        except Exception:
            qt_ns = None
    if qt_ns is not None:
        policy_cls = getattr(qt_ns, "ContextMenuPolicy", None)
        if policy_cls is not None:
            val = getattr(policy_cls, "CustomContextMenu", None)
            if val is not None:
                return val
        val = getattr(qt_ns, "CustomContextMenu", None)
        if val is not None:
            return val
        return getattr(view, "CustomContextMenu", None)
    return getattr(view, "CustomContextMenu", 3)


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
            popup_flag = getattr(getattr(qt_ns, "WindowType", None), "Popup", None)
            if popup_flag is None:
                popup_flag = getattr(qt_ns, "Popup", None)
            if callable(set_flag) and popup_flag is not None:
                try:
                    set_flag(popup_flag, True)
                except Exception:
                    pass
            set_attr = getattr(menu, "setAttribute", None)
            del_attr = getattr(
                getattr(qt_ns, "WidgetAttribute", None), "WA_DeleteOnClose", None)
            if del_attr is None:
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
        custom_policy = _resolve_custom_context_menu_policy(view)
        if custom_policy is None:
            return False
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


def _qt_queued_connection(qt_ns: Any) -> Any:
    """Resolve ``Qt.ConnectionType.QueuedConnection`` across real Qt6 and mocks."""
    if qt_ns is None:
        return None
    conn_cls = getattr(qt_ns, "ConnectionType", None)
    if conn_cls is not None:
        val = getattr(conn_cls, "QueuedConnection", None)
        if val is not None:
            return val
    return getattr(qt_ns, "QueuedConnection", None)


def _is_qobject_valid(obj: Any) -> bool:
    """True when `obj` is usable (not a destroyed C++ QObject)."""
    if obj is None:
        return False
    try:
        import shiboken6
        is_valid = getattr(shiboken6, "isValid", None)
        if callable(is_valid):
            mods = [getattr(type(obj), "__module__", "")]
            mods.extend(getattr(base, "__module__", "")
                        for base in getattr(type(obj), "__mro__", ()))
            if any(str(mod).startswith("PySide6") for mod in mods):
                return bool(is_valid(obj))
    except Exception:
        pass
    return True


def _unregister_window(target_id: int) -> None:
    """Remove a destroyed/closed window handle from ``_WINDOWS``."""
    _WINDOWS[:] = [w for w in _WINDOWS if id(w) != target_id and _is_qobject_valid(w)]


def _register_window(win: Any) -> None:
    """Track `win` in ``_WINDOWS`` and remove it automatically on ``destroyed``."""
    if win is None:
        return
    win_id = id(win)
    if not any(id(w) == win_id for w in _WINDOWS):
        _WINDOWS.append(win)
    sig = getattr(win, "destroyed", None)
    if sig is not None and callable(getattr(sig, "connect", None)):
        try:
            sig.connect(lambda _obj=None, _wid=win_id: _unregister_window(_wid))
        except Exception:
            pass


def _active_main_window() -> Any:
    """The primary valid native ``QMainWindow`` for Wayland dialog parenting."""
    for win in list(_WINDOWS):
        if _is_qobject_valid(win):
            return win
    return None


def _run_on_qt_main_thread(fn: Any, *, timeout: float = 30.0) -> Any:
    """Execute `fn()` on the Qt main thread when the Qt event loop is running.

    Safe to call from the Qt main thread or without a running QApplication
    (runs `fn()` directly). From any other thread while ``app.exec()`` is
    active, queues `fn()` onto ``_SHUTDOWN_BRIDGE`` via ``QMetaObject.invokeMethod``
    and waits for completion without ever touching Qt widgets off-thread.
    """
    app = _running_qapplication()
    bridge = _SHUTDOWN_BRIDGE
    if app is None or bridge is None or not _QT_LOOP_RUNNING or _current_is_qt_main_thread():
        return fn()
    try:
        from PySide6.QtCore import QMetaObject, QThread, Qt
        if hasattr(app, "thread") and QThread.currentThread() is app.thread():
            return fn()
        queued = _qt_queued_connection(Qt)
        if queued is None:
            return fn()
        done = threading.Event()
        box: dict[str, Any] = {}
        _MAIN_THREAD_TASKS.put((fn, box, done))
        ok = QMetaObject.invokeMethod(bridge, "drain_tasks", queued)
        if not ok:
            return fn()
        if not done.wait(timeout=timeout):
            raise TimeoutError("Timed out waiting for Qt main-thread dispatch")
        if "err" in box:
            raise box["err"]
        return box.get("val")
    except (ImportError, AttributeError):
        return fn()


def _drain_main_thread_tasks() -> None:
    """Execute all queued main-thread callables (called on the Qt main thread)."""
    while True:
        try:
            fn, box, done = _MAIN_THREAD_TASKS.get_nowait()
        except queue.Empty:
            break
        try:
            box["val"] = fn()
        except BaseException as exc:
            box["err"] = exc
        finally:
            done.set()


def _cancel_pending_main_thread_tasks() -> None:
    """Wake any worker threads waiting on main-thread dispatch during teardown."""
    while True:
        try:
            _fn, box, done = _MAIN_THREAD_TASKS.get_nowait()
        except queue.Empty:
            break
        box.setdefault("err", RuntimeError("Qt event loop stopped"))
        done.set()


def _read_clipboard_text() -> str | None:
    """Best-effort clipboard read without importing heavy GUI toolkits eagerly."""
    def _read_qt() -> tuple[bool, str | None]:
        for pkg in ("PySide6", "PyQt6", "PyQt5"):
            cb = _clipboard_for(pkg)
            if cb is not None:
                try:
                    return True, str(cb.text() or "")
                except Exception:
                    return True, None
        return False, None

    if _running_qapplication() is not None and not _current_is_qt_main_thread():
        found, text = _run_on_qt_main_thread(_read_qt)
        if found:
            return text
    else:
        found, text = _read_qt()
        if found:
            return text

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
    def _write_qt() -> tuple[bool, bool]:
        for pkg in ("PySide6", "PyQt6", "PyQt5"):
            cb = _clipboard_for(pkg)
            if cb is not None:
                try:
                    cb.setText(text)
                    return True, True
                except Exception:
                    return True, False
        return False, False

    if _running_qapplication() is not None and not _current_is_qt_main_thread():
        found, ok = _run_on_qt_main_thread(_write_qt)
        if found:
            return ok
    else:
        found, ok = _write_qt()
        if found:
            return ok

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

def _is_loopback_http_url(url: Any, expected_port: int | None = None) -> bool:
    """True when `url` targets the loopback HTTP GUI origin (``127.0.0.1``,
    ``localhost``, or ``[::1]``), optionally matching ``expected_port``."""
    try:
        if hasattr(url, "scheme") and callable(getattr(url, "scheme", None)):
            scheme = str(url.scheme() or "").lower()
            host = str(url.host() or "").lower()
            port_val = url.port()
            port = int(port_val) if port_val not in (None, -1) else None
        else:
            parsed = urlparse(str(url or "").strip())
            scheme = parsed.scheme.lower()
            host = (parsed.hostname or "").lower()
            port = parsed.port
    except Exception:
        return False
    if scheme != "http" or host not in ("127.0.0.1", "localhost", "::1"):
        return False
    if expected_port is not None and port is not None and port != int(expected_port):
        return False
    return True


def _open_external_url(url: Any) -> bool:
    """Open an external ``http(s):`` or ``mailto:`` URL in the OS handler."""
    if hasattr(url, "toString") and callable(getattr(url, "toString", None)):
        url_str = str(url.toString() or "").strip()
    else:
        url_str = str(url or "").strip()
    if not url_str:
        return False
    scheme = urlparse(url_str).scheme.lower()
    if scheme not in ("http", "https", "mailto"):
        return False
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        qurl = url if hasattr(url, "scheme") and callable(getattr(url, "scheme", None)) else QUrl(url_str)
        if QDesktopServices.openUrl(qurl):
            return True
    except Exception:
        pass
    try:
        return bool(webbrowser.open(url_str))
    except Exception:
        return False


def _popout_title_for_url(url_str: str) -> str:
    """Human-friendly window title for a loopback popout target."""
    parsed = urlparse(url_str)
    path = parsed.path or ""
    if path.startswith("/api/runner/preview/"):
        return "Pedacito · App Preview"
    if path.startswith("/preview/"):
        return "Pedacito · Preview"
    for view in _POPOUT_VIEWS:
        if f"view={view}" in (parsed.query or ""):
            return f"Pedacito · {view}"
    for panel in _POPOUT_PANELS:
        if f"popout={panel}" in (parsed.query or ""):
            return f"Pedacito · {panel}"
    return "Pedacito"


def _handle_download_request(download: Any) -> bool:
    """Prompt via native ``QFileDialog.getSaveFileName`` and accept or cancel."""
    global _LAST_DOWNLOAD_DIR
    if download is None:
        return False
    try:
        from PySide6.QtWidgets import QFileDialog
    except Exception:
        try:
            download.cancel()
        except Exception:
            pass
        return False

    suggested_raw = ""
    for getter_name in ("suggestedFileName", "downloadFileName"):
        getter = getattr(download, getter_name, None)
        if callable(getter):
            try:
                val = str(getter() or "").strip()
                if val:
                    suggested_raw = val
                    break
            except Exception:
                pass
    safe_name = Path(suggested_raw or "download").name or "download"

    initial_dir = _LAST_DOWNLOAD_DIR
    if not initial_dir or not Path(initial_dir).is_dir():
        dl_dir_fn = getattr(download, "downloadDirectory", None)
        if callable(dl_dir_fn):
            try:
                cand = str(dl_dir_fn() or "").strip()
                if cand and Path(cand).is_dir():
                    initial_dir = cand
            except Exception:
                pass
    if not initial_dir or not Path(initial_dir).is_dir():
        initial_dir = str(Path.home())

    initial_path = str(Path(initial_dir) / safe_name)
    suffix = Path(safe_name).suffix.lower()
    if suffix == ".md":
        file_filter = "Markdown (*.md);;All Files (*)"
    elif suffix == ".json":
        file_filter = "JSON (*.json);;All Files (*)"
    else:
        file_filter = "All Files (*)"

    def _ask_save() -> str:
        parent = _active_main_window()
        res = QFileDialog.getSaveFileName(
            parent, "Save file", initial_path, file_filter)
        if isinstance(res, (tuple, list)):
            return str(res[0] or "").strip() if res else ""
        return str(res or "").strip()

    try:
        selected_path = _run_on_qt_main_thread(_ask_save)
    except Exception:
        selected_path = ""

    if not selected_path:
        try:
            download.cancel()
        except Exception:
            pass
        return False

    target = Path(selected_path)
    _LAST_DOWNLOAD_DIR = str(target.parent)
    try:
        download.setDownloadDirectory(str(target.parent))
        download.setDownloadFileName(target.name)
        download.accept()
        return True
    except Exception:
        try:
            download.cancel()
        except Exception:
            pass
        return False


def _connect_profile_downloads(profile: Any) -> bool:
    """Connect ``QWebEngineProfile.downloadRequested`` once per profile."""
    if profile is None:
        return False
    if getattr(profile, "_pedacito_download_connected", False):
        return True
    sig = getattr(profile, "downloadRequested", None)
    if sig is None or not callable(getattr(sig, "connect", None)):
        return False
    try:
        sig.connect(_handle_download_request)
        try:
            profile._pedacito_download_connected = True
        except Exception:
            pass
        return True
    except Exception:
        return False


def _attach_web_channel(page: Any, bridge: DesktopBridge | None) -> bool:
    """Register `bridge` as ``DesktopBridge`` on a ``QWebChannel`` for `page`."""
    if page is None or bridge is None:
        return False
    setter = getattr(page, "setWebChannel", None)
    if not callable(setter):
        return False
    try:
        from PySide6.QtCore import QObject, Slot
        from PySide6.QtWebChannel import QWebChannel

        class _QtDesktopBridge(QObject):
            @Slot(result="QVariantMap")
            def get_capabilities(self) -> dict:
                return bridge.get_capabilities()

            @Slot(str, result="QVariant")
            def pick_folder(self, initial_dir: str = "") -> str | None:
                return bridge.pick_folder(initial_dir)

            @Slot(str, bool, result="QVariantList")
            def pick_files(self, initial_dir: str = "",
                           multiple: bool = True) -> list[str]:
                return bridge.pick_files(initial_dir, multiple=multiple)

            @Slot(str, str, str, result="QVariantMap")
            def popout_window(self, view: str, title: str = "",
                              session_id: str = "") -> dict:
                return bridge.popout_window(view, title=title,
                                            session_id=session_id)

            @Slot(result="QVariantMap")
            def close_app(self) -> dict:
                return bridge.close_app()

            @Slot(result="QVariantMap")
            def clipboard_read(self) -> dict:
                return bridge.clipboard_read()

            @Slot(str, result="QVariantMap")
            def clipboard_write(self, text: str = "") -> dict:
                return bridge.clipboard_write(text)

        channel = QWebChannel(page)
        qbridge = _QtDesktopBridge(page)
        channel.registerObject("DesktopBridge", qbridge)
        setter(channel)
        try:
            from PySide6.QtCore import QFile, QIODevice
            from PySide6.QtWebEngineCore import QWebEngineScript
            qwc_file = QFile(":/qtwebchannel/qwebchannel.js")
            qwc_src = ""
            if qwc_file.open(QIODevice.OpenModeFlag.ReadOnly):
                qwc_src = bytes(qwc_file.readAll()).decode("utf-8", "replace")
                qwc_file.close()
            if qwc_src:
                boot = (
                    qwc_src
                    + "\n;(function(){"
                    "if(typeof window==='undefined'||!window.qt||!window.qt.webChannelTransport)return;"
                    "if(typeof window.QWebChannel!=='function')return;"
                    "new window.QWebChannel(window.qt.webChannelTransport,function(ch){"
                    "if(ch&&ch.objects&&ch.objects.DesktopBridge){"
                    "window.DesktopBridge=ch.objects.DesktopBridge;"
                    "try{window.dispatchEvent(new CustomEvent('pedacito:desktop-bridge'));}catch(e){}"
                    "}"
                    "});"
                    "})();"
                )
                script = QWebEngineScript()
                script.setName("pedacito-desktop-bridge")
                script.setSourceCode(boot)
                script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
                script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
                script.setRunsOnSubFrames(False)
                page.scripts().insert(script)
        except Exception:
            pass
        try:
            page._pedacito_web_channel = channel
            page._pedacito_qbridge = qbridge
        except Exception:
            pass
        return True
    except Exception:
        return False


def _desktop_page_class(debug: bool, *, expected_port: int | None = None,
                        bridge: DesktopBridge | None = None,
                        profile: Any = None):
    """A ``QWebEnginePage`` subclass enforcing desktop navigation, external
    links, popouts, downloads, loopback permissions, and DevTools policy.

    Imported lazily so this helper is only reached from an actual Qt launch.
    """
    from PySide6.QtWebEngineCore import QWebEnginePage

    class _PopupRouterPage(QWebEnginePage):
        def __init__(self, profile, owner_page):
            super().__init__(profile, owner_page)
            self._owner_page = owner_page

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):  # noqa: N802
            url_str = str(url.toString() or "").strip()
            if url_str.lower() == "about:blank":
                return True
            owner = self._owner_page
            if owner is not None and hasattr(owner, "_pending_popups"):
                try:
                    owner._pending_popups.remove(self)
                except ValueError:
                    pass
            try:
                self.deleteLater()
            except Exception:
                pass
            if _is_loopback_http_url(url, expected_port=expected_port):
                title = _popout_title_for_url(url_str)
                opened = _open_popout(
                    url_str, title, debug=debug,
                    expected_port=expected_port, bridge=bridge)
                if not opened:
                    _open_external_url(url)
                return False
            scheme = str(url.scheme() or "").lower()
            if scheme in ("http", "https", "mailto"):
                _open_external_url(url)
            return False

    class _DesktopPage(QWebEnginePage):
        def __init__(self, parent=None):
            if profile is not None:
                super().__init__(profile, parent)
            else:
                super().__init__(parent)
            self._pending_popups: list[Any] = []
            sig = getattr(self, "featurePermissionRequested", None)
            if sig is not None and callable(getattr(sig, "connect", None)):
                sig.connect(self._on_feature_permission_requested)
            _connect_profile_downloads(self.profile())
            if bridge is not None:
                _attach_web_channel(self, bridge)

        def _on_feature_permission_requested(self, origin, feature):
            allowed_features: set[Any] = set()
            feat_cls = getattr(QWebEnginePage, "Feature", None)
            if feat_cls is not None:
                for fname in ("MediaAudioCapture", "Notifications"):
                    fval = getattr(feat_cls, fname, None)
                    if fval is not None:
                        allowed_features.add(fval)
            policy_cls = getattr(QWebEnginePage, "PermissionPolicy", None)
            grant = (getattr(policy_cls, "PermissionGrantedByUser", None)
                     if policy_cls is not None else None)
            deny = (getattr(policy_cls, "PermissionDeniedByUser", None)
                    if policy_cls is not None else None)
            is_loopback = _is_loopback_http_url(origin, expected_port=expected_port)
            policy = grant if (is_loopback and feature in allowed_features) else deny
            if policy is not None:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    self.setFeaturePermission(origin, feature, policy)

        def triggerAction(self, action, checked=False):  # noqa: N802
            if not debug and _is_devtools_action(action):
                return
            try:
                super().triggerAction(action, checked)
            except Exception:
                pass

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):  # noqa: N802
            scheme = str(url.scheme() or "").lower()
            if scheme == "mailto":
                _open_external_url(url)
                return False
            if scheme in ("http", "https"):
                if _is_loopback_http_url(url, expected_port=expected_port):
                    return super().acceptNavigationRequest(
                        url, nav_type, is_main_frame)
                if is_main_frame:
                    _open_external_url(url)
                return False
            if scheme in ("about", "data", "blob", "devtools", "qrc"):
                return super().acceptNavigationRequest(
                    url, nav_type, is_main_frame)
            return False

        def createWindow(self, window_type):  # noqa: N802
            router = _PopupRouterPage(self.profile(), self)
            self._pending_popups.append(router)
            return router

    return _DesktopPage


def _install_desktop_page(view: Any, *, debug: bool = False,
                          expected_port: int | None = None,
                          bridge: DesktopBridge | None = None,
                          profile: Any = None) -> Any:
    """Install ``_DesktopPage`` on `view` (links, popouts, downloads, permissions)."""
    try:
        page_cls = _desktop_page_class(
            debug, expected_port=expected_port, bridge=bridge,
            profile=profile)
        page = page_cls(view)
        view.setPage(page)
        return page
    except Exception:
        return None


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


def _open_popout(url: str, title: str, *, debug: bool = False,
                 expected_port: int | None = None,
                 bridge: DesktopBridge | None = None) -> bool:
    """Open `url` in a secondary native QWebEngineView window, or False."""
    if not _find_spec("PySide6.QtWebEngineWidgets"):
        return False

    def _create() -> bool:
        from PySide6.QtCore import Qt, QUrl
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QMainWindow
        from PySide6.QtWebEngineWidgets import QWebEngineView

        _ensure_qapplication()
        win = QMainWindow()
        del_attr = getattr(
            getattr(Qt, "WidgetAttribute", None), "WA_DeleteOnClose", None)
        if del_attr is None:
            del_attr = getattr(Qt, "WA_DeleteOnClose", None)
        if del_attr is not None:
            win.setAttribute(del_attr, True)
        from ..instance_ui import window_title
        win.setWindowTitle(window_title(title))
        icon_path = _desktop_icon_path()
        if icon_path:
            win.setWindowIcon(QIcon(icon_path))
        view = QWebEngineView(win)
        win.setCentralWidget(view)
        loopback = _ensure_loopback_url(url)
        port = expected_port if expected_port is not None else urlparse(loopback).port
        _install_desktop_page(
            view, debug=debug, expected_port=port,
            bridge=bridge if bridge is not None else _ACTIVE_BRIDGE,
            profile=_ACTIVE_BROWSER_PROFILE)
        _configure_web_settings(view)
        view.setUrl(QUrl(loopback))
        _enable_native_context_menu(view, debug=debug)
        _register_window(win)
        win.resize(1180, 820)
        win.show()
        return True

    try:
        return bool(_run_on_qt_main_thread(_create))
    except Exception:
        return False


def _has_qt_app() -> bool:
    """True only when a live QApplication instance exists in this process."""
    try:
        from PySide6.QtWidgets import QApplication
        return QApplication.instance() is not None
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
        if _ACTIVE_CAPABILITIES is not None:
            return dict(_ACTIVE_CAPABILITIES)
        if not _has_qt_app():
            return {"desktop": False, "native_pickers": False,
                    "drag_drop_paths": False, "popouts": False}
        return {"desktop": True, "native_pickers": True,
                "drag_drop_paths": True, "popouts": True}

    def pick_folder(self, initial_dir: str = "") -> str | None:
        """Native OS folder dialog; ``None`` when cancelled or unavailable."""
        available, _ = desktop_available()
        if not available or not _has_qt_app():
            return None
        try:
            from PySide6.QtWidgets import QFileDialog

            directory = str(initial_dir or "").strip() or ""

            def _ask() -> str | None:
                selected = QFileDialog.getExistingDirectory(
                    _active_main_window(), "Choose folder", directory)
                return str(selected) if selected else None

            return _run_on_qt_main_thread(_ask)
        except Exception:
            return None

    def pick_files(self, initial_dir: str = "", multiple: bool = True) -> list[str]:
        """Native OS file picker; ``[]`` when cancelled or unavailable."""
        available, _ = desktop_available()
        if not available or not _has_qt_app():
            return []
        try:
            from PySide6.QtWidgets import QFileDialog

            directory = str(initial_dir or "").strip() or ""

            def _ask() -> list[str]:
                parent = _active_main_window()
                if multiple:
                    selected, _ = QFileDialog.getOpenFileNames(
                        parent, "Choose files", directory)
                    return [str(p) for p in (selected or []) if p]
                selected, _ = QFileDialog.getOpenFileName(
                    parent, "Choose file", directory)
                return [str(selected)] if selected else []

            return list(_run_on_qt_main_thread(_ask) or [])
        except Exception:
            return []

    def popout_window(self, view: str, title: str = "",
                      session_id: str = "") -> dict:
        """Open a secondary window for `view` ("agent" | "diff" | "trace") on
        the same loopback server URL, requested as ``?view=<view>&popout=1``.

        A native secondary QWebEngineView window is attempted when PySide6 is
        running; otherwise (and always as a safe fallback) the URL opens in the
        default browser. Unknown views are refused. ``session_id`` (when given)
        binds the popout to the GUI tab it was opened from.
        """
        view = str(view or "").strip().lower()
        if view not in _POPOUT_VIEWS:
            return {"ok": False, "detail": f"unknown pop-out view {view!r}"}
        from urllib.parse import urlencode

        query = {'view': view, 'popout': '1'}
        sid = str(session_id or "").strip()
        if sid:
            query["session_id"] = sid[:128]
        url = f"{self.base_url}/?{urlencode(query)}"
        title = str(title or "").strip() or f"Pedacito · {view}"
        opened_native = _open_popout(url, title, debug=self._debug, bridge=self)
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
    if app is None:
        return
    try:
        if _QT_MAIN_THREAD is not None and not _current_is_qt_main_thread():
            core = sys.modules.get("PySide6.QtCore")
            meta_cls = getattr(core, "QMetaObject", None) if core is not None else None
            qt_ns = getattr(core, "Qt", None) if core is not None else None
            queued = _qt_queued_connection(qt_ns)
            if meta_cls is not None and queued is not None and callable(getattr(meta_cls, "invokeMethod", None)):
                meta_cls.invokeMethod(app, "quit", queued)
                return
    except Exception:
        pass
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


def _close_all_windows_direct(windows: list[Any], *, quit_app: bool = True) -> int:
    """Close `windows` on the current (Qt main) thread and optionally quit the app.

    This is the only place ``QWidget.close()`` may run. It clears ``_WINDOWS``
    and asks the running event loop to exit; it never raises.
    """
    closed = 0
    for win in windows:
        if not _is_qobject_valid(win):
            continue
        _stop_window_views(win)
        close_fn = getattr(win, "close", None)
        if callable(close_fn):
            try:
                close_fn()
                closed += 1
            except Exception:
                pass
    _WINDOWS.clear()
    if quit_app:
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
            queued = _qt_queued_connection(Qt)
            if queued is not None:
                QMetaObject.invokeMethod(bridge, "close_all", queued)
                return 0
        except Exception:
            # A mock/missing Qt binding (no real QMetaObject) has no real Qt
            # main thread running, so a direct close is the clean fallback.
            pass

    return _close_all_windows_direct(windows)


def _make_shutdown_bridge(on_heartbeat: Any = None) -> Any:
    """A main-thread ``QObject`` handling ``close_all`` and main-thread tasks."""
    from PySide6.QtCore import QObject, Slot

    class _ShutdownBridge(QObject):
        @Slot()
        def close_all(self) -> None:
            _close_all_windows_direct(list(_WINDOWS))

        @Slot()
        def drain_tasks(self) -> None:
            _drain_main_thread_tasks()

        @Slot()
        def heartbeat(self) -> None:
            # A tiny Python-callable Qt slot wakes the Python interpreter
            # periodically so pending signal handlers (Ctrl-C/SIGTERM) run
            # even while the C++ Qt event loop is idle in ppoll.
            _drain_main_thread_tasks()
            if on_heartbeat is not None:
                try:
                    on_heartbeat()
                except Exception:
                    pass

    return _ShutdownBridge()


def _cleanup_desktop_runtime() -> None:
    """Stop active GUI jobs, close MCP/LSP subprocesses, and close SSE buses
    before shutting down the HTTP server on native window close."""
    try:
        from . import core as gui_core
        from . import jobs as gui_jobs

        states: list[Any] = []
        reg = getattr(gui_core, "REGISTRY", None)
        if reg is not None:
            try:
                with reg._lock:
                    states = list(reg._states.values())
            except Exception:
                states = []
        for st in states:
            sid = getattr(st, "session_id", "")
            if sid:
                try:
                    with gui_core.use_session_scope(sid):
                        gui_jobs.stop_job()
                except Exception:
                    pass
        try:
            gui_jobs.stop_job()
        except Exception:
            pass
        for st in states:
            bus = getattr(st, "bus", None)
            if bus is not None:
                try:
                    bus.close()
                except Exception:
                    pass
        try:
            gui_core.STATE.bus.close()
        except Exception:
            pass
    except Exception:
        pass
    for mod_name in ("mcp", "lsp"):
        try:
            pkg = __package__.rsplit(".", 1)[0]
            mod = importlib.import_module(f"{pkg}.{mod_name}")
            close_fn = getattr(mod, "close_all", None)
            if callable(close_fn):
                close_fn()
        except Exception:
            pass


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


def _prepare_browser_data_dirs(browser_data_dir: Path | str) -> tuple[Path, Path]:
    """Create/validate per-identity QtWebEngine storage and cache directories.

    Fails closed (raises) on symlinks or non-directories so the embedded shell
    never silently falls back to a shared default browser profile.
    """
    root = Path(browser_data_dir)
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise RuntimeError(
            f"browser data directory {root} is not a safe directory")
    try:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"cannot create browser data directory {root}: {exc}") from exc
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError(
            f"browser data directory {root} is not a safe directory")
    paths: list[Path] = []
    for label in _BROWSER_DATA_SUBDIRS:
        path = root / label
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise RuntimeError(
                f"browser {label} directory {path} is not a safe directory")
        try:
            path.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(
                f"cannot create browser {label} directory {path}: {exc}") from exc
        if path.is_symlink() or not path.is_dir():
            raise RuntimeError(
                f"browser {label} directory {path} is not a safe directory")
        paths.append(path)
    return paths[0], paths[1]


def _configure_browser_profile(profile: Any,
                               browser_data_dir: Path | str) -> tuple[Path, Path]:
    """Point a QWebEngineProfile at the identity's persistent storage/cache."""
    storage, cache = _prepare_browser_data_dirs(browser_data_dir)
    profile.setPersistentStoragePath(str(storage))
    profile.setCachePath(str(cache))
    return storage, cache


def _create_identity_browser_profile(app: Any) -> tuple[Any, Path]:
    """Build the persistent QWebEngineProfile under the active browser dir.

    Raises on unsafe paths or an off-the-record profile so the caller can fail
    closed to Tier 2 instead of leaking state into a shared browser profile.
    """
    from PySide6.QtWebEngineCore import QWebEngineProfile
    from .. import instance_paths

    identity = instance_paths.current_identity()
    browser_dir = Path(identity.browser_data_dir)
    _prepare_browser_data_dirs(browser_dir)
    profile = QWebEngineProfile(
        f"pedacito-{identity.kind}-{identity.name}", app)
    try:
        _configure_browser_profile(profile, browser_dir)
        is_off_record = getattr(profile, "isOffTheRecord", None)
        if callable(is_off_record) and is_off_record():
            raise RuntimeError(
                "QtWebEngine created an off-the-record browser profile; "
                "refusing non-isolated embedded storage")
    except Exception:
        try:
            profile.deleteLater()
        except Exception:
            pass
        raise
    return profile, browser_dir


def _release_embedded_browser(profile: Any, *objects: Any) -> None:
    """Destroy the embedded browser page/view/profile before returning.

    QtWebEngine's Chromium child processes can flush persistent profile files
    during shutdown.  If the profile stays alive as a child of QApplication
    until process exit, temporary-instance cleanup can remove the instance root
    first and Chromium then recreates ``cache/browser`` after the deletion.
    Delete the page/view/window before the profile and pump DeferredDelete
    events with a bounded wait so the profile shutdown completes before
    ``_run_native_shell`` returns (and before CLI instance cleanup runs).
    """
    if profile is None:
        return
    try:
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication
    except Exception:
        return
    app = QApplication.instance()

    def _pump() -> None:
        try:
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        except Exception:
            pass
        if app is not None:
            try:
                app.processEvents()
            except Exception:
                pass

    for obj in objects:
        if not _is_qobject_valid(obj):
            continue
        stop = getattr(obj, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass
    for obj in objects:
        if not _is_qobject_valid(obj):
            continue
        delete_later = getattr(obj, "deleteLater", None)
        if callable(delete_later):
            try:
                delete_later()
            except Exception:
                pass
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        _pump()
        if not any(_is_qobject_valid(obj) for obj in objects):
            break
        time.sleep(0.005)

    if _is_qobject_valid(profile):
        delete_later = getattr(profile, "deleteLater", None)
        if callable(delete_later):
            try:
                delete_later()
            except Exception:
                pass
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        _pump()
        if not _is_qobject_valid(profile):
            break
        time.sleep(0.005)


def _ensure_qapplication() -> Any:
    """The running QApplication (created on first use)."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        # Qt aborts the entire process when its display plugin cannot start.
        # Isolated Linux sessions intentionally omit host display credentials.
        if (sys.platform.startswith("linux")
                and not os.environ.get("DISPLAY")
                and not os.environ.get("WAYLAND_DISPLAY")
                and all(plugin.partition(":")[0].strip().lower()
                        in ("", "xcb", "wayland", "wayland-egl")
                        for plugin in os.environ.get("QT_QPA_PLATFORM", "").split(";"))):
            raise RuntimeError("No display available; use the loopback browser URL.")
        app = QApplication(sys.argv)
    return app


def _stop_serve_thread(server: Any, serve_thread: threading.Thread | None) -> None:
    """Cleanly stop and join `serve_thread` without closing `server`'s socket."""
    if serve_thread is None:
        return
    try:
        server.shutdown()
    except Exception:
        pass
    try:
        if serve_thread.is_alive():
            serve_thread.join(timeout=5.0)
    except Exception:
        pass


def _run_native_shell(server: Any, url: str, *, debug: bool = False,
                      icon_path: str | None = None) -> str:
    """Run the blocking native PySide6 QWebEngineView shell (Tier 1).

    The HTTP server is served on a daemon thread while the Qt event loop runs on
    the caller's thread. Returns ``"started"`` or ``"failed"``; never raises.
    """
    global _LAST_LAUNCH_ERROR, _SHUTDOWN_BRIDGE, _QT_MAIN_THREAD
    global _QT_LOOP_RUNNING, _ACTIVE_BRIDGE, _ACTIVE_CAPABILITIES
    global _ACTIVE_BROWSER_PROFILE
    _SHUTDOWN_BRIDGE = None
    _QT_MAIN_THREAD = None
    _QT_LOOP_RUNNING = False
    _ACTIVE_BRIDGE = None
    _ACTIVE_CAPABILITIES = None
    _ACTIVE_BROWSER_PROFILE = None
    browser_profile: Any = None
    window: Any = None
    view: Any = None
    page: Any = None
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
        from PySide6.QtCore import QTimer
    except Exception:
        QTimer = None

    serve_thread: threading.Thread | None = None
    heartbeat_timer: Any = None
    shutdown_bridge: Any = None
    already_serving = bool(getattr(server, "already_serving", False))

    def _split_heartbeat() -> None:
        if not already_serving:
            return
        proc = getattr(server, "process", None)
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                close_windows()
        except Exception:
            pass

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
        browser_profile, _browser_dir = _create_identity_browser_profile(app)
        _ACTIVE_BROWSER_PROFILE = browser_profile

        # The shutdown bridge lives on the Qt main thread (this thread), so a
        # worker-thread `close_windows()` or main-thread marshal can queue here.
        shutdown_bridge = _make_shutdown_bridge(_split_heartbeat)
        _SHUTDOWN_BRIDGE = shutdown_bridge
        _QT_MAIN_THREAD = threading.current_thread()

        # Heartbeat timer (see _ShutdownBridge.heartbeat): keeps Python signal
        # delivery responsive and notices a dead split backend child while the
        # native window is open.
        if QTimer is not None:
            heartbeat_timer = QTimer()
            heartbeat_timer.setInterval(200)
            heartbeat_timer.timeout.connect(shutdown_bridge.heartbeat)
            heartbeat_timer.start()

        loopback_url = _ensure_loopback_url(url, server)
        expected_port = urlparse(loopback_url).port
        bridge = DesktopBridge(base_url=loopback_url, debug=debug)
        _ACTIVE_BRIDGE = bridge

        window = QMainWindow()
        from ..instance_ui import window_title
        window.setWindowTitle(window_title("Pedacito"))

        view = QWebEngineView(window)
        page = _install_desktop_page(
            view, debug=debug, expected_port=expected_port, bridge=bridge,
            profile=browser_profile)
        channel_ok = bool(
            page is not None and callable(getattr(page, "webChannel", None))
            and page.webChannel() is not None)
        _ACTIVE_CAPABILITIES = {
            "desktop": True,
            "native_pickers": channel_ok,
            "drag_drop_paths": True,
            "popouts": True,
        }
        _configure_web_settings(view)
        window.setCentralWidget(view)
        _enable_native_context_menu(view, debug=debug)
        _register_window(window)
        window.resize(1180, 820)
        window.setMinimumSize(720, 480)
        if icon_path:
            window.setWindowIcon(QIcon(icon_path))
        window.show()

        # Start serving right before navigating, so the first request cannot
        # race a not-yet-running HTTP thread, while earlier Qt setup failures
        # never start a background serving thread at all. Under split
        # --protect-config the backend child already serves; never start a
        # local server thread or stop a nonexistent local server.
        if not already_serving:
            serve_thread = threading.Thread(target=server.serve_forever,
                                            name="pedacito-desktop-server",
                                            daemon=True)
            serve_thread.start()
        view.setUrl(QUrl(loopback_url))
    except Exception as exc:
        _LAST_LAUNCH_ERROR = " ".join(str(exc).splitlines()).strip()
        if heartbeat_timer is not None:
            try:
                heartbeat_timer.stop()
            except Exception:
                pass
        _close_all_windows_direct(list(_WINDOWS), quit_app=False)
        _release_embedded_browser(browser_profile, page, view, window)
        _stop_serve_thread(server, serve_thread)
        _cancel_pending_main_thread_tasks()
        _SHUTDOWN_BRIDGE = None
        _QT_MAIN_THREAD = None
        _ACTIVE_BRIDGE = None
        _ACTIVE_CAPABILITIES = None
        _ACTIVE_BROWSER_PROFILE = None
        return "failed"

    try:
        _QT_LOOP_RUNNING = True
        app.exec()
    except Exception as exc:
        _LAST_LAUNCH_ERROR = " ".join(str(exc).splitlines()).strip()
        _close_all_windows_direct(list(_WINDOWS), quit_app=False)
        _release_embedded_browser(browser_profile, page, view, window)
        _stop_serve_thread(server, serve_thread)
        return "failed"
    finally:
        _QT_LOOP_RUNNING = False
        if heartbeat_timer is not None:
            try:
                heartbeat_timer.stop()
            except Exception:
                pass
        _cancel_pending_main_thread_tasks()
        _close_all_windows_direct(list(_WINDOWS), quit_app=False)
        _release_embedded_browser(browser_profile, page, view, window)
        _SHUTDOWN_BRIDGE = None
        _QT_MAIN_THREAD = None
        _ACTIVE_BRIDGE = None
        _ACTIVE_CAPABILITIES = None
        _ACTIVE_BROWSER_PROFILE = None

    _cleanup_desktop_runtime()
    if not already_serving:
        _stop_serve_thread(server, serve_thread)
        try:
            server.server_close()
        except Exception:
            pass
    return "started"


def protect_config_native_desktop_refusal() -> str:
    """Non-empty diagnostic when --protect-config is active in this process.

    QtWebEngine's Chromium sandbox cannot initialise under an already-applied
    Landlock write boundary and aborts with SIGTRAP.  The native GUI shell is
    therefore deliberately skipped and the caller falls back to the system
    browser, which runs outside this confined process.
    """
    try:
        from .. import isolation
        active = bool(isolation.protected_config_paths())
    except Exception:
        active = False
    if not active:
        return ""
    return (
        "--protect-config: native desktop window unavailable under Landlock "
        "(QtWebEngine sandbox would abort with SIGTRAP); falling back to "
        "browser mode"
    )


def launch(server: Any, url: str, *, project: str | None = None,
           profile: str | None = None, debug: bool = False) -> str:
    """Run the native Tier-1 PySide6 desktop shell for the already-bound `server`.

    Returns ``"started"`` when the window opened and closed cleanly, or
    ``"failed"`` when PySide6 is missing or Qt failed to initialise (the caller
    then falls back to the browser GUI). Never raises.
    """
    global _LAST_LAUNCH_ERROR
    _LAST_LAUNCH_ERROR = ""
    refusal = protect_config_native_desktop_refusal()
    if refusal:
        _LAST_LAUNCH_ERROR = refusal
        return "failed"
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
        refusal = protect_config_native_desktop_refusal()
        if refusal:
            return {"tier": 2, "native": False, "opened": False,
                    "blocking": False, "reason": refusal,
                    "diagnostic": refusal, "skip_auto_open": True,
                    "no_open": True}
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
