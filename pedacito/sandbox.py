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
from dataclasses import dataclass
from pathlib import Path

# Directories under $HOME that hold credentials; hidden inside the sandbox.
# Kept aligned with `security._DENYLIST_DIRS`: the OS keychain trees are added
# here so a sandboxed command can never read (or plant) keychain entries.
SECRET_DIRS = (".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker",
               ".config/gcloud", ".config/gh", ".config/pedacito",
               ".var/app/ai.opencode.opencode/config/pedacito",
               "Library/Keychains", ".local/share/keyrings",
               ".gnome2/keyrings")
SECRET_FILES = (".netrc", ".git-credentials", ".npmrc", ".pypirc",
                ".pgpass", ".my.cnf", ".boto", ".cargo/credentials.toml",
                ".config/git/credentials", ".bash_history", ".zsh_history")
# Inside the project: readable, never writable by a sandboxed command.
GUARDED = (".git", ".pedacito", ".pedacito.toml", "pedacito.toml",
           ".pedacitoignore")


@dataclass(frozen=True)
class DynamicSandboxScope:
    """The per-command dynamic sandbox scope (WP-8502a): extra read-write
    bind-mount paths and allowed loopback ports. WP-8502b wires the
    ``CAT_LOCAL_SERVICE`` broker grants through this type into
    ``tools/execution.py`` and ``runner.py``."""
    extra_rw_paths: tuple[Path, ...] = ()
    allowed_loopback_ports: tuple[int, ...] = ()

# The sandbox strengths, ordered strictest -> loosest. Mirrors
# `config.SANDBOX_MODES`; kept local so `sandbox.py` stays import-light.
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access", "off")

# `_probe_cache` is keyed by `(backend, network, probe_root)` so a cached probe
# result never silently leaks across a changed `os.getcwd()` (the probe root the
# first call happened to use must not be trusted for a later, different cwd).
_probe_cache: dict[tuple[str, bool, str], tuple[bool, str]] = {}
_probe_cache_lock = threading.Lock()
_noticed: set[str] = set()
_noticed_lock = threading.Lock()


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


def snapshot_missing_guarded(root: Path) -> set[str]:
    """The `GUARDED` names that do NOT exist under `root` before a command runs.

    Paired with `reap_planted_guarded`: a workspace-write sandboxed command must
    not plant guard rails (`.git`, `.pedacito`, the project config files), and
    the only way to know which ones it planted is to record what was absent
    beforehand (binding `/dev/null` over the absent paths is NOT possible: it
    would create stub files on the host filesystem through `bwrap`'s writable
    `--bind <root>`).
    """
    root = Path(root)
    missing: set[str] = set()
    for name in GUARDED:
        try:
            if not os.path.lexists(root / name):
                missing.add(name)
        except OSError:
            missing.add(name)
    return missing


def reap_planted_guarded(root: Path, missing_before: set[str], *,
                         git_command: bool = False) -> list[str]:
    """Remove any `GUARDED` path a command planted during a workspace-write run,
    returning the removed names.

    Never follows symlinks: a planted symlink is unlinked (its target is
    untouched), a planted directory is `shutil.rmtree`d. `git_command` exempts
    `.git` so a legitimate `git init` is allowed (while still reaping planted
    `.pedacito` / config files).
    """
    root = Path(root)
    removed: list[str] = []
    for name in GUARDED:
        if name not in missing_before:
            continue
        if name == ".git" and git_command:
            continue
        p = root / name
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink()
            removed.append(name)
        except OSError:
            continue
    return removed


# --------------------------------------------------------------------------- #
# dynamic scoped grants (WP-8502a)                                            #
# --------------------------------------------------------------------------- #

def _security_module():
    """The `pedacito.security` module, or None when it cannot be imported
    (keeps `sandbox.py` import-light and standalone)."""
    try:
        from . import security
        return security
    except Exception:
        return None


