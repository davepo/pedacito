#!/usr/bin/env python3
"""WP-9501 / slice 01a: shared fast CI preflight and Actions selection.

This script is the single source of truth for the test selection and static
CI validation used both locally and by ``.github/workflows/ci.yml``:

* ``select-shard`` splits the discovered test files into deterministic,
  disjoint and exhaustive shards (POSIX-normalized, including on Windows)
  and never selects the serial-only modules under xdist.
* ``select-serial`` prints the three serial-only modules once for the
  non-xdist ``-n 0`` step.
* ``validate-ci`` checks workflow YAML syntax, the full CI job coverage,
  matrix/shard consistency, serial-step placement, Playwright cache/version
  wiring and wheel/data-file assets declared in ``pyproject.toml``.
* ``browser`` verifies the Playwright/Chromium installation versions (and
  workflow wiring) with an actionable mismatch diagnostic.
* ``wheel`` validates the pyproject wheel manifest and, when a wheel is
  supplied, the actual wheel archive contents.
* ``preflight`` computes the changed-area checks (lint targets, affected
  tests, workflow/browser/wheel validation and selective quality gates) and
  runs them unless ``--dry-run`` is used.

The module is stdlib-only. If PyYAML is available it is used for strict
workflow YAML parsing; otherwise the repository's YAML-subset parser plus
structural checks are used so the local preflight never requires an extra
installation.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import itertools
import json
import posixpath
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ".github/workflows/ci.yml"

SERIAL_ONLY_TESTS: tuple[str, ...] = (
    "tests/test_wp9101_scale_bench.py",
    "tests/test_wp9311_index_links.py",
    "tests/test_buglog2_validation.py",
)

REQUIRED_JOBS: tuple[str, ...] = (
    "preflight",
    "test",
    "browser-layout",
    "security-audit",
    "quality-gates",
    "wheel-smoke",
)

REQUIRED_WHEEL_ASSETS: tuple[str, ...] = (
    "README.md",
    "QUICKSTART.md",
    "MODEL_GUIDE.md",
    "docs/ARCHITECTURE.md",
    "docs/CONFIG.md",
    "docs/INSTALLATION.md",
    "docs/SECURITY.md",
    "docs/USAGE.md",
    "pedacito/__init__.py",
    "pedacito/gui/static/index.html",
    "pedacito/gui/static/app.js",
    "pedacito/gui/static/settings.js",
    "pedacito/gui/static/theme.js",
    "pedacito/locales/en.json",
    "pedacito/locales/es.json",
    "pedacito/data/how/topics.json",
)

_MIN_ACTION_MAJORS = {
    "actions/checkout": 5,
    "actions/setup-python": 6,
    "actions/cache": 5,
    "actions/attest-build-provenance": 4,
}

_TEST_DOCS_PATHS = (
    "docs/",
    "README",
    "QUICKSTART",
    "MODEL_GUIDE",
    "TECHNIQUES",
    "CHANGELOG",
    "RELEASE",
    "LICENSE",
    "THIRD_PARTY_NOTICES",
)


# ---------------------------------------------------------------------------
# Paths and test selection
# ---------------------------------------------------------------------------

def normalize_path(path: str | Path) -> str:
    """Normalize a repository path to a clean POSIX spelling.

    Handles Windows ``\\`` separators, ``./`` prefixes, duplicate slashes and
    drive letters so shard exclusion/comparison works identically on Linux,
    macOS and Windows.
    """
    text = str(path).strip().replace("\\", "/")
    if not text:
        return ""
    if re.match(r"^[A-Za-z]:/", text):
        text = text[2:]
    text = posixpath.normpath(text)
    while text.startswith("./"):
        text = text[2:]
    if text == ".":
        return ""
    return text.lstrip("/")


def _testpaths(root: Path) -> list[str]:
    pyproject = root / "pyproject.toml"
    paths: list[str] = ["tests"]
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            configured = (data.get("tool", {}).get("pytest", {})
                          .get("ini_options", {}).get("testpaths"))
            if isinstance(configured, list) and configured:
                paths = [normalize_path(p) for p in configured if str(p).strip()]
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return paths or ["tests"]


def discover_test_files(root: str | Path = REPO_ROOT) -> list[str]:
    """All pytest-discoverable test files, sorted and POSIX-normalized."""
    base = Path(root).resolve()
    found: set[str] = set()
    for rel_root in _testpaths(base):
        directory = base / rel_root
        if not directory.is_dir():
            continue
        for pattern in ("test_*.py", "*_test.py"):
            for path in directory.rglob(pattern):
                if "__pycache__" in path.parts:
                    continue
                if path.is_file():
                    found.add(normalize_path(path.relative_to(base)))
    return sorted(found)


def _shard_index(shard: int, total: int) -> int:
    total = int(total)
    shard = int(shard)
    if total < 1:
        raise ValueError("total shards must be >= 1")
    # Linux/macOS use SHARD=0 TOTAL_SHARDS=1 for "all sharded tests"; the
    # Windows matrix keeps its historical 1-based shards 1..3.
    if total == 1 and shard in (0, 1):
        return 1
    if not 1 <= shard <= total:
        raise ValueError(f"shard must be 1..{total} (or 0 for single shard)")
    return shard


def select_shard(
    test_files: Iterable[str],
    shard: int,
    total: int,
) -> list[str]:
    """Return the normalized test files assigned to one shard.

    Non-test paths and the serial-only modules are excluded. The partition is
    deterministic (sorted), disjoint across shards and exhaustive over all
    sharded test files.
    """
    selected_shard = _shard_index(shard, total)
    total = int(total)
    serial = set(SERIAL_ONLY_TESTS)
    files = sorted({
        normalize_path(f) for f in test_files
        if normalize_path(f) and normalize_path(f) not in serial
    })
    return files[selected_shard - 1::total]


def serial_only_tests(root: str | Path = REPO_ROOT) -> list[str]:
    """The serial-only modules (normalized), including missing ones for
    diagnostics; callers validate existence separately."""
    return sorted(normalize_path(item) for item in SERIAL_ONLY_TESTS)


def shard_manifest(
    root: str | Path = REPO_ROOT,
    windows_total: int = 3,
) -> dict[str, Any]:
    """Build and prove the complete CI test-selection manifest."""
    base = Path(root).resolve()
    universe = discover_test_files(base)
    serial_expected = [normalize_path(item) for item in SERIAL_ONLY_TESTS]
    serial_present = [item for item in serial_expected if item in universe]
    serial_missing = [item for item in serial_expected if item not in universe]
    sharded_universe = [item for item in universe if item not in set(serial_expected)]

    single = select_shard(universe, 0, 1)
    windows = {
        str(index): select_shard(universe, index, windows_total)
        for index in range(1, windows_total + 1)
    }
    flattened = [item for files in windows.values() for item in files]
    duplicates = sorted({item for item in flattened if flattened.count(item) > 1})
    omitted = sorted(set(sharded_universe) - set(flattened))
    unexpected = sorted(set(flattened) - set(sharded_universe))
    serial_in_shards = sorted(
        item for item in set(flattened) | set(single)
        if item in set(serial_expected)
    )
    empty_shards = [key for key, files in windows.items() if not files]
    errors: list[str] = []
    if serial_missing:
        errors.append(f"serial-only modules missing: {', '.join(serial_missing)}")
    if duplicates:
        errors.append(f"duplicated Windows shard tests: {', '.join(duplicates)}")
    if omitted:
        errors.append(f"omitted Windows shard tests: {', '.join(omitted)}")
    if unexpected:
        errors.append(f"unexpected Windows shard tests: {', '.join(unexpected)}")
    if serial_in_shards:
        errors.append(
            "serial-only modules selected under xdist: "
            + ", ".join(serial_in_shards))
    if empty_shards:
        errors.append("empty Windows shards: " + ", ".join(empty_shards))
    if sorted(single) != sharded_universe:
        errors.append("single-shard selection does not cover all sharded tests")
    return {
        "ok": not errors,
        "errors": errors,
        "total_test_files": len(universe),
        "sharded_test_files": len(sharded_universe),
        "serial_expected": serial_expected,
        "serial_present": serial_present,
        "serial_missing": serial_missing,
        "single": single,
        "windows_total": int(windows_total),
        "windows": windows,
        "sha256": hashlib.sha256(
            "\n".join(
                [f"serial:{','.join(serial_expected)}"]
                + [f"shard:{key}:{','.join(files)}"
                   for key, files in sorted(windows.items())]
            ).encode("utf-8")
        ).hexdigest(),
    }


# ---------------------------------------------------------------------------
# Workflow YAML parsing and validation
# ---------------------------------------------------------------------------

class WorkflowError(ValueError):
    """A workflow file failed syntax or structural validation."""


def _strict_yaml_load(text: str, filename: str) -> Any:
    """Parse YAML with PyYAML when available, else the repo subset parser.

    Both paths reject tabs used for indentation and require a mapping root.
    """
    expanded = text.replace("\r\n", "\n").replace("\r", "\n")
    for lineno, line in enumerate(expanded.splitlines(), 1):
        prefix = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in prefix:
            raise WorkflowError(f"{filename}:{lineno}: tab in indentation")
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            return yaml.safe_load(expanded)
        except Exception as exc:  # pragma: no cover - parser-specific text
            raise WorkflowError(f"{filename}: YAML syntax error: {exc}") from exc
    root = REPO_ROOT
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from pedacito.personas.roles import YamlSubsetError, parse_yaml_subset
    except Exception as exc:  # pragma: no cover - broken checkout
        raise WorkflowError(f"{filename}: no YAML parser available: {exc}") from exc
    try:
        return parse_yaml_subset(expanded)
    except YamlSubsetError as exc:
        raise WorkflowError(f"{filename}: YAML syntax error: {exc}") from exc


def load_workflow(path: str | Path) -> dict[str, Any]:
    """Load and structurally validate one GitHub Actions workflow file."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise WorkflowError(f"{p}: cannot read workflow: {exc}") from exc
    data = _strict_yaml_load(text, p.name)
    if not isinstance(data, dict):
        raise WorkflowError(f"{p.name}: workflow root must be a mapping")
    # PyYAML maps bare `on` to boolean True; parse_yaml_subset stringifies it
    # to the literal key "True".
    if not any(key in data for key in ("on", True, "True")):
        raise WorkflowError(f"{p.name}: missing 'on' trigger")
    jobs = data.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise WorkflowError(f"{p.name}: missing non-empty 'jobs' mapping")
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            raise WorkflowError(f"{p.name}: job {job_id!r} must be a mapping")
        if "uses" in job:
            continue
        if "runs-on" not in job:
            raise WorkflowError(f"{p.name}: job {job_id!r} missing runs-on")
        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            raise WorkflowError(f"{p.name}: job {job_id!r} missing steps")
        for idx, step in enumerate(steps, 1):
            if not isinstance(step, dict):
                raise WorkflowError(
                    f"{p.name}: job {job_id!r} step {idx} must be a mapping")
            if "uses" not in step and "run" not in step:
                raise WorkflowError(
                    f"{p.name}: job {job_id!r} step {idx} needs uses or run")
    return data


