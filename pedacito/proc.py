"""Run a child process with bounded observation and process-group cleanup.

Usage
-----
    from . import proc

    rc, out, stopped, secs = proc.run(
        ["python", "main.py"], cwd=root, timeout=120, idle_timeout=10)
    # stopped is "" (normal exit), "idle", "timeout", or "error".

`subprocess.run` kills only the direct child on timeout and waits forever on a
GUI app that never exits. This module stops a process that goes silent for
`idle_timeout` seconds and kills the whole process group (process tree on
Windows). The idle rule is based on observed output, not command names: a
game prints a banner and then nothing, while a test runner keeps printing.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# Win32 CREATE_SUSPENDED. subprocess does not export it (it only names the
# console/process-group flags), so spell the flag out: the child is created
# frozen and the caller resumes it after wrapping it in a job object.
_CREATE_SUSPENDED = 0x00000004


def _protected_spawn_refusal() -> str:
    """Fail-closed protect-config hardlink-alias check before every spawn.

    Re-checked immediately before Popen/CreateProcess so a hardlink alias
    created after --protect-config activation cannot be used by a child raw
    write even if the wrapper was built earlier.  When protect-config is not
    active this is a single boolean check and returns '' without touching the
    filesystem.
    """
    try:
        from . import isolation
    except Exception:
        return ""
    try:
        return isolation.protected_config_alias_refusal()
    except Exception as exc:
        try:
            active = bool(isolation.protected_config_paths())
        except Exception:
            active = False
        if active:
            return ("ERROR: refusing child process: protected configuration "
                    f"hardlink check failed: {exc}")
        return ""


def _strip_outer_quotes(token: str) -> str:
    """Drop one matched pair of surrounding quotes (single or double) that
    `shlex.split(..., posix=False)` keeps around a quoted Windows token."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def split_command(command) -> list[str]:
    """Split a command string into argv without invoking a shell.

    The single canonical command tokenizer (WP-8101): every command-splitting
    site in the codebase routes through here. POSIX uses `shlex.split` (POSIX
    quoting). Windows uses `shlex.split` in non-POSIX mode so path backslashes
    survive (`C:\\tools\\x.exe`), then strips the surrounding quote characters
    shlex keeps, so `python "my app.py"` becomes two argv tokens.

    An unterminated quote raises `ValueError` (let the caller decide how to
    answer); an empty command returns `[]`.
    """
    text = str(command or "")
    if not text.strip():
        return []
    if os.name != "nt":
        return shlex.split(text)
    return [_strip_outer_quotes(p) for p in shlex.split(text, posix=False)]


def join_command(argv) -> str:
    """Join argv into one command string: POSIX `shlex.join` quoting on POSIX,
    the Windows command-line quoting (`subprocess.list2cmdline`) on Windows."""
    args = [str(a) for a in (argv or [])]
    if os.name == "nt":
        return subprocess.list2cmdline(args)
    return shlex.join(args)


def venv_bin_dirs(root) -> list[str]:
    """The project's virtualenv bin directories that exist on disk, plus the
    running interpreter's own directory (Hunt #12 §5). `bin_dir` is `Scripts`
    on Windows and `bin` on POSIX. Order: .venv, venv, then the interpreter."""
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    out: list[str] = []
    try:
        base = Path(root) if root is not None else None
    except (TypeError, ValueError):
        base = None
    if base is not None:
        for name in (".venv", "venv"):
            d = base / name / bin_dir
            if d.is_dir():
                out.append(str(d))
    exe_dir = str(Path(sys.executable).parent)
    if exe_dir and exe_dir not in out:
        out.append(exe_dir)
    return out


