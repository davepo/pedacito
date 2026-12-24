"""Test discovery and test-impact analysis.

    cmd = detect_test_command(root, cfg)          # 'python -m pytest -q'
    tests = impacted_tests(index, ["src/db.py"])  # tests worth running first
    ok, out, how = run_impacted(index, cfg, ["src/db.py"])

`detect_test_command` finds the project's runner from its manifests, without
running anything. `impacted_tests` ranks the test files a change can break:
the tests named after the file, tests of the files that import or call it, and
test files that import it directly. `run_impacted` runs just those first (a
narrow `pytest FILE...` / `npm test -- FILE...` / `go test ./dir/...`), so a
weak model gets a verdict in seconds instead of minutes.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

from . import env_resolve, proc, sandbox, testlinks

_NPM_PLACEHOLDER = re.compile(r"no test specified", re.IGNORECASE)

# `node --test` exits 0 when it ran zero tests (a test file with no cases):
# green, but nothing was verified (item 10). TAP prints `# tests 0`, the
# spec reporter `ℹ tests 0`.
_NODE_ZERO_TESTS_RE = re.compile(r"(?m)^\s*(?:#|ℹ)\s*tests\s+0\s*$")

# Appended to a failing run's description when the command's recorded history
# shows it already failed before this run (baseline-aware verdicts, R2). The
# repair loop reads this marker to avoid chasing pre-existing breakage.
PRE_EXISTING_LABEL = "pre-existing failure (recorded before this run)"

# WP-8104: descriptions for runs that were deliberately NOT started. They are
# not test verdicts; `_run_tests` maps them to None (tests did not run).
DOC_ONLY_DESC = "doc-only change -- automated tests skipped"
NO_TEST_FILES_DESC = "no test files exist on disk yet -- test run skipped"

# Documentation-only paths: prose extensions, the conventional root legal /
# changelog files, and anything under docs/. An edit confined to these cannot
# change program behavior, so the test subprocess is skipped (WP-8104).
_DOC_ONLY_EXTS = frozenset({".md", ".markdown", ".txt", ".rst", ".adoc",
                            ".org"})
_DOC_ONLY_NAME_RE = re.compile(
    r"^(?:licen[cs]e|copying|notice|authors|contributors|changelog|changes"
    r"|news|readme)$", re.IGNORECASE)


def is_doc_only_change(changed: list[str] | None) -> bool:
    """True when EVERY changed path is documentation: a prose extension
    (.md/.txt/.rst/...), an extensionless LICENSE/CHANGELOG/README-style
    root file, or a file under docs/. An empty change list is not doc-only
    (nothing to skip for); one non-doc path makes the whole change
    code-bearing (`license_manager.py` is code, not a LICENSE)."""
    if not changed:
        return False
    for f in changed:
        p = str(f or "").replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        p = p.lstrip("/")
        if not p:
            return False
        parts = p.split("/")
        if parts[0].lower() == "docs":
            continue
        name = parts[-1]
        ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
        if ext in _DOC_ONLY_EXTS:
            continue
        if not ext and _DOC_ONLY_NAME_RE.match(name):
            continue
        return False
    return True


def has_test_files_on_disk(root) -> bool:
    """True when at least one actual test file exists (Python or JS/TS
    naming conventions). WP-8104: a scaffold goal that merely MENTIONS a
    test script in prose is not evidence a suite exists; test execution
    waits until a real test file is on disk."""
    root = Path(root)
    try:
        return bool(_py_test_files(root)) or _has_js_tests(root)
    except OSError:
        return False


def _runner_lacks_test_files(root: Path, base: str) -> bool:
    """True when the detected runner is a Python/JS one and the tree holds
    no test file it could collect. Other ecosystems (cargo, go, make, ...)
    are never second-guessed here. An explicit user `test_command` is the
    user's decision and is never skipped by this guard."""
    low = (base or "").lower()
    if "pytest" in low or "unittest" in low:
        return not _has_py_tests(root)
    if low.startswith(("node --test", "node -t")):
        return not _has_js_tests(root)
    if low.startswith(("npm test", "pnpm test", "yarn test")):
        return not (_has_js_tests(root) or _has_py_tests(root))
    return False


def _has(root: Path, *names: str) -> bool:
    return any((root / n).exists() for n in names)


