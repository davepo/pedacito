"""Execution tools and the central dispatcher.

``tool_run``, async jobs, the centralized execution-approval gate,
``tool_screenshot``, ``tool_browser``, ``tool_serve``, ``run_test`` and the
``dispatch`` entry point.
"""

from __future__ import annotations

import contextvars
import copy
import fnmatch
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .. import (browser, env_resolve, proc, safety, sandbox, security,
                vision)

from ._common import (
    _as_int as _as_int,
    _as_text as _as_text,
    _pkg_call as _pkg_call,
    _rel_or_abs as _rel_or_abs,
    _root_rel as _root_rel,
)
_ACTION_PARENT_ACTION_ID: contextvars.ContextVar[str | None] = (
    contextvars.ContextVar("pedacito_action_parent_action_id", default=None)
)
_PARENT_EVIDENCE_LOCK = threading.RLock()


def _action_parent_override() -> str | None:
    try:
        return _ACTION_PARENT_ACTION_ID.get()
    except Exception:
        return None


from .schema import (
    API_ACTION as API_ACTION,
    APPEND_ACTION as APPEND_ACTION,
    BROWSER_ACTION as BROWSER_ACTION,
    CODEMOD_ACTION as CODEMOD_ACTION,
    DELETE_ACTION as DELETE_ACTION,
    EXTERNAL_MOVE_ACTION as EXTERNAL_MOVE_ACTION,
    EXTERNAL_DELETE_ACTION as EXTERNAL_DELETE_ACTION,
    DIAGNOSE_ACTION as DIAGNOSE_ACTION,
    DIFF_ACTION as DIFF_ACTION,
    FETCH_URL_ACTION as FETCH_URL_ACTION,
    GENERATE_IMAGE_ACTION as GENERATE_IMAGE_ACTION,
    GIT_DIFF_ACTION as GIT_DIFF_ACTION,
    MCP_ACTION as MCP_ACTION,
    MCP_CALL_ACTION as MCP_CALL_ACTION,
    MCP_CODE_ACTION as MCP_CODE_ACTION,
    MOVE_ACTION as MOVE_ACTION,
    MUTATING_ACTIONS as MUTATING_ACTIONS,
    RUN_ACTION as RUN_ACTION,
    RUN_TEST_ACTION as RUN_TEST_ACTION,
    SCREENSHOT_ACTION as SCREENSHOT_ACTION,
    TODO_ACTION as TODO_ACTION,
    UNDO_ACTION as UNDO_ACTION,
    USAGES_ACTION as USAGES_ACTION,
    WEB_SEARCH_ACTION as WEB_SEARCH_ACTION,
)
from .navigation import (
    DEFAULT_OBSERVATION_CHARS as DEFAULT_OBSERVATION_CHARS,
    SCRATCH_SPILL_ACTIONS as SCRATCH_SPILL_ACTIONS,
    economy_child_gate as economy_child_gate,
    economy_fan_out_gate as economy_fan_out_gate,
    economy_state as economy_state,
    hosted_observation_cap as hosted_observation_cap,
    inherit_economy_state as inherit_economy_state,
    spill_observation as spill_observation,
    tool_api as tool_api,
    tool_callers as tool_callers,
    tool_context as tool_context,
    tool_diagnose as tool_diagnose,
    tool_diff as tool_diff,
    tool_find as tool_find,
    tool_grep as tool_grep,
    tool_lsp as tool_lsp,
    tool_outline as tool_outline,
    tool_read as tool_read,
    tool_sessions as tool_sessions,
    tool_todo as tool_todo,
    tool_usages as tool_usages,
)
from .write import (
    _note_created as _note_created,
    _note_mutation as _note_mutation,
    tool_codemod as tool_codemod,
    tool_delete as tool_delete,
    tool_generate_image as tool_generate_image,
    tool_move as tool_move,
    tool_undo as tool_undo,
    tool_write as tool_write,
    tool_write_chunked as tool_write_chunked,
)
from .web import fetch_url as fetch_url, web_search as web_search
from .mcp import tool_mcp as tool_mcp, tool_mcp_code as tool_mcp_code


def tool_serve(index, cfg, symbol: str = "", command: str = "",
               file: str = "") -> str:
    """Start/list/log/stop background dev servers (opt-in allow_serve)."""
    if not getattr(cfg, "allow_serve", False):
        return ("ERROR: `serve` is disabled (config allow_serve = false). "
                "Enable it to manage background servers.")
    from .. import processes
    op = (_as_text(symbol).strip() or "start").lower()
    name = _as_text(file).strip()
    cmd = _as_text(command).strip()
    if op in ("list", "ls"):
        return processes.render_list(index.root)
    if op in ("logs", "log"):
        # Dev-server stdout is external, untrusted text (and usually ANSI
        # coloured): fence it exactly like `run` output so a prompt-injected
        # log line is data, not an instruction.
        return safety.frame("serve", processes.logs(index.root, name or cmd),
                            cfg)
    if op in ("stop", "kill"):
        return processes.stop(index.root, name or cmd)
    if op in ("start", "up", "serve"):
        if not cmd:
            return "ERROR: serve start needs a command."
        argv, err = _approve_command(
            cfg, cmd, index.root, broker_prompt=False, require_allow_shell=False,
            install_refusal=("ERROR: `serve` refuses to install packages "
                             f"(`{cmd[:120]}`). Give it the command that runs "
                             "the server, not a package installer."))
        if err:
            return err
        try:
            rec = processes.start(index.root, argv, name=name, cfg=cfg,
                                  wait=float(getattr(cfg, "serve_wait", 3.0)))
        except (OSError, ValueError) as e:
            return f"ERROR: could not start server: {e}"
        bits = [f"started {rec['name']} (pid {rec.get('pid')})"]
        if rec.get("url"):
            bits.append(f"url: {rec['url']}")
        if rec.get("status") != "running":
            bits.append(f"status: {rec.get('status')} "
                        f"(see logs with action=serve, symbol=logs, "
                        f"file={rec['name']})")
        bits.append(f"log: {rec.get('log')}")
        return "\n".join(bits)
    return ("ERROR: serve symbol must be start, list, logs, or stop; "
            "put the command in `command` and the process name in `file`.")


def _split_command(cmd: str) -> list[str]:
    """Split a command into argv without a shell (the canonical
    `proc.split_command`): POSIX shlex quoting on POSIX, non-POSIX + quote
    stripping on Windows so path backslashes survive."""
    return proc.split_command(cmd)


def _deny_error(cfg, argv: list[str]) -> str:
    """Error when the command line matches a `shell_deny` pattern (fnmatch on
    the whole line, case-insensitive), else ''.

    The match runs on the joined line AND on normalised variants, so the
    obvious evasions fail too: extra whitespace between arguments, and a
    path-qualified executable (`./rm`, `/bin/rm`, `rm.exe`) against a rule
    written for the bare name (`rm *`)."""
    pats = tuple(getattr(cfg, "shell_deny", ()) or ())
    if not pats or not argv:
        return ""
    argv = [str(a) for a in argv]
    joined = " ".join(argv)
    head = str(argv[0])
    base = (PureWindowsPath(head) if "\\" in head
            else PurePosixPath(head)).name
    if base.lower().endswith(".exe"):
        base = base[:-4]
    rebased = " ".join([base, *argv[1:]])
    # Check the same versionless name used by project allow rules, while
    # retaining exact paths and version-specific denials.
    canonical = " ".join([security._exe_name(head), *argv[1:]])
    lines = {joined, " ".join(joined.split()),
             rebased, " ".join(rebased.split()),
             canonical, " ".join(canonical.split())}
    for pat in pats:
        pl = str(pat).lower()
        for line in lines:
            if fnmatch.fnmatchcase(line.lower(), pl):
                return (f"ERROR: `{joined[:80]}` matches the shell_deny "
                        f"rule `{pat}`.")
    return ""


def _allowlist_error(cfg, argv: list[str]) -> str:
    """Return an allowlist/denylist error for `argv`, or '' when it may run."""
    denied = _deny_error(cfg, argv)
    if denied:
        return denied
    allow = tuple(getattr(cfg, "shell_allowlist", ()) or ())
    if not allow:
        return ""

    def _exe(name: str) -> str:
        # PureWindowsPath parses backslash paths on every host; pathlib.Path
        # would try to instantiate WindowsPath when os.name is patched, which
        # raises on POSIX (and inside tests that simulate Windows).
        base = (PureWindowsPath(name) if os.name == "nt"
                else Path(name)).name.lower()
        # Compare without `.exe` on Windows.
        if os.name == "nt" and base.endswith(".exe"):
            base = base[:-4]
        return base

    names = {_exe(a) for a in allow}
    exe = _exe(argv[0])
    if exe in names or argv[0].lower() in {a.lower() for a in allow}:
        return ""
    return (f"ERROR: `{argv[0]}` is not in shell_allowlist "
            f"({', '.join(allow)}).")


def _project_shell_patterns(cfg, root) -> tuple[str, ...]:
    """The scoped allow-rules (`shell_allowlist_by_project`) that apply to
    this project root. Map keys are normalised the same way the persistence
    writer normalises them, so `~/proj`, a relative path and the resolved
    absolute path all name the same project."""
    mapping = getattr(cfg, "shell_allowlist_by_project", None) or {}
    if not isinstance(mapping, dict):
        return ()
    want = security.normalize_project_root(root)
    if not want:
        return ()
    out: list[str] = []
    for key, pats in mapping.items():
        if security.normalize_project_root(key) != want:
            continue
        if isinstance(pats, str):
            pats = [pats]
        for p in (pats or ()):
            p = str(p).strip()
            if p and p not in out:
                out.append(p)
    return tuple(out)


# Commands that only mean something to a shell. `run` executes argv directly
# (no shell), so these never background anything -- they either hand `&` to the
# program as a literal argument or leave a silent process to the idle-kill.
# `serve` (registered processes under .pedacito/procs) is the supported path.
_ADHOC_BG_HEADS = frozenset({"nohup", "setsid", "disown", "bg"})


def _call_unattended_gate(cfg, *, permission_mode="", approval_policy="",
                          background=False, requires_sandbox=False) -> None:
    """Call `sandbox.enforce_unattended_gate`, passing `requires_sandbox` when
    the installed sandbox accepts it (Track A lands that parameter in parallel;
    the `TypeError` fallback keeps Track B green either way)."""
    try:
        sandbox.enforce_unattended_gate(
            cfg,
            permission_mode=permission_mode,
            approval_policy=approval_policy,
            background=background,
            requires_sandbox=requires_sandbox,
        )
    except TypeError:
        sandbox.enforce_unattended_gate(
            cfg,
            permission_mode=permission_mode,
            approval_policy=approval_policy,
            background=background,
        )


def _run_gate(cfg, command: str, root, *, decision=None) -> str:
    """The D14 unattended-execution gate, or "" when the run may proceed.

    Evaluates the `run` policy decision (unless one is handed in), then calls
    `sandbox.enforce_unattended_gate` with the decision's `requires_sandbox`
    and a `background` flag derived from the session. Returns a refusal error
    string on `SandboxRefused` or a policy evaluation error (fail-closed)."""
    from .. import policy as policy_mod
    from .. import session_ctx
    if decision is None:
        try:
            decision = policy_mod.enforce(cfg, "run", command, root=root)
        except Exception as exc:
            return (f"ERROR: denied by policy: policy evaluation error: {exc}")
    perm = str(getattr(cfg, "permission_mode", "ask") or "ask").lower()
    approval = str(getattr(cfg, "approval_policy", "ask") or "ask").lower()
    sess = session_ctx.current_session()
    sess_mode = str(getattr(sess, "mode", "") or "").lower()
    background = False
    if perm in ("workspace-write", "danger") or approval == "never":
        if sess_mode in ("daemon", "headless") \
                or not getattr(cfg, "_interactive", True):
            background = True
    requires_sandbox = bool(decision is not None
                            and decision.requires_sandbox)
    try:
        _call_unattended_gate(
            cfg,
            permission_mode=perm,
            approval_policy=approval,
            background=background,
            requires_sandbox=requires_sandbox,
        )
    except sandbox.SandboxRefused as exc:
        return f"ERROR: {exc}"
    return ""


_SAFE_COMMAND_ENV_KEYS = frozenset({
    "PYTHONIOENCODING", "PYTHONUNBUFFERED", "PYTHONUTF8",
    "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_SYSTEM",
    "GIT_TERMINAL_PROMPT", "GIT_PAGER", "PAGER",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
    "GIT_DEFAULT_BRANCH",
    "LC_ALL", "LANG", "LC_CTYPE", "LC_NUMERIC", "LC_TIME", "LC_COLLATE",
    "LC_MONETARY", "LC_MESSAGES", "LC_PAPER", "LC_NAME", "LC_ADDRESS",
    "LC_TELEPHONE", "LC_MEASUREMENT", "LC_IDENTIFICATION",
    "TZ", "NO_COLOR", "FORCE_COLOR", "TERM", "COLORTERM",
    "COLUMNS", "LINES",
})
_SAFE_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_UNSAFE_ENV_KEY_RE = re.compile(
    r"(?i)(?:secret|token|key|pass|credential|preload|library_path|"
    r"pythonpath|pythonstartup|bash_env|dyld|node_options)")