def with_venv_path(env: dict | None, root, *,
                   bin_dirs: tuple | list | None = None) -> dict:
    """The child environment with the project's venv bin dirs prepended to
    PATH, so a bare `pytest -q` / `ruff check .` resolves when the tool lives
    in `.venv/bin` (or Pedacito's own venv) rather than the global PATH.
    Everything else passes through untouched; an explicit env stays explicit
    (a copy, never the caller's dict).

    `bin_dirs` (from `env_resolve.ResolvedEnvironment.bin_dirs`) replaces the
    legacy `.venv`/`venv`/interpreter probe when a caller already resolved the
    project environment. Passing an empty tuple is meaningful: use exactly no
    extra directories, never silently fall back to the legacy probe."""
    base = dict(os.environ if env is None else env)
    dirs = ([str(d) for d in bin_dirs] if bin_dirs is not None
            else venv_bin_dirs(root))
    if dirs:
        path_key = "PATH" if "PATH" in base else next(
            (k for k in base if k.upper() == "PATH"), "PATH")
        path = base.get(path_key) or os.environ.get(path_key, "")
        parts = path.split(os.pathsep) if path else []
        prepend = [d for d in dirs if d not in parts]
        if prepend:
            base[path_key] = os.pathsep.join(prepend + parts)
    if os.name == "nt" and not any(str(k).upper() == "PATHEXT" for k in base):
        # WP-8104: a scrubbed child env without PATHEXT cannot resolve the
        # .cmd/.bat shims (npm.cmd, npx.cmd) even for its OWN children.
        # Restore the ambient value, or the Windows factory default.
        base["PATHEXT"] = os.environ.get("PATHEXT") or _DEFAULT_PATHEXT
    return base


# WP-8104: Windows resolves a bare command name through PATHEXT (`npm` ->
# `npm.cmd`, `npx` -> `npx.cmd`). A scrubbed child environment may drop
# PATHEXT entirely, and `shutil.which` / CreateProcess then fail to find the
# .cmd/.bat shims even though they sit on PATH. The default below is the
# Windows factory order, used only when neither env carries PATHEXT.
_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def pathext_entries(env: dict | None = None) -> list[str]:
    """The PATHEXT extensions (lowercase, dot-prefixed) to try for a bare
    command name: from `env` (the child environment), then the ambient
    environment, then the Windows default. Never empty."""
    raw = ""
    for src in (env, os.environ):
        if not src:
            continue
        for k, v in src.items():
            if str(k).upper() == "PATHEXT" and str(v or "").strip():
                raw = str(v)
                break
        if raw:
            break
    out: list[str] = []
    for part in (raw or _DEFAULT_PATHEXT).split(";"):
        part = part.strip().lower()
        if part.startswith(".") and part not in out:
            out.append(part)
    return out or [".com", ".exe", ".bat", ".cmd"]


def _path_dirs(env: dict | None) -> list[str]:
    """The PATH directories of `env` (case-insensitive key lookup)."""
    src = env if env is not None else os.environ
    for k, v in (src or {}).items():
        if str(k).upper() == "PATH":
            return [p for p in str(v or "").split(os.pathsep) if p]
    return []


def resolve_executable(argv, env: dict | None = None, cwd=None) -> list:
    """WP-8104: PATHEXT-aware executable resolution for a Windows argv.

    `subprocess.Popen` (and `shutil.which`) cannot find a bare `npm`/`npx`
    when only the `npm.cmd`/`npx.cmd` shim exists and the child environment
    was scrubbed of PATHEXT. This resolves argv[0] against the PATH of the
    environment the child will actually get (`env`, already merged by
    `with_venv_path`), trying the name as-is and then each PATHEXT extension
    (`npm` -> `npm.cmd`, `tool` -> `tool.exe`/`tool.bat`/...).

    A name that already points at an existing file (absolute or relative to
    `cwd`) is left untouched, as is everything on POSIX, a string command
    (shell path), or a name nothing resolves -- the original argv then
    reaches Popen and fails with the usual, honest error. Only argv[0] is
    ever rewritten; the arguments pass through verbatim.
    """
    if os.name != "nt" or not isinstance(argv, (list, tuple)) or not argv:
        return list(argv) if isinstance(argv, (list, tuple)) else argv
    name = str(argv[0])
    if not name or not name.strip():
        return list(argv)
    exts = pathext_entries(env)
    has_ext = any(name.lower().endswith(e) for e in exts)
    # An explicit path (or a bare name that already exists in cwd) wins.
    direct = Path(name)
    if not direct.is_absolute():
        direct = Path(cwd or ".") / name
    try:
        if direct.is_file():
            return list(argv)
    except OSError:
        pass
    if "\\" in name or "/" in name:
        # A relative/absolute path that did not exist as-is: try its
        # directory with the PATHEXT extensions before giving up.
        bases = [Path(name) if Path(name).is_absolute()
                 else Path(cwd or ".") / name]
        search = [(b.parent, b.name) for b in bases]
    else:
        # CreateProcess searches the current directory before PATH; mirror
        # that order so resolution picks the same file the launcher would.
        dirs = ([str(cwd)] if cwd else []) + _path_dirs(env)
        search = [(Path(d), name) for d in dirs if d]
    for base, stem in search:
        for cand in ([stem] if has_ext else []) + [stem + e for e in exts]:
            try:
                p = base / cand
                if p.is_file():
                    return [str(p)] + [str(a) for a in argv[1:]]
            except OSError:
                continue
    return list(argv)