# JS/TS test-file suffixes: `.test.` / `.spec.` plus one of these names a file
# a JS runner (Vitest/Jest/`node --test`) can collect. Broader than
# _JS_TEST_SUFFIXES below (which also accepts a bare `.ts` path) because a
# test FILE must carry the `.test.`/`.spec.` marker; the JSX/TSX forms a
# Vitest/Jest project uses are included.
_JS_TEST_FILE_SUFFIXES = (
    ".test.js", ".test.jsx", ".test.mjs", ".test.cjs",
    ".test.ts", ".test.tsx", ".test.mts", ".test.cts",
    ".spec.js", ".spec.jsx", ".spec.mjs", ".spec.cjs",
    ".spec.ts", ".spec.tsx", ".spec.mts", ".spec.cts",
)


def _has_js_tests(root: Path) -> bool:
    """True when the tree has a Node/Vitest/Jest-style test file (`.test.*`/
    `.spec.*` with a JS/TS extension) that a JS runner can collect. Scoped to
    the root (one level) plus `src/`, `tests/` and `test/` (recursive) so a
    `node_modules` tree is never walked."""
    def _found(base: Path, recurse: bool) -> bool:
        items = base.rglob("*") if recurse else base.glob("*")
        return any(p.is_file()
                   and p.name.lower().endswith(_JS_TEST_FILE_SUFFIXES)
                   for p in items)
    try:
        if _found(root, recurse=False):
            return True
        for sub in ("src", "tests", "test"):
            d = root / sub
            if d.is_dir() and _found(d, recurse=True):
                return True
    except OSError:
        return False
    return False


def _py_test_files(root: Path) -> list[Path]:
    """The tree's Python test files: both naming conventions a runner
    discovers (`test_*.py` and `*_test.py`), at the root or under tests/."""
    found: set[Path] = set()
    for pattern in ("test_*.py", "*_test.py",
                    "tests/**/test_*.py", "tests/**/*_test.py"):
        found.update(root.glob(pattern))
    return sorted(found)


def _has_py_tests(root: Path) -> bool:
    """True when the tree has Python test files pytest can collect."""
    return bool(_py_test_files(root))


_UNITTEST_IMPORT_RE = re.compile(
    r"(?m)^\s*(?:import\s+unittest\b|from\s+unittest\b)")
_PYTEST_WORD_RE = re.compile(r"\bpytest\b")


def _unittest_only(files: list[Path]) -> bool:
    """True when every test file runs on the stdlib unittest runner: it
    imports unittest, defines TestCase classes and never mentions pytest.
    Such a suite needs no pytest install at all -- the point on PEP 668
    systems (Arch/CachyOS), where pytest lives only inside a venv."""
    if not files:
        return False
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        if not _UNITTEST_IMPORT_RE.search(text):
            return False
        if "TestCase" not in text or _PYTEST_WORD_RE.search(text):
            return False
    return True


def _unittest_command() -> str:
    """The stdlib runner, discovering BOTH test naming conventions: bare
    `python -m unittest` globs only `test*.py` and would silently skip every
    `*_test.py` file. Double quotes survive sh and cmd.exe alike."""
    py = "python" if sys.platform == "win32" else "python3"
    return f'{py} -m unittest discover -p "*test*.py"'


def _python_test_command(root: Path) -> str:
    """A Python test command that can actually run HERE.

    A fresh project on a PEP 668 system has no .venv of its own and no PATH
    pytest (it sits inside Pedacito's venv), so a bare `pytest -q` dies with
    "command not found" -- which verify_and_fix classifies as an environment
    issue and skips, never running the suite. Prefer the project's own Python
    interpreter, then the stdlib runner for unittest-only suites, then a
    pytest importable by Pedacito's interpreter, and fall back to unittest
    rather than emit a command that cannot run."""
    for cand in (root / ".venv" / "bin" / "python",
                 root / ".venv" / "Scripts" / "python.exe",
                 root / "venv" / "bin" / "python",
                 root / "venv" / "Scripts" / "python.exe"):
        if cand.is_file():
            return f"{shlex.quote(str(cand))} -m pytest -q"
    if _unittest_only(_py_test_files(root)):
        return _unittest_command()
    resolved = env_resolve.resolve_environment(root)
    if resolved.python is not None:
        return f"{shlex.quote(str(resolved.python))} -m pytest -q"
    # Prefer the interpreter module form to a bare pytest executable: on
    # Windows, pytest.exe does not reliably put the project cwd on sys.path.
    # A PATH `python` is not necessarily the interpreter running Pedacito, so
    # probe the latter before naming it (BUG-1012).
    try:
        import importlib.util
        has_pytest = importlib.util.find_spec("pytest") is not None
    except Exception:
        has_pytest = False
    if has_pytest:
        return f"{shlex.quote(sys.executable)} -m pytest -q"
    return _unittest_command()


_JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts",
                          ".cts", ".tsx"})


def _one_language(changed: list[str]) -> str:
    """'py', 'js', 'rs', 'go', or '' when the change is mixed or has no clear
    language."""
    if not changed:
        return ""
    exts = {Path(f).suffix.lower() for f in changed}
    if exts == {".py"}:
        return "py"
    if exts and exts <= _JS_SUFFIXES:
        return "js"
    if exts == {".rs"}:
        return "rs"
    if exts == {".go"}:
        return "go"
    return ""


def _language_base(root: Path, changed: list[str], cfg, base: str) -> str:
    """The detected runner for the language the change actually belongs to.

    `detect_test_command` returns one command, and a package.json test script
    wins over pytest. In a mixed tree that meant a Python-only change was
    declared tested by `npm test`, which never sees the Python suite (and the
    receipt even named the .py file among the "impacted tests"). An explicit
    `test_command` remains the user's decision and is never overridden.
    """
    if (getattr(cfg, "test_command", "") or "").strip():
        return base
    lang = _one_language(changed)
    low = base.lower()
    if (lang == "py" and "pytest" not in low and "unittest" not in low
            and _has_py_tests(root)):
        return _python_test_command(root)
    if (lang == "js" and ("pytest" in low or "unittest" in low)
            and _has_js_tests(root)):
        return "node --test"
    return base


def detect_test_command(root, cfg=None) -> str:
    """The project's test command, or '' when none is evident. A configured
    `test_command` always wins."""
    explicit = (getattr(cfg, "test_command", "") or "").strip()
    if explicit:
        return explicit
    root = Path(root)
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            scripts = (json.loads(pkg.read_text(encoding="utf-8"))
                       .get("scripts") or {})
        except (OSError, ValueError):
            scripts = {}
        test = str(scripts.get("test") or "")
        if test and not _NPM_PLACEHOLDER.search(test):
            if _has(root, "pnpm-lock.yaml"):
                return "pnpm test"
            if _has(root, "yarn.lock"):
                return "yarn test"
            return "npm test"
    if _has(root, "Cargo.toml"):
        return "cargo test"
    if _has(root, "go.mod"):
        return "go test ./..."
    if _has_js_tests(root):
        # Zero-dependency Node projects (no package.json test script, or no
        # package.json at all) still have a runner: `node --test` discovers
        # *.test.js recursively since Node 18/20. Both game sessions had to
        # fabricate a package.json purely so detection would fire.
        return "node --test"
    py_markers = _has(root, "pytest.ini", "tox.ini", "conftest.py", "pyproject.toml",
                      "setup.cfg", "setup.py")
    if _has_py_tests(root) or (py_markers and (root / "tests").is_dir()):
        return _python_test_command(root)
    if _has(root, "Makefile", "makefile", "GNUmakefile"):
        for name in ("Makefile", "makefile", "GNUmakefile"):
            mk = root / name
            if mk.is_file():
                try:
                    if re.search(r"^test\s*:", mk.read_text(encoding="utf-8",
                                 errors="replace"), re.MULTILINE):
                        return "make test"
                except OSError:
                    pass
    if _has(root, "noxfile.py"):
        return "nox"
    if _has(root, "tox.ini"):
        return "tox"
    if _has(root, "Gemfile") and (root / "spec").is_dir():
        return "bundle exec rspec"
    if _has(root, "pom.xml"):
        return "mvn -q test"
    if _has(root, "build.gradle", "build.gradle.kts"):
        return "gradle test"
    if any(root.glob("*.sln")) or any(root.glob("*.csproj")):
        return "dotnet test"
    return ""


