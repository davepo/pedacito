"""Read-only IDE / local MCP / optional runtime auto-detection (WP-91003).

This module is pure stdlib, deterministic and side-effect free unless the
caller explicitly invokes :func:`enable_integration`:

* :func:`detect_integrations` only inspects the filesystem, the injected
  environment / executable resolver and the live config. It NEVER downloads or
  installs anything, NEVER starts a background process, NEVER opens a network
  connection and NEVER broadens permissions.
* :func:`enable_integration` records a sticky, explicit opt-in under the
  user's state directory (or returns step-by-step guidance for an editor /
  runtime). It only accepts a tiny allow-list of kinds and ids and never
  installs editors, Node.js, TypeScript or MCP servers.

Core isolation invariant: Pedacito's offline Python coding surface has no
dependency on VS Code, Zed, Node.js, TypeScript or any MCP server. Disabling
or removing every optional integration leaves the offline Python core 100 %
intact; the payload reports this explicitly in ``core``.

Detection is testable without touching the real machine: inject ``env``
(mapping), ``which`` (callable or mapping), ``roots`` (home-like directories
to scan for user-level app/extension paths), ``platform_name`` and optional
``versions`` / ``runner`` for runtime version probes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import fileio

SUPPORTED_EDITORS = ("vscode", "zed")
SUPPORTED_KINDS = ("editor", "mcp", "runtime")
SUPPORTED_RUNTIMES = ("node", "typescript")
OPT_IN_FILENAME = "integrations_opt_in.json"
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

NODE_MIN_VERSION = "18.0.0"
TYPESCRIPT_MIN_VERSION = "5.0.0"

# Human-facing opt-in destinations. These are informational only: detection
# never opens a browser and enabling never downloads/installs anything.
_EDITOR_META: dict[str, dict[str, Any]] = {
    "vscode": {
        "name": "VS Code",
        "opt_in_url": "https://code.visualstudio.com/docs/editor/command-line",
        "extension_id": "pedacito.pedacito",
        "executables": ("code", "code.cmd", "code.exe"),
        "hint_en": (
            "Optional: install/enable the Pedacito extension in VS Code and "
            "point it at `pedacito acp` (or run `pedacito ide enable editor "
            "vscode`). Pedacito never downloads or installs it automatically."
        ),
        "hint_es": (
            "Opcional: instala/activa la extensión de Pedacito en VS Code y "
            "apúntala a `pedacito acp` (o ejecuta `pedacito ide enable editor "
            "vscode`). Pedacito nunca la descarga ni la instala automáticamente."
        ),
    },
    "zed": {
        "name": "Zed",
        "opt_in_url": "https://zed.dev/docs/extensions/developing-extensions",
        "extension_id": "pedacito",
        "executables": ("zed", "zed.exe", "zeditor"),
        "hint_en": (
            "Optional: install/enable the Pedacito ACP extension in Zed and "
            "select the Pedacito interpreter/agent (or run `pedacito ide enable "
            "editor zed`). Pedacito never downloads or installs it automatically."
        ),
        "hint_es": (
            "Opcional: instala/activa la extensión ACP de Pedacito en Zed y "
            "selecciona el intérprete/agente Pedacito (o ejecuta `pedacito ide "
            "enable editor zed`). Pedacito nunca la descarga ni la instala "
            "automáticamente."
        ),
    },
}


def _default_env() -> Mapping[str, str]:
    return os.environ


def _which_resolver(which: Any) -> Callable[[str], str]:
    if callable(which):
        return lambda name: str(which(name) or "")
    if isinstance(which, Mapping):
        return lambda name: str(which.get(name) or "")
    return lambda name: str(shutil.which(name) or "")


def _roots_list(roots: Iterable[Any] | None, env: Mapping[str, str]) -> list[Path]:
    if roots is not None:
        out = []
        for item in roots:
            if item is None:
                continue
            try:
                out.append(Path(str(item)).expanduser())
            except (OSError, ValueError):
                continue
        if out:
            return out
    home = str(env.get("HOME") or env.get("USERPROFILE")
               or os.path.expanduser("~") or "")
    return [Path(home)] if home else []


def _platform(platform_name: str | None, env: Mapping[str, str]) -> str:
    raw = str(platform_name or env.get("PEDACITO_PLATFORM")
               or sys.platform or "").lower()
    if raw.startswith("win") or raw == "nt":
        return "windows"
    if raw == "darwin" or raw.startswith("mac"):
        return "darwin"
    return "linux"


def _exists(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _dir_exists(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _first_existing(candidates: Iterable[Path]) -> str:
    for path in candidates:
        if _exists(path):
            try:
                return str(path)
            except (OSError, ValueError):
                return str(path)
    return ""


def _editor_candidates(editor_id: str, roots: list[Path],
                       platform_name: str,
                       *, include_system: bool = True) -> list[Path]:
    out: list[Path] = []
    for root in roots:
        if editor_id == "vscode":
            out.extend([
                root / ".local" / "bin" / ("code.cmd" if platform_name == "windows"
                                           else "code"),
                root / "bin" / ("code.cmd" if platform_name == "windows"
                                else "code"),
                root / "usr" / "bin" / "code",
                root / "usr" / "local" / "bin" / "code",
                root / "snap" / "bin" / "code",
                root / "AppData" / "Local" / "Programs" / "Microsoft VS Code"
                / "Code.exe",
                root / "AppData" / "Local" / "Programs" / "Microsoft VS Code"
                / "bin" / "code.cmd",
                root / "Applications" / "Visual Studio Code.app" / "Contents"
                / "Resources" / "app" / "bin" / "code",
                root / "Applications" / "Visual Studio Code.app" / "Contents"
                / "MacOS" / "Electron",
            ])
        elif editor_id == "zed":
            out.extend([
                root / ".local" / "bin" / ("zed.exe" if platform_name == "windows"
                                           else "zed"),
                root / "bin" / ("zed.exe" if platform_name == "windows"
                                else "zed"),
                root / "AppData" / "Local" / "Programs" / "Zed" / "Zed.exe",
                root / "AppData" / "Local" / "Zed" / "Zed.exe",
                root / "Applications" / "Zed.app" / "Contents" / "MacOS" / "zed",
                root / "usr" / "bin" / "zed",
                root / "usr" / "local" / "bin" / "zed",
            ])
    if not include_system:
        return out
    if platform_name == "windows":
        drive = "C" + ":"
        out.extend([
            Path(drive + "/Program Files/Microsoft VS Code/Code.exe")
            if editor_id == "vscode" else
            Path(drive + "/Program Files/Zed/Zed.exe"),
        ])
    elif platform_name == "darwin":
        out.append(
            Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code")
            if editor_id == "vscode" else
            Path("/Applications/Zed.app/Contents/MacOS/zed"))
    else:
        if editor_id == "vscode":
            out.extend([
                Path("/usr/bin/code"), Path("/usr/local/bin/code"),
                Path("/snap/bin/code"), Path("/opt/visual-studio-code/bin/code"),
            ])
        else:
            out.extend([
                Path("/usr/bin/zed"), Path("/usr/local/bin/zed"),
                Path("/opt/zed/bin/zed"),
            ])
    return out


def _editor_extension_dirs(editor_id: str, roots: list[Path],
                           platform_name: str) -> list[Path]:
    out: list[Path] = []
    for root in roots:
        if editor_id == "vscode":
            out.extend([
                root / ".vscode" / "extensions",
                root / ".vscode-server" / "extensions",
                root / "AppData" / "Roaming" / "Code" / "User" / "extensions",
                root / "Library" / "Application Support" / "Code" / "extensions",
            ])
        elif editor_id == "zed":
            out.extend([
                root / ".local" / "share" / "zed" / "extensions" / "installed",
                root / ".config" / "zed" / "extensions" / "installed",
                root / "Library" / "Application Support" / "Zed" / "extensions"
                / "installed",
                root / "AppData" / "Roaming" / "Zed" / "extensions" / "installed",
                root / "AppData" / "Local" / "Zed" / "extensions" / "installed",
            ])
    return out


def _has_extension_marker(editor_id: str, dirs: Iterable[Path]) -> bool:
    """True when an installed Pedacito extension marker/manifest is present."""
    for base in dirs:
        if not _dir_exists(base):
            continue
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries[:200]:
            name = entry.name.lower()
            if "pedacito" in name:
                return True
            try:
                if not entry.is_dir():
                    if name == "extensions.json":
                        try:
                            if "pedacito" in entry.read_text(
                                    encoding="utf-8", errors="replace").lower():
                                return True
                        except OSError:
                            pass
                    continue
                manifest = entry / "package.json"
                if _exists(manifest):
                    try:
                        data = json.loads(manifest.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        data = {}
                    if isinstance(data, dict):
                        ident = " ".join(str(data.get(k) or "") for k in
                                         ("name", "publisher", "displayName"))
                        if "pedacito" in ident.lower():
                            return True
                for marker in ("pedacito.json", "pedacito.toml"):
                    if _exists(entry / marker):
                        return True
            except OSError:
                continue
    return False


def _parse_version(raw: str) -> tuple[int, int, int] | None:
    text = str(raw or "").strip()
    m = re.search(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3) or 0)
    return (major, minor, patch)


def _version_tuple(text: str) -> tuple[int, int, int]:
    parsed = _parse_version(text)
    return parsed or (0, 0, 0)


def _run_version(argv: list[str], runner: Callable[[list[str]], str] | None) -> str:
    if runner is not None:
        try:
            return str(runner(argv) or "").strip()
        except Exception:
            return ""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=2.0, check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    out = str(getattr(proc, "stdout", "") or "").strip() if proc else ""
    if not out:
        out = str(getattr(proc, "stderr", "") or "").strip()
    return out.splitlines()[0].strip() if out else ""


def _runtime_guidance(kind: str, status: str, version: str,
                      min_version: str) -> tuple[str, str]:
    label = "Node.js" if kind == "node" else "TypeScript"
    install_en = ("install Node.js " + min_version + "+ yourself with your "
                  "normal package manager or from nodejs.org"
                  if kind == "node" else
                  "install TypeScript " + min_version + "+ yourself on demand "
                  "(for example `npm install -g typescript` or a project-local "
                  "devDependency)")
    install_es = ("instala Node.js " + min_version + "+ tú mismo con tu gestor "
                  "de paquetes habitual o desde nodejs.org"
                  if kind == "node" else
                  "instala TypeScript " + min_version + "+ tú mismo bajo demanda "
                  "(por ejemplo `npm install -g typescript` o como dependencia "
                  "de desarrollo local del proyecto)")
    opt_en = ("Only if you opt in to an optional {label}-based integration; "
              "Pedacito's offline Python core works fully without it and "
              "never downloads or installs it automatically.")
    opt_es = ("Solo si activas una integración opcional basada en {label}; el "
              "núcleo Python sin conexión de Pedacito funciona completo sin "
              "ella y nunca la descarga ni la instala automáticamente.")
    if status == "present":
        en = (f"{label} {version} is available. Optional {label} integrations "
              "can be enabled on demand from Settings -> Integrations or "
              "`pedacito ide enable`; Pedacito never starts background "
              "installs.")
        es = (f"{label} {version} está disponible. Las integraciones "
              f"opcionales de {label} se pueden activar bajo demanda en "
              "Ajustes -> Integraciones o con `pedacito ide enable`; Pedacito "
              "nunca inicia instalaciones en segundo plano.")
        return en, es
    if status == "incompatible":
        en = (f"{label} {version or 'version unknown'} is incompatible "
              f"(needs {min_version}+). {opt_en.format(label=label)} "
              f"If you choose that integration, {install_en}.")
        es = (f"{label} {version or 'versión desconocida'} es incompatible "
              f"(se necesita {min_version}+). {opt_es.format(label=label)} "
              f"Si eliges esa integración, {install_es}.")
        return en, es
    en = (f"{label} is not installed (optional). "
          f"{opt_en.format(label=label)} "
          f"If you choose that integration, {install_en}.")
    es = (f"{label} no está instalado (opcional). "
          f"{opt_es.format(label=label)} "
          f"Si eliges esa integración, {install_es}.")
    return en, es


def _detect_runtime(kind: str, which_fn: Callable[[str], str],
                    versions: Mapping[str, str] | None,
                    runner: Callable[[list[str]], str] | None,
                    roots: list[Path]) -> dict:
    if kind == "node":
        names = ("node", "node.exe")
        meta_flag = "--version"
        min_version = NODE_MIN_VERSION
    else:
        names = ("tsc", "tsc.cmd", "tsc.exe")
        meta_flag = "--version"
        min_version = TYPESCRIPT_MIN_VERSION
    exe = ""
    for name in names:
        resolved = which_fn(name)
        if resolved:
            exe = str(resolved)
            break
    if not exe:
        # Project-local tsc binaries are a valid, explicit presence signal.
        for root in roots:
            for rel in (("node_modules", ".bin", "tsc"),
                        ("node_modules", ".bin", "tsc.cmd")):
                candidate = root.joinpath(*rel)
                if _exists(candidate):
                    exe = str(candidate)
                    break
            if exe:
                break
    if not exe:
        en, es = _runtime_guidance(kind, "missing", "", min_version)
        return {
            "status": "missing", "version": "", "executable": "",
            "min_version": min_version, "optional": True,
            "guidance_en": en, "guidance_es": es,
        }
    version = ""
    if isinstance(versions, Mapping):
        raw = versions.get(kind)
        if raw:
            version = str(raw).strip()
    if not version:
        raw = _run_version([exe, meta_flag], runner)
        parsed = _parse_version(raw)
        version = ".".join(str(x) for x in parsed) if parsed else ""
    parsed = _parse_version(version)
    if parsed is None:
        status = "incompatible"
        version = ""
    elif parsed < _version_tuple(min_version):
        status = "incompatible"
    else:
        status = "present"
    en, es = _runtime_guidance(kind, status, version, min_version)
    return {
        "status": status,
        "version": version,
        "executable": exe,
        "min_version": min_version,
        "optional": True,
        "guidance_en": en,
        "guidance_es": es,
    }


def _load_opt_in(path: Path | None = None) -> dict:
    state = {"editors": {}, "mcp": {}, "runtime": {}}
    if path is None:
        path = _default_state_path()
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw or "{}")
    except (OSError, ValueError):
        return state
    if not isinstance(data, dict):
        return state
    for key in ("editors", "mcp", "runtime"):
        val = data.get(key)
        if isinstance(val, dict):
            state[key] = {str(k): bool(v) for k, v in val.items() if v is True}
    return state


def _default_state_path() -> Path:
    try:
        from . import instance_paths
        base = Path(instance_paths.user_state_dir())
    except Exception:
        try:
            from . import config as config_mod
            base = Path(config_mod.USER_STATE_DIR)
        except Exception:
            base = Path.home() / ".pedacito"
    return base / OPT_IN_FILENAME


def _save_opt_in(state: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    text = json.dumps(state, indent=2, sort_keys=True)
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        fileio._os_replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _cfg_opt_in(cfg: Any, kind: str, ident: str) -> bool:
    if cfg is None:
        return False
    for attr in ("integrations", "integration_opt_in", "editor_integrations"):
        value = getattr(cfg, attr, None)
        if isinstance(value, Mapping):
            bucket = value.get(kind)
            if isinstance(bucket, Mapping) and bucket.get(ident):
                return True
            if value.get(ident) is True:
                return True
    return False


def _named_mcp_specs(cfg: Any) -> dict[str, dict]:
    raw = getattr(cfg, "mcp_servers", None) if cfg is not None else None
    out: dict[str, dict] = {}
    if isinstance(raw, Mapping):
        for name, body in raw.items():
            sname = str(name).strip()
            if not sname or not isinstance(body, Mapping):
                continue
            enabled = bool(body.get("enabled", True))
            transport = "http" if str(body.get("url") or "").strip() else "stdio"
            if not str(body.get("command") or "").strip() \
                    and not str(body.get("url") or "").strip():
                continue
            out[sname] = {
                "id": sname,
                "name": sname,
                "configured": True,
                "enabled": enabled,
                "trusted": bool(body.get("trusted", False)),
                "transport": transport,
                "source": "config",
            }
    elif isinstance(raw, (list, tuple)):
        for idx, cmd in enumerate(raw, start=1):
            text = str(cmd or "").strip()
            if not text:
                continue
            try:
                from . import mcp as mcp_mod
                names = mcp_mod.server_names([text])
                sname = next(iter(names), f"mcp-{idx}")
            except Exception:
                argv = text.split()
                sname = Path(argv[-1]).stem.lower() if argv else f"mcp-{idx}"
            out.setdefault(str(sname), {
                "id": str(sname),
                "name": str(sname),
                "configured": True,
                "enabled": True,
                "trusted": False,
                "transport": "stdio",
                "source": "legacy_config",
            })
    return out


def _detect_unconfigured_mcp(roots: list[Path], project_root: Path | None,
                             seen: set[str]) -> list[dict]:
    """Detect inert local MCP config files (e.g. `.mcp.json`) as candidates.

    Only reads small JSON files and never starts a server. Configured servers
    always take precedence; candidates are reported with configured=False so a
    click can opt in explicitly.
    """
    candidates: list[Path] = []
    bases = list(roots)
    if project_root is not None:
        bases.insert(0, Path(project_root))
    for base in bases:
        for rel in ((".mcp.json",), ("mcp.json",), (".cursor", "mcp.json"),
                    (".vscode", "mcp.json"),
                    (".config", "mcp", "servers.json")):
            candidates.append(base.joinpath(*rel))
    out: dict[str, dict] = {}
    for path in candidates:
        if not _exists(path):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(servers, Mapping):
            continue
        for name, body in list(servers.items())[:50]:
            sname = str(name).strip()
            if not sname or sname in seen or sname in out:
                continue
            transport = "http" if isinstance(body, Mapping) and \
                str(body.get("url") or "").strip() else "stdio"
            out[sname] = {
                "id": sname,
                "name": sname,
                "configured": False,
                "enabled": True,
                "trusted": False,
                "transport": transport,
                "source": str(path),
            }
    return list(out.values())


def detect_integrations(cfg: Any = None, *, env: Mapping[str, str] | None = None,
                        which: Any = None, roots: Iterable[Any] | None = None,
                        platform_name: str | None = None,
                        versions: Mapping[str, str] | None = None,
                        runner: Callable[[list[str]], str] | None = None,
                        project_root: Any = None,
                        opt_in_path: Any = None) -> dict:
    """Return the read-only integration detection payload.

    Shape (stable contract for CLI and GUI)::

        {
          "ok": True,
          "editors": [{id, name, installed, path, configured,
                       extension_installed, enabled, opt_in_url,
                       hint_en, hint_es}],
          "mcp_servers": [{id, name, configured, enabled, trusted,
                           transport, source}],
          "runtime": {
            "node": {status, version, executable, min_version, optional,
                     guidance_en, guidance_es},
            "typescript": {...},
          },
          "core": {"offline_python": True, ...},
          "downloads_triggered": False,
          "permissions_broadened": False,
          "read_only": True,
        }

    ``status`` is strictly one of ``present | missing | incompatible``.
    """
    env_map = _default_env() if env is None else dict(env)
    which_fn = _which_resolver(which)
    roots_injected = roots is not None
    home_roots = _roots_list(roots, env_map)
    platform_now = _platform(platform_name, env_map)
    try:
        state = _load_opt_in(Path(opt_in_path) if opt_in_path else None)
    except Exception:
        state = {"editors": {}, "mcp": {}, "runtime": {}}

    editors: list[dict] = []
    for eid in SUPPORTED_EDITORS:
        meta = _EDITOR_META[eid]
        exe = ""
        for name in meta["executables"]:
            found = which_fn(name)
            if found:
                exe = found
                break
        if not exe:
            exe = _first_existing(_editor_candidates(
                eid, home_roots, platform_now,
                include_system=not roots_injected))
        installed = bool(exe)
        ext_installed = _has_extension_marker(
            eid, _editor_extension_dirs(eid, home_roots, platform_now))
        opted_in = bool(state.get("editors", {}).get(eid)
                        or _cfg_opt_in(cfg, "editor", eid))
        configured = bool(opted_in or ext_installed)
        editors.append({
            "id": eid,
            "name": meta["name"],
            "installed": installed,
            "path": exe,
            "configured": configured,
            "extension_installed": ext_installed,
            "enabled": opted_in,
            "opt_in_url": meta["opt_in_url"],
            "opt_in_hint": meta["hint_en"],
            "opt_in_hint_es": meta["hint_es"],
            "extension_id": meta["extension_id"],
            "hint_en": meta["hint_en"],
            "hint_es": meta["hint_es"],
        })

    configured_mcp = _named_mcp_specs(cfg)
    for name, row in configured_mcp.items():
        row["enabled"] = bool(row.get("enabled", True)
                              or state.get("mcp", {}).get(name)
                              or _cfg_opt_in(cfg, "mcp", name))
        row["opted_in"] = bool(state.get("mcp", {}).get(name)
                               or _cfg_opt_in(cfg, "mcp", name))
    seen_mcp = set(configured_mcp)
    project_path = None
    if project_root is not None:
        try:
            project_path = Path(str(project_root)).expanduser()
        except (OSError, ValueError):
            project_path = None
    extra_mcp = _detect_unconfigured_mcp(home_roots, project_path, seen_mcp)
    mcp_servers = [configured_mcp[n] for n in sorted(configured_mcp)]
    mcp_servers.extend(sorted(extra_mcp, key=lambda row: row["id"]))

    runtime = {
        "node": _detect_runtime("node", which_fn, versions, runner, home_roots),
        "typescript": _detect_runtime(
            "typescript", which_fn, versions, runner, home_roots),
    }
    for kind in SUPPORTED_RUNTIMES:
        runtime[kind]["opted_in"] = bool(state.get("runtime", {}).get(kind)
                                         or _cfg_opt_in(cfg, "runtime", kind))
    core = {
        "offline_python": True,
        "python_only_core": True,
        "requires_node": False,
        "requires_typescript": False,
        "requires_editor": False,
        "optional_integrations_isolated": True,
        "downloads_triggered": False,
        "permissions_broadened": False,
    }
    return {
        "ok": True,
        "editors": editors,
        "mcp_servers": mcp_servers,
        "runtime": runtime,
        "core": core,
        "downloads_triggered": False,
        "permissions_broadened": False,
        "read_only": True,
    }


def _safe_id(ident: Any) -> str:
    text = str(ident or "").strip()
    if not text or not _ID_RE.match(text):
        return ""
    return text


def enable_integration(kind: str, id: str = "", cfg: Any = None, *,
                       state_path: Any = None, opt_in_path: Any = None,
                       env: Mapping[str, str] | None = None,
                       which: Any = None, roots: Iterable[Any] | None = None,
                       platform_name: str | None = None,
                       versions: Mapping[str, str] | None = None,
                       runner: Callable[[list[str]], str] | None = None) -> dict:
    """Explicit, sticky one-click opt-in for one integration.

    * ``editor`` (``vscode`` / ``zed``): records opt-in state and returns the
      ACP/config guidance. Never downloads or installs anything.
    * ``mcp`` (an existing configured named server): records opt-in state and
      returns a safe config fragment (``enabled = true``; ``trusted`` is
      NEVER broadened).
    * ``runtime`` (``node`` / ``typescript``): records on-demand intent and
      returns the present/missing/incompatible guidance; never installs.

    Unknown kinds/ids and unsafe tokens are refused with
    ``{"ok": False, "refused": True, ...}`` and no state is written.
    """
    ident = id
    effective_state = state_path if state_path is not None else opt_in_path
    kind_norm = str(kind or "").strip().lower()
    ident_norm = _safe_id(ident)
    if kind_norm not in SUPPORTED_KINDS:
        return {
            "ok": False, "refused": True, "kind": kind_norm, "id": str(ident or ""),
            "detail": f"unknown integration kind {kind!r}; expected one of "
                      f"{', '.join(SUPPORTED_KINDS)}",
            "detail_es": f"tipo de integración desconocido {kind!r}; se espera "
                         f"{', '.join(SUPPORTED_KINDS)}",
            "downloads_triggered": False, "permissions_broadened": False,
        }
    if not ident_norm:
        return {
            "ok": False, "refused": True, "kind": kind_norm, "id": str(ident or ""),
            "detail": "integration id is missing or unsafe",
            "detail_es": "falta el id de la integración o no es seguro",
            "downloads_triggered": False, "permissions_broadened": False,
        }
    state = _load_opt_in(Path(effective_state) if effective_state else None)

    if kind_norm == "editor":
        if ident_norm not in SUPPORTED_EDITORS:
            return {
                "ok": False, "refused": True, "kind": kind_norm, "id": ident_norm,
                "detail": f"unsupported editor {ident_norm!r}; supported: "
                          f"{', '.join(SUPPORTED_EDITORS)}",
                "detail_es": f"editor no soportado {ident_norm!r}; soportados: "
                             f"{', '.join(SUPPORTED_EDITORS)}",
                "downloads_triggered": False, "permissions_broadened": False,
            }
        detected = detect_integrations(
            cfg=cfg, env=env, which=which, roots=roots,
            platform_name=platform_name, versions=versions, runner=runner,
            opt_in_path=effective_state)
        row = next((e for e in detected["editors"]
                    if e["id"] == ident_norm), {})
        meta = _EDITOR_META[ident_norm]
        state.setdefault("editors", {})[ident_norm] = True
        try:
            _save_opt_in(state, Path(effective_state) if effective_state else
                         _default_state_path())
        except OSError as exc:
            return {
                "ok": False, "refused": False, "kind": kind_norm,
                "id": ident_norm,
                "detail": f"could not persist opt-in state: "
                          f"{type(exc).__name__}",
                "downloads_triggered": False,
                "permissions_broadened": False,
            }
        acp_command = "pedacito acp"
        return {
            "ok": True,
            "kind": "editor",
            "id": ident_norm,
            "name": meta["name"],
            "enabled": True,
            "installed": bool(row.get("installed")),
            "extension_installed": bool(row.get("extension_installed")),
            "action": "opt_in_guidance",
            "downloads_triggered": False,
            "permissions_broadened": False,
            "opt_in_url": meta["opt_in_url"],
            "hint_en": meta["hint_en"],
            "hint_es": meta["hint_es"],
            "config": {
                "editor": ident_norm,
                "extension_id": meta["extension_id"],
                "command": "pedacito",
                "args": ["acp"],
                "acpCommand": acp_command,
                "transport": "stdio",
                "autoInstall": False,
                "downloadsTriggered": False,
            },
        }

    if kind_norm == "mcp":
        servers = _named_mcp_specs(cfg)
        spec = servers.get(ident_norm)
        if spec is None:
            return {
                "ok": False, "refused": True, "kind": kind_norm, "id": ident_norm,
                "detail": f"no configured MCP server named {ident_norm!r}; add "
                          "one to [mcp_servers.<name>] first",
                "detail_es": f"no hay un servidor MCP configurado llamado "
                             f"{ident_norm!r}; añádelo primero a "
                             "[mcp_servers.<name>]",
                "downloads_triggered": False, "permissions_broadened": False,
            }
        state.setdefault("mcp", {})[ident_norm] = True
        try:
            _save_opt_in(state, Path(effective_state) if effective_state else
                         _default_state_path())
        except OSError as exc:
            return {
                "ok": False, "refused": False, "kind": kind_norm,
                "id": ident_norm,
                "detail": f"could not persist opt-in state: "
                          f"{type(exc).__name__}",
                "downloads_triggered": False,
                "permissions_broadened": False,
            }
        return {
            "ok": True,
            "kind": "mcp",
            "id": ident_norm,
            "name": ident_norm,
            "enabled": True,
            "configured": True,
            "transport": spec.get("transport", "stdio"),
            "trusted": bool(spec.get("trusted", False)),
            "action": "enable_server",
            "downloads_triggered": False,
            "permissions_broadened": False,
            "config": {
                "name": ident_norm,
                "enabled": True,
                # Never widen trust/permissions on a one-click opt-in.
                "trusted": bool(spec.get("trusted", False)),
                "requires_permission_for_untrusted": True,
            },
            "hint_en": (
                "Opted in to the existing local MCP server. Requests still go "
                "through the permission broker unless the server was already "
                "marked trusted; no server was downloaded or installed."
            ),
            "hint_es": (
                "Servidor MCP local existente activado. Las peticiones siguen "
                "pasando por el gestor de permisos salvo que el servidor ya "
                "estuviera marcado como de confianza; no se descargó ni "
                "instaló ningún servidor."
            ),
        }

    # kind == "runtime" (node | typescript)
    if ident_norm not in SUPPORTED_RUNTIMES:
        return {
            "ok": False, "refused": True, "kind": kind_norm, "id": ident_norm,
            "detail": f"unsupported runtime {ident_norm!r}; supported: "
                      f"{', '.join(SUPPORTED_RUNTIMES)}",
            "detail_es": f"entorno de ejecución no soportado {ident_norm!r}; "
                         f"soportados: {', '.join(SUPPORTED_RUNTIMES)}",
            "downloads_triggered": False, "permissions_broadened": False,
        }
    home_roots = _roots_list(roots, _default_env() if env is None else dict(env))
    runtime_row = _detect_runtime(
        ident_norm, _which_resolver(which), versions, runner, home_roots)
    state.setdefault("runtime", {})[ident_norm] = True
    try:
        _save_opt_in(state, Path(effective_state) if effective_state else
                     _default_state_path())
    except OSError as exc:
        return {
            "ok": False, "refused": False, "kind": kind_norm, "id": ident_norm,
            "detail": f"could not persist opt-in state: {type(exc).__name__}",
            "downloads_triggered": False, "permissions_broadened": False,
        }
    return {
        "ok": True,
        "kind": "runtime",
        "id": ident_norm,
        "enabled": True,
        "status": runtime_row["status"],
        "version": runtime_row["version"],
        "min_version": runtime_row["min_version"],
        "action": "on_demand_guidance",
        "guidance_en": runtime_row["guidance_en"],
        "guidance_es": runtime_row["guidance_es"],
        "downloads_triggered": False,
        "permissions_broadened": False,
        "installed": False,
        "config": {
            "runtime": ident_norm,
            "onDemandOnly": True,
            "autoInstall": False,
        },
    }


__all__ = [
    "SUPPORTED_EDITORS",
    "SUPPORTED_RUNTIMES",
    "NODE_MIN_VERSION",
    "TYPESCRIPT_MIN_VERSION",
    "OPT_IN_FILENAME",
    "detect_integrations",
    "enable_integration",
]