def _matrix_combinations(matrix: Any) -> list[dict[str, Any]]:
    """Expand a GitHub Actions matrix (including include entries)."""
    if not isinstance(matrix, dict):
        return []
    axes = {
        str(key): list(values)
        for key, values in matrix.items()
        if key != "include" and isinstance(values, list)
    }
    keys = list(axes)
    combos: list[dict[str, Any]] = []
    if keys:
        for values in itertools.product(*(axes[key] for key in keys)):
            combos.append(dict(zip(keys, values)))
    else:
        combos.append({})
    original = [dict(combo) for combo in combos]
    for include in matrix.get("include", []) or []:
        if not isinstance(include, dict):
            continue
        matched = False
        for idx, orig in enumerate(original):
            if all(orig.get(key) == value for key, value in include.items()
                   if key in axes):
                for key, value in include.items():
                    if key not in axes or combos[idx].get(key) == value:
                        combos[idx][key] = value
                matched = True
        if not matched:
            combos.append(dict(include))
    return combos


_EXPR_TOKEN_RE = re.compile(
    r"\s*(?:(&&|\|\||==|!=|<=|>=|<|>|!|\(|\))|'([^']*)'|\"([^\"]*)\"|"
    r"(-?\d+)|([A-Za-z_][A-Za-z0-9_.-]*))")