def impacted_tests(index, changed: list[str], limit: int = 12) -> list[tuple[str, str]]:
    """[(test file, why)] most relevant first for a set of changed files."""
    g = index.graph
    _, tests_map = testlinks.build_maps(index.files)
    all_tests = {f for f in index.files if testlinks.classify(f)[0]}
    # A test file CREATED by the apply that triggered this check is not in the
    # index yet (it is reindexed after the run). Classify the changed paths
    # too, so a brand-new test file still runs in the post-edit hook.
    all_tests |= {f for f in changed if testlinks.classify(f)[0]}
    out: dict[str, str] = {}

    def add(t: str, why: str) -> None:
        if t in all_tests and t not in out:
            # A deleted test file still rides in `changed` (and the stale
            # index); narrowing to it runs zero tests and exits 0 -- a false
            # green (BUG-222). Select only files that exist on disk.
            if not (Path(index.root) / t).is_file():
                return
            out[t] = why

    for f in changed:
        if f in all_tests:
            add(f, "changed itself")
    for f in changed:
        for t in testlinks.tests_of(f, tests_map):
            add(t, f"named after {posixpath.basename(f)}")
    for f in changed:
        for t in sorted(g.importers.get(f, ())):
            add(t, f"imports {posixpath.basename(f)}")
        for t in g.callers_files(f):
            add(t, f"calls into {posixpath.basename(f)}")
    for f in changed:
        for dep in sorted(g.dependents(f)):
            for t in testlinks.tests_of(dep, tests_map):
                add(t, f"tests {posixpath.basename(dep)}, which uses "
                       f"{posixpath.basename(f)}")
    # Transitive dependents (COVERAGE-1): a change deep in a package re-export
    # chain (reporting.py <- commands/__init__.py <- cli.py <- test_cli.py) is
    # only two hops from the test that exercises it through the public API, so
    # a one-hop walk misses it and the hook runs a suite that cannot see the
    # regression. Walk the impact graph to depth 2 and add those tests LAST:
    # `add` keeps the first reason and `limit` truncates the tail, so direct
    # links always win the slots and this only widens when there is room.
    for f in changed:
        impact = g.impact(f, depth=2)
        for dep in sorted(impact, key=lambda d: (impact[d], d)):
            if dep in all_tests:
                add(dep, f"transitively imports {posixpath.basename(f)}")
            for t in testlinks.tests_of(dep, tests_map):
                add(t, f"tests {posixpath.basename(dep)}, which transitively "
                       f"uses {posixpath.basename(f)}")
    return list(out.items())[:limit]


_JS_TEST_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")


def _js_tests(tests: list[str]) -> list[str]:
    """The entries in `tests` a JavaScript runner can actually execute."""
    return [t for t in tests if t.lower().endswith(_JS_TEST_SUFFIXES)]


def _js_runner(root: Path) -> str:
    """'vitest' | 'jest' | '' -- the JS test runner package.json names.

    Detection only (reads the manifest, runs nothing): a `vitest`/`jest`
    mention in the test script or dependencies lets `run_impacted` narrow to
    that runner directly instead of forwarding files through `npm test`."""
    try:
        text = (root / "package.json").read_text(
            encoding="utf-8", errors="replace").lower()
    except OSError:
        return ""
    if "vitest" in text:
        return "vitest"
    if "jest" in text:
        return "jest"
    return ""