def _run_deadline() -> float | None:
    """The active session's run deadline (monotonic seconds), or None."""
    try:
        from . import session_ctx
        rb = session_ctx.current_run_budget()
        if rb is not None:
            return rb.deadline_monotonic
    except Exception:
        pass
    return None


def clamp_timeout(timeout: float | None, deadline: float | None, *,
                  now: float | None = None) -> tuple[float | None, str]:
    """Clamp a child-launch ``timeout`` to a run ``deadline``.

    Returns ``(timeout, refusal)``. ``timeout`` is the clamped wall-clock limit
    (None = unbounded); ``refusal`` is a non-empty reason when the deadline has
    already passed and the child must NOT be launched (so a run never silently
    extends its budget past a deadline). Both ``timeout`` and ``deadline`` are
    ``time.monotonic()``-based; ``now`` defaults to ``time.monotonic()``.
    """
    if deadline is None:
        return timeout, ""
    now = time.monotonic() if now is None else float(now)
    remaining = float(deadline) - now
    if remaining <= 0:
        return None, "run deadline passed before the child launched"
    if timeout is not None and timeout > 0:
        return min(float(timeout), remaining), ""
    return remaining, ""


def shadow_environment(root, *, cfg=None, bin_dirs=None):
    """A scrubbed child environment for isolated shadow tests (§3.7).

    Creates a private HOME and TMP under a fresh temporary directory (so a
    test that writes ``~/.cache``, ``$TMP`` or ``$TEMP`` cannot touch the
    user's real files), scrubs ambient API keys/tokens through
    ``safety.child_env``, and prepends the project's venv directories to PATH.
    Returns ``(home, tmp, env)``; the caller owns cleanup of ``home.parent``.
    """
    base = Path(tempfile.mkdtemp(prefix="pedacito-shadow-home-")).resolve()
    home = base / "home"
    tmp = base / "tmp"
    home.mkdir()
    tmp.mkdir()
    from . import safety
    env = safety.child_env(cfg)
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMP": str(tmp),
        "TMPDIR": str(tmp),
        "TEMP": str(tmp),
    })
    return home, tmp, with_venv_path(env, root, bin_dirs=bin_dirs)


def allocate_loopback_ports(n: int = 1) -> list[int]:
    """Reserve ``n`` free loopback ports and return them (bind-then-close).

    Port selection is NOT a network namespace: these are merely ports that
    were free at allocation time, so a shadow test can bind its own servers
    without colliding with the harness. It does not isolate the network, and
    Windows cannot promise network isolation.
    """
    import socket
    ports: list[int] = []
    socks: list[socket.socket] = []
    try:
        for _ in range(max(1, int(n))):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            socks.append(s)
            ports.append(s.getsockname()[1])
    finally:
        for s in socks:
            s.close()
    return ports


def spawn(command, *, cwd, env: dict | None = None,
          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
          suspended: bool = False, bin_dirs: tuple | list | None = None
          ) -> subprocess.Popen:
    """Start a child in its own process group without waiting for it.

    Used by the screenshot and browser actions, which later `terminate()` the
    whole tree, and by the background-server registry. Output is discarded
    unless the caller passes PIPE. `suspended` (Windows only) starts the
    child frozen so the caller can put it in a job object before it runs a
    single instruction -- job membership is inherited at creation, so a
    child that runs first can spawn descendants that escape the job. The
    caller MUST resume it (see `processes._resume_child`)."""
    kwargs = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    elif suspended:
        kwargs["creationflags"] = _CREATE_SUSPENDED
    child_env = with_venv_path(env, cwd, bin_dirs=bin_dirs)
    if os.name == "nt" and isinstance(command, (list, tuple)):
        command = resolve_executable(command, child_env, cwd)
    refusal = _protected_spawn_refusal()
    if refusal:
        raise PermissionError(refusal)
    return subprocess.Popen(
        command, cwd=str(cwd), stdin=subprocess.DEVNULL,
        stdout=stdout, stderr=stderr,
        env=child_env, **kwargs)


