"""Verification subprocesses, static/frontend/contract/DOM gates, and LSP diagnostics gate."""

from __future__ import annotations

import copy
import os
import re
import shutil
import sys
import time
from pathlib import Path

from .. import diagnostics, events as events_mod
from .. import proc as proc_mod
from .. import safety, security as security_mod, testsel, workspace
from ..edits import parse_edits
from .types import (
    _LSPGate,
    _LSP_GATE_MAX_BYTES,
    _journal_append,
    fileio_norm,
    LoopServices,
)


def run_verify(root: Path, command: str, timeout: int = 600, cfg=None,
               *, strict: bool | None = None) -> tuple[bool, str]:
    """Run `command` (a shell string) in `root`. Returns (passed, output).

    The command is user-authored config, so it still runs through the shell,
    but its environment is the same allow-list scrub model-chosen commands
    get: ambient API keys and tokens never reach it. `proc.run` still prepends
    the project's venv bin directories to PATH via `with_venv_path`, so a bare
    `pytest`/`ruff` resolves as before. The whole process group is killed on
    timeout, so a GUI/launcher child cannot keep a window alive after the
    check gives up.

    ``strict`` (or a cfg marked for strict grading) runs the command inside
    :mod:`pedacito.confinement` instead; confinement refusal/stopped/unreaped
    and timeouts fail closed and never return True."""
    if getattr(cfg, "safe_mode", False):
        return False, "(safe mode: command execution is disabled)"
    from .. import confinement
    strict_ctx = confinement.is_strict_context(cfg, strict)
    # WP-8104: a verify binary that cannot resolve is an infrastructure fact,
    # reported in canonical English regardless of the shell's locale.
    missing_exe = _svc._verify_command_missing(
        root, command, cfg)
    if missing_exe:
        return False, ("(could not run verification: command not found: "
                       f"{missing_exe})")
    if strict_ctx:
        sh = shutil.which("sh") or "/bin/sh"
        res = confinement.run_confined(
            [sh, "-c", command], root=Path(root), timeout=timeout,
            cwd=Path(root), cfg=cfg, max_output=200_000)
        if res.status == "blocked":
            _svc._journal_append(cfg, "subprocess", command=command,
                                 returncode=None, stopped="blocked")
            return False, f"(verification blocked: {res.error})"
        if res.status == "timeout":
            _svc._journal_append(cfg, "subprocess", command=command,
                                 returncode=res.rc, stopped="timeout")
            return False, f"(verification timed out after {timeout}s)"
        if res.status in ("cancelled", "unreaped", "error") or not res.launched:
            _svc._journal_append(cfg, "subprocess", command=command,
                                 returncode=res.rc, stopped=res.status)
            detail = res.error or res.output or res.status
            return False, (f"(could not run verification: confinement "
                           f"{res.status}: {detail[:400]})")
        rc, out, stopped = res.rc, res.output or "", ""
        _svc._journal_append(cfg, "subprocess", command=command,
                             returncode=rc, stopped=stopped)
    else:
        rc, out, stopped, _ = proc_mod.run(
            command, cwd=root, timeout=timeout, shell=True, max_output=200_000,
            env=safety.child_env(cfg))
        _svc._journal_append(cfg, "subprocess", command=command, returncode=rc,
                        stopped=stopped)
    if stopped == "timeout":
        return False, f"(verification timed out after {timeout}s)"
    if stopped == "error":
        return False, f"(could not run verification: {out})"
    if cfg is not None:
        try:
            from .. import memory
            memory.observe_command(root, command, rc == 0, cfg, kind="test")
        except Exception:
            pass
    if rc == 5 and _svc._pytest_no_tests_ran(out):
        if not _svc._project_has_tests(root):
            # pytest exit code 5 means "no tests collected". During early
            # scaffold tasks no test files exist yet, so this is not a product
            # failure and must not trigger a green-ratchet rollback of valid
            # code.
            return True, "(pytest collected no tests yet -- nothing to verify)"
        # BUG-003 (v0.5.2 dogfood): test files exist -- possibly rolled back
        # to one-line stubs -- but pytest collected nothing. That is never a
        # green pass: surface it explicitly as RED / unverified.
        from .. import ratchet as ratchet_mod
        stubs = ratchet_mod.empty_test_files(root)
        detail = ""
        if stubs:
            detail = (f"; {len(stubs)} test file(s) contain no executable "
                      f"tests ({', '.join(stubs[:3])})")
        return False, ("pytest collected 0 tests (exit 5): test files exist "
                       "but none were collected -- RED / unverified" + detail)
    return rc == 0, out.strip()


def _pytest_no_tests_ran(output: str) -> bool:
    """True when pytest's exit-code-5 output says it collected no tests."""
    text = (output or "").lower()
    return ("no tests ran" in text or "collected 0 items" in text
            or "collected no tests" in text)


def _project_has_tests(root: Path) -> bool:
    """True when any test file exists under `root` (test_*.py / *_test.py by
    naming convention, even a content-free stub) or any .py file defines a
    `def test_` function or a `class Test` (bounded walk, so a large tree
    cannot stall verification).

    BUG-003 (v0.5.2 dogfood): a green-ratchet rollback left the test file as
    a one-line docstring; the old `def test_`-only scan saw no tests and let
    pytest exit 5 pass as green. A stub test file still means tests were
    requested, so it counts."""
    from .. import ratchet as ratchet_mod
    try:
        root = Path(root)
        count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in {".git", ".venv", "venv", "node_modules",
                             "__pycache__", ".pedacito", ".tox", ".nox"}
                and not d.startswith("."))
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                if ratchet_mod.is_test_file(name):
                    return True
                count += 1
                if count > 200:
                    return False
                p = Path(dirpath) / name
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if re.search(r"^\s*(?:def\s+test_|class\s+Test)", text,
                             re.MULTILINE):
                    return True
        return False
    except OSError:
        return False


