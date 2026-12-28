"""Detect and run the project, and keep the last crash traceback.

The runner is deliberately small and shell-free:

* :func:`detect_runnable_targets` lists static HTML pages an iframe can show
  and the commands a project can actually run (Python entrypoints, pytest and
  a custom ``run_cmd`` in ``.pedacito/config.json``).
* :func:`run_project_command` executes one target with ``shell=False`` from
  the project root, captures both streams, enforces a timeout and extracts
  Python tracebacks so the GUI/TUI can offer a one-click repair task.

Nothing here uses a browser.  A static ``index.html`` is previewed by the GUI
through its own read-only iframe endpoint; when ``PEDACITO_NO_BROWSER=1`` (or
a test process is running) child processes also get headless display guards.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

from . import proc, safety, surrogate_proxy

MAX_OUTPUT = 200_000
MAX_TRACEBACK = 16_000
DEFAULT_TIMEOUT = 15
#: Foreground shell commands still running after this many seconds are
#: automatically promoted to managed background jobs (live tail + cancel).
DEFAULT_AUTO_BACKGROUND_SECONDS = 5.0
AUTO_BACKGROUND_ENV = "PEDACITO_AUTO_BACKGROUND_SECONDS"

WEB_ENTRYPOINTS = ("index.html", "public/index.html", "dist/index.html")
PYTHON_ENTRYPOINTS = ("main.py", "app.py", "cli.py", "calculator.py", "game.py")
SHELL_ENTRYPOINTS = ("run.sh", "run.bat", "run.cmd")

_TRACEBACK_MARKERS = (
    "Traceback (most recent call last):",
    "Traceback (most recent call last):\r\n",
)

# One notice per process for a project whose untrusted state file carries a
# `run_cmd`/`run_cmds` (see `_custom_commands`).
_warned_untrusted_cmd: set[str] = set()


# --- detection ----------------------------------------------------------------

def _project_root(root) -> Path:
    return Path(str(root)).expanduser().resolve()


def _read_project_config(root: Path) -> dict:
    try:
        data = json.loads((root / ".pedacito" / "config.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _python_bin() -> str:
    """The interpreter used for detected Python targets.

    Prefer the interpreter running Pedacito: it is the one with the harness's
    dependencies (pytest, pytest plugins) installed, unlike a random ``python``
    on PATH which may be a bare system interpreter (R13 runner observation).
    """
    exe = str(sys.executable or "").strip()
    if exe:
        return exe
    for name in ("python", "python3"):
        if shutil.which(name):
            return name
    return "python"


class Preview(dict):
    """One web preview target.

    It is a JSON-ready dict that also compares to its path and behaves like a
    path string in the common `p == "index.html"`, `"index.html" in web` and
    `Path(p)` checks, so simple callers do not need to learn the richer shape.
    """

    def __str__(self):
        return str(self.get("path") or "")

    def __fspath__(self):
        return str(self)

    def startswith(self, *args):
        return str(self).startswith(*args)

    def endswith(self, *args):
        return str(self).endswith(*args)

    def split(self, *args):
        return str(self).split(*args)

    def __eq__(self, other):
        if isinstance(other, str):
            return other in (self.get("path"), self.get("url"),
                             self.get("preview_url"))
        return dict.__eq__(self, other)

    __hash__ = None


class RunnableCommand(dict):
    """One runnable target; also compares to and prints as its command string."""

    def __str__(self):
        return str(self.get("command") or "")

    def __fspath__(self):
        return str(self)

    def startswith(self, *args):
        return str(self).startswith(*args)

    def endswith(self, *args):
        return str(self).endswith(*args)

    def split(self, *args):
        return str(self).split(*args)

    def __eq__(self, other):
        if isinstance(other, str):
            return other == self.get("command")
        return dict.__eq__(self, other)

    __hash__ = None


def _web_target(rel: str) -> Preview:
    url = "/api/runner/preview/" + quote(rel, safe="/")
    return Preview(path=rel, kind="html", url=url,
                   preview_url=url, live=True)


def _command_entry(command: str, *, kind: str, path: str = "",
                   argv=None, label: str = "", source: str = "detected",
                   cid: str = "") -> RunnableCommand:
    command = " ".join(str(command or "").split())
    if isinstance(argv, (list, tuple)):
        argv = [str(a) for a in argv]
    else:
        argv = []
    argv = argv or _split_command(command)
    return RunnableCommand(**{
        "id": cid or (kind + ("-" + path if path else "-" + command[:40])),
        "label": label or command,
        "command": command,
        "argv": argv,
        "kind": kind,
        "path": path,
        "source": source,
    })


def _python_tree(root: Path) -> tuple[bool, bool]:
    """(has Python sources, has test-looking sources or a tests/ dir)."""
    has_tests = (root / "tests").is_dir()
    has_sources = False
    skip = {".pedacito", ".git", ".hg", ".venv", "venv", "node_modules",
            "__pycache__", "dist", "build"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in skip]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            has_sources = True
            if has_tests or name.startswith("test_") or name.endswith("_test.py"):
                has_tests = True
    return has_sources, has_tests


def _custom_commands(root: Path) -> list[dict]:
    from . import config
    data = _read_project_config(root)
    raw = data.get("run_cmd") if "run_cmd" in data else data.get("run_cmds")
    if raw is None:
        return []
    # A cloned repo can ship `.pedacito/config.json` with a `run_cmd`; only a
    # project the user approved with `pedacito trust` may have its state file
    # run arbitrary commands from the one-click Run tab.
    proj_cfg = config.find_project_config(root)
    if proj_cfg is None or not config.is_trusted(proj_cfg):
        key = str(root)
        if key not in _warned_untrusted_cmd:
            _warned_untrusted_cmd.add(key)
            print(f"[runner] ignoring run_cmd/run_cmds from "
                  f"{root}/.pedacito/config.json: the project is not trusted "
                  "(run `pedacito trust` first)", file=sys.stderr)
        return []
    items = raw if isinstance(raw, list) else [raw]
    out: list[dict] = []
    for i, item in enumerate(items, 1):
        label = ""
        argv = None
        if isinstance(item, dict):
            label = str(item.get("label") or item.get("name") or "")
            argv = item.get("argv") or item.get("args")
            command = item.get("command") or item.get("cmd") \
                or item.get("run") or ""
            if not command and isinstance(argv, list) and argv:
                command = proc.join_command(argv)
        else:
            command = str(item or "")
        if not str(command).strip():
            continue
        out.append(_command_entry(
            str(command), kind="custom", path="", argv=argv,
            label=label or str(command), source="config",
            cid=f"custom-{i}"))
    return out


def detect_runnable_targets(root) -> dict:
    """Static preview pages and runnable commands for one workspace.

    The returned ``web`` list is ordered ``index.html``, ``public/index.html``,
    ``dist/index.html`` and each entry carries the iframe URL.  ``commands``
    contains Python entrypoints first, then pytest, a shell launcher and any
    ``run_cmd`` from ``.pedacito/config.json``.  Alias keys keep machine
    callers simple: ``web_previews``/``previews`` mirror ``web`` and
    ``runnable`` mirrors ``commands``.
    """
    root = _project_root(root)
    web: list[dict] = []
    if root.is_dir():
        for rel in WEB_ENTRYPOINTS:
            if (root / rel).is_file():
                web.append(_web_target(rel))

    commands: list[dict] = []
    python_paths: list[str] = []
    seen_cmds: set[str] = set()
    py = _python_bin()

    def add(entry: dict) -> None:
        key = entry["command"]
        if key and key not in seen_cmds:
            seen_cmds.add(key)
            commands.append(entry)

    if root.is_dir():
        for rel in PYTHON_ENTRYPOINTS:
            if (root / rel).is_file():
                python_paths.append(rel)
                add(_command_entry(
                    f"python {rel}", kind="python", path=rel,
                    argv=[py, rel], cid="python-" + rel.replace("/", "-")))

        # Any Python source gets the standard test command too: a project
        # without tests still answers honestly (pytest exits "no tests ran"),
        # and a generated test suite is one click away once it exists.
        if _python_tree(root)[0]:
            add(_command_entry(
                "pytest -q", kind="test", path="",
                argv=[py, "-m", "pytest", "-q"], cid="pytest-q"))

        for rel in SHELL_ENTRYPOINTS:
            if (root / rel).is_file():
                if rel.endswith(".sh"):
                    argv = ["bash", rel]
                else:
                    argv = [rel]
                add(_command_entry(rel, kind="shell", path=rel, argv=argv,
                                   cid="shell-" + rel.replace(".", "-")))

        for entry in _custom_commands(root):
            add(entry)

    custom = [c for c in commands if c["kind"] == "custom"]
    return {
        "root": str(root),
        "web": web,
        "web_previews": web,
        "previews": web,
        "html": [w["path"] for w in web],
        "commands": commands,
        "runnable": commands,
        "run_cmds": [c["command"] for c in commands],
        "python": python_paths,
        "python_entrypoints": python_paths,
        "custom": custom,
        "has_preview": bool(web),
    }


# --- execution ----------------------------------------------------------------

def _display_argv(argv: list[str]) -> str:
    try:
        return proc.join_command(argv)
    except (TypeError, ValueError):
        return " ".join(argv)


def _split_command(cmd) -> list[str]:
    if isinstance(cmd, (list, tuple)):
        return [str(a) for a in cmd]
    text = str(cmd or "").strip()
    if not text:
        return []
    try:
        return proc.split_command(text)
    except ValueError:
        return text.split()


def _argv_for(cmd) -> tuple[list[str], str]:
    """(argv, display string) for a string, argv list or detected target."""
    if isinstance(cmd, dict):
        argv = cmd.get("argv")
        if isinstance(argv, (list, tuple)) and argv:
            argv = [str(a) for a in argv]
        else:
            argv = _split_command(cmd.get("command") or cmd.get("cmd"))
        display = str(cmd.get("command") or cmd.get("cmd")
                      or _display_argv(argv))
        return argv, display
    if isinstance(cmd, (list, tuple)):
        argv = [str(a) for a in cmd]
        return argv, _display_argv(argv)
    argv = _split_command(cmd)
    return argv, " ".join(str(cmd or "").split())


def _headless() -> bool:
    flag = str(os.environ.get("PEDACITO_NO_BROWSER") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    return ("PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules)


# The Run-tab child environment uses `safety.child_env`'s allow-list scrub:
# ambient API keys and tokens never reach a command the GUI/TUI launches. The
# allow-list (not a block-list) is the boundary -- an exported variable only
# reaches the child if its name is in `safety._ENV_ALLOW` (or the user listed
# it in `env_passthrough`), so a future secret naming scheme cannot slip past.


def _child_env(root=None) -> dict:
    env = safety.child_env()
    if root is not None:
        # Make the project root importable for test runners even when a
        # console script (not ``python -m``) is the actual executable, so
        # ``from hello import greet`` in tests/ works from the project root.
        root_s = str(root)
        existing = str(env.get("PYTHONPATH") or "")
        env["PYTHONPATH"] = (root_s + (os.pathsep + existing if existing
                                       else ""))
    if _headless():
        # Keep a GUI/Tk app from trying to open a window in a test or a
        # browser-less server; console apps ignore all of these.
        env.setdefault("PEDACITO_NO_BROWSER", "1")
        env.setdefault("BROWSER", "true")
        env.setdefault("MPLBACKEND", "Agg")
    # Defense in depth: even if an ambient variable slipped past the
    # allow-list scrub, known raw secrets become opaque surrogate handles and
    # unknown credential-shaped variables are dropped.
    return surrogate_proxy.sanitize_env(env)


def auto_background_threshold() -> float:
    """Configured foreground auto-background threshold in seconds (default 5).

    The ``PEDACITO_AUTO_BACKGROUND_SECONDS`` environment variable overrides the
    default; ``0`` (or negative) disables automatic backgrounding.
    """
    raw = str(os.environ.get(AUTO_BACKGROUND_ENV, "") or "").strip()
    if not raw:
        return float(DEFAULT_AUTO_BACKGROUND_SECONDS)
    try:
        val = float(raw)
    except ValueError:
        return float(DEFAULT_AUTO_BACKGROUND_SECONDS)
    return val


def _background_info_dict(info) -> dict:
    return {
        "job_id": str(getattr(info, "job_id", "") or ""),
        "command": str(getattr(info, "command", "") or ""),
        "status": str(getattr(info, "status", "") or ""),
        "pid": int(getattr(info, "pid", 0) or 0),
        "started_at": float(getattr(info, "started_at", 0.0) or 0.0),
        "exit_code": getattr(info, "exit_code", None),
        "log_tail": str(getattr(info, "log_tail", "") or ""),
    }


def poll_background_command(root, job_id: str, *, tail_lines: int = 40) -> dict:
    """Live snapshot (status + redacted log tail) for a backgrounded command."""
    from . import processes
    return _background_info_dict(
        processes.poll_async_job(root, job_id, tail_lines=tail_lines))


def cancel_background_command(root, job_id: str) -> dict:
    """Cancel a promoted/background command and its descendant tree."""
    from . import processes
    return _background_info_dict(processes.cancel_async_job(root, job_id))


def _clip(text: str, limit: int = MAX_OUTPUT) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[... output truncated ...]"


def extract_traceback(*streams: str) -> str:
    """The first Python traceback in any stream (or "")."""
    for text in streams:
        text = str(text or "")
        if not text:
            continue
        starts = [text.find(marker) for marker in _TRACEBACK_MARKERS]
        starts = [i for i in starts if i >= 0]
        if not starts:
            continue
        block = text[min(starts):].strip()
        # A later log line ("[exit]") does not belong to the traceback; stop
        # at a process banner only when it clearly starts a new section.
        block = re.split(
            r"\n(?=(?:\[|>>>|Traceback \(most recent call last\):))",
            block, maxsplit=1)[0]
        return block[:MAX_TRACEBACK]
    return ""


def _execution_fields(root, argv: list[str]) -> dict:
    """Expose the actual execution contract (cwd + interpreter) so callers
    and tests verify where/how the command ran instead of trusting a label."""
    root_s = str(root or "")
    exe = str(argv[0]) if argv else ""
    base = os.path.basename(exe).lower()
    is_python = bool(exe) and (
        exe == str(sys.executable)
        or base in ("python", "python3", "python.exe", "python3.exe"))
    interpreter = str(sys.executable) if is_python else exe
    return {
        "cwd": root_s,
        "root": root_s,
        "project_root": root_s,
        "executable": exe,
        "interpreter": interpreter,
        "python": str(sys.executable),
    }


def _normalize_argv(argv: list[str]) -> list[str]:
    """Resolve bare python/pytest invocations to the running interpreter and
    ``python -m pytest`` so a console-script pytest on PATH cannot run with a
    different interpreter or miss the project root on sys.path."""
    if not argv:
        return []
    out = [str(a) for a in argv]
    exe = out[0]
    base = os.path.basename(exe).lower()
    if base in ("python", "python3", "python.exe", "python3.exe") \
            and not os.path.isabs(exe):
        out[0] = str(sys.executable)
    elif base in ("pytest", "pytest.exe", "pytest.cmd", "py.test",
                  "py.test.exe", "py.test.cmd"):
        out = [str(sys.executable), "-m", "pytest", *out[1:]]
    return out


def _failure_result(command: str, argv: list[str], *, exit_code: int,
                    stdout: str = "", stderr: str = "", detail: str = "",
                    duration_ms: int = 0, elapsed_seconds: float | None = None,
                    timed_out: bool = False, cancelled: bool = False,
                    stopped: str = "", expected_silent: bool = False,
                    root=None) -> dict:
    tb = extract_traceback(stderr, stdout)
    if detail:
        stderr = (stderr + ("\n" if stderr else "") + detail).strip()
    secs = (float(elapsed_seconds) if elapsed_seconds is not None
            else float(duration_ms) / 1000.0)
    result = {
        "ok": exit_code == 0 and not tb and not timed_out and not cancelled,
        "exit_code": exit_code,
        "stdout": _clip(stdout),
        "stderr": _clip(stderr),
        "traceback_summary": tb,
        "command": command,
        "argv": argv,
        "duration_ms": int(duration_ms),
        "elapsed_seconds": round(secs, 6),
        "timed_out": bool(timed_out),
        "cancelled": bool(cancelled),
        "stopped": str(stopped or ""),
        "expected_silent": bool(expected_silent),
    }
    result.update(_execution_fields(root, argv))
    return result


def _resolve_wall_seconds(timeout: float | None,
                          max_wall_seconds: float | None) -> float:
    if max_wall_seconds is not None:
        try:
            wall_limit = float(max_wall_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid max_wall_seconds: {max_wall_seconds!r}") from exc
        if wall_limit <= 0:
            raise ValueError("max_wall_seconds must be positive")
    else:
        wall_limit = None

    if timeout is not None:
        try:
            t_val = max(0.1, float(timeout))
        except (TypeError, ValueError):
            t_val = float(DEFAULT_TIMEOUT)
        return min(t_val, wall_limit) if wall_limit is not None else t_val
    if wall_limit is not None:
        return wall_limit
    return float(DEFAULT_TIMEOUT)


def run_project_command(
    root,
    cmd=None,
    timeout: float | None = None,
    idle_timeout: float = 0.0,
    max_wall_seconds: float | None = None,
    expected_silent: bool = False,
    cancel_event: threading.Event | None = None,
    auto_background_after: float | None = None,
) -> dict:
    """Run one project command from `root` without a shell.

    Returns ``{ok, exit_code, stdout, stderr, traceback_summary, command,
    argv, duration_ms, elapsed_seconds, timed_out, cancelled, stopped,
    expected_silent, backgrounded}``. ``cmd`` may be a command string, an
    argv list, a detected target dict, or None (the first detected command is
    used).

    `timeout` / `max_wall_seconds` enforce a finite wall-clock ceiling
    (defaulting to `DEFAULT_TIMEOUT` when neither is provided); `idle_timeout`
    stops silent hangs after that many seconds without output unless
    `expected_silent=True`, which disables idle killing while preserving
    the bounded finite wall deadline and `cancel_event`.

    ``auto_background_after`` (default: :func:`auto_background_threshold`,
    5.0s) promotes a still-running foreground command to a managed background
    job. The returned result then has ``backgrounded=True``, ``job_id``,
    ``pid``, ``status="running"``, ``stopped="backgrounded"`` and
    ``log_tail``; use :func:`poll_background_command` for live output and
    :func:`cancel_background_command` for immediate cancellation. Short
    commands keep the normal synchronous result shape and behaviour.
    """
    root = _project_root(root)
    if not root.is_dir():
        return _failure_result("", [], exit_code=127, root=root,
                               detail=f"workspace is not a directory: {root}")

    if cmd is None:
        targets = detect_runnable_targets(root)
        if not targets["commands"]:
            return _failure_result(
                "", [], exit_code=127, root=root,
                detail="No runnable command detected in this project.")
        cmd = targets["commands"][0]

    argv, display = _argv_for(cmd)
    if not argv:
        return _failure_result(display, [], exit_code=127, root=root,
                               detail="Empty command.")

    # Always run Python/pytest commands with the interpreter that is running
    # Pedacito (never a PATH python/console-script pytest that may lack the
    # project deps or sys.path entry), from the resolved project root.
    normalized = _normalize_argv(argv)
    if normalized != argv:
        argv = normalized
        if display.startswith(("python ", "python3 ")):
            display = "python " + " ".join(argv[1:])
        elif display.startswith(("pytest ", "pytest", "py.test")):
            display = "pytest" + display[len("pytest"):] \
                if display.startswith("pytest") else display

    wall_s = _resolve_wall_seconds(timeout, max_wall_seconds)
    try:
        idle_s = max(0.0, float(idle_timeout or 0.0))
    except (TypeError, ValueError):
        idle_s = 0.0
    silent = bool(expected_silent)
    if auto_background_after is None:
        background_after = auto_background_threshold()
    else:
        try:
            background_after = float(auto_background_after)
        except (TypeError, ValueError):
            background_after = float(DEFAULT_AUTO_BACKGROUND_SECONDS)
    child_env = _child_env(root)

    started = time.monotonic()
    # Use the managed auto-background path only when promotion can happen
    # before the wall/idle deadline; shorter explicit deadlines keep the exact
    # existing proc.run path (and its guarded-path reap behaviour).
    use_managed = bool(
        background_after > 0
        and (wall_s <= 0 or wall_s > background_after)
    )
    promoted_info: dict | None = None
    if use_managed:
        from . import processes, sandbox
        # The managed path keeps its streaming log under `.pedacito/procs/
        # async/`; create that harness-owned directory BEFORE the guarded-path
        # snapshot so it is never mistaken for a path planted by the command.
        try:
            processes._async_dir(root).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        missing_before = sandbox.snapshot_missing_guarded(root)
        managed = processes.run_with_auto_background(
            root, argv, env=child_env, timeout_s=wall_s,
            idle_timeout=idle_s, expected_silent=silent,
            cancel_event=cancel_event, threshold_s=background_after,
            command_text=display)
        elapsed_s = float(managed.get("elapsed") or 0.0)
        elapsed = int(elapsed_s * 1000)
        if managed.get("promoted"):
            promoted_info = managed
        else:
            rc = managed.get("rc")
            out = str(managed.get("output") or "")
            stopped = str(managed.get("stopped") or "")
            out = proc._guarded_reap_notice(
                root, missing_before, proc._is_git_command(argv), out)
    else:
        # `proc.run` reaps the whole process group on timeout/idle/cancel and
        # bounds output (head and tail), unlike subprocess.run(capture_output).
        rc, out, stopped, run_elapsed = proc.run(
            argv, cwd=str(root), timeout=wall_s, idle_timeout=idle_s,
            max_wall_seconds=wall_s, expected_silent=silent,
            max_output=MAX_OUTPUT, env=child_env,
            cancel_event=cancel_event)
        elapsed_s = float(run_elapsed if run_elapsed is not None
                          else (time.monotonic() - started))
        elapsed = int(elapsed_s * 1000)

    if promoted_info is not None:
        info = promoted_info
        result = {
            "ok": True,
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "traceback_summary": "",
            "command": display,
            "argv": argv,
            "duration_ms": elapsed,
            "elapsed_seconds": round(elapsed_s, 6),
            "timed_out": False,
            "cancelled": False,
            "stopped": "backgrounded",
            "expected_silent": silent,
            "backgrounded": True,
            "auto_backgrounded": True,
            "job_id": str(info.get("job_id") or ""),
            "pid": int(info.get("pid") or 0),
            "status": str(info.get("status") or "running"),
            "log_tail": str(info.get("log_tail") or ""),
            "auto_background_after": background_after,
        }
        result.update(_execution_fields(root, argv))
        return result

    if stopped == "error":
        result = _failure_result(
            display, argv, exit_code=127,
            detail=f"Could not run {argv[0]!r}: {out}",
            duration_ms=elapsed, elapsed_seconds=elapsed_s,
            stopped="error", expected_silent=silent, root=root)
        result["backgrounded"] = False
        return result
    if stopped == "timeout":
        result = _failure_result(
            display, argv, exit_code=124, stdout=out,
            detail=f"Command timed out after {wall_s:g}s (wall limit).",
            duration_ms=elapsed, elapsed_seconds=elapsed_s,
            timed_out=True, stopped="timeout", expected_silent=silent, root=root)
        result["backgrounded"] = False
        return result
    if stopped == "idle":
        result = _failure_result(
            display, argv, exit_code=124, stdout=out,
            detail=f"Command timed out after {idle_s:g}s with no output (idle limit).",
            duration_ms=elapsed, elapsed_seconds=elapsed_s,
            timed_out=True, stopped="idle", expected_silent=silent, root=root)
        result["backgrounded"] = False
        return result
    if stopped == "cancelled":
        result = _failure_result(
            display, argv, exit_code=130, stdout=out,
            detail="Command cancelled.",
            duration_ms=elapsed, elapsed_seconds=elapsed_s,
            cancelled=True, stopped="cancelled", expected_silent=silent, root=root)
        result["backgrounded"] = False
        return result
    if stopped == "unreaped":
        result = _failure_result(
            display, argv, exit_code=1, stdout=out,
            detail="Command did not exit cleanly after termination.",
            duration_ms=elapsed, elapsed_seconds=elapsed_s,
            stopped="unreaped", expected_silent=silent, root=root)
        result["backgrounded"] = False
        return result

    stdout = out
    stderr = ""
    tb = extract_traceback(stderr, stdout)
    result = {
        "ok": rc == 0 and not tb,
        "exit_code": int(rc) if rc is not None else 1,
        "stdout": _clip(stdout),
        "stderr": _clip(stderr),
        "traceback_summary": tb,
        "command": display,
        "argv": argv,
        "duration_ms": elapsed,
        "elapsed_seconds": round(elapsed_s, 6),
        "timed_out": False,
        "cancelled": False,
        "stopped": "",
        "expected_silent": silent,
        "backgrounded": False,
    }
    result.update(_execution_fields(root, argv))
    return result


def execution_contract(root) -> dict:
    """The interpreter/project-root contract the runner executes a command
    with: resolved cwd, the running Python executable, and the standard
    project-root test invocation."""
    root = _project_root(root)
    return {
        "cwd": str(root),
        "project_root": str(root),
        "python": str(sys.executable),
        "pytest_argv": [str(sys.executable), "-m", "pytest", "-q"],
        "pythonpath": str(root),
    }


def crash_prompt(result: dict, task: str = "") -> str:
    """A repair task carrying the exact command, exit code and traceback."""
    result = result or {}
    command = str(result.get("command") or "(unknown command)")
    code = result.get("exit_code", "?")
    tb = str(result.get("traceback_summary") or "").strip()
    stderr = str(result.get("stderr") or "").strip()
    stdout = str(result.get("stdout") or "").strip()
    lines = [
        "Fix this crash.",
        "",
        f"Command: {command}",
        f"Exit code: {code}",
    ]
    if result.get("timed_out"):
        lines.append("The command timed out.")
    elif result.get("cancelled"):
        lines.append("The command was cancelled.")
    if tb:
        lines += ["", "Traceback:", tb]
    elif stderr:
        lines += ["", "stderr:", stderr[-6000:]]
    elif stdout:
        lines += ["", "stdout:", stdout[-4000:]]
    if task:
        lines += ["", f"Context: {task}"]
    lines += [
        "",
        "Reproduce the failing command, find the cause, and fix it. Re-run "
        "the command afterwards and report the result.",
    ]
    return "\n".join(lines)
