"""Strict reusable subprocess confinement for untrusted grading/build code.

WP-9629 (A4-CONFINEMENT).  This module is the explicit grading boundary used
by eval, benchmark, holdout, and benchmark-invoked build checks.  It is
deliberately stricter than the ordinary per-command sandbox:

* a qualifying native backend is required before any process is spawned;
  missing/weak/disabled backends fail closed with a structured ``blocked``
  result and never fall back to unsandboxed execution;
* on Linux, bubblewrap (bwrap) gets a minimal read-only runtime allowlist
  (never ``--ro-bind / /``), a writable workspace, private HOME/TMP/XDG
  directories, read-only grader/holdout paths, and
  ``--unshare-net --unshare-pid --new-session --die-with-parent``;
* on macOS, a strong Seatbelt profile with an explicit read/write allowlist
  and ``(deny network*)`` is used only when ``sandbox-exec`` is present and
  its deny behavior is proven by a real probe;
* on Windows, ``win_restricted`` is refused because it cannot deny outbound
  network or hide user-readable profile files (an AppContainer-strength
  backend is required);
* the environment is scrubbed of ambient credentials, proxies, personal
  config, and Pedacito instance state;
* timeout/cancel/reap semantics come from :mod:`pedacito.proc` with a new
  session/process group and explicit failure on ``unreaped``.

Normal interactive local use keeps the existing sandbox behavior; callers opt
into this module through explicit strict grading contexts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from . import proc


STRICT_ATTR = "strict_confinement"
_ENV_DISABLE_VARS = ("PEDACITO_CONFINEMENT_DISABLED",
                     "PEDACITO_DISABLE_CONFINEMENT")

_PROXY_MARKER = "PROXY"
_SECRET_MARKERS = (
    "KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL",
    "AUTH", "COOKIE", "PROXY", "SESSION", "PRIVATE",
)
# Ambient variables that identify a personal desktop/session and are never
# needed by a grading child.
_PERSONAL_ENV = frozenset({
    "DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY",
    "XAUTHORITY", "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO",
    "SESSION_MANAGER", "XDG_RUNTIME_DIR", "PULSE_SERVER",
    "PIP_CONFIG_FILE", "NPM_CONFIG_USERCONFIG", "NETRC",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
})
# Safe runtime variables inherited from the caller's scrubbed environment.
_CONFINED_ENV_ALLOW = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ",
    "TERM", "COLORTERM", "NO_COLOR", "FORCE_COLOR", "CI",
    "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV",
    "PYTHONHOME", "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONNOUSERSITE",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
})
_PROBE_CACHE: dict[tuple[str, str], bool] = {}
_PROBE_LOCK = threading.Lock()


class ConfinementUnavailable(RuntimeError):
    """A qualifying strict confinement backend is unavailable or refused."""


@dataclass(frozen=True)
class StrictBackendCapabilities:
    """Capabilities of the strict grading confinement backend."""

    backend: str
    platform: str
    native: bool
    read_allowlist: bool = False
    write_allowlist: bool = False
    network_denied: bool = False
    process_tree_isolated: bool = False
    owner_only_private: bool = False
    detail: str = ""
    unsupported_reason: str = ""

    def to_dict(self) -> dict:
        return {
            "backend": self.backend,
            "platform": self.platform,
            "native": self.native,
            "read_allowlist": self.read_allowlist,
            "write_allowlist": self.write_allowlist,
            "network_denied": self.network_denied,
            "process_tree_isolated": self.process_tree_isolated,
            "owner_only_private": self.owner_only_private,
            "detail": self.detail,
            "unsupported_reason": self.unsupported_reason,
        }


@dataclass
class ConfinedResult:
    """Structured result of :func:`run_confined`.

    ``status`` is one of ``ok``, ``failed``, ``blocked``, ``timeout``,
    ``cancelled``, ``unreaped`` or ``error``.  A ``blocked`` result was
    refused before any subprocess launch (``error`` starts with
    ``confinement-unavailable:``).
    """

    status: str
    backend: str = ""
    rc: int | None = None
    output: str = ""
    stopped: str = ""
    error: str = ""
    elapsed: float = 0.0
    launched: bool = False
    detail: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return (self.launched and self.status == "ok" and self.rc == 0
                and not self.stopped and not self.error)

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"

    @property
    def failed(self) -> bool:
        return not self.ok

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "backend": self.backend,
            "rc": self.rc,
            "output": self.output,
            "stopped": self.stopped,
            "error": self.error,
            "elapsed": self.elapsed,
            "launched": self.launched,
            "detail": dict(self.detail),
        }


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def _is_darwin() -> bool:
    return sys.platform == "darwin" or sys.platform.startswith("darwin")


def _is_windows() -> bool:
    return os.name == "nt" or sys.platform == "win32"


def _platform_name() -> str:
    if _is_windows():
        return "windows"
    if _is_darwin():
        return "darwin"
    if _is_linux():
        return "linux"
    return sys.platform or "unknown"


def _real(path: Path | str) -> Path:
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return Path(os.path.abspath(os.path.expanduser(str(path))))


def _within(child: Path | str, parent: Path | str) -> bool:
    try:
        Path(child).relative_to(Path(parent))
        return True
    except ValueError:
        return False


def is_strict_context(cfg=None, strict: bool | None = None) -> bool:
    """True when ``cfg`` (or an explicit flag) requests strict grading."""
    if strict is True:
        return True
    if cfg is None:
        return False
    return bool(getattr(cfg, STRICT_ATTR, False)
                or getattr(cfg, "_strict_confinement", False))


def mark_strict_context(cfg):
    """Return a shallow copy of ``cfg`` marked for strict confinement."""
    import copy
    out = copy.copy(cfg)
    try:
        setattr(out, STRICT_ATTR, True)
    except Exception:
        pass
    return out


def reset_backend_cache() -> None:
    """Forget cached strict backend probe results (tests/reload helper)."""
    with _PROBE_LOCK:
        _PROBE_CACHE.clear()


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _disabled_by_env(env=None) -> str:
    env_map = os.environ if env is None else env
    for name in _ENV_DISABLE_VARS:
        if _truthy(env_map.get(name)):
            return f"strict confinement disabled by {name}"
    raw = str(env_map.get("PEDACITO_CONFINEMENT", "") or "").strip().lower()
    if raw in ("0", "false", "off", "no", "disabled"):
        return "strict confinement disabled by PEDACITO_CONFINEMENT"
    return ""


def strict_config_refusal(cfg) -> str:
    """Why a caller's ordinary sandbox settings cannot be used for strict
    grading ('' when compatible).  Strict confinement ignores weak settings;
    explicitly disabled/network-enabled settings are refused rather than
    silently downgrading the grading boundary."""
    if cfg is None:
        return ""
    if bool(getattr(cfg, "safe_mode", False)):
        return "safe_mode disables command execution"
    if getattr(cfg, "sandbox", True) is False:
        return "sandbox=false is incompatible with strict grading confinement"
    mode = str(getattr(cfg, "sandbox_mode", "") or "").strip().lower()
    if mode.replace("_", "-") in ("off", "danger", "danger-full-access"):
        return (f"sandbox_mode={mode!r} is incompatible with strict grading "
                "confinement")
    if bool(getattr(cfg, "sandbox_network", False)):
        return ("sandbox_network=true is incompatible with strict grading "
                "confinement (network is always denied)")
    return ""


def _probe_bwrap_strict(bwrap: str) -> bool:
    key = ("bwrap-strict", bwrap)
    with _PROBE_LOCK:
        if key in _PROBE_CACHE:
            return _PROBE_CACHE[key]
    true = shutil.which("true") or "/usr/bin/true"
    argv = [
        bwrap, "--die-with-parent", "--new-session",
        "--unshare-pid", "--unshare-net",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
    ]
    for p in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc"):
        if Path(p).exists():
            argv += ["--ro-bind", p, p]
    argv += ["--", true]
    try:
        done = subprocess.run(argv, capture_output=True, timeout=10,
                              stdin=subprocess.DEVNULL)
        ok = done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    with _PROBE_LOCK:
        _PROBE_CACHE[key] = ok
    return ok


def _probe_seatbelt_strict(exe: str) -> bool:
    """Prove sandbox-exec can start and actually denies a read under a
    profile (profile-behavior negative control)."""
    key = ("seatbelt-strict", exe)
    with _PROBE_LOCK:
        if key in _PROBE_CACHE:
            return _PROBE_CACHE[key]
    ok = False
    td = None
    try:
        td = tempfile.mkdtemp(prefix="pedacito-sb-probe-")
        canary = Path(td) / "canary.txt"
        canary.write_text("confinement-probe\n", encoding="utf-8")
        allowed = Path(td) / "allowed.txt"
        allowed.write_text("allowed-probe\n", encoding="utf-8")
        # Seatbelt matches canonical kernel paths; on macOS tempfile dirs
        # live under /var which is a symlink to /private/var.
        canary_real = Path(os.path.realpath(canary)).as_posix()
        allowed_real = Path(os.path.realpath(allowed)).as_posix()
        q = str(canary_real).replace("\\", "\\\\").replace('"', '\\"')
        profile = (
            "(version 1)\n(allow default)\n"
            "(deny file-read* (literal \"" + q + "\"))\n"
        )
        cat = shutil.which("cat") or "/bin/cat"
        # Positive control: the same profile must allow running cat and
        # reading an unrelated file, proving sandbox-exec itself applied.
        positive = subprocess.run(
            [exe, "-p", profile, "--", cat, allowed_real],
            capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
        r = subprocess.run([exe, "-p", profile, "--", cat, canary_real],
                           capture_output=True, timeout=10,
                           stdin=subprocess.DEVNULL)
        # A denied read must fail (nonzero) and must not echo the canary.
        ok = (positive.returncode == 0
              and b"allowed-probe" in (positive.stdout or b"")
              and r.returncode != 0
              and b"confinement-probe" not in (r.stdout or b""))
    except (OSError, subprocess.SubprocessError):
        ok = False
    finally:
        if td:
            shutil.rmtree(td, ignore_errors=True)
    with _PROBE_LOCK:
        _PROBE_CACHE[key] = ok
    return ok


def available_strict_backends(*, platform: str | None = None,
                              env=None) -> dict[str, StrictBackendCapabilities]:
    """Qualifying strict backends on this (or a simulated) platform.

    Linux: bwrap only.  Landlock is intentionally NOT accepted for strict
    grading (no read allowlist hiding of arbitrary host files).  macOS:
    Seatbelt only after sandbox-exec availability and deny-behavior proof.
    Windows: always refused.
    """
    plat = platform or _platform_name()
    out: dict[str, StrictBackendCapabilities] = {}
    if plat == "linux":
        isolation_ok = True
        try:
            from . import isolation as _isolation
            isolation_ok = bool(_isolation._probe_bwrap())
        except Exception:
            isolation_ok = False
        bwrap = shutil.which("bwrap") if isolation_ok else None
        if bwrap and _probe_bwrap_strict(bwrap):
            out["bwrap"] = StrictBackendCapabilities(
                backend="bwrap", platform="linux", native=True,
                read_allowlist=True, write_allowlist=True,
                network_denied=True, process_tree_isolated=True,
                owner_only_private=True,
                detail="bubblewrap minimal read-only runtime allowlist + "
                       "--unshare-net + private HOME/TMP/XDG")
        else:
            out["bwrap"] = StrictBackendCapabilities(
                backend="bwrap", platform="linux", native=False,
                read_allowlist=True, write_allowlist=True,
                network_denied=True, process_tree_isolated=True,
                owner_only_private=True,
                unsupported_reason=(
                    "bubblewrap (bwrap) is not installed or cannot start "
                    "with a minimal runtime allowlist and network/PID "
                    "namespaces; strict grading refuses Landlock fallback"))
    elif plat == "darwin":
        exe = shutil.which("sandbox-exec")
        if exe and _probe_seatbelt_strict(exe):
            out["seatbelt"] = StrictBackendCapabilities(
                backend="seatbelt", platform="darwin", native=True,
                read_allowlist=True, write_allowlist=True,
                network_denied=True, process_tree_isolated=True,
                owner_only_private=True,
                detail="macOS Seatbelt strict read/write allowlist + "
                       "(deny network*)")
        else:
            out["seatbelt"] = StrictBackendCapabilities(
                backend="seatbelt", platform="darwin", native=False,
                read_allowlist=True, write_allowlist=True,
                network_denied=True, process_tree_isolated=True,
                owner_only_private=True,
                unsupported_reason=(
                    "macOS sandbox-exec is not available or its deny-read "
                    "profile behavior could not be proven"))
    elif plat == "windows":
        out["win_restricted"] = StrictBackendCapabilities(
            backend="win_restricted", platform="windows", native=False,
            read_allowlist=False, write_allowlist=False,
            network_denied=False, process_tree_isolated=False,
            owner_only_private=True,
            unsupported_reason=(
                "win_restricted (Job Object + Low Integrity token) cannot "
                "deny outbound network or hide readable host profile files "
                "without an AppContainer; strict grading is blocked"))
    return out


def select_strict_backend(*, platform: str | None = None, env=None
                          ) -> StrictBackendCapabilities:
    """Return the qualifying strict backend or raise explicitly."""
    plat = platform or _platform_name()
    caps_map = available_strict_backends(platform=plat, env=env)
    order = {"linux": ("bwrap",), "darwin": ("seatbelt",)}.get(plat, ())
    for name in order:
        caps = caps_map.get(name)
        if caps is not None and caps.native:
            return caps
    reasons = [
        f"{name}: {caps.unsupported_reason or 'not native'}"
        for name, caps in sorted(caps_map.items())
    ]
    if not reasons:
        reasons = [f"no strict confinement backend supports {plat}"]
    raise ConfinementUnavailable(
        "confinement-unavailable: " + "; ".join(reasons))


def _runtime_read_roots() -> list[Path]:
    """Minimal host/runtime paths needed to run the interpreter and tools.

    Never includes the host home, cwd, source tree, /tmp, /home, /mnt or a
    broad root bind.  Only system runtime prefixes and the interpreter's own
    prefix are admitted.
    """
    roots: list[Path] = []
    seen: set[str] = set()
    forbidden = {
        Path("/"), Path("/home"), Path("/tmp"), Path("/var/tmp"),
        Path("/mnt"), Path("/var"), Path("/proc"), Path("/dev"),
        Path("/sys"),
    }
    try:
        home = _real(Path.home())
    except Exception:
        home = None

    def add(raw) -> None:
        if not raw:
            return
        try:
            p = _real(raw)
        except Exception:
            return
        key = os.path.normcase(str(p))
        if key in seen:
            return
        if p in forbidden or p == p.parent:
            return
        if home is not None and p == home:
            return
        if not p.exists():
            return
        if any(_within(p, r) for r in roots):
            return
        seen.add(key)
        roots.append(p)

    for p in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/lib32", "/etc"):
        add(p)
    if sys.platform == "darwin":
        # macOS interpreters need the sealed system runtime (dyld cache,
        # system frameworks, locale/timezone metadata). These are read-only
        # OS paths, never user home/data; /System/Volumes/Data and
        # /private/var/folders remain denied.
        for p in (
            "/System/Library",
            "/System/Volumes/Preboot/Cryptexes/OS/System/Library",
            "/Library/Apple/System/Library",
            "/private/var/db/timezone",
            "/private/var/db/dyld",
        ):
            add(p)
    for p in (sys.prefix, sys.base_prefix, Path(sys.executable).parent,
              Path(sys.executable).resolve().parent):
        add(p)
    # PATH directories are admitted only when they live inside an already
    # admitted runtime prefix; arbitrary user/local directories are excluded.
    path_dirs = [d for d in str(os.environ.get("PATH", "") or "").split(
        os.pathsep) if d]
    for entry in path_dirs:
        try:
            ep = _real(entry)
        except Exception:
            continue
        if any(_within(ep, r) for r in roots):
            add(ep)
    return roots


def _under_roots(path: Path | str, roots) -> bool:
    """True when the lexical OR resolved path is inside any root variant."""
    variants: list[Path] = []
    try:
        variants.append(Path(os.path.abspath(str(path))))
    except (OSError, ValueError):
        variants.append(Path(str(path)))
    try:
        variants.append(_real(path))
    except Exception:
        pass
    root_variants: list[Path] = []
    for r in roots or ():
        if r is None:
            continue
        try:
            root_variants.append(Path(os.path.abspath(str(r))))
        except (OSError, ValueError):
            continue
        try:
            root_variants.append(_real(r))
        except Exception:
            pass
    return any(_within(v, rv) for v in variants for rv in root_variants)


def _lexical_abs(raw, base: Path) -> Path:
    p = Path(str(raw)).expanduser()
    if not p.is_absolute():
        p = base / p
    try:
        return Path(os.path.abspath(str(p)))
    except (OSError, ValueError):
        return p


def _executable_candidates(target_argv: list[str], cwd: Path,
                           child_env: dict[str, str]) -> list[Path]:
    """Lexical absolute paths of the host-interpreter/argv[0] executables.

    Candidates are later filtered against untrusted workspace/writable roots
    before any symlink alias or venv root is admitted.  Workspace .venv/bin
    entries are deliberately NOT scanned here: untrusted workspace symlinks
    must never pull external host files or directories into the sandbox.
    """
    out: list[Path] = []

    def add(raw) -> None:
        if not raw:
            return
        p = _lexical_abs(raw, cwd)
        if p not in out:
            out.append(p)

    if target_argv:
        first = str(target_argv[0])
        if os.path.isabs(first) or os.sep in first or (
                os.altsep and os.altsep in first):
            add(first)
        else:
            raw_path = child_env.get("PATH", "")
            found = shutil.which(first, path=raw_path) if raw_path \
                else shutil.which(first)
            add(found)
    try:
        add(sys.executable)
    except Exception:
        pass
    return out


def _venv_roots_for(executables: list[Path], *, forbidden_home: Path | None,
                    untrusted_roots=()) -> list[Path]:
    """Trusted Python venv prefixes (outside untrusted workspace/writable
    roots, containing a pyvenv.cfg) containing executables."""
    roots: list[Path] = []
    seen: set[str] = set()
    for exe in executables:
        if _under_roots(exe, untrusted_roots):
            continue
        cur = exe.parent
        for _ in range(4):
            if _under_roots(cur, untrusted_roots):
                break
            cfg = cur / "pyvenv.cfg"
            try:
                has_cfg = cfg.is_file() and not cfg.is_symlink()
            except OSError:
                has_cfg = False
            if has_cfg:
                try:
                    root = _real(cur)
                except Exception:
                    break
                if _under_roots(root, untrusted_roots):
                    break
                key = os.path.normcase(str(root))
                if key not in seen and root.exists():
                    if forbidden_home is not None and root == forbidden_home:
                        break
                    seen.add(key)
                    roots.append(root)
                break
            if cur == cur.parent:
                break
            cur = cur.parent
    return roots


def _walk_symlinks(path: Path) -> tuple[list[tuple[Path, str]], Path]:
    """Follow a lexical absolute path component-by-component, recording
    every symlink (path, raw target) encountered and returning the final
    non-symlink target path.  Bounded against loops."""
    links: list[tuple[Path, str]] = []
    parts = list(path.parts)
    if not parts:
        return links, path
    cur = Path(parts[0] if parts[0] == os.sep else os.sep)
    pending = parts[1:] if parts[0] == os.sep else parts
    steps = 0
    while pending and steps < 128:
        steps += 1
        comp = pending.pop(0)
        if comp in ("", "."):
            continue
        if comp == "..":
            cur = cur.parent
            continue
        nxt = cur / comp
        try:
            is_link = nxt.is_symlink()
        except OSError:
            is_link = False
        if is_link:
            try:
                target = os.readlink(nxt)
            except OSError:
                cur = nxt
                continue
            links.append((nxt, target))
            tpath = Path(target)
            if tpath.is_absolute():
                cur = Path(os.sep)
                pending = list(tpath.parts[1:]) + pending
            else:
                pending = list(tpath.parts) + pending
        else:
            cur = nxt
    return links, cur


def _exec_mount_args(executables: list[Path], mounted_roots: list[Path]
                     ) -> list[str]:
    """bwrap args that make trusted symlinked interpreter/venv chains
    runnable WITHOUT ever mounting arbitrary external files.

    Only narrow ``--symlink`` aliases are emitted, and only when the final
    non-symlink target is already inside an admitted mounted root (runtime
    prefix, trusted venv prefix, workspace, read-only or private tree).
    Never emits an external ``--ro-bind`` file mount; a chain whose final
    target is outside admitted roots is left unmounted (fail closed)."""
    compat_aliases = {Path("/bin"), Path("/sbin"), Path("/lib"),
                      Path("/lib64"), Path("/lib32")}
    mounted = [_real(r) for r in mounted_roots if r is not None]
    mounted_lex = [Path(os.path.abspath(str(r))) for r in mounted_roots
                   if r is not None]
    all_mounted = [*mounted, *mounted_lex]

    def covered(p: Path) -> bool:
        """Whether this exact destination path already exists via a mounted
        root (lexical path only: do NOT follow the symlink's target here)."""
        if p in compat_aliases:
            return True
        try:
            lex = Path(os.path.abspath(str(p)))
        except (OSError, ValueError):
            lex = p
        if any(_within(lex, r) for r in all_mounted):
            return True
        return any(_within(p, r) for r in all_mounted)

    link_args: list[str] = []
    seen_links: set[str] = set()
    for exe in executables:
        links, final = _walk_symlinks(exe)
        # Ensure the final target is inside an admitted root; otherwise do
        # not admit any part of this chain.
        if not covered(final):
            continue
        for link_path, target in links:
            if covered(link_path):
                continue
            key = os.path.normcase(str(link_path))
            if key in seen_links:
                continue
            seen_links.add(key)
            link_args += ["--symlink", target, str(link_path)]
    return link_args


def _validate_writable(path: Path) -> Path:
    p = _real(path)
    forbidden = {
        Path("/"), Path("/home"), Path("/tmp"), Path("/var"), Path("/mnt"),
        Path("/usr"), Path("/etc"), Path("/proc"), Path("/dev"), Path("/sys"),
    }
    try:
        home = _real(Path.home())
    except Exception:
        home = None
    if p in forbidden or p == p.parent:
        raise ValueError(f"refusing overly broad writable confinement root {p}")
    if home is not None and p == home:
        raise ValueError(f"refusing host home as writable confinement root {p}")
    if not p.exists():
        raise ValueError(f"confinement root does not exist: {p}")
    if not p.is_dir():
        raise ValueError(f"confinement root is not a directory: {p}")
    return p


def _dedupe_real(paths) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for raw in paths or ():
        if raw is None or str(raw).strip() == "":
            continue
        p = _real(raw)
        key = os.path.normcase(str(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _looks_secret_key(name: str) -> bool:
    upper = str(name or "").upper()
    if upper in ("NO_PROXY",):
        return True
    return any(m in upper for m in _SECRET_MARKERS) or _PROXY_MARKER in upper


def _scrub_explicit_env(raw: dict | None) -> dict[str, str]:
    """Trusted caller-provided env additions, still stripped of secret/proxy
    names, personal session variables, Pedacito instance state, and host
    HOME/TMP/XDG overrides (the private tree always wins)."""
    out: dict[str, str] = {}
    forbidden_overrides = {
        "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMPDIR", "TMP",
        "TEMP", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
        "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    }
    for key, value in (raw or {}).items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        upper = key.upper()
        if upper in forbidden_overrides or upper in _PERSONAL_ENV:
            continue
        if _looks_secret_key(upper):
            continue
        if upper.startswith(("PEDACITO_", "AWS_", "AZURE_", "GOOGLE_",
                             "GCP_", "GH_", "GITHUB_", "HF_", "HUGGINGFACE_",
                             "ANTHROPIC_", "OPENAI_", "SSH_", "DOCKER_",
                             "KUBE_")):
            continue
        out[key] = value
    return out


def _scrubbed_base_env() -> dict[str, str]:
    """Allowlisted inherited environment for the confined child."""
    out: dict[str, str] = {}
    for key in _CONFINED_ENV_ALLOW:
        if key not in os.environ:
            continue
        if _looks_secret_key(key) or key.upper() in _PERSONAL_ENV:
            continue
        val = os.environ.get(key)
        if isinstance(val, str):
            out[key] = val
    # Locale overrides in the ambient environment (LC_*).
    for key, val in os.environ.items():
        upper = key.upper()
        if upper.startswith("LC_") and not _looks_secret_key(key) \
                and isinstance(val, str):
            out[key] = val
    return out


def _build_child_env(private_root: Path, home: Path, tmp_dir: Path,
                     explicit: dict | None) -> dict[str, str]:
    env = _scrubbed_base_env()
    env.update(_scrub_explicit_env(explicit))
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / ".config"),
        "LOCALAPPDATA": str(home / ".local" / "share"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_RUNTIME_DIR": str(private_root / "run"),
        "TMPDIR": str(tmp_dir),
        "TMP": str(tmp_dir),
        "TEMP": str(tmp_dir),
        "HOME_ISOLATED": "1",
        "PEDC_STRICT_CONFINEMENT": "1",
        "NO_COLOR": "1",
        "TERM": "dumb",
        "PAGER": "cat",
        "GIT_PAGER": "cat",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    })
    return env


def _create_private_tree(root: Path) -> tuple[Path, Path, Path]:
    base = Path(tempfile.gettempdir())
    private = Path(tempfile.mkdtemp(prefix="pedacito-confined-", dir=str(base)))
    try:
        if os.name != "nt":
            os.chmod(private, 0o700)
        for name in ("home", "tmp", "run", "home/.config", "home/.cache",
                     "home/.local/share", "home/.local/state"):
            d = private / name
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name != "nt":
                os.chmod(d, 0o700)
        home = private / "home"
        tmp_dir = private / "tmp"
        return private, home, tmp_dir
    except Exception:
        shutil.rmtree(private, ignore_errors=True)
        raise


def _bwrap_compat_aliases() -> list[str]:
    """Bind the usual merged-/usr compatibility symlinks (/bin, /lib, ...)."""
    args: list[str] = []
    for alias in ("/bin", "/sbin", "/lib", "/lib64", "/lib32"):
        p = Path(alias)
        try:
            if p.is_symlink():
                target = os.readlink(alias)
                args += ["--symlink", target, alias]
            elif p.exists():
                args += ["--ro-bind", alias, alias]
        except OSError:
            continue
    return args


def _bwrap_argv(bwrap: str, *, workspace: Path,
                writable_roots: list[Path], read_only_paths: list[Path],
                private_root: Path, cwd: Path, argv: list[str],
                runtime_roots: list[Path],
                exec_mount_args: list[str] | None = None,
                workspace_read_only: bool = False) -> list[str]:
    args = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-ipc",
        "--unshare-uts",
        "--cap-drop", "ALL",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        *_bwrap_compat_aliases(),
    ]
    # Minimal read-only runtime allowlist: never `--ro-bind / /`.
    for p in runtime_roots:
        args += ["--ro-bind", str(p), str(p)]
    # Symlink aliases / final executable targets outside the runtime roots
    # (narrow: only the symlink chain paths, never their whole parent home).
    args += list(exec_mount_args or ())
    # Writable workspace and explicit writable roots.
    write_roots = [
        p for p in writable_roots
        if not (workspace_read_only and _real(p) == _real(workspace))
    ]
    for p in write_roots:
        args += ["--bind", str(p), str(p)]
    # Private HOME/TMP/XDG tree (under /tmp, re-bound after the tmpfs).
    args += ["--bind", str(private_root), str(private_root)]
    # Read-only grader/holdout paths come after writable binds (last wins).
    for p in read_only_paths:
        args += ["--ro-bind", str(p), str(p)]
    # Existing guarded workspace state stays read-only; missing paths can be
    # created where the operation explicitly needs them (e.g. git init).
    guarded = (".git", ".pedacito", ".pedacito.toml", "pedacito.toml",
               ".pedacitoignore")
    for name in guarded:
        g = workspace / name
        if (g.exists() or g.is_symlink()) and g not in read_only_paths:
            args += ["--ro-bind", str(g), str(g)]
    # Only the explicit writable mounts stay writable: the container root and
    # /tmp parent tmpfs are read-only so arbitrary paths outside the
    # workspace/private tree are refused by the kernel too.
    args += ["--remount-ro", "/", "--remount-ro", "/tmp"]
    args += ["--chdir", str(cwd), "--", *argv]
    return args


def _seatbelt_quote(value: Path | str) -> str:
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _seatbelt_canonical(p: Path) -> str:
    s = str(p)
    if not _is_darwin():
        return s
    if s == "/tmp":
        return "/private/tmp"
    if s.startswith("/tmp/"):
        return "/private" + s
    if s == "/var":
        return "/private/var"
    if s.startswith("/var/"):
        return "/private" + s
    return s


def build_seatbelt_profile(*, workspace: Path,
                           writable_roots: list[Path],
                           read_only_paths: list[Path],
                           private_root: Path,
                           runtime_roots: list[Path],
                           workspace_read_only: bool = False) -> str:
    """Strong Seatbelt profile: explicit read/write allowlists, deny network.

    Write roots are exactly the caller's ``writable_roots`` plus the private
    tree (never hardcoded workspace); ``workspace_read_only`` removes the
    workspace from writable roots.  Inner read-only paths and existing guarded
    workspace paths get trailing write denials (last-match-wins)."""
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        '(deny file-read* (subpath "/"))',
        '(deny file-write* (subpath "/"))',
        # macOS dyld/Python realpath() traverses ancestors by metadata and
        # reads the root directory entry; metadata exposes no file contents,
        # and literal "/" grants no file below the allowlisted roots.
        "(allow file-read-metadata)",
        '(allow file-read* (literal "/"))',
    ]
    read_roots = [*runtime_roots, workspace, *writable_roots,
                  *read_only_paths, private_root]
    if workspace_read_only:
        read_roots.append(workspace)
    seen: set[str] = set()
    for p in read_roots:
        sp = _seatbelt_canonical(_real(p))
        if sp in seen:
            continue
        seen.add(sp)
        lines.append(f"(allow file-read* (subpath {_seatbelt_quote(sp)}))")
    write_roots = [*writable_roots, private_root]
    if workspace_read_only:
        try:
            ws_real = _real(workspace)
            write_roots = [p for p in write_roots if _real(p) != ws_real]
        except Exception:
            pass
    wseen: set[str] = set()
    for p in write_roots:
        sp = _seatbelt_canonical(_real(p))
        if sp in wseen:
            continue
        wseen.add(sp)
        lines.append(
            f"(allow file-read* file-write* (subpath {_seatbelt_quote(sp)}))")
    # Standard device nodes and system metadata required by interpreters.
    lines.append(
        '(allow file-read* file-write* (literal "/dev/null") '
        '(literal "/dev/zero") (literal "/dev/urandom") '
        '(literal "/dev/random"))')
    # Trailing write denials for read-only paths and guarded workspace state
    # inside a writable workspace/writable root (last matching rule wins).
    deny_writes: list[Path] = [*read_only_paths]
    if workspace_read_only:
        deny_writes.insert(0, workspace)
    for name in (".git", ".pedacito", ".pedacito.toml", "pedacito.toml",
                 ".pedacitoignore"):
        g = workspace / name
        try:
            if g.exists() or g.is_symlink():
                deny_writes.append(g)
        except OSError:
            continue
    dseen: set[str] = set()
    for p in deny_writes:
        if p is None:
            continue
        try:
            sp = _seatbelt_canonical(_real(p))
        except Exception:
            continue
        if sp in dseen:
            continue
        dseen.add(sp)
        lines.append(
            f"(deny file-write* (subpath {_seatbelt_quote(sp)}))")
    lines.append("(deny network*)")
    return "\n".join(lines)