def _is_overly_broad(p: Path) -> bool:
    """True when `p` is too broad to bind-mount read-write: a filesystem root
    (`/`, a drive root like ``C:\\``), a UNC share root, or the user's home."""
    try:
        if p == p.parent:                       # filesystem root
            return True
    except (OSError, ValueError):
        pass
    if len(p.parts) <= 1:                       # "/" or a UNC share root
        return True
    try:
        if str(p) == str(Path(p.anchor)):       # drive root, e.g. "C:\\"
            return True
    except (OSError, ValueError):
        pass
    return p == _home()


# Sensitive host paths a dynamic grant must never make writable, beyond the
# credential dirs/files in SECRET_DIRS / SECRET_FILES (checked separately).
_DENYLISTED_SYSTEM_DIRS = (
    "/usr", "/bin", "/sbin", "/boot", "/System", "/Library", "/Applications",
    "/etc/sudoers.d", "/etc/pam.d", "/etc/cron.d", "/etc/cron.daily",
    "/etc/cron.hourly", "/etc/cron.weekly", "/etc/cron.monthly",
    "C:/Windows", "C:/Program Files", "C:/Program Files (x86)",
)
_DENYLISTED_SYSTEM_FILES = (
    "/etc/sudoers", "/etc/passwd", "/etc/shadow", "/etc/crontab",
    "/etc/ld.so.preload", "/etc/environment",
)
_SHELL_PROFILE_FILES = (
    ".bashrc", ".bash_profile", ".zshrc", ".profile", ".zprofile",
    ".config/fish/config.fish",
    "Documents/PowerShell/Microsoft.PowerShell_profile.ps1",
    "Documents/WindowsPowerShell/Microsoft.PowerShell_profile.ps1",
)


def _system_path_aliases(s: str) -> tuple[str, ...]:
    """The path plus its macOS `/private`-prefixed alias: `/etc` is a symlink to
    `/private/etc`, so `/etc/sudoers` resolves to `/private/etc/sudoers` and the
    local defense-in-depth denylist must block both spellings on every OS."""
    if s == "/etc" or s.startswith("/etc/"):
        return (s, "/private" + s)
    return (s,)


def _is_denylisted(p: Path) -> bool:
    """True when the resolved `p` is (or lies under) a denylisted host path: a
    credential directory/file, a system directory, `/etc/sudoers`, or a shell
    profile. Defense-in-depth so `sandbox.py` never mounts a secret or system
    tree writable even when `security` cannot be imported."""
    home = _home()
    for rel in SECRET_DIRS:
        d = home / rel
        try:
            if p == d or _under(p, d):
                return True
        except (OSError, ValueError):
            pass
    for rel in SECRET_FILES:
        if p == (home / rel):
            return True
    for s in _DENYLISTED_SYSTEM_DIRS:
        for alias in _system_path_aliases(s):
            d = Path(alias)
            try:
                if p == d or _under(p, d):
                    return True
            except (OSError, ValueError):
                pass
    for s in _DENYLISTED_SYSTEM_FILES:
        for alias in _system_path_aliases(s):
            if p == Path(alias):
                return True
    for rel in _SHELL_PROFILE_FILES:
        if p == (home / rel):
            return True
    return False


def _security_blocks(sec, p: Path) -> bool:
    """True when `security` blocks `p`, tolerating either a bool or a
    `(blocked, reason)` tuple return across the three gate functions."""
    for attr in ("is_external_always_allow_blocked", "is_host_denylisted",
                 "is_overly_broad_root"):
        checker = getattr(sec, attr, None)
        if not callable(checker):
            continue
        try:
            result = checker(p)
        except Exception:
            continue
        if isinstance(result, tuple):
            if len(result) >= 1 and bool(result[0]):
                return True
        elif bool(result):
            return True
    return False


