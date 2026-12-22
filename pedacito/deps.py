"""Optional extras provisioning (WP-4203A): live status + gated installs.

Pedacito's optional features ship behind extras in ``pyproject.toml``:

    vision      -> Pillow >= 10         (screenshot capture / pixel analysis)
    browser     -> playwright >= 1.40   (headless browser automation)
    keyring     -> keyring >= 25        (OS keychain API-key storage)
    voice       -> faster-whisper >= 1.0 (local speech recognition)
    desktop     -> PySide6 >= 6.7       (native QtWebEngine desktop shell)
    router      -> model2vec >= 0.3 + numpy >= 1.24 (CPU semantic routing)
    full        -> vision + browser + keyring + voice + router + desktop in one step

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
from pathlib import Path

from . import update as update_mod

_DESKTOP_MODULES: tuple[str, ...] = (
    "PySide6",
    "PySide6.QtWebEngineWidgets",
)

# name -> (modules that must import, distribution name for the version, specs)
# The package specs mirror pyproject.toml's [project.optional-dependencies].
_EXTRA_SPECS: dict[str, tuple[str, ...]] = {
    "vision": ("Pillow>=10",),
    "browser": ("playwright>=1.40",),
    "keyring": ("keyring>=25",),
    "voice": ("faster-whisper>=1.0",),
    "desktop": ("PySide6>=6.7",),
    "router": ("model2vec>=0.3", "numpy>=1.24"),
    "full": (
        "Pillow>=10",
        "playwright>=1.40",
        "keyring>=25",
        "faster-whisper>=1.0",
        "model2vec>=0.3",
        "numpy>=1.24",
        "PySide6>=6.7",
    ),
}
_EXTRA_MODULES: dict[str, tuple[str, ...]] = {
    "vision": ("PIL",),
    "browser": ("playwright",),
    "keyring": ("keyring",),
    "voice": ("faster_whisper",),
    "desktop": _DESKTOP_MODULES,
    "router": ("model2vec", "numpy"),
    "full": (
        "PIL",
        "playwright",
        "keyring",
        "faster_whisper",
        "model2vec",
        "numpy",
        *_DESKTOP_MODULES,
    ),
}
_EXTRA_VERSION_DIST: dict[str, str] = {
    "vision": "Pillow",
    "browser": "playwright",
    "keyring": "keyring",
    "voice": "faster-whisper",
    "desktop": "PySide6",
    "router": "model2vec",
    "full": "",            # an aggregate: no single primary version
}

EXTRAS: tuple[str, ...] = (
    "vision",
    "browser",
    "keyring",
    "voice",
    "desktop",
    "router",
    "full",
)

# Required core runtime packages, mirroring [project] dependencies in
# pyproject.toml. These are not optional extras; `pip install --no-deps`
# skips them. Keep the module names and specs in sync with pyproject.toml /
# requirements.txt.
REQUIRED_RUNTIME_DEPS: tuple[tuple[str, str], ...] = (
    ("requests", "requests>=2.31"),
)
_REQUIRED_RUNTIME_SPECS: dict[str, str] = dict(REQUIRED_RUNTIME_DEPS)


def missing_required_runtime_deps() -> list[str]:
    """Import names of required core packages absent from this interpreter.

    Uses importlib spec lookup only, so checking never imports the package and
    never triggers a ModuleNotFoundError traceback by itself.
    """
    return [module for module, _spec in REQUIRED_RUNTIME_DEPS
            if not _module_present(module)]


def required_runtime_deps_message(
        missing: list[str] | tuple[str, ...] | set[str]) -> str:
    """An actionable, non-traceback diagnostic for missing core dependencies."""
    names = [str(name) for name in missing if str(name)]
    specs = [_REQUIRED_RUNTIME_SPECS.get(name, name) for name in names]
    packages = ", ".join(specs) or "required core dependencies"
    python = sys.executable or "python"
    return (
        f"ERROR: Pedacito requires {packages}, but it is not installed in "
        f"this interpreter ({python}).\n"
        "These are core dependencies declared in pyproject.toml and "
        "requirements.txt; `pip install --no-deps` skips them.\n"
        "Install the core dependencies with:\n"
        f"  {python} -m pip install -r requirements.txt\n"
        "or reinstall Pedacito normally (without --no-deps):\n"
        f"  {python} -m pip install pedacito\n"
        "Pedacito does not auto-install packages behind your back."
    )


def is_required_dependency_error(exc: BaseException) -> bool:
    """True when ``exc`` is a ModuleNotFoundError for a required core module."""
    if not isinstance(exc, ModuleNotFoundError):
        return False
    name = str(getattr(exc, "name", "") or "")
    root = name.split(".", 1)[0]
    return root in _REQUIRED_RUNTIME_SPECS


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


_ORIG_FIND_SPEC = importlib.util.find_spec


def _module_present(module: str) -> bool:
    try:
        if importlib.util.find_spec is not _ORIG_FIND_SPEC:
            return importlib.util.find_spec(module) is not None
        if "." in module and module.split(".", 1)[0] not in sys.modules:
            parts = module.split(".")
            spec = importlib.util.find_spec(parts[0])
            if spec is None or not spec.submodule_search_locations:
                return False
            cur_dirs = [Path(loc) for loc in spec.submodule_search_locations]
            for idx, part in enumerate(parts[1:], start=1):
                is_last = idx == len(parts) - 1
                next_dirs: list[Path] = []
                found = False
                for d in cur_dirs:
                    if not d.is_dir():
                        continue
                    if (d / part).is_dir():
                        next_dirs.append(d / part)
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


def _raw_install_method() -> str:
    """Raw install method from update.detect_install_method()."""
    try:
        return update_mod.detect_install_method()
    except Exception:
        return "unknown"


def _install_method() -> str:
    """"pipx" when Pedacito was installed with pipx, else "pip"."""
    return "pipx" if _raw_install_method() == "pipx" else "pip"


def _has_pip() -> bool:
    try:
        return importlib.util.find_spec("pip") is not None
    except (ImportError, ValueError, AttributeError):
        return False


def _install_argv(method: str, specs: tuple[str, ...], *,
                  raw_method: str | None = None) -> tuple[str, ...]:
    """The argv list (shell=False) that installs `specs`.

    pipx: ``pipx inject pedacito <spec>...`` (via ``shutil.which``), so the
    packages land in Pedacito's own pipx venv.
    user-pip: ``<python> -m pip install --user <spec>...``.
    uv-venv (when pip is absent): ``uv pip install --python <python> <spec>...``.
    Otherwise the running interpreter's pip: ``<python> -m pip install <spec>...``.
    """
    if method == "pipx":
        pipx = shutil.which("pipx") or "pipx"
        return tuple([pipx, "inject", "pedacito", *specs])
    if raw_method == "user-pip":
        return tuple([sys.executable, "-m", "pip", "install", "--user", *specs])
    if not _has_pip():
        uv = shutil.which("uv")
        if uv:
            return tuple([uv, "pip", "install", "--python", sys.executable, *specs])
    return tuple([sys.executable, "-m", "pip", "install", *specs])


def _extra_specs(name: str) -> tuple[str, ...]:
    return _EXTRA_SPECS[name]


def _extra_installed(name: str) -> bool:
    return all(_module_present(m) for m in _EXTRA_MODULES[name])


def extra_status(name: str, *, _method: str | None = None,
                 _raw_method: str | None = None) -> ExtraStatus:
    """Status of one extra (an unknown name raises ``ValueError``)."""
    if name not in EXTRAS:
        raise ValueError(
            f"unknown extra {name!r} (extras: {', '.join(EXTRAS)})")
    specs = _extra_specs(name)
    installed = _extra_installed(name)
    version = _installed_version(_EXTRA_VERSION_DIST[name]) if installed else ""
    if _method is None:
        raw_method = _raw_install_method() if _raw_method is None else _raw_method
        method = _install_method() if _raw_method is None else ("pipx" if raw_method == "pipx" else "pip")
    else:
        raw_method = _raw_method
        method = _method
    return ExtraStatus(name=name, installed=installed, version=version,
                       packages=specs, install_method=method,
                       install_argv=_install_argv(method, specs, raw_method=raw_method))


def all_extras_status() -> tuple[ExtraStatus, ...]:
    """Status of every extra, in ``EXTRAS`` order."""
    raw_method = _raw_install_method()
    method = "pipx" if raw_method == "pipx" else "pip"
    return tuple(extra_status(n, _method=method, _raw_method=raw_method) for n in EXTRAS)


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
                  timeout_s: int = 300, on_line=None) -> dict:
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
    raw_method = _raw_install_method()
    method = "pipx" if raw_method == "pipx" else "pip"
    status = extra_status(name, _method=method, _raw_method=raw_method)
    argv = list(status.install_argv)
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

    def _collect(line: str) -> None:
        lines.append(line)
        if on_line is not None:
            try:
                on_line(line)
            except Exception:
                pass

    code = update_mod.run_upgrade(argv, on_line=_collect,
                                  timeout=float(timeout_s))
    if code == 0:
        importlib.invalidate_caches()
    res: dict = {
        "ok": code == 0, "refused": False, "dry_run": False, "name": name,
        "argv": argv, "install_method": method,
        "packages": list(status.packages), "returncode": code,
        "output": "\n".join(lines),
    }
    if code == 0 and name in ("browser", "full"):
        res["post_install_argv"] = [
            sys.executable, "-m", "playwright", "install", "chromium"
        ]
        res["post_install_notice"] = (
            f"Run `{sys.executable} -m playwright install chromium` "
            "to download the Chromium browser binary."
        )
    if code != 0 and raw_method == "user-pip" and update_mod.externally_managed():
        res["pep668_externally_managed"] = True
    return res


# The default CPU router model mirrors pedacito.semantic_router's own default;
# it is duplicated here only so `cache_router_model` stays decoupled from the
# (still stdlib-only, but heavier) routing module at import time.
ROUTER_DEFAULT_MODEL = "minishlab/potion-multilingual-128M"

# A tiny download-only program: import model2vec and fetch the weights into
# the Hugging Face cache. `cache_dir`, when given, is passed as an extra argv
# token and exported as HF_HOME inside the child so the snapshot lands there.
_CACHE_ROUTER_SCRIPT = (
    "import os, sys\n"
    "from model2vec import StaticModel\n"
    "if len(sys.argv) > 2 and sys.argv[2]:\n"
    "    os.environ['HF_HOME'] = sys.argv[2]\n"
    "StaticModel.from_pretrained(sys.argv[1])\n"
)


def _router_importable() -> bool:
    return _module_present("model2vec") and _module_present("numpy")


def cache_router_model(model_name: str = ROUTER_DEFAULT_MODEL,
                       cache_dir: Path | None = None, *,
                       confirm: bool = False, dry_run: bool = False,
                       timeout_s: int = 900) -> dict:
    """Pre-cache a CPU router model's weights for 100% offline routing.

    Never auto-downloads: without ``confirm=True`` this refuses (unless
    ``dry_run``) exactly like ``install_extra``. The download runs a child
    ``<python> -c "from model2vec import StaticModel; ..."`` (``shell=False``)
    so the weights land in the Hugging Face cache; ``cache_dir`` redirects the
    snapshot by exporting ``HF_HOME``. Returns a plain dict and never raises.
    """
    model = str(model_name or ROUTER_DEFAULT_MODEL)
    argv = [sys.executable, "-c", _CACHE_ROUTER_SCRIPT, model]
    if cache_dir is not None:
        argv.append(str(Path(cache_dir).expanduser()))

    if not _router_importable():
        return {"ok": False, "refused": False, "dry_run": bool(dry_run),
                "model": model, "argv": argv, "installed": False,
                "detail": "pedacito[router] (model2vec + numpy) is not "
                          "installed; install it first: "
                          "pip install 'pedacito[router]'"}
    if not confirm and not dry_run:
        return {"ok": False, "refused": True, "model": model, "argv": argv,
                "installed": True,
                "detail": "Pre-caching needs confirmation: pass confirm=True "
                          "(or --yes) to download, or dry_run=True to preview."}
    if dry_run:
        return {"ok": True, "refused": False, "dry_run": True, "model": model,
                "argv": argv, "installed": True}
    lines: list[str] = []
    code = update_mod.run_upgrade(argv, on_line=lines.append,
                                  timeout=float(timeout_s))
    return {"ok": code == 0, "refused": False, "dry_run": False, "model": model,
            "argv": argv, "installed": True, "returncode": code,
            "output": "\n".join(lines)}