def narrow_command(command: str, tests: list[str],
                   changed: list[str] | None = None) -> tuple[str, bool]:
    """(command, narrowed) -- `command` restricted to `tests` when the runner
    supports it; unchanged otherwise. `changed` (the files the task actually
    touched) is what makes cargo narrowing safe; see the cargo branch."""
    if not tests:
        return command, False
    low = command.lower()
    files = " ".join(shlex.quote(t) for t in tests)
    if "pytest" in low:
        return f"{command} {files}", True
    if low.startswith("node --test") or low == "node -t":
        # `node --test FILE...` runs exactly those files; non-JS entries in
        # `tests` (a mixed tree) would make the runner error, so filter.
        js = _js_tests(tests)
        if js:
            return f"{command} " + " ".join(shlex.quote(t) for t in js), True
        return command, False
    if "vitest" in low:
        # `vitest run FILE...` runs exactly those files (the `run` subcommand
        # keeps it out of watch mode). Non-JS entries would error, so filter.
        js = _js_tests(tests)
        if not js:
            return command, False
        base = command if re.search(r"\brun\b", low) else f"{command} run"
        return base + " " + " ".join(shlex.quote(t) for t in js), True
    if "jest" in low:
        # `jest --findRelatedTests FILE...` runs the suites related to the
        # given files. Non-JS entries would error, so filter.
        js = _js_tests(tests)
        if not js:
            return command, False
        return (command + " --findRelatedTests "
                + " ".join(shlex.quote(t) for t in js), True)
    if low.startswith(("npm test", "pnpm test", "yarn test")):
        # What runs behind `npm test` is whatever package.json declares, and
        # for a JS project that is a JS runner. Forwarding a Python or Rust
        # test path does not select anything: the runner cannot parse it, so
        # it reports that FILE as one more failing test and a green suite
        # turns red over a file it has no business running (BUG-805). Narrow
        # only with entries a JS runner can execute, and when none are left
        # keep the full suite rather than inventing failures.
        js = _js_tests(tests)
        if not js:
            return command, False
        sep = "" if low.startswith("yarn") else " --"
        return (f"{command}{sep} "
                + " ".join(shlex.quote(t) for t in js), True)
    if low.startswith("go test"):
        dirs = sorted({"./" + posixpath.dirname(t) if posixpath.dirname(t)
                       else "." for t in tests if t.endswith(".go")})
        if dirs:
            return "go test " + " ".join(d + "/..." if d != "." else "." for d in dirs), True
    if low.startswith("cargo test"):
        # #48: `cargo test --test NAME` runs ONLY that integration target --
        # the src unit tests and every other target are skipped. Narrowing is
        # sound only when the change is confined to top-level integration
        # tests (tests/*.rs): each is its own crate, so no other target can
        # be affected and the changed targets ARE the whole change. Unknown
        # `changed` (None), any src/manifest/helper change, or a command that
        # already selects targets keeps the full suite.
        if not changed:
            return command, False
        if re.search(r"--(?:test|lib|bins?|doc|examples?|bench(?:es)?|all-targets)"
                     r"(?:[\s=]|$)", command):
            return command, False
        stems = set()
        for f in changed:
            f = f.replace("\\", "/")
            if f.endswith(".rs") and posixpath.dirname(f) == "tests":
                stems.add(posixpath.basename(f)[:-3])
            else:
                return command, False
        return (command + " "
                + " ".join(f"--test {shlex.quote(s)}" for s in sorted(stems)),
                True)
    if low.startswith("bundle exec rspec"):
        return f"{command} {files}", True
    return command, False


def _argv(command: str) -> list[str]:
    try:
        return proc.split_command(command)
    except ValueError:
        return command.split()


# A pytest invocation, however it is spelled: `pytest -q`, `python -m pytest`,
# `py.test`, or a venv path ending in `pytest`/`pytest.exe`.
_PYTEST_RE = re.compile(r"(?:^|[\s\"'/\\])(?:py\.test|pytest)(?:\.exe)?\b", re.I)


def _is_pytest_command(command: str) -> bool:
    """True when `command` runs pytest, so the caller can inject a private
    basetemp (BUG-009)."""
    return bool(_PYTEST_RE.search(str(command or "")))


def _pytest_basetemp(scratch: str) -> str:
    """The `--basetemp` pytest gets inside a run's private scratch dir. It must
    NOT exist yet: pytest removes and recreates an existing basetemp, and a
    Windows Low-Integrity child cannot create anything in the Medium-Integrity
    temp root that holds the scratch dir (BUG-5108)."""
    return str(Path(scratch) / "basetemp")


def _pytest_temp_args(base: str) -> list[str]:
    """pytest flags that keep its `pytest-of-<user>` tree out of the project
    root: a private basetemp (in the system temp dir) and no retained tmp_path
    directories (BUG-009)."""
    return [f"--basetemp={base}", "-o", "tmp_path_retention_policy=none"]