def run_confined(
    argv,
    *,
    root,
    timeout: float | None,
    cwd=None,
    read_only_paths=(),
    writable_roots=(),
    env=None,
    require_strong: bool = True,
    cfg=None,
    workspace_read_only: bool = False,
    max_output: int = 8000,
    cancel_event: threading.Event | None = None,
    shell: bool = False,
    idle_timeout: float = 0,
) -> ConfinedResult:
    """Run ``argv`` inside a strict confinement boundary.

    A missing/weak/disabled backend, or an explicitly unsafe grading config
    (``sandbox=false``, ``sandbox_mode=off/danger-full-access``,
    ``sandbox_network=true``), returns a ``blocked`` result BEFORE any
    subprocess is launched.  There is intentionally no unsandboxed fallback.
    """
    started = time.monotonic()
    if not require_strong:
        return ConfinedResult(
            status="blocked", stopped="blocked",
            error=("confinement-unavailable: weak confinement modes are not "
                   "accepted for strict grading"))
    disabled = _disabled_by_env(os.environ)
    if not disabled and isinstance(env, dict):
        disabled = _disabled_by_env({**os.environ, **env})
    if disabled:
        return ConfinedResult(
            status="blocked", stopped="blocked",
            error=f"confinement-unavailable: {disabled}")
    refusal = strict_config_refusal(cfg)
    if refusal:
        return ConfinedResult(
            status="blocked", stopped="blocked",
            error=f"confinement-unavailable: {refusal}")
    try:
        caps = select_strict_backend()
    except ConfinementUnavailable as exc:
        return ConfinedResult(
            status="blocked", stopped="blocked", error=str(exc))
    except Exception as exc:  # fail closed on any capability probe failure
        return ConfinedResult(
            status="blocked", stopped="blocked",
            error=f"confinement-unavailable: backend probe failed: {exc}")

    if isinstance(argv, (str, bytes, os.PathLike)):
        if not shell:
            return ConfinedResult(
                status="blocked", backend=caps.backend, stopped="blocked",
                error=("confinement-unavailable: argv must be a list unless "
                       "shell mode wraps an explicit verify command"))
        command = os.fsdecode(argv)
        target_argv = [shutil.which("sh") or "/bin/sh", "-c", command]
    else:
        target_argv = [str(a) for a in (argv or ())]
        if shell:
            target_argv = [shutil.which("sh") or "/bin/sh", "-c",
                           proc.join_command(target_argv)]
    if not target_argv or not target_argv[0]:
        return ConfinedResult(
            status="blocked", backend=caps.backend, stopped="blocked",
            error="confinement-unavailable: empty command")

    try:
        workspace = _validate_writable(root)
    except ValueError as exc:
        return ConfinedResult(
            status="blocked", backend=caps.backend, stopped="blocked",
            error=f"confinement-unavailable: {exc}")
    cwd_path = _real(cwd) if cwd is not None else workspace
    if not cwd_path.exists():
        return ConfinedResult(
            status="blocked", backend=caps.backend, stopped="blocked",
            error=f"confinement-unavailable: cwd does not exist: {cwd_path}")

    try:
        ro_paths = []
        for raw in read_only_paths or ():
            if raw is None or str(raw).strip() == "":
                continue
            rp = _real(raw)
            if rp.exists():
                ro_paths.append(rp)
        ro_paths = _dedupe_real(ro_paths)
        rw_paths = [workspace]
        if not workspace_read_only:
            for raw in writable_roots or ():
                p = _validate_writable(raw)
                rw_paths.append(p)
        else:
            # Workspace is read-only; explicit writable_roots may still be
            # given for private scratch locations.
            for raw in writable_roots or ():
                p = _validate_writable(raw)
                rw_paths.append(p)
            if workspace not in ro_paths:
                ro_paths.insert(0, workspace)
        rw_paths = _dedupe_real(rw_paths)
        if workspace_read_only:
            rw_paths = [p for p in rw_paths if p != workspace]
    except ValueError as exc:
        return ConfinedResult(
            status="blocked", backend=caps.backend, stopped="blocked",
            error=f"confinement-unavailable: {exc}")

    if not any(_within(cwd_path, p) for p in [*rw_paths, *ro_paths]):
        return ConfinedResult(
            status="blocked", backend=caps.backend, stopped="blocked",
            error=f"confinement-unavailable: cwd {cwd_path} is outside the "
                  "confined workspace/read-only paths")

    private_root = home = tmp_dir = None
    try:
        private_root, home, tmp_dir = _create_private_tree(workspace)
        child_env = _build_child_env(private_root, home, tmp_dir,
                                     env if isinstance(env, dict) else None)
        runtime_roots = _runtime_read_roots()
        try:
            _home = _real(Path.home())
        except Exception:
            _home = None
        _untrusted_roots = [workspace, *rw_paths]
        _executables = _executable_candidates(
            target_argv, cwd_path, child_env)
        _trusted_executables = [
            p for p in _executables
            if not _under_roots(p, _untrusted_roots)
        ]
        for _vroot in _venv_roots_for(
                _trusted_executables, forbidden_home=_home,
                untrusted_roots=_untrusted_roots):
            if not any(_within(_vroot, r) for r in runtime_roots):
                runtime_roots.append(_vroot)
        _mounted_for_exec = [
            *runtime_roots,
            *rw_paths,
            *ro_paths,
            private_root,
        ]
        _exec_mounts = _exec_mount_args(
            _trusted_executables, _mounted_for_exec)
        if caps.backend == "bwrap":
            bwrap = shutil.which("bwrap")
            if not bwrap:
                return ConfinedResult(
                    status="blocked", stopped="blocked",
                    error="confinement-unavailable: bwrap disappeared")
            wrapped = _bwrap_argv(
                bwrap, workspace=workspace,
                writable_roots=rw_paths,
                read_only_paths=ro_paths,
                private_root=private_root,
                cwd=cwd_path, argv=target_argv,
                runtime_roots=runtime_roots,
                exec_mount_args=_exec_mounts,
                workspace_read_only=workspace_read_only)
        elif caps.backend == "seatbelt":
            exe = shutil.which("sandbox-exec")
            if not exe:
                return ConfinedResult(
                    status="blocked", stopped="blocked",
                    error=("confinement-unavailable: sandbox-exec "
                           "disappeared"))
            profile = build_seatbelt_profile(
                workspace=workspace, writable_roots=rw_paths,
                read_only_paths=ro_paths, private_root=private_root,
                runtime_roots=runtime_roots,
                workspace_read_only=workspace_read_only)
            wrapped = [exe, "-p", profile, "--", *target_argv]
        else:
            return ConfinedResult(
                status="blocked", stopped="blocked",
                error=f"confinement-unavailable: unsupported strict backend "
                      f"{caps.backend!r}")

        # proc.run enforces timeout/cancel, output bounds, and process-group
        # kill/reap. `sandbox_mode="read-only"` disables proc.run's host
        # guarded-path reaper here; the strict wrapper mounts guard rails
        # read-only (and git init needs to create .git on request).
        rc, out, stopped, elapsed = proc.run(
            wrapped, cwd=workspace, timeout=timeout,
            idle_timeout=idle_timeout, shell=False, max_output=max_output,
            env=child_env, cancel_event=cancel_event,
            windows_sandbox=False, sandbox_mode="read-only",
            bin_dirs=None)
        launched = (stopped != "error"
                    and not (rc is None and stopped == "cancelled"
                             and out == ""))
        if stopped == "timeout":
            status = "timeout"
        elif stopped == "cancelled":
            status = "cancelled"
        elif stopped == "unreaped":
            status = "unreaped"
        elif stopped == "error" or rc is None:
            status = "error"
        elif stopped:
            status = "failed"
        elif rc == 0:
            status = "ok"
        else:
            status = "failed"
        # bwrap/Seatbelt launch failures can surface as a nonzero rc with a
        # backend diagnostic instead of an OSError; treat those as errors so
        # callers never mistake them for a code test failure/pass.
        low_out = (out or "").lstrip().lower()
        if caps.backend == "bwrap" and status == "failed" \
                and low_out.startswith("bwrap:"):
            status = "error"
            stopped = "error"
            launched = False
        error = ""
        if status in ("blocked", "error"):
            error = out.strip() or "confined process failed to launch"
        return ConfinedResult(
            status=status, backend=caps.backend,
            rc=rc if status not in ("blocked", "error") else None,
            output=out or "", stopped=stopped, error=error,
            elapsed=elapsed if elapsed is not None else time.monotonic() - started,
            launched=launched,
            detail={"backend": caps.backend, "workspace": str(workspace),
                    "private_root": str(private_root)})
    except Exception as exc:
        return ConfinedResult(
            status="blocked", backend=caps.backend, stopped="blocked",
            error=f"confinement-unavailable: confinement setup failed: {exc}")
    finally:
        if private_root is not None:
            shutil.rmtree(private_root, ignore_errors=True)


def confinement_blocked_output(output: str) -> bool:
    """True when an output string carries an explicit strict-confinement
    refusal/block/timeout/cancelled/unreaped/error (callers stop/repair-fail)."""
    low = (output or "").lower()
    return ("confinement-unavailable" in low
            or "confinement blocked" in low
            or "confinement timeout" in low
            or "confinement timed out" in low
            or "confinement cancelled" in low
            or "confinement unreaped" in low
            or "confinement error" in low
            or "strict confinement timed out" in low
            or ("strict confinement" in low and "blocked" in low))


__all__ = [
    "ConfinementUnavailable", "ConfinedResult", "StrictBackendCapabilities",
    "available_strict_backends", "build_seatbelt_profile",
    "confinement_blocked_output", "is_strict_context", "mark_strict_context",
    "reset_backend_cache", "run_confined", "select_strict_backend",
    "strict_config_refusal",
]
