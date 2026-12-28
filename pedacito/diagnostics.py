"""Project diagnostics: run the linter/type checker the repository already uses.

    ok, report = diagnostics.run(root, cfg, files=["src/app.py"])
    ok, report = diagnostics.run_changed(root, cfg, changed_files)

    baseline = diagnostics.quick_findings(root, files)   # before the task
    ...apply edits...
    new = diagnostics.new_findings(baseline, diagnostics.quick_findings(root, files))

A thin layer over tools that are already installed: nothing is bundled, and a
project with no detected checker is a no-op, not a failure. Checks run through
the bounded process runner (`proc`). Linting only the changed files keeps the
feedback short for small models. `quick_findings` is the cheap per-file pass
the post-edit feedback loop uses (one linter run per changed file; with no
linter installed, a syntax parse plus a conservative undefined-name check);
`new_findings` diffs it against a baseline
so only problems the edits introduced are reported back.

Detection (first match per language):

    Python   ruff check --output-format concise [files|.]; pyflakes, flake8;
             plus mypy or pyright when the project configures one, plus the
             zero-config `ty check` whenever the local binary exists
    JS/TS    package.json "lint" script, else tsc --noEmit when tsconfig
             exists (preferring a local `tsgo`/`tsc` binary over npx), else
             eslint on the given files

WP-9906: every sensor is resolved from a LOCAL binary (project venv,
sibling-interpreter dir, node_modules/.bin or PATH). Detection never invokes
npx and never downloads: `tsgo` (the native TypeScript compiler, a drop-in
`tsc` alias) runs directly from its own binary. `detected_sensors` returns
the structured inventory of what was found.
    Rust     cargo check --message-format short
    Go       go vet ./...
    Ruby     rubocop (only when a Gemfile/.rubocop.yml is present)
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import json
import os
import re
import shutil
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path

from . import env_resolve, proc


@dataclass(frozen=True)
class Check:
    label: str
    argv: list[str]


def _has(root: Path, name: str) -> bool:
    return (root / name).exists()


def _tool_bin_dirs(root=None, environment=None) -> tuple[Path, ...]:
    """Directories where a linter/type-checker may live for this invocation.

    Includes the resolved project environment bin dirs, the project's own
    ``.venv``/``venv`` bin directories, and the sibling bin directory of the
    Python interpreter running ``pdc``. That last one is what makes
    ``pdc diagnose`` find ``ruff``/``pyright`` installed in the same virtualenv
    as ``pdc`` even when the venv's ``bin`` is not on the caller's PATH.
    """
    dirs: list[Path] = []
    bin_name = "Scripts" if os.name == "nt" else "bin"

    def add(path) -> None:
        if path is None:
            return
        try:
            p = Path(path)
            if p.is_dir() and p not in dirs:
                dirs.append(p)
        except (OSError, ValueError, TypeError):
            pass

    if environment is not None:
        for d in getattr(environment, "bin_dirs", ()) or ():
            add(d)
        python = getattr(environment, "python", None)
        if python is not None:
            add(Path(python).parent)
        env_root = getattr(environment, "root", None)
        if env_root is not None:
            add(Path(env_root) / ".venv" / bin_name)
            add(Path(env_root) / "venv" / bin_name)
    if root is not None:
        try:
            rp = Path(root)
            add(rp / ".venv" / bin_name)
            add(rp / "venv" / bin_name)
        except (OSError, ValueError, TypeError):
            pass
    add(Path(sys.executable).parent)
    try:
        add(Path(sys.executable).resolve().parent)
    except OSError:
        pass
    try:
        add(sysconfig.get_path("scripts"))
    except Exception:
        pass
    try:
        add(Path(sys.prefix) / bin_name)
    except Exception:
        pass
    return tuple(dirs)


def _which(name: str, *, environment=None, root=None) -> str:
    if environment is not None:
        try:
            found = env_resolve.find_executable(environment, name)
        except Exception:
            found = None
        if found is not None:
            return str(found)
    for directory in _tool_bin_dirs(root, environment):
        try:
            found = shutil.which(name, path=str(directory))
        except TypeError:
            # 1-argument monkeypatched shutil.which stubs (tests/legacy)
            try:
                found = shutil.which(name)
            except (OSError, ValueError, TypeError):
                found = None
        except (OSError, ValueError):
            found = None
        if found:
            return str(found)
    try:
        return shutil.which(name) or ""
    except (OSError, ValueError, TypeError):
        return ""


def _which_in(name: str, environment: env_resolve.ResolvedEnvironment | None) -> str:
    """Call `_which(name, environment=..., root=...)`, falling back to a
    1-argument `_which` stub when a test monkeypatches it."""
    root = getattr(environment, "root", None)
    try:
        return _which(name, environment=environment, root=root)
    except TypeError:
        try:
            return _which(name, environment=environment)
        except TypeError:
            return _which(name)



def _with_tool_path(env: dict, root, environment) -> dict:
    """Return a copy of `env` whose PATH starts with the resolved tool dirs.

    `proc.run` only prepends bin dirs that are not already on PATH, so a
    sibling-interpreter dir added later could otherwise jump ahead of the
    project's own `.venv/bin`. Prepending here keeps project-first order.
    """
    out = dict(env or {})
    key = "PATH" if "PATH" in out else next(
        (k for k in out if str(k).upper() == "PATH"), "PATH")
    existing = [p for p in str(out.get(key) or "").split(os.pathsep) if p]
    dirs = [str(d) for d in
            (tuple(getattr(environment, "bin_dirs", ()) or ())
             + tuple(_tool_bin_dirs(root, environment)))]
    merged: list[str] = []
    for item in dirs + existing:
        if item not in merged:
            merged.append(item)
    out[key] = os.pathsep.join(merged)
    return out


def _py_typechecker_configured(root: Path, name: str) -> bool:
    if name == "mypy" and any(_has(root, n) for n in ("mypy.ini", ".mypy.ini")):
        return True
    if name == "pyright" and _has(root, "pyrightconfig.json"):
        return True
    for cfg in ("pyproject.toml", "setup.cfg", "tox.ini"):
        try:
            text = (root / cfg).read_text(encoding="utf-8")
        except OSError:
            continue
        if re.search(rf"^\[(tool\.)?{name}[\].]", text, re.M):
            return True
    return False


def _py_files(files: list[str] | None) -> list[str]:
    return [f for f in (files or []) if f.lower().endswith((".py", ".pyi"))]


def _project_py_files(root: Path) -> list[str]:
    """Project Python files, using the same ignore rules as the index.

    A project-wide check must never lint Pedacito's own state directory:
    checkpoints and backups are full copies of old sources, so a stale error
    there would make `pedacito diagnose` red forever even after the live file
    was fixed.
    """
    from .select import Matcher, select as select_files

    try:
        found = select_files([str(root)], root, Matcher.from_files(root),
                             exts={".py", ".pyi"})
    except Exception:
        return []
    return [p.relative_to(root).as_posix() for p in found if p.is_file()]


def _has_project_python_files(root: Path, *, max_entries: int = 2000,
                              max_depth: int = 4) -> bool:
    """Bounded probe for standalone Python projects without packaging files."""
    ignored = {".git", ".venv", "venv", "node_modules", ".pedacito"}
    seen = 0
    try:
        for current, dirs, files in os.walk(root):
            rel = Path(current).relative_to(root)
            depth = len(rel.parts)
            dirs[:] = [d for d in dirs if d not in ignored]
            if depth >= max_depth:
                dirs[:] = []
            seen += len(dirs) + len(files)
            if any(name.lower().endswith((".py", ".pyi")) for name in files):
                return True
            if seen >= max_entries:
                return False
    except OSError:
        return False
    return False


def _js_files(files: list[str] | None) -> list[str]:
    return [f for f in (files or [])
            if f.lower().endswith((".js", ".jsx", ".mjs", ".cjs", ".ts",
                                   ".tsx"))]


def _package_scripts(root: Path) -> dict:
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8"))
        return data.get("scripts") or {}
    except (OSError, ValueError):
        return {}


_ESLINT_CONFIG_FILES = (
    ".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json",
    ".eslintrc.yaml", ".eslintrc.yml", "eslint.config.js",
    "eslint.config.mjs", "eslint.config.cjs",
)


def _eslint_config_present(root: Path) -> bool:
    return any(_has(root, name) for name in _ESLINT_CONFIG_FILES)


_MISSING_TOOL_MARKERS = re.compile(
    r"(?:enoent|not found|command not found|cannot find module|"
    r"cannot find package|is not recognized as an internal or external "
    r"command|npx canceled due to missing packages)", re.I)
_LINT_TOOL_NAMES = ("eslint", "biome", "oxlint", "tslint", "stylelint",
                    "jshint", "standard", "prettier")
_LINT_TOOL_NAME_RE = re.compile(
    r"\b(?:" + "|".join(_LINT_TOOL_NAMES) + r")\b", re.I)
_GENERIC_LINT_TOOL = "the configured lint tool"


def _missing_lint_tool(out: str) -> str:
    """The lint binary a failed run could not start, or ''.

    B9: a model added `"lint": "eslint ."` to package.json without installing
    eslint, and the resulting `sh: 1: eslint: not found` failed every work
    package. A missing toolchain is unavailable/skipped, exactly like tsc,
    cargo and go -- not a lint finding about the code."""
    text = str(out or "")
    low = text.lower()
    if not _MISSING_TOOL_MARKERS.search(text):
        return ""
    match = _LINT_TOOL_NAME_RE.search(text)
    if match:
        return match.group(0).lower()
    if "npx canceled due to missing packages" in low:
        return _GENERIC_LINT_TOOL
    if "enoent" in low or "command not found" in low \
            or "not found" in low:
        return _GENERIC_LINT_TOOL
    return ""


def _eslint_available(root: Path, environment=None) -> bool:
    """True when ESLint is actually usable for this project (WP-8522 /
    BUG-006): installed locally under ``node_modules/.bin``, declared in
    ``package.json`` (``dependencies``/``devDependencies``), or an explicit
    eslint config plus a global ``eslint`` binary.

    A zero-dependency vanilla JS repo has none of these, so ``npx
    --no-install eslint`` would only fail with ``npx canceled due to missing
    packages`` -- the check must be skipped cleanly, never run and failed.
    """
    bin_dir = root / "node_modules" / ".bin"
    for name in ("eslint", "eslint.cmd", "eslint.exe"):
        try:
            if (bin_dir / name).exists():
                return True
        except OSError:
            continue
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    deps = {**(data.get("dependencies") or {}),
            **(data.get("devDependencies") or {})}
    if "eslint" in deps:
        return True
    if _eslint_config_present(root) and _which_in("eslint", environment):
        return True
    return False


def _ruff_check_argv(targets, *, quiet: bool = False) -> list[str]:
    """The project-configured ``ruff check`` argv shared by `detect` (the
    `pedacito diagnose` gate) and `_quick_python` (the post-edit lint).

    BUG-005: both must use the SAME rule selection -- the project's ruff config
    (I001, F401, ... included), never an isolated `--select` subset -- so a green
    `ask --apply` cannot leave `pedacito diagnose` red on a rule the post-edit
    lint never ran. The post-edit path baseline-diffs these findings, so only
    problems an edit introduces fail it. `--quiet` only suppresses ruff's
    "All checks passed!" banner; it changes no rules."""
    argv = ["ruff", "check"]
    if quiet:
        argv.append("--quiet")
    argv += ["--output-format", "concise", *targets]
    return argv


def detect(root, files: list[str] | None = None, *,
           environment=None) -> list[Check]:
    """The checks applicable to this project (or these files)."""
    root = Path(root)
    if environment is None:
        environment = env_resolve.resolve_environment(root)
    checks: list[Check] = []
    files = list(files or [])

    py_targets = _py_files(files)
    python_project = bool(py_targets) or any(
        _has(root, n) for n in ("pyproject.toml", "setup.py", "setup.cfg",
                                "requirements.txt", "Pipfile")) \
        or _has_project_python_files(root)
    if python_project:
        targets = py_targets or _project_py_files(root)
        if targets and _which_in("ruff", environment):
            checks.append(Check("ruff", _ruff_check_argv(targets)))
        elif targets and _which_in("pyflakes", environment):
            checks.append(Check("pyflakes", ["pyflakes", *targets]))
        elif targets and _which_in("flake8", environment):
            checks.append(Check("flake8", ["flake8", *targets]))
        # a type checker only when the project configured one (an unconfigured
        # run on a whole tree is mostly noise a small model then chases)
        if targets and _py_typechecker_configured(root, "mypy") \
                and _which_in("mypy", environment):
            checks.append(Check("mypy", ["mypy", "--no-error-summary",
                                         "--no-color-output", *targets]))
        elif targets and _py_typechecker_configured(root, "pyright") \
                and _which_in("pyright", environment):
            checks.append(Check("pyright", ["pyright", *targets]))
        # WP-9906: `ty` needs no project config -- when its local binary
        # exists it always runs as a deterministic post-edit type check.
        if targets and _which_in("ty", environment):
            checks.append(Check("ty", ["ty", "check", *targets]))

    if _has(root, "package.json"):
        scripts = _package_scripts(root)
        if scripts.get("lint") and _which_in("npm", environment):
            checks.append(Check("npm lint", ["npm", "run", "lint", "--silent"]))
        elif _has(root, "tsconfig.json"):
            tsgo = _which_in("tsgo", environment)
            if tsgo:
                # WP-9906: a local tsgo (the native tsc alias) runs directly
                # from its own binary -- never via npx, never a download.
                checks.append(Check("tsgo", ["tsgo", "--noEmit"]))
            elif _which_in("npx", environment):
                checks.append(Check("tsc", ["npx", "--no-install", "tsc",
                                            "--noEmit"]))
        elif _js_files(files) and _which_in("npx", environment) \
                and _eslint_available(root, environment):
            checks.append(Check("eslint", ["npx", "--no-install", "eslint",
                                           *_js_files(files)]))

    if _has(root, "Cargo.toml") and _which_in("cargo", environment):
        checks.append(Check("cargo check", ["cargo", "check",
                                            "--message-format", "short"]))
    if _has(root, "go.mod") and _which_in("go", environment):
        checks.append(Check("go vet", ["go", "vet", "./..."]))
    if (_has(root, "Gemfile") or _has(root, ".rubocop.yml")) \
            and _which("rubocop", environment=environment):
        checks.append(Check("rubocop", ["rubocop", "--format", "simple"]))
    return checks


# WP-9906: the local verification sensors, with their structured kind and
# activation mode. `configured-only` sensors (mypy/pyright) still run only
# when the project configures them; every entry is resolved from a local
# binary (project venv, sibling interpreter dir or PATH) and never downloaded.
_SENSOR_SPECS = (
    ("ty", "type_checker", "zero-config"),
    ("ruff", "linter", "zero-config"),
    ("mypy", "type_checker", "configured-only"),
    ("pyright", "type_checker", "configured-only"),
    ("tsgo", "type_checker", "zero-config"),
    ("tsc", "type_checker", "zero-config"),
)


def detected_sensors(root, *, environment=None) -> list[dict]:
    """Structured, zero-download inventory of locally installed sensors.

    Returns one dict per known sensor (WP-9906)::

        {"name": "ty", "kind": "type_checker", "activation": "zero-config",
         "path": "/…/.venv/bin/ty", "available": True, "source": "local",
         "downloads": 0, "network_calls": 0}

    Resolution reuses `_which` (project venv helpers + PATH); detection never
    invokes npx, never probes the network and never downloads anything. An
    entry with `available: False` simply names an uninstalled sensor.
    """
    root = Path(root)
    if environment is None:
        try:
            environment = env_resolve.resolve_environment(root)
        except Exception:
            environment = None
    env_root = getattr(environment, "root", None)
    out: list[dict] = []
    for name, kind, activation in _SENSOR_SPECS:
        try:
            path = _which(name, environment=environment, root=env_root)
        except TypeError:
            # 1-argument `_which` stubs (tests/legacy)
            try:
                path = _which(name)
            except Exception:
                path = ""
        out.append({
            "name": name,
            "kind": kind,
            "activation": activation,
            "path": str(path or ""),
            "available": bool(path),
            "source": "local",
            "downloads": 0,
            "network_calls": 0,
        })
    return out


def run(root, cfg=None, files: list[str] | None = None, *,
        environment=None) -> tuple[bool, str]:
    """Run every detected check. Returns (passed, report). No detected
    checker is a pass: absence of a linter must not fail a task.

    The structured TS/JS/Rust/Go checks (tsc, eslint, cargo check, go vet) are
    delegated to :mod:`pedacito.lang_gates` (WP-5105), which parses their
    output into normalized diagnostics; the `detect`/`run` contract (labels,
    (passed, report) shape, output cap) is preserved."""
    root = Path(root)
    if environment is None:
        environment = env_resolve.resolve_environment(root)
    checks = detect(root, files, environment=environment)
    missing = _missing_lang_tools(root, files, environment=environment)
    if not checks and not missing:
        return True, ("No linter/type checker detected (looked for ruff, "
                      "pyflakes, flake8, mypy, pyright, ty, npm lint, tsc, "
                      "tsgo, cargo, go vet, rubocop).")
    timeout = int(getattr(cfg, "diagnostics_timeout", 90) or 90)
    cap = int(getattr(cfg, "max_diagnostics_chars", 8000) or 8000)
    child_env = _with_tool_path(
        env_resolve.command_env(environment, cfg), root, environment)
    tool_bins = tuple(getattr(environment, "bin_dirs", ()) or ())
    ok = True
    chunks: list[str] = []
    raw_checks = [c for c in checks if c.label not in _LANG_CHECK_LABELS]
    lang_checks = [c for c in checks if c.label in _LANG_CHECK_LABELS]
    for check in raw_checks:
        rc, out, stopped, secs = proc.run(
            check.argv, cwd=root, timeout=timeout, idle_timeout=0,
            max_output=cap, env=child_env,
            bin_dirs=tool_bins)
        bad = stopped in ("timeout", "error") or (rc not in (0, None))
        if bad and check.label == "npm lint":
            missing_tool = _missing_lint_tool(out)
            if missing_tool:
                # B9: the script exists but its binary does not. Report it as
                # unavailable (like a missing tsc/cargo/go), not a failure of
                # every work package.
                chunks.append(f"CHECK {check.label}: UNAVAILABLE "
                              f"({missing_tool} not installed) ({secs:.1f}s)")
                continue
        if bad:
            ok = False
        status = "PASS" if not bad else (
            "TIMEOUT" if stopped == "timeout" else "FAIL")
        chunks.append(f"CHECK {check.label}: {status} ({secs:.1f}s)")
        body = (out or "").strip()
        if body:
            chunks.append(body)
        if bad and stopped == "timeout":
            chunks.append(f"(stopped after {timeout}s)")
    if lang_checks:
        lang_ok, lang_chunks = _run_lang_checks(
            root, cfg, files, environment=environment, cap=cap)
        ok = ok and lang_ok
        chunks.extend(lang_chunks)
    reported = {c.split(":", 1)[0] for c in chunks if c.startswith("CHECK ")}
    for tool in missing:
        label = _LANG_TOOL_LABELS.get(tool, tool)
        if f"CHECK {label}" not in reported:
            chunks.append(f"CHECK {label}: UNAVAILABLE (not installed)")
    report = "\n".join(chunks).strip()
    if len(report) > cap:
        report = report[:cap].rstrip() + "\n[... diagnostics truncated]"
    return ok, report


# The structured non-Python checks `detect` names that `run` delegates to
# lang_gates (WP-5105). `npm lint` and `rubocop` stay on the raw path.
_LANG_CHECK_LABELS = frozenset({"tsc", "eslint", "cargo check", "go vet"})
_LANG_TOOL_LABELS = {"tsc": "tsc", "biome": "biome", "eslint": "eslint",
                     "cargo": "cargo check", "go_vet": "go vet"}
_LANG_GATE_EXTS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts",
                   ".cts", ".rs", ".go")


def _project_lang_files(root: Path, cap: int = 500) -> list[str]:
    """A bounded walk of the project's non-Python source files, for a
    whole-project structured check when no explicit files were given."""
    skip = {".git", ".venv", "venv", "node_modules", "__pycache__",
            ".pedacito", ".tox", ".nox", "target", "dist", "build", "vendor"}
    out: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in skip and not d.startswith("."))
            for fname in sorted(filenames):
                if fname.lower().endswith(_LANG_GATE_EXTS):
                    out.append((Path(dirpath) / fname)
                               .relative_to(root).as_posix())
                    if len(out) >= cap:
                        return out
    except OSError:
        return out
    return out


def _run_lang_checks(root, cfg, files, *, environment=None,
                     cap: int = 8000) -> tuple[bool, list[str]]:
    """Delegate the structured TS/JS/Rust/Go checks to lang_gates and render
    them in the same `CHECK label: STATUS` shape `run` uses. A missing or
    broken toolchain is reported, never raised; unavailable is not a failure."""
    try:
        from . import lang_gates
    except Exception:
        return True, []
    changed = [str(f) for f in (files or [])
               if str(f).lower().endswith(_LANG_GATE_EXTS)]
    if not changed:
        changed = _project_lang_files(Path(root))
    if not changed:
        return True, []
    try:
        results = lang_gates.run_lang_gates(
            Path(root), changed, cfg=cfg, environment=environment)
    except Exception:
        return True, []
    ok = True
    chunks: list[str] = []
    for res in results:
        label = _LANG_TOOL_LABELS.get(res.tool, res.tool)
        if res.status == "passed":
            status = "PASS"
        elif res.status == "unavailable":
            missing = _missing_lint_tool(res.raw_summary)
            # B9's generic "the configured lint tool" wording describes a
            # package.json lint script and must not leak into tsc/cargo/go,
            # whose own "not found" summary already says "not installed".
            if missing and missing in _LINT_TOOL_NAMES:
                status = f"UNAVAILABLE ({missing} not installed)"
            elif "not found" in (res.raw_summary or ""):
                status = "UNAVAILABLE (not installed)"
            else:
                status = "UNAVAILABLE"
        elif res.status == "timeout":
            status = "TIMEOUT"
            ok = False
        else:
            status = "FAIL"
            ok = False
        chunks.append(f"CHECK {label}: {status} ({res.elapsed_s:.1f}s)")
        if res.status == "failed":
            lines = [f"{d.file}:{d.line}:{d.col}: "
                     + (f"[{d.code}] " if d.code else "") + d.message
                     for d in res.diagnostics]
            body = "\n".join(lines).strip()
            if body:
                chunks.append(body[:cap])
        elif res.status == "unavailable" and res.raw_summary:
            chunks.append(f"({res.raw_summary})")
    return ok, chunks



_LANG_TOOL_BINARIES = {"tsc": "tsc", "biome": "biome", "eslint": "eslint",
                       "cargo": "cargo", "go_vet": "go"}
_JS_EXTS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")


def _missing_lang_tools(root: Path, files: list[str] | None, *,
                        environment=None) -> list[str]:
    """The TS/JS, Rust and Go checkers the project's sources call for whose
    binary is not installed (BUG-5119). Resolves the same tools `lang_gates`
    would and never runs one, so an absent toolchain shows up in `diagnose` as
    an informational line instead of silence. Keys are `_LANG_TOOL_LABELS`."""
    from . import lang_gates
    if files is None:
        changed = _project_lang_files(root)
    else:
        changed = [str(f) for f in files
                   if str(f).lower().endswith(_LANG_GATE_EXTS)]
    suffixes = {Path(f).suffix.lower() for f in changed}
    wanted: list[str] = []
    if suffixes & set(_JS_EXTS):
        # a local tsgo is the tsc alias: when it is installed the structured
        # tsc gate is superseded and must not be reported missing (WP-9906)
        if (root / "tsconfig.json").is_file() \
                and not _which_in("tsgo", environment):
            wanted.append("tsc")
        if (root / "biome.json").is_file() or (root / "biome.jsonc").is_file():
            wanted.append("biome")
        else:
            wanted.append("eslint")
    if ".rs" in suffixes and (root / "Cargo.toml").is_file():
        wanted.append("cargo")
    if ".go" in suffixes and (root / "go.mod").is_file():
        wanted.append("go_vet")
    return [tool for tool in wanted
            if lang_gates._resolve_cmd(_LANG_TOOL_BINARIES[tool],
                                       environment) is None]


def run_changed(root, cfg, changed: list[str] | None = None, *,
                environment=None) -> tuple[bool, str]:
    """Convenience wrapper for the automatic post-edit check."""
    return run(root, cfg, files=list(changed or []), environment=environment)


# ---------------------------------------------------------------------------
# Quick per-file checks + baseline diff (the post-edit feedback loop)
# ---------------------------------------------------------------------------
# Per-file timeout: this runs inline after every applied edit, so it must stay
# far below the project-wide diagnostics_timeout.
_QUICK_TIMEOUT = 30

# "path:12:3:" / "path:12:" prefixes and bare "line 12" mentions: positions
# shift when lines are inserted above, so the baseline diff ignores them.
_POS_PREFIX_RE = re.compile(r"^\S+?:\d+(?::\d+)?:\s*")
_LINE_WORD_RE = re.compile(r"\bline \d+\b")


def _norm_finding(line: str) -> str:
    """A finding with its positions erased, for baseline comparison."""
    s = _POS_PREFIX_RE.sub("", line.strip())
    s = _LINE_WORD_RE.sub("line N", s)
    return s.strip() or line.strip()


# Names that always resolve: the builtins plus the module dunders the import
# system injects (__path__ only exists in a package's __init__, but a static
# check cannot know which file it is looking at).
_ALWAYS_DEFINED = set(vars(builtins)) | {
    "__name__", "__file__", "__doc__", "__package__", "__spec__",
    "__loader__", "__builtins__", "__debug__", "__path__",
}

# The undefined-name pass reports at most this many findings per file; a file
# over the cap is a fragment, not a lint problem, and the note says so.
_MAX_UNDEFINED = 40


class _Scope:
    """One Python namespace: module, function/lambda, class body, or the
    private scope of a comprehension."""
    __slots__ = ("bindings", "kind", "loads", "parent")

    def __init__(self, kind: str, parent: _Scope | None):
        self.kind = kind
        self.parent = parent
        self.bindings: set[str] = set()
        self.loads: list[tuple[str, int, int]] = []   # name, line, col


def _undefined_names(tree: ast.AST, rel: str) -> list[str]:
    """A mini-pyflakes limited to the highest-signal check: a name that is
    loaded but bound nowhere in its scope chain and is no builtin -- the
    NameError class `ast.parse` waves through. Only used when no real linter
    is installed.

    Deliberately conservative, because these findings gate edits and a false
    alarm costs a whole repair round: files with a star-import or an
    eval/exec are skipped outright (names can arrive dynamically there),
    augmented assignments and `del` count as bindings, argument annotations
    are never checked, and a `nonlocal` name is never reported anywhere.
    Resolution is deferred until the whole tree is walked, so forward
    references (a helper defined below its first caller) are fine. Finding
    lines keep the `rel:line:col:` prefix the linters use."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) \
                and any(a.name == "*" for a in node.names):
            return []
        if isinstance(node, ast.Name) and node.id in ("eval", "exec") \
                and isinstance(node.ctx, ast.Load):
            return []

    scopes: list[_Scope] = []
    nonlocal_pass: set[str] = set()
    module = _Scope("module", None)
    scopes.append(module)

    def _enclosing_func(sc: _Scope) -> _Scope:
        while sc is not None and sc.kind not in ("module", "function"):
            sc = sc.parent
        return sc or module

    class _Visitor(ast.NodeVisitor):
        def __init__(self):
            self.scope = module

        def _push(self, kind: str) -> _Scope:
            outer = self.scope
            self.scope = _Scope(kind, outer)
            scopes.append(self.scope)
            return outer                      # caller restores it on pop

        # --- bindings -----------------------------------------------------
        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load):
                self.scope.loads.append(
                    (node.id, node.lineno, node.col_offset))
            else:
                self.scope.bindings.add(node.id)      # Store and Del

        def visit_NamedExpr(self, node):
            self.visit(node.value)
            # a walrus inside a comprehension leaks into the enclosing
            # function scope (CPython semantics)
            if isinstance(node.target, ast.Name) and self.scope.kind == "comp":
                _enclosing_func(self.scope).bindings.add(node.target.id)
            self.visit(node.target)

        def visit_Global(self, node):
            module.bindings.update(node.names)

        def visit_Nonlocal(self, node):
            nonlocal_pass.update(node.names)

        def visit_Import(self, node):
            for a in node.names:
                self.scope.bindings.add(a.asname or a.name.split(".")[0])

        def visit_ImportFrom(self, node):
            for a in node.names:
                if a.name != "*":
                    self.scope.bindings.add(a.asname or a.name)

        def visit_ExceptHandler(self, node):
            if node.name:
                self.scope.bindings.add(node.name)
            self.generic_visit(node)

        def _bind_pattern(self, pattern):
            """Capture names of a match-statement pattern (py3.10+)."""
            name = getattr(pattern, "name", None)
            if isinstance(name, str):
                self.scope.bindings.add(name)
            rest = getattr(pattern, "rest", None)
            if isinstance(rest, str):
                self.scope.bindings.add(rest)
            for child in ast.iter_child_nodes(pattern):
                self._bind_pattern(child)

        def visit_Match(self, node):
            self.visit(node.subject)
            for case in node.cases:
                self._bind_pattern(case.pattern)
                self.generic_visit(case.pattern)   # value expressions load
                if case.guard:
                    self.visit(case.guard)
                for stmt in case.body:
                    self.visit(stmt)

        def _bind_type_params(self, node):
            for tp in getattr(node, "type_params", None) or []:
                name = getattr(tp, "name", None)
                if isinstance(name, str):
                    self.scope.bindings.add(name)
                self.generic_visit(tp)             # bounds/defaults load

        def _bind_args(self, args):
            for a in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                self.scope.bindings.add(a.arg)
            if args.vararg:
                self.scope.bindings.add(args.vararg.arg)
            if args.kwarg:
                self.scope.bindings.add(args.kwarg.arg)

        # --- scope creators ------------------------------------------------
        def visit_FunctionDef(self, node):
            self._function(node)

        def visit_AsyncFunctionDef(self, node):
            self._function(node)

        def _function(self, node):
            self.scope.bindings.add(node.name)
            # decorators, defaults and the return annotation are evaluated in
            # the ENCLOSING scope, at def time
            for deco in node.decorator_list:
                self.visit(deco)
            for default in (*node.args.defaults,
                            *(d for d in node.args.kw_defaults if d)):
                self.visit(default)
            if node.returns:
                self.visit(node.returns)
            outer = self._push("function")
            self._bind_type_params(node)
            self._bind_args(node.args)
            for stmt in node.body:
                self.visit(stmt)
            self.scope = outer

        def visit_ClassDef(self, node):
            self.scope.bindings.add(node.name)
            for deco in node.decorator_list:
                self.visit(deco)
            for base in node.bases:
                self.visit(base)
            for kw in node.keywords:
                self.visit(kw.value)
            outer = self._push("class")
            self._bind_type_params(node)
            for stmt in node.body:
                self.visit(stmt)
            self.scope = outer

        def visit_Lambda(self, node):
            for default in (*node.args.defaults,
                            *(d for d in node.args.kw_defaults if d)):
                self.visit(default)
            outer = self._push("function")
            self._bind_args(node.args)
            self.visit(node.body)
            self.scope = outer

        def _comprehension(self, node, elts):
            outer = self._push("comp")
            for gen in node.generators:
                self.visit(gen.iter)
                self.visit(gen.target)
                for cond in gen.ifs:
                    self.visit(cond)
            for elt in elts:
                self.visit(elt)
            self.scope = outer

        def visit_ListComp(self, node):
            self._comprehension(node, [node.elt])

        def visit_SetComp(self, node):
            self._comprehension(node, [node.elt])

        def visit_GeneratorExp(self, node):
            self._comprehension(node, [node.elt])

        def visit_DictComp(self, node):
            self._comprehension(node, [node.key, node.value])

        def visit_TypeAlias(self, node):           # py3.12+ `type X = ...`
            self.visit(node.name)
            self._bind_type_params(node)
            self.visit(node.value)

    _Visitor().visit(tree)

    def _resolves(name: str, sc: _Scope) -> bool:
        if name in nonlocal_pass:
            return True
        cur: _Scope | None = sc
        while cur is not None:
            if name in cur.bindings:
                return True
            cur = cur.parent
            # a class body is not part of the lookup chain of the scopes
            # nested inside it (methods cannot see class attributes)
            while cur is not None and cur.kind == "class":
                cur = cur.parent
        return name in _ALWAYS_DEFINED

    hits: list[tuple[int, int, str]] = []
    for sc in scopes:
        for name, lineno, col in sc.loads:
            if not _resolves(name, sc):
                hits.append((lineno, col,
                             (f"{rel}:{lineno}:{col + 1}: undefined name "
                              f"'{name}'")))
    hits.sort()
    found = [h[2] for h in hits]
    if len(found) > _MAX_UNDEFINED:
        found = found[:_MAX_UNDEFINED] + [
            (f"{rel}:0: ... and {len(found) - _MAX_UNDEFINED} more undefined "
             "names -- the file looks like a fragment; re-read the original "
             "and restore the missing parts")]
    return found