class _ConditionParser:
    """Tiny evaluator for the boolean subset used in workflow step ``if``."""

    def __init__(self, expression: str, context: Mapping[str, Any]):
        self.tokens: list[tuple[str, Any]] = []
        pos = 0
        text = expression.strip()
        if text.startswith("${{") and text.endswith("}}"):
            text = text[3:-2].strip()
        while pos < len(text):
            match = _EXPR_TOKEN_RE.match(text, pos)
            if not match:
                raise ValueError(f"unsupported condition syntax near {text[pos:]!r}")
            pos = match.end()
            op, single, double, number, ident = match.groups()
            if op is not None:
                self.tokens.append(("op", op))
            elif single is not None:
                self.tokens.append(("lit", single))
            elif double is not None:
                self.tokens.append(("lit", double))
            elif number is not None:
                self.tokens.append(("lit", int(number)))
            else:
                if ident.lower() == "true":
                    self.tokens.append(("lit", True))
                elif ident.lower() == "false":
                    self.tokens.append(("lit", False))
                elif ident == "null":
                    self.tokens.append(("lit", None))
                else:
                    self.tokens.append(("var", ident))
        self.i = 0
        self.context = context

    def _peek(self) -> tuple[str, Any] | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def _take(self, value: str | None = None) -> tuple[str, Any]:
        token = self._peek()
        if token is None or (value is not None and token[1] != value):
            raise ValueError(f"expected {value!r}")
        self.i += 1
        return token

    def parse(self) -> Any:
        value = self._or()
        if self._peek() is not None:
            raise ValueError("unexpected trailing condition tokens")
        return value

    def _or(self) -> Any:
        value = self._and()
        while self._peek() == ("op", "||"):
            self._take()
            right = self._and()
            value = bool(value) or bool(right)
        return value

    def _and(self) -> Any:
        value = self._cmp()
        while self._peek() == ("op", "&&"):
            self._take()
            right = self._cmp()
            value = bool(value) and bool(right)
        return value

    def _cmp(self) -> Any:
        left = self._unary()
        token = self._peek()
        if token in {("op", op) for op in
                     ("==", "!=", "<=", ">=", "<", ">")}:
            op = self._take()[1]
            right = self._unary()
            if op == "==":
                return left == right
            if op == "!=":
                return left != right
            if isinstance(left, str) and isinstance(right, str):
                # Compare numeric strings numerically when possible.
                try:
                    left_num, right_num = float(left), float(right)
                except ValueError:
                    pass
                else:
                    left, right = left_num, right_num
            if op == "<=":
                return left <= right
            if op == ">=":
                return left >= right
            if op == "<":
                return left < right
            return left > right
        return left

    def _unary(self) -> Any:
        if self._peek() == ("op", "!"):
            self._take()
            return not bool(self._unary())
        return self._atom()

    def _atom(self) -> Any:
        token = self._peek()
        if token is None:
            raise ValueError("unexpected end of condition")
        kind, value = token
        if kind == "op" and value == "(":
            self._take("(")
            out = self._or()
            self._take(")")
            return out
        if kind == "lit":
            self._take()
            return value
        if kind == "var":
            self._take()
            cur: Any = self.context
            for part in str(value).split("."):
                if isinstance(cur, Mapping) and part in cur:
                    cur = cur[part]
                else:
                    return None
            return cur
        raise ValueError(f"unexpected token {value!r}")


def evaluate_condition(expression: str | None, context: Mapping[str, Any]) -> bool:
    if expression is None or str(expression).strip() == "":
        return True
    return bool(_ConditionParser(str(expression), context).parse())


