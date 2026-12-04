"""Optional extras provisioning (WP-4203A): live status + gated installs.

Pedacito's optional features ship behind extras in ``pyproject.toml``:

    vision      -> Pillow >= 10         (screenshot capture / pixel analysis)
    browser     -> playwright >= 1.40   (headless browser automation)
    keyring     -> keyring >= 25        (OS keychain API-key storage)
    desktop     -> pywebview >= 5.0     (native OS WebView shell; Qt on Linux)
    desktop-qt  -> pywebview[qt] >= 5.0 (native desktop shell with Qt WebEngine)
    desktop-gtk -> pywebview[gtk] >= 5.0 (native desktop shell with GTK/WebKit2)
    full        -> vision + browser + keyring in one step

This module reports, for each extra, whether its packages are importable in
the current interpreter, the version of the primary package, and the exact
argv list that would install it. Installation is deliberately confirmation
gated: ``install_extra`` refuses without ``confirm=True`` unless ``dry_run``
is set, so neither the CLI nor the GUI can trigger a package install behind
the user's back.

Local-first by construction: no network call and no subprocess runs at import
time. The only subprocess is the install itself (or ``pipx list --json`` when
install-method detection cannot tell otherwise), always an argv list executed
with ``shell=False`` -- the only form safe on Windows too. The install argv is
built the same way ``pedacito update`` upgrades: ``pipx inject pedacito ...``
when Pedacito was installed with pipx, otherwise ``<python> -m pip install ...``.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import shutil
import sys
from dataclasses import dataclass

from . import update as update_mod

_DESKTOP_SPEC: tuple[str, ...] = (
    ("pywebview[qt]>=5.0",)
    if sys.platform.startswith("linux")
    else ("pywebview>=5.0",)
)
_LINUX_QT_MODULES: tuple[str, ...] = (
    "PyQt6.QtWebEngineWidgets",
    "PySide6.QtWebEngineWidgets",
    "PyQt5.QtWebEngineWidgets",
)

# name -> (modules that must import, distribution name for the version, specs)
# The package specs mirror pyproject.toml's [project.optional-dependencies].
_EXTRA_SPECS: dict[str, tuple[str, ...]] = {
    "vision": ("Pillow>=10",),
    "browser": ("playwright>=1.40",),
    "keyring": ("keyring>=25",),
    "voice": ("faster-whisper>=1.0",),
    "desktop": _DESKTOP_SPEC,
    "desktop-qt": ("pywebview[qt]>=5.0",),
    "desktop-gtk": ("pywebview[gtk]>=5.0",),
    "full": ("Pillow>=10", "playwright>=1.40", "keyring>=25"),
}
_EXTRA_MODULES: dict[str, tuple[str, ...]] = {
    "vision": ("PIL",),
    "browser": ("playwright",),
    "keyring": ("keyring",),
    "voice": ("faster_whisper",),
    "desktop": ("webview",),
    "desktop-qt": ("webview", "PyQt6.QtWebEngineWidgets"),
    "desktop-gtk": ("webview", "gi"),
    "full": ("PIL", "playwright", "keyring"),
}
_EXTRA_VERSION_DIST: dict[str, str] = {
    "vision": "Pillow",
    "browser": "playwright",
    "keyring": "keyring",
    "voice": "faster-whisper",
    "desktop": "pywebview",
    "desktop-qt": "pywebview",
    "desktop-gtk": "pywebview",
    "full": "",            # an aggregate: no single primary version
}

EXTRAS: tuple[str, ...] = (
    "vision",
    "browser",
    "keyring",
    "voice",
    "desktop",
    "desktop-qt",
    "desktop-gtk",
    "full",
)


@dataclass(frozen=True)
class ExtraStatus:
    """Live status of one optional extra.

    ``installed`` is True only when every package the extra needs imports in
    the running interpreter; ``version`` is the installed version of the
    primary distribution ("" for the aggregate ``full`` extra or when missing).
    ``install_method`` is "pipx" or "pip" and ``install_argv`` is the exact
    argv list (always ``shell=False``) that would install the extra.
    """

    name: str
    installed: bool
    version: str
    packages: tuple[str, ...]
    install_method: str
    install_argv: tuple[str, ...]


def _module_present(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def _installed_version(dist: str) -> str:
    if not dist:
        return ""
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return ""


def _install_method() -> str:
    """"pipx" when Pedacito was installed with pipx, else "pip"."""
    try:
        method = update_mod.detect_install_method()
    except Exception:
        method = "unknown"
    return "pipx" if method == "pipx" else "pip"


def _install_argv(method: str, specs: tuple[str, ...]) -> tuple[str, ...]:
    """The argv list (shell=False) that installs `specs`.

    pipx: ``pipx inject pedacito <spec>...`` (via ``shutil.which``), so the
    packages land in Pedacito's own pipx venv. Otherwise the running
    interpreter's pip: ``<python> -m pip install <spec>...``.
    """
    if method == "pipx":
        pipx = shutil.which("pipx") or "pipx"
        return tuple([pipx, "inject", "pedacito", *specs])
    return tuple([sys.executable, "-m", "pip", "install", *specs])


def _extra_specs(name: str) -> tuple[str, ...]:
    if name == "desktop" and sys.platform.startswith("linux"):
        return ("pywebview[qt]>=5.0",)
    return _EXTRA_SPECS[name]


def _extra_installed(name: str) -> bool:
    if name == "desktop-qt":
        return _module_present("webview") and any(
            _module_present(m) for m in _LINUX_QT_MODULES
        )
    if name == "desktop" and sys.platform.startswith("linux"):
        return _module_present("webview") and (
            any(_module_present(m) for m in _LINUX_QT_MODULES)
            or _module_present("gi")
        )
    return all(_module_present(m) for m in _EXTRA_MODULES[name])


def extra_status(name: str) -> ExtraStatus:
    """Status of one extra (an unknown name raises ``ValueError``)."""
    if name not in EXTRAS:
        raise ValueError(
            f"unknown extra {name!r} (extras: {', '.join(EXTRAS)})")
    specs = _extra_specs(name)
    installed = _extra_installed(name)
    version = _installed_version(_EXTRA_VERSION_DIST[name]) if installed else ""
    method = _install_method()
    return ExtraStatus(name=name, installed=installed, version=version,
                       packages=specs, install_method=method,
                       install_argv=_install_argv(method, specs))


def all_extras_status() -> tuple[ExtraStatus, ...]:
    """Status of every extra, in ``EXTRAS`` order."""
    return tuple(extra_status(n) for n in EXTRAS)


def status_to_dict(status: ExtraStatus) -> dict:
    """The JSON-safe form of one ``ExtraStatus`` (paths and argv as lists)."""
    return {
        "name": status.name,
        "installed": status.installed,
        "version": status.version,
        "packages": list(status.packages),
        "install_method": status.install_method,
        "install_argv": list(status.install_argv),
    }


def install_extra(name: str, *, confirm: bool = False, dry_run: bool = False,
                  timeout_s: int = 300) -> dict:
    """Install one extra, always ``shell=False``, always confirmation-gated.

    Without ``confirm=True`` this refuses (unless ``dry_run``) and returns a
    ``refused`` result instead of spawning anything. ``dry_run=True`` returns
    the exact argv list that would run, with nothing executed. The real install
    streams its combined stdout/stderr through ``update.run_upgrade`` (which
    bounds the wall-clock ``timeout_s`` and stops the whole tree on timeout).
    Returns a plain dict (never raises for an unknown-name validation error,
    which surfaces as ``ok=False``).
    """
    if name not in EXTRAS:
        return {"ok": False, "refused": False, "name": name,
                "detail": f"unknown extra {name!r} "
                          f"(extras: {', '.join(EXTRAS)})"}
    status = extra_status(name)
    argv = list(status.install_argv)
    method = status.install_method
    if not confirm and not dry_run:
        return {"ok": False, "refused": True, "name": name,
                "argv": argv, "install_method": method,
                "packages": list(status.packages),
                "detail": "Installation needs confirmation: pass confirm=True "
                          "(or --yes) to install, or dry_run=True to preview."}
    if dry_run:
        return {"ok": True, "refused": False, "dry_run": True, "name": name,
                "argv": argv, "install_method": method,
                "packages": list(status.packages)}
    lines: list[str] = []
    code = update_mod.run_upgrade(argv, on_line=lines.append,
                                  timeout=float(timeout_s))
    return {"ok": code == 0, "refused": False, "dry_run": False, "name": name,
            "argv": argv, "install_method": method,
            "packages": list(status.packages), "returncode": code,
            "output": "\n".join(lines)}