def _quick_python(root: Path, rel: str, *, environment=None) -> list[str]:
    """One Python file: the first installed linter run on just that file,
    else a plain ast.parse plus the conservative undefined-name pass.
    Finding lines keep their `rel:line:col:` prefix."""
    if environment is None:
        environment = env_resolve.resolve_environment(root)
    # BUG-005: ruff uses the SAME project-configured rule selection as
    # `detect()` (`pedacito diagnose`), via the shared `_ruff_check_argv`, so
    # the post-edit lint and diagnose can never disagree on which rules run.
    # --quiet only suppresses ruff's "All checks passed!" banner: a clean file
    # must produce zero findings.
    for name, argv in (("ruff", _ruff_check_argv([rel], quiet=True)),
                       ("pyflakes", ["pyflakes", rel]),
                       ("flake8", ["flake8", rel])):
        if not _which_in(name, environment):
            continue
        rc, out, stopped, _secs = proc.run(
            argv, cwd=root, timeout=_QUICK_TIMEOUT,
            idle_timeout=0, max_output=20000,
            env=_with_tool_path(
                env_resolve.command_env(environment, None),
                root, environment),
            bin_dirs=tuple(getattr(environment, "bin_dirs", ()) or ()))
        if stopped in ("timeout", "error"):
            return []          # an unusable linter must not block edits
        if rc == 0:
            return []          # exit 0 means no violations, whatever it logged
        return [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    try:
        src = (root / rel).read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except SyntaxError as e:
        return [f"{rel}:{e.lineno or 0}: syntax error: {e.msg} (line {e.lineno})"]
    except (OSError, ValueError):
        return []
    return _undefined_names(tree, rel)


def _quick_js(root: Path, rel: str) -> list[str]:
    """One JS/TS file: the tree-sitter syntax check used by edits._validate."""
    from .chunker_ts import LANG_BY_EXT, TS_AVAILABLE, has_syntax_error
    lang = LANG_BY_EXT.get(Path(rel).suffix.lower())
    if not lang or not TS_AVAILABLE:
        return []
    try:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    bad, lineno = has_syntax_error(text, lang)
    if bad:
        return [(f"{rel}:{lineno or 0}: syntax error (parse failed, "
                 f"line {lineno})")]
    return []


# ---------------------------------------------------------------------------
# First-edit static checks: unreachable output, deleted existing behavior and
# truthfulness of success claims (WP15)
# ---------------------------------------------------------------------------

_TERMINATOR_NODES = (ast.Return, ast.Raise, ast.Break, ast.Continue)


def unreachable_statements(tree: ast.AST, rel: str) -> list[str]:
    """Statements that can never execute because a sibling terminator (return,
    raise, break, continue) precedes them in the same block. Catches the
    "valid first return plus leftover second return" rewrite (R05 trial 07)
    even when no linter is installed."""
    found: list[tuple[int, int, str]] = []
    seen: set[tuple[int, int]] = set()
    for node in ast.walk(tree):
        for _field, value in ast.iter_fields(node):
            if not isinstance(value, list) or not value:
                continue
            if not all(isinstance(item, ast.stmt) for item in value):
                continue
            terminator = ""
            for stmt in value:
                if terminator:
                    key = (int(getattr(stmt, "lineno", 0) or 0),
                           int(getattr(stmt, "col_offset", 0) or 0))
                    if key not in seen:
                        seen.add(key)
                        msg = (f"{rel}:{key[0]}:{key[1] + 1}: unreachable "
                               f"statement after {terminator}")
                        found.append((key[0], key[1], msg))
                    continue
                if isinstance(stmt, _TERMINATOR_NODES):
                    terminator = type(stmt).__name__.lower()
    found.sort()
    return [item[2] for item in found]


_PY_SNAPSHOT_SKIP = frozenset({
    ".git", ".hg", ".svn", ".pedacito", ".venv", "venv", "env",
    "node_modules", "__pycache__", "dist", "build", ".pytest_cache",
    ".ruff_cache", ".mypy_cache", "target",
})


def _snapshot_walk_files(root: Path, cap: int = 5000) -> list[str]:
    out: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in _PY_SNAPSHOT_SKIP)
            for name in sorted(filenames):
                if name.lower().endswith((".py", ".pyi")):
                    try:
                        rel = (Path(dirpath) / name).relative_to(
                            root).as_posix()
                    except ValueError:
                        continue
                    out.append(rel)
                    if len(out) >= cap:
                        return out
    except OSError:
        return out
    return out