_LEADING_ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def _strip_safe_env_prefix(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    """Split leading allow-listed ``KEY=VALUE`` env assignments from argv.

    Only a strict allowlist of safe non-secret keys is recognised.  An unsafe
    or unknown prefix is left in place so PolicyEngine/allowlist validation
    still sees the real command instead of silently stripping a barrier.
    """
    out = [str(a) for a in (argv or ())]
    env: dict[str, str] = {}
    while out:
        m = _LEADING_ENV_ASSIGN_RE.match(out[0])
        if not m:
            break
        key = m.group(1).upper()
        if (key not in _SAFE_COMMAND_ENV_KEYS
                or not _SAFE_ENV_KEY_RE.match(key)
                or _UNSAFE_ENV_KEY_RE.search(key)):
            break
        env[key] = m.group(2)
        out.pop(0)
    return out, env


def _sandbox_git_env_defaults(env: dict[str, str],
                              explicit: dict[str, str] | None = None) -> dict:
    """Ensure git works inside the Linux sandbox without its hidden config.

    Explicit per-command env prefixes win; otherwise prefer an ambient user
    value when present, and fall back to ``GIT_CONFIG_NOSYSTEM=1`` +
    ``GIT_CONFIG_GLOBAL=/dev/null`` so Landlock/bwrap cannot turn a hidden
    ``~/.gitconfig`` into git exit 128.
    """
    out = dict(env or {})
    explicit = explicit or {}
    for key, default in (("GIT_CONFIG_NOSYSTEM", "1"),
                         ("GIT_CONFIG_GLOBAL", "/dev/null")):
        if key in explicit:
            continue
        if key in out and str(out.get(key) or "").strip():
            continue
        ambient = os.environ.get(key, "")
        out[key] = str(ambient) if str(ambient).strip() else default
    return out


_BOUNDED_VERIFY_EXES = frozenset({
    "pytest", "py.test", "ruff", "unittest",
    "quality_gate.py", "ci_preflight.py", "run_local_full_pytest.sh",
})
_BOUNDED_PY_MODULES = frozenset({
    "pytest", "ruff", "unittest", "quality_gate", "ci_preflight",
})


def _is_bounded_verification_command(cmd: str, argv: list[str]) -> bool:
    """True for bounded test/lint/verification runners that must not be killed
    after ``shell_idle_seconds`` of silent collection/xdist work."""
    args = [str(a) for a in (argv or ()) if str(a)]
    if not args:
        return False
    head = Path(args[0]).name.lower()
    if head.endswith(".exe"):
        head = head[:-4]
    # `scripts/run_local_full_pytest.sh` (or any path ending with it).
    for tok in args[:2]:
        norm = str(tok).replace("\\", "/").lower()
        if norm.endswith("scripts/run_local_full_pytest.sh") \
                or norm.endswith("/run_local_full_pytest.sh") \
                or norm == "run_local_full_pytest.sh":
            return True
    # Direct bounded runner executables (pytest, ruff, unittest, scripts).
    if head in _BOUNDED_VERIFY_EXES or head.endswith(".exe"):
        base = head[:-4] if head.endswith(".exe") else head
        if base in _BOUNDED_VERIFY_EXES:
            return True
    if head in ("quality_gate.py", "ci_preflight.py"):
        return True
    # Python: `python -m pytest|ruff|unittest|...` or `python path/quality_gate.py`.
    is_python = bool(re.fullmatch(
        r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?", head))
    if is_python:
        for i in range(1, len(args)):
            tok = str(args[i])
            if tok == "-m" and i + 1 < len(args):
                mod = str(args[i + 1]).strip().lower()
                return mod in _BOUNDED_PY_MODULES or mod.endswith(
                    (".quality_gate", ".ci_preflight"))
            if tok.startswith("-"):
                continue
            base = Path(tok).name.lower()
            if base in ("quality_gate.py", "ci_preflight.py",
                        "run_local_full_pytest.sh"):
                return True
            if base in ("pytest", "ruff", "unittest"):
                return True
            return False
    # `node --check ...` (syntax check is bounded).
    if head in ("node", "nodejs"):
        return any(str(a) == "--check" for a in args[1:])
    # `bash scripts/run_local_full_pytest.sh` handled above; pytest/ruff via
    # command text fallback for wrappers such as `env`? Keep safe: match
    # basename anywhere at argv[0] only, plus explicit script path check.
    return False


def _approve_command(cfg, command, root, *, install_refusal="",
                     broker_prompt=True, require_allow_shell=True) -> tuple[list[str], str]:
    """The single canonical execution-approval gate (WP-8101).

    Every entrypoint that spawns a model-chosen command -- `tool_run` (both the
    foreground path and the async `job_action="start"` / `background=True`
    branch), `tool_screenshot`, `tool_browser`, `tool_serve`, and
    `processes.start_async_job` -- routes through here BEFORE any process is
    spawned. Returns ``(argv, error)``:

    * ``argv`` is the allowlist-cleared argv to run when ``error`` is empty;
    * ``error`` is a non-empty refusal string when the command may not run
      (allow_shell off with no broker, policy denial, allowlist/deny block, an
      installer without approval, an unattended-execution gate refusal, or a
      human "Deny").

    `install_refusal`, when set, is returned verbatim for a package-install
    command instead of asking the human (serve/browser/screenshot refuse
    installs outright). `broker_prompt=False` skips the human broker prompt and
    returns an allowlist/deny block directly (serve/browser/screenshot have no
    broker override). `require_allow_shell=False` skips the leading
    allow_shell/broker gate (serve has its own `allow_serve` knob).
    """
    if require_allow_shell:
        allow = bool(getattr(cfg, "allow_shell", False))
        broker = security.permission_broker_active()
        if not allow and not broker:
            return [], ("ERROR: `run` is disabled (config allow_shell = false). "
                        "Enable it to run tests or linters from the gather "
                        "loop, or run the command yourself.")
    cmd = _as_text(command).strip()
    if not cmd:
        return [], "ERROR: run needs a `command`, e.g. `pytest -q`."
    try:
        argv = _split_command(cmd)
    except ValueError as e:
        return [], f"ERROR: could not parse command ({e})."
    if not argv:
        return [], "ERROR: run needs a `command`."
    # WP-9903: leading safe KEY=VALUE assignments are environment, not the
    # executable. Strip only allow-listed prefixes BEFORE policy/allowlist/
    # argv validation so PolicyEngine evaluates the real command argv.
    argv, safe_env = _strip_safe_env_prefix(argv)
    if not argv:
        return [], "ERROR: run needs a `command`."
    effective_cmd = proc.join_command(argv) if safe_env else cmd
    policy_err = _pkg_call("_policy_denied", cfg, "run", effective_cmd,
                           root=root)
    if policy_err:
        return [], policy_err
    if bool(getattr(cfg, "_subagent_inherited_workspace_shell", False)):
        if not security.sandbox_workspace_shell_allowed(
                effective_cmd, root=root):
            return [], (
                "ERROR: denied by policy (subagent:inherited_workspace_shell): "
                "command is outside the inherited sandboxed workspace-shell "
                "grant (denylist, out-of-tree paths and protected config "
                "stay blocked).")
    denied = _allowlist_error(cfg, argv)
    proj_ok = security.matches_shell_allowlist(
        argv, _project_shell_patterns(cfg, root))
    if proj_ok and not _deny_error(cfg, argv):
        denied = ""
    install = security.is_install_command(argv)
    if install and install_refusal:
        return [], install_refusal
    if broker_prompt:
        allow = bool(getattr(cfg, "allow_shell", False))
        broker = security.permission_broker_active()
        overridable = bool(denied) and broker and not _deny_error(cfg, argv)
        if denied and not overridable:
            return [], denied
        if broker and not proj_ok and (not allow or overridable or install):
            shown_cmd = effective_cmd
            summary = (f"Install packages: `{shown_cmd[:120]}`" if install
                       else f"Run command: `{shown_cmd[:120]}`")
            why = []
            if install:
                why.append("installs third-party code from a package index")
            if not allow:
                why.append("allow_shell is off in the config")
            if overridable:
                why.append("the executable is not in shell_allowlist")
            allowed, msg = security.request_permission(
                category=(security.CAT_PACKAGE_INSTALL if install
                          else security.CAT_SHELL),
                action_summary=summary, detail=shown_cmd, risk_level="high",
                reason="; ".join(why), key=effective_cmd,
                project_root=str(root))
            if not allowed:
                return [], msg
            denied = ""
    if denied:
        return [], denied
    gate_err = _pkg_call("_run_gate", cfg, effective_cmd, root)
    if gate_err:
        return [], gate_err
    return argv, ""


def _revalidate_active_policy_grants(cfg, root) -> None:
    """Let the active permission hook expire session grants on policy change.

    A live workspace-write session grant may set `cfg.allow_write=True` in
    memory; without this call a later write could skip the broker entirely and
    never notice that managed/project policy tightened.
    """
    try:
        hook = security.permission_handler()
        fn = getattr(hook, "revalidate_policy_grants", None)
        if callable(fn):
            fn(cfg, root)
    except Exception:
        pass


_PY_WRITE_CODE_RE = re.compile(
    r"(?i)(?:open\s*\(\s*[^)]*['\"][wa]x?['\"]|\.write_text\s*\(|"
    r"\.write_bytes\s*\(|os\.remove\s*\(|os\.unlink\s*\(|"
    r"shutil\.(?:move|copy|rmtree)\s*\()")
_NODE_WRITE_CODE_RE = re.compile(
    r"(?i)(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|"
    r"rmSync)\s*\(")
_SHELL_ONELINER_EXES = frozenset(
    {"bash", "sh", "zsh", "fish", "cmd", "powershell", "pwsh"})
_REDIRECT_RE = re.compile(r">>?|<<?")


def _detect_file_write_oneliner(cmd: str, argv: list[str]) -> str | None:
    """A short description when a `run` command looks like a shell one-liner
    that writes project files directly, else None.

    Covers the three shapes that bypass the edit path: `node -e
    "fs.writeFileSync(...)"`, `python -c "open(...,'w')..."`, and a shell
    interpreter one-liner (`bash -c`, `cmd /c`, `powershell -c`) carrying a
    redirection. A hit is logged and surfaced so a silent file write cannot
    masquerade as a read-only check (WP-8101).
    """
    if not argv:
        return None
    exe = Path(argv[0]).name.lower()
    if exe in ("python", "python3", "py", "python.exe") \
            and len(argv) >= 3 and argv[1] == "-c":
        code = " ".join(str(a) for a in argv[2:])
        if _PY_WRITE_CODE_RE.search(code):
            return "python -c one-liner writes files"
    if exe == "node" and len(argv) >= 3 and argv[1] in ("-e", "--eval"):
        code = " ".join(str(a) for a in argv[2:])
        if _NODE_WRITE_CODE_RE.search(code):
            return "node -e one-liner writes files"
    if exe in _SHELL_ONELINER_EXES and len(argv) >= 2 \
            and argv[1].lower() in ("-c", "/c", "--command", "-command"):
        code = " ".join(str(a) for a in argv[2:])
        if _REDIRECT_RE.search(code):
            return "shell one-liner redirects to a file"
    return None


def _windows_unsandboxed_notice(cfg, root) -> str:
    """A prominent warning when a command runs on Windows without the Job
    Object sandbox (the only thing that restricts writes there), else ''."""
    if os.name != "nt" or sandbox.windows_sandbox_active(cfg, root=root):
        return ""
    return ("\n[WARNING: this command ran UNSANDBOXED on Windows. The Windows "
            "Job Object sandbox is not active, so the command could write "
            "outside the project. Prefer `sandbox = true` (a workspace-write "
            "sandbox mode) for model-chosen commands.]")


def _run_file_write_event(root, cfg, cmd: str, note: str) -> None:
    """Log and emit a typed event for a detected shell one-liner file write."""
    try:
        from .. import workspace
        workspace.log_event(root, f"run one-liner file write ({note}): {cmd}",
                            kind="WARN")
    except Exception:
        pass
    try:
        from .. import events as events_mod
        events_mod.get(root, cfg).emit("run_file_write_oneliner",
                                       command=cmd[:300], note=note)
    except Exception:
        pass


def _unsandboxed_run_event(root, cfg, cmd: str) -> None:
    """Log and emit a typed event for an unsandboxed Windows run."""
    try:
        from .. import workspace
        workspace.log_event(root, f"unsandboxed Windows run: {cmd}",
                            kind="WARN")
    except Exception:
        pass
    try:
        from .. import events as events_mod
        events_mod.get(root, cfg).emit("unsandboxed_windows_run",
                                       command=cmd[:300])
    except Exception:
        pass


def _render_async_job(info) -> str:
    """A short, redacted summary of one async job for the model."""
    exit_part = (f", exit {info.exit_code}"
                 if info.exit_code is not None else "")
    head = (f"async job {info.job_id} [{info.status}] pid {info.pid} "
            f"started {info.started_at:.0f}{exit_part}")
    if info.command:
        head += f"\ncommand: {info.command}"
    tail = (info.log_tail or "").strip()
    if tail:
        head += f"\n--- log tail ---\n{tail}"
    return head


def _session_cancel_event():
    """The bound session's cancel_event, or None when no session is bound.

    Forwarded to `proc.run` so a command (including the Windows Job Object
    sandbox path) is terminated immediately on `SessionContext.cancel()`."""
    try:
        from .. import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            return sess.cancel_event
    except Exception:
        pass
    return None


def tool_run(index, cfg, command: str, *, background: bool = False,
             job_id: str = "", job_action: str = "") -> str:
    """Run one command in the project root and return its output. Gated by
    `allow_shell`.

    The command runs as an argv WITHOUT a shell (pipes and `&&` are inert);
    `shell_allowlist` restricts the executable; output and runtime are capped.
    `proc.run` stops a process that is silent for `shell_idle_seconds` (a
    GUI or server), while test runners get the full `shell_timeout`.

    With the live permission broker up (GUI), a disabled or unlisted command
    -- and any package install (`pip install ...`), which fetches third-party
    code even when the shell is allowed -- asks the user first instead of
    failing: Allow Once/for Run/Always continue the command, Deny hands the
    model a clean redirect.

    Optional `background` / `job_id` / `job_action` (WP-4202A) drive a
    task-scoped async command job through `processes.start_async_job` /
    `poll_async_job` / `stop_async_job` when `allow_shell` is enabled. No new
    gather action name is added: the model drives these through the existing
    `run` action's optional parameters (native/interleaved tool call paths),
    so standard/lean prompt schemas stay byte-identical.
    """
    allow = bool(getattr(cfg, "allow_shell", False))
    broker = security.permission_broker_active()
    if not allow and not broker:
        return ("ERROR: `run` is disabled (config allow_shell = false). Enable "
                "it to run tests or linters from the gather loop, or run the "
                "command yourself.")
    cmd = _as_text(command).strip()
    from .. import confinement as _confinement
    _strict_ctx = _confinement.is_strict_context(cfg)
    # --- async command jobs (task-scoped) ---------------------------------
    action = str(job_action or "").strip().lower()
    if action == "status":
        from .. import processes
        info = processes.poll_async_job(index.root, str(job_id or "").strip())
        return _render_async_job(info)
    if action == "stop":
        from .. import processes
        info = processes.stop_async_job(index.root, str(job_id or "").strip())
        return _render_async_job(info)
    if action == "start" or (background and not str(job_id or "").strip()):
        if _strict_ctx:
            return ("ERROR: background commands are disabled under strict "
                    "grading confinement.")
        # Route through the SAME approval gate as the foreground path before
        # spawning anything: policy, allowlist, install + broker, unattended
        # gate (WP-8101 closes the async approval bypass here).
        argv, err = _approve_command(cfg, cmd, index.root)
        if err:
            return err
        from .. import processes
        try:
            info = processes.start_async_job(index.root, argv, cfg=cfg,
                                             _approved=True)
        except ValueError as e:
            return f"ERROR: {e}"
        return _render_async_job(info)
    argv, err = _approve_command(cfg, cmd, index.root)
    if err:
        return err

    # `run` executes argv WITHOUT a shell: `&` reaches the program as a
    # literal argument, and `nohup`-style wrappers do not detach -- a quiet
    # server started this way just idles until the idle-kill stops it. Long
    # lives belong to the registered-process flow, not ad-hoc backgrounding.
    if (Path(argv[0]).name in _ADHOC_BG_HEADS
            or any(t in ("&", "&&", "||") for t in argv)):
        return ("ERROR: `run` executes argv without a shell: `&` is passed to "
                "the program as a literal argument, and `nohup`/`setsid` do "
                "not background it here (a silent server is then stopped by "
                "the idle-output kill). To start a dev server or any "
                "long-lived process, use the `serve` action instead -- it "
                "registers under .pedacito/procs, stays alive across steps, "
                "and is listed/stopped via `pedacito procs`.")

    timeout = max(1, _as_int(getattr(cfg, "shell_timeout", 600), 600))
    idle = max(0, _as_int(getattr(cfg, "shell_idle_seconds", 10), 10))
    if _is_bounded_verification_command(cmd, argv):
        # Bounded test/lint/prepush runners may be silent during collection
        # or xdist startup; keep the hard shell_timeout but never idle-kill.
        idle = 0
    cap = max(200, _as_int(getattr(cfg, "max_shell_output_chars", 8000), 8000))
    try:
        _raw_argv_for_env = _split_command(cmd)
        _env_stripped, cmd_env = _strip_safe_env_prefix(_raw_argv_for_env)
    except Exception:
        cmd_env = {}

    # WP-8502b: dynamic sandbox scope for THIS command only. A local admin CLI
    # or loopback port grant is approved through the broker (never silently
    # auto-approved), and only the approved external-write folder(s) actually
    # referenced by this command are dynamically bind-mounted.
    cmd_loopback_ports, local_err = security.approve_local_service_command(
        cfg, index.root, argv, cmd)
    if local_err:
        return local_err
    cmd_rw_paths = security.select_command_external_rw_paths(
        argv, security.collect_external_write_roots(cfg, index.root),
        cwd=index.root)
    plugin_retry_note = ""
    if _strict_ctx:
        resolved, env = _strict_resolved_execution_env(index.root)
        if cmd_env:
            env = {**env, **cmd_env}
        if sys.platform.startswith("linux"):
            env = _sandbox_git_env_defaults(env, cmd_env)
        res = _confinement.run_confined(
            argv, root=index.root, timeout=timeout, cwd=index.root,
            env=env, cfg=cfg, max_output=cap,
            cancel_event=_session_cancel_event(), idle_timeout=idle)
        if res.status == "blocked":
            return f"ERROR: {res.error or 'confinement-unavailable'}"
        if res.status in ("cancelled", "unreaped", "error") or not res.launched:
            return (f"ERROR: confined command failed ({res.status}): "
                    f"{(res.error or res.output or '')[:300]}")
        rc = res.rc
        out = res.output or ""
        stopped = "timeout" if res.status == "timeout" else ""
        box = f"strict confinement ({res.backend})"
    else:
        try:
            run_argv, box = sandbox.wrap(
                argv, cfg, index.root,
                extra_rw_paths=cmd_rw_paths,
                allowed_loopback_ports=cmd_loopback_ports,
                allow_loopback=True)
        except sandbox.SandboxRefused as e:
            return f"ERROR: {e}"
        resolved, env = _resolved_execution_env(cfg, index.root)
        if cmd_env:
            env = {**env, **cmd_env}
        if box and sys.platform.startswith("linux"):
            env = _sandbox_git_env_defaults(env, cmd_env)
        rc, out, stopped, _elapsed = proc.run(
            run_argv, cwd=index.root, timeout=timeout, idle_timeout=idle,
            max_output=cap, env=env,
            cancel_event=_session_cancel_event(),
            windows_sandbox=sandbox.windows_sandbox_active(cfg, root=index.root),
            sandbox_mode=sandbox.effective_sandbox_mode(cfg, root=index.root),
            bin_dirs=resolved.bin_dirs,
            sandbox_extra_rw=cmd_rw_paths,
            sandbox_loopback_ports=cmd_loopback_ports)
        if (stopped == ""
                and _is_pytest_argv(argv)
                and not _argv_has_pytest_plugin_override(argv)
                and _needs_pytest_plugin_retry(rc, (out or "").strip())):
            initial_rc = rc
            retry_flags, retry_env = _pytest_plugin_retry_params(out or "", env)
            rc, out, stopped, _elapsed = proc.run(
                run_argv + retry_flags, cwd=index.root, timeout=timeout,
                idle_timeout=idle, max_output=cap, env=retry_env,
                cancel_event=_session_cancel_event(),
                windows_sandbox=sandbox.windows_sandbox_active(cfg, root=index.root),
                sandbox_mode=sandbox.effective_sandbox_mode(cfg, root=index.root),
                bin_dirs=resolved.bin_dirs,
                sandbox_extra_rw=cmd_rw_paths,
                sandbox_loopback_ports=cmd_loopback_ports)
            flags_str = " ".join(retry_flags)
            cmd = f"{cmd} {flags_str}"
            plugin_retry_note = (
                "[note: initial pytest run failed due to missing pytest "
                f"plugin/addopts (exit {initial_rc}); automatically retried "
                f"with `{flags_str}`]"
            )
    if stopped == "error":
        return f"ERROR: could not run command: {out}"

    # TokenEconomizer micro-facts: only a bounded, finished execution is
    # evidence. A GUI/server stopped for idleness or a timeout says nothing
    # about whether the command is the project's test/lint command.
    if stopped not in ("idle", "timeout"):
        try:
            from .. import memory
            low = cmd.lower()
            kind = "test" if any(w in low for w in
                                 ("pytest", "test", "npm run", "cargo test",
                                  "go test", "tox", "nox", "rspec")) \
                else "command"
            memory.observe_command(index.root, cmd, rc == 0, cfg, kind=kind)
        except Exception:
            pass

    # A command can rewrite source; refresh the index so line ranges stay valid.
    try:
        from .. import index as index_mod
        from .. import select as select_mod
        changed, missing = index.stale()
        # #47: the same stale() result feeds the task's mutation ledger, so a
        # shell-only worker's disk changes still get post-edit verification
        # when the answer phase produces no edit blocks. Recorded whatever
        # the exit code: the ledger tracks disk state, not command success.
        _note_mutation(cfg, *changed, *missing)
        for rel in missing:
            index.forget(rel)
        for rel in changed:
            fresh = index_mod.reindex_file(index, rel, cfg, save=False)
            index.__dict__.update(fresh.__dict__)

        # stale() only sees already-indexed files. A command that CREATES a
        # source file used to leave it invisible to the index, the ledger and
        # every post-edit gate. Walk the workspace with the same selection
        # rules the index uses, then reindex and record each new file.
        exts = set(select_mod.CODE_EXTS)
        if getattr(cfg, "include_references", True):
            exts |= set(select_mod.REFERENCE_EXTS)
        exts |= {e if e.startswith(".") else "." + e
                 for e in getattr(cfg, "extra_extensions", ())}
        matcher = select_mod.Matcher.from_files(index.root)
        known = set(index.files)
        added: list[str] = []
        for f in select_mod.select([str(index.root)], index.root, matcher,
                                    exts):
            try:
                rel = f.resolve().relative_to(index.root).as_posix()
            except ValueError:
                continue
            if rel not in known:
                added.append(rel)
        for rel in added:
            _note_created(index, cfg, rel)
            fresh = index_mod.reindex_file(index, rel, cfg, save=False)
            index.__dict__.update(fresh.__dict__)
        if added:
            _note_mutation(cfg, *added)
        if changed or missing or added:
            # WP-9101: batched incremental persistence (never a full rewrite).
            index.save_files(
                changed + missing + added + list(index.refreshed_stat_files))
            bits = []
            if changed:
                bits.append(f"{len(changed)} changed")
            if missing:
                bits.append(f"{len(missing)} removed")
            if added:
                bits.append(f"{len(added)} new")
            print(f"[run] index refreshed ({', '.join(bits)})",
                  file=sys.stderr)
    except Exception as e:                     # stale index is not fatal
        print(f"[run] index refresh skipped: {e}", file=sys.stderr)

    out = out.strip() or "(no output)"
    if stopped == "idle":
        head = (f"RUN: {cmd}\nSTOPPED: no output for {idle}s; the process was "
                "still running and has been killed.")
        tail = ("\n[This usually means a GUI or a server. Startup is all this "
                "check can observe; do not re-run it just to watch it. Use a "
                "bounded test command for pass/fail.]")
    elif stopped == "timeout":
        head = f"RUN: {cmd}\nSTOPPED: timed out after {timeout}s (killed)."
        tail = ("\n[The command was still running at the hard limit; the output "
                "above is what it produced before being stopped.]")
    else:
        status = "OK" if rc == 0 else "FAILED"
        head = f"RUN: {cmd}\nEXIT: {rc} ({status})"
        tail = ""
        if rc != 0 and box:
            tail = (f"\n[ran in a sandbox ({box}); a failure caused by a "
                    "blocked write outside the project or by no network is "
                    "the sandbox, not the code. Do not retry it.]")
    if plugin_retry_note:
        head += f"\n{plugin_retry_note}"
    server_url = browser.find_server_url(out)
    if server_url:
        head += f"\nSERVER: {server_url}"
        if getattr(cfg, "allow_browser", False):
            tail += ("\n[This was a WEB SERVER, not a GUI window. `run` stops "
                     "a quiet server; use `browser` with command set to this "
                     "launch command or its URL to open the page, interact, "
                     "and capture it.]")
        else:
            tail += ("\n[This was a WEB SERVER. `run` stopped it after idle; "
                     "a desktop screenshot cannot see its page. Enable "
                     "allow_browser (and install the browser extra) to drive "
                     "it, or verify with a console/headless check.]")
    write_note = _detect_file_write_oneliner(cmd, argv)
    if write_note:
        tail += (f"\n[WARNING: this command is a shell one-liner that writes "
                 f"project files ({write_note}); its file changes are NOT "
                 f"captured by the edit path.]")
        _run_file_write_event(index.root, cfg, cmd, write_note)
    win_notice = _windows_unsandboxed_notice(cfg, index.root)
    if win_notice:
        tail += win_notice
        _unsandboxed_run_event(index.root, cfg, cmd)
    return f"{head}\nOUTPUT:\n{out}{tail}"


def _child_env(cfg=None, root=None) -> dict:
    """Environment for launched commands: no colour, no pagers, and (unless
    `scrub_env` is off) no ambient API keys or tokens. With `root`, the
    project's resolved interpreter/bin directories join PATH (detect-only)."""
    if root is None:
        return safety.child_env(cfg)
    return env_resolve.command_env(env_resolve.resolve_environment(root), cfg)


def _resolved_execution_env(cfg, root) -> tuple:
    """(resolved environment, scrubbed child env) for one project root."""
    resolved = env_resolve.resolve_environment(root)
    return resolved, env_resolve.command_env(resolved, cfg)


def _strict_resolved_execution_env(root) -> tuple:
    """Strict-grading child environment: ignore cfg.env_passthrough and
    scrub_env=false; always use the allow-list scrub."""
    resolved = env_resolve.resolve_environment(root)
    return resolved, env_resolve.command_env(resolved, None)


# ------------------------------------------------------------ run_test ----
# The gather phase's scoped test runner: ONE pytest invocation, argv-only
# (NEVER a shell), a workspace-validated file/node target, a tight timeout,
# and a token-bounded condensed traceback. It exists because a small model
# that has SEEN the live failure writes a far better edit than one guessing
# from a static read.

_RUN_TEST_NODE_RE = re.compile(r"""^[\w.\-\[\],:='"]{1,160}$""")
_RUN_TEST_TIMEOUT_CAP = 15
_RUN_TEST_CHARS_PER_TOKEN = 3.5
_PYTEST_TALLY_RE = re.compile(
    r"\d+ (?:passed|failed|errors?|xfailed|xpassed|skipped|deselected)"
    r"|no tests ran", re.I)
# `def test_x`, `async def test_x`, `class TestX`: what pytest collects.
_PYTEST_COLLECT_RE = re.compile(r"^(?:async\s+)?def\s+test_|^class\s+Test\b",
                                re.M)
# pytest's own exit codes: 5 in particular is "I collected nothing", which is
# not a verdict about the code and must not read like one.
_PYTEST_EXIT_LABELS = {
    1: "TESTS FAILED",
    2: "INTERRUPTED (a test or conftest raised; the run stopped early)",
    3: "PYTEST INTERNAL ERROR (the runner itself crashed: look at conftest.py"
       " and installed plugins, not at the code under test)",
    4: "USAGE ERROR (bad invocation: an unknown option, or a target path"
       " pytest cannot parse)",
    5: "NO TESTS COLLECTED -- nothing matched, so this says NOTHING about"
       " whether the code works",
}


_RUN_TEST_RUNNER_CACHE: dict[str, list[str]] = {}


def _test_runner_cache() -> dict[str, list[str]]:
    """Session-scoped test-runner probe cache, with module fallback when no
    SessionContext is bound."""
    from .. import session_ctx
    sess = session_ctx.current_session()
    if sess is not None:
        return sess.cache("run_test_runner")
    return _RUN_TEST_RUNNER_CACHE


def _pytest_runner_ok(argv: list[str], root: Path, cfg) -> bool:
    """Does this argv actually start pytest? Probed once per interpreter with
    `--version` (a few milliseconds, capped and cached per session/root). A PATH
    `python -m pytest` from the repo's detected test command often points at
    a DIFFERENT interpreter than the one running pedacito -- typically a
    system python with no pytest installed -- so nothing is trusted sight
    unseen."""
    cache = _test_runner_cache()
    key = str(Path(argv[0])) if argv else ""
    hit = cache.get(key)
    if hit is not None:
        return True
    try:
        from .. import confinement
        if confinement.is_strict_context(cfg):
            _resolved, env = _strict_resolved_execution_env(root)
            res = confinement.run_confined(
                argv + ["--version"], root=Path(root), timeout=15, cwd=Path(root),
                env=env, cfg=cfg, max_output=4096,
                cancel_event=_session_cancel_event())
            if res.ok:
                cache[key] = argv
                return True
            return False
        resolved, env = _resolved_execution_env(cfg, root)
        rc, _out, stopped, _el = proc.run(
            argv + ["--version"], cwd=root, timeout=15, max_output=4096,
            env=env, cancel_event=_session_cancel_event(),
            bin_dirs=resolved.bin_dirs)
    except Exception:
        return False
    if rc == 0 and not stopped:
        cache[key] = argv
        return True
    return False


def _has_pytest_tests(path: Path) -> bool:
    """True when a Python file holds anything pytest would collect as a test.

    `pedacito new` writes verification scripts that run standalone (`def
    check(...)`, `if __name__ == "__main__"`); pointed at one of those, pytest
    collects nothing and exits 5 -- a code that reads like a failure, and sent
    one real campaign renaming working functions to `test_*` to chase it."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True                      # unreadable: leave the run to pytest
    return bool(_PYTEST_COLLECT_RE.search(text))


def _run_test_runner(root: Path, cfg) -> list[str] | None:
    """The project's pytest runner argv, never a shell string. Preference:
    the interpreter running pedacito (`sys.executable -m pytest` -- it is the
    one holding the installed packages), then the repo's own detected pytest
    command with its interpreter rewritten to sys.executable when it is a
    bare python, then `pytest` from PATH. Each candidate is proven with a
    `--version` probe; none works: None (the caller explains that instead of
    running a guaranteed crash)."""
    candidates: list[list[str]] = []
    try:
        resolved = env_resolve.resolve_environment(root)
    except Exception:
        resolved = None
    if resolved is not None and resolved.python is not None:
        candidates.append([str(resolved.python), "-m", "pytest"])
    candidates.append([sys.executable, "-m", "pytest"])
    det = ""
    try:
        from .. import testsel
        det = testsel.detect_test_command(root, cfg) or ""
    except Exception:
        det = ""
    explicit = bool((getattr(cfg, "test_command", "") or "").strip())
    if det and "pytest" in det.lower():
        try:
            argv = _split_command(det)
        except ValueError:
            argv = []
        if argv:
            if (not explicit
                    and Path(argv[0]).name.lower().rstrip(".exe") in (
                        "python", "python3", "py")):
                argv[0] = sys.executable
            candidates.append(argv)
    if shutil.which("pytest"):
        candidates.append(["pytest"])
    try:
        from .. import confinement
        if confinement.is_strict_context(cfg):
            # Strict grading always runs the canonical interpreter argv; the
            # confined execution + refusal path lives in tool_run_test.
            return [sys.executable, "-m", "pytest"]
    except Exception:
        pass
    for argv in candidates:
        if _pytest_runner_ok(argv, root, cfg):
            return list(argv)
    return None


def _pytest_tally(out: str) -> str:
    """pytest's own final count line ("3 passed, 1 failed in 0.42s"), or ''."""
    for ln in reversed((out or "").splitlines()):
        clean = ln.strip().strip("=").strip()
        if clean and _PYTEST_TALLY_RE.search(clean):
            return clean[:200]
    return ""


# `node --test` prints a TAP/spec summary: `ℹ tests 11`, `# pass 8`, ...
_NODE_TALLY_RE = re.compile(
    r"^(?:[#ℹ]\s*)?(tests|suites|pass|fail|cancelled|skipped|todo)\s+(\d+)",
    re.M)


def _node_tally(out: str) -> str:
    """Node's own summary counts ("tests 11, pass 8, fail 3"), or ''."""
    counts: dict[str, str] = {}
    for m in _NODE_TALLY_RE.finditer(out or ""):
        counts.setdefault(m.group(1), m.group(2))
    if "tests" not in counts:
        return ""
    order = ("tests", "pass", "fail", "cancelled", "skipped", "todo")
    return ", ".join(f"{k} {counts[k]}" for k in order if k in counts)[:200]


def _maybe_run_test_node(root: Path, cfg, tgt: str, filt: str):
    """Run the project's Node tests when the runner is Node, else return None
    so the caller falls through to pytest (BUG-203). `run_test` used to be
    pytest-only, which made a `node --test` suite invisible to gather
    introspection: a task could name `node --test tests/x.test.js` and the
    action would refuse it, so the run never saw the failing tests.

    Same safety contract as the pytest path: the target resolves INSIDE the
    project, the run is an argv list (no shell), the timeout is capped, and
    the sandbox wraps it. Node's exit code is the verdict (0 pass, non-zero
    fail); unlike pytest there is no distinct "collected nothing" code."""
    from .. import testsel
    try:
        det = testsel.detect_test_command(root, cfg) or ""
    except Exception:
        det = ""
    low = det.lower()
    is_node_cmd = (low.startswith("node --test") or low == "node -t"
                   or low.startswith(("npm test", "pnpm test", "yarn test")))

    js_target = ""
    if tgt:
        file_part = tgt.partition("::")[0]
        try:
            resolved = security.resolve_safe_path(root, file_part)
        except security.SecurityError as e:
            return f"ERROR: run_test refused the target: {e}"
        if not resolved.exists():
            return (f"ERROR: run_test target does not exist: "
                    f"{file_part[:120]} -- use `find`/`grep` to locate the "
                    "test file, then run it.")
        if resolved.is_file():
            if resolved.suffix.lower() in (".js", ".mjs", ".cjs"):
                js_target = resolved.relative_to(root).as_posix()
            else:
                return None        # a .py (or other) target is pytest's job
    if not is_node_cmd and not js_target:
        return None                # not a Node project: the pytest path owns it
    if not shutil.which("node"):
        return ("ERROR: this project's tests run under Node, but no `node` "
                "binary is on PATH here. Install Node, or point the config "
                "test_command at a runner that exists in this environment.")

    if js_target:
        cmd = (testsel.narrow_command(det, [js_target])[0] if is_node_cmd
               else f"node --test {js_target}")
    else:
        cmd = det if is_node_cmd else "node --test"
    try:
        argv = _split_command(cmd)
    except ValueError:
        argv = cmd.split()
    if not argv:
        return None
    # `filter` is a pytest -k expression; the honest Node equivalent is a
    # test-name pattern, and only a direct `node --test` invocation takes it.
    if filt and Path(argv[0]).name.lower() in ("node", "node.exe") \
            and "--test" in argv:
        if filt.startswith("-"):
            return ("ERROR: the run_test `filter` cannot start with '-' (it "
                    "would read as an option). Use a name pattern like "
                    "'save or retry'.")
        argv += ["--test-name-pattern", filt]
    display = " ".join(argv)[:200]

    timeout = max(1, min(_as_int(getattr(cfg, "test_timeout", 300), 300),
                         _RUN_TEST_TIMEOUT_CAP))
    cap = max(2000, _as_int(getattr(cfg, "max_shell_output_chars", 8000),
                             8000))
    gate_err = _pkg_call("_run_gate", cfg, display, root)
    if gate_err:
        return gate_err
    from .. import confinement
    if confinement.is_strict_context(cfg):
        resolved, env = _strict_resolved_execution_env(root)
        res = confinement.run_confined(
            argv, root=Path(root), timeout=timeout, cwd=Path(root),
            env=env, cfg=cfg, max_output=cap,
            cancel_event=_session_cancel_event(), idle_timeout=timeout)
        if res.status == "blocked":
            return f"ERROR: {res.error or 'confinement-unavailable'}"
        if res.status in ("cancelled", "unreaped", "error") or not res.launched:
            return (f"ERROR: could not run the Node tests under confinement "
                    f"({res.status}): {(res.error or res.output or '')[:300]}")
        rc, out = res.rc, res.output or ""
        stopped = "timeout" if res.status == "timeout" else ""
        box = f"strict confinement ({res.backend})"
    else:
        try:
            run_argv, box = sandbox.wrap(
                argv, cfg, root, allow_loopback=True)
        except sandbox.SandboxRefused as e:
            return f"ERROR: {e}"
        resolved, env = _resolved_execution_env(cfg, root)
        rc, out, stopped, _elapsed = proc.run(
            run_argv, cwd=root, timeout=timeout, idle_timeout=timeout,
            max_output=cap, env=env,
            cancel_event=_session_cancel_event(),
            windows_sandbox=sandbox.windows_sandbox_active(cfg, root=root),
            sandbox_mode=sandbox.effective_sandbox_mode(cfg, root=root),
            bin_dirs=resolved.bin_dirs)
        if stopped == "error":
            return f"ERROR: could not run the Node tests: {str(out)[:300]}"
    try:
        from .. import memory
        memory.observe_command(root, display, rc == 0 and stopped == "",
                               cfg, kind="test")
    except Exception:
        pass
    _pkg_call("_emit_test_result", root, cfg, rc, stopped)

    raw = (out or "").strip()
    if stopped == "timeout":
        return ("RUN TEST: {d}\nSTOPPED: timed out after {t}s (killed; a "
                "scoped run keeps a tight ceiling).\nPARTIAL OUTPUT:\n{p}\n"
                "[Narrow the scope with `target`; do not re-run the same "
                "whole suite.]").format(
                    d=display, t=timeout,
                    p=_condense_failures(raw, 1500) or "(no output)")

    verdict = "OK" if rc == 0 else "FAILED"
    lines = [f"RUN TEST: {display}", f"EXIT: {rc} ({verdict})"]
    tally = _node_tally(raw)
    if tally:
        lines.append(f"SUMMARY: {tally}")
    if rc == 0:
        lines.append("PASSED: this scope is green, so whatever is broken is "
                     "NOT in these tests. Do not re-run to watch it pass "
                     "again.")
    else:
        if "could not find" in raw.lower():
            lines.append("The runner could not find the target file -- check "
                         "the path with `find`/`grep` before running again.")
        budget_tokens = max(200, _as_int(getattr(cfg, "max_read_tokens",
                                                 1200), 1200))
        condensed = _condense_failures(raw, int(budget_tokens
                                                * _RUN_TEST_CHARS_PER_TOKEN))
        if condensed:
            lines.append("FAILURES (condensed):")
            lines.append(condensed)
        lines.append("[Read the failing lines above, `read` the implicated "
                     "source, and fix THAT -- with the live error now in "
                     "front of you.]")
        if box:
            lines.append(f"[ran in a sandbox ({box}); a failure caused by a "
                         "blocked write outside the project or by no "
                         "network is the sandbox, not the code.]")
    obs = "\n".join(lines)
    hard_cap = int(max(200, _as_int(getattr(cfg, "max_read_tokens", 1200),
                                    1200)) * _RUN_TEST_CHARS_PER_TOKEN) + 500
    if len(obs) > hard_cap:
        obs = obs[:hard_cap].rstrip() + "\n[observation capped]"
    return obs


# JS/TS test-file naming used by both Node's built-in runner and Vitest.
_JS_TEST_FILE_RE = re.compile(
    r"\.(?:test|spec)\.(?:[cm]?[jt]sx?)$", re.IGNORECASE)


def _js_uses_vitest(root: Path, cfg) -> bool:
    """True when package.json or the detected test command names Vitest."""
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            if "vitest" in pkg.read_text(encoding="utf-8",
                                         errors="replace").lower():
                return True
        except OSError:
            pass
    try:
        from .. import testsel
        det = testsel.detect_test_command(root, cfg) or ""
    except Exception:  # noqa: BLE001 - detection is best-effort
        det = ""
    return "vitest" in det.lower()


def _polyglot_test_argv(root: Path, cfg, target: str,
                        k_filter: str) -> tuple[list[str], str] | str | None:
    """Argv for a non-Python test target, or None to fall through to pytest.

    Exactly the same contract as the pytest/Node paths: the target resolves
    INSIDE the project, the result is an argv list (never a shell string), a
    filter starting with `-` is refused as an option, and the argv is built
    only from project-relative paths. A string return is a refusal message.
    """
    if not target:
        return None
    file_part = target.partition("::")[0]
    try:
        resolved = security.resolve_safe_path(root, file_part)
    except security.SecurityError as e:
        return f"ERROR: run_test refused the target: {e}"
    if not resolved.exists():
        return (f"ERROR: run_test target does not exist: "
                f"{file_part[:120]} -- use `find`/`grep` to locate the "
                "test file, then run it.")
    if k_filter.startswith("-"):
        return ("ERROR: the run_test `filter` cannot start with '-' (it "
                "would read as an option). Use a name pattern like "
                "'save or retry'.")

    rel = resolved.relative_to(root).as_posix()
    suffix = resolved.suffix.lower()

    if resolved.is_file() and _JS_TEST_FILE_RE.search(resolved.name):
        if _js_uses_vitest(root, cfg):
            argv = ["npx", "--no-install", "vitest", "run", rel]
            if k_filter:
                argv += ["-t", k_filter]
            return argv, "js"
        argv = ["node", "--test", rel]
        if k_filter:
            argv += ["--test-name-pattern", k_filter]
        return argv, "js"

    if resolved.is_file() and resolved.name.endswith("_test.go"):
        rel_dir = PurePosixPath(rel).parent.as_posix()
        package = "." if rel_dir in ("", ".") else "./" + rel_dir
        argv = ["go", "test", package]
        if k_filter:
            argv += ["-run", k_filter]
        return argv, "go"

    if resolved.is_dir():
        try:
            has_go_tests = next(resolved.glob("*_test.go"), None) is not None
        except OSError:
            has_go_tests = False
        if has_go_tests:
            package = "." if rel in ("", ".") else "./" + rel
            argv = ["go", "test", package]
            if k_filter:
                argv += ["-run", k_filter]
            return argv, "go"

    if (resolved.is_file() and suffix == ".rs"
            and PurePosixPath(rel).parent.as_posix() == "tests"):
        argv = ["cargo", "test", "--test", resolved.stem]
        if k_filter:
            argv.append(k_filter)
        return argv, "rust"

    return None


def _emit_test_result(root: Path, cfg, rc, stopped) -> None:
    """Typed `test_result` event for autopsy: outcome and stop reason only,
    never the test output. Never raises."""
    try:
        from .. import events as events_mod
        events_mod.get(root, cfg).emit(
            "test_result", ok=bool(rc == 0 and not stopped),
            stopped=str(stopped or ""),
            rc=int(rc) if isinstance(rc, int) else -1)
    except Exception:  # noqa: BLE001 - the event is best-effort
        pass


def _run_polyglot_test(root: Path, cfg, argv: list[str], kind: str,
                       display: str) -> str:
    """Execute one non-Python scoped test argv with the shared safety net:
    sandbox wrapper, `min(test_timeout, 15)` ceiling, scrubbed environment,
    token-capped output, and the micro-facts observer."""
    timeout = max(1, min(_as_int(getattr(cfg, "test_timeout", 300), 300),
                         _RUN_TEST_TIMEOUT_CAP))
    cap = max(2000, _as_int(getattr(cfg, "max_shell_output_chars", 8000),
                             8000))
    gate_err = _pkg_call("_run_gate", cfg, display, root)
    if gate_err:
        return gate_err
    from .. import confinement
    if confinement.is_strict_context(cfg):
        resolved, env = _strict_resolved_execution_env(root)
        res = confinement.run_confined(
            argv, root=Path(root), timeout=timeout, cwd=Path(root),
            env=env, cfg=cfg, max_output=cap,
            cancel_event=_session_cancel_event(), idle_timeout=timeout)
        if res.status == "blocked":
            return f"ERROR: {res.error or 'confinement-unavailable'}"
        if res.status in ("cancelled", "unreaped", "error") or not res.launched:
            return (f"ERROR: could not run the tests under confinement "
                    f"({res.status}): {(res.error or res.output or '')[:300]}")
        rc, out = res.rc, res.output or ""
        stopped = "timeout" if res.status == "timeout" else ""
        box = f"strict confinement ({res.backend})"
    else:
        try:
            run_argv, box = sandbox.wrap(
                argv, cfg, root, allow_loopback=True)
        except sandbox.SandboxRefused as e:
            return f"ERROR: {e}"
        resolved, env = _resolved_execution_env(cfg, root)
        rc, out, stopped, _elapsed = proc.run(
            run_argv, cwd=root, timeout=timeout, idle_timeout=timeout,
            max_output=cap, env=env,
            cancel_event=_session_cancel_event(),
            windows_sandbox=sandbox.windows_sandbox_active(cfg, root=root),
            sandbox_mode=sandbox.effective_sandbox_mode(cfg, root=root),
            bin_dirs=resolved.bin_dirs)
        if stopped == "error":
            return f"ERROR: could not run the tests: {str(out)[:300]}"
    try:
        from .. import memory
        memory.observe_command(root, display, rc == 0 and stopped == "",
                               cfg, kind="test")
    except Exception:  # noqa: BLE001, S110 - evidence is best-effort
        pass
    _pkg_call("_emit_test_result", root, cfg, rc, stopped)

    raw = (out or "").strip()
    if stopped == "timeout":
        return ("RUN TEST: {d}\nSTOPPED: timed out after {t}s (killed; a "
                "scoped run keeps a tight ceiling).\nPARTIAL OUTPUT:\n{p}\n"
                "[Narrow the scope with `target`; do not re-run the same "
                "whole suite.]").format(
                    d=display, t=timeout,
                    p=_condense_failures(raw, 1500) or "(no output)")

    verdict = "OK" if rc == 0 else "FAILED"
    lines = [f"RUN TEST: {display}", f"EXIT: {rc} ({verdict})"]
    if kind == "js":
        tally = _node_tally(raw)
        if tally:
            lines.append(f"SUMMARY: {tally}")
    if rc == 0:
        lines.append("PASSED: this scope is green, so whatever is broken is "
                     "NOT in these tests. Do not re-run to watch it pass "
                     "again.")
    else:
        budget_tokens = max(200, _as_int(getattr(cfg, "max_read_tokens",
                                                 1200), 1200))
        condensed = _condense_failures(
            raw, int(budget_tokens * _RUN_TEST_CHARS_PER_TOKEN))
        if condensed:
            lines.append("FAILURES (condensed):")
            lines.append(condensed)
        lines.append("[Read the failing lines above, `read` the implicated "
                     "source, and fix THAT -- with the live error now in "
                     "front of you.]")
        if box:
            lines.append(f"[ran in a sandbox ({box}); a failure caused by a "
                         "blocked write outside the project or by no "
                         "network is the sandbox, not the code.]")
    obs = "\n".join(lines)
    hard_cap = int(max(200, _as_int(getattr(cfg, "max_read_tokens", 1200),
                                    1200)) * _RUN_TEST_CHARS_PER_TOKEN) + 500
    if len(obs) > hard_cap:
        obs = obs[:hard_cap].rstrip() + "\n[observation capped]"
    return obs


def _condense_failures(out: str, budget_chars: int) -> str:
    """A compact failure digest instead of the raw transcript: loop.py's
    failure identities when importable (the same condenser the repair
    packets use: node id + assertion signature + the error lines of the
    traceback block), else the assertion-ish tail of the output."""
    condense = None
    try:
        from ..loop import failure_identities as condense  # noqa: F811
    except Exception:
        condense = None
    blocks: list[str] = []
    if condense is not None:
        try:
            infos = list(condense(out).items())
        except Exception:
            infos = []
        for fid, info in infos[:4]:
            head = f"- {fid} ({getattr(info, 'kind', 'failed') or 'failed'})"
            sig = str(getattr(info, "signature", "") or "").strip()
            if sig:
                head += f" -- {sig[:140]}"
            chunk = [head]
            block = str(getattr(info, "block", "") or "")
            kept = [ln for ln in block.splitlines()
                    if ln.startswith("E") or re.search(r"\b\w*Error\b", ln)]
            for ln in (kept or block.splitlines())[-5:]:
                chunk.append("  " + ln[:200])
            blocks.append("\n".join(chunk))
    if not blocks:
        tail = [ln.rstrip() for ln in (out or "").splitlines() if ln.strip()]
        kept = [ln for ln in tail
                if ln.startswith("E") or re.search(
                    r"\b\w*Error\b|assert", ln, re.I)]
        for ln in (kept or tail)[-10:]:
            blocks.append("  " + ln[:200])
    text = "\n".join(blocks)
    return text[:max(200, budget_chars)]


_TEST_JS_EXTS = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
                           ".mts", ".cts"})
_TEST_PY_EXTS = frozenset({".py", ".pyi"})
_TEST_RUNNER_WORDS = frozenset({
    "pytest", "py.test", "python", "python3", "node", "node.exe", "npm",
    "npm.cmd", "pnpm", "pnpm.cmd", "yarn", "yarn.cmd", "npx", "npx.cmd",
    "vitest", "jest", "test", "run", "-m", "--test", "--",
})


def _requested_test_runner(tokens: list[str]) -> str:
    """'pytest' or 'node' when `tokens` starts with an explicit runner."""
    if not tokens:
        return ""
    first = Path(tokens[0]).name.lower()
    if first in ("pytest", "py.test", "pytest.exe", "py.test.exe"):
        return "pytest"
    if (len(tokens) >= 3 and first.startswith(("python", "py"))
            and tokens[1].lower() == "-m"
            and tokens[2].lower() in ("pytest", "py.test")):
        return "pytest"
    if first in ("node", "node.exe") \
            and any(t.lower() in ("--test", "-t") for t in tokens[1:]):
        return "node"
    if first in ("npm", "npm.cmd", "pnpm", "pnpm.cmd", "yarn", "yarn.cmd"):
        return "node"
    if first in ("npx", "npx.cmd") \
            and any(t.lower() in ("vitest", "jest") for t in tokens[1:]):
        return "node"
    if first in ("vitest", "jest", "vitest.cmd", "jest.cmd"):
        return "node"
    return ""


def _test_path_token(tokens: list[str]) -> str:
    """The first file-looking argument in a runner command, or ''."""
    for tok in tokens:
        low = tok.lower()
        if not tok or tok.startswith("-") or low in _TEST_RUNNER_WORDS:
            continue
        suffix = PurePosixPath(tok.replace("\\", "/")).suffix.lower()
        if suffix in _TEST_JS_EXTS or suffix in _TEST_PY_EXTS:
            return tok
    return ""


def _is_node_test_command(command: str) -> bool:
    low = (command or "").lower()
    return (low.startswith(("node --test", "node -t", "npm test",
                            "pnpm test", "yarn test"))
            or "vitest" in low or "jest" in low)


def _test_runner_mismatch(root: Path, cfg, raw_target: str) -> str:
    """A clear refusal when the requested runner cannot run the target (B8).

    A small model called `run_test pytest tests/game.test.js` on a Node
    project; pytest collected nothing (exit 5), which reads like a verdict
    about code it never executed. Naming the project's detected command in
    the refusal sends the next call to the right runner instead."""
    target = str(raw_target or "").strip().strip("`\"'")
    if not target:
        return ""
    try:
        tokens = _split_command(target)
    except ValueError:
        tokens = target.split()
    if not tokens:
        return ""
    runner = _requested_test_runner(tokens)
    path = _test_path_token(tokens)
    suffix = (PurePosixPath(path.replace("\\", "/")).suffix.lower()
              if path else "")
    try:
        from .. import testsel
        detected = testsel.detect_test_command(root, cfg) or ""
    except Exception:
        detected = ""
    det_hint = (f"this project's detected test command is `{detected}`"
                if detected else "the project's test runner is Node")

    if runner == "pytest" and suffix in _TEST_JS_EXTS:
        return (
            f"ERROR: run_test refused `{target[:120]}`: `{path}` is a "
            "JavaScript/TypeScript test file, not a Python one, so pytest "
            "would collect nothing (exit 5) and prove nothing about the "
            f"code. {det_hint}; pass just the file as `target` (run_test "
            "runs it under Node) or use `run` with allow_shell.")
    if runner == "node" and suffix in _TEST_PY_EXTS:
        return (
            f"ERROR: run_test refused `{target[:120]}`: `{path}` is a "
            "Python test file; Node's test runner cannot execute it. "
            f"{det_hint}; pass just the file as `target` (run_test runs it "
            "under pytest) or use `run` with allow_shell.")
    if runner == "pytest" and not path and not detected:
        return (
            "ERROR: run_test takes a test `target` (a file or node id), not "
            "a bare runner command. Pass the test file itself.")
    if not runner and suffix in _TEST_PY_EXTS and _is_node_test_command(
            detected):
        try:
            from .. import testsel
            probe = getattr(testsel, "_has_py_tests", None)
            has_py_tests = bool(probe(root)) if probe else False
        except Exception:
            has_py_tests = False
        if not has_py_tests:
            return (
                f"ERROR: run_test target `{target[:120]}` is a Python file, "
                f"but this project's detected test command is `{detected}` "
                "(a JavaScript/TypeScript runner) and no Python test files "
                "exist. Pass the JS test target, or use `run` with "
                "allow_shell for a Python script.")
    return ""


_PYTEST_PLUGIN_RETRY_RE = re.compile(
    r"error importing plugin"
    r"|unrecognized arguments:"
    r"|missing required plugins?"
    r"|no module named ['\"]?(?:xdist|pytest_)",
    re.IGNORECASE,
)


def _needs_pytest_plugin_retry(rc: int, raw: str) -> bool:
    """True when pytest aborted before executing tests because project config
    (e.g. pyproject.toml `addopts` or `required_plugins`) references a missing
    pytest plugin such as `xdist`."""
    if not raw:
        return False
    low = raw.lower()
    if rc == 4:
        return bool(_PYTEST_PLUGIN_RETRY_RE.search(raw)
                    or "no module named" in low)
    if rc in (1, 3):
        return "error importing plugin" in low
    return False


def _is_pytest_argv(argv: list[str]) -> bool:
    """True when `argv` invokes pytest directly or via `python -m pytest`."""
    if not argv:
        return False
    head = Path(argv[0]).name.lower()
    if head in ("pytest", "py.test", "pytest.exe"):
        return True
    if (head.startswith("python") or head in ("py", "py.exe")) and len(argv) >= 3:
        if argv[1] == "-m" and argv[2] in ("pytest", "py.test"):
            return True
    return False


def _argv_has_pytest_plugin_override(argv: list[str]) -> bool:
    """True when `argv` already specifies `-o`, `--override-ini`, or `-p`."""
    for tok in argv[1:]:
        if tok in ("-o", "--override-ini", "-p"):
            return True
        if tok.startswith("--override-ini="):
            return True
        if not tok.startswith("--") and (
            tok.startswith("-o") or tok.startswith("-p")
        ):
            return True
    return False


def _pytest_plugin_retry_params(raw: str, env: dict | None) -> tuple[list[str], dict]:
    """Build retry flags and environment for a pytest run aborted by missing
    plugins or incompatible `addopts` / `required_plugins`."""
    low = (raw or "").lower()
    retry_flags = ["-o", "addopts="]
    if "required plugin" in low:
        retry_flags += ["-o", "required_plugins="]
    retry_env = dict(env or {})
    if "error importing plugin" in low:
        retry_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return retry_flags, retry_env


def tool_run_test(index, cfg, target: str = "", k_filter: str = "") -> str:
    """Run ONE scoped test check in the project root during gather and return
    a compact pass/fail observation with the condensed failure output.

    The runner follows the project: pytest for a Python suite, Node's test
    runner (`node --test` / `npm test`) for a JS one (BUG-203) -- so a task
    that names `node --test tests/x.test.js` is visible to gather instead of
    being refused as "pytest only".

    The signature is `{action: "run_test", target: <file or node id>,
    filter: <pytest -k expr / node --test-name-pattern>}`; both arguments are
    optional. Safety rules, in order:
      * NO shell, ever: the runner is started as an argv list (`shell=False`
        by construction through `proc.run`), so pipes, redirection and `;`
        are inert arguments.
      * `target` (its file portion before `::`) must resolve INSIDE the
        project through `security.resolve_safe_path`; traversal, symlink
        escape and non-existent paths are refused with a hint.
      * the whole run gets `min(cfg.test_timeout, 15)` seconds.
      * with `enable_run_test_in_gather` off the human Permission Broker
        decides (category `test_execution`); no broker means no run.
    Output is token-bounded (`cfg.max_read_tokens`): the tally line plus a
    condensed failure digest, using loop.py's traceback condenser when it is
    importable."""
    root = Path(index.root).resolve()
    tgt = _as_text(target).strip().strip("`\"'")
    filt = _as_text(k_filter).strip()[:160]
    preview = (f"{tgt}" if tgt else "the whole suite") \
        + (f" -k {filt}" if filt else "")
    mismatch = _test_runner_mismatch(root, cfg, tgt)
    if mismatch:
        return mismatch
    policy_err = _pkg_call("_policy_denied", cfg, "run", f"run_test {preview}",
                                root=index.root)
    if policy_err:
        return policy_err
    if not bool(getattr(cfg, "enable_run_test_in_gather", True)):
        # A scoped project rule ("pytest *" in this project) is the human's
        # standing answer for exactly this: run without asking.
        rep = ["pytest", tgt] if tgt else ["pytest"]
        proj_ok = security.matches_shell_allowlist(
            rep, _project_shell_patterns(cfg, root))
        if not proj_ok:
            if not security.permission_broker_active():
                return ("ERROR: `run_test` is disabled (config "
                        "enable_run_test_in_gather = false) and no permission "
                        "broker is listening. Investigate with `read`/`grep`, or "
                        "ask the user to enable the setting.")
            allowed, msg = security.request_permission(
                category=security.CAT_TEST_EXECUTION,
                action_summary=f"Run scoped tests: `{preview[:120]}`",
                detail=f"pytest {preview}"[:4000],
                risk_level="low",
                reason="enable_run_test_in_gather is off in the config",
                key=preview[:120],
                setting_key="enable_run_test_in_gather",
                project_root=str(root))
            if not allowed:
                return msg

    # Non-Python test files dispatch to their own runner (JS/TS, Go, Rust).
    # Returns None for a Python target, falling through to pytest.
    poly = _polyglot_test_argv(root, cfg, tgt, filt)
    if isinstance(poly, str):
        return poly
    if poly is not None:
        argv, kind = poly
        return _run_polyglot_test(root, cfg, argv, kind, " ".join(argv)[:200])

    # BUG-203: a Node project's suite is a first-class run_test target too.
    # Returns None when this is not a Node run, falling through to pytest.
    node_obs = _maybe_run_test_node(root, cfg, tgt, filt)
    if node_obs is not None:
        return node_obs

    argv_target = ""
    if tgt:
        file_part, sep, node_part = tgt.partition("::")
        try:
            resolved = security.resolve_safe_path(root, file_part)
        except security.SecurityError as e:
            return f"ERROR: run_test refused the target: {e}"
        if not resolved.exists():
            return (f"ERROR: run_test target does not exist: "
                    f"{file_part[:120]} -- use `find`/`grep` to locate the "
                    "test file, then run it.")
        if resolved.is_file() and resolved.suffix.lower() not in (".py", ""):
            return (f"ERROR: run_test runs pytest or Node's test runner; "
                    f"{resolved.suffix} is outside their scope (use `run` "
                    "with allow_shell for other runners).")
        rel = resolved.relative_to(root).as_posix()
        if sep:
            node = node_part.strip()
            if not node or not _RUN_TEST_NODE_RE.match(node):
                return ("ERROR: unsupported pytest node id after '::': "
                        f"{node_part[:60]!r} (letters, digits, _ . - [ ] , : "
                        "and quotes only).")
            argv_target = f"{rel}::{node}"
        else:
            argv_target = rel
            if (resolved.is_file() and resolved.suffix.lower() == ".py"
                    and not _has_pytest_tests(resolved)):
                return (f"ERROR: {rel} declares no pytest tests -- no "
                        "`def test_...` and no `class Test...` -- so pytest "
                        "collects nothing there and exits 5 (`No tests ran`), "
                        "which says nothing about whether the file works. "
                        "If it is a standalone script, run it as one "
                        f"(`run`/`python {rel}` with allow_shell) or read it; "
                        "if it is meant to hold tests, that is the gap: write "
                        "`def test_...` functions in it first. Do NOT rename "
                        "or rewrite its existing functions to make an exit "
                        "code 5 go away.")
    if filt.startswith("-"):
        return ("ERROR: the run_test `filter` cannot start with '-' (it "
                "would read as an option). Use an expression like "
                "'save or retry'.")
    filt = " ".join(filt.split())          # newlines/tabs collapse to spaces

    argv = _run_test_runner(root, cfg)
    if argv is None:
        return ("ERROR: no working pytest runner in this environment: neither "
                "`python -m pytest --version` nor `pytest --version` succeeds "
                "here. Install pytest in the interpreter running pedacito "
                "(python -m pip install pytest). (This is a Python target; a "
                "JS test file would run under Node's test runner instead.)")
    for flag in ("-q", "--tb=short", "--maxfail=3"):
        if flag not in argv:
            argv.append(flag)
    if argv_target:
        argv.append(argv_target)
    if filt:
        argv += ["-k", filt]
    display = " ".join(argv)
    if sys.executable and sys.executable in display:
        display = display.replace(sys.executable, "python")
    display = display[:200]

    timeout = max(1, min(_as_int(getattr(cfg, "test_timeout", 300), 300),
                         _RUN_TEST_TIMEOUT_CAP))
    cap = max(2000, _as_int(getattr(cfg, "max_shell_output_chars", 8000),
                             8000))
    gate_err = _pkg_call("_run_gate", cfg, display, root)
    if gate_err:
        return gate_err
    plugin_retry_note = ""
    from .. import confinement
    if confinement.is_strict_context(cfg):
        resolved, env = _strict_resolved_execution_env(root)
        res = confinement.run_confined(
            argv, root=Path(root), timeout=timeout, cwd=Path(root),
            env=env, cfg=cfg, max_output=cap,
            cancel_event=_session_cancel_event(), idle_timeout=timeout)
        if res.status == "blocked":
            return f"ERROR: {res.error or 'confinement-unavailable'}"
        if res.status in ("cancelled", "unreaped", "error") or not res.launched:
            return (f"ERROR: could not run pytest under confinement "
                    f"({res.status}): {(res.error or res.output or '')[:300]}")
        rc, out = res.rc, res.output or ""
        stopped = "timeout" if res.status == "timeout" else ""
        box = f"strict confinement ({res.backend})"
    else:
        try:
            run_argv, box = sandbox.wrap(
                argv, cfg, root, allow_loopback=True)
        except sandbox.SandboxRefused as e:
            return f"ERROR: {e}"
        resolved, env = _resolved_execution_env(cfg, root)
        # BUG-009: a private basetemp keeps pytest's `pytest-of-<user>` tree out
        # of the project root (also a Windows sandbox writable dir and temp env).
        from .. import testsel as testsel_mod
        scratch = tempfile.mkdtemp(prefix="pdc-pytest-")
        run_argv += testsel_mod._pytest_temp_args(testsel_mod._pytest_basetemp(scratch))
        env = dict(env)
        env.update(testsel_mod._pytest_temp_env(scratch))
        try:
            rc, out, stopped, _elapsed = proc.run(
                run_argv, cwd=root, timeout=timeout, idle_timeout=timeout,
                max_output=cap, env=env,
                cancel_event=_session_cancel_event(),
                windows_sandbox=sandbox.windows_sandbox_active(cfg, root=root),
                sandbox_mode=sandbox.effective_sandbox_mode(cfg, root=root),
                writable_dirs=(Path(scratch),),
                bin_dirs=resolved.bin_dirs)
            if stopped == "" and _needs_pytest_plugin_retry(rc, (out or "").strip()):
                initial_rc = rc
                retry_flags, retry_env = _pytest_plugin_retry_params(out or "", env)
                rc, out, stopped, _elapsed = proc.run(
                    run_argv + retry_flags, cwd=root, timeout=timeout,
                    idle_timeout=timeout, max_output=cap, env=retry_env,
                    cancel_event=_session_cancel_event(),
                    windows_sandbox=sandbox.windows_sandbox_active(cfg, root=root),
                    sandbox_mode=sandbox.effective_sandbox_mode(cfg, root=root),
                    writable_dirs=(Path(scratch),),
                    bin_dirs=resolved.bin_dirs)
                flags_str = " ".join(retry_flags)
                display = f"{display} {flags_str}"[:200]
                plugin_retry_note = (
                    "[note: initial pytest run failed due to missing pytest "
                    f"plugin/addopts (exit {initial_rc}); automatically retried "
                    f"with `{flags_str}`]"
                )
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
    if stopped == "error":
        return f"ERROR: could not run pytest: {str(out)[:300]}"

    # TokenEconomizer micro-facts: a finished scoped run is command evidence
    # like any other (`run` records the same way).
    try:
        from .. import memory
        memory.observe_command(root, display, rc == 0 and stopped == "",
                               cfg, kind="test")
    except Exception:
        pass
    _pkg_call("_emit_test_result", root, cfg, rc, stopped)

    raw = (out or "").strip()
    if stopped == "timeout":
        return ("RUN TEST: {d}\nSTOPPED: timed out after {t}s (killed; a "
                "scoped run keeps a tight ceiling).\nPARTIAL OUTPUT:\n{p}\n"
                "[Narrow the scope with `target` or `filter`; do not re-run "
                "the same whole suite.]").format(
                    d=display, t=timeout,
                    p=_condense_failures(raw, 1500) or "(no output)")

    verdict = "OK" if rc == 0 else ("NOT COLLECTED" if rc == 5 else "FAILED")
    lines = [f"RUN TEST: {display}", f"EXIT: {rc} ({verdict})"]
    if plugin_retry_note:
        lines.append(plugin_retry_note)
    label = _PYTEST_EXIT_LABELS.get(rc)
    if rc and label:
        lines.append(f"EXIT CODE MEANS: {label}")
    tally = _pytest_tally(raw)
    if tally:
        lines.append(f"SUMMARY: {tally}")
    if rc == 5:
        lines.append(
            "NOTHING WAS COLLECTED: the target has no `def test_...` or "
            "`class Test...` for pytest to find. That is not a failure of "
            "the code under test and it is not a reason to rename anything: "
            "run a standalone script as a script (`run` with the interpreter, "
            "or read it and check its logic), or write the tests the target "
            "is missing. Do NOT edit working code to chase this exit code.")
    if "no module named pytest" in raw.lower():
        lines.append("ERROR: pytest is not installed for this interpreter "
                     "-- the project may need a different runner (config "
                     "test_command), or install pytest and retry later.")
    elif rc == 0:
        lines.append("PASSED: this scope is green, so whatever is broken is "
                     "NOT in these tests. Do not re-run to watch it pass "
                     "again.")
    else:
        from .. import loop as loop_mod
        from .. import test_classify
        infra = test_classify.classify_output_kind(
            raw, has_node_failures=test_classify.has_test_node(
                loop_mod.failure_identities(raw)))
        if infra:
            lines.append(f"CATEGORY: {infra} -- the run stopped before a "
                         "verdict on the code, so it is unverified, not a "
                         "failing test. Do not edit working code to chase it.")
        budget_tokens = max(200, _as_int(getattr(cfg, "max_read_tokens",
                                                 1200), 1200))
        condensed = _condense_failures(raw, int(budget_tokens
                                                * _RUN_TEST_CHARS_PER_TOKEN))
        if condensed:
            lines.append("FAILURES (condensed traceback):")
            lines.append(condensed)
        lines.append("[Read the failing lines above, `read` the implicated "
                     "source, and fix THAT -- with the live error now in "
                     "front of you.]")
        if box:
            lines.append(f"[ran in a sandbox ({box}); a failure caused by a "
                         "blocked write outside the project or by no "
                         "network is the sandbox, not the code.]")
    obs = "\n".join(lines)
    hard_cap = int(max(200, _as_int(getattr(cfg, "max_read_tokens", 1200),
                                    1200)) * _RUN_TEST_CHARS_PER_TOKEN) + 500
    if len(obs) > hard_cap:
        obs = obs[:hard_cap].rstrip() + "\n[observation capped]"
    return obs


def _stop_process(p) -> None:
    proc.terminate(p)
    try:
        p.wait(timeout=5)
    except Exception:
        pass


def _vision_text(client, cfg, image: Path) -> str:
    """Description from the configured vision model, or '' when none is set."""
    if not (getattr(cfg, "vision_model", "") or "").strip():
        return ""
    try:
        return vision.describe(client, cfg, image)
    except Exception as e:
        return f"(vision model failed: {str(e)[:200]})"


def _resolve_screenshot(index, name: str) -> Path | None:
    """Resolve an existing screenshot under the project root: a project-relative
    path, or a bare filename from `.pedacito/screenshots/`. Paths outside the
    root are refused."""
    n = _as_text(name).strip().strip("`\"'")
    if not n:
        return None
    root = Path(index.root).resolve()
    cands = []
    p = Path(n)
    if p.is_absolute():
        cands.append(p)
    else:
        cands.append(root / n)
        cands.append(root / ".pedacito" / "screenshots" / Path(n).name)
    for c in cands:
        try:
            c = c.resolve()
            c.relative_to(root)
        except (OSError, ValueError):
            continue
        if c.is_file():
            return c
    return None


def _broker_approve_capability(
    cfg, index, action: str, *, setting_key: str, disabled_msg: str,
    detail: str, risk_level: str = "medium",
) -> str:
    """Ask the active interactive Permission Broker when a config capability
    flag (`allow_write`, `allow_screenshots`, `allow_browser`) is off.

    Returns `""` when approved, or an error/refusal string when denied or when
    running headless / in `safe_mode` / in `permission_mode="plan"` (U-02)."""
    if (getattr(cfg, "safe_mode", False)
            or str(getattr(cfg, "permission_mode", "ask") or "ask").strip().lower() == "plan"
            or not security.permission_broker_active()):
        return disabled_msg
    root = getattr(index, "root", "") or ""
    # An explicit denial earlier in this task is terminal for the same
    # operation/target: never re-prompt or let a retry slip through.
    prior = security.permission_denial_for(
        cfg, action=action, target=detail, root=root)
    if prior:
        _note_broker_refusal(cfg, action, detail, root)
        return prior
    summary = f"{action}: `{detail[:120]}`" if detail else f"Allow `{action}`"
    allowed, msg = security.request_permission(
        category=security.CAT_MODE_ESCALATION,
        action_summary=summary,
        detail=detail or action,
        risk_level=risk_level,
        reason=f"{setting_key} is off in the config",
        key=f"{setting_key}:{action}:{detail}",
        setting_key=setting_key,
        project_root=str(root),
    )
    if allowed:
        return ""
    refusal = msg or security.DENIED_MESSAGE
    security.record_permission_denial(
        cfg, action=action, target=detail or action, root=root,
        category=security.CAT_MODE_ESCALATION, setting_key=setting_key,
        key=f"{setting_key}:{action}:{detail}", message=refusal)
    _note_broker_refusal(cfg, action, detail, root)
    return refusal


def _note_broker_refusal(cfg, action: str, detail: str, root) -> None:
    """Record a denied file mutation in the task refusal ledger so a refused
    write cannot leave the task reported as a clean success (BUG-03/R13-F3)."""
    if not security.is_file_mutation_action(action):
        return
    try:
        from .write import _note_refusal
        if action == "move" and " -> " in str(detail or ""):
            for part in str(detail).split(" -> ", 1):
                _note_refusal(cfg, part.strip())
        else:
            _note_refusal(cfg, str(detail or "").strip())
    except Exception:
        pass


def tool_screenshot(index, cfg, client, command: str = "", file: str = "",
                    start: int = 0) -> str:
    """Capture the screen (optionally launching an app first) and report it as
    text: pixel statistics and a blank verdict (Pillow), OCR text (tesseract),
    and an optional `vision_model` description. The PNG is kept under
    `.pedacito/screenshots/`.

    Gated by `allow_screenshots`; a `command` also needs `allow_shell`. The
    launched process is stopped after the capture.
    """
    if not getattr(cfg, "allow_screenshots", False):
        err = _broker_approve_capability(
            cfg, index, "screenshot",
            setting_key="allow_screenshots",
            disabled_msg=(
                "ERROR: `screenshot` is disabled (config allow_screenshots = "
                "false). Enable it to capture the screen for visual checks."),
            detail=_as_text(command).strip() or _as_text(file).strip() or "screenshot",
        )
        if err:
            return err
    cmd = _as_text(command).strip()
    file = _as_text(file).strip()
    start = _as_int(start, 0)
    # H7: writing a screenshot is a write; launching a command is a run. Both
    # funnel through the policy engine so `plan` mode cannot capture screens.
    policy_err = _pkg_call("_policy_denied", cfg, "write", ".pedacito/screenshots/shot.png",
                                root=index.root)
    if policy_err:
        return policy_err
    prev = _resolve_screenshot(index, file) if file else None
    if file and prev is None:
        return f"ERROR: no screenshot named '{file}' under the project root."

    argv = []
    if cmd:
        if not getattr(cfg, "allow_shell", False):
            return ("ERROR: launching a screenshot command needs allow_shell "
                    "= true as well as allow_screenshots.")
        argv, err = _approve_command(
            cfg, cmd, index.root, broker_prompt=False,
            install_refusal=("ERROR: `screenshot` cannot install packages "
                             f"(`{cmd[:120]}`). Launch the app you want to "
                             "capture instead."))
        if err:
            return err

    root = Path(index.root).resolve()
    out_dir = root / ".pedacito" / "screenshots"
    out = out_dir / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".png")
    delay = start or _as_int(getattr(cfg, "screenshot_wait_seconds", 5), 5)
    delay = max(0, min(delay, 60))
    env = _child_env(cfg, root)

    launched = None
    exit_code = None
    server_url = ""
    launch_output = ""
    if prev is not None and not argv:
        # File-only mode: analyse that image instead of capturing again.
        out = prev
        method = "existing screenshot"
    else:
        if argv:
            if delay:
                # Server-aware launcher: recognises a dev server's printed URL.
                try:
                    launched, server_url, launch_output = \
                        browser.launch_server(
                            argv, cwd=root, env=env, wait_seconds=delay)
                except Exception as e:
                    return f"ERROR: could not launch '{cmd}': {e}"
                if launched is None:
                    return f"ERROR: could not launch '{cmd}': {launch_output}"
            else:
                try:
                    launched = proc.spawn(argv, cwd=root, env=env)
                except OSError as e:
                    return f"ERROR: could not launch '{cmd}': {e}"
        elif delay:
            # Give the currently running app a moment to settle.
            time.sleep(delay)

        exit_code = launched.poll() if launched is not None else None
        ok, method = vision.capture(out)
        if launched is not None:
            _stop_process(launched)
        if not ok:
            return f"ERROR: could not capture the screen: {method}"

    # Compare only against a NEW capture; in file-only mode out is prev.
    report = vision.analyze(out, previous=prev if argv else None)
    desc = _vision_text(client, cfg, out)

    rel_out = _rel_or_abs(root, out)
    bits = [f"SCREENSHOT: {rel_out}", f"CAPTURE: {method}"]
    if argv:
        status = (f" (process had already exited with code {exit_code} before "
                  f"the capture)" if exit_code is not None else
                  " (still running; stopped after capture)")
        bits.append(f"LAUNCHED: {cmd}{status}")
    if server_url:
        bits.append(f"SERVER: {server_url}")
        if getattr(cfg, "allow_browser", False):
            bits.append(
                "[This command is a WEB SERVER. The screenshot above is the "
                "DESKTOP, not its page. Do not infer game/runtime behavior "
                "from it. Use `browser` with command set to the URL or this "
                "launch command, and pattern set to e.g. 'press Enter', to "
                "open the page, interact, wait, and capture it.]")
        else:
            bits.append(
                "[This command is a WEB SERVER. The screenshot above is the "
                "DESKTOP, not its page. `allow_browser` is off, so this run "
                "cannot open or drive the page. Do not claim runtime behavior "
                "from this image; enable allow_browser (and install the "
                "browser extra) or verify with a console/headless check.]")
    if prev is not None and argv:
        bits.append("COMPARED WITH: " + _rel_or_abs(root, prev))
    bits.append("ANALYSIS:\n" + report)
    if desc:
        bits.append("VISION DESCRIPTION:\n" + desc)
    else:
        bits.append("[No vision_model configured: the evidence above is "
                    "pixel/OCR text. Set vision_model to a multimodal model "
                    "for an image description. The saved PNG can also be "
                    "opened by a human.]")
    bits.append("[A text model cannot see the image directly. Treat a "
                "black/blank verdict or OCR text as evidence, not a guess "
                "about rendering quality.]")
    return "\n".join(bits)