def _pytest_temp_env(scratch: str) -> dict[str, str]:
    """Point the child's temp environment at the run's private scratch dir, so a
    test that reaches for `tempfile` directly also lands outside the project
    root (on Windows the sandbox child can only write Low-Integrity paths)."""
    return {"TMPDIR": scratch, "TMP": scratch, "TEMP": scratch}


def run_command(root, cfg, command: str, timeout: int | None = None, *,
                env: dict | None = None) -> tuple[bool, str]:
    """Run a test command as an argv (no shell) with the scrubbed environment;
    (passed, output). `env` replaces that environment (isolated shadow runs).

    Like `tool_run`/`tool_run_test`, a pytest invocation that aborts on project
    config (`addopts` / `required_plugins` naming a missing plugin, exit 4 or a
    plugin import error) is retried once with `-o addopts=` (plus env/flag
    overrides) so the post-edit impacted-test gate sees the real test verdict
    instead of a permanent collection_error. An explicit user override already
    present on the command is respected and never retried."""
    argv = _argv(command)
    if not argv:
        return False, "(empty test command)"
    timeout = int(timeout or getattr(cfg, "test_timeout", 300) or 300)
    # D14: the unattended-execution gate runs BEFORE the sandbox wrap (same
    # contract as tools.tool_run).
    try:
        from . import tools as tools_mod
        gate_err = tools_mod._run_gate(cfg, command, root)
    except Exception as exc:
        gate_err = f"ERROR: denied by policy: policy evaluation error: {exc}"
    if gate_err:
        return False, gate_err
    is_pytest = _is_pytest_command(command)
    plugin_retry_note = ""
    retry_flags: list[str] = []
    initial_rc = None
    allow_plugin_retry = is_pytest
    if is_pytest:
        try:
            from .tools import execution as execution_mod
            allow_plugin_retry = not execution_mod._argv_has_pytest_plugin_override(
                argv)
        except Exception:
            execution_mod = None
    else:
        execution_mod = None

    def _maybe_retry(rc, out, stopped, env_now, rerun):
        """One bounded retry for a pytest plugin/addopts startup failure."""
        nonlocal plugin_retry_note, retry_flags, initial_rc
        if (stopped or not allow_plugin_retry or execution_mod is None
                or not execution_mod._needs_pytest_plugin_retry(
                    rc, (out or "").strip())):
            return rc, out, stopped
        initial_rc = rc
        retry_flags, retry_env = execution_mod._pytest_plugin_retry_params(
            out or "", env_now)
        rc2, out2, stopped2 = rerun(retry_flags, retry_env)
        plugin_retry_note = (
            "[note: initial pytest run failed due to missing pytest "
            f"plugin/addopts (exit {initial_rc}); automatically retried "
            f"with `{' '.join(retry_flags)}`]")
        try:
            from . import events as events_mod
            events_mod.get(root, cfg).emit(
                "pytest_retry", command=str(command)[:200],
                initial_rc=int(initial_rc), flags=" ".join(retry_flags),
                note=plugin_retry_note)
        except Exception:
            pass
        return rc2, out2, stopped2

    from . import confinement
    strict_ctx = confinement.is_strict_context(cfg)
    if strict_ctx:
        resolved = env_resolve.resolve_environment(root)
        child_env = dict(env) if env is not None else \
            env_resolve.command_env(resolved, None)
        if is_pytest:
            # Keep pytest's temp tree out of the project; run_confined's
            # private TMPDIR already points at the confined temp directory.
            argv += ["-o", "tmp_path_retention_policy=none"]
        try:
            _backend = confinement.select_strict_backend().backend
        except Exception:
            _backend = "unavailable"
        box = f"strict confinement ({_backend})"
        cap = int(getattr(cfg, "max_shell_output_chars", 8000) or 8000) * 2

        def _run_confined(run_argv, run_env):
            res = confinement.run_confined(
                run_argv, root=Path(root), timeout=timeout, cwd=Path(root),
                env=run_env, cfg=cfg, max_output=cap)
            if res.status == "blocked":
                return None, (f"could not run `{command}`: "
                              f"{res.error or 'confinement-unavailable'}"), None
            if res.status in ("timeout", "cancelled", "unreaped", "error") \
                    or not res.launched:
                return res.rc, (res.output or res.error or ""), res.status
            return res.rc, res.output or "", ""

        rc, out, stopped = _run_confined(argv, child_env)
        if rc is None and stopped is None:
            return False, out
        rc, out, stopped = _maybe_retry(
            rc, out, stopped, child_env,
            lambda flags, retry_env: _run_confined(argv + flags, retry_env))
        if rc is None and stopped is None:
            return False, out
    else:
        try:
            argv, box = sandbox.wrap(argv, cfg, root)
        except sandbox.SandboxRefused as e:
            return False, f"could not run `{command}`: {e}"
        resolved = env_resolve.resolve_environment(root)
        # BUG-009: give pytest a private basetemp OUTSIDE the project root, so its
        # `pytest-of-<user>` tree never lands in the project (and never gets
        # indexed/checkpointed). The scratch dir is also a Windows sandbox writable
        # dir and the child's temp env, so the Low-Integrity child can write it.
        scratch = ""
        writable: tuple[Path, ...] = ()
        if is_pytest:
            scratch = tempfile.mkdtemp(prefix="pdc-pytest-")
            writable = (Path(scratch),)
            argv += _pytest_temp_args(_pytest_basetemp(scratch))
        child_env = dict(env) if env is not None else \
            env_resolve.command_env(resolved, cfg)
        if scratch:
            child_env.update(_pytest_temp_env(scratch))
        try:
            def _run_proc(run_argv, run_env):
                rc_, out_, stopped_, _el = proc.run(
                    run_argv, cwd=Path(root), timeout=timeout, idle_timeout=0,
                    max_output=int(getattr(cfg, "max_shell_output_chars", 8000) or 8000) * 2,
                    env=run_env,
                    windows_sandbox=sandbox.windows_sandbox_active(cfg, root=root),
                    sandbox_mode=sandbox.effective_sandbox_mode(cfg, root=root),
                    writable_dirs=writable,
                    bin_dirs=resolved.bin_dirs)
                return rc_, out_, stopped_

            rc, out, stopped = _run_proc(argv, child_env)
            rc, out, stopped = _maybe_retry(
                rc, out, stopped, child_env,
                lambda flags, retry_env: _run_proc(argv + flags, retry_env))
        finally:
            if scratch:
                shutil.rmtree(scratch, ignore_errors=True)
    if plugin_retry_note:
        out = (str(out or "").rstrip() + "\n" + plugin_retry_note).strip()
    # BUG-011: type the run outcome so autopsy can classify a test failure
    # (the auto/recipe `run_impacted` path never emitted `test_result` before).
    try:
        from . import tools as tools_mod
        tools_mod._emit_test_result(root, cfg, rc, stopped)
    except Exception:
        pass
    if box and rc not in (0, None) and not stopped:
        out += (f"\n[ran in a sandbox ({box}); a failure from a blocked write "
                "outside the project or no network is the sandbox, not the "
                "code]")
    if stopped == "error":
        return False, f"could not run `{command}`: {out}"
    if stopped:
        return False, f"`{command}` was stopped ({stopped}) after {timeout}s\n{out}"
    if (_is_pytest_command(command) and rc == 2
            and not re.search(
                r"(?m)\b\d+\s+(?:passed|failed|skipped|xfailed|xpassed)\b"
                r"|^FAILED\s+\S+::",
                out or "", re.IGNORECASE)):
        # Pytest uses exit 2 for startup/collection failures. Preserve that
        # distinction even when the runner's text has no normal summary.
        out = ("[pytest exited 2 before test verdicts were collected]\n"
               + (out or ""))
    try:
        from . import memory
        memory.observe_command(root, command, rc == 0, cfg, kind="test")
    except Exception:
        pass
    return rc == 0, out