def _check_dynamic_rw_path(p: Path) -> None:
    """Refuse (`SandboxRefused`) an `extra_rw_paths` entry that is overly broad
    or denylisted, consulting `security` when importable, else the local
    defense-in-depth checks above. Fails closed: never silently widen."""
    if _is_overly_broad(p):
        raise SandboxRefused(
            f"refusing dynamic writable mount of overly broad path {str(p)!r}")
    sec = _security_module()
    if sec is not None and _security_blocks(sec, p):
        raise SandboxRefused(
            f"refusing dynamic writable mount of blocked path {str(p)!r}")
    if _is_denylisted(p):
        raise SandboxRefused(
            f"refusing dynamic writable mount of denylisted path {str(p)!r}")


def _sanitize_dynamic_rw_paths(paths) -> list[Path]:
    """Validate `extra_rw_paths`: resolve each, skip empties and non-existent
    paths, refuse overly broad / denylisted entries with `SandboxRefused`, and
    return the de-duplicated list of existing paths to bind-mount read-write."""
    out: list[Path] = []
    seen: set[Path] = set()
    for raw in paths or ():
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        p = Path(text).expanduser()
        # Judge the RAW spelling before resolving it: on macOS `/etc/sudoers`
        # resolves to `/private/etc/sudoers`, and on Windows `Path("/usr")
        # .resolve()` becomes `C:\usr`; the raw spelling must be checked on
        # every OS (mirrors `tools.write._collect_approved_external_write_roots`).
        _check_dynamic_rw_path(p)        # raises on broad/denylisted
        try:
            p = p.resolve()
        except (OSError, RuntimeError, ValueError):
            continue                     # cannot resolve -> skip
        _check_dynamic_rw_path(p)        # raises on broad/denylisted
        if not p.exists():
            continue                     # skip non-existent (after denylist)
        if p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


def _sanitize_loopback_ports(ports) -> tuple[int, ...]:
    """Validate `allowed_loopback_ports`: every value must be an int (not a
    bool) in 1..65535; duplicates are removed and the result sorted."""
    if ports is None:
        return ()
    if isinstance(ports, int):
        ports = (ports,)
    seen: set[int] = set()
    for port in ports:
        if isinstance(port, bool) or not isinstance(port, int):
            raise SandboxRefused(
                f"invalid loopback port {port!r}: expected an int in 1..65535")
        if not (1 <= port <= 65535):
            raise SandboxRefused(
                f"invalid loopback port {port}: must be in 1..65535")
        seen.add(port)
    return tuple(sorted(seen))


def _landlock_abi() -> int:
    """The Landlock ABI version (0 when unsupported/unimportable)."""
    try:
        from . import sandbox_linux
        return sandbox_linux.landlock_abi_version()
    except Exception:
        return 0


def _landlock_net_only_argv(argv: list[str],
                            ports: tuple[int, ...]) -> list[str]:
    """Chain Landlock TCP filtering inside `bwrap`: a `--net-only` wrapper that
    applies only the TCP network ruleset (filesystem isolation is bwrap's)."""
    from . import sandbox_linux
    return sandbox_linux.build_wrapper_argv(
        argv, root=Path("/"), mode="workspace-write", extra_rw=[], guarded=(),
        network=False, allowed_loopback_ports=ports, net_only=True)


def _loopback_note(ports: tuple[int, ...]) -> str:
    listed = ", ".join(str(p) for p in ports)
    return (f" TCP ports ({listed}) allowed via Landlock ABI v4 per-port TCP "
            "filter: Landlock filters TCP by PORT number only, so these ports "
            "are reachable on ANY destination IP (not just loopback), and "
            "UDP/non-TCP traffic is not filtered")


def _loopback_fallback_note(ports: tuple[int, ...]) -> str:
    listed = ", ".join(str(p) for p in ports)
    return (f" TCP ports ({listed}) approved, but kernel lacks Landlock "
            "ABI v4+ per-port TCP filtering \u2014 running without "
            "--unshare-net (outbound network unrestricted for this command, "
            "including non-loopback TCP and UDP; filesystem and secret "
            "isolation remain active)")