def _failure_score(output: str, diag: bool = False) -> int:
    """Severity of a failed check, for the rollback-if-worse guard: pytest-
    style failure/error counters when present, finding-line count for a
    diagnostics report, else a flat 1 (comparable across rounds, but no
    finer)."""
    text = output or ""
    m = re.search(r"(\d+) failed", text)
    if m:
        score = int(m.group(1))
        e = re.search(r"(\d+) errors?", text)
        return score + (int(e.group(1)) if e else 0)
    nm = _NODE_FAIL_COUNT_RE.search(text)   # Node `# fail N` / `ℹ fail N`
    if nm:
        return int(nm.group(1) or nm.group(2))
    if diag:
        return sum(1 for ln in text.splitlines()
                   if re.match(r"^\S+?:\d+(?::\d+)?:", ln)) or 1
    return 1

_NODE_FAIL_COUNT_RE = re.compile(
    r"(?m)^(?:#\s*fail\s+(\d+)|ℹ\s*fail\s+(\d+))\s*$")

_MISSING_MODULE_RE = re.compile(
    r"(?:ModuleNotFoundError|ImportError):\s*No module named\s+['\"]([^'\"]+)['\"]")

# Common import-name -> pip-distribution-name mismatches.
_PIP_NAMES = {
    "pil": "Pillow", "yaml": "PyYAML", "cv2": "opencv-python",
    "sklearn": "scikit-learn", "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil", "dotenv": "python-dotenv",
    "pkg_resources": "setuptools", "opengl": "PyOpenGL",
}