def _job_steps(job: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [step for step in job.get("steps", []) if isinstance(step, dict)]


def _step_run(step: Mapping[str, Any]) -> str:
    return str(step.get("run") or "")


def _step_text(step: Mapping[str, Any]) -> str:
    return " ".join(
        str(part) for part in (
            step.get("name", ""), step.get("uses", ""), _step_run(step))
    )


def validate_browser_wiring(job: Mapping[str, Any] | None) -> list[str]:
    """Check the Playwright version resolution/cache/install wiring."""
    errors: list[str] = []
    if not isinstance(job, Mapping):
        return ["browser-layout job is missing"]
    steps = _job_steps(job)
    resolve_idx = None
    for idx, step in enumerate(steps):
        run = _step_run(step)
        if "playwright --version" in run and "GITHUB_OUTPUT" in run:
            resolve_idx = idx
            break
    if resolve_idx is None:
        errors.append(
            "browser-layout must resolve Playwright via "
            "`python -m playwright --version` into GITHUB_OUTPUT")
    cache_idx = None
    for idx, step in enumerate(steps):
        uses = str(step.get("uses") or "")
        with_block = step.get("with") if isinstance(step.get("with"), dict) else {}
        if uses.startswith("actions/cache@"):
            key = str(with_block.get("key") or "")
            path = str(with_block.get("path") or "")
            if "steps." not in key or "playwright" not in key or "version" not in key:
                errors.append(
                    "Playwright browser cache key must include the resolved "
                    "playwright version output")
            if "ms-playwright" not in path:
                errors.append("Playwright cache step must cache ~/.cache/ms-playwright")
            cache_idx = idx
            break
    if cache_idx is None:
        errors.append("browser-layout is missing actions/cache for Playwright browsers")
    install_idx = None
    for idx, step in enumerate(steps):
        run = _step_run(step)
        if "playwright install" in run and "--with-deps" in run and "chromium" in run:
            install_idx = idx
            break
    if install_idx is None:
        errors.append(
            "browser-layout must run `python -m playwright install --with-deps chromium`")
    if resolve_idx is not None and install_idx is not None and resolve_idx > install_idx:
        errors.append("Resolve Playwright version must run before browser install")
    check_step = next(
        (step for step in steps
         if "domcheck.available()" in _step_run(step)
         and "test_wp9308_layout_tui.py" in _step_run(step)),
        None,
    )
    if check_step is None:
        errors.append(
            "browser-layout must assert domcheck.available() and run the "
            "layout browser checks")
    elif "-n 0" not in _step_run(check_step):
        errors.append("browser layout checks must run serially with -n 0")
    return errors


def _validate_ci_workflow(
    data: Mapping[str, Any],
    root: Path,
    errors: list[str],
) -> None:
    jobs = data.get("jobs")
    if not isinstance(jobs, dict):
        errors.append("ci.yml: jobs must be a mapping")
        return
    for job_id in REQUIRED_JOBS:
        if job_id not in jobs:
            errors.append(f"ci.yml: required job {job_id!r} is missing")
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            errors.append(f"ci.yml: job {job_id!r} must be a mapping")

    test_job = jobs.get("test")
    if isinstance(test_job, dict):
        matrix = (test_job.get("strategy", {}) or {}).get("matrix", {})
        combos = _matrix_combinations(matrix)
        if not combos:
            errors.append("ci.yml: test job has no matrix combinations")
        by_os: dict[str, list[dict[str, Any]]] = {}
        for combo in combos:
            by_os.setdefault(str(combo.get("os")), []).append(combo)
        ubuntu = by_os.get("ubuntu-latest", [])
        ubuntu_versions = {
            str(combo.get("python-version")) for combo in ubuntu
        }
        expected_versions = {"3.11", "3.12", "3.13", "3.14"}
        if ubuntu_versions != expected_versions:
            errors.append(
                "ci.yml: ubuntu python-version matrix must stay "
                f"{sorted(expected_versions)}, got {sorted(ubuntu_versions)}")
        for combo in ubuntu:
            if int(combo.get("total_shards", 0)) != 1 or int(combo.get("shard", -1)) not in (0, 1):
                errors.append(
                    "ci.yml: ubuntu matrix must use shard 0 / total_shards 1")
                break
        windows = by_os.get("windows-latest", [])
        windows_shards = sorted(
            int(combo.get("shard", -1)) for combo in windows)
        if windows_shards != [1, 2, 3]:
            errors.append(
                "ci.yml: windows shards must be exactly 1, 2, 3; got "
                f"{windows_shards}")
        for combo in windows:
            if int(combo.get("total_shards", -1)) != 3:
                errors.append("ci.yml: windows total_shards must be 3")
                break
            if str(combo.get("python-version")) != "3.12":
                errors.append("ci.yml: windows shards must run python 3.12")
                break
        macos = [
            (name, combo) for name, items in by_os.items()
            if name.startswith("macos") for combo in items
        ]
        if len(macos) != 1:
            errors.append(
                f"ci.yml: expected exactly one macOS matrix job, got {len(macos)}")
        else:
            _, combo = macos[0]
            if int(combo.get("total_shards", -1)) != 1:
                errors.append("ci.yml: macOS total_shards must be 1")
            if str(combo.get("python-version")) != "3.12":
                errors.append("ci.yml: macOS job must run python 3.12")

        steps = _job_steps(test_job)
        runs = [_step_run(step) for step in steps]
        all_run = "\n".join(runs)
        if "ruff check pedacito/ tests/ scripts/" not in all_run:
            errors.append("ci.yml: test job must keep the full ruff lint check")
        shard_steps = [
            step for step in steps
            if "select-shard" in _step_run(step)
            and "scripts/ci_preflight.py" in _step_run(step)
        ]
        if len(shard_steps) != 1:
            errors.append(
                "ci.yml: test job must select shards through "
                "`python scripts/ci_preflight.py select-shard`")
        if "glob.glob(\"tests/test_*.py\")" in all_run:
            errors.append(
                "ci.yml: inline test globbing is forbidden; use the shared "
                "ci_preflight selection")
        if "files[shard - 1::total]" in all_run:
            errors.append("ci.yml: inline shard slicing is forbidden")
        if shard_steps:
            shard_run = _step_run(shard_steps[0])
            for serial in SERIAL_ONLY_TESTS:
                if serial in shard_run:
                    errors.append(
                        "ci.yml: serial-only module listed in sharded test step: "
                        f"{serial}")
            env = shard_steps[0].get("env")
            if not isinstance(env, dict) or "SHARD" not in env or "TOTAL_SHARDS" not in env:
                errors.append(
                    "ci.yml: sharded test step must pass SHARD and TOTAL_SHARDS")
        serial_steps = [
            step for step in steps
            if "select-serial" in _step_run(step)
            and "scripts/ci_preflight.py" in _step_run(step)
        ]
        if len(serial_steps) != 1:
            errors.append(
                "ci.yml: test job must have one serial-only step invoking "
                "`python scripts/ci_preflight.py select-serial`")
        if serial_steps:
            step = serial_steps[0]
            run = _step_run(step)
            if "-n 0" not in run:
                errors.append("ci.yml: serial-only step must run with `-n 0`")
            if "python -m pytest" not in run:
                errors.append("ci.yml: serial-only step must invoke python -m pytest")
            try:
                counts: dict[str, int] = {}
                for combo in combos:
                    if evaluate_condition(step.get("if"), {"matrix": combo}):
                        os_name = str(combo.get("os"))
                        counts[os_name] = counts.get(os_name, 0) + 1
            except ValueError as exc:
                errors.append(f"ci.yml: cannot evaluate serial step condition: {exc}")
            else:
                for os_name in by_os:
                    if counts.get(os_name, 0) != 1:
                        errors.append(
                            "ci.yml: serial-only step must run exactly once on "
                            f"{os_name}, ran {counts.get(os_name, 0)} times")
        redteam = next(
            (step for step in steps
             if "pedacito redteam --mode deterministic" in _step_run(step)),
            None,
        )
        if redteam is None:
            errors.append("ci.yml: deterministic prompt-injection redteam step is missing")
        # Prove the declared workflows derive from a complete, disjoint plan.
        manifest = shard_manifest(root, windows_total=3)
        if not manifest["ok"]:
            errors.extend(f"test selection: {msg}" for msg in manifest["errors"])

    browser = jobs.get("browser-layout")
    if isinstance(browser, dict):
        errors.extend(
            f"ci.yml: {msg}" for msg in validate_browser_wiring(browser))
    else:
        errors.append("ci.yml: browser-layout job is missing")

    audit = jobs.get("security-audit")
    if isinstance(audit, dict):
        audit_runs = "\n".join(_step_run(s) for s in _job_steps(audit))
        if "pip-audit" not in audit_runs:
            errors.append("ci.yml: security-audit job must keep pip-audit")
    quality = jobs.get("quality-gates")
    if isinstance(quality, dict):
        quality_runs = "\n".join(_step_run(s) for s in _job_steps(quality))
        if "python scripts/quality_gate.py --all --multiplier 2.0" not in quality_runs:
            errors.append(
                "ci.yml: quality-gates job must keep the full quality gate command")

    wheel = jobs.get("wheel-smoke")
    if isinstance(wheel, dict):
        wheel_runs = "\n".join(_step_run(s) for s in _job_steps(wheel))
        required_fragments = (
            "python -m build",
            "python -m twine check dist/*",
            "pip install --target",
            "README.md",
            "QUICKSTART.md",
            "MODEL_GUIDE.md",
            "ARCHITECTURE",
            "CONFIG",
            "INSTALLATION",
            "SECURITY",
            "USAGE",
            "pdc\" how --offline",
            "scripts/ci_preflight.py wheel",
        )
        for fragment in required_fragments:
            if fragment not in wheel_runs:
                errors.append(
                    f"ci.yml: wheel-smoke job lost required step fragment: {fragment}")

    preflight = jobs.get("preflight")
    if isinstance(preflight, dict):
        preflight_runs = "\n".join(_step_run(s) for s in _job_steps(preflight))
        if "scripts/ci_preflight.py preflight" not in preflight_runs:
            errors.append(
                "ci.yml: preflight job must run the shared changed-area preflight")
        if "scripts/ci_preflight.py validate-ci" not in preflight_runs:
            errors.append(
                "ci.yml: preflight job must validate workflows/shards/assets")


def validate_workflows(root: str | Path = REPO_ROOT) -> dict[str, Any]:
    """Validate every workflow file plus the complete CI matrix/selection."""
    base = Path(root).resolve()
    files = sorted((base / ".github" / "workflows").glob("*.y*ml"))
    errors: list[str] = []
    warnings: list[str] = []
    parsed: dict[str, dict[str, Any]] = {}
    if not files:
        errors.append("no workflow files under .github/workflows")
    for path in files:
        rel = normalize_path(path.relative_to(base))
        try:
            parsed[rel] = load_workflow(path)
        except WorkflowError as exc:
            errors.append(str(exc))
            continue
        text = path.read_text(encoding="utf-8")
        for action, major in re.findall(
                r"uses:\s*(actions/[A-Za-z0-9_.-]+)@v(\d+)", text):
            minimum = _MIN_ACTION_MAJORS.get(action)
            if minimum is not None and int(major) < minimum:
                errors.append(
                    f"{rel}: {action}@v{major} is older than required "
                    f"Node.js 24 native major v{minimum}")
    ci_rel = normalize_path(CI_WORKFLOW)
    if ci_rel not in parsed:
        if not any(CI_WORKFLOW in msg for msg in errors):
            errors.append(f"{CI_WORKFLOW}: missing or unparsable")
    else:
        _validate_ci_workflow(parsed[ci_rel], base, errors)
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "files": sorted(parsed),
    }