def _win_scope_note(scope: DynamicSandboxScope) -> str:
    recorded = []
    if scope.extra_rw_paths:
        recorded.append("extra_rw_paths=["
                        + ", ".join(str(p) for p in scope.extra_rw_paths) + "]")
    if scope.allowed_loopback_ports:
        recorded.append("allowed_loopback_ports=["
                        + ", ".join(str(p) for p in scope.allowed_loopback_ports) + "]")
    return (" dynamic scope recorded (" + "; ".join(recorded) + "); "
            "win_restricted (Job Object + Low Integrity token) lacks "
            "per-folder/per-port kernel bind-mount filtering without "
            "AppContainer")


def _bwrap_args(root: Path, network: bool, extra_rw: list[Path], *,
                mode: str = "workspace-write",
                protected_paths: tuple[Path, ...] = ()) -> list[str]:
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
    # Protected configuration (--protect-config) is hidden/read-only for the
    # child and any descendant, regardless of dynamic writable grants.
    for p in protected_paths:
        try:
            if p.is_dir() and not p.is_symlink():
                args += ["--tmpfs", str(p)]
            elif p.is_file() and not p.is_symlink():
                args += ["--ro-bind", "/dev/null", str(p)]
        except OSError:
            continue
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
                     mode: str = "workspace-write",
                     allowed_loopback_ports: tuple[int, ...] = (),
                     allow_loopback_bind: bool = False,
                     allow_loopback: bool = False,
                     protected_paths: tuple[Path, ...] = ()) -> str:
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
        # Narrow loopback-only allows come AFTER the deny (Seatbelt is
        # last-match-wins): only the explicitly approved localhost ports are
        # reachable, and no broad `(allow network*)` is ever emitted.
        for port in allowed_loopback_ports:
            lines.append(f'(allow network-outbound (remote tcp "localhost:{port}"))')
        # Opt-in background dev servers (`processes.start` / `serve`) need to
        # bind and accept on localhost while outbound network stays denied
        # (matching Linux `bwrap --unshare-net` loopback parity).
        if allow_loopback_bind and mode != "read-only":
            lines.append('(allow network-bind (local ip "localhost:*"))')
            lines.append('(allow network-inbound (local ip "localhost:*"))')
        # Default workspace-write test/run loopback: localhost bind, accept and
        # connect only; every non-loopback destination stays covered by
        # `(deny network*)` above (Seatbelt is last-match-wins). read-only
        # never opens loopback.
        if allow_loopback and mode != "read-only":
            lines.append('(allow network-outbound (remote tcp "localhost:*"))')
            lines.append('(allow network-bind (local ip "localhost:*"))')
            lines.append('(allow network-inbound (local ip "localhost:*"))')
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
    for p in protected_paths:
        canon = _sbpl(str(p))
        if p.is_dir():
            lines.append(f"(deny file-read* file-write* (subpath {canon}))")
        else:
            lines.append(f"(deny file-read* file-write* (literal {canon}))")
    return "\n".join(lines)


def _prefix(backend: str, root: Path, network: bool, extra_rw: list[Path],
            mode: str = "workspace-write",
            allowed_loopback_ports: tuple[int, ...] = (),
            allow_loopback_bind: bool = False,
            allow_loopback: bool = False,
            protected_paths: tuple[Path, ...] = ()) -> list[str]:
    if backend == "bwrap":
        return _bwrap_args(root, network, extra_rw, mode=mode,
                           protected_paths=protected_paths)
    # `--` ends sandbox-exec's own options, so an argv[0] starting with `-`
    # can never be read as a Seatbelt flag.
    return ["sandbox-exec", "-p",
            seatbelt_profile(root, network, extra_rw, mode=mode,
                             allowed_loopback_ports=allowed_loopback_ports,
                             allow_loopback_bind=allow_loopback_bind,
                             allow_loopback=allow_loopback,
                             protected_paths=protected_paths),
            "--"]