def _is_local_module(root: Path, name: str) -> bool:
    """True when `name` resolves to this project's own source: a top-level
    module file or a package directory. Deliberately narrow -- a dotted or
    odd-cased name is not an import root and is not checked."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return False
    try:
        return (root / f"{name}.py").is_file() \
            or (root / name / "__init__.py").is_file()
    except OSError:
        return False


_UNLAUNCHABLE_HINTS = (
    "command not found",
    "is not recognized as an internal or external command",
    "is not recognized as the name of a cmdlet",
    # WP-8104: cmd.exe speaks the user's locale -- the English-only hints
    # never retired a missing binary on a Spanish (or French/German/...)
    # Windows, and the repair loop chased a PATH problem as a code bug.
    "no se reconoce como un comando interno o externo",
    "n'est pas reconnu en tant que commande interne ou externe",
    "ist nicht als interner oder externer befehl",
    "não é reconhecido como um comando interno ou externo",
    "non è riconosciuto come comando interno o esterno",
)

# Shell builtins / cmd.exe internals: a verify command starting with one of
# these is a shell construct, not a resolvable binary (WP-8104 pre-check).
_SHELL_BUILTINS = frozenset({
    "cd", "chdir", "echo", "set", "export", "source", ".", ":", "exec",
    "eval", "shift", "unset", "alias", "type", "command", "printf", "read",
    "test", "true", "false", "pwd", "exit", "return", "break", "continue",
    "if", "for", "while", "case", "do", "done", "then", "fi", "esac", "{",
    "}", "!", "time", "coproc", "select", "until", "declare", "local",
    "readonly", "typeset", "ulimit", "umask", "wait", "trap", "jobs", "fg",
    "bg", "kill", "hash", "getopts", "bind", "builtin", "caller", "dirs",
    "enable", "help", "history", "let", "logout", "mapfile", "popd",
    "pushd", "shopt", "suspend", "disown", "complete", "compgen", "compopt",
    "fc", "times", "dir", "copy", "del", "erase", "move", "ren", "rename",
    "md", "mkdir", "rd", "rmdir", "cls", "ver", "vol", "start", "call",
    "rem", "pause", "title", "color", "prompt", "path", "assoc", "ftype",
    "subst", "goto", "setlocal", "endlocal", "more", "label",
})


def _verify_command_missing(root, command: str, cfg) -> str:
    """WP-8104: the first token of a SIMPLE verify command when it cannot
    resolve to an executable, '' otherwise. Locale-independent: a missing
    binary is detected before the shell prints its localized error, so the
    unlaunchable retirement works on every Windows language. Shell
    constructs (metacharacters, builtins) are never second-guessed."""
    try:
        argv = proc_mod.split_command(command)
    except ValueError:
        return ""
    if not argv or re.search(r"[&|;<>\n]", str(command or "")):
        return ""
    exe = str(argv[0])
    if exe.lower() in _SHELL_BUILTINS:
        return ""
    try:
        env = proc_mod.with_venv_path(safety.child_env(cfg), root)
        if os.name == "nt":
            resolved = proc_mod.resolve_executable([exe], env, root)[0]
            return "" if Path(resolved).is_file() else exe
        path = next((str(v) for k, v in env.items()
                     if str(k).upper() == "PATH"), "")
        return "" if shutil.which(exe, path=path) else exe
    except Exception:
        return ""


def _verify_unlaunchable(output: str) -> bool:
    """The check command itself could not be started (rc=127 family): the
    binary is missing, so no product change can green this check. Narrowly
    matched on launcher phrasing so a program that PRINTS these words from
    within a test assertion is not mistaken for a failed exec."""
    low = (output or "").lower()
    return any(h in low for h in _UNLAUNCHABLE_HINTS)


def missing_modules(output: str, root=None) -> list[str]:
    """Top-level import names (``foo`` for ``foo.bar``) from
    ModuleNotFoundError/ImportError messages. Callers route these to
    dependency handling instead of the code-repair loop.

    With `root` given, names that resolve to the project's OWN source are
    excluded (BUG-1002): an auto-built project whose test imports a sibling
    module under a plain `pytest` invocation reported
    `pip install pattern_store` -- a module sitting right there on disk --
    and with --auto-install would have installed (and imported) whatever
    distribution holds that name upstream. A local name is a broken import
    path the repair loop can fix; it is never a missing dependency."""
    out: list[str] = []
    for m in _MISSING_MODULE_RE.finditer(output or ""):
        name = m.group(1).split(".")[0].strip()
        if not name or name in out:
            continue
        if root is not None and _svc._is_local_module(Path(root), name):
            continue
        out.append(name)
    return out


def pip_name(module: str) -> str:
    """The pip distribution for a module import name (the same name unless it
    is one of the common mismatches, e.g. ``PIL`` -> ``Pillow``)."""
    return _PIP_NAMES.get(module.lower(), module)


def _run_tests(idx, cfg, files: list[str]):
    """(passed, output, description) of the tests impacted by `files`; None
    when no test command exists or the run itself failed to start.

    BUG-010: the subprocess cwd is the project root, never the process CWD.
    A relative index root (an embedded caller's index) is made absolute here
    so `run_command` always receives an explicit directory; the pre-edit
    baseline additionally anchors the index to the task's --root at the call
    site (`execute_step._baseline_index`)."""
    try:
        if not Path(idx.root).is_absolute():
            idx = copy.copy(idx)
            idx.root = Path(idx.root).resolve()
        ok, out, desc = testsel.run_impacted(idx, cfg, files)
    except Exception as e:
        print(f"  [tests: could not run ({type(e).__name__}: {e})]",
              file=sys.stderr)
        return None
    if desc in ("no test command detected", testsel.DOC_ONLY_DESC,
                testsel.NO_TEST_FILES_DESC):
        # WP-8104: a deliberate skip (doc-only edit, no test files on disk)
        # is NOT a test verdict -- report 'tests did not run', never green.
        return None
    return ok, out, desc


def _run_shadow_tests(root, idx, cfg, files: list[str]):
    """`_run_tests` inside an isolated shadow copy (`shadow_tests`, §3.7): the
    impacted tests run in an independent no-link copy of the project with a
    private HOME/TMP and a scrubbed environment. The copy is removed after the
    run. Returns (passed, output, description), or None as `_run_tests` does."""
    from .. import env_resolve, workspace_overlay
    root = Path(root)
    shadow = workspace_overlay.build_shadow_copy(root, cfg=cfg)
    home = None
    try:
        resolved = env_resolve.resolve_environment(root)
        home, _tmp, env = proc_mod.shadow_environment(
            shadow, cfg=cfg, bin_dirs=resolved.bin_dirs)
        shadow_idx = copy.copy(idx)
        shadow_idx.root = shadow
        ok, out, desc = testsel.run_impacted(shadow_idx, cfg, files, env=env)
    finally:
        shutil.rmtree(shadow, ignore_errors=True)
        if home is not None:
            shutil.rmtree(home.parent, ignore_errors=True)
    if desc in ("no test command detected", testsel.DOC_ONLY_DESC,
                testsel.NO_TEST_FILES_DESC):
        return None
    events_mod.get(root, cfg).emit(
        "shadow_tests", status="ran", ok=bool(ok), files=len(files))
    return ok, out, f"{desc} (isolated shadow copy)"


def _shadow_unavailable(root, cfg, files, collect, reason: str) -> None:
    """`shadow_tests` was requested but the impacted tests could not run in an
    isolated copy: say so on stderr and in the event stream, and leave the
    change UNVERIFIED (a red finding), never green."""
    from .. import sandbox, verify as verify_mod
    msg = (f"shadow_tests is on but the impacted tests could not run in an "
           f"isolated copy: {reason}. The tests were NOT run, so this change "
           "is UNVERIFIED.")
    print(f"  [shadow tests: unavailable -- {reason}; the run stays "
          "unverified]", file=sys.stderr)
    workspace.log_event(Path(root), msg, "ERROR")
    events_mod.get(root, cfg).emit(
        "shadow_tests", status="unavailable", ok=False, files=len(files),
        backend=sandbox.backend_name())
    if collect is not None:
        collect.append(verify_mod.Finding("tests", "error", "", msg))


_TASK_TEST_RE = re.compile(
    r"\bnode\s+--test(?:\s+[\w.*./-]+)*|\bnpm\s+(?:run\s+)?test\b|"
    r"\bpython\s+-m\s+pytest\b|\bpytest\b|\bmake\s+test\b|"
    r"\byarn\s+test\b|\bnpx\s+(?:jest|vitest|mocha)\b|"
    r"\b(?:jest|vitest|mocha)\b", re.IGNORECASE)


def _task_named_tests(task: str) -> str:
    """The test command/file the task text names, '' when it names none."""
    m = _TASK_TEST_RE.search(task or "")
    return " ".join(m.group(0).split()) if m else ""


_CARRIED_CONTEXT_MARKERS = (
    re.compile(r"(?m)^[ \t]*CONTEXT FROM PRIOR INVESTIGATION\b"),
    re.compile(r"(?m)^[ \t]*### FAILED LIVE TEST:"),
    re.compile(r"(?m)^[ \t]*### RETRY --"),
    re.compile(r"\n\n[ \t]*EVIDENCE:"),
    re.compile(r"\n\n[ \t]*(?:\[INTERFACE CONTRACTS\]|INTERFACE CONTRACTS\b)"),
)


def _strip_carried_context(task: str) -> str:
    """Return the user-goal/task-title prefix, excluding injected context."""
    text = (task or "").replace("\r\n", "\n")
    starts = [match.start() for marker in _CARRIED_CONTEXT_MARKERS
              if (match := marker.search(text))]
    return text[:min(starts)].rstrip() if starts else text


def _test_run_consent(cfg) -> bool:
    """Did the USER name a test command for this run -- via `test_command`
    or a `--verify` that is itself a test command?

    BUG-1006: `allow_shell` is the general execution boundary, but the
    session/step final gate (`run_check` -> `run_verify`) already executes a
    user-typed `--verify "pytest -q"` on every task and records it in the
    ledger as kind="test" evidence, and the interface-lock checks run the
    same pytest binary -- while `_post_edit_tests` ANDed its test subprocess
    with `allow_shell` and printed "no test evidence gathered" mid-run. One
    command, two contradictory verdicts. A command the user typed at the CLI
    (or configured in trusted config) carries its own consent; task text,
    which a worker may have written, does not."""
    if bool((getattr(cfg, "test_command", "") or "").strip()):
        return True
    return bool(getattr(cfg, "_tests_user_consent", False))


def _note_tests_not_run(root, cfg, task: str,
                        granted: bool = False) -> None:
    """The honest verdict for a task that named a test command while the
    test subprocess was switched off: no test evidence was gathered.
    BUG-1008: `granted` says the execution boundary is open (allow_shell or
    a user-granted test command) and the only missing piece is a DETECTED
    command -- blaming allow_shell there sent the user to adjust a knob that
    was not the blocker (chiptune run 3, task 1)."""
    named = _svc._task_named_tests(task)
    if not named:
        return
    if granted:
        print(f"  [tests: NOT RUN -- the task names '{named}' but no test "
              "command was detected for this project; set `test_command` "
              "or add runnable tests]", file=sys.stderr)
        workspace.log_event(
            root, f"tests not run although the task names '{named}' "
                  "(no test command detected)", "WARN")
        events_mod.get(root, cfg).emit("tests_not_run", named=named,
                                       reason="no_test_command")
        return
    print(f"  [tests: NOT RUN -- the task names '{named}' but "
          "verify_tests/allow_shell is off and no test command was granted "
          "(--verify or test_command); this run gathers no test "
          "evidence for it]", file=sys.stderr)
    workspace.log_event(
        root, f"tests not run although the task names '{named}' "
              "(verify_tests/allow_shell off)", "WARN")
    events_mod.get(root, cfg).emit("tests_not_run", named=named)


# A task that NAMES its verification has made that check part of its
# guarantee: "run npm test" with verify_tests off ended green without any
# test evidence (BUG-211), and "run domcheck" with verify_dom off shipped
# page errors (BUG-216). Enable the named check for the run; the execution
# boundary (allow_shell) is still the user's to grant, and a run that cannot
# execute keeps the honest tests_not_run verdict above.
_TASK_DOM_RE = re.compile(
    r"\bdom\s*check\b"
    r"|\bheadless\s+browser\b"
    r"|\bbrowser\s+(?:check|test|verification)\b"
    # "verify/test/load ... in a (headless) browser": a verb of checking,
    # then a short span, then "in [a/the] [headless] browser".
    r"|\b(?:verify|test|check|load|open|run|validate|confirm)\b"
    r"[^.\n]{0,40}?\bin\s+(?:a\s+|an\s+|the\s+)?(?:headless\s+)?browser\b",
    re.IGNORECASE)


def _test_files_on_disk(root) -> bool:
    """WP-8104: at least one ACTUAL test file exists (Python or JS/TS naming
    conventions, or a `def test_`/`class Test` definition). A scaffold goal
    that merely mentions a test script in prose is not a suite."""
    try:
        if testsel.has_test_files_on_disk(Path(root)):
            return True
        return _svc._project_has_tests(Path(root))
    except Exception:
        return False


def _infer_task_checks(root, cfg, task: str) -> dict[str, bool]:
    """Turn on verify_tests/verify_dom when the task text names them.

    BUG-1003: both flags are ANDed with `allow_shell` at their consumers, so
    on a shell-less run this assignment changed nothing -- yet the harness
    printed "enabling verify_tests for this run" and minutes later retracted
    it with "verify_tests/allow_shell is off". Enable honestly: announce a
    real enablement as one, and announce the boundary block as the boundary
    block it is.

    WP-8104: a prose mention of a test script ("scaffold a game with an
    `npm test` script") is not a suite. verify_tests is only auto-enabled
    once at least one actual test file exists on disk; until then the run
    reports tests_not_run instead of executing a runner that collects zero
    tests and exits green."""
    scoped = _svc._strip_carried_context(task)
    saved: dict[str, bool] = {}
    shell = bool(getattr(cfg, "allow_shell", False))
    named = _svc._task_named_tests(scoped)
    if named and not getattr(cfg, "verify_tests", False):
        if not _svc._test_files_on_disk(root):
            print(f"  [task names '{named}' but no test file exists on disk "
                  "yet; verify_tests stays off -- tests will run once real "
                  "test files are written]", file=sys.stderr)
            workspace.log_event(root, f"verify_tests not enabled: '{named}' "
                                      "named in prose, no test files on disk",
                                "INFO")
            events_mod.get(root, cfg).emit("tests_not_run", named=named,
                                           reason="no_test_files")
        else:
            saved["verify_tests"] = False
            cfg.verify_tests = True
            if shell or _svc._test_run_consent(cfg):
                print(f"  [task names '{named}'; enabling verify_tests for this "
                      "run]", file=sys.stderr)
                workspace.log_event(root, f"verify_tests enabled: the task names "
                                          f"'{named}'", "INFO")
            else:
                print(f"  [task names '{named}'; verify_tests is on but the test "
                      "subprocess also needs allow_shell or a granted test "
                      "command (--verify/test_command) -- this run will report "
                      "no test evidence]", file=sys.stderr)
                workspace.log_event(root, f"verify_tests enabled but blocked: "
                                          f"'{named}' named, allow_shell off",
                                    "WARN")
    m = _TASK_DOM_RE.search(scoped or "")
    if m and not getattr(cfg, "verify_dom", False):
        saved["verify_dom"] = False
        cfg.verify_dom = True
        dom_named = " ".join(m.group(0).split())
        if shell or getattr(cfg, "_dom_user_consent", False):
            print(f"  [task names '{dom_named}'; enabling verify_dom for this "
                  "run]", file=sys.stderr)
            workspace.log_event(root, f"verify_dom enabled: the task names "
                                      f"'{dom_named}'", "INFO")
        else:
            print(f"  [task names '{dom_named}'; verify_dom is on but the "
                  "headless check also needs allow_shell (or ask "
                  "--verify-dom) -- this run will not load the page]",
                  file=sys.stderr)
            workspace.log_event(root, f"verify_dom enabled but blocked: "
                                      f"'{dom_named}' named, allow_shell off",
                                "WARN")
    return saved


def _restore_task_checks(cfg, saved: dict[str, bool] | None) -> None:
    """Restore verification flags temporarily enabled for one task."""
    if not saved:
        return
    for key, value in saved.items():
        setattr(cfg, key, value)


def _merge_repair_results(results, new):
    """Keep earlier good files, but let a repair's successful Result replace
    the stale pre-repair buffer for the same file (otherwise the syntax gate
    would keep re-reading an error the repair just fixed)."""
    replaced = {fileio_norm(r.file) for r in new
                if r.ok and getattr(r, "file", "")}
    return [r for r in results
            if not (r.ok and getattr(r, "file", "")
                    and fileio_norm(r.file) in replaced)] + new


def _static_enabled(cfg) -> bool:
    """The static gate is on unless explicitly ablated."""
    return bool(getattr(cfg, "static_gate", True))


def _static_errors(root, cfg, files: list[str]) -> list[str]:
    """Fast static gate (ruff or AST fallback) over project-relative paths.
    Returns [] when disabled; never raises -- a broken gate must not sink a
    task it cannot check."""
    if not _svc._static_enabled(cfg) or not files:
        return []
    try:
        from .. import spec as spec_mod
        return spec_mod.run_fast_static_gate(
            root, [root / f for f in files],
            timeout=float(getattr(cfg, "static_gate_timeout", 3.0)))
    except Exception:
        return []


def _new_static_errors(root, cfg, files: list[str]) -> list[str]:
    """Static gate errors MINUS the ones the project already had before this
    step (`cfg._static_baseline`); with no baseline recorded every error is
    treated as new -- the safe direction for a gate, since pre-existing
    breakage in a file about to be tested wastes the subprocess anyway."""
    errors = _svc._static_errors(root, cfg, files)
    if not errors:
        return []
    from .. import spec as spec_mod
    baseline = getattr(cfg, "_static_baseline", None)

    def fresh(items):
        if baseline is None:
            return list(items)
        try:
            return [e for e in items
                    if spec_mod.static_error_key(e) not in baseline]
        except Exception:
            return list(items)

    new = fresh(errors)
    if new and getattr(cfg, "auto_heal_imports", True):
        # Deterministic import auto-healing: F821 names that provably have
        # exactly one import are fixed on disk here, then the gate is re-run.
        # Only what still fails reaches the model repair round.
        try:
            paths = [Path(f) if Path(f).is_absolute() else root / f
                     for f in files]
            after, receipts = spec_mod.heal_static_gate_errors(
                root, paths, new, cfg)
            for receipt in receipts:
                print(f"  {receipt}", file=sys.stderr)
            if receipts:
                workspace.log_event(root, "import auto-heal: " +
                                    "; ".join(receipts), "INFO")
                new = fresh(after)
        except Exception:
            pass
    return new


def _capture_static_baseline(root, cfg) -> None:
    """Record the static errors the project ALREADY has (whole-tree scan), so
    only problems the current step introduces can trigger the fast repair
    microloop. Bounded and cheap on repeat steps: the gate caches results per
    file mtime/size, so untouched files cost nothing from step 2 onward."""
    if not _svc._static_enabled(cfg):
        cfg._static_baseline = None
        return
    try:
        from .. import spec as spec_mod
        errors = spec_mod.run_fast_static_gate(
            root, spec_mod.list_python_files(root),
            timeout=float(getattr(cfg, "static_gate_timeout", 3.0)))
        cfg._static_baseline = {spec_mod.static_error_key(e) for e in errors}
    except Exception:
        cfg._static_baseline = None


def _frontend_enabled(cfg) -> bool:
    """The DOM contract gate is on unless explicitly ablated. It is also a
    no-op for repos without HTML/JS, so enabling it by default is free
    there -- verify_frontend_contracts returns [] before opening a file."""
    return bool(getattr(cfg, "frontend_contracts", True))


def _frontend_errors(root, cfg, files: list[str]) -> list[str]:
    """Deterministic HTML/JS DOM contract check over the touched files
    (asset links, DOM id queries, JS parse). Never raises: a broken gate
    must not sink the task it cannot check."""
    if not _svc._frontend_enabled(cfg) or not files:
        return []
    try:
        from .. import spec as spec_mod
        return spec_mod.verify_frontend_contracts(root, files)
    except Exception:
        return []


def _new_frontend_errors(root, cfg, files: list[str]) -> list[str]:
    """Frontend contract errors MINUS the ones the project already had
    before this task (`cfg._frontend_baseline`); with no baseline recorded,
    every error counts as new -- the safe direction for a gate."""
    errors = _svc._frontend_errors(root, cfg, files)
    if not errors:
        return []
    from .. import spec as spec_mod
    baseline = getattr(cfg, "_frontend_baseline", None)

    def fresh(items):
        if baseline is None:
            return list(items)
        try:
            keys = {spec_mod.contract_error_key(e) for e in baseline}
            return [e for e in items
                    if spec_mod.contract_error_key(e) not in keys]
        except Exception:
            return [e for e in items if e not in baseline]

    new = fresh(errors)
    if new and getattr(cfg, "auto_heal_imports", True):
        # Deterministic ES module import auto-healing: unambiguous missing
        # sibling imports identified by _js_module_link_errors are healed on
        # disk (tree-sitter validated) and re-checked before spending a repair.
        try:
            after, receipts = spec_mod.heal_js_module_imports(
                root, files=files, errors=new, cfg=cfg)
            for receipt in receipts:
                print(f"  {receipt}", file=sys.stderr)
            if receipts:
                workspace.log_event(root, "js import auto-heal: " +
                                    "; ".join(receipts), "INFO")
                new = fresh(after)
        except Exception:
            pass
    return new


def _capture_frontend_baseline(root, cfg) -> None:
    """Record the frontend contract errors the project ALREADY has (whole
    tree scan), so only breakage the current task introduces can gate it.
    Cheap: regexes over a handful of HTML/JS files, one `node --check` each
    at most, and a repo without a frontend returns before any of it."""
    if not _svc._frontend_enabled(cfg):
        cfg._frontend_baseline = None
        return
    try:
        from .. import spec as spec_mod
        cfg._frontend_baseline = {
            spec_mod.contract_error_key(e)
            for e in spec_mod.verify_frontend_contracts(root, None)}
    except Exception:
        cfg._frontend_baseline = None


_DOM_EXT = (".html", ".htm", ".js", ".mjs", ".cjs", ".css")


def _dom_wanted(cfg) -> bool:
    """The headless DOM smoke check is opt-in: `verify_dom` says the project
    wants it, `allow_shell` grants the execution boundary (the check runs
    project code in a browser, like the test subprocess). One exception
    (BUG-1004): an explicit `ask --verify-dom` is per-run *user* consent to
    this one gate -- README/QUICKSTART both document the flag as sufficient
    ("or `ask --verify-dom`"), the same way a bare `pedacito domcheck`
    invocation is consent on its own -- so the CLI marks it on cfg."""
    if not bool(getattr(cfg, "verify_dom", False)):
        return False
    return bool(getattr(cfg, "allow_shell", False)) \
        or bool(getattr(cfg, "_dom_user_consent", False))


def _web_files(files: list[str]) -> bool:
    return any(str(f).lower().endswith(_DOM_EXT) for f in files or ())


def _capture_dom_baseline(root, cfg, edit_files: list[str]) -> None:
    """Snapshot the mounted DOM BEFORE this task's edits, so the gate can
    diff the surface the entry module used to mount (the BUG-216 shape).
    Also remembers which page errors already existed, so pre-existing rot
    is not blamed on the task. No-op unless the gate is on and web files
    are in play; a check that cannot run leaves no baseline (every error
    then counts as new -- the safe direction for a gate)."""
    cfg._dom_baseline = None
    if not _svc._dom_wanted(cfg) or not _svc._web_files(edit_files):
        return
    try:
        from .. import domcheck
        ok, hint = domcheck.available()
        if not ok:
            print(f"  [domcheck: skipped -- {hint.splitlines()[0]}]",
                  file=sys.stderr)
            return
        res = domcheck.check(
            root, entry=getattr(cfg, "dom_entry", "") or "",
            timeout=int(getattr(cfg, "dom_timeout", 45) or 45))
        if res.error:
            print(f"  [domcheck baseline: {res.error.splitlines()[0]}]",
                  file=sys.stderr)
            return
        cfg._dom_baseline = {
            "snapshot": res.snapshot,
            "errors": {f.key for f in res.findings if f.severity == "error"},
        }
    except Exception:
        cfg._dom_baseline = None


def _new_dom_errors(root, cfg, files: list[str]) -> list[str]:
    """Headless DOM smoke errors MINUS the ones the page already had before
    this task. Never raises: a broken gate must not sink the task."""
    if not _svc._dom_wanted(cfg) or not _svc._web_files(files):
        return []
    try:
        from .. import domcheck
        ok, hint = domcheck.available()
        if not ok:
            if not getattr(cfg, "_dom_hint_shown", False):
                cfg._dom_hint_shown = True
                print(f"  [domcheck: skipped -- {hint.splitlines()[0]}]",
                      file=sys.stderr)
            return []
        base = getattr(cfg, "_dom_baseline", None) or {}
        res = domcheck.check(
            root, entry=getattr(cfg, "dom_entry", "") or "",
            timeout=int(getattr(cfg, "dom_timeout", 45) or 45),
            baseline=base.get("snapshot"))
        if res.error:
            print(f"  [domcheck: {res.error.splitlines()[0]}]",
                  file=sys.stderr)
            return []
        base_keys = base.get("errors", set())
        return [f.message for f in res.findings
                if f.severity == "error" and f.key not in base_keys]
    except Exception:
        return []


def _contract_errors(root, cfg, files: list[str]) -> list[str]:
    """Cross-file Python/JS contract violations for the touched files (the
    scan itself covers the whole project, because an edit breaks importers)."""
    if not getattr(cfg, "interface_lock", True):
        return []
    try:
        from .. import spec as spec_mod
        return spec_mod.verify_cross_file_contracts(root, files)
    except Exception:
        return []


def _new_contract_errors(root, cfg, files: list[str]) -> list[str]:
    """Contract errors MINUS pre-existing rot elsewhere. Line numbers are
    stripped from the identity, so a violation that merely shifted lines is
    not blamed on the current task. A pre-existing violation inside a file
    this task actually changed still reports: the task touched that file, and
    leaving it broken is not something the baseline excuses."""
    errors = _svc._contract_errors(root, cfg, files)
    if not errors:
        return []
    baseline = getattr(cfg, "_contract_baseline", None)
    if baseline is None:
        return errors
    from .. import fileio as fileio_mod
    touched = {fileio_mod.normalise_rel(str(f)) for f in files or ()}
    try:
        from .. import spec as spec_mod
        return [e for e in errors
                if spec_mod.contract_error_key(e) not in baseline
                or spec_mod.contract_error_file(e) in touched]
    except Exception:
        return errors


def _capture_contract_baseline(root, cfg) -> None:
    """Record the cross-file contract errors already present before a task or
    step, so baseline diffing ignores pre-existing rot elsewhere."""
    if not getattr(cfg, "interface_lock", True):
        cfg._contract_baseline = None
        return
    try:
        from .. import spec as spec_mod
        cfg._contract_baseline = {
            spec_mod.contract_error_key(e)
            for e in spec_mod.verify_cross_file_contracts(root, None)}
    except Exception:
        cfg._contract_baseline = None


# Non-Python deterministic gates (WP-5105): tsc/biome/eslint, cargo check,
# go vet over changed TS/JS/Rust/Go files, diffed against a pre-edit baseline.
_LANG_GATE_EXTS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts",
                   ".cts", ".rs", ".go")
_LANG_GATE_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__",
                        ".pedacito", ".tox", ".nox", "target", "dist", "build",
                        ".next", ".turbo", "vendor"}


def _lang_gates_enabled(cfg) -> bool:
    """The non-Python gate chain is on unless explicitly ablated."""
    return bool(getattr(cfg, "lang_gates", True))


def _lang_changed(files: list[str]) -> list[str]:
    """The subset of `files` a non-Python gate can check."""
    return [f for f in files or ()
            if str(f).lower().endswith(_LANG_GATE_EXTS)]


def _lang_source_files(root: Path, cap: int = 500) -> list[str]:
    """A bounded walk of the project's TS/JS/Rust/Go source files, for the
    pre-edit baseline scan. Skips dependency/build directories."""
    out: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in _LANG_GATE_SKIP_DIRS
                                 and not d.startswith("."))
            for fname in sorted(filenames):
                if not fname.lower().endswith(_LANG_GATE_EXTS):
                    continue
                rel = (Path(dirpath) / fname).relative_to(root).as_posix()
                out.append(rel)
                if len(out) >= cap:
                    return out
    except OSError:
        return out
    return out


def _capture_lang_baseline(root, cfg) -> None:
    """Record the non-Python diagnostics the project ALREADY has, so only
    problems the current task introduces can gate it. A no-op (no baseline)
    when the gates are off or the project has no non-Python manifest -- a
    Python-only repo never pays for a toolchain scan."""
    if not _svc._lang_gates_enabled(cfg):
        cfg._lang_baseline = None
        return
    try:
        from .. import lang_gates
        root = Path(root)
        if not any((root / n).is_file() for n in
                   ("package.json", "tsconfig.json", "Cargo.toml", "go.mod")):
            cfg._lang_baseline = None
            return
        files = _svc._lang_source_files(root)
        if not files:
            cfg._lang_baseline = None
            return
        results = lang_gates.run_lang_gates(root, files, cfg=cfg, baseline=None)
        cfg._lang_baseline = {d.identity() for r in results
                              for d in r.diagnostics}
    except Exception:
        cfg._lang_baseline = None


def _new_lang_errors(root, cfg, files: list[str]) -> list[str]:
    """NEW non-Python gate diagnostics on the changed files, as finding lines.

    Runs `lang_gates.run_lang_gates` scoped to the changed TS/JS/Rust/Go files
    and diffs against `cfg._lang_baseline`; with no baseline recorded every
    diagnostic counts as new (the safe direction for a gate). Never raises: a
    missing tool or broken gate must not sink the task it cannot check."""
    if not _svc._lang_gates_enabled(cfg):
        return []
    changed = _svc._lang_changed(files)
    if not changed:
        return []
    try:
        from .. import lang_gates
        baseline = getattr(cfg, "_lang_baseline", None)
        results = lang_gates.run_lang_gates(
            Path(root), changed, cfg=cfg, baseline=baseline)
    except Exception:
        return []
    out: list[str] = []
    for res in results:
        for d in res.new_diagnostics:
            if d.severity != "error":
                continue
            loc = f"{d.file}:{d.line}" + (f":{d.col}" if d.col else "")
            code = f" [{d.code}]" if d.code else ""
            out.append(f"{loc}: {d.tool}{code}: {d.message}")
    return out


def _lsp_gate_texts(root: Path, rels) -> dict:
    out: dict = {}
    for rel in rels:
        try:
            path = security_mod.resolve_safe_path(root, rel)
        except security_mod.SecurityError:
            out[rel] = None
            continue
        if not path.exists():
            out[rel] = ""
            continue
        try:
            if not path.is_file() or path.stat().st_size > _LSP_GATE_MAX_BYTES:
                out[rel] = None
            else:
                out[rel] = path.read_bytes().decode("utf-8", "replace")
        except OSError:
            out[rel] = None
    return out


def _lsp_gate_begin(root, cfg, files, *, written: bool = False) -> _LSPGate | None:
    """Baseline diagnostics before a symbol batch lands. Returns None when the
    gate is off (lsp_diagnostics_gate and allow_lsp are both required).
    `written` marks files a gather-phase action already changed: their
    pre-edit state is gone, so the gate reports `unavailable` for them rather
    than inventing a baseline."""
    if not (getattr(cfg, "lsp_diagnostics_gate", False)
            and getattr(cfg, "allow_lsp", False)):
        return None
    from .. import env_resolve, lsp as lsp_mod
    root = Path(root).resolve()
    rels = tuple(sorted({fileio_norm(f) for f in files if f}))
    if written:
        return _LSPGate(rels, None, {}, "unavailable", (), 0.0)
    env = env_resolve.resolve_environment(root)
    texts = _svc._lsp_gate_texts(root, rels)
    deadline = time.monotonic() + lsp_mod.GATE_BUDGET_SECONDS
    status, before = lsp_mod.collect_gate_diagnostics(
        root, list(rels), cfg=cfg, environment=env, deadline=deadline)
    remaining = max(0.0, deadline - time.monotonic())
    return _LSPGate(rels, env, texts, status, before, remaining)


def _lsp_gate_finish(gate, root, cfg) -> list:
    """Actionable gate findings after the batch landed, as verify Findings
    (severity "error" feeds repair). The gate spends only the budget left from
    the baseline, so the edit's own time does not count against it. Any
    status other than ok is unverified: nothing is reported and an event
    records why. Never raises."""
    if gate is None:
        return []
    from .. import lsp as lsp_mod, verify as verify_mod
    root = Path(root).resolve()
    status = gate.before_status
    after: tuple = ()
    actionable: tuple = ()
    try:
        if status == "ok":
            deadline = time.monotonic() + gate.remaining
            status, after = lsp_mod.collect_gate_diagnostics(
                root, list(gate.rels), cfg=cfg, environment=gate.env,
                deadline=deadline)
        if status == "ok":
            changed: dict = {}
            maps: dict = {}
            now = _svc._lsp_gate_texts(root, gate.rels)
            for rel in gate.rels:
                old, new = gate.texts.get(rel), now.get(rel)
                if old is None or new is None:
                    status = "unavailable"
                    break
                changed[rel], maps[rel] = lsp_mod.diff_line_maps(old, new)
            if status == "ok":
                actionable = lsp_mod.diagnostics_delta(
                    gate.before, after, changed, line_maps=maps)
    except Exception:
        status = "unavailable"
    findings = []
    for d in actionable:
        findings.append(verify_mod.Finding(
            kind="lsp",
            severity="error" if d.severity in (1, 2) else "warn",
            file=d.file,
            message=f"{d.code or 'diagnostic'}: {d.message}",
            line=d.line,
            lines=(d.line, d.end_line)))
    try:
        events_mod.get(root, cfg).emit(
            "lsp_gate", status=status, files=len(gate.rels),
            before=len(gate.before), after=len(after),
            actionable=len(actionable), budget_s=lsp_mod.GATE_BUDGET_SECONDS)
    except Exception:
        pass
    return findings


def _lsp_gate_settle(root, cfg, *gates) -> list:
    """Actionable findings of every LSP gate a task ran (None entries skipped)."""
    out: list = []
    for gate in gates:
        out.extend(_svc._lsp_gate_finish(gate, root, cfg))
    return out


def _post_edit_lint_incremental(root, cfg, agent, task, results, reply,
                                backup_dir, baseline):
    """The lint half of the post-edit check after a symbol microloop.

    `agent.apply()` owns this loop on the ordinary path; the incremental path
    writes hunks itself, so the outer loop runs the same baseline diff here
    once ALL symbols have landed. Returns (results, reply)."""
    if not getattr(cfg, "post_edit_check", True):
        return results, reply
    max_rounds = max(0, int(getattr(cfg, "repair_rounds", 2) or 0))
    for _round in range(max_rounds):
        changed = sorted({fileio_norm(r.file) for r in results
                          if r.ok and r.file})
        if not changed:
            break
        try:
            current = diagnostics.quick_findings(root, changed)
        except Exception:
            break
        found = diagnostics.new_findings(baseline, current)
        if hasattr(agent, "bind_active_diagnostics"):
            agent.bind_active_diagnostics(found or {})
        else:
            agent.active_diagnostics = found or {}
        if not found:
            break
        n = sum(len(v) for v in found.values())
        print(f"\n[incremental post-edit lint: {n} new finding(s) in the "
              "changed files; asking for a fix]", file=sys.stderr)
        fix = agent._chat_at(
            "temperature_repair",
            [
                {"role": "system", "content": agent._answer_sys(task)},
                {"role": "user", "content":
                    f"TASK\n{task}\n\n"
                    "Your incremental symbol edits applied, but a quick lint "
                    "of the changed files reports NEW problems they "
                    "introduced:\n"
                    f"{diagnostics.render_findings(found)}\n\n"
                    "SOURCE (current contents around each finding)\n\n"
                    f"{agent._diagnostics_source(found)}\n\n"
                    "Fix ONLY these problems with minimal search/replace "
                    "blocks -- copy the SEARCH text exactly from the SOURCE "
                    "above, byte for byte. Do not repeat edits that already "
                    "worked and do not refactor anything else. If a finding "
                    "is a false positive, reply with a single line: NOTHING "
                    "MORE."},
            ],
            max_tokens=cfg.max_tokens_answer,
            stream=True,
        )
        if getattr(agent.client, "stream_truncated", False):
            fix = agent._trim_dangling_block(fix)
        if not parse_edits(fix):
            break
        fresh = sorted({fileio_norm(e.file) for e in parse_edits(fix)}
                       - set(baseline))
        if fresh:
            try:
                baseline.update(diagnostics.quick_findings(root, fresh))
            except Exception:
                pass
        # A lint repair is a gate repair too: lock pre-existing test files
        # (#46), exempting the files the lint itself proved broken.
        agent._arm_repair_test_lock(task, found)
        new = agent._apply_once(fix, False, backup_dir)
        results = _svc._merge_repair_results(results, new)
        if not any(r.ok for r in new):
            break
        reply = (reply.rstrip() + "\n\n" + fix) if reply.strip() else fix
    return results, reply


# ARCH-24: explicit LoopServices DI (replaces the scattered
# _loop_attr/_agent_attr sys.modules lookups).
_svc = LoopServices()
_svc.register("_contract_errors", _contract_errors)
_svc.register("_dom_wanted", _dom_wanted)
_svc.register("_frontend_enabled", _frontend_enabled)
_svc.register("_frontend_errors", _frontend_errors)
_svc.register("_is_local_module", _is_local_module)
_svc.register("_journal_append", _journal_append)
_svc.register("_lang_changed", _lang_changed)
_svc.register("_lang_gates_enabled", _lang_gates_enabled)
_svc.register("_lang_source_files", _lang_source_files)
_svc.register("_lsp_gate_finish", _lsp_gate_finish)
_svc.register("_lsp_gate_texts", _lsp_gate_texts)
_svc.register("_merge_repair_results", _merge_repair_results)
_svc.register("_project_has_tests", _project_has_tests)
_svc.register("_pytest_no_tests_ran", _pytest_no_tests_ran)
_svc.register("_static_enabled", _static_enabled)
_svc.register("_static_errors", _static_errors)
_svc.register("_strip_carried_context", _strip_carried_context)
_svc.register("_task_named_tests", _task_named_tests)
_svc.register("_test_files_on_disk", _test_files_on_disk)
_svc.register("_test_run_consent", _test_run_consent)
_svc.register("_verify_command_missing", _verify_command_missing)
_svc.register("_web_files", _web_files)