# ---------------------------------------------------------------------------
# Playwright / browser version validation
# ---------------------------------------------------------------------------

def _playwright_cli_version(python: str | None = None) -> str:
    proc = subprocess.run(
        [python or sys.executable, "-m", "playwright", "--version"],
        cwd=str(REPO_ROOT),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            (proc.stderr or proc.stdout or "playwright --version failed").strip())
    match = re.search(r"Version\s+([0-9][0-9A-Za-z._-]*)",
                      proc.stdout or proc.stderr)
    if not match:
        raise RuntimeError(
            f"could not parse Playwright version from: {(proc.stdout or proc.stderr).strip()!r}")
    return match.group(1)


def _chromium_executable_path(python: str | None = None) -> str:
    code = (
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    print(p.chromium.executable_path)\n"
    )
    proc = subprocess.run(
        [python or sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            (proc.stderr or proc.stdout or "Playwright driver failed").strip())
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("Playwright returned no Chromium executable path")
    return lines[-1]


def evaluate_browser_state(
    *,
    playwright_version: str = "",
    chromium_executable: str = "",
    expect_path: bool = True,
) -> dict[str, Any]:
    """Pure version/path check; injected values make tests deterministic."""
    errors: list[str] = []
    if not playwright_version:
        errors.append("could not determine the installed Playwright version")
    if expect_path:
        if not chromium_executable:
            errors.append(
                "could not determine the Chromium executable expected by Playwright")
        elif not Path(chromium_executable).is_file():
            errors.append(
                f"Playwright {playwright_version or 'unknown'} expects Chromium at "
                f"{chromium_executable}, but it is missing or belongs to a "
                "different Playwright revision (run: python -m playwright "
                "install chromium)")
    return {
        "ok": not errors,
        "errors": errors,
        "playwright_version": playwright_version,
        "chromium_executable": chromium_executable,
    }


def check_browser_install(
    root: str | Path = REPO_ROOT,
    *,
    require: bool = False,
    version_getter: Any = None,
    executable_getter: Any = None,
) -> dict[str, Any]:
    """Validate installed Playwright + Chromium and workflow version wiring."""
    base = Path(root).resolve()
    workflow_report = validate_workflows(base)
    wiring_errors = [
        err for err in workflow_report["errors"]
        if "Playwright" in err or "playwright" in err or "browser-layout" in err
    ]
    has_playwright = importlib.util.find_spec("playwright") is not None
    if not has_playwright and not (version_getter or executable_getter):
        status = {
            "ok": not wiring_errors and not require,
            "skipped": not require,
            "reason": "playwright is not installed in this interpreter",
            "errors": list(wiring_errors),
            "wiring_ok": not wiring_errors,
        }
        if require:
            status["errors"].append(
                "playwright is required but not installed (pip install '.[browser]')")
        return status
    errors: list[str] = list(wiring_errors)
    version = ""
    executable = ""
    try:
        version = (version_getter() if version_getter
                   else _playwright_cli_version())
    except Exception as exc:
        errors.append(f"Playwright version probe failed: {exc}")
    try:
        executable = (executable_getter() if executable_getter
                      else _chromium_executable_path())
    except Exception as exc:
        errors.append(f"Chromium executable probe failed: {exc}")
    state = evaluate_browser_state(
        playwright_version=version,
        chromium_executable=executable,
        expect_path=True,
    )
    errors.extend(state["errors"])
    # The workflow cache key must be keyed by the resolved version; if a
    # cached browser directory exists for another revision that is fine as
    # long as the expected executable for this Playwright version exists.
    return {
        "ok": not errors,
        "skipped": False,
        "errors": errors,
        "wiring_ok": not wiring_errors,
        **{k: state[k] for k in ("playwright_version", "chromium_executable")},
    }


# ---------------------------------------------------------------------------
# Wheel manifest / wheel archive assets
# ---------------------------------------------------------------------------

def _pyproject(root: Path) -> dict[str, Any]:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))


def _pattern_matches(root: Path, pattern: str) -> list[Path]:
    return sorted(p for p in root.glob(pattern) if p.is_file())


def validate_wheel_manifest(root: str | Path = REPO_ROOT) -> dict[str, Any]:
    """Validate the pyproject data compared with the wheel-smoke checks."""
    base = Path(root).resolve()
    errors: list[str] = []
    try:
        data = _pyproject(base)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {"ok": False, "errors": [f"pyproject.toml unreadable: {exc}"]}
    project = data.get("project", {})
    if not isinstance(project, dict):
        errors.append("pyproject.toml missing [project]")
        project = {}
    version = str(project.get("version") or "")
    if not re.fullmatch(r"\d+\.\d+\.\d+[0-9A-Za-z.+-]*", version):
        errors.append(f"pyproject.toml has invalid version {version!r}")
    readme = str(project.get("readme") or "")
    if readme and not (base / readme).is_file():
        errors.append(f"pyproject.toml readme file is missing: {readme}")
    for license_file in project.get("license-files", []) or []:
        if not _pattern_matches(base, str(license_file)):
            errors.append(f"pyproject.toml license-file is missing: {license_file}")
    data_files = (data.get("tool", {}).get("setuptools", {})
                  .get("data-files", {}))
    if not isinstance(data_files, dict) or not data_files:
        errors.append("pyproject.toml missing [tool.setuptools.data-files]")
        data_files = {}
    shared: set[str] = set()
    for dest, patterns in data_files.items():
        if not isinstance(patterns, list):
            errors.append(f"data-files[{dest!r}] must be a list")
            continue
        dest_norm = normalize_path(str(dest))
        for pattern in patterns:
            pattern_norm = normalize_path(str(pattern))
            matches = _pattern_matches(base, str(pattern))
            if not matches:
                errors.append(
                    f"data-files pattern {pattern!r} (dest {dest}) matches no files")
            pattern_parent = posixpath.dirname(pattern_norm)
            for matched in matches:
                rel = normalize_path(matched.relative_to(base))
                if pattern_parent:
                    rel_in_pattern = posixpath.relpath(rel, pattern_parent)
                else:
                    rel_in_pattern = rel
                if dest_norm == "share/pedacito":
                    shared.add(rel_in_pattern)
                elif dest_norm.startswith("share/pedacito/"):
                    sub_dest = dest_norm[len("share/pedacito/"):]
                    shared.add(posixpath.join(sub_dest, rel_in_pattern))
    for required in REQUIRED_WHEEL_ASSETS:
        if required.startswith("docs/") or required in (
                "README.md", "QUICKSTART.md", "MODEL_GUIDE.md"):
            if required not in shared:
                errors.append(
                    f"required guide asset missing from data-files: {required}")
    package_data = (data.get("tool", {}).get("setuptools", {})
                    .get("package-data", {}))
    if not isinstance(package_data, dict) or not package_data:
        errors.append("pyproject.toml missing [tool.setuptools.package-data]")
        package_data = {}
    package_assets: set[str] = set()
    for package, patterns in package_data.items():
        if not isinstance(patterns, list):
            errors.append(f"package-data[{package!r}] must be a list")
            continue
        package_dir = base / str(package).replace(".", "/")
        for pattern in patterns:
            matches = _pattern_matches(package_dir, str(pattern))
            if not matches:
                errors.append(
                    f"package-data pattern {package}:{pattern} matches no files")
            for matched in matches:
                package_assets.add(normalize_path(matched.relative_to(base)))
    for required in REQUIRED_WHEEL_ASSETS:
        if required.startswith("pedacito/") and not (base / required).is_file():
            errors.append(f"required package asset missing: {required}")
    return {
        "ok": not errors,
        "errors": errors,
        "version": version,
        "shared_assets": sorted(shared),
        "package_assets": sorted(package_assets),
    }