def tool_browser(index, cfg, client, command: str = "", pattern: str = "",
                 start: int = 0, file: str = "") -> str:
    """Open a web page, optionally interact with it, wait, and capture it.

    `command` is an http(s) URL or a command that starts a local web server
    and prints its URL. `pattern` is an interaction list (`press Enter;
    hold Space 1.5; click #start; wait 2; eval <js>`, see
    browser.parse_actions); `hold` keeps a key down for N seconds (an
    instant press is invisible to fixed-timestep game loops), `eval`
    consumes the rest of the pattern and its result is clipped at 2,000
    chars. `start` is the wait before capture. Reports the page's text,
    canvas sizes, console errors, failed network requests (a 404 asset, a
    refused load) and an optional vision description.

    Gated by `allow_browser`; launching a command also needs `allow_shell`.
    """
    if not getattr(cfg, "allow_browser", False):
        err = _broker_approve_capability(
            cfg, index, "browser",
            setting_key="allow_browser",
            disabled_msg=(
                "ERROR: `browser` is disabled (config allow_browser = false). "
                "Enable it and install the browser extra:\n"
                "  pip install \"pedacito[browser]\"\n"
                "  python -m playwright install chromium"),
            detail=_as_text(command).strip() or "browser",
        )
        if err:
            return err
    cmd = _as_text(command).strip()
    actions = _as_text(pattern).strip()
    start = _as_int(start, 0)
    file = _as_text(file).strip()
    if not cmd:
        return ("ERROR: browser needs `command`: an http(s) URL, or a command "
                "that starts a local server and prints its URL.")
    # H7: driving a browser is a run/network action; `plan` mode must not
    # launch a browser or reach a page.
    policy_err = _pkg_call("_policy_denied", cfg, "network" if re.match(
        r"^(?:https?://|localhost(?::\d+)?(?:/|$)|"
        r"127\.0\.0\.1(?::\d+)?(?:/|$))", cmd, re.IGNORECASE)
        else "run", cmd, root=index.root)
    if policy_err:
        return policy_err
    prev = _resolve_screenshot(index, file) if file else None
    if file and prev is None:
        return f"ERROR: no screenshot named '{file}' under the project root."

    root = Path(index.root).resolve()
    env = _child_env(cfg, root)
    server = None
    server_url = ""
    if re.match(r"^(?:https?://|localhost(?::\d+)?(?:/|$)|"
                r"127\.0\.0\.1(?::\d+)?(?:/|$))", cmd, re.IGNORECASE):
        url = cmd if "://" in cmd else "http://" + cmd
        url = browser.normalise_url(url)
        # SSRF guard for a URL passed straight to the browser: loopback /
        # link-local / private hosts are refused unless the user listed them
        # in fetch_allowed_hosts or browser_eval_hosts. A server the tool
        # itself launches below is exempt (its URL is loopback by design).
        allowed = tuple(getattr(cfg, "fetch_allowed_hosts", ()) or ()) \
            + tuple(getattr(cfg, "browser_eval_hosts", ()) or ())
        ssrf = security.ssrf_error(url, allowed)
        if ssrf:
            return f"ERROR: {ssrf}"
    else:
        if not getattr(cfg, "allow_shell", False):
            return ("ERROR: launching a browser server command needs "
                    "allow_shell = true as well as allow_browser. Pass the "
                    "URL directly if the server is already running.")
        argv, err = _approve_command(
            cfg, cmd, index.root, broker_prompt=False,
            install_refusal=("ERROR: launching a browser server cannot install "
                             f"packages (`{cmd[:120]}`). Start the server "
                             "yourself and pass its URL, or give a run command "
                             "instead of an installer."))
        if err:
            return err
        wait = max(1, _as_int(getattr(cfg, "browser_server_wait_seconds", 15),
                              15))
        try:
            server, url, launch_output = browser.launch_server(
                argv, cwd=root, env=env, wait_seconds=wait)
        except Exception as e:
            return f"ERROR: could not launch '{cmd}': {e}"
        if server is None:
            return f"ERROR: could not launch '{cmd}': {launch_output}"
        if not url:
            _stop_process(server)
            detail = (launch_output or "").strip()[-1200:]
            hint = ""
            if getattr(cfg, "allow_shell", False):
                hint = (" Start the server yourself and pass its URL as "
                        "`command`, or run it with a console check.")
            return (f"ERROR: '{cmd}' ran but printed no http:// URL within "
                    f"{wait}s, so there is no page to open.{hint}\n"
                    f"OUTPUT:\n{detail or '(no output)'}")
        server_url = url

    # `eval` runs model-authored JavaScript inside the page: on a remote site
    # that is an exfiltration channel, so it is limited to local hosts (or
    # hosts the user listed in browser_eval_hosts).
    if actions and any(k == "eval" for k, _a in browser.parse_actions(actions)):
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        allowed = {h.lower() for h in
                   (getattr(cfg, "browser_eval_hosts", ()) or ())}
        if "*" not in allowed and host not in allowed:
            if server is not None:
                _stop_process(server)
            return (f"ERROR: `eval` is only allowed on local pages "
                    f"(browser_eval_hosts = {sorted(allowed)}); {host or url} "
                    "is not one of them. Drop the eval and use click/type/"
                    "press actions, or add the host to browser_eval_hosts.")

    out_dir = root / ".pedacito" / "screenshots"
    out = out_dir / ("browser-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                     + ".png")
    delay = start or _as_int(getattr(cfg, "browser_wait_seconds", 3), 3)
    delay = max(0, min(delay, 60))
    timeout = max(5, _as_int(getattr(cfg, "browser_timeout_seconds", 20), 20))
    try:
        ok, info = browser.run(
            url, actions=actions, wait=delay, out=out, timeout=timeout,
            headless=bool(getattr(cfg, "browser_headless", True)))
    finally:
        if server is not None:
            _stop_process(server)
    if not ok:
        return f"ERROR: {info}"

    report = vision.analyze(out, previous=prev)
    desc = _vision_text(client, cfg, out)

    rel_out = _rel_or_abs(root, out)
    bits = [f"BROWSER: {info.get('url') or url}",
            f"CAPTURE: {info.get('method') or 'browser'}"
            f" ({rel_out})"]
    if server_url:
        bits.append(f"LAUNCHED: {cmd} (server {server_url}; stopped after "
                    f"capture)")
    if info.get("title"):
        bits.append(f"TITLE: {info['title']}")
    performed = info.get("actions") or []
    if performed:
        bits.append("ACTIONS: " + "; ".join(performed))
    if actions and not performed:
        bits.append(f"ACTIONS REQUESTED: {actions}")
    if info.get("action_errors"):
        bits.append("ACTION ERRORS:\n" + "\n".join(
            f"- {e}" for e in info["action_errors"]))
    if info.get("canvas"):
        bits.append("CANVAS: " + str(info["canvas"]))
    text = (info.get("text") or "").strip()
    if text:
        bits.append("PAGE TEXT:\n" + text[:3000])
    else:
        bits.append("PAGE TEXT: (none visible -- the page may draw only to "
                    "a canvas)")
    if info.get("console"):
        bits.append("CONSOLE:\n" + "\n".join(
            f"- {e}" for e in info["console"][-8:]))
    if info.get("network_errors"):
        bits.append("NETWORK ERRORS (requests that failed or answered "
                    ">= 400 -- a missing asset, a dead API route):\n"
                    + "\n".join(f"- {e}" for e in info["network_errors"]))
    if prev is not None:
        bits.append("COMPARED WITH: " + _rel_or_abs(root, prev))
    bits.append("ANALYSIS:\n" + report)
    if desc:
        bits.append("VISION DESCRIPTION:\n" + desc)
    else:
        bits.append("[No vision_model configured: the evidence above is the "
                    "page's text/canvas and pixel analysis. Set vision_model "
                    "for an image description.]")
    if not actions:
        bits.append("[If the game waits behind a start screen, run `browser` "
                    "again with pattern='press Enter' (or a click/type "
                    "action) so the capture shows the running game.]")
    bits.append("[A single capture is a snapshot. To judge time-dependent "
                "behavior, take another capture after a known wait and "
                "compare the two images/text.]")
    return "\n".join(bits)


def _spill_hosted_observation(cfg, action: str, text: str) -> str:
    """Spill a verbose hosted observation above the hosted scratch floor."""
    if action not in SCRATCH_SPILL_ACTIONS or not isinstance(text, str):
        return text
    try:
        from ..config import is_hosted
        if not is_hosted(cfg):
            return text
    except Exception:
        return text
    cap = hosted_observation_cap(cfg, DEFAULT_OBSERVATION_CHARS)
    if len(text) <= cap:
        return text
    return spill_observation(cfg, text, action, cap)


# ------------------------------------------------------------ task subagent ---
_CHILD_HISTORY_MAX_TURNS = 8
_CHILD_HISTORY_MAX_CHARS = 3000
_SUBAGENT_READONLY_FLAGS = (
    "allow_write",
    "allow_shell",
    "allow_browser",
    "allow_screenshots",
    "allow_mcp",
    "enable_mcp",
    "allow_fetch",
    "enable_web",
    "semantic_search",
    "verify_tests",
    "auto_allowlist",
)


class _MirrorIndex:
    """Read-only index wrapper rooted at a dry-run overlay mirror."""

    def __init__(self, root: Path, base_index=None):
        self.root = Path(root)
        raw_files = getattr(base_index, "files", None)
        if isinstance(raw_files, dict):
            self.files = dict(raw_files)
        elif raw_files is not None:
            self.files = list(raw_files)
        else:
            self.files = []
        self.chunks = list(getattr(base_index, "chunks", None) or [])
        self.file_summaries = dict(getattr(base_index, "file_summaries", None) or {})
        self.file_hashes = dict(getattr(base_index, "file_hashes", None) or {})
        self.file_stats = dict(getattr(base_index, "file_stats", None) or {})
        self.file_imports = dict(getattr(base_index, "file_imports", None) or {})

    def stale(self):
        return [], []


def _child_event_run_id(parent_cfg, run_id: str = "", child_id: str = "") -> str:
    """Resolve a non-empty run id for delegated child lifecycle events."""
    rid = str(run_id or "").strip()
    if rid:
        return rid
    try:
        from .. import session_ctx
        sess = session_ctx.current_session()
        if sess is not None:
            bus = getattr(sess, "event_bus", None)
            rid = str(
                getattr(bus, "session_id", "")
                or getattr(sess, "session_id", "")
                or ""
            ).strip()
    except Exception:
        rid = ""
    if rid:
        return rid
    job = getattr(parent_cfg, "_gui_job_run", None) if parent_cfg is not None else None
    if job is not None:
        rid = str(getattr(job, "run_id", "") or "").strip()
    if not rid and parent_cfg is not None:
        rid = str(getattr(parent_cfg, "_run_id", "") or "").strip()
    if not rid:
        rid = str(child_id or "").strip()
    return rid or "run"


def _usage_snapshot(client) -> dict:
    """Thread-safe copy of a client's cumulative token/cost counters."""
    if client is None:
        return {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
    lock = getattr(client, "_stats_lock", None) or threading.RLock()
    try:
        with lock:
            stats = dict(getattr(client, "stats", None) or {})
    except Exception:
        stats = {}
    return {
        "tokens_in": int(stats.get("prompt_tokens") or 0),
        "tokens_out": int(stats.get("completion_tokens") or 0),
        "cost_usd": float(stats.get("cost") or 0.0),
        "cached_tokens": int(stats.get("cached_tokens") or 0),
        "reasoning_tokens": int(stats.get("reasoning_tokens") or 0),
        "calls": int(stats.get("calls") or 0),
    }


def _usage_delta(before: dict, after: dict) -> dict:
    return {
        "tokens_in": max(0, int(after.get("tokens_in") or 0)
                         - int(before.get("tokens_in") or 0)),
        "tokens_out": max(0, int(after.get("tokens_out") or 0)
                          - int(before.get("tokens_out") or 0)),
        "cost_usd": max(0.0, round(
            float(after.get("cost_usd") or 0.0)
            - float(before.get("cost_usd") or 0.0), 9)),
    }


def _emit_subagent_event(
    root: Path | None,
    cfg,
    kind: str,
    *,
    parent_bus=None,
    parent_agent=None,
    **fields,
) -> None:
    """Emit one delegated lifecycle event on the single canonical bus/log.

    WP-9902: avoid double-emission when the current session bus, ``parent_bus``
    and ``parent_agent.events`` are adapters over the same ``SessionEventBus``
    or root ``EventLog``. Prefer a live bus (it fans out to GUI/TUI listeners
    and writes the JSONL sink once); only fall back to the root log when no
    bus is available.
    """
    try:
        from .. import events as events_mod
        from .. import session_ctx

        fields = dict(fields)
        if not str(fields.get("run_id") or "").strip():
            fields["run_id"] = _child_event_run_id(
                cfg, child_id=str(fields.get("child_id") or ""))

        sess_bus = None
        try:
            sess = session_ctx.current_session()
            if sess is not None:
                sess_bus = getattr(sess, "event_bus", None)
        except Exception:
            sess_bus = None
        agent_events = getattr(parent_agent, "events", None)
        candidates = [
            parent_bus,
            sess_bus,
            getattr(agent_events, "_bus", None),
        ]
        if agent_events is not None and callable(
                getattr(agent_events, "add_listener", None)):
            candidates.append(agent_events)

        buses = []
        seen_ids: set[int] = set()
        for bus in candidates:
            if bus is None:
                continue
            emit = getattr(bus, "emit", None)
            if not callable(emit) or getattr(bus, "closed", False):
                continue
            if id(bus) in seen_ids:
                continue
            seen_ids.add(id(bus))
            buses.append(bus)
        if buses:
            try:
                buses[0].emit(kind, **fields)
                return
            except Exception:
                pass

        # No live SessionEventBus: emit exactly once through the root log.
        log = events_mod.get(root, cfg)
        emit = getattr(log, "emit", None)
        if callable(emit):
            emit(kind, **fields)
    except Exception:
        pass


def _create_profile_client(derived_cfg, parent_client=None):
    from ..llm import LLMClient
    from .. import roles
    child_client = LLMClient(derived_cfg)
    if parent_client is not None:
        roles._share_ledger(parent_client, child_client)
    return child_client


def _verify_profile_client(
    client,
    expected_model: str,
    profile_name: str,
    *,
    is_hosted: bool,
    probe_new: bool = False,
) -> str:
    """Verify client exists, profile endpoint is reachable, and served model matches.

    Returns ``""`` when valid, or an ``ERROR: ...`` string on visible failure.
    """
    if client is None:
        return "ERROR: task needs a model client."
    exp = str(expected_model or "").strip()

    def _served_mismatch_err() -> str:
        served = str(getattr(client, "_last_warmup_served_model", "") or "").strip()
        if not served or not exp:
            return ""
        resolved = str(getattr(client, "_resolved_model_id", "") or "").strip()
        matcher = getattr(client, "_model_ids_match", None)
        if callable(matcher):
            ok = bool(matcher(served, exp) or (resolved and matcher(served, resolved)))
        else:
            ok = served.lower() == exp.lower() or (resolved and served.lower() == resolved.lower())
        if not ok:
            return (
                f"ERROR: wrong_served_model for profile '{profile_name or exp}': "
                f"requested '{exp}', but server responded with '{served}'."
            )
        return ""

    mismatch = _served_mismatch_err()
    if mismatch:
        return mismatch

    if probe_new:
        check_ready = getattr(client, "check_readiness", None)
        if callable(check_ready):
            try:
                rep = check_ready(probe_generation=not bool(is_hosted))
            except Exception as exc:
                return (
                    f"ERROR: profile '{profile_name}' unavailable "
                    f"({type(exc).__name__}: {str(exc)[:200]})."
                )
            if isinstance(rep, dict) and rep.get("ok") is False:
                status = str(rep.get("status") or "unavailable")
                detail = str(rep.get("evidence") or rep.get("next_step") or status)
                return f"ERROR: profile '{profile_name}' unavailable ({status}): {detail}"
        else:
            check_fn = getattr(client, "check", None)
            if callable(check_fn):
                try:
                    check_fn(warn=False)
                except Exception as exc:
                    return (
                        f"ERROR: profile '{profile_name}' unavailable "
                        f"({type(exc).__name__}: {str(exc)[:200]})."
                    )
            warmup_fn = getattr(client, "warmup", None)
            if callable(warmup_fn):
                try:
                    warmup_fn()
                except Exception as exc:
                    return (
                        f"ERROR: profile '{profile_name}' unavailable "
                        f"({type(exc).__name__}: {str(exc)[:200]})."
                    )
        mismatch = _served_mismatch_err()
        if mismatch:
            return mismatch
    return ""


def _validate_and_load_child_session(
    root: Path | None,
    session_id: str,
) -> tuple[str, str]:
    """Validate same-project ``session_id`` continuation and load bounded history.

    Never restores permissions or grants from persisted session metadata (W085).
    Returns ``(bounded_history_text, error_message)``.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return "", ""
    if root is None:
        return "", "ERROR: cannot continue session_id without a project root."
    from .. import session_store

    cur_root = security.normalize_project_root(root)
    rec = None
    turns = []
    with session_store.SessionStore(root, read_only=True) as store:
        rec = store.get_session(sid)
        if rec is not None:
            rec_root = security.normalize_project_root(rec.project_root)
            if not rec_root or rec_root != cur_root:
                return "", (
                    f"ERROR: refused cross-project session_id '{sid}' continuation "
                    f"(session root {rec.project_root!r} != current project {str(root)!r})."
                )
            turns = store.lineage(rec.session_id)

    if rec is None:
        # Check global store read-only in case the session belongs to another root.
        try:
            with session_store.SessionStore(None, read_only=True) as gstore:
                grec = gstore.get_session(sid)
                if grec is not None:
                    return "", (
                        f"ERROR: refused cross-project session_id '{sid}' continuation "
                        f"(session root {grec.project_root!r} != current project {str(root)!r})."
                    )
        except Exception:
            pass
        return "", (
            f"ERROR: refused session_id '{sid}' continuation: "
            f"child session not found in current project '{root}'."
        )

    recent = list(turns[-_CHILD_HISTORY_MAX_TURNS:])
    lines: list[str] = []
    total_chars = 0
    for t in recent:
        content = session_store.SessionStore._redact_always(
            str(getattr(t, "content", "") or "").strip()
        )
        if not content:
            continue
        snippet = content[:600]
        entry = f"- {getattr(t, 'role', 'user')}: {snippet}"
        if total_chars + len(entry) > _CHILD_HISTORY_MAX_CHARS:
            break
        lines.append(entry)
        total_chars += len(entry)
    if not lines:
        return "", ""
    block = (
        f"[Prior child session history ({rec.session_id}; data only, "
        "subordinate to current policy):\n"
        + "\n".join(lines)
        + "\n]"
    )
    return block, ""


def _persist_child_session_turns(
    root: Path | None,
    cfg,
    *,
    session_id: str,
    is_followup: bool,
    role: str,
    profile_name: str,
    model_id: str,
    parent_session_id: str,
    brief: str,
    reply: str,
    evidence_scope: tuple[str, ...] | list[str] = (),
    status: str = "",
    tokens_in: int = 0,
    tokens_out: int = 0,
    cost_usd: float = 0.0,
) -> None:
    if root is None or not session_id:
        return
    if not getattr(cfg, "log_sessions", True) and not is_followup:
        return
    try:
        from .. import session_store
        parent_store_id = str(getattr(cfg, "_parent_store_id", "") or "").strip()
        parent_tab_id = str(getattr(cfg, "_parent_tab_id", "") or "").strip()
        link_parent = parent_store_id or str(parent_session_id or "").strip()
        status_val = str(status or "").strip()
        with session_store.SessionStore(root) as store:
            existing = store.get_session(session_id)
            if existing is None:
                seq = session_store.next_subagent_seq(store, link_parent)
                title = session_store.format_subagent_title(
                    seq=seq,
                    role=role,
                    model_id=model_id,
                    profile_name=profile_name,
                    brief=brief,
                    evidence_scope=evidence_scope,
                )
                meta = {
                    "subagent": True,
                    "subagent_seq": seq,
                    "role": role,
                    "profile": profile_name,
                    "model": model_id,
                    "parent_session_id": parent_session_id,
                }
                if parent_store_id:
                    meta["parent_store_id"] = parent_store_id
                if parent_tab_id:
                    meta["parent_tab_id"] = parent_tab_id
                if status_val:
                    meta["status"] = status_val
                store.create_session(
                    title=title,
                    mode="task",
                    session_id=session_id,
                    metadata=meta,
                )
            elif status_val:
                store.update_session_metadata(session_id, {"status": status_val})
            store.append_turn(
                session_id, "user", str(brief or ""),
                model=model_id, profile=profile_name,
            )
            store.append_turn(
                session_id, "assistant", str(reply or ""),
                model=model_id, profile=profile_name,
                tokens_in=max(0, int(tokens_in or 0)),
                tokens_out=max(0, int(tokens_out or 0)),
                cost_usd=max(0.0, float(cost_usd or 0.0)),
                metadata=({
                    "role": str(role or ""),
                    "tokens_in": max(0, int(tokens_in or 0)),
                    "tokens_out": max(0, int(tokens_out or 0)),
                    "cost_usd": max(0.0, float(cost_usd or 0.0)),
                } if (tokens_in or tokens_out or cost_usd) else None),
            )
    except Exception:
        pass


def _build_child_cfg(
    base_cfg,
    role: str,
    narrowed_policy,
    history_text: str,
    *,
    root: Path | None,
    parent_cfg,
    inherited_workspace_write: bool = False,
    inherited_workspace_shell: bool = False,
):
    from .. import session_ctx
    from ..loop.types import detach_task_context
    child = session_ctx.clone_config(base_cfg)
    # WP-9630: descendants share the root action recorder and carry their
    # own role/child scope tags; a child's actions aggregate into the root
    # log without duplicating entries.
    _rec = (getattr(parent_cfg, "_action_recorder", None)
            or getattr(base_cfg, "_action_recorder", None))
    if _rec is not None:
        try:
            child._action_recorder = _rec
        except Exception:
            pass
    try:
        child._action_source = "subagent"
        child._action_source_override = ""
        child._action_role = str(role or "subagent")
        _ctx_parent = _action_parent_override()
        child._action_parent_action_id = (
            _ctx_parent if _ctx_parent is not None
            else getattr(parent_cfg, "_action_parent_action_id", None)
            if getattr(parent_cfg, "_action_parent_action_id", None) is not None
            else getattr(base_cfg, "_action_parent_action_id", None))
    except Exception:
        pass
    # WP-9306 §3: the child shares the root economy execution state through
    # the usage lineage -- the same root allowances, never a fresh budget
    # (opt-in; inert without cfg._economy_execution_state).
    try:
        inherit_economy_state(parent_cfg, child)
    except Exception:
        pass
    try:
        child._task_context = detach_task_context(parent_cfg)
    except Exception:
        pass
    parent_depth = int(getattr(parent_cfg, "_depth", 0) or 0)
    child._depth = parent_depth + 1
    child.allow_subagents = False
    child.fork_subagents = False
    child._interactive = False
    child.git_context = False
    child.auto_route_specialties = False
    child.hybrid = False
    child.answer_mode = "rebuild"
    child._last_intent_route = ""
    child._auto_step = 1
    child.max_steps = max(1, int(getattr(parent_cfg, "subagent_max_steps", 8) or 8))
    child.log_events = getattr(parent_cfg, "log_events", True)
    if root is not None:
        child._root = str(root)
    for scratch in (
        "_backup_dir", "_task_reads", "_task_allowlist", "_task_mutations",
        "_task_append_receipts", "_task_preexisting", "_agent", "_steer",
        "_conversation_context",
        "_prior_turn_failure", "_role_clients", "_scout_clients",
        "_specialist_clients",
    ):
        child.__dict__.pop(scratch, None)
    if history_text:
        child._conversation_context = history_text
    child.policy = narrowed_policy
    child._subagent_role = role

    if role in ("explore", "verifier"):
        for flag in _SUBAGENT_READONLY_FLAGS:
            setattr(child, flag, False)
        child.permission_mode = "plan"
        child._subagent_readonly = True
        try:
            child._subagent_inherited_workspace_write = False
            child._subagent_inherited_workspace_shell = False
        except Exception:
            pass
    else:
        # `general`: strictly intersect with current parent_cfg & narrowed_policy
        # (never restore old/revoked grants). A write-capable general worker
        # inherits the parent session's safe in-workspace write grant (whether
        # from `allow_write` or a scoped workspace-write broker grant).
        parent_write = bool(getattr(parent_cfg, "allow_write", False))
        if not parent_write:
            try:
                from .. import security as _security
                parent_write = bool(_security.has_workspace_write_grant(
                    parent_cfg, root=root,
                    session=session_ctx.current_session(),
                ))
            except Exception:
                parent_write = False
        if inherited_workspace_write:
            parent_write = True
        parent_shell = bool(getattr(parent_cfg, "allow_shell", False))
        if not parent_shell:
            try:
                from .. import security as _security
                parent_shell = bool(_security.has_workspace_shell_grant(
                    parent_cfg, root=root,
                    session=session_ctx.current_session(),
                ))
            except Exception:
                parent_shell = False
        if inherited_workspace_shell:
            parent_shell = True
        pol_mode = str(getattr(narrowed_policy, "mode", "") or "").lower()
        pol_sandbox = str(getattr(narrowed_policy, "sandbox_mode", "") or "").lower()
        readonly_posture = (
            pol_mode in ("plan", "read_only", "readonly")
            or pol_sandbox == "read-only"
            or bool(getattr(parent_cfg, "safe_mode", False))
            or bool(getattr(child, "safe_mode", False)))
        if readonly_posture:
            parent_write = False
            parent_shell = False
        try:
            from ..config.schema import capability_explicitly_disabled
            if capability_explicitly_disabled(parent_cfg, "allow_write") \
                    or capability_explicitly_disabled(child, "allow_write"):
                parent_write = False
        except Exception:
            pass
        child.allow_write = parent_write
        try:
            child._subagent_inherited_workspace_write = bool(parent_write)
            child._subagent_inherited_workspace_shell = bool(parent_shell)
            for engine in (narrowed_policy,
                           getattr(narrowed_policy, "_base", narrowed_policy)):
                try:
                    setattr(engine, "_subagent_child_cfg", child)
                    setattr(engine, "_subagent_inherited_workspace_write",
                            bool(parent_write))
                    setattr(engine, "_subagent_inherited_workspace_shell",
                            bool(parent_shell))
                except Exception:
                    pass
        except Exception:
            pass
        child.allow_shell = parent_shell
        for flag in ("allow_browser", "allow_screenshots", "allow_mcp",
                     "enable_mcp", "allow_fetch", "enable_web"):
            setattr(child, flag, False)
        child._subagent_readonly = False
    return child


def _child_uses_interleaved(child_cfg, child_client) -> bool:
    mode_setting = str(getattr(child_cfg, "execution_mode", "auto") or "auto").strip().lower()
    if mode_setting == "two_phase":
        return False
    if mode_setting == "interleaved":
        return True
    if callable(getattr(child_client, "chat_tools", None)):
        return True
    try:
        from .. import config as config_mod
        return config_mod.resolve_execution_mode(child_cfg) == "interleaved"
    except Exception:
        return False


def _thinking_fields_for(cfg) -> dict[str, str]:
    """Requested/effective thinking fields for a child cfg (never raises)."""
    if cfg is None:
        return {"thinking_level": "default", "thinking_effective": "default"}
    try:
        from ..llm import thinking_wire
        summary = thinking_wire.resolve_thinking_summary(cfg)
        level = str(summary.get("thinking_level") or "default")
        effective = str(summary.get("thinking_effective") or level)
        return {"thinking_level": level, "thinking_effective": effective}
    except Exception:
        return {"thinking_level": "default", "thinking_effective": "default"}


def _thinking_result_fragment(level, effective) -> str:
    """Format ``thinking_level=...`` (and effective when it differs)."""
    lvl = str(level or "").strip()
    eff = str(effective or "").strip()
    parts: list[str] = []
    if lvl:
        parts.append(f"thinking_level={lvl}")
    if eff and eff != lvl:
        parts.append(f"thinking_effective={eff}")
    if not parts and eff:
        parts.append(f"thinking_effective={eff}")
    return ", ".join(parts)


def _prepare_child_plan_item(
    index,
    cfg,
    client,
    item: dict,
    *,
    parent_policy,
    root: Path | None,
) -> tuple[dict | None, str]:
    """Validate authority, hosted boundary, profile, client & session_id up front."""
    from .. import delegation_plan, policy as policy_mod, roles

    role = str(item.get("role") or "explore").strip().lower()
    brief = str(item.get("content") or item.get("brief") or "").strip()
    req_thinking_raw = str(item.get("thinking_level") or "").strip()
    req_thinking = ""
    if req_thinking_raw:
        try:
            from .. import thinking as _thinking_mod
            _lvl = _thinking_mod.normalize_level(req_thinking_raw)
            if (_lvl in _thinking_mod.CANONICAL_THINKING_LEVELS
                    and _lvl != "default"):
                req_thinking = _lvl
        except Exception:
            req_thinking = ""
    if not brief:
        return None, "ERROR: task needs a question or brief in `content`."
    scope = tuple(item.get("evidence_scope") or ())
    req_profile = str(item.get("profile") or "").strip()
    session_id = str(item.get("session_id") or "").strip()
    scope_inferred = False
    if scope and role == "general":
        # Auto-mode delegation plans infer scopes from file names mentioned in
        # the goal; those are advisory partitions for display/telemetry, not an
        # explicit caller-declared disjoint scope. Explicit parallel scopes
        # remain strictly enforced.
        plan = getattr(cfg, "_delegation_plan", None)
        if getattr(plan, "_evidence_scope_inferred", False):
            for worker in list(getattr(plan, "workers", ()) or ()):
                try:
                    w_role = str(getattr(worker, "role", "") or "").lower()
                    w_scope = tuple(getattr(worker, "evidence_scope", ()) or ())
                except Exception:
                    continue
                if w_role == "general" and w_scope == scope:
                    scope_inferred = True
                    break

    # 1. Authority validation via delegation_plan.derive_child_policy()
    try:
        narrowed_policy = delegation_plan.derive_child_policy(
            parent_policy, cfg, role,
            evidence_scope=() if scope_inferred else scope,
        )
    except (PermissionError, ValueError) as exc:
        return None, f"ERROR: {exc}"

    if role == "general":
        pol_mode = str(getattr(narrowed_policy, "mode", "") or "").strip().lower()
        if pol_mode in ("plan", "read_only", "readonly"):
            return None, (
                f"ERROR: Coding subagents (`general`) are denied in "
                f"read-only/plan mode ({pol_mode!r})."
            )
        if str(getattr(narrowed_policy, "sandbox_mode", "") or "").lower() == "read-only":
            return None, "ERROR: Coding subagents (`general`) are denied in read-only sandbox."
        if parent_policy is not None:
            try:
                sub_dec = parent_policy.evaluate(
                    policy_mod.PolicyRequest("subagent", brief[:120], is_subagent=True)
                )
                if sub_dec is not None and sub_dec.decision == "deny":
                    return None, f"ERROR: denied by policy ({sub_dec.matched_rule}): {sub_dec.reason}"
            except Exception as exc:
                return None, f"ERROR: denied by policy: {exc}"
    else:
        if bool(getattr(cfg, "safe_mode", False)):
            return None, "ERROR: `task` is disabled in safe_mode."
        if not getattr(cfg, "allow_subagents", False) and not getattr(cfg, "fork_subagents", True):
            return None, (
                "ERROR: `task` is disabled (config fork_subagents = false). "
                "Research the question yourself with `read`/`grep`/`callers`."
            )
        if parent_policy is not None:
            # Read-only explore/verifier helpers are allowed even when parent
            # is in `plan` mode; only explicit managed-policy denials block them.
            try:
                sub_dec = parent_policy.evaluate(
                    policy_mod.PolicyRequest("subagent", brief[:120], is_subagent=True)
                )
                if (
                    sub_dec is not None
                    and sub_dec.decision == "deny"
                    and str(getattr(sub_dec, "matched_rule", "")).startswith("managed_policy")
                ):
                    return None, f"ERROR: denied by policy ({sub_dec.matched_rule}): {sub_dec.reason}"
            except Exception:
                pass

    # 2. Cross-project session_id check & bounded history reload (W085)
    history_text, sess_err = _validate_and_load_child_session(root, session_id)
    if sess_err:
        return None, sess_err

    # 3. Profile resolution & hosted isolation (A2)
    local_only = bool(getattr(cfg, "local_only", False))
    avail = getattr(cfg, "_available_profiles", None)

    parent_prof, parent_issues = delegation_plan.resolve_profile_ref(
        cfg, "", available_profiles=avail,
    )
    # WP-9618 Repair 1: never synthesize a parent ProfileResolution that
    # ignores policy issues/denials from resolve_profile_ref. A policy denial
    # (hybrid consent missing, spend cap, custom rule, ...) blocks BEFORE any
    # child is planned or spawned -- not after it was already allowed through.
    if parent_prof is None and parent_issues:
        msg = "; ".join(i.message for i in parent_issues) \
            or "model policy denied delegation"
        return None, f"ERROR: {msg}"
    blocking_parent = [i for i in parent_issues if i.blocking]
    if blocking_parent:
        msg = "; ".join(i.message for i in blocking_parent)
        return None, f"ERROR: {msg}"
    if parent_prof is None:
        parent_prof = delegation_plan.ProfileResolution(
            requested_ref="",
            profile_name=str(getattr(cfg, "active_profile", "") or "default"),
            model_id=str(getattr(cfg, "model", "") or ""),
            base_url=str(getattr(cfg, "base_url", "") or ""),
            provider=str(getattr(cfg, "provider", "") or ""),
            is_hosted=delegation_plan.profile_endpoint_is_hosted(cfg, ""),
            arch_family="",
        )
    # Effective hosted authority: local_only always blocks; a parent running
    # an explicitly selected/active hosted profile may explicitly delegate to
    # hosted profiles without auto_route_allow_hosted, while a local parent
    # still requires the opt-in (Invariants 2 & 5).
    allow_hosted = delegation_plan.hosted_delegation_allowed(
        cfg, local_only=local_only, parent_res=parent_prof)

    eff_profile = req_profile
    if not eff_profile:
        if role == "verifier":
            roles_map = getattr(cfg, "roles", None) or {}
            cfg_ver = str(roles_map.get("verifier") or "").strip() if isinstance(roles_map, dict) else ""
            if cfg_ver:
                eff_profile = roles.prefer_second_opinion_profile(cfg, "verifier", cfg_ver)
        elif role == "explore":
            scout_prof = str(getattr(cfg, "scout_profile", "") or "").strip()
            if scout_prof and scout_prof != str(getattr(cfg, "active_profile", "") or "").strip():
                eff_profile = scout_prof

    if eff_profile:
        prof_res, prof_issues = delegation_plan.resolve_profile_ref(
            cfg, eff_profile, available_profiles=avail,
        )
        blocking = [i for i in prof_issues if i.blocking]
        if prof_res is None or blocking:
            msg = "; ".join(i.message for i in blocking) or f"unavailable profile '{eff_profile}'"
            return None, f"ERROR: {msg}"
        if prof_res.is_hosted and not allow_hosted:
            return None, (
                f"ERROR: hosted delegation to '{prof_res.profile_name}' ({prof_res.model_id}) "
                "is refused because auto_route_allow_hosted is false or local_only is active."
            )
        # Canonicalize the effective profile (aliases / provider/model / #variant
        # / :thinking resolved above) so downstream derive_config/scheduler specs
        # never receive an unresolvable spelling.
        if prof_res.profile_name:
            eff_profile = prof_res.profile_name
            if prof_res.thinking_effort:
                eff_profile = (f"{prof_res.profile_name}:"
                               f"{prof_res.thinking_effort}")
        cfg_ep = str(getattr(cfg, "base_url", "") or "").rstrip("/")
        cfg_model = str(getattr(cfg, "model", "") or "")
        client_cfg = getattr(client, "cfg", None) if client is not None else None
        cli_ep = str(getattr(client_cfg, "base_url", "") or "").rstrip("/") if client_cfg is not None else cfg_ep
        cli_model = str(getattr(client_cfg, "model", "") or "") if client_cfg is not None else cfg_model
        prof_ep = str(prof_res.base_url or "").rstrip("/")
        prof_model = str(prof_res.model_id or "")
        client_matches_prof = (
            client is not None
            and (not prof_ep or prof_ep == cli_ep)
            and (not prof_model or prof_model == cli_model)
        )
        cfg_matches_prof = (
            (not prof_ep or prof_ep == cfg_ep)
            and (not prof_model or prof_model == cfg_model)
        )
        same_as_parent = (
            parent_prof.profile_name
            and prof_res.profile_name == parent_prof.profile_name
            and not prof_res.thinking_effort
            and not req_thinking
            and client_matches_prof
            and cfg_matches_prof
        )
        if same_as_parent:
            item_client = client
            item_base_cfg = cfg
            needs_client = False
            cli_err = _verify_profile_client(
                item_client,
                prof_res.model_id,
                prof_res.profile_name,
                is_hosted=prof_res.is_hosted,
                probe_new=False,
            )
            if cli_err:
                return None, cli_err
        else:
            derived = roles.derive_config(cfg, prof_res.profile_name)
            if derived is None:
                return None, f"ERROR: could not derive config for profile '{prof_res.profile_name}'."
            if req_profile:
                # Explicit task(profile=...) pins its configured model: cheap
                # helper routing must never silently replace it.
                try:
                    derived._explicit_task_profile = req_profile
                except Exception:
                    pass
            if prof_res.thinking_effort:
                try:
                    from ..config.profile_alias import (
                        apply_profile_effort_alias,
                    )
                    apply_profile_effort_alias(
                        derived, prof_res.thinking_effort,
                        source=(f"subagent profile alias "
                                f"'{eff_profile}'"))
                except Exception:
                    derived.thinking_level = prof_res.thinking_effort
                    derived.reasoning_effort = prof_res.thinking_effort
                    derived.disable_thinking = (
                        prof_res.thinking_effort == "off")
            # Rank 1->4 contract: do NOT construct or probe/warmup child models
            # before SubagentScheduler suspends and unloads the parent model.
            item_client = None
            item_base_cfg = derived
            needs_client = True
    else:
        cfg_ep = str(getattr(cfg, "base_url", "") or "").rstrip("/")
        cfg_model = str(getattr(cfg, "model", "") or "")
        client_cfg = getattr(client, "cfg", None) if client is not None else None
        cli_ep = str(getattr(client_cfg, "base_url", "") or "").rstrip("/") if client_cfg is not None else cfg_ep
        cli_model = str(getattr(client_cfg, "model", "") or "") if client_cfg is not None else cfg_model
        prof_ep = str(parent_prof.base_url or "").rstrip("/")
        prof_model = str(parent_prof.model_id or "")
        cfg_differs = bool(
            (prof_ep and prof_ep != cfg_ep)
            or (prof_model and prof_model != cfg_model)
        )
        client_matches_prof = bool(
            client is not None
            and client_cfg is not None
            and (not prof_ep or prof_ep == cli_ep)
            and (not prof_model or prof_model == cli_model)
        )
        if cfg_differs or (client is not None and client_cfg is not None and not client_matches_prof):
            # WP-9618 Repair 2: policy redirected the empty-profile target to a
            # different route than the parent cfg/client (e.g. hosted-active +
            # local profile under hybrid local-first or fixed_model pin). Never
            # assign the hosted parent client/base_cfg -- derive the resolved
            # target config and only reuse client when it already targets that
            # exact resolved endpoint/model.
            if parent_prof.is_hosted and local_only:
                return None, (
                    f"ERROR: hosted delegation to '{parent_prof.profile_name}' "
                    "is refused because local_only is active."
                )
            derived = None
            if parent_prof.profile_name and parent_prof.profile_name in (
                getattr(cfg, "profiles", None) or {}
            ):
                derived = roles.derive_config(cfg, parent_prof.profile_name)
            if derived is None:
                from .. import model_policy as _mp
                pol_res = _mp.resolve_cfg_route(cfg, profile_ref="")
                if pol_res.configured and pol_res.route is not None:
                    derived = _mp.apply_route_to_cfg(
                        cfg, pol_res.route,
                        selected_profile=pol_res.selected_profile)
            if derived is None:
                return None, (
                    f"ERROR: could not derive config for policy-resolved "
                    f"profile '{parent_prof.profile_name}'."
                )
            prof_res = parent_prof
            eff_profile = parent_prof.profile_name or eff_profile
            item_base_cfg = derived
            if client_matches_prof:
                cli_err = _verify_profile_client(
                    client,
                    parent_prof.model_id,
                    parent_prof.profile_name,
                    is_hosted=parent_prof.is_hosted,
                    probe_new=False,
                )
                if cli_err:
                    return None, cli_err
                item_client = client
                needs_client = False
            else:
                item_client = None
                needs_client = True
        else:
            if client is None:
                return None, "ERROR: task needs a model client."
            if parent_prof.is_hosted and local_only:
                return None, (
                    f"ERROR: hosted delegation to '{parent_prof.profile_name}' "
                    "is refused because local_only is active."
                )
            cli_err = _verify_profile_client(
                client,
                parent_prof.model_id or getattr(cfg, "model", ""),
                parent_prof.profile_name,
                is_hosted=parent_prof.is_hosted,
                probe_new=False,
            )
            if cli_err:
                return None, cli_err
            prof_res = parent_prof
            item_client = client
            item_base_cfg = cfg
            needs_client = False

    # Explicit task(thinking_level=...) wins over any profile alias effort.
    # Never mutate the live parent cfg: clone when the target base cfg is the
    # shared parent config.
    if req_thinking:
        if item_base_cfg is None:
            item_base_cfg = cfg
        if item_base_cfg is cfg:
            try:
                from .. import session_ctx as _session_ctx
                item_base_cfg = _session_ctx.clone_config(cfg)
            except Exception:
                item_base_cfg = copy.copy(cfg)
        try:
            from ..llm import thinking_wire as _tw
            _clamped = _tw.resolve_requested_thinking_level(
                item_base_cfg, thinking_level=req_thinking)
            if _clamped and _clamped != "default":
                req_thinking = _clamped
        except Exception:
            pass
        try:
            from ..config.profile_alias import apply_profile_effort_alias
            apply_profile_effort_alias(
                item_base_cfg, req_thinking,
                source=f"task thinking_level={req_thinking_raw}")
        except Exception:
            try:
                item_base_cfg.thinking_level = req_thinking
                item_base_cfg.reasoning_effort = req_thinking
                item_base_cfg.disable_thinking = (req_thinking == "off")
            except Exception:
                pass
        # A client reused from the parent carries the parent cfg; force a
        # derived child client so the explicit thinking level reaches the wire.
        if item_client is not None and item_client is client:
            item_client = None
            needs_client = True

    independent = (
        delegation_plan.is_independent_verification(parent_prof, prof_res)
        if role == "verifier" else False
    )
    thinking_fields = _thinking_fields_for(
        item_base_cfg if item_base_cfg is not None else cfg)

    return {
        "role": role,
        "brief": brief,
        "evidence_scope": scope,
        "evidence_scope_inferred": bool(scope_inferred),
        "profile_ref": req_profile,
        "effective_profile": eff_profile,
        "profile": prof_res,
        "parent_profile": parent_prof,
        "client": item_client,
        "parent_client": client,
        "needs_client": needs_client,
        "base_cfg": item_base_cfg,
        "thinking_level": thinking_fields["thinking_level"],
        "thinking_effective": thinking_fields["thinking_effective"],
        "narrowed_policy": narrowed_policy,
        "session_id": session_id,
        "is_followup": bool(session_id),
        "history_text": history_text,
        "independent_verification": independent,
    }, ""


def _resolve_and_verify_child_client(
    prepared: dict,
    *,
    parent_client=None,
    existing_client=None,
    already_verified: bool = False,
) -> tuple[object, str]:
    """Create and/or probe a deferred child client inside the worker/scheduler slot."""
    item_client = prepared.get("client")
    if item_client is not None:
        return item_client, ""

    prof_res = prepared["profile"]
    if existing_client is not None and existing_client is not parent_client:
        if not already_verified:
            cli_err = _verify_profile_client(
                existing_client,
                prof_res.model_id,
                prof_res.profile_name,
                is_hosted=prof_res.is_hosted,
                probe_new=True,
            )
            if cli_err:
                return None, cli_err
        return existing_client, ""

    if prepared.get("needs_client"):
        try:
            new_client = _create_profile_client(
                prepared["base_cfg"], parent_client=parent_client,
            )
        except Exception as exc:
            return None, (
                f"ERROR: failed to initialize client for profile "
                f"'{prof_res.profile_name}': {type(exc).__name__}: {exc}"
            )
        cli_err = _verify_profile_client(
            new_client,
            prof_res.model_id,
            prof_res.profile_name,
            is_hosted=prof_res.is_hosted,
            probe_new=True,
        )
        if cli_err:
            return None, cli_err
        return new_client, ""

    return None, "missing model client"


def _run_prepared_child(
    prepared: dict,
    *,
    parent_cfg,
    child_root: Path | None,
    child_idx,
    persist_root: Path | None = None,
    child_session_id: str = "",
    parent_agent=None,
    parent_bus=None,
    ws=None,
    cancel_event=None,
    run_id: str = "",
    parent_session_id: str = "",
    worktree_branch: str = "",
    emit_lifecycle: bool = True,
    child_event_id: str = "",
    inherited_workspace_write: bool = False,
    inherited_workspace_shell: bool = False,
    timeout_source_cfg: Any = None,
) -> dict:
    """Execute one pre-validated child item using interleaved or two_phase."""
    import uuid as _uuid
    from .. import subagent
    from ..agent import Agent
    from ..explain import EXPLAIN_GATHER_BASE

    role = prepared["role"]
    brief = prepared["brief"]
    prof_res = prepared["profile"]
    parent_prof = prepared["parent_profile"]
    item_client = prepared["client"]
    item_base_cfg = prepared["base_cfg"]
    narrowed_policy = prepared["narrowed_policy"]
    history_text = prepared["history_text"]
    independent = bool(prepared["independent_verification"])
    sid = child_session_id or prepared["session_id"] or f"ses_{_uuid.uuid4().hex[:12]}"
    # Canonical lifecycle/billing child key: the scheduler's stable spec id
    # when present, otherwise the child session id. subagent_step,
    # subagent_finished and BillingLedger.by_child all use this same key.
    event_cid = str(child_event_id or "").strip() or sid
    thinking_fields = {
        "thinking_level": str(
            prepared.get("thinking_level") or "default"),
        "thinking_effective": str(
            prepared.get("thinking_effective")
            or prepared.get("thinking_level") or "default"),
    }

    if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
        return {
            "ok": False,
            "role": role,
            "session_id": sid,
            "profile": prof_res.profile_name,
            "model": prof_res.model_id,
            "thinking_level": thinking_fields["thinking_level"],
            "thinking_effective": thinking_fields["thinking_effective"],
            "digest": "",
            "error": "cancelled",
            "spans": [],
            "files_touched": [],
            "worktree_branch": worktree_branch,
            "independent_verification": False,
            "cross_family": False,
        }

    # WP-9306 §3: per-child admission against the root economy child budget,
    # enforced BEFORE the child is spawned (opt-in; inert without
    # cfg._economy_execution_state; a refusal never consumes budget).
    _eco_child, _child_ok = economy_child_gate(parent_cfg)
    if not _child_ok:
        return {
            "ok": False,
            "role": role,
            "session_id": sid,
            "profile": prof_res.profile_name,
            "model": prof_res.model_id,
            "thinking_level": thinking_fields["thinking_level"],
            "thinking_effective": thinking_fields["thinking_effective"],
            "digest": "",
            "error": "economy execution bound reached: the child budget for "
                     "this root task is exhausted",
            "spans": [],
            "files_touched": [],
            "worktree_branch": worktree_branch,
            "independent_verification": False,
            "cross_family": False,
        }

    if item_client is None and prepared.get("needs_client"):
        item_client, cli_err = _resolve_and_verify_child_client(
            prepared, parent_client=prepared.get("parent_client"),
        )
        if cli_err or item_client is None:
            return {
                "ok": False,
                "role": role,
                "session_id": sid,
                "profile": prof_res.profile_name,
                "model": prof_res.model_id,
                "thinking_level": thinking_fields["thinking_level"],
                "thinking_effective": thinking_fields["thinking_effective"],
                "digest": "",
                "error": cli_err or "missing model client",
                "spans": [],
                "files_touched": [],
                "worktree_branch": worktree_branch,
                "independent_verification": False,
                "cross_family": False,
            }

    if item_client is None:
        return {
            "ok": False,
            "role": role,
            "session_id": sid,
            "profile": prof_res.profile_name,
            "model": prof_res.model_id,
            "thinking_level": thinking_fields["thinking_level"],
            "thinking_effective": thinking_fields["thinking_effective"],
            "digest": "",
            "error": "missing model client",
            "spans": [],
            "files_touched": [],
            "worktree_branch": worktree_branch,
            "independent_verification": False,
            "cross_family": False,
        }

    child_cfg = _build_child_cfg(
        item_base_cfg,
        role,
        narrowed_policy,
        history_text,
        root=child_root,
        parent_cfg=parent_cfg,
        inherited_workspace_write=inherited_workspace_write,
        inherited_workspace_shell=inherited_workspace_shell,
    )
    if timeout_source_cfg is not None:
        try:
            child_cfg._subagent_timeout_source = timeout_source_cfg
        except Exception:
            pass
    thinking_fields = _thinking_fields_for(child_cfg)
    try:
        child_cfg._action_role = str(role or "subagent")
        child_cfg._action_child_id = str(event_cid)
        child_cfg._child_task_id = str(event_cid)
        child_cfg._action_source = "subagent"
        child_cfg._action_source_override = ""
        child_cfg._subagent_role = str(role or "subagent")
        try:
            from .. import session_ctx as _session_ctx
            _session_ctx.apply_usage_lineage(
                child_cfg,
                child_id=str(event_cid),
                role=str(role or "subagent"),
                actor=str(role or "subagent"),
                site="subagent",
                session_id=str(sid),
            )
        except Exception:
            pass
        _ctx_parent = _action_parent_override()
        _parent_action = (
            _ctx_parent if _ctx_parent is not None
            else getattr(parent_cfg, "_action_parent_action_id", None))
        if _parent_action is not None:
            child_cfg._action_parent_action_id = _parent_action
    except Exception:
        pass
    use_interleaved = _child_uses_interleaved(child_cfg, item_client)
    t0 = time.monotonic()
    event_run_id = _child_event_run_id(parent_cfg, run_id, event_cid)
    usage_before = _usage_snapshot(item_client)

    if emit_lifecycle:
        _emit_subagent_event(
            child_root, parent_cfg, "subagent_start",
            parent_bus=parent_bus,
            parent_agent=parent_agent,
            run_id=event_run_id,
            parent_session_id=parent_session_id,
            child_id=event_cid,
            role=role,
            brief=brief[:200],
            profile=prof_res.profile_name,
            model=prof_res.model_id,
            thinking_level=thinking_fields["thinking_level"],
            thinking_effective=thinking_fields["thinking_effective"],
            is_hosted=bool(prof_res.is_hosted),
            evidence_scope=list(prepared["evidence_scope"]),
            status="running",
        )

    ok = False
    digest = ""
    error = ""
    spans: list = []
    files_touched: list[str] = []
    steps_summary = ""
    prev_site = getattr(item_client, "site", "")
    step_counter = [0]

    def _emit_step(action_name: str, summary_text: str, *, status: str = "running") -> None:
        step_counter[0] += 1
        usage = _usage_delta(usage_before, _usage_snapshot(item_client))
        tok_in = int(usage.get("tokens_in") or 0)
        tok_out = int(usage.get("tokens_out") or 0)
        cost_usd = float(usage.get("cost_usd") or 0.0)
        _emit_subagent_event(
            child_root, parent_cfg, "subagent_step",
            parent_bus=parent_bus,
            parent_agent=parent_agent,
            run_id=event_run_id,
            parent_session_id=parent_session_id,
            child_id=event_cid,
            step_index=step_counter[0],
            action=str(action_name or "step")[:60],
            summary=str(summary_text or "")[:200],
            status=status,
            tokens_in=tok_in,
            tokens_out=tok_out,
            cost_usd=cost_usd,
        )

    def _emit_steps_log(agent_obj) -> None:
        for entry in list(getattr(agent_obj, "steps_log", None) or []):
            text = str(entry or "").strip()
            if not text:
                continue
            parts = text.split(None, 1)
            _emit_step(parts[0], text)

    def _run_in_root(eff_root: Path | None, eff_idx) -> None:
        nonlocal ok, digest, error, spans, files_touched, steps_summary
        if eff_root is not None:
            child_cfg._root = str(eff_root)
        child_agent = Agent(eff_idx, item_client, child_cfg)
        if use_interleaved:
            from .. import interleaved as interleaved_mod
            apply_flag = (role == "general") and bool(getattr(child_cfg, "allow_write", False))

            def _on_iv_event(kind: str, fields: dict) -> None:
                if kind == "tool_call":
                    tool_name = str(fields.get("tool") or fields.get("name") or "tool")
                    arg_preview = str(fields.get("path") or fields.get("command")
                                      or fields.get("query") or fields.get("summary") or "")
                    summary = f"{tool_name} {arg_preview}".strip() if arg_preview else tool_name
                    _emit_step(tool_name, summary)
                elif kind == "finish":
                    _emit_step("finish", str(fields.get("summary") or "finish")[:160], status="running")

            res = interleaved_mod.run_interleaved(
                child_agent,
                brief,
                apply=apply_flag,
                checkpoint=False,
                cancel_event=cancel_event,
                on_event=_on_iv_event,
            )
            ok = bool(getattr(res, "ok", False))
            digest = str(getattr(res, "summary", "") or "").strip()
            error = str(getattr(res, "error", "") or "").strip()
            files_touched = list(getattr(res, "changed_files", None) or [])
            if not ok and not error:
                error = f"interleaved child stopped ({getattr(res, 'stop_reason', 'failed')})"
            return

        if role == "general":
            from .. import loop as loop_mod
            apply_flag = bool(getattr(child_cfg, "allow_write", False))
            tr = loop_mod.run_task(
                eff_root or Path("."),
                child_cfg,
                item_client,
                child_agent,
                eff_idx,
                brief,
                apply=apply_flag,
            )
            _emit_steps_log(child_agent)
            digest = str(getattr(tr, "reply", "") or "").strip()
            files_touched = list(getattr(tr, "changed", None) or [])
            tr_ok = getattr(tr, "ok", True)
            ok = (tr_ok is not False) and not digest.startswith("ERROR")
            if not ok:
                term_err = str(getattr(tr, "terminal_error", "") or "").strip()
                bud_reason = str(getattr(tr, "budget_reason", "") or "").strip()
                if digest.startswith("ERROR"):
                    error = digest
                elif term_err:
                    error = term_err
                elif str(getattr(tr, "stop_reason", "") or "") in (
                        "max_task_seconds", "progress_timeout"):
                    error = bud_reason or str(getattr(tr, "stop_reason", ""))
                else:
                    error = "general subagent failed"
            return

        # two_phase explore / verifier
        seed: list[dict] = []
        if (
            parent_agent is not None
            and not history_text
            and not prepared["profile_ref"]
            and prof_res.profile_name == parent_prof.profile_name
            and subagent._shared_prefix_eligible(parent_cfg)
        ):
            parent_msgs = getattr(parent_agent, "_messages", None) or []
            if (
                len(parent_msgs) >= 2
                and parent_msgs[0].get("role") == "system"
                and parent_msgs[1].get("role") == "user"
            ):
                seed = [dict(m) for m in parent_msgs[:2]]
        try:
            gathered = child_agent.gather(
                brief,
                verbose=False,
                base=EXPLAIN_GATHER_BASE + "\n\n" + subagent.SUBAGENT_BASE_NOTE,
                prefix_messages=seed or None,
            )
            _emit_steps_log(child_agent)
            raw_digest = child_agent.answer(
                brief,
                gathered,
                system=subagent.DIGEST_SYSTEM,
                include_edit_format=False,
                stream=False,
                max_tokens=700,
            )
            _emit_step("answer", str(raw_digest or "")[:160])
        finally:
            try:
                del child_agent._messages[len(seed):]
            except (AttributeError, TypeError):
                pass
        digest = str(raw_digest or "").strip()
        steps_summary = "; ".join(getattr(child_agent, "steps_log", [])[:6]) or "no steps"
        if parent_agent is not None and hasattr(parent_agent, "absorb_subagent_evidence"):
            try:
                with _PARENT_EVIDENCE_LOCK:
                    spans = parent_agent.absorb_subagent_evidence(child_agent)
            except Exception:
                spans = []
        else:
            spans = [
                s for s in getattr(getattr(child_agent, "evidence", None), "spans", [])
                if subagent._in_scope(getattr(s, "file", ""), prepared["evidence_scope"])
            ]
        ok = True

    proxy_ledger = None
    _ledger_ctx = None
    try:
        from .. import billing as _billing
        _attribution = _billing.use_child_attribution(
            child_id=event_cid, role=str(role or "subagent"))
        try:
            proxy_ledger = _billing.current_ledger(parent_cfg)
            if proxy_ledger is None and item_client is not None:
                proxy_ledger = _billing.current_ledger(
                    getattr(item_client, "cfg", None))
        except Exception:
            proxy_ledger = None
        if proxy_ledger is not None:
            _ledger_ctx = _billing.use_ledger(proxy_ledger, None)
    except Exception:
        _billing = None
        _attribution = None
    _explicit_lock_prev = ""
    _explicit_lock_set = False
    try:
        if _ledger_ctx is not None:
            _ledger_ctx.__enter__()
        if _attribution is not None:
            _attribution.__enter__()
        try:
            item_client.site = "subagent"
        except Exception:
            pass
        try:
            _req_local = getattr(item_client, "_request_local", None)
            if _req_local is not None:
                _explicit_lock_prev = str(
                    getattr(_req_local, "explicit_profile_lock", "") or "")
                _req_local.explicit_profile_lock = str(
                    prepared.get("profile_ref") or "")
                _explicit_lock_set = True
        except Exception:
            pass
        if (
            role in ("explore", "verifier")
            and ws is not None
            and not ws.apply
            and ws.has_changes()
        ):
            with ws.exec_root() as mirror_root:
                _run_in_root(mirror_root, _MirrorIndex(mirror_root, child_idx))
        else:
            _run_in_root(child_root, child_idx)
    except Exception as exc:
        ok = False
        error = f"helper agent failed ({type(exc).__name__}: {str(exc)[:160]})."
    finally:
        try:
            item_client.site = prev_site
        except Exception:
            pass
        if _explicit_lock_set:
            try:
                item_client._request_local.explicit_profile_lock = \
                    _explicit_lock_prev
            except Exception:
                pass
        if _attribution is not None:
            try:
                _attribution.__exit__(None, None, None)
            except Exception:
                pass
        if _ledger_ctx is not None:
            try:
                _ledger_ctx.__exit__(None, None, None)
            except Exception:
                pass

    if not ok:
        independent = False

    if ok and len(digest) > subagent.DIGEST_MAX_CHARS:
        digest = digest[:subagent.DIGEST_MAX_CHARS].rsplit("\n", 1)[0] + "\n[digest clipped]"

    child_usage = _usage_delta(usage_before, _usage_snapshot(item_client))
    if proxy_ledger is not None:
        try:
            led_usage = proxy_ledger.usage_for_child(
                event_cid,
                root_task_id=str(getattr(proxy_ledger, "root_task_id", "") or ""))
            if led_usage.get("matched") and (
                int(led_usage.get("tokens_in") or 0)
                or int(led_usage.get("tokens_out") or 0)
                or float(led_usage.get("cost_usd") or 0.0)
            ):
                child_usage = {
                    "tokens_in": int(led_usage.get("tokens_in") or 0),
                    "tokens_out": int(led_usage.get("tokens_out") or 0),
                    "cost_usd": float(led_usage.get("cost_usd") or 0.0),
                }
        except Exception:
            pass

    session_store_root = persist_root or child_root
    child_status = "done" if ok else ("stopped" if error == "cancelled" else "failed")
    _persist_child_session_turns(
        session_store_root,
        parent_cfg,
        session_id=sid,
        is_followup=prepared["is_followup"],
        role=role,
        profile_name=prof_res.profile_name,
        model_id=prof_res.model_id,
        parent_session_id=parent_session_id,
        brief=brief,
        reply=digest or error,
        evidence_scope=prepared.get("evidence_scope") or (),
        status=child_status,
        tokens_in=int(child_usage.get("tokens_in") or 0),
        tokens_out=int(child_usage.get("tokens_out") or 0),
        cost_usd=float(child_usage.get("cost_usd") or 0.0),
    )

    if emit_lifecycle:
        _emit_subagent_event(
            child_root, parent_cfg, "subagent_finished",
            parent_bus=parent_bus,
            parent_agent=parent_agent,
            run_id=event_run_id,
            parent_session_id=parent_session_id,
            child_id=event_cid,
            role=role,
            profile=prof_res.profile_name,
            model=prof_res.model_id,
            thinking_level=thinking_fields["thinking_level"],
            thinking_effective=thinking_fields["thinking_effective"],
            is_hosted=bool(prof_res.is_hosted),
            ok=ok,
            status=("done" if ok else ("cancelled" if error == "cancelled" else "failed")),
            files_touched=files_touched,
            duration_s=round(time.monotonic() - t0, 3),
            worktree_branch=worktree_branch,
            cross_family=independent,
            independent_verification=independent,
            error=error,
            digest_preview=(digest or error)[:240],
            tokens_in=int(child_usage.get("tokens_in") or 0),
            tokens_out=int(child_usage.get("tokens_out") or 0),
            cost_usd=float(child_usage.get("cost_usd") or 0.0),
        )

    return {
        "ok": ok,
        "role": role,
        "session_id": sid,
        "child_id": event_cid,
        "profile": prof_res.profile_name,
        "model": prof_res.model_id,
        "thinking_level": thinking_fields["thinking_level"],
        "thinking_effective": thinking_fields["thinking_effective"],
        "digest": digest,
        "error": error,
        "spans": spans,
        "steps_summary": steps_summary,
        "files_touched": files_touched,
        "worktree_branch": worktree_branch,
        "independent_verification": independent,
        "cross_family": independent,
        "tokens_in": int(child_usage.get("tokens_in") or 0),
        "tokens_out": int(child_usage.get("tokens_out") or 0),
        "cost_usd": float(child_usage.get("cost_usd") or 0.0),
    }


def make_subagent_client_factory(
    prepared_list: list[dict],
    *,
    parent_client=None,
    verified_client_ids: set[int] | None = None,
):
    """Build ``client_factory(child_cfg, spec)`` for ``SubagentScheduler``.

    Runs inside ``SubagentScheduler._run_local_batch`` only AFTER the parent
    lease is suspended, the parent model is unloaded, and the child GPU lease
    is acquired (Rank 1->4).
    """
    lock = threading.Lock()

    def _find_prepared(spec) -> dict | None:
        spec_prof = str(getattr(spec, "profile", "") or "").strip()
        spec_role = str(getattr(spec, "role", "") or "").strip().lower()
        spec_brief = str(getattr(spec, "brief", "") or "")
        for item in prepared_list:
            eff = str(item.get("effective_profile") or item.get("profile_ref") or "").strip()
            prof_name = str(getattr(item.get("profile"), "profile_name", "") or "").strip()
            if (
                item.get("role") == spec_role
                and item.get("brief") == spec_brief
                and spec_prof in (item.get("profile_ref", ""), eff, prof_name)
            ):
                return item
        for item in prepared_list:
            eff = str(item.get("effective_profile") or item.get("profile_ref") or "").strip()
            prof_name = str(getattr(item.get("profile"), "profile_name", "") or "").strip()
            if spec_prof and spec_prof in (item.get("profile_ref", ""), eff, prof_name):
                return item
        return None

    def _factory(child_cfg, spec):
        prep = _find_prepared(spec)
        if prep is not None:
            eff_cfg = prep["base_cfg"]
            prof_res = prep["profile"]
            exp_model = prof_res.model_id
            prof_name = prof_res.profile_name
            is_hosted = bool(prof_res.is_hosted)
            p_cli = prep.get("parent_client", parent_client)
        else:
            eff_cfg = child_cfg
            exp_model = str(getattr(child_cfg, "model", "") or "")
            prof_name = str(getattr(spec, "profile", "") or getattr(child_cfg, "active_profile", "") or "")
            is_hosted = False
            p_cli = parent_client
        item_client = _create_profile_client(eff_cfg, parent_client=p_cli)
        cli_err = _verify_profile_client(
            item_client,
            exp_model,
            prof_name,
            is_hosted=is_hosted,
            probe_new=True,
        )
        if cli_err:
            raise RuntimeError(cli_err)
        if verified_client_ids is not None:
            with lock:
                verified_client_ids.add(id(item_client))
        return item_client

    return _factory


def make_subagent_runner(
    prepared_list: list[dict],
    *,
    parent_cfg,
    parent_client,
    parent_root: Path | None = None,
    parent_agent=None,
    parent_bus=None,
    ws=None,
    cancel_event=None,
    run_id: str = "",
    outcomes_meta: dict[str, dict] | None = None,
    verified_client_ids: set[int] | None = None,
    parent_lease_active: bool = False,
):
    """Build a ``runner(child_ctx, spec) -> SubagentOutcome`` for ``run_parallel_subagents``."""
    from .. import subagent

    queue_lock = threading.Lock()
    remaining = list(prepared_list)

    def _take_prepared(spec) -> tuple[dict | None, str]:
        with queue_lock:
            for idx_item, item in enumerate(remaining):
                eff_prof = item.get("effective_profile") or item["profile_ref"]
                if (
                    item["role"] == spec.role
                    and item["brief"] == spec.brief
                    and spec.profile in (item["profile_ref"], eff_prof)
                    and item["evidence_scope"] == spec.evidence_scope
                ):
                    return remaining.pop(idx_item), ""
        # Fallback: prepare dynamically (e.g. if workflow_dag constructs specs directly)
        root = getattr(parent_cfg, "_root", None)
        root_path = Path(root).resolve() if root else None
        parent_policy = getattr(parent_cfg, "policy", None)
        return _prepare_child_plan_item(
            None,
            parent_cfg,
            parent_client,
            {
                "role": spec.role,
                "content": spec.brief,
                "profile": spec.profile,
                "thinking_level": str(
                    getattr(spec, "thinking_level", "") or ""),
                "evidence_scope": spec.evidence_scope,
                "session_id": "",
            },
            parent_policy=parent_policy,
            root=root_path,
        )

    def _runner(child_ctx, spec) -> "subagent.SubagentOutcome":
        prepared, err = _take_prepared(spec)
        if prepared is None or err:
            return subagent.SubagentOutcome(
                spec.role, child_ctx.session_id, False, "", [],
                error=err or "subagent preparation failed",
            )
        # Re-intersect child_ctx.policy (which may include worktree root + ScopedPolicyEngine)
        # with prepared["narrowed_policy"] so both root policy and evidence_scope apply.
        child_pol = getattr(child_ctx, "policy", None) or prepared["narrowed_policy"]
        eff_prepared = dict(prepared, narrowed_policy=child_pol)
        ctx_client = getattr(child_ctx, "client", None)
        with queue_lock:
            already_verified = (
                ctx_client is not None
                and verified_client_ids is not None
                and id(ctx_client) in verified_client_ids
            )
        scheduler_loaded = already_verified or (
            parent_lease_active
            and not eff_prepared["profile"].is_hosted
            and ctx_client is not None
            and ctx_client is not parent_client
        )
        if eff_prepared.get("client") is None and scheduler_loaded:
            resolved_client, cli_err = _resolve_and_verify_child_client(
                eff_prepared,
                parent_client=parent_client,
                existing_client=ctx_client,
                already_verified=already_verified,
            )
            if cli_err or resolved_client is None:
                return subagent.SubagentOutcome(
                    spec.role, child_ctx.session_id, False, "", [],
                    error=cli_err or "subagent client verification failed",
                )
            eff_prepared["client"] = resolved_client
            eff_prepared["needs_client"] = False
        child_root = getattr(child_ctx, "root", None)
        child_idx = getattr(child_ctx, "idx", None)
        if child_idx is None and child_root is not None:
            from ..index import Index
            child_idx = Index.load(child_root) or Index(child_root, [])
        # WP-9306 §3: concurrent fan-out admission against the root economy
        # bound, enforced BEFORE the child runs (opt-in; inert without
        # cfg._economy_execution_state). The slot is released when the child
        # finishes; queued children inherit the same root allowances.
        _fan_state, _fan_ok = economy_fan_out_gate(parent_cfg)
        if not _fan_ok:
            return subagent.SubagentOutcome(
                spec.role, child_ctx.session_id, False, "", [],
                error="economy execution bound reached: the concurrent "
                      "fan-out limit for this root task is exhausted",
            )
        try:
            res = _run_prepared_child(
                eff_prepared,
                parent_cfg=parent_cfg,
                child_root=child_root,
                child_idx=child_idx,
                persist_root=parent_root or child_root,
                child_session_id=eff_prepared["session_id"] or child_ctx.session_id,
                parent_agent=parent_agent,
                parent_bus=parent_bus,
                ws=ws,
                cancel_event=cancel_event or getattr(child_ctx, "cancel_event", None),
                run_id=run_id or str(getattr(parent_cfg, "_run_id", "") or ""),
                parent_session_id=str(getattr(child_ctx, "parent_session_id", "") or ""),
                emit_lifecycle=False,
                child_event_id=str(getattr(spec, "child_id", "") or ""),
                inherited_workspace_write=bool(
                    getattr(getattr(child_ctx, "cfg", None),
                            "_subagent_inherited_workspace_write", False)),
                inherited_workspace_shell=bool(
                    getattr(getattr(child_ctx, "cfg", None),
                            "_subagent_inherited_workspace_shell", False)),
                timeout_source_cfg=getattr(child_ctx, "cfg", None),
            )
            if outcomes_meta is not None:
                with queue_lock:
                    outcomes_meta[res["session_id"]] = res
            return subagent.SubagentOutcome(
                role=res["role"],
                session_id=res["session_id"],
                ok=res["ok"],
                digest=res["digest"],
                spans=res["spans"],
                worktree_branch=res["worktree_branch"],
                verifier_family=res["profile"] if res["role"] == "verifier" else "",
                cross_family=res["cross_family"],
                error=res["error"],
                child_id=str(getattr(spec, "child_id", "") or ""),
                thinking_level=str(res.get("thinking_level") or ""),
                thinking_effective=str(res.get("thinking_effective") or ""),
                cost_usd=float(res.get("cost_usd") or 0.0),
                tokens_used=int(res.get("tokens_in") or 0)
                + int(res.get("tokens_out") or 0),
            )
        finally:
            if _fan_state is not None:
                _fan_state.release_fan_out()

    return _runner


def _format_single_outcome(res: dict, *, parent_agent=None) -> str:
    if not res["ok"]:
        err = res["error"] or "subagent failed"
        return err if err.startswith("ERROR") else f"ERROR: {err}"
    role = res["role"]
    digest = res["digest"]
    sid = res["session_id"]
    prof = res["profile"]
    model = res["model"]
    thinking = _thinking_result_fragment(
        res.get("thinking_level"), res.get("thinking_effective"))
    if role == "explore":
        if not digest:
            return f"HELPER RESULT: the helper produced no answer ({res.get('steps_summary') or 'no steps'})."
        spans = res.get("spans") or []
        if spans and parent_agent is not None and hasattr(parent_agent, "append_subagent_evidence"):
            try:
                digest = parent_agent.append_subagent_evidence(digest, spans)
            except Exception:
                pass
        thinking_part = f"; {thinking}" if thinking else ""
        return (
            "HELPER RESULT (a read-only helper's digest; verify what you will "
            f"rely on):\n{digest}\n[session_id: {sid}; role: {role}; profile: {prof}; model: {model}{thinking_part}]"
        )
    if role == "verifier":
        indep = bool(res["independent_verification"])
        note = (
            "independent cross-family verification"
            if indep else
            "NOT independent verification (ran on parent/same-family model)"
        )
        thinking_part = f", {thinking}" if thinking else ""
        return (
            f"VERIFIER RESULT (role=verifier, profile={prof}, model={model}"
            f"{thinking_part}, "
            f"independent_verification={indep}, cross_family={bool(res['cross_family'])}, "
            f"session_id={sid}; {note}):\n{digest or '(no findings)'}"
        )
    # general
    extra = []
    if thinking:
        extra.append(thinking)
    if res.get("worktree_branch"):
        extra.append(f"worktree_branch={res['worktree_branch']}")
    if res.get("files_touched"):
        extra.append(f"files_touched={', '.join(res['files_touched'])}")
    extra_str = (", " + ", ".join(extra)) if extra else ""
    return (
        f"SUBAGENT RESULT (role=general, profile={prof}, model={model}, "
        f"session_id={sid}{extra_str}):\n{digest or '(completed)'}"
    )


def _format_batch_outcomes(outcomes, outcomes_meta: dict[str, dict]) -> str:
    lines: list[str] = []
    all_failed = bool(outcomes) and all(not o.ok for o in outcomes)
    if all_failed:
        lines.append("ERROR: all batched subagent tasks failed.")
    for idx_i, out in enumerate(outcomes, 1):
        meta = outcomes_meta.get(out.session_id, {})
        prof = meta.get("profile") or ""
        model = meta.get("model") or ""
        thinking = _thinking_result_fragment(
            meta.get("thinking_level") or getattr(out, "thinking_level", ""),
            meta.get("thinking_effective")
            or getattr(out, "thinking_effective", ""),
        )
        indep = bool(meta.get("independent_verification", False))
        status = "done" if out.ok else "failed"
        header = (
            f"[{idx_i}] role={out.role} session_id={out.session_id} status={status}"
            + (f" profile={prof}" if prof else "")
            + (f" model={model}" if model else "")
            + (f" {thinking}" if thinking else "")
            + (f" worktree_branch={out.worktree_branch}" if out.worktree_branch else "")
            + (f" independent_verification={indep}" if out.role == "verifier" else "")
        )
        body = out.digest if out.ok else (out.error or "failed")
        lines.append(f"{header}\n{body}")
    return "\n\n".join(lines)


def tool_task_dispatch(
    index,
    cfg,
    client,
    step_or_args,
    *,
    parent=None,
    ws=None,
) -> str:
    """Unified, backwards-compatible `task` tool entry point (two_phase + interleaved).

    Parses legacy single-string ``content`` and extended ``role`` / ``profile`` /
    ``evidence_scope`` / ``tasks`` / ``session_id`` via ``schema.normalize_task_step_args``.
    """
    import json as _json
    from .. import session_ctx, subagent
    from . import schema as schema_mod

    if isinstance(step_or_args, str):
        raw_step = {"content": step_or_args}
    elif isinstance(step_or_args, dict):
        raw_step = dict(step_or_args)
    else:
        return "ERROR: task arguments must be an object."

    if not raw_step.get("content") and not raw_step.get("brief") and raw_step.get("question"):
        raw_step["content"] = raw_step["question"]
    if isinstance(raw_step.get("tasks"), str) and raw_step["tasks"].strip():
        try:
            parsed_tasks = _json.loads(raw_step["tasks"])
            if isinstance(parsed_tasks, list):
                raw_step["tasks"] = parsed_tasks
        except Exception:
            pass

    try:
        norm = schema_mod.normalize_task_step_args(raw_step)
    except ValueError as exc:
        return f"ERROR: {exc}"

    is_batch = bool(norm["tasks"])
    if is_batch:
        raw_items = list(norm["tasks"])
    else:
        if not norm["content"]:
            return "ERROR: task needs a question in `content`."
        raw_items = [{
            "role": norm["role"],
            "content": norm["content"],
            "profile": norm["profile"],
            "thinking_level": norm["thinking_level"],
            "evidence_scope": norm["evidence_scope"],
            "session_id": norm["session_id"],
        }]

    root = getattr(index, "root", None) or getattr(cfg, "_root", None)
    root_path = Path(root).resolve() if root else None
    cur_sess = session_ctx.current_session()
    parent_policy = getattr(cfg, "policy", None)
    if parent_policy is None and cur_sess is not None:
        parent_policy = getattr(cur_sess, "policy", None)

    prepared_list: list[dict] = []
    for item in raw_items:
        prep, err = _prepare_child_plan_item(
            index, cfg, client, item, parent_policy=parent_policy, root=root_path,
        )
        if err or prep is None:
            return err or "ERROR: subagent preparation failed."
        prepared_list.append(prep)

    def _build_parent_ctx():
        if cur_sess is not None:
            _needs_action_cfg = (
                getattr(cfg, "_action_recorder", None) is not None
                and getattr(cur_sess, "cfg", None) is not cfg
            )
            if (cur_sess.client is None and client is not None)                     or _needs_action_cfg:
                return session_ctx.SessionContext(
                    session_id=cur_sess.session_id,
                    root=root_path or cur_sess.root,
                    cfg=cfg,
                    idx=index,
                    client=client if client is not None else cur_sess.client,
                    event_bus=cur_sess.event_bus,
                    permission_broker=cur_sess.permission_broker,
                    cancel_event=cur_sess.cancel_event,
                    policy=parent_policy,
                    parent_session_id=cur_sess.parent_session_id,
                    model_lease=getattr(cur_sess, "model_lease", None),
                    mode=cur_sess.mode,
                ), True
            return cur_sess, False
        return session_ctx.SessionContext(
            root=root_path, cfg=cfg, idx=index, client=client, policy=parent_policy,
        ), False

    if is_batch:
        specs = [
            subagent.SubagentSpec(
                role=p["role"],
                brief=p["brief"],
                evidence_scope=p["evidence_scope"],
                profile=p.get("effective_profile") or p["profile_ref"],
                thinking_level=str(
                    p.get("thinking_level")
                    if p.get("thinking_level") not in (None, "", "default")
                    else ""),
                evidence_scope_inferred=bool(
                    p.get("evidence_scope_inferred", False)),
            )
            for p in prepared_list
        ]
        try:
            subagent.validate_disjoint_scopes(specs)
        except ValueError as exc:
            return f"ERROR: {exc}"

        parent_ctx, wrapped_sess = _build_parent_ctx()
        outcomes_meta: dict[str, dict] = {}
        cancel_ev = getattr(cfg, "_cancel_event", None) or getattr(parent_ctx, "cancel_event", None)
        verified_ids: set[int] = set()
        client_factory = make_subagent_client_factory(
            prepared_list, parent_client=client, verified_client_ids=verified_ids,
        )
        runner = make_subagent_runner(
            prepared_list,
            parent_cfg=cfg,
            parent_client=client,
            parent_root=root_path,
            parent_agent=parent,
            parent_bus=getattr(parent_ctx, "event_bus", None),
            ws=ws,
            cancel_event=cancel_ev,
            outcomes_meta=outcomes_meta,
            verified_client_ids=verified_ids,
            parent_lease_active=(getattr(parent_ctx, "model_lease", None) is not None),
        )
        try:
            outcomes = subagent.run_parallel_subagents(
                parent_ctx, specs, runner=runner, client_factory=client_factory,
                run_id=_child_event_run_id(
                    cfg,
                    str(getattr(getattr(parent_ctx, "event_bus", None),
                                "session_id", "") or ""),
                ),
            )
        finally:
            if wrapped_sess and cur_sess is not None:
                cur_sess.model_lease = parent_ctx.model_lease
        return _format_batch_outcomes(outcomes, outcomes_meta)

    # Single-item execution
    prep = prepared_list[0]
    cancel_ev = (
        getattr(cfg, "_cancel_event", None)
        or (getattr(cur_sess, "cancel_event", None) if cur_sess is not None else None)
    )
    parent_sid = str(getattr(cur_sess, "session_id", "") or "") if cur_sess is not None else ""

    # Legacy single-string explore helper (compact/tiny two_phase with no active
    # SessionContext, overlay, or extended multi-role options).
    if (
        prep["role"] == "explore"
        and not prep["profile_ref"]
        and not prep.get("effective_profile")
        and not prep["evidence_scope"]
        and not prep["is_followup"]
        and not getattr(cfg, "allow_subagents", False)
        and not getattr(cfg, "_delegation_plan", None)
        and ws is None
        and cur_sess is None
        and not _child_uses_interleaved(cfg, client)
        and not norm["thinking_level"]
    ):
        return subagent.tool_task(
            index, cfg, client, prep["brief"], parent=parent,
            thinking_level=norm["thinking_level"])

    # Route ALL `general` tasks (git, unborn git, and non-git isolated staging)
    # AND any single cross-profile / implicit-role task under an active parent
    # GPU lease through run_parallel_subagents so it gets isolated staging and
    # verified single-GPU lease handoff.
    resolved_differs_from_parent = (
        prep["profile"].profile_name != prep["parent_profile"].profile_name
        or (
            bool(prep["profile"].model_id)
            and prep["profile"].model_id != prep["parent_profile"].model_id
        )
        or bool(prep.get("effective_profile"))
        or bool(prep["profile_ref"])
    )
    needs_scheduler = (
        (prep["role"] == "general")
        or (
            cur_sess is not None
            and getattr(cur_sess, "model_lease", None) is not None
            and resolved_differs_from_parent
        )
    )
    if needs_scheduler:
        spec = subagent.SubagentSpec(
            role=prep["role"],
            brief=prep["brief"],
            evidence_scope=prep["evidence_scope"],
            profile=prep.get("effective_profile") or prep["profile_ref"],
            thinking_level=str(
                prep.get("thinking_level")
                if prep.get("thinking_level") not in (None, "", "default")
                else ""),
            evidence_scope_inferred=bool(
                prep.get("evidence_scope_inferred", False)),
        )
        parent_ctx, wrapped_sess = _build_parent_ctx()
        outcomes_meta = {}
        verified_ids = set()
        client_factory = make_subagent_client_factory(
            [prep], parent_client=client, verified_client_ids=verified_ids,
        )
        runner = make_subagent_runner(
            [prep],
            parent_cfg=cfg,
            parent_client=client,
            parent_root=root_path,
            parent_agent=parent,
            parent_bus=getattr(parent_ctx, "event_bus", None),
            ws=ws,
            cancel_event=cancel_ev,
            outcomes_meta=outcomes_meta,
            verified_client_ids=verified_ids,
            parent_lease_active=(getattr(parent_ctx, "model_lease", None) is not None),
        )
        try:
            out = subagent.run_parallel_subagents(
                parent_ctx, [spec], runner=runner, client_factory=client_factory,
                run_id=_child_event_run_id(
                    cfg,
                    str(getattr(getattr(parent_ctx, "event_bus", None),
                                "session_id", "") or ""),
                ),
            )[0]
        finally:
            if wrapped_sess and cur_sess is not None:
                cur_sess.model_lease = parent_ctx.model_lease
        meta = outcomes_meta.get(out.session_id)
        if meta is not None:
            if out.worktree_branch and not meta.get("worktree_branch"):
                meta["worktree_branch"] = out.worktree_branch
            return _format_single_outcome(meta, parent_agent=parent)
        if not out.ok:
            err = out.error or f"{prep['role']} subagent failed"
            return err if err.startswith("ERROR") else f"ERROR: {err}"
        return f"SUBAGENT RESULT (role={prep['role']}, session_id={out.session_id}):\n{out.digest}"

    # WP-9306 Repair 1 follow-up (F08 family): this direct dispatch path
    # acquires the concurrent fan-out admission BEFORE the child admission
    # inside _run_prepared_child -- the same order as the parallel runner
    # path above. A refused spawn never consumes child budget
    # (children_spawned stays unchanged), and the acquired slot is always
    # released here (opt-in; inert without cfg._economy_execution_state).
    _eco_fan, _fan_ok = economy_fan_out_gate(cfg)
    if not _fan_ok:
        return ("ERROR: economy execution bound reached: the concurrent "
                "fan-out limit for this root task is exhausted. Do the "
                "work yourself with the existing tools.")
    try:
        res = _run_prepared_child(
            prep,
            parent_cfg=cfg,
            child_root=root_path,
            child_idx=index,
            child_session_id=prep["session_id"],
            parent_agent=parent,
            parent_bus=getattr(cur_sess, "event_bus", None) if cur_sess is not None else None,
            ws=ws,
            cancel_event=cancel_ev,
            run_id=_child_event_run_id(
                cfg,
                str(getattr(getattr(cur_sess, "event_bus", None),
                            "session_id", "") or "") if cur_sess is not None else "",
            ),
            parent_session_id=parent_sid,
            emit_lifecycle=True,
            inherited_workspace_write=bool(
                getattr(cfg, "_subagent_inherited_workspace_write", False)
                or getattr(cfg, "allow_write", False)
                or security.has_workspace_write_grant(
                    cfg, root=root_path, session=cur_sess)),
            inherited_workspace_shell=bool(
                getattr(cfg, "_subagent_inherited_workspace_shell", False)
                or getattr(cfg, "allow_shell", False)
                or security.has_workspace_shell_grant(
                    cfg, root=root_path, session=cur_sess)),
        )
    finally:
        if _eco_fan is not None:
            try:
                _eco_fan.release_fan_out()
            except Exception:
                pass
    return _format_single_outcome(res, parent_agent=parent)


_INGRESS_FILTER_SKIP_ACTIONS = frozenset(set(MUTATING_ACTIONS) | {
    "codemod", "rename", "rename_symbol", "generate_image", "remember",
    "todo", "done",
})


def dispatch(index, cfg, step: dict, client=None, agent=None,
             parent=None) -> str:
    """Route one parsed agent step and apply hosted scratchpad offloading.

    Every read-only tool/web observation is passed through the automatic
    ingress sensitive-token filter before it can enter model context. Write /
    edit success JSON is left untouched so mutation semantics stay exact."""
    action = (_as_text(step.get("action")).strip()
              if isinstance(step, dict) else "")
    result = _dispatch_impl(index, cfg, step, client=client, agent=agent,
                            parent=parent)
    if (isinstance(result, str)
            and action not in _INGRESS_FILTER_SKIP_ACTIONS):
        try:
            result = security.filter_ingress_sensitive_tokens(result)
        except Exception:
            pass
    return _spill_hosted_observation(cfg, action, result)


def _dispatch_impl(index, cfg, step: dict, client=None, agent=None,
                   parent=None) -> str:
    """Route one parsed agent step (matching STEP_SCHEMA) to its tool_*
    function and return the text observation. `client` is only needed for
    semantic search, screenshot and browser vision descriptions. `agent`/
    `parent`, when supplied, is the parent Agent a `task` subagent hands its
    evidence back to; otherwise the back-reference on `cfg` is used."""
    if not isinstance(step, dict):
        return f"ERROR: malformed step (expected an object, got {type(step).__name__})."
    action = _as_text(step.get("action")).strip()
    if action:
        try:
            from .. import memory
            memory.record_tool_use(index.root, action, cfg)
        except Exception:
            pass
    if action == "read":
        return tool_read(index, cfg, step.get("file", ""),
                         step.get("start", 1), step.get("end", 0),
                         step.get("symbol", ""))
    if action == "grep":
        return _pkg_call("tool_grep", index, step.get("pattern", ""),
                         step.get("file", ""), cfg=cfg, client=client)
    if action == "find":
        return _pkg_call("tool_find", index, step.get("pattern", ""),
                         cfg=cfg)
    if action == "callers":
        return tool_callers(index, step.get("symbol", ""))
    if action == USAGES_ACTION:
        return tool_usages(index, cfg, step.get("symbol", ""))
    if action == "context":
        return tool_context(index, cfg, step.get("symbol", ""),
                            step.get("file", ""))
    if action == "git":
        from .. import gitinfo
        return gitinfo.tool_git(index, cfg, step.get("pattern", ""))
    if action == GIT_DIFF_ACTION:
        from .. import gitinfo
        return gitinfo.tool_git_diff(index, cfg, step.get("file", ""))
    if action == "remember":
        # H7: `remember` mutates project memory; gate it as a write so `plan`
        # mode cannot change `.pedacito/memory.md`.
        policy_err = _pkg_call("_policy_denied", cfg, "write", ".pedacito/memory.md",
                                    root=getattr(index, "root", None))
        if policy_err:
            return policy_err
        from .. import memory
        return memory.tool_remember(index, cfg, step.get("content", ""))
    if action == "skill":
        from .. import skills
        return skills.tool_skill(index, cfg, step.get("symbol", ""))
    if action == "recipe":
        from .. import evidence_recipes
        root = getattr(index, "root", None)
        name = _as_text(step.get("symbol") or step.get("pattern")).strip()
        if not name:
            return "ERROR: recipe needs a recipe name in `symbol`."
        try:
            rec = evidence_recipes.get_recipe(name, root)
            vars_map = {p: evidence_recipes.MISSING_PARAM_TEXT for p in rec.params}
            return evidence_recipes.render_recipe(rec, vars_map, cfg=cfg)
        except evidence_recipes.RecipeError as exc:
            return f"ERROR: {exc}"
    if action == "change_impact":
        from .. import evidence, evidence_recipes
        root = getattr(index, "root", None)
        sym = _as_text(step.get("symbol") or step.get("pattern")).strip()
        tgt = _as_text(step.get("file")).strip()
        if not sym and not tgt:
            return "ERROR: change_impact needs `symbol` or `file`."
        lim = (evidence_recipes.SMALL_LIMITS
               if evidence_recipes.resolve_variant(cfg) == "small"
               else evidence.DEFAULT_LIMITS)
        payload = evidence.change_impact(
            root, target=tgt or None, symbol=sym, index=index, cfg=cfg,
            max_definitions=lim["max_definitions"],
            max_callers=lim["max_callers"],
            max_sites_per_caller=lim["max_sites_per_caller"],
            max_affected_files=lim["max_affected_files"],
            max_tests=lim["max_tests"])
        return json.dumps(payload, ensure_ascii=False, indent=2)
    if action == "failure_extraction":
        from .. import evidence, evidence_recipes
        root = getattr(index, "root", None)
        log_path = _as_text(step.get("file")).strip()
        log_text = _as_text(step.get("pattern") or step.get("content")).strip()
        repro_key = _as_text(step.get("symbol")).strip()
        if not log_path and not log_text:
            return "ERROR: failure_extraction needs `file` (log path) or `pattern` (log text)."
        lim = (evidence_recipes.SMALL_LIMITS
               if evidence_recipes.resolve_variant(cfg) == "small"
               else evidence.DEFAULT_LIMITS)
        payload = evidence.failure_extraction(
            log_text=log_text or None, log_path=log_path or None,
            root=root, index=index, cfg=cfg, repro_key=repro_key,
            max_failures=lim["max_failures"],
            max_frames=lim["max_frames"],
            max_source_lines=lim["max_source_lines"])
        return json.dumps(payload, ensure_ascii=False, indent=2)
    if action == "completion_evidence":
        from .. import evidence, evidence_recipes
        root = getattr(index, "root", None)
        t_text = _as_text(step.get("pattern") or step.get("content")).strip() or str(
            getattr(cfg, "_task_text", "") or "")
        lim = (evidence_recipes.SMALL_LIMITS
               if evidence_recipes.resolve_variant(cfg) == "small"
               else evidence.DEFAULT_LIMITS)
        payload = evidence.completion_evidence(
            root, task=t_text, index=index,
            max_requirements=lim["max_requirements"],
            max_diff_files=lim["max_diff_files"],
            max_checks=lim["max_checks"],
            max_obligations=lim["max_obligations"])
        return json.dumps(payload, ensure_ascii=False, indent=2)
    if action == "task":
        owner = parent if parent is not None else (
            agent if agent is not None else getattr(cfg, "_agent", None))
        return tool_task_dispatch(index, cfg, client, step, parent=owner)
    if action == "question":
        return ("ERROR: `question` is only available in an interactive "
                "session. State the ambiguity in your answer and take the "
                "safest reading.")
    if action == "fetch":
        from .. import webfetch
        return webfetch.tool_fetch(index, cfg, step.get("pattern", ""))
    if action == FETCH_URL_ACTION:
        return fetch_url(cfg, _as_text(step.get("url"))
                         or _as_text(step.get("pattern")))
    if action == WEB_SEARCH_ACTION:
        return web_search(cfg, _as_text(step.get("query"))
                          or _as_text(step.get("pattern")))
    if action == "outline":
        return tool_outline(index, cfg, step.get("file", ""))
    if action == "sessions":
        return tool_sessions(index, cfg, step.get("pattern", ""),
                             step.get("file", ""), step.get("start", 1),
                             step.get("end", 0))
    if action == DIFF_ACTION:
        return tool_diff(index, cfg, step.get("file", ""))
    if action == DIAGNOSE_ACTION:
        return tool_diagnose(index, cfg, step.get("file", ""))
    if action == TODO_ACTION:
        # `todo` mutates `.pedacito/todo.md` when content is given; gate that
        # write so `plan` mode cannot edit the checklist.
        if _as_text(step.get("content")).strip():
            policy_err = _pkg_call("_policy_denied", cfg, "write", ".pedacito/todo.md",
                                        root=getattr(index, "root", None))
            if policy_err:
                return policy_err
        return tool_todo(index, cfg, step.get("content", ""))
    if action == MCP_ACTION:
        return tool_mcp(index, cfg, step.get("symbol", ""),
                        step.get("content", ""))
    if action == MCP_CALL_ACTION:
        return _pkg_call("tool_mcp_call", index, cfg, step.get("server", ""),
                             step.get("tool", ""), step.get("arguments", ""))
    if action == MCP_CODE_ACTION:
        return tool_mcp_code(index, cfg, _as_text(step.get("code")))
    if action == "serve":
        return tool_serve(index, cfg, step.get("symbol", ""),
                          step.get("command", ""), step.get("file", ""))
    if action == "lsp":
        return tool_lsp(index, cfg, step.get("symbol", ""),
                        step.get("file", ""), step.get("start", 0),
                        step.get("end", 0))
    if action == API_ACTION:
        return tool_api(index, cfg, _as_text(step.get("symbol")),
                        _as_text(step.get("pattern")))
    if action == RUN_ACTION:
        return tool_run(index, cfg, step.get("command", ""),
                        background=bool(step.get("background", False)),
                        job_id=_as_text(step.get("job_id")) or "",
                        job_action=_as_text(step.get("job_action")) or "")
    if action == RUN_TEST_ACTION:
        return tool_run_test(index, cfg,
                             _as_text(step.get("target")) or _as_text(step.get("file")),
                             _as_text(step.get("filter")) or _as_text(step.get("pattern")))
    if action == SCREENSHOT_ACTION:
        return tool_screenshot(index, cfg, client, step.get("command", ""),
                               step.get("file", ""), step.get("start", 0))
    if action == BROWSER_ACTION:
        return tool_browser(index, cfg, client, step.get("command", ""),
                            step.get("pattern", ""), step.get("start", 0),
                            step.get("file", ""))
    if action == "rename":
        from .. import refactor
        return refactor.tool_rename(index, cfg, step.get("symbol", ""),
                                    step.get("to", ""), step.get("file", ""))
    if action == "rename_symbol":
        from .. import refactor
        return refactor.tool_rename_symbol(index, cfg, step.get("symbol", ""),
                                           step.get("to", ""),
                                           step.get("file", ""))
    if action == CODEMOD_ACTION:
        return tool_codemod(index, cfg,
                            _as_text(step.get("operation")),
                            _as_text(step.get("recipe")),
                            _as_text(step.get("file")),
                            _as_text(step.get("symbol")),
                            step.get("options", ""))
    if action == GENERATE_IMAGE_ACTION:
        return tool_generate_image(index, cfg, _as_text(step.get("prompt")),
                                   _as_text(step.get("file")),
                                   _as_text(step.get("size")))
    if action in MUTATING_ACTIONS:
        _revalidate_active_policy_grants(cfg, getattr(index, "root", ""))
        if not getattr(cfg, "allow_write", False):
            target_desc = _as_text(step.get("file", "")).strip()
            if action == MOVE_ACTION and step.get("to"):
                target_desc = f"{target_desc} -> {_as_text(step.get('to', '')).strip()}"
            err = _broker_approve_capability(
                cfg, index, action,
                setting_key="allow_write",
                disabled_msg=(
                    f"ERROR: `{action}` is disabled (config allow_write = false). "
                    "Answer the task with search/replace edit blocks instead -- "
                    "`read` the lines you want to change, then emit them in your "
                    "final reply."),
                detail=target_desc or action,
            )
            if err:
                return err
        if action == UNDO_ACTION:
            # Before the write-budget logic: undo carries no content.
            return tool_undo(index, cfg, step.get("file", ""))
        if action == MOVE_ACTION:
            return tool_move(index, cfg, step.get("file", ""),
                             step.get("to", ""))
        if action == DELETE_ACTION:
            return tool_delete(index, cfg, step.get("file", ""))
        if action == EXTERNAL_MOVE_ACTION:
            from .write import tool_external_move
            return tool_external_move(
                index, cfg, _as_text(step.get("file", "")),
                _as_text(step.get("to", "")) or _as_text(
                    step.get("pattern", "")))
        if action == EXTERNAL_DELETE_ACTION:
            from .write import tool_external_delete
            return tool_external_delete(
                index, cfg, _as_text(step.get("file", "")))
        # An oversized payload is not a refusal: split it deterministically
        # into the same `write` + `append` calls the prompt teaches, so a
        # complete file the model composed is never thrown away. The actual
        # line/byte limits are reported instead of the misleading "token
        # limit", and model-side minification is forbidden.
        budget = max(1, _as_int(getattr(cfg, "max_write_lines", 0), 0))
        max_chars = max(1, _as_int(getattr(cfg, "max_write_chars", 200_000),
                                   200_000))
        raw_content = step.get("content", "")
        content = raw_content if isinstance(raw_content, str) else ""
        nlines = len(content.splitlines())
        if budget and (nlines > budget or len(content) > max_chars):
            return tool_write_chunked(index, cfg, step.get("file", ""),
                                      content,
                                      append=action == APPEND_ACTION)
        return tool_write(index, cfg, step.get("file", ""), content,
                          append=action == APPEND_ACTION)
    return f"ERROR: unknown action '{action}'."