def terminate(proc: subprocess.Popen) -> None:
    """Kill a process started by spawn() or run(), including its descendants."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        except Exception:
            pass
        try:
            proc.kill()
        except OSError:
            pass
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        # Leader may already be gone while orphaned grandchildren remain in its
        # process group (spawn()/run() make proc.pid the session/group leader).
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.kill()
        except OSError:
            pass
        return
    except (PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
        return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def kill_tree(proc: subprocess.Popen) -> None:
    """Alias for terminate(): kill a spawned process and its whole tree."""
    terminate(proc)


def _register_subprocess(p: subprocess.Popen, command) -> str | None:
    """Register the live Popen as a session `subprocess` resource (no-op when
    no session is bound or the registry is absent). Returns the resource id."""
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
    except Exception:
        return None
    if sess is None or sess.resource_registry is None:
        return None
    label = " ".join(str(x) for x in command)[:120]
    try:
        return sess.resource_registry.register(
            "subprocess", label, lambda: terminate(p))
    except Exception:
        return None


def _unregister_subprocess(resource_id: str | None) -> None:
    if not resource_id:
        return
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        if sess is not None and sess.resource_registry is not None:
            sess.resource_registry.unregister(resource_id)
    except Exception:
        pass


def _cancel_requested_proc(cancel_event: threading.Event | None) -> bool:
    """True when the explicit cancel_event or the bound session's is set."""
    if cancel_event is not None and cancel_event.is_set():
        return True
    try:
        from . import session_ctx
        sess = session_ctx.current_session()
        if sess is not None and sess.cancel_event.is_set():
            return True
    except Exception:
        pass
    return False


def _run_windows_sandboxed(command, *, cwd, timeout, idle_timeout, max_output,
                           env, stdin_text, cancel_event, writable_dirs=(),
                           bin_dirs=None, sandbox_mode="workspace-write",
                           extra_rw_paths=(), allowed_loopback_ports=()):
    """Run `command` through the Windows Job Object + restricted-token sandbox
    and map the result onto `run()`'s (rc, output, stopped, seconds) shape.

    `extra_rw_paths` (WP-8502a/b) are extra directories to relabel Low
    Integrity so the child can write them (merged into `writable_dirs` only in
    `workspace-write` mode, mirroring `sandbox_win.run_sandboxed`).
    `allowed_loopback_ports` are validated defensively but carry no per-port
    kernel filtering without an AppContainer (the honest fallback is disclosed
    by `sandbox.wrap`)."""
    from . import sandbox_win
    started = time.monotonic()
    full_env = with_venv_path(env, cwd, bin_dirs=bin_dirs)
    command = resolve_executable(list(command), full_env, cwd)
    # Merge the dynamic extra-rw paths into the writable dirs the child may
    # write (Low-Integrity relabel), matching `sandbox_win.run_sandboxed`; in
    # `read-only` mode dynamic writes never grant the child write access.
    writable = tuple(Path(p) for p in (writable_dirs or ()))
    extra = tuple(Path(p) for p in (extra_rw_paths or ()) if p is not None)
    if sandbox_mode != "read-only" and extra:
        writable = tuple(dict.fromkeys((*writable, *extra)))
    # Defensively keep only well-formed ports (the strict fail-closed check
    # already ran in `sandbox.wrap`).
    try:
        ports = sandbox_win._sanitize_ports(allowed_loopback_ports)
    except Exception:
        ports = ()
    del ports  # recorded; no per-port kernel filtering without AppContainer
    try:
        rc, out, err, _elapsed, stopped = sandbox_win._run_nt(
            list(command), cwd=Path(cwd), env=full_env,
            timeout=timeout or None, idle_timeout=idle_timeout,
            max_output=max_output, stdin_text=stdin_text,
            cancel_event=cancel_event,
            writable_dirs=writable,
            sandbox_mode=sandbox_mode)
    except Exception as exc:            # sandbox unavailable at dispatch time
        return None, str(exc), "error", time.monotonic() - started
    if stopped == "error" or (err and not out):
        # `_run_nt` reports a spawn failure as `(None, "", diagnostic, ...)`;
        # surfacing only `out` would hand the caller empty text, so preserve
        # the diagnostic and combine it with any partial output.
        combined = f"{out}\n{err}".strip() if out and err else (err or out)
        return rc, combined, stopped, time.monotonic() - started
    return rc, out, stopped, time.monotonic() - started