def _wheel_member_assets(names: Iterable[str]) -> tuple[set[str], set[str]]:
    """Return (logical share assets, package-relative paths) in a wheel."""
    shared: set[str] = set()
    package: set[str] = set()
    for raw in names:
        name = normalize_path(raw)
        marker = "/share/pedacito/"
        if marker in name:
            shared.add(name.split(marker, 1)[1])
        elif name.startswith("pedacito/"):
            package.add(name)
    return shared, package


def validate_wheel_file(
    wheel_path: str | Path,
    root: str | Path = REPO_ROOT,
) -> dict[str, Any]:
    """Validate the relevant assets inside a built wheel archive."""
    base = Path(root).resolve()
    path = Path(wheel_path)
    errors: list[str] = []
    if not path.is_file():
        return {"ok": False, "errors": [f"wheel not found: {path}"]}
    manifest = validate_wheel_manifest(base)
    errors.extend(manifest["errors"])
    expected_version = str(manifest.get("version") or "")
    name = path.name
    match = re.match(r"^pedacito-([^-]+)-py3-none-any\.whl$", name)
    if not match:
        errors.append(f"unexpected wheel filename: {name}")
    elif expected_version and match.group(1) != expected_version:
        errors.append(
            f"wheel version {match.group(1)} != pyproject version {expected_version}")
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
    except (OSError, zipfile.BadZipFile) as exc:
        return {"ok": False, "errors": [f"invalid wheel archive: {exc}"]}
    shared, package = _wheel_member_assets(names)
    for required in REQUIRED_WHEEL_ASSETS:
        if required.startswith("docs/") or required in (
                "README.md", "QUICKSTART.md", "MODEL_GUIDE.md"):
            if required not in shared:
                errors.append(f"wheel is missing packaged guide asset: {required}")
        elif required not in package:
            errors.append(f"wheel is missing packaged asset: {required}")
    for asset in manifest.get("shared_assets", []):
        if asset not in shared:
            errors.append(f"wheel is missing declared data asset: {asset}")
    for asset in manifest.get("package_assets", []):
        if asset not in package:
            errors.append(f"wheel is missing declared package asset: {asset}")
    metadata = next(
        (raw for raw in names if raw.endswith(".dist-info/METADATA")), None)
    if metadata is None:
        errors.append("wheel is missing .dist-info/METADATA")
    else:
        try:
            with zipfile.ZipFile(path) as archive:
                text = archive.read(metadata).decode("utf-8", errors="replace")
        except (OSError, KeyError, zipfile.BadZipFile) as exc:
            errors.append(f"cannot read wheel METADATA: {exc}")
        else:
            version_match = re.search(r"(?m)^Version:\s*(\S+)\s*$", text)
            if expected_version and (not version_match
                                     or version_match.group(1) != expected_version):
                errors.append(
                    f"wheel METADATA version mismatch: expected {expected_version}")
    return {
        "ok": not errors,
        "errors": errors,
        "wheel": normalize_path(path),
        "version": expected_version,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "member_count": len(names),
    }


def check_wheels(
    root: str | Path = REPO_ROOT,
    *,
    wheel_paths: Sequence[str | Path] = (),
    dist_dir: str | Path | None = None,
) -> dict[str, Any]:
    base = Path(root).resolve()
    paths = [Path(p) for p in wheel_paths]
    if dist_dir:
        directory = Path(dist_dir)
        if not directory.is_absolute():
            directory = base / directory
        paths.extend(sorted(directory.glob("*.whl")))
    report = validate_wheel_manifest(base)
    results = [validate_wheel_file(path, base) for path in paths]
    errors = list(report["errors"])
    for result in results:
        errors.extend(result["errors"])
    return {
        "ok": not errors,
        "errors": errors,
        "manifest": report,
        "wheels": results,
    }


# ---------------------------------------------------------------------------
# Changed-area preflight
# ---------------------------------------------------------------------------

def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def changed_files(
    root: str | Path = REPO_ROOT,
    *,
    base: str | None = None,
    scope: str = "local",
    explicit: Sequence[str] | None = None,
) -> list[str]:
    """Normalized changed paths, from explicit arguments or git."""
    if explicit:
        return sorted({normalize_path(item) for item in explicit if str(item).strip()})
    base_dir = Path(root).resolve()
    paths: set[str] = set()
    if base:
        if scope == "committed":
            spec = f"{base}...HEAD"
            proc = _git(base_dir, "diff", "--name-only", "--diff-filter=ACMRTUXB", spec)
        else:
            proc = _git(base_dir, "diff", "--name-only", "--diff-filter=ACMRTUXB", base)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip())
        paths.update(line for line in proc.stdout.splitlines() if line.strip())
        if scope != "committed":
            others = _git(base_dir, "ls-files", "--others", "--exclude-standard")
            if others.returncode == 0:
                paths.update(
                    line for line in others.stdout.splitlines() if line.strip())
    elif scope == "local":
        head = _git(base_dir, "rev-parse", "--verify", "HEAD")
        if head.returncode == 0:
            proc = _git(base_dir, "diff", "--name-only", "--diff-filter=ACMRTUXB", "HEAD")
            if proc.returncode == 0:
                paths.update(
                    line for line in proc.stdout.splitlines() if line.strip())
        others = _git(base_dir, "ls-files", "--others", "--exclude-standard")
        if others.returncode == 0:
            paths.update(line for line in others.stdout.splitlines() if line.strip())
    return sorted({normalize_path(item) for item in paths if normalize_path(item)})


