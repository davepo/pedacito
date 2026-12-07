"""Optional native desktop shell for `pedacito gui` (WP-8304).

`pedacito[desktop]` ships the pure-Python **PySide6** (QtWebEngine) stack — LGPL
wheels on Windows, macOS and Linux, zero Node.js. `PySide6` is imported LAZILY
inside functions, never at module top level: importing `pedacito`,
`pedacito.cli` and `pedacito.gui.server` must never pull `PySide6` (or the old
`webview`) into `sys.modules`, so the cold-import budget stays green without the
extra installed. Availability probes use ``importlib.util.find_spec`` only.

`launch_desktop(...)` runs the 3-tier launch ladder:

  * **Tier 1** — `pedacito[desktop]` installed: a native `QMainWindow` +
    `QWebEngineView` shell over the loopback HTTP/SSE GUI (a blocking Qt event
    loop on the caller's thread).
  * **Tier 2** — no `[desktop]` extra but a Chromium-family browser is found:
    launch it in frameless app mode ``<browser> --app=<url>`` (`shell=False`).
  * **Tier 3** — fallback (or an explicit ``--browser``): the default system
    browser tab (`webbrowser.open`), unchanged from the legacy behaviour.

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
from urllib.parse import urlsplit

__all__ = [
    "find_app_mode_browser",
    "launch_app_mode",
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


def _find_spec(module: str) -> bool:
    """True when `module` is importable, without importing it."""
    try:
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


# --- 3-tier launch ladder: Tier 2 (app-mode browser) ---------------------------

_LINUX_APP_BROWSERS = (
    "google-chrome", "google-chrome-stable", "chromium",
    "chromium-browser", "microsoft-edge", "msedge", "brave-browser", "brave",
)

_MACOS_APP_BROWSERS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
)

# (env var, relative path) pairs resolved against the standard Windows roots.
_WINDOWS_APP_BROWSERS = (
    ("PROGRAMFILES", "Google/Chrome/Application/chrome.exe"),
    ("PROGRAMFILES", "Microsoft/Edge/Application/msedge.exe"),
    ("PROGRAMFILES(X86)", "Google/Chrome/Application/chrome.exe"),
    ("PROGRAMFILES(X86)", "Microsoft/Edge/Application/msedge.exe"),
    ("PROGRAMFILES", "BraveSoftware/Brave-Browser/Application/brave.exe"),
    ("PROGRAMFILES(X86)", "BraveSoftware/Brave-Browser/Application/brave.exe"),
    ("LOCALAPPDATA", "Google/Chrome/Application/chrome.exe"),
    ("LOCALAPPDATA", "Microsoft/Edge/Application/msedge.exe"),
    ("LOCALAPPDATA", "BraveSoftware/Brave-Browser/Application/brave.exe"),
)

_WINDOWS_APP_PATH_NAMES = ("msedge", "chrome", "chromium", "brave")

# `--app=<url>` may only ever point at the local GUI: the HTTP server binds a
# loopback interface, so a non-loopback or non-HTTP URL is refused before a
# browser process is spawned with it.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})


def _is_loopback_url(url: str) -> bool:
    """True when `url` is an http(s) URL on a loopback host."""
    try:
        parts = urlsplit(str(url))
    except (TypeError, ValueError):
        return False
    if parts.scheme.lower() not in _ALLOWED_URL_SCHEMES:
        return False
    host = (parts.hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def find_app_mode_browser() -> str | None:
    """The first detected Chromium-family browser binary for ``--app`` mode.

    Cross-platform and subprocess-free: Linux probes ``$PATH``, macOS checks the
    standard ``/Applications`` bundles, Windows resolves ``Program Files`` /
    ``Program Files (x86)`` / ``%LOCALAPPDATA%`` (then ``$PATH``). Returns the
    binary path or ``None``.
    """
    if sys.platform == "win32":
        for env, rel in _WINDOWS_APP_BROWSERS:
            base = os.environ.get(env)
            if not base:
                continue
            candidate = os.path.join(base, *rel.split("/"))
            if os.path.isfile(candidate):
                return candidate
        for name in _WINDOWS_APP_PATH_NAMES:
            found = shutil.which(name)
            if found:
                return found
        return None
    if sys.platform == "darwin":
        for candidate in _MACOS_APP_BROWSERS:
            if os.path.isfile(candidate):
                return candidate
        return None
    for name in _LINUX_APP_BROWSERS:
        found = shutil.which(name)
        if found:
            return found
    return None


def launch_app_mode(url: str, *, browser: str | None = None) -> bool:
    """Launch `url` in a frameless Chromium-family browser via ``--app=<url>``.

    Uses ``subprocess.Popen(argv, shell=False)``. Returns True when a browser
    was found and spawned, False otherwise. Never raises.
    """
    if not _is_loopback_url(url):
        return False
    binary = browser or find_app_mode_browser()
    if not binary:
        return False
    argv = [binary, f"--app={url}"]
    try:
        subprocess.Popen(
            argv, shell=False, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=(os.name == "posix"))
        return True
    except Exception:
        return False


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


def _show_edit_menu(view: Any, actions: list[Any], pos: Any = None) -> None:
    """Pop `actions` up as a native menu (QMenu when available, else the view's
    ``show_context_menu`` hook so the logic unit-tests without PySide6)."""
    qmenu_cls = _qt_menu_class()
    if qmenu_cls is not None:
        menu = qmenu_cls(view)
        for idx, act in enumerate(actions):
            if idx == 3:
                add_sep = getattr(menu, "addSeparator", None)
                if callable(add_sep):
                    add_sep()
            menu.addAction(act)
        global_pos = (view.mapToGlobal(pos)
                      if callable(getattr(view, "mapToGlobal", None)) else pos)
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
        view.setUrl(QUrl(url))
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


def close_windows() -> int:
    """Close every open native desktop window without importing PySide6 eagerly.

    Called by ``pedacito.gui.server.shutdown_server`` when the user clicks Exit
    inside the standalone desktop shell. Returns the number of windows closed.
    """
    closed = 0
    for win in list(_WINDOWS):
        close_fn = getattr(win, "close", None)
        if callable(close_fn):
            try:
                close_fn()
                closed += 1
            except Exception:
                pass
    _WINDOWS.clear()
    # Ask the running Qt event loop to exit (postable from any thread).
    widgets = sys.modules.get("PySide6.QtWidgets")
    if widgets is not None:
        app_cls = getattr(widgets, "QApplication", None)
        if app_cls is not None and callable(getattr(app_cls, "instance", None)):
            try:
                app = app_cls.instance()
                if app is not None:
                    app.quit()
            except Exception:
                pass
    return closed


# --- Tier 1: the native PySide6 shell ------------------------------------------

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
    global _LAST_LAUNCH_ERROR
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
        if callable(getattr(app, "setDesktopFileName", None)):
            app.setDesktopFileName(_DESKTOP_APP_ID)
        if icon_path:
            app.setWindowIcon(QIcon(icon_path))

        window = QMainWindow()
        window.setWindowTitle("Pedacito")

        view = QWebEngineView(window)
        _install_desktop_page(view, debug=debug)
        window.setCentralWidget(view)
        # Start serving before the page navigates, so the first request cannot
        # race a not-yet-running HTTP thread.
        serve_thread = threading.Thread(target=server.serve_forever,
                                        name="pedacito-desktop-server",
                                        daemon=True)
        serve_thread.start()
        view.setUrl(QUrl(url))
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
    """The 3-tier desktop launch ladder (see the module docstring).

    Returns structured info::

        {"tier": 1|2|3, "native": bool, "opened": bool, "blocking": bool,
         "reason": str, "browser": str | None}

    Tier 1 blocks until the window closes and has already shut the server down
    (``blocking=True``); Tiers 2 and 3 are non-blocking and the caller keeps
    serving on its own thread. Never raises.
    """
    detail = ""
    if not browser_only:
        available, reason = desktop_available()
        if available:
            result = launch(server, url, project=project, profile=profile,
                            debug=debug)
            if result == "started":
                return {"tier": 1, "native": True, "opened": True,
                        "blocking": True, "reason": "", "browser": None}
            detail = last_launch_error() or reason
        else:
            detail = reason
        binary = find_app_mode_browser()
        if binary is not None and launch_app_mode(url, browser=binary):
            return {"tier": 2, "native": False, "opened": True,
                    "blocking": False, "reason": "", "browser": binary}
    else:
        detail = "explicit --browser"
    return {"tier": 3, "native": False, "opened": False,
            "blocking": False, "reason": detail, "browser": None}
