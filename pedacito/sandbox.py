"""OS-level sandbox for commands the model (or its edits) cause to run.

    argv, note = sandbox.wrap(argv, cfg, root)      # then run argv as usual

On by default (`sandbox = true`). A wrapped command can read the filesystem but
write only to the project and a private temporary directory; `.git/`,
`.pedacito/` and the project config stay read-only (a command must not plant a
git hook or rewrite its own guard rails); the user's secret directories
(`~/.ssh`, `~/.aws`, `~/.config/pedacito`, ...) are hidden; and the network is
off unless `sandbox_network = true`.

Backends are the unprivileged tools each platform already ships:

    Linux    bubblewrap (`bwrap`)
    macOS    `sandbox-exec` (Seatbelt)
    Windows  `win_restricted` (Job Object + restricted token, Low Integrity)

Where no backend is usable (not installed, user namespaces disabled, Windows,
a Flatpak/containers that forbid nesting) commands run unsandboxed with ONE
notice, so Pedacito behaves the same everywhere; `sandbox_strict = true` turns
that notice into a refusal. A backend is probed once before it is trusted.
Hooks and `auto_verify` are YOUR commands and are never sandboxed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

# Directories under $HOME that hold credentials; hidden inside the sandbox.
SECRET_DIRS = (".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker",
               ".config/gcloud", ".config/gh", ".config/pedacito",
               ".var/app/ai.opencode.opencode/config/pedacito")
SECRET_FILES = (".netrc", ".git-credentials", ".npmrc", ".pypirc",
                ".pgpass", ".my.cnf", ".boto", ".cargo/credentials.toml",
                ".config/git/credentials", ".bash_history", ".zsh_history")
# Inside the project: readable, never writable by a sandboxed command.
GUARDED = (".git", ".pedacito", ".pedacito.toml", "pedacito.toml",
           ".pedacitoignore")

# The sandbox strengths, ordered strictest -> loosest. Mirrors
# `config.SANDBOX_MODES`; kept local so `sandbox.py` stays import-light.
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access", "off")

_probe_cache: dict[tuple[str, bool], tuple[bool, str]] = {}
_noticed: set[str] = set()


def effective_sandbox_mode(cfg, root=None) -> str:
    """The effective `sandbox_mode` for `cfg`, with `sandbox = false` kept
    backwards-compatible as ``"off"``.

    A config that never mentions `sandbox_mode` reads ``"workspace-write"``
    (the historical `sandbox = true` behaviour); an invalid value also falls
    back to ``"workspace-write"`` rather than silently widening the sandbox.
    A managed team policy (or, when `root` is given, a trusted policy.toml)
    can only NARROW the result via `policy.narrow_sandbox_mode`.
    """
    try:
        from . import policy
        return policy.effective_sandbox_mode(cfg, root=root)
    except Exception:
        pass
    # Defensive fallback when the policy module cannot be imported.
    if not getattr(cfg, "sandbox", True):
        return "off"
    mode = str(getattr(cfg, "sandbox_mode", "workspace-write")
               or "workspace-write").strip().lower()
    if mode not in SANDBOX_MODES:
        return "workspace-write"
    return mode

# Windows Job Object sandbox probe: probed once, cached, reset by tests.
_win_probe_lock = threading.Lock()
_win_probed = False
_win_available = False


def _win_ready() -> bool:
    """True when the built-in Windows Job Object sandbox is usable here."""
    global _win_probed, _win_available
    with _win_probe_lock:
        if not _win_probed:
            try:
                from . import sandbox_win
                _win_available = bool(sandbox_win.probe().available)
            except Exception:
                _win_available = False
            _win_probed = True
        return _win_available


def reset_win_probe() -> None:
    """Forget the cached Windows probe result (tests)."""
    global _win_probed, _win_available
    with _win_probe_lock:
        _win_probed = False
        _win_available = False


# Linux backend probe: cached, resettable for tests. Prefers `bwrap`, falls
# back to pure-Python `landlock` when bubblewrap is missing or cannot start.
_linux_probe_lock = threading.Lock()
_linux_backend: str | None = None   # None = not probed yet


def _linux_backend_name() -> str:
    """`bwrap` when usable, else `landlock` when usable, else '' (cached)."""
    global _linux_backend
    with _linux_probe_lock:
        if _linux_backend is None:
            result = ""
            if shutil.which("bwrap"):
                ok, _why = _probe("bwrap", False)
                if ok:
                    result = "bwrap"
            if not result:
                try:
                    from . import sandbox_linux
                    ok, _why = sandbox_linux.probe()
                    if ok:
                        result = "landlock"
                except Exception:
                    result = ""
            _linux_backend = result
        return _linux_backend


def reset_linux_probe() -> None:
    """Forget the cached Linux backend probe result (tests)."""
    global _linux_backend
    with _linux_probe_lock:
        _linux_backend = None


def backend_name() -> str:
    if sys.platform == "win32" and _win_ready():
        return "win_restricted"
    if sys.platform.startswith("linux"):
        return _linux_backend_name()
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return "seatbelt"
    return ""


def windows_sandbox_active(cfg=None, root=None) -> bool:
    """True when a wrapped command runs under the Windows Job Object sandbox
    (so `proc.run` should dispatch to `sandbox_win.run_sandboxed`). Respects
    `cfg.sandbox` / `cfg.sandbox_mode` (and the managed-policy ceiling), so a
    config with `sandbox = false` or `sandbox_mode = "off"` /
    `"danger-full-access"` never sandboxes."""
    if cfg is not None and effective_sandbox_mode(cfg, root=root) not in (
            "read-only", "workspace-write"):
        return False
    return backend_name() == "win_restricted"


def shadow_network_isolation(cfg=None, root=None) -> bool:
    """Whether the active sandbox can filter outbound network for shadow tests.

    ``bwrap`` (``--unshare-net``) and ``seatbelt`` (``deny network*``) can;
    the Windows ``win_restricted`` backend cannot (its restricted token does
    not filter outbound traffic), the pure-Python ``landlock`` backend only can
    on Landlock ABI v4+ TCP rules (which it does not claim here), and a run
    with no backend cannot. Port selection is not a network namespace, so this
    is never implied by merely allocating loopback ports.
    """
    if cfg is not None:
        if effective_sandbox_mode(cfg, root=root) not in (
                "read-only", "workspace-write"):
            return False
        if getattr(cfg, "sandbox_network", False):
            return False
    return backend_name() in ("bwrap", "seatbelt")


def network_off_status(cfg=None, root=None) -> tuple[str, str]:
    """``(state, detail)`` for outbound-network isolation under the active
    sandbox -- the honest capability report WP-8109 requires.

    ``state`` is ``"off"`` when the kernel really blocks outbound network,
    ``"on"`` when the user opted into network access (``sandbox_network =
    true``) or the sandbox is disabled, and ``"unavailable"`` when network
    should be off (the default) but the active backend cannot enforce it.
    Nothing here ever pretends the network is isolated: ``win_restricted``
    (Job Object + restricted token) and Landlock ABI < 4 are reported as
    unable to filter outbound traffic, with the exact reason.
    """
    mode = effective_sandbox_mode(cfg, root=root) if cfg is not None \
        else "workspace-write"
    if cfg is not None:
        if mode not in ("read-only", "workspace-write"):
            return "on", ("sandbox is off or danger-full-access "
                          "(network unrestricted)")
        if getattr(cfg, "sandbox_network", False):
            return "on", "sandbox_network = true (network access enabled)"
    backend = backend_name()
    if backend in ("bwrap", "seatbelt"):
        return "off", f"{backend} blocks outbound network"
    if backend == "landlock":
        try:
            from . import sandbox_linux
            abi = sandbox_linux.landlock_abi_version()
        except Exception:
            abi = 0
        if abi >= 4:
            return "off", ("Landlock ABI v4+ blocks TCP "
                           "(UDP/non-TCP not blocked)")
        return "unavailable", "Landlock ABI < 4 cannot block network"
    if backend == "win_restricted":
        return "unavailable", (
            "win_restricted (Job Object + restricted token) does not block "
            "outbound network without an AppContainer")
    return "unavailable", ("no sandbox backend is active, so the network "
                           "is not isolated")


def _home() -> Path:
    # Resolve symlinks (macOS homes, /tmp -> /private/tmp) so the canonical
    # path matches what Seatbelt/bwrap rules compare against.
    return Path(os.path.expanduser("~")).resolve()


def _under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _existing_secrets(root: Path) -> tuple[list[Path], list[Path]]:
    home = _home()
    dirs, files = [], []
    for rel in SECRET_DIRS:
        p = home / rel
        if p.is_dir() and not _under(root, p) and not _under(p, root):
            dirs.append(p)
    for rel in SECRET_FILES:
        p = home / rel
        if p.is_file() and not _under(p, root):
            files.append(p)
    return dirs, files


def _bwrap_args(root: Path, network: bool, extra_rw: list[Path], *,
                mode: str = "workspace-write") -> list[str]:
    args = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp"]
    # The tmpfs hides any interpreter installed under /tmp (a venv, a
    # standalone build): re-bind its prefixes read-only so it still starts.
    tmp = Path("/tmp").resolve()
    for prefix in dict.fromkeys((sys.prefix, sys.base_prefix)):
        p = Path(prefix).resolve()
        if p != tmp and _under(p, tmp):
            args += ["--ro-bind", str(p), str(p)]
    if not network:
        args.append("--unshare-net")
    if mode == "read-only":
        # The project is mounted read-only; only the private /tmp tmpfs stays
        # writable. `extra_rw` is deliberately omitted.
        args += ["--ro-bind", str(root), str(root)]
    else:
        for p in [root, *extra_rw]:
            args += ["--bind", str(p), str(p)]
    for name in GUARDED:
        g = root / name
        if g.exists():
            args += ["--ro-bind", str(g), str(g)]
    # Secret mounts come AFTER `extra_rw`: a writable path the user listed
    # must never be able to re-bind over a hidden credential (bwrap applies
    # mounts in order, last one wins).
    dirs, files = _existing_secrets(root)
    for d in dirs:
        args += ["--tmpfs", str(d)]
    for f in files:
        args += ["--ro-bind", "/dev/null", str(f)]
    return args + ["--chdir", str(root), "--"]


def _sbpl(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _seatbelt_canonical(p: Path) -> str:
    """Canonicalize a path for Seatbelt: `/tmp` -> `/private/tmp` and `/var`
    -> `/private/var` on macOS (where those are symlinks and Seatbelt compares
    against the resolved kernel path)."""
    s = str(p)
    if sys.platform != "darwin":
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


def seatbelt_profile(root: Path, network: bool, extra_rw: list[Path], *,
                     mode: str = "workspace-write") -> str:
    """The Seatbelt profile (last matching rule wins)."""
    # `/private/tmp` and `/private/var/folders` are always writable; in
    # `read-only` mode they are the ONLY writable trees (the project and
    # `extra_rw` are omitted, and the project is then denied writable access
    # explicitly so a workspace under `/tmp` or `/var/folders` stays read-only).
    writable = [_seatbelt_canonical(Path("/private/tmp")),
                _seatbelt_canonical(Path("/private/var/folders"))]
    if mode != "read-only":
        writable = ([_seatbelt_canonical(root)]
                    + [_seatbelt_canonical(p) for p in extra_rw] + writable)
    lines = ["(version 1)", "(allow default)"]
    if not network:
        lines.append("(deny network*)")
    lines.append("(deny file-write*)")
    lines.append("(allow file-write* "
                 + " ".join(f"(subpath {_sbpl(str(p))})" for p in writable)
                 + ' (literal "/dev/null") (literal "/dev/tty")'
                 + ' (regex #"^/dev/ttys[0-9]+$"))')
    if mode == "read-only":
        # The private temp trees above may nest the project (macOS tmp_path
        # under /private/var/folders, or /tmp): deny the project explicitly
        # AFTER the allow so it can never be written.
        lines.append(f"(deny file-write* "
                     f"(subpath {_sbpl(_seatbelt_canonical(root))}))")
    for name in GUARDED:
        g = root / name
        lines.append(f"(deny file-write* "
                     f"(subpath {_sbpl(_seatbelt_canonical(g))}))")
    dirs, files = _existing_secrets(root)
    for p in dirs:
        lines.append(f"(deny file-read* (subpath {_sbpl(str(p))}))")
    for p in files:
        lines.append(f"(deny file-read* (literal {_sbpl(str(p))}))")
    return "\n".join(lines)


def _prefix(backend: str, root: Path, network: bool, extra_rw: list[Path],
            mode: str = "workspace-write") -> list[str]:
    if backend == "bwrap":
        return _bwrap_args(root, network, extra_rw, mode=mode)
    # `--` ends sandbox-exec's own options, so an argv[0] starting with `-`
    # can never be read as a Seatbelt flag.
    return ["sandbox-exec", "-p",
            seatbelt_profile(root, network, extra_rw, mode=mode), "--"]


def _probe(backend: str, network: bool) -> tuple[bool, str]:
    """Whether the backend can really start a process here (user namespaces
    can be disabled, nesting forbidden); cached."""
    key = (backend, network)
    if key in _probe_cache:
        return _probe_cache[key]
    true = shutil.which("true") or "/usr/bin/true"
    probe_root = Path(os.getcwd()).resolve()
    try:
        argv = _prefix(backend, probe_root, network, []) + [true]
        r = subprocess.run(argv, capture_output=True, timeout=10,
                           stdin=subprocess.DEVNULL)
        ok = r.returncode == 0
        why = "" if ok else (r.stderr.decode("utf-8", "replace").strip()
                             .splitlines() or ["failed to start"])[-1][:160]
    except (OSError, subprocess.SubprocessError) as e:
        ok, why = False, str(e)[:160]
    _probe_cache[key] = (ok, why)
    return ok, why


def status(cfg, root=None) -> tuple[str, str]:
    """(state, detail): state is 'off', 'active' or 'unavailable'."""
    mode = effective_sandbox_mode(cfg, root=root)
    if mode == "off":
        return "off", ("sandbox = false" if not getattr(cfg, "sandbox", True)
                       else "sandbox_mode = off")
    if mode == "danger-full-access":
        # Never falsely claims "active": this mode disables the OS sandbox
        # entirely (filesystem and network are not restricted).
        return "off", "sandbox_mode = danger-full-access"
    backend = backend_name()
    net = bool(getattr(cfg, "sandbox_network", False))
    if not backend:
        why = ("no sandbox backend on this system "
               "(Linux: install bubblewrap, or Landlock; macOS: sandbox-exec "
               "ships with the OS; Windows: the built-in Job Object sandbox is "
               "unavailable here)")
        return "unavailable", why
    if backend == "win_restricted":
        scope = ("read-only (only a private temp directory is writable)"
                 if mode == "read-only"
                 else "writes restricted to project/temp")
        return "active", (
            f"win_restricted ({mode}): Job Object + restricted token (Low "
            f"Integrity; {scope}; outbound network and user-readable files "
            "not blocked without AppContainer)")
    if backend == "landlock":
        # The Landlock probe already succeeded inside `backend_name()`; the
        # wrapper applies restrictions in the child. Landlock rules are
        # additive-only and cannot hide secret dirs or overlay read-only on
        # guarded subpaths inside a writable root, so disclose that honestly.
        try:
            from . import sandbox_linux
            abi = sandbox_linux.landlock_abi_version()
        except Exception:
            abi = 0
        if net:
            net_note = "network on"
        elif abi >= 4:
            net_note = "TCP blocked (ABI v4+; UDP/non-TCP not blocked)"
        else:
            net_note = "network not blocked (Landlock ABI < 4)"
        scope = ("read-only (only a private temp directory is writable)"
                 if mode == "read-only"
                 else "writes limited to the project and a temporary directory")
        return "active", (
            f"landlock ({mode}): {scope}; guarded subpath overlays and "
            f"secret-dir hiding require bwrap; {net_note}")
    ok, why = _probe(backend, net)
    if not ok:
        return "unavailable", f"{backend} cannot start here ({why})"
    scope = ("read-only (only a private temp directory is writable)"
             if mode == "read-only"
             else "writes limited to the project and a temporary directory")
    return "active", (f"{backend} ({mode}): {scope}; "
                      f"network {'on' if net else 'off'}")


class SandboxRefused(RuntimeError):
    """The command could not be sandboxed (`sandbox_strict`, or an argv the
    sandbox backend could misread as its own flags)."""


def enforce_unattended_gate(cfg, *, permission_mode: str = "",
                            approval_policy: str = "",
                            background: bool = False,
                            requires_sandbox: bool = False,
                            root=None) -> None:
    """Refuse unattended execution that has no OS sandbox behind it.

    The hard gate (D14): unattended `workspace-write`, `danger`,
    `background=True`, or `requires_sandbox` command execution must run inside
    an active OS sandbox. `sandbox` defaults to True (matching `status()`), so
    a config that never mentions it still opts into the gate. `root` lets the
    gate honor a trusted policy.toml / managed-policy sandbox ceiling.
    """
    mode = str(permission_mode
               or getattr(cfg, "permission_mode", "ask") or "ask").lower()
    approval = str(approval_policy
                   or getattr(cfg, "approval_policy", "ask") or "ask").lower()
    sandbox_mode = effective_sandbox_mode(cfg, root=root)
    sandbox_active = sandbox_mode in ("read-only", "workspace-write")
    unattended = (background or requires_sandbox
                  or mode in ("workspace-write", "danger"))
    if not unattended:
        return
    active = bool(backend_name()) and sandbox_active
    if active:
        return                      # an OS sandbox is active and enabled
    strict = bool(getattr(cfg, "sandbox_strict", False))
    if (strict or background or requires_sandbox
            or (approval == "never" and sandbox_active)):
        raise SandboxRefused(
            "unattended execution (permission_mode="
            f"{mode!r}, background={background}) requires an OS sandbox, but "
            "no backend is active here")
    # `sandbox = false` / `sandbox_mode = "off"` / `"danger-full-access"` is
    # the explicit opt-out: an unattended, headless (`approval = "never"`) run
    # with the sandbox switched off is allowed.


def wrap(argv: list[str], cfg, root) -> tuple[list[str], str]:
    """(argv to run, note). The note is '' when unsandboxed, else a short
    description the caller can show the model on failure."""
    mode = effective_sandbox_mode(cfg, root=root)
    if mode in ("off", "danger-full-access"):
        return list(argv), ""
    state, detail = status(cfg, root=root)
    if state == "unavailable":
        if getattr(cfg, "sandbox_strict", False):
            raise SandboxRefused(f"sandbox_strict is on but {detail}")
        if detail not in _noticed:
            _noticed.add(detail)
            print(f"[sandbox] {detail}; commands run unsandboxed. Set "
                  "sandbox = false to silence this.", file=sys.stderr)
        return list(argv), ""
    root = Path(root).resolve()
    extra = [Path(p).expanduser().resolve()
             for p in (getattr(cfg, "sandbox_writable", ()) or ())
             if Path(p).expanduser().exists()]
    net = bool(getattr(cfg, "sandbox_network", False))
    argv = list(argv)
    if not argv:
        raise SandboxRefused("refusing to sandbox an empty command")
    head = str(argv[0])
    # An argv[0] beginning with `-` would be parsed as a backend flag even
    # behind `--` on some platforms, and is a sign of a confused caller.
    # Allow only an explicit path that actually exists on disk.
    if head.startswith("-") and not Path(head).exists():
        raise SandboxRefused(
            f"refusing to sandbox a command whose program name starts with '-' "
            f"({head!r}); pass an explicit existing path instead")
    backend = backend_name()
    if backend == "win_restricted":
        # The Job Object + restricted token are applied inside
        # proc.run -> sandbox_win.run_sandboxed (no argv prefix).
        return argv, detail
    if backend == "landlock":
        from . import sandbox_linux
        prefix = sandbox_linux.build_wrapper_argv(
            argv, root=root, mode=mode, extra_rw=extra,
            guarded=GUARDED, network=net)
        return prefix, detail
    return _prefix(backend, root, net, extra, mode=mode) + argv, detail