def _probe(backend: str, network: bool) -> tuple[bool, str]:
    """Whether the backend can really start a process here (user namespaces
    can be disabled, nesting forbidden); cached."""
    probe_root = str(Path(os.getcwd()).resolve())
    key = (backend, network, probe_root)
    with _probe_cache_lock:
        cached = _probe_cache.get(key)
    if cached is not None:
        return cached
    true = shutil.which("true") or "/usr/bin/true"
    try:
        argv = _prefix(backend, Path(probe_root), network, []) + [true]
        r = subprocess.run(argv, capture_output=True, timeout=10,
                           stdin=subprocess.DEVNULL)
        ok = r.returncode == 0
        why = "" if ok else (r.stderr.decode("utf-8", "replace").strip()
                             .splitlines() or ["failed to start"])[-1][:160]
    except (OSError, subprocess.SubprocessError) as e:
        ok, why = False, str(e)[:160]
    with _probe_cache_lock:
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


def wrap(
    argv: list[str],
    cfg,
    root,
    *,
    extra_rw_paths: tuple[Path | str, ...] | list[Path | str] = (),
    allowed_loopback_ports: tuple[int, ...] | list[int] = (),
    allow_loopback_bind: bool = False,
    allow_loopback: bool = False,
) -> tuple[list[str], str]:
    """(argv to run, note). The note is '' when unsandboxed, else a short
    description the caller can show the model on failure.

    `extra_rw_paths` and `allowed_loopback_ports` are the per-command dynamic
    scoped grants (WP-8502a): additional read-write bind-mounts and the exact
    loopback ports a `CAT_LOCAL_SERVICE` command may reach. Both are strictly
    validated (overly broad / denylisted paths and invalid ports raise
    `SandboxRefused`); in `read-only` mode `extra_rw_paths` never grants
    writes (it is omitted, mirroring `sandbox_writable`)."""
    # OS-enforced isolation / protected configuration applies even when the
    # normal agent sandbox config is off or read-only.
    try:
        from . import isolation as _isolation
        protected = _isolation.protected_config_paths()
        if protected:
            alias_refusal = _isolation.protected_config_alias_refusal()
            if alias_refusal:
                raise SandboxRefused(alias_refusal)
        if _isolation.isolation_enforced():
            return list(argv), "isolated OS boundary active (inherited)"
        if protected:
            extra = [Path(p).expanduser().resolve()
                     for p in (getattr(cfg, "sandbox_writable", ()) or ())
                     if Path(p).expanduser().exists()]
            try:
                from . import instances as _instances
                _ident = _instances.frozen_identity()
                if _ident is not None and not _ident.is_personal:
                    extra.append(_ident.tmp_dir)
            except Exception:
                pass
            extra_rw = [*extra, *[Path(p).expanduser().resolve()
                                  for p in extra_rw_paths or ()
                                  if Path(p).expanduser().exists()]]
            root_path = Path(root).expanduser().resolve()
            try:
                return _isolation.wrap_child_argv(
                    list(argv), root=root_path, protected_paths=protected,
                    network=bool(getattr(cfg, "sandbox_network", False)),
                    extra_rw=extra_rw,
                    allowed_ports=allowed_loopback_ports,
                    allow_loopback=bool(allow_loopback and not getattr(
                        cfg, "sandbox_network", False)),
                    cwd=root_path)
            except _isolation.IsolationError as exc:
                raise SandboxRefused(str(exc)) from exc
    except ImportError:
        pass
    mode = effective_sandbox_mode(cfg, root=root)
    if mode in ("off", "danger-full-access"):
        return list(argv), ""
    state, detail = status(cfg, root=root)
    if state == "unavailable":
        if getattr(cfg, "sandbox_strict", False):
            raise SandboxRefused(f"sandbox_strict is on but {detail}")
        with _noticed_lock:
            already = detail in _noticed
            _noticed.add(detail)
        if not already:
            print(f"[sandbox] {detail}; commands run unsandboxed. Set "
                  "sandbox = false to silence this.", file=sys.stderr)
        return list(argv), ""
    root = Path(root).resolve()

    # Strict validation of the dynamic scoped grants, fail-closed.
    allowed_ports = _sanitize_loopback_ports(allowed_loopback_ports)
    dynamic_rw = _sanitize_dynamic_rw_paths(extra_rw_paths)
    # `read-only` mode never grants dynamic writes: the paths are omitted,
    # exactly like the trusted `sandbox_writable` list in `_bwrap_args`. It also
    # never grants loopback ports: dropping `--unshare-net` for a read-only run
    # would open the host network the run must never reach.
    if mode == "read-only":
        dynamic_rw = []
        allowed_ports = ()
        allow_loopback = False
        allow_loopback_bind = False
    scope = DynamicSandboxScope(
        extra_rw_paths=tuple(dynamic_rw),
        allowed_loopback_ports=allowed_ports,
    )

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
    note = detail
    if backend == "win_restricted":
        # The Job Object + restricted token are applied inside
        # proc.run -> sandbox_win.run_sandboxed (no argv prefix). The dynamic
        # scope is recorded and disclosed honestly: win_restricted has no
        # per-folder/per-port kernel filtering without an AppContainer.
        if scope.extra_rw_paths or scope.allowed_loopback_ports:
            note += _win_scope_note(scope)
        return argv, note
    if backend == "landlock":
        from . import sandbox_linux
        prefix = sandbox_linux.build_wrapper_argv(
            argv, root=root, mode=mode,
            extra_rw=extra + list(scope.extra_rw_paths),
            guarded=GUARDED, network=net,
            allowed_loopback_ports=(scope.allowed_loopback_ports
                                    if not net else ()),
            loopback_only=bool(allow_loopback and not net))
        if scope.allowed_loopback_ports and not net:
            note += _loopback_note(scope.allowed_loopback_ports)
        return prefix, note
    if backend == "bwrap" and scope.allowed_loopback_ports and not net:
        abi = _landlock_abi()
        if abi >= 4:
            # Chain: bwrap (full filesystem/secret/PID isolation, no
            # `--unshare-net`) wraps `sandbox_linux --net-only`, which applies
            # Landlock ABI v4 TCP rules granting CONNECT only on the approved
            # ports. `bwrap` sets no_new_privs, so `landlock_restrict_self`
            # chains cleanly inside it. The note names the filter and that
            # UDP/non-TCP traffic is not filtered.
            inner = _landlock_net_only_argv(argv, scope.allowed_loopback_ports)
            return (_prefix(backend, root, True,
                            extra + list(scope.extra_rw_paths), mode=mode)
                    + inner,
                    note + _loopback_note(scope.allowed_loopback_ports))
        # Landlock ABI < 4 cannot filter individual TCP ports: scoping to only
        # the approved loopback ports is impossible, and omitting `--unshare-net`
        # opens the FULL host network. `sandbox_strict` refuses that widening
        # outright instead of silently dropping outbound isolation.
        if getattr(cfg, "sandbox_strict", False):
            raise SandboxRefused(
                "bwrap cannot scope loopback ports without Landlock ABI v4+ "
                "per-port TCP filtering; refusing to run without --unshare-net "
                "(sandbox_strict is on)")
        # Landlock ABI < 4 cannot filter individual TCP ports: keep bwrap's
        # full filesystem/secret isolation, drop `--unshare-net` only for this
        # explicitly approved CAT_LOCAL_SERVICE command, and disclose honestly.
        prefix = _prefix(backend, root, True,
                         extra + list(scope.extra_rw_paths), mode=mode)
        return (prefix + argv,
                note + _loopback_fallback_note(scope.allowed_loopback_ports))
    return (_prefix(backend, root, net, extra + list(scope.extra_rw_paths),
                    mode=mode,
                    allowed_loopback_ports=scope.allowed_loopback_ports,
                    allow_loopback_bind=allow_loopback_bind,
                    allow_loopback=allow_loopback)
            + argv, note)