def _is_git_command(command) -> bool:
    """True when `command` invokes `git` (its argv[0] basename is `git` or
    `git.exe`, including when wrapped by `bwrap` / `sandbox_linux` /
    `sandbox-exec` before `--`), so a legitimate `git init` is exempt from
    `.git` reaping under the guarded-path creation guard (WP-9002)."""
    tokens: list[str] = []
    if isinstance(command, (list, tuple)):
        tokens = [str(x) for x in command if x is not None]
    elif isinstance(command, str):
        tokens = command.strip().split()
    if not tokens:
        return False
    head = tokens[0]
    head_name = Path(head).name.lower()
    if head_name in ("git", "git.exe"):
        return True
    # Unwrap sandbox prefix (`bwrap ... -- git init`,
    # `python -m pedacito.sandbox_linux ... -- git init`,
    # `sandbox-exec -p <profile> git init`).
    if "--" in tokens and (
            head_name in ("bwrap", "sandbox-exec")
            or "pedacito.sandbox_linux" in tokens):
        idx = tokens.index("--")
        if idx + 1 < len(tokens):
            return Path(tokens[idx + 1]).name.lower() in ("git", "git.exe")
    if head_name == "sandbox-exec" and len(tokens) >= 4 and tokens[1] in ("-p", "-f"):
        return Path(tokens[3]).name.lower() in ("git", "git.exe")
    return False


def _guarded_reap_notice(root, missing_before, git_command, out: str) -> str:
    """Remove any `GUARDED` path a workspace-write command planted and append a
    notice naming them (WP-9002). Returns the (possibly extended) output."""
    if missing_before is None:
        return out
    from . import sandbox
    planted = sandbox.reap_planted_guarded(
        root, missing_before, git_command=git_command)
    if not planted:
        return out
    notice = ("[sandbox] blocked creation of guarded path(s): "
              + ", ".join(planted))
    if out:
        return out + "\n" + notice
    return notice


DEFAULT_SILENT_WALL_SECONDS = 120.0


def _resolve_limits(timeout: float | None,
                    max_wall_seconds: float | None,
                    idle_timeout: float,
                    expected_silent: bool) -> tuple[float | None, float]:
    """Combine `timeout` / `max_wall_seconds` and `idle_timeout` / `expected_silent`.

    When `expected_silent` is True, output-heartbeat idle killing is disabled
    while a finite wall-clock ceiling is guaranteed (`timeout` /
    `max_wall_seconds`, falling back to `DEFAULT_SILENT_WALL_SECONDS`).
    """
    if max_wall_seconds is not None:
        wall_val = float(max_wall_seconds)
        if wall_val <= 0:
            raise ValueError("max_wall_seconds must be positive")
    else:
        wall_val = None

    t_val = float(timeout) if timeout is not None and float(timeout) > 0 else None
    if t_val is not None and wall_val is not None:
        eff_timeout = min(t_val, wall_val)
    elif wall_val is not None:
        eff_timeout = wall_val
    else:
        eff_timeout = t_val

    if expected_silent and eff_timeout is None:
        eff_timeout = DEFAULT_SILENT_WALL_SECONDS

    eff_idle = 0.0 if expected_silent else max(0.0, float(idle_timeout or 0.0))
    return eff_timeout, eff_idle