def _behavior_symbols(text: str) -> dict[str, dict]:
    """Defined Python API symbols: top-level/class functions and classes plus
    top-level assigned names. Nested locals are implementation detail, not
    required existing behavior."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return {}
    symbols: dict[str, dict] = {}

    def add(kind: str, qualified: str, node: ast.AST) -> None:
        key = f"{kind}:{qualified}"
        symbols.setdefault(key, {
            "kind": kind,
            "name": qualified.rsplit(".", 1)[-1],
            "qualified": qualified,
            "line": int(getattr(node, "lineno", 0) or 0),
        })

    def walk_body(body, prefix: str = "", in_class: bool = False) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "method" if in_class else "function"
                add(kind, prefix + node.name, node)
            elif isinstance(node, ast.ClassDef):
                qualified = prefix + node.name
                add("class", qualified, node)
                walk_body(node.body, qualified + ".", True)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) \
                    and not in_class:
                targets = (node.targets if isinstance(node, ast.Assign)
                           else [node.target])
                for target in targets:
                    for name_node in ast.walk(target):
                        if isinstance(name_node, ast.Name):
                            add("variable", name_node.id, node)
            elif isinstance(node, ast.If) and not in_class \
                    and not prefix:
                walk_body(node.body, prefix, in_class)
                walk_body(node.orelse, prefix, in_class)

    walk_body(tree.body)
    return symbols


def snapshot_existing_behavior(root, files: list[str] | None = None) -> dict:
    """Snapshot existing Python behavior (files, hashes and defined symbols)
    before a first edit, so a destructive rewrite that drops an existing
    required symbol/file can be detected after the edit."""
    root = Path(root)
    files = list(files) if files is not None else _snapshot_walk_files(root)
    out_files: dict[str, dict] = {}
    for raw in files:
        rel = str(raw or "").replace("\\", "/").strip()
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel or rel in out_files:
            continue
        path = root / rel
        entry: dict = {"exists": False, "sha256": "", "symbols": {}}
        try:
            if path.is_file():
                data = path.read_bytes()
                entry["exists"] = True
                entry["sha256"] = hashlib.sha256(data).hexdigest()
                text = data.decode("utf-8", errors="replace")
                entry["symbols"] = _behavior_symbols(text)
        except OSError:
            pass
        out_files[rel] = entry
    return {"root": str(root.resolve()), "files": out_files}


_DELETE_INTENT_RE = re.compile(
    r"\b(?:delete|remove|drop|erase|unlink|rename|move)\b", re.I)


def _task_allows_deletion(task: str, rel: str, symbol: str) -> bool:
    text = str(task or "").lower()
    if not text or not _DELETE_INTENT_RE.search(text):
        return False
    name = str(symbol or "").rsplit(".", 1)[-1]
    candidates = [rel, Path(rel).name, Path(rel).stem, symbol, name]
    for candidate in candidates:
        candidate = str(candidate or "").strip().lower()
        if candidate and re.search(
                r"(?<![a-z0-9_])" + re.escape(candidate)
                + r"(?![a-z0-9_])", text):
            return True
    return False


def deleted_existing_behavior(before: dict, root, *, task: str = "",
                              allow_deleted=()) -> list[dict]:
    """Existing files/symbols present in ``before`` that are gone now.

    Intentional deletion is respected: an explicit ``allow_deleted`` entry or
    a task that names the file/symbol together with a delete/remove/rename
    verb exempts it. A generic rewrite instruction does not exempt deletion.
    """
    if not isinstance(before, dict):
        return []
    root = Path(root)
    allowed = {str(item or "").strip().lower()
               for item in (allow_deleted or ()) if str(item or "").strip()}
    found: list[dict] = []
    for rel, old in sorted((before.get("files") or {}).items()):
        if not isinstance(old, dict) or not old.get("exists"):
            continue
        rel_s = str(rel)
        current_exists = (root / rel_s).is_file()
        if not current_exists:
            if (rel_s.lower() in allowed
                    or Path(rel_s).name.lower() in allowed
                    or Path(rel_s).stem.lower() in allowed
                    or _task_allows_deletion(task, rel_s, "")):
                continue
            found.append({
                "file": rel_s, "kind": "file", "symbol": "", "name": "",
                "reason": "file_deleted",
                "message": f"{rel_s}: existing file deleted (present before edit)",
            })
            continue
        try:
            text = (root / rel_s).read_text(encoding="utf-8",
                                            errors="replace")
        except OSError:
            continue
        new_symbols = _behavior_symbols(text)
        old_symbols = old.get("symbols") or {}
        if not isinstance(old_symbols, dict):
            continue
        for key, info in sorted(old_symbols.items()):
            if key in new_symbols or not isinstance(info, dict):
                continue
            qualified = str(info.get("qualified") or info.get("name") or key)
            kind = str(info.get("kind") or "symbol")
            if (qualified.lower() in allowed
                    or qualified.rsplit(".", 1)[-1].lower() in allowed
                    or key.lower() in allowed
                    or _task_allows_deletion(task, rel_s, qualified)):
                continue
            found.append({
                "file": rel_s, "kind": kind, "symbol": qualified,
                "name": str(info.get("name") or qualified),
                "reason": "symbol_deleted",
                "line": int(info.get("line") or 0),
                "message": (f"{rel_s}: removed existing {kind} "
                            f"'{qualified}' (present before edit)"),
            })
    return found


def behavior_findings(deleted: list[dict]) -> list[str]:
    return [str(item.get("message") or "").strip()
            for item in (deleted or [])
            if isinstance(item, dict) and str(item.get("message") or "").strip()]


_SUCCESS_WORD_RE = re.compile(
    r"\b(?:done|complete(?:d)?|fixed|solved|success(?:ful(?:ly)?)?|"
    r"passes?|passed|passing|updated|implemented|works?|working|changed|wrote)\b",
    re.I)
_TEST_PASS_RE = re.compile(
    r"\b(?:tests?|test_\w+|pytest|suite)\b.{0,48}\bpass(?:ed|es|ing)?\b|"
    r"\bpass(?:ed|es|ing)?\b.{0,32}\b(?:tests?|test_\w+|pytest|suite)\b",
    re.I)
_NEGATION_RE = re.compile(
    r"\b(?:not|no|never|none|cannot|can't|couldn't|didn't|did not|failed?|"
    r"failing|unable|without|zero|nothing)\b|\b0\s+(?:files?|edits?|tests?)\b",
    re.I)


def _reply_segments(reply: str) -> list[str]:
    text = str(reply or "")
    # Split on sentence boundaries only: never inside filenames like
    # ``test_calc.py`` or dotted identifiers.
    return [seg.strip() for seg in re.split(
        r"(?<=[.!?])\s+|\n+|;+", text) if seg.strip()]


def _positive_claim(reply: str, pattern: re.Pattern) -> bool:
    for segment in _reply_segments(reply):
        for match in pattern.finditer(segment):
            prefix = segment[:match.start()]
            if _NEGATION_RE.search(prefix):
                continue
            if re.match(
                    r"\s*(?:no|not|never|nothing|none|cannot|can't|couldn't|"
                    r"didn't|did not|failed|unable)\b", segment, re.I):
                continue
            return True
    return False


def claims_success(reply: str) -> bool:
    """True when the reply asserts success/done/fixed without a negation in
    that clause ("No files were changed" is not a success claim;
    "Done without errors" is)."""
    return _positive_claim(reply, _SUCCESS_WORD_RE)


def claims_tests_passed(reply: str) -> bool:
    return _positive_claim(reply, _TEST_PASS_RE)


def _normalize_verification(verification) -> tuple[bool | None, bool | None]:
    """(ran, ok) from a bool or a runner/verification result dict."""
    if verification is None:
        return None, None
    if isinstance(verification, bool):
        return True, verification
    if isinstance(verification, dict):
        ran = verification.get("ran")
        if ran is None:
            ran = verification.get("executed")
        ok = verification.get("ok")
        if ok is None:
            if "exit_code" in verification:
                ok = verification.get("exit_code") == 0
            elif "rc" in verification:
                ok = verification.get("rc") == 0
        if ran is None:
            ran = True if (ok is not None or "exit_code" in verification
                           or "rc" in verification) else None
        return (bool(ran) if ran is not None else None,
                bool(ok) if ok is not None else None)
    if isinstance(verification, (tuple, list)) and verification:
        first = verification[0]
        if isinstance(first, bool):
            return True, first
        if isinstance(first, int):
            return True, first == 0
    if isinstance(verification, int):
        return True, verification == 0
    return None, None


def incorrect_success_claims(reply: str, *, changed_files=(),
                             applied_edits: int | None = None,
                             verification=None,
                             already_complete: bool = False) -> list[str]:
    """Findings for a reply that claims success it cannot support: zero edit,
    failed/unrun verification, or no independent evidence for a test-pass
    claim."""
    if not claims_success(reply):
        return []
    changed = [str(item) for item in (changed_files or ()) if str(item)]
    edits = (int(applied_edits) if applied_edits is not None
             else len(changed))
    preview = " ".join(str(reply or "").split())[:120]
    findings: list[str] = []
    if edits <= 0 and not changed and not already_complete:
        findings.append(
            "claimed success without any applied edit: " + preview)
    ran, ver_ok = _normalize_verification(verification)
    if claims_tests_passed(reply):
        if verification is None:
            findings.append(
                "claimed tests passed without independent verification "
                "evidence: " + preview)
        elif ran is False:
            findings.append(
                "claimed tests passed but verification was not run: " + preview)
        elif ver_ok is False:
            findings.append(
                "claimed tests passed but verification failed: " + preview)
    elif verification is not None and ver_ok is False:
        findings.append(
            "claimed success but verification failed: " + preview)
    elif verification is not None and ran is False:
        findings.append(
            "claimed success but verification was not run: " + preview)
    return findings


def verify_first_edit(
    root,
    *,
    before: dict | None = None,
    files: list[str] | None = None,
    changed_files: list[str] | None = None,
    task: str = "",
    reply: str = "",
    applied_edits: int | None = None,
    verification=None,
    baseline_findings: dict | None = None,
    allow_deleted=(),
    already_complete: bool = False,
    environment=None,
) -> dict:
    """Deterministic first-edit verdict combining static diagnostics, deleted
    existing behavior and success-claim truthfulness.

    ``failure_kind`` is ``"edit"`` when the setup was fine but the edit/claim/
    verification failed (use :func:`classify_first_edit_outcome` to separate a
    setup failure from an edit failure). Intentional deletions named in
    ``task``/``allow_deleted`` and rewrites that retain existing symbols stay
    valid."""
    root = Path(root)
    changed = list(changed_files) if changed_files is not None else []
    if changed_files is None and isinstance(before, dict):
        # Infer changed files from hashes when the caller did not enumerate.
        for rel, old in (before.get("files") or {}).items():
            if not isinstance(old, dict) or not old.get("exists"):
                continue
            path = root / str(rel)
            new_sha = ""
            try:
                if path.is_file():
                    new_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                new_sha = ""
            if new_sha != str(old.get("sha256") or ""):
                changed.append(str(rel))
    if not changed and files:
        changed = [str(f) for f in files if str(f).strip()]
    deleted = (deleted_existing_behavior(
        before, root, task=task, allow_deleted=allow_deleted)
        if isinstance(before, dict) else [])
    deleted_msgs = behavior_findings(deleted)
    current_findings = (quick_findings(root, changed,
                                       environment=environment)
                        if changed else {})
    if baseline_findings is not None:
        findings = new_findings(baseline_findings, current_findings)
    else:
        findings = {rel: list(items)
                    for rel, items in current_findings.items() if items}
    unreachable = [line for items in findings.values() for line in items
                   if "unreachable" in line.lower()]
    claim_findings = incorrect_success_claims(
        reply, changed_files=changed, applied_edits=applied_edits,
        verification=verification, already_complete=already_complete)
    ran, ver_ok = _normalize_verification(verification)
    violations: list[str] = []
    violations.extend(deleted_msgs)
    for rel, items in sorted(findings.items()):
        for line in items:
            violations.append(f"{rel}: {line}" if not str(line).startswith(
                f"{rel}:") else str(line))
    violations.extend(claim_findings)
    if verification is not None and ver_ok is False:
        violations.append("independent verification failed")
    elif verification is not None and ran is False:
        violations.append("independent verification was not run")
    ok = not violations
    failure_stage = ""
    if not ok:
        if deleted_msgs:
            failure_stage = "behavior_deleted"
        elif claim_findings:
            failure_stage = "claim"
        elif findings:
            failure_stage = "diagnostics"
        elif verification is not None and ver_ok is False:
            failure_stage = "verification"
        elif verification is not None and ran is False:
            failure_stage = "verification"
        else:
            failure_stage = "edit"
    return {
        "ok": ok,
        "failure_kind": "" if ok else "edit",
        "failed_stage": failure_stage,
        "deleted": deleted,
        "deleted_behavior": deleted_msgs,
        "findings": findings,
        "unreachable": unreachable,
        "claim_findings": claim_findings,
        "violations": violations,
        "changed_files": changed,
        "verification": {"ran": ran, "ok": ver_ok},
    }


def classify_first_edit_outcome(setup_result: dict | None = None,
                                edit_result: dict | bool | None = None,
                                *,
                                verification=None) -> dict:
    """Attribute a first-edit run to setup vs edit: a failed setup is
    ``failure_kind='setup'`` even when a later edit happened to succeed; a
    successful setup with a failed edit/verification is ``'edit'``."""
    setup_ok = True
    setup_stage = ""
    if isinstance(setup_result, dict):
        setup_ok = bool(setup_result.get("ok"))
        if not setup_ok:
            setup_stage = str(setup_result.get("failed_stage")
                              or setup_result.get("stage")
                              or "setup")
    elif setup_result is not None:
        setup_ok = bool(setup_result)
        if not setup_ok:
            setup_stage = "setup"
    edit_ok: bool | None = None
    edit_stage = ""
    if isinstance(edit_result, dict):
        edit_ok = bool(edit_result.get("ok"))
        if not edit_ok:
            edit_stage = str(edit_result.get("failed_stage")
                             or edit_result.get("failure_stage")
                             or "edit")
    elif edit_result is not None:
        edit_ok = bool(edit_result)
        if not edit_ok:
            edit_stage = "edit"
    ran, ver_ok = _normalize_verification(verification)
    verification_failed = bool(verification is not None
                               and (ver_ok is False or ran is False))
    if not setup_ok:
        return {
            "ok": False,
            "failure_kind": "setup",
            "failed_stage": setup_stage or "setup",
            "setup_ok": False,
            "edit_ok": edit_ok,
            "verification_ok": ver_ok,
        }
    if edit_ok is False:
        return {
            "ok": False,
            "failure_kind": "edit",
            "failed_stage": edit_stage or "edit",
            "setup_ok": True,
            "edit_ok": False,
            "verification_ok": ver_ok,
        }
    if verification_failed:
        return {
            "ok": False,
            "failure_kind": "edit",
            "failed_stage": "verification",
            "setup_ok": True,
            "edit_ok": edit_ok,
            "verification_ok": ver_ok,
        }
    return {
        "ok": True,
        "failure_kind": "",
        "failed_stage": "",
        "setup_ok": True,
        "edit_ok": edit_ok if edit_ok is not None else True,
        "verification_ok": ver_ok if ver_ok is not None else True,
    }


# Compatibility aliases with descriptive names used by callers/tests.
snapshot_behavior = snapshot_existing_behavior
deleted_behavior = deleted_existing_behavior
check_deleted_behavior = deleted_existing_behavior
check_success_claim = incorrect_success_claims
verify_edit = verify_first_edit
check_first_edit = verify_first_edit


def quick_findings(root, files: list[str], *, environment=None
                   ) -> dict[str, list[str]]:
    """Cheap per-file syntax/lint findings as {rel: [finding lines]}.

    Python files go to the first installed linter (ruff, pyflakes, flake8)
    scoped to that one file, falling back to ast.parse plus a conservative
    undefined-name pass; JS/TS files get the
    tree-sitter syntax check. Other languages have no cheap per-file checker
    and are skipped. Never raises; an unreadable file maps to no findings."""
    root = Path(root)
    if environment is None:
        environment = env_resolve.resolve_environment(root)
    out: dict[str, list[str]] = {}
    for rel in files or []:
        rel = str(rel).strip()
        if not rel:
            continue
        suffix = Path(rel).suffix.lower()
        try:
            if suffix in (".py", ".pyi"):
                found = _quick_python(root, rel, environment=environment)
                try:
                    src = (root / rel).read_text(
                        encoding="utf-8", errors="replace")
                    extra = unreachable_statements(ast.parse(src), rel)
                    if extra:
                        seen = set(found)
                        found = list(found) + [item for item in extra
                                               if item not in seen]
                except (OSError, SyntaxError, ValueError):
                    pass
                out[rel] = found
            elif suffix in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"):
                out[rel] = _quick_js(root, rel)
        except Exception:
            out[rel] = []
    return out


def finding_identity(line: str) -> str:
    """A finding line with its positions erased, for baseline comparison.

    The autofix ladder (§3.4) compares findings by identity, not by line
    number: a fix that removes one unused import and shifts every later line
    must still read as "that finding is gone", not as "every finding moved".
    This is the public spelling of :func:`_norm_finding`."""
    return _norm_finding(line)


def finding_identities(findings: dict[str, list[str]]) -> frozenset[str]:
    """The position-erased identity set of ``{rel: [finding lines]}``.

    Each identity is ``rel:<normalised finding>``, so two findings that differ
    only in which file they come from stay distinct, while line/column shifts
    within one file do not. Used by the autofix ladder to prove a candidate
    strictly shrinks the baseline set and adds nothing new."""
    return frozenset(
        f"{rel}:{_norm_finding(line)}"
        for rel, lines in findings.items()
        for line in lines
    )


def new_findings(baseline: dict[str, list[str]],
                 current: dict[str, list[str]]) -> dict[str, list[str]]:
    """Findings in `current` whose normalised text is absent from `baseline`
    (per file): only problems the edits introduced, never pre-existing ones
    whose line numbers shifted."""
    out: dict[str, list[str]] = {}
    for rel, items in current.items():
        old = {_norm_finding(x) for x in baseline.get(rel, [])}
        extra = [x for x in items if _norm_finding(x) not in old]
        if extra:
            out[rel] = extra
    return out


def render_findings(found: dict[str, list[str]], cap: int = 4000) -> str:
    """The finding lines as feedback text, bounded."""
    lines = [it for items in found.values() for it in items]
    text = "\n".join(lines)
    if len(text) > cap:
        text = text[:cap].rstrip() + "\n[... more findings truncated]"
    return text