def _module_variants(rel: str) -> tuple[set[str], set[str]]:
    """(dotted modules, leaf names) for a changed Python path."""
    if not rel.endswith(".py"):
        return set(), set()
    parts = rel[:-3].split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    dotted = {".".join(parts)}
    if len(parts) > 2:
        dotted.add(".".join(parts[:-1]))
    leaf = set()
    if len(parts) >= 2 and len(parts[-1]) >= 4:
        leaf.add(parts[-1])
    return dotted, leaf


def _test_references(text: str, rel: str) -> bool:
    """Fast static reference check for a changed file in a test file."""
    norm = normalize_path(rel)
    basename = posixpath.basename(norm)
    if norm in text or basename in text:
        return True
    dotted, leaf = _module_variants(norm)
    for mod in dotted:
        escaped = re.escape(mod)
        if re.search(rf"(?:from|import)\s+{escaped}\b", text):
            return True
        if re.search(rf"\b{escaped}\b", text):
            return True
    for name in leaf:
        escaped = re.escape(name)
        if re.search(
                rf"(?:from\s+[^\n]+\s+import\s+[^\n]*\b{escaped}\b"
                rf"|(?:^|\n)\s*import\s+[^\n]*\b{escaped}\b)",
                text):
            return True
    return False


def compute_affected_tests(
    root: str | Path,
    changed: Sequence[str],
    *,
    all_tests: Sequence[str] | None = None,
) -> list[str]:
    """Select test files touched by, or statically referencing, changed areas."""
    base = Path(root).resolve()
    tests = sorted(all_tests or discover_test_files(base))
    changed_norm = [normalize_path(item) for item in changed if normalize_path(item)]
    changed_set = set(changed_norm)
    selected: set[str] = set()
    for rel in changed_norm:
        if rel in tests:
            selected.add(rel)
        if rel.startswith("docs/") or posixpath.basename(rel) in {
                "README.md", "QUICKSTART.md", "MODEL_GUIDE.md",
                "TECHNIQUES.md", "CHANGELOG.md", "RELEASE.md",
                "README.es.md", "QUICKSTART.es.md",
                "MODEL_GUIDE.es.md", "TECHNIQUES.es.md"}:
            for candidate in (
                "tests/test_doc_sync.py",
                "tests/test_i18n_and_docs_integrity.py",
            ):
                if candidate in tests:
                    selected.add(candidate)
    if not changed_norm:
        return []
    test_texts: dict[str, str] = {}
    for test in tests:
        try:
            test_texts[test] = (base / test).read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            test_texts[test] = ""
    for test, text in test_texts.items():
        if test in changed_set:
            continue
        for rel in changed_norm:
            if rel.startswith("docs/") and test in selected:
                continue
            if _test_references(text, rel):
                selected.add(test)
                break
    # Naming convention linkage (test_<stem>.py) even when the test uses
    # dynamic imports or subprocesses.
    by_name: dict[str, list[str]] = {}
    for test in tests:
        name = posixpath.basename(test)
        stem = name[len("test_"):-len(".py")] if name.startswith("test_") else name[:-3]
        by_name.setdefault(stem, []).append(test)
    for rel in changed_norm:
        if rel.startswith("docs/"):
            continue
        stem = posixpath.splitext(posixpath.basename(rel))[0]
        if stem.startswith("test_"):
            stem = stem[len("test_"):]
        selected.update(by_name.get(stem, ()))
    return sorted(selected)


def build_preflight_plan(
    root: str | Path,
    changed: Sequence[str],
    *,
    wheel_paths: Sequence[str | Path] = (),
    dist_dir: str | Path | None = None,
) -> dict[str, Any]:
    base = Path(root).resolve()
    changed_norm = sorted({normalize_path(item) for item in changed if normalize_path(item)})
    py_changes = [
        rel for rel in changed_norm
        if rel.endswith(".py") and rel.startswith(("pedacito/", "tests/", "scripts/"))
    ]
    lint_targets: list[str] = []
    if "pyproject.toml" in changed_norm:
        lint_targets = ["pedacito/", "tests/", "scripts/"]
    elif py_changes:
        lint_targets = sorted(py_changes)
    affected = compute_affected_tests(base, changed_norm)
    serial = set(SERIAL_ONLY_TESTS)
    affected_serial = [t for t in affected if t in serial]
    affected_parallel = [t for t in affected if t not in serial]
    workflow_report = validate_workflows(base)
    browser_report = check_browser_install(base, require=False)
    wheel_report = check_wheels(base, wheel_paths=wheel_paths, dist_dir=dist_dir)
    quality_relevant = bool(
        any(rel.startswith(("pedacito/", "scripts/")) or rel == "pyproject.toml"
            for rel in changed_norm)
        or "perf_budget.json" in changed_norm
        or "scripts/dead_code_allowlist.json" in changed_norm
    )
    commands: list[dict[str, Any]] = []
    if lint_targets:
        commands.append({
            "name": "lint",
            "argv": [sys.executable, "-m", "ruff", "check", *lint_targets],
        })
    if quality_relevant:
        commands.append({
            "name": "quality-gate-fast",
            "argv": [
                sys.executable, "scripts/quality_gate.py",
                "--dead-code", "--prompt-bloat", "--json",
            ],
        })
    if affected_parallel:
        commands.append({
            "name": "affected-tests",
            "argv": [
                sys.executable, "-m", "pytest", "-q",
                *affected_parallel,
            ],
        })
    if affected_serial:
        commands.append({
            "name": "affected-tests-serial",
            "argv": [
                sys.executable, "-m", "pytest", "-q", "-n", "0",
                *affected_serial,
            ],
        })
    static_errors = sorted(
        workflow_report["errors"]
        + browser_report.get("errors", [])
        + wheel_report["errors"]
    )
    return {
        "ok": not static_errors,
        "root": normalize_path(base),
        "changed_files": changed_norm,
        "lint_targets": lint_targets,
        "affected_tests": affected,
        "affected_tests_parallel": affected_parallel,
        "affected_tests_serial": affected_serial,
        "quality_gate_relevant": quality_relevant,
        "workflows": {
            "ok": workflow_report["ok"],
            "errors": workflow_report["errors"],
            "files": workflow_report["files"],
        },
        "browser": browser_report,
        "wheel": wheel_report,
        "commands": commands,
        "errors": static_errors,
    }