def run(command, *, cwd, timeout: float | None = None,
        idle_timeout: float = 0, shell: bool = False,
        max_output: int = 8000, env: dict | None = None,
        stdin_text: str | None = None,
        cancel_event: threading.Event | None = None,
        max_wall_seconds: float | None = None,
        expected_silent: bool = False,
        windows_sandbox: bool = False,
        writable_dirs: tuple = (),
        bin_dirs: tuple | list | None = None,
        sandbox_mode: str = "workspace-write",
        sandbox_extra_rw: tuple = (),
        sandbox_loopback_ports: tuple[int, ...] = (),
        ) -> tuple[int | None, str, str, float]:
    """Run `command` and return (returncode, output, stopped, seconds).

    `timeout` / `max_wall_seconds` enforce the hard finite wall-clock ceiling
    (when both are given, the stricter limit applies); `idle_timeout` stops
    the process after that many seconds with no output (0 disables it, and
    `expected_silent=True` suppresses idle killing while always keeping a
    finite wall-clock deadline). `stopped` is one
    of "", "idle", "timeout", "cancelled", "unreaped" (the child could not be
    reaped within the cleanup grace period -- reported as a failure), or
    "error" (could not start). The timeout is clamped to the active run's
    remaining deadline (see `session_ctx.RunBudget`) so a child never runs past
    a deadline; an already-passed deadline refuses to launch ("cancelled").
    Output is combined stdout+stderr, capped at about `max_output` characters
    by keeping the head and the tail (test summaries and tracebacks end the
    output).

    `cancel_event` is an optional ``threading.Event``; when it (or the bound
    session's ``cancel_event``) is set the child is terminated and ``stopped``
    reports "cancelled".

    `windows_sandbox` (Windows only) runs the child under the built-in Job
    Object + restricted-token sandbox instead of a plain `Popen`.
    `writable_dirs` (Windows sandbox only) lists extra directories the child
    may write; they come from `cfg.sandbox_writable`.
    `sandbox_mode` (Windows sandbox only) is "read-only" or "workspace-write":
    in "read-only" mode the project root is NOT relabeled Low Integrity, so the
    child cannot write the workspace.
    `sandbox_extra_rw` / `sandbox_loopback_ports` (Windows sandbox only,
    WP-8502b) are the dynamic per-command grants: extra directories to relabel
    writable and the exact loopback ports a `CAT_LOCAL_SERVICE` command may
    reach, forwarded to the Windows sandbox backend.
    `bin_dirs` overrides the legacy venv PATH probe with a resolved
    environment's bin directories (see `env_resolve.command_env`).
    """
    eff_timeout, eff_idle = _resolve_limits(
        timeout, max_wall_seconds, idle_timeout, bool(expected_silent))
    timeout, refusal = clamp_timeout(eff_timeout, _run_deadline())
    if refusal:
        return None, refusal, "cancelled", 0.0
    if _cancel_requested_proc(cancel_event):
        return None, "", "cancelled", 0.0
    # WP-9002 guarded-path creation guard: a workspace-write command must not
    # plant guard rails (`.git`, `.pedacito`, project config) that did not
    # already exist. Record what is absent, then reap anything the command
    # plants afterwards (`git init` is exempt for `.git`).
    missing_before = None
    git_command = False
    if sandbox_mode == "workspace-write":
        from . import sandbox
        missing_before = sandbox.snapshot_missing_guarded(cwd)
        git_command = _is_git_command(command)
    if windows_sandbox and os.name == "nt":
        refusal = _protected_spawn_refusal()
        if refusal:
            return None, refusal, "error", 0.0
        rc, out, stopped, elapsed = _run_windows_sandboxed(
            command, cwd=cwd, timeout=timeout, idle_timeout=eff_idle,
            max_output=max_output, env=env, stdin_text=stdin_text,
            cancel_event=cancel_event, writable_dirs=writable_dirs,
            bin_dirs=bin_dirs, sandbox_mode=sandbox_mode,
            extra_rw_paths=tuple(Path(p) for p in (sandbox_extra_rw or ())
                                 if p is not None),
            allowed_loopback_ports=tuple(sandbox_loopback_ports or ()))
        out = _guarded_reap_notice(cwd, missing_before, git_command, out)
        return rc, out, stopped, elapsed
    timeout = float(timeout or 0)
    idle_timeout = float(eff_idle or 0)
    cap = max(200, int(max_output or 8000))
    head_cap = max(120, int(cap * 0.6))
    tail_cap = max(80, cap - head_cap)
    started = time.monotonic()
    kwargs = {}
    if os.name != "nt":
        # Its own session lets us signal the whole group on timeout.
        kwargs["start_new_session"] = True
    try:
        child_env = with_venv_path(env, cwd, bin_dirs=bin_dirs)
        if os.name == "nt" and not shell and isinstance(command, (list, tuple)):
            # WP-8104: resolve .cmd/.exe/.bat shims via PATHEXT against the
            # child's own PATH (a scrubbed env may have dropped PATHEXT).
            command = resolve_executable(command, child_env, cwd)
        refusal = _protected_spawn_refusal()
        if refusal:
            return None, refusal, "error", time.monotonic() - started
        p = subprocess.Popen(
            command, cwd=str(cwd),
            stdin=subprocess.DEVNULL if stdin_text is None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            shell=shell, env=child_env,
            **kwargs)
    except (OSError, ValueError) as e:
        return None, str(e), "error", time.monotonic() - started
    resource_id = _register_subprocess(p, command)
    feed_thread = None
    if stdin_text is not None and p.stdin is not None:
        def feed() -> None:
            try:
                p.stdin.write(stdin_text.encode("utf-8", "replace"))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    p.stdin.close()
                except (OSError, ValueError):
                    pass
        feed_thread = threading.Thread(target=feed, daemon=True)
        feed_thread.start()

    buf = bytearray()      # the first head_cap bytes
    tail = bytearray()     # rolling window: the last tail_cap bytes
    state = {"last": started, "overflow": False}
    lock = threading.Lock()

    def pump() -> None:
        pipe = p.stdout
        if pipe is None:
            return
        while True:
            try:
                chunk = pipe.read1(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            with lock:
                state["last"] = time.monotonic()
                if not state["overflow"]:
                    room = head_cap - len(buf)
                    if len(chunk) <= room:
                        buf.extend(chunk)
                        continue
                    buf.extend(chunk[:room])
                    state["overflow"] = True
                    chunk = chunk[room:]
                tail.extend(chunk)
                if len(tail) > tail_cap:
                    del tail[:len(tail) - tail_cap]

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()

    stopped = ""
    try:
        while True:
            # Cancellation wins over an already-dead child: SessionContext
            # .cancel() sets the event AND terminates the subprocess, so the
            # process can be reaped in the microseconds before this poll.
            if _cancel_requested_proc(cancel_event):
                stopped = "cancelled"
                terminate(p)
                break
            rc = p.poll()
            if rc is not None:
                break
            now = time.monotonic()
            if timeout and now - started >= timeout:
                stopped = "timeout"
                terminate(p)
                break
            with lock:
                last_out = state["last"]
            if idle_timeout and now - last_out >= idle_timeout:
                stopped = "idle"
                terminate(p)
                break
            if cancel_event is not None:
                cancel_event.wait(0.02)
            else:
                time.sleep(0.02)

        if not stopped and _cancel_requested_proc(cancel_event):
            stopped = "cancelled"
            terminate(p)

        try:
            rc = p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            terminate(p)
            try:
                rc = p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                rc = None
                stopped = "unreaped"   # an unreaped child is a failure, not a
                # silent budget extension
        reader.join(timeout=3)
        if reader.is_alive() and stopped in ("cancelled", "timeout", "idle"):
            terminate(p)
            reader.join(timeout=1)
    finally:
        _unregister_subprocess(resource_id)
        if feed_thread is not None and feed_thread.is_alive():
            feed_thread.join(timeout=1)
        if p.stdin is not None and (feed_thread is None or not feed_thread.is_alive()):
            try:
                p.stdin.close()
            except (OSError, ValueError, RuntimeError):
                pass
        if reader.is_alive():
            reader.join(timeout=1)
        if p.stdout is not None and not reader.is_alive():
            try:
                p.stdout.close()
            except (OSError, ValueError, RuntimeError):
                pass

    with lock:
        raw_buf = bytes(buf)
        overflow = state["overflow"]
        raw_tail = bytes(tail) if overflow else b""
    text = raw_buf.decode("utf-8", "replace")
    if overflow:
        tail_text = raw_tail.decode("utf-8", "replace")
        text = (text + "\n[... output truncated: middle omitted; kept the "
                f"first {head_cap} and last {tail_cap} chars ...]\n"
                + tail_text)
    text = _guarded_reap_notice(cwd, missing_before, git_command, text)
    return rc, text, stopped, time.monotonic() - started