def verdict_kind(ok: bool, output: str) -> str:
    """WP-8104: type a test-run outcome as 'passed', 'failed' or 'not_run'.

    A red run whose output names an infrastructure stop (missing binary,
    timeout, runner setup error, sandbox/policy refusal) never produced a
    test verdict: it is 'not_run' (the change stays UNVERIFIED), not a
    'failed' test the repair loop should chase. Only a red run with real
    test evidence is 'failed'."""
    if ok:
        return "passed"
    from . import test_classify
    if test_classify.classify_output_kind(output or ""):
        return "not_run"
    return "failed"


def impacted_base(root, cfg, changed: list[str]) -> str:
    """The unnarrowed runner `run_impacted` would use for `changed`, '' when no
    test command exists. A node rerun uses this same runner (WP-4105D)."""
    base = detect_test_command(root, cfg)
    if not base:
        return ""
    return _language_base(Path(root), changed, cfg, base)


def run_impacted(index, cfg, changed: list[str], *,
                 env: dict | None = None) -> tuple[bool, str, str]:
    """Run the tests a change can break: impacted ones first, then (if they
    pass and the command could be narrowed) nothing more -- the full suite is
    the user's `--verify`. Returns (passed, output, description). `env`
    replaces the child environment (shadow runs, §3.7)."""
    # WP-8104: a doc/README-only edit cannot break a test; skip the run.
    if is_doc_only_change(changed):
        return True, "", DOC_ONLY_DESC
    base = detect_test_command(index.root, cfg)
    if not base:
        return True, "", "no test command detected"
    picked = impacted_tests(index, changed)
    files = [t for t, _why in picked]
    base = _language_base(Path(index.root), changed, cfg, base)
    # WP-8104: a detected runner with zero test files on disk (a scaffold
    # whose package.json names `node --test` before any test was written)
    # would report a false green. Skip until a real test file exists; an
    # explicit user test_command is never overridden.
    if (not (getattr(cfg, "test_command", "") or "").strip()
            and _runner_lacks_test_files(Path(index.root), base)):
        return True, "", NO_TEST_FILES_DESC
    kept = files
    if "pytest" in base.lower():
        kept = [f for f in files if f.lower().endswith(".py")]
    elif base.lower().startswith(("node --test", "npm test", "pnpm test",
                                 "yarn test")):
        kept = _js_tests(files)
    # A generic JS runner (`npm test` / `node --test`) forwards files to
    # whatever package.json declares. When that manifest names Vitest or Jest,
    # narrow through the runner directly (`npx --no-install vitest run ...` /
    # `npx --no-install jest --findRelatedTests ...`) so the files actually
    # select tests. An explicit `test_command` is the user's decision and is
    # never overridden.
    if (kept and not (getattr(cfg, "test_command", "") or "").strip()
            and base.lower().startswith(("node --test", "npm test",
                                         "pnpm test", "yarn test"))):
        runner = _js_runner(Path(index.root))
        if runner == "vitest":
            base = "npx --no-install vitest"
        elif runner == "jest":
            base = "npx --no-install jest"
    cmd, narrowed = narrow_command(base, kept, changed=changed)
    why = ", ".join(f"{t} ({w})" for t, w in picked[:4])
    desc = (f"`{cmd}` -- impacted tests: {why}" if narrowed
            else f"`{cmd}` (full suite; could not narrow)")
    # Consult the recorded history BEFORE running: run_command updates the
    # ledger with this run's outcome, which would otherwise erase the very
    # baseline we are trying to compare against.
    started = getattr(cfg, "_run_started", None)
    was_failing = (_was_already_failing(index.root, cmd, before=started)
                   if started else _was_already_failing(index.root, cmd))
    if was_failing and any(f in files for f in changed):
        # The narrowed command names a test file THIS run rewrote: the
        # recorded baseline describes the old contents, so its failures
        # cannot be assumed pre-existing (BUG-206). Keep the verdict
        # edit-caused so repair sees the failures this run created.
        was_failing = False
    ok, out = (run_command(index.root, cfg, cmd, env=env) if env is not None
               else run_command(index.root, cfg, cmd))
    if not ok and was_failing:
        desc += f" -- {PRE_EXISTING_LABEL}"
    if ok and "node --test" in cmd and _NODE_ZERO_TESTS_RE.search(out or ""):
        desc += (" -- note: the runner reported 0 tests; an empty test file "
                 "passes without verifying anything")
    return ok, out, desc


def _was_already_failing(root, cmd: str,
                         before: float | None = None) -> bool:
    """The command's recorded history said it failed before `before` (the
    start of the current run; None = any history, the pre-BUG-1007 reading).
    A missing ledger or an unreadable root must never mask a real failure, so
    any error answers False (the verdict stays edit-caused)."""
    try:
        from . import memory
        return memory.command_was_failing(root, cmd, before=before)
    except Exception:
        return False