def _run_command(argv: Sequence[str], cwd: Path) -> dict[str, Any]:
    proc = subprocess.run(
        list(argv),
        cwd=str(cwd),
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return {
        "argv": list(argv),
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "ok": proc.returncode == 0,
    }


def run_preflight_plan(
    plan: Mapping[str, Any],
    root: str | Path = REPO_ROOT,
) -> dict[str, Any]:
    base = Path(root).resolve()
    results: list[dict[str, Any]] = []
    ok = bool(plan.get("ok"))
    for command in plan.get("commands", []):
        result = _run_command(command["argv"], base)
        result["name"] = command["name"]
        results.append(result)
        if not result["ok"]:
            ok = False
    return {
        **plan,
        "ok": ok,
        "results": results,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _add_common_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", default=str(REPO_ROOT),
                        help="repository checkout to inspect")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    sub = parser.add_subparsers(dest="command", required=True)

    select = sub.add_parser("select-shard", help="Print one normalized test shard.")
    _add_common_root(select)
    select.add_argument("--shard", type=int, required=True)
    select.add_argument("--total", type=int, required=True)
    select.add_argument("--json", action="store_true")

    serial = sub.add_parser("select-serial", help="Print the serial-only test modules.")
    _add_common_root(serial)
    serial.add_argument("--json", action="store_true")

    manifest = sub.add_parser("manifest", help="Emit and prove the shard manifest.")
    _add_common_root(manifest)
    manifest.add_argument("--windows-total", type=int, default=3)
    manifest.add_argument("--json", action="store_true")

    validate = sub.add_parser("validate-ci", help="Validate workflows, shards and assets.")
    _add_common_root(validate)
    validate.add_argument("--json", action="store_true")

    browser = sub.add_parser("browser", help="Validate Playwright/Chromium version wiring.")
    _add_common_root(browser)
    browser.add_argument("--require", action="store_true",
                         help="Fail when Playwright is not installed.")
    browser.add_argument("--json", action="store_true")

    wheel = sub.add_parser("wheel", help="Validate pyproject wheel manifest and wheels.")
    _add_common_root(wheel)
    wheel.add_argument("--wheel", action="append", default=[])
    wheel.add_argument("--dist", default=None)
    wheel.add_argument("--json", action="store_true")

    preflight = sub.add_parser("preflight", help="Run the shared changed-area preflight.")
    _add_common_root(preflight)
    preflight.add_argument("--base", default=None)
    preflight.add_argument("--scope", choices=("local", "committed"), default="local")
    preflight.add_argument("--files", nargs="*", default=None)
    preflight.add_argument("--dry-run", action="store_true")
    preflight.add_argument("--plan-only", action="store_true")
    preflight.add_argument("--wheel", action="append", default=[])
    preflight.add_argument("--dist", default=None)
    preflight.add_argument("--json", action="store_true")
    return parser


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    json_out = bool(getattr(args, "json", False))

    if args.command == "select-shard":
        root = Path(args.root).resolve()
        try:
            files = select_shard(discover_test_files(root), args.shard, args.total)
        except ValueError as exc:
            if json_out:
                _print_json({"ok": False, "error": str(exc)})
            else:
                print(f"error: {exc}", file=sys.stderr)
            return 2
        if json_out:
            _print_json({"ok": True, "shard": args.shard, "total": args.total,
                         "files": files})
        else:
            print(" ".join(files))
        return 0

    if args.command == "select-serial":
        root = Path(args.root).resolve()
        files = serial_only_tests(root)
        missing = [item for item in files if not (root / item).is_file()]
        if json_out:
            _print_json({"ok": not missing, "files": files, "missing": missing})
        else:
            if missing:
                print("missing serial-only modules: " + ", ".join(missing),
                      file=sys.stderr)
                return 1
            print(" ".join(files))
        return 1 if missing else 0

    if args.command == "manifest":
        report = shard_manifest(args.root, windows_total=args.windows_total)
        if json_out:
            _print_json(report)
        else:
            print(
                f"ok={report['ok']} tests={report['total_test_files']} "
                f"sharded={report['sharded_test_files']} "
                f"serial={len(report['serial_present'])} "
                f"sha256={report['sha256']}")
            for err in report["errors"]:
                print(f"error: {err}", file=sys.stderr)
        return 0 if report["ok"] else 1

    if args.command == "validate-ci":
        report = validate_workflows(args.root)
        manifest = shard_manifest(args.root)
        wheel_report = validate_wheel_manifest(args.root)
        browser_report = check_browser_install(args.root, require=False)
        errors = sorted(set(
            report["errors"] + manifest["errors"]
            + wheel_report["errors"] + browser_report.get("errors", [])))
        payload = {
            "ok": not errors,
            "errors": errors,
            "workflows": report,
            "shard_manifest": manifest,
            "wheel": wheel_report,
            "browser": browser_report,
        }
        if json_out:
            _print_json(payload)
        else:
            print(f"validate-ci: {'PASS' if not errors else 'FAIL'}")
            for err in errors:
                print(f"  - {err}")
        return 0 if not errors else 1

    if args.command == "browser":
        report = check_browser_install(args.root, require=args.require)
        if json_out:
            _print_json(report)
        else:
            print(f"browser: {'PASS' if report['ok'] else 'FAIL'}")
            for err in report.get("errors", []):
                print(f"  - {err}")
        return 0 if report["ok"] else 1

    if args.command == "wheel":
        report = check_wheels(args.root, wheel_paths=args.wheel,
                              dist_dir=args.dist)
        if json_out:
            _print_json(report)
        else:
            print(f"wheel: {'PASS' if report['ok'] else 'FAIL'}")
            for err in report["errors"]:
                print(f"  - {err}")
        return 0 if report["ok"] else 1

    if args.command == "preflight":
        root = Path(args.root).resolve()
        try:
            changed = changed_files(
                root, base=args.base, scope=args.scope, explicit=args.files)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        plan = build_preflight_plan(
            root, changed, wheel_paths=args.wheel, dist_dir=args.dist)
        if args.dry_run or args.plan_only:
            if json_out:
                _print_json(plan)
            else:
                print(
                    f"preflight plan: changed={len(plan['changed_files'])} "
                    f"lint={len(plan['lint_targets'])} "
                    f"tests={len(plan['affected_tests'])} "
                    f"errors={len(plan['errors'])}")
                for command in plan["commands"]:
                    print("  " + " ".join(command["argv"]))
                for err in plan["errors"]:
                    print(f"  - {err}")
            return 0 if plan["ok"] else 1
        result = run_preflight_plan(plan, root)
        if json_out:
            _print_json(result)
        else:
            print(
                f"preflight: {'PASS' if result['ok'] else 'FAIL'} "
                f"(changed={len(changed)}, tests={len(plan['affected_tests'])})")
            for err in result["errors"]:
                print(f"  - {err}")
            for item in result.get("results", []):
                print(f"  [{item['name']}] {'OK' if item['ok'] else 'FAIL'}")
                if not item["ok"]:
                    tail = ((item.get("stdout") or "") + "\n"
                            + (item.get("stderr") or "")).strip()
                    for line in tail.splitlines()[-20:]:
                        print(f"    {line}")
        return 0 if result["ok"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
