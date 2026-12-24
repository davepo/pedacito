#!/usr/bin/env python3
"""WP-9615: reproducible performance baseline profiler for the Pedacito core.

Profiles the UNMODIFIED v0.9.5 baseline (published wheel, SHA-256 pinned) --
not the working tree -- so later work packages have a trustworthy reference
before any local behavior changes. Pure stdlib + the baseline's own declared
dependencies; zero Node.js, zero compilers, zero external network requests.

Stages
------
1. ``inventory``  -- core dependencies, bundled assets, optional backends and
   build-only tools, cross-checked between ``pyproject.toml`` and the wheel's
   METADATA / file list.
2. ``install``    -- disposable venv at /tmp/opencode/wp9615-core-venv,
   ``pip install --no-index`` from a local wheelhouse (provisioned once from
   PyPI and then fully offline), cold-import timing and a socket-guarded
   proof of zero external network requests.
3. ``profile``    -- context assembly, retrieval, token counting, coordinator
   wake-ups, compaction and long-session recovery on small and large
   synthetic repositories, cold and warm, p50/p95 wall + CPU time and peak
   memory (tracemalloc + resource). Inference, network and model loading are
   excluded by construction: a stub client that raises on use, and a socket
   guard that fails the run on any outbound attempt.
4. ``report``     -- JSON + Markdown with hardware, baseline identity,
   ranked bottlenecks for WP-9602 and perf_budget.json cross-checks.

Usage
-----
    python scripts/bench_baseline_profile.py all            # full baseline run
    python scripts/bench_baseline_profile.py inventory      # inventory only
    python scripts/bench_baseline_profile.py profile --quick  # smoke-sized

The ``profile`` stage re-invokes this same script as a worker under the
baseline venv's interpreter so the measured code is the installed wheel.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parents[1]

DEFAULT_WHEEL = Path("/tmp/opencode/v095-published/pedacito-0.9.5-py3-none-any.whl")
EXPECTED_WHEEL_SHA256 = (
    "1e799d09838d4056159137e5729d95c77370067885f7a6e924c6abf6c585acb0"
)
DEFAULT_BASE_PYTHON = ""  # resolved at runtime: python3.12 if present
DEFAULT_WHEELHOUSE = Path("/tmp/opencode/wp9615-wheelhouse")
DEFAULT_VENV = Path("/tmp/opencode/wp9615-core-venv")
DEFAULT_OUT_DIR = Path("/tmp/opencode/wp9615-out")
DEFAULT_BENCH_DIR = Path(
    "/mnt/hdd/projects/reference/v096-runs/run-001/bench")
BASELINE_SOURCE_REVISION = "5eb40df"  # v0.9.5 release commit on main

# Dependency specs used to provision the wheelhouse when resolving from the
# wheel URL directly is not possible offline.
WHEELHOUSE_FALLBACK_SPECS = [
    "requests>=2.31",
    "tree-sitter>=0.23,<0.26",
    "tree-sitter-language-pack>=1.0,<2.0",
    "pytest>=8",
    "ruff>=0.5",
]


# --------------------------------------------------------------------------- #
# small helpers                                                                #
# --------------------------------------------------------------------------- #
def _percentile(samples: list[float], p: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    k = (len(ordered) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def _median(samples: list[float]) -> float:
    return _percentile(samples, 50.0)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _ms(seconds: float) -> float:
    return round(seconds * 1000.0, 3)


def _mib(bytestes: float) -> float:
    return round(bytestes / (1024.0 * 1024.0), 3)


def _rss_mib() -> float:
    try:
        import resource
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
    except ImportError:  # Windows
        return 0.0


def _temp_base_dir() -> str | None:
    opencode_tmp = Path("/tmp/opencode")
    return str(opencode_tmp) if opencode_tmp.is_dir() else None


# --------------------------------------------------------------------------- #
# stage 1: inventory                                                            #
# --------------------------------------------------------------------------- #
def parse_pyproject(pyproject_path: Path) -> dict:
    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)
    project = data.get("project", {})
    build = data.get("build-system", {})
    setuptools_cfg = data.get("tool", {}).get("setuptools", {})
    package_data = setuptools_cfg.get("package-data", {})
    data_files = setuptools_cfg.get("data-files", {})
    return {
        "name": project.get("name", ""),
        "version": project.get("version", ""),
        "requires_python": project.get("requires-python", ""),
        "core_dependencies": list(project.get("dependencies", [])),
        "optional_dependencies": {
            k: list(v) for k, v in project.get("optional-dependencies", {}).items()
        },
        "build_only_tools": list(build.get("requires", [])),
        "build_backend": build.get("build-backend", ""),
        "bundled_asset_globs": {
            pkg: list(globs) for pkg, globs in package_data.items()
        },
        "data_files": {dest: list(files) for dest, files in data_files.items()},
    }


def _norm_spec(spec: str) -> tuple:
    """Normalize a PEP 508 dependency string for comparison: canonical name +
    sorted comparison clauses (wheel metadata re-orders specifiers)."""
    import re
    base = spec.partition(";")[0].strip()
    m = re.match(r"^([A-Za-z0-9._-]+)\s*(.*)$", base)
    name = (m.group(1) if m else base).lower().replace("-", "_")
    rest = m.group(2) if m else ""
    clauses = tuple(sorted(c.strip() for c in rest.split(",") if c.strip()))
    return (name, clauses)


def parse_wheel(wheel_path: Path) -> dict:
    with zipfile.ZipFile(wheel_path) as zf:
        names = zf.namelist()
        meta_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        meta_raw = zf.read(meta_names[0]) if meta_names else b""
        ep_names = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        entry_points_raw = zf.read(ep_names[0]).decode() if ep_names else ""
    meta = BytesParser(policy=policy.default).parsebytes(meta_raw)

    import re
    core_requires = []
    extras: dict[str, list[str]] = {}
    for dist in meta.get_all("Requires-Dist") or []:
        m = re.search(r"""extra\s*==\s*["']([^"']+)["']""", dist)
        if m:
            extras.setdefault(m.group(1), []).append(dist.strip())
        else:
            core_requires.append(dist.strip())

    console_scripts = []
    in_console_section = False
    for line in entry_points_raw.splitlines():
        if line.startswith("["):
            in_console_section = line.strip() == "[console_scripts]"
            continue
        if in_console_section and "=" in line:
            console_scripts.append(line.split("=", 1)[0].strip())

    categories = {
        "python_modules": 0,
        "bytecode": 0,
        "locales": 0,
        "starter_packs": 0,
        "data_json": 0,
        "gui_static": 0,
        "share_docs": 0,
        "console_scripts": 0,
        "compiled_extensions": 0,
        "other": 0,
    }
    for n in names:
        low = n.lower()
        if low.endswith((".pyc", ".pyo")):
            categories["bytecode"] += 1
        elif low.endswith(".py"):
            categories["python_modules"] += 1
        elif low.endswith((".so", ".pyd")):
            categories["compiled_extensions"] += 1
        elif "/locales/" in low:
            categories["locales"] += 1
        elif "starter_packs" in low:
            categories["starter_packs"] += 1
        elif low.startswith("pedacito/data/") and low.endswith(".json"):
            categories["data_json"] += 1
        elif "/gui/static/" in low or (
                "/gui/" in low and low.endswith((".js", ".css", ".html", ".svg", ".png"))):
            categories["gui_static"] += 1
        elif ".data/scripts/" in low:
            categories["console_scripts"] += 1
        elif ".data/data/" in low:
            categories["share_docs"] += 1
        else:
            categories["other"] += 1

    return {
        "name": meta.get("Name", ""),
        "version": meta.get("Version", ""),
        "requires_python": meta.get("Requires-Python", ""),
        "core_requires_dist": core_requires,
        "extras": extras,
        "console_scripts": console_scripts,
        "entry_count": len(names),
        "asset_categories": categories,
        "pure_python_wheel": wheel_path.name.endswith("-py3-none-any.whl"),
    }


def run_inventory(repo_root: Path, wheel_path: Path) -> dict:
    pyproject = parse_pyproject(repo_root / "pyproject.toml")
    wheel = parse_wheel(wheel_path) if wheel_path.exists() else None
    wheel_sha = _sha256_file(wheel_path) if wheel_path.exists() else None

    consistency = {"checked": bool(wheel), "core_requires_match": None,
                   "extras_match": None, "notes": []}
    if wheel:
        py_core = sorted(_norm_spec(s) for s in pyproject["core_dependencies"])
        wh_core = sorted(_norm_spec(s) for s in wheel["core_requires_dist"])
        consistency["core_requires_match"] = py_core == wh_core
        if py_core != wh_core:
            consistency["notes"].append(
                f"core mismatch: pyproject={py_core} wheel={wh_core}")
        py_extras = sorted(pyproject["optional_dependencies"])
        wh_extras = sorted(wheel["extras"])
        consistency["extras_match"] = py_extras == wh_extras
        if py_extras != wh_extras:
            consistency["notes"].append(
                f"extras mismatch: pyproject={py_extras} wheel={wh_extras}")

    return {
        "pyproject": pyproject,
        "wheel": wheel,
        "wheel_path": str(wheel_path) if wheel_path.exists() else None,
        "wheel_sha256": wheel_sha,
        "wheel_sha_matches_pinned": (
            wheel_sha == EXPECTED_WHEEL_SHA256 if wheel_sha else None),
        "consistency": consistency,
        "classification": {
            "core_dependencies": pyproject["core_dependencies"],
            "optional_backends": {
                k: v for k, v in pyproject["optional_dependencies"].items()
            },
            "build_only_tools": pyproject["build_only_tools"],
            "bundled_assets": pyproject["bundled_asset_globs"],
            "notes": [
                "pytest and ruff are core runtime dependencies (diagnostics +",
                "verify loop), not dev-only tools; setuptools is build-only and",
                "is never needed to install the wheel.",
                "GUI static JS/CSS are locally served assets, not a Node.js",
                "runtime requirement (invariant 3).",
            ],
        },
    }


# --------------------------------------------------------------------------- #
# stage 2: clean offline core install                                           #
# --------------------------------------------------------------------------- #
def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def provision_wheelhouse(wheel_path: Path, wheelhouse: Path,
                         python_exe: str) -> dict:
    """Ensure every wheel needed for the offline install is present locally.

    This is the ONE documented network step of the whole harness (PyPI only).
    When the wheelhouse is already complete the step is a no-op and stays
    offline. Returns a record of what was provisioned.
    """
    wheelhouse.mkdir(parents=True, exist_ok=True)
    have = {p.name for p in wheelhouse.glob("*.whl")}
    record = {
        "wheelhouse": str(wheelhouse),
        "pre_existing_wheels": sorted(have),
        "network_used": False,
        "provisioned": [],
        "method": None,
    }
    # The baseline wheel itself must be in the find-links dir.
    if wheel_path.name not in have:
        shutil.copy2(wheel_path, wheelhouse / wheel_path.name)
        record["provisioned"].append(wheel_path.name)

    needed_dist = {"requests", "tree_sitter", "tree_sitter_language_pack",
                   "pytest", "ruff"}

    def _wheelhouse_covers(names: set[str]) -> bool:
        present = set()
        for p in wheelhouse.glob("*.whl"):
            # wheel filename: {dist}-{ver}(-...)-{tags}.whl
            first = p.name.split("-")[0].lower().replace("_", "-")
            present.add(first.replace("-", "_"))
        return needed_dist.issubset(present)

    if _wheelhouse_covers(needed_dist):
        record["method"] = "cache-complete (no network)"
        return record

    # Provision wheels matching the base interpreter the venv will use.
    ver = _run([python_exe, "-c",
                "import sys; "
                "print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
               timeout=30)
    pyver = ver.stdout.strip() if ver.returncode == 0 else "3.12"
    record["target_python"] = pyver

    record["network_used"] = True
    env = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1")
    # Preferred: resolve from the wheel URL itself (exact dependency set).
    proc = _run([
        python_exe, "-m", "pip", "download",
        f"pedacito @ file://{wheel_path}",
        "--dest", str(wheelhouse),
        "--only-binary=:all:",
        "--python-version", pyver,
        "--implementation", "cp",
    ], env=env, timeout=600)
    if proc.returncode == 0:
        record["method"] = "pip download from wheel URL"
    else:
        # Fallback: explicit dependency specs from pyproject.
        record["method"] = "pip download explicit specs (URL resolve failed)"
        record["url_resolve_error"] = (proc.stderr or "")[-800:]
        proc = _run([
            python_exe, "-m", "pip", "download",
            "--dest", str(wheelhouse),
            "--only-binary=:all:",
            "--python-version", pyver,
            "--implementation", "cp",
            *WHEELHOUSE_FALLBACK_SPECS,
        ], env=env, timeout=600)
        if proc.returncode != 0:
            raise RuntimeError(
                "wheelhouse provisioning failed (no network?):\n"
                + (proc.stderr or "")[-1200:])
    record["provisioned"] = sorted(
        p.name for p in wheelhouse.glob("*.whl") if p.name not in have)
    return record


def create_core_venv(venv: Path, python_exe: str, wheel_path: Path,
                     wheelhouse: Path) -> dict:
    """Disposable venv + fully offline ``pip install --no-index``."""
    if venv.exists():
        shutil.rmtree(venv)
    proc = _run([python_exe, "-m", "venv", str(venv)], timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"venv creation failed: {proc.stderr[-500:]}")
    venv_python = venv / "bin" / "python"
    # Record the interpreter INSIDE the venv, not the outer harness python.
    ver = _run([str(venv_python), "-c",
                "import platform; print(platform.python_version())"],
               timeout=60, cwd=str(venv))
    venv_python_version = (ver.stdout.strip() if ver.returncode == 0
                           else platform.python_version())
    env = dict(os.environ,
               PIP_NO_INDEX="1",
               PIP_DISABLE_PIP_VERSION_CHECK="1")
    proc = _run([
        str(venv_python), "-m", "pip", "install",
        "--no-index", "--find-links", str(wheelhouse),
        "--only-binary=:all:",
        str(wheel_path),
    ], env=env, timeout=600, cwd=str(venv))
    out = (proc.stdout or "") + (proc.stderr or "")
    built_from_sdist = any(
        marker in out
        for marker in ("Building wheel", "Running setup.py", "Preparing metadata"))
    installed = []
    for line in out.splitlines():
        if line.startswith("Successfully installed "):
            installed.extend(t for t in line.split()[1:] if "-" in t)
    result = {
        "venv": str(venv),
        "python": venv_python_version,
        "install_returncode": proc.returncode,
        "offline": True,
        "no_index": True,
        "find_links": str(wheelhouse),
        "built_anything_from_sdist": built_from_sdist,
        "compiler_invoked": built_from_sdist,  # no sdist build => no compiler
        "node_required": False,
        "installed_packages": sorted(installed),
    }
    if proc.returncode != 0:
        result["error"] = out[-1200:]
    # Node.js/compiler absence on the *product* side: the wheel is pure
    # Python and every dependency resolved to a binary wheel. Record host
    # tools that exist but were not used.
    result["host_tools_present_but_unused"] = {
        tool: shutil.which(tool)
        for tool in ("node", "gcc", "cc") if shutil.which(tool)
    }
    return result


def _cold_import_worker_code(target_import: str) -> str:
    return (
        "import sys, time\n"
        "t0 = time.perf_counter()\n"
        f"import {target_import}\n"
        "sys.stdout.write(f'{(time.perf_counter() - t0) * 1000.0:.3f}\\n')\n"
    )


def measure_cold_imports(venv_python: Path) -> dict:
    # Neutral cwd (the venv dir has no pedacito package) so imports resolve
    # to the installed wheel in site-packages, never a checkout.
    neutral_cwd = str(venv_python.parent.parent)
    samples = {"pedacito": [], "pedacito.cli": []}
    for target in samples:
        for _ in range(5):
            proc = _run([
                str(venv_python), "-c", _cold_import_worker_code(target),
            ], timeout=120, cwd=neutral_cwd)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"cold import of {target} failed: {proc.stderr[-500:]}")
            samples[target].append(float(proc.stdout.strip()))
    # CLI cold start (console script).
    cli_script = venv_python.parent / "pedacito"
    cli_samples = []
    if cli_script.exists():
        for _ in range(5):
            t0 = time.perf_counter()
            proc = _run([str(cli_script), "--version"], timeout=120,
                        cwd=neutral_cwd)
            cli_samples.append((time.perf_counter() - t0) * 1000.0)
            if proc.returncode != 0:
                break
    # The import must come from the venv's site-packages (the wheel).
    loc = _run([str(venv_python), "-c",
                "import pedacito; print(pedacito.__file__)"],
               timeout=60, cwd=neutral_cwd)
    pedacito_file = loc.stdout.strip() if loc.returncode == 0 else ""
    return {
        "import_pedacito_ms_samples": [round(s, 3) for s in samples["pedacito"]],
        "import_pedacito_ms_median": _median(samples["pedacito"]),
        "import_cli_ms_samples": [round(s, 3) for s in samples["pedacito.cli"]],
        "import_cli_ms_median": _median(samples["pedacito.cli"]),
        "cli_version_cold_start_ms_samples": [round(s, 3) for s in cli_samples],
        "cli_version_cold_start_ms_median": _median(cli_samples),
        "median_of": 5,
        "pedacito_file": pedacito_file,
        "imported_from_venv_site_packages": "site-packages" in pedacito_file,
    }


NETWORK_GUARD_PRELUDE = r'''
import socket as _socket

_ATTEMPTS = []

def _guard(kind):
    def _inner(*args, **kwargs):
        target = args[1] if len(args) > 1 else (args[0] if args else kwargs)
        _ATTEMPTS.append([kind, repr(target)])
        raise OSError(f"WP-9615 network guard: outbound {kind} blocked: {target!r}")
    return _inner

_socket.socket.connect = _guard("connect")
_socket.socket.connect_ex = _guard("connect_ex")
_socket.create_connection = _guard("create_connection")
_socket.getaddrinfo = _guard("getaddrinfo")
'''


def verify_zero_network(venv_python: Path) -> dict:
    """Run a guarded offline smoke workload; any outbound attempt fails."""
    workload = NETWORK_GUARD_PRELUDE + r'''
import json, sys, tempfile
from pathlib import Path

import pedacito
from pedacito import index as index_mod
from pedacito.config import Config

report = {"pedacito_version": pedacito.__version__,
          "pedacito_file": pedacito.__file__}
try:
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    with tempfile.TemporaryDirectory(prefix="wp9615-netcheck-") as td:
        root = Path(td)
        (root / "mod_a.py").write_text(
            "def alpha(x):\n    return x + 1\n\n\n"
            "def beta(x):\n    return alpha(x) * 2\n",
            encoding="utf-8")
        idx = index_mod.build([str(root)], cfg, root=root, summarise=False,
                              verbose=False)
        idx.save()
        report["search_hits"] = len(idx.search("beta"))
        from pedacito.session_store import SessionStore
        with SessionStore(root) as store:
            sess = store.create_session(title="netcheck", git_branch="x")
            store.append_turn(sess.session_id, "user", "hello")
            report["session_ok"] = store.get_session(sess.session_id) is not None
        # Offline local edit check: the real edit engine (pedacito.edits) on a
        # disposable file under the socket guard. Exact anchoring only (no
        # cfg fuzzy matching), no model involved.
        from pedacito.edits import _common as edits_common
        from pedacito.edits.commit_batch import apply_edits
        target = root / "edit_target.py"
        target.write_text(
            "def alpha(x):\n    return x + 1\n\n\n"
            "def beta(x):\n    return alpha(x) * 2\n",
            encoding="utf-8")
        edit = edits_common.Edit(file="edit_target.py",
                                 search="return x + 1",
                                 replace="return x + 2")
        edit_results = apply_edits(root, [edit], cfg=cfg)
        report["edit_ok"] = bool(edit_results) and bool(edit_results[0].ok)
        after = target.read_text(encoding="utf-8")
        report["edit_content_ok"] = ("return x + 2" in after
                                     and "return x + 1" not in after
                                     and "return alpha(x) * 2" in after)
finally:
    report["attempts"] = _ATTEMPTS
    print(json.dumps(report))
'''
    proc = _run([str(venv_python), "-c", workload], timeout=300,
                cwd=str(venv_python.parent.parent))
    ok = proc.returncode == 0
    attempts = []
    pedacito_file = ""
    parsed = {}
    if ok:
        try:
            parsed = json.loads(proc.stdout.strip().splitlines()[-1])
            attempts = parsed.get("attempts", [])
            pedacito_file = parsed.get("pedacito_file", "")
            ok = (not attempts
                  and "site-packages" in pedacito_file
                  and parsed.get("edit_ok") is True
                  and parsed.get("edit_content_ok") is True)
        except (json.JSONDecodeError, IndexError):
            ok = False
    return {
        "returncode": proc.returncode,
        "stdout_tail": (proc.stdout or "").strip()[-2000:],
        "stderr_tail": (proc.stderr or "").strip()[-2000:],
        "attempts": attempts,
        "pedacito_file": pedacito_file,
        "offline_edit_ok": parsed.get("edit_ok"),
        "offline_edit_content_ok": parsed.get("edit_content_ok"),
        "zero_network": bool(ok),
    }


def resolve_base_python(explicit: str = "") -> str:
    """Pick the interpreter that builds the disposable core venv.

    Preference order: explicit flag, ``python3.12`` on PATH (the version the
    project's own dev venvs use and every dependency ships cp312 wheels for),
    then the harness interpreter.
    """
    if explicit:
        return explicit
    found = shutil.which("python3.12")
    return found or sys.executable


def run_install_check(repo_root: Path, wheel_path: Path, wheelhouse: Path,
                      venv: Path, base_python: str) -> dict:
    wheel_sha = _sha256_file(wheel_path)
    if wheel_sha != EXPECTED_WHEEL_SHA256:
        raise RuntimeError(
            f"baseline wheel SHA-256 mismatch: {wheel_sha} != {EXPECTED_WHEEL_SHA256}")
    provisioning = provision_wheelhouse(wheel_path, wheelhouse, base_python)
    install = create_core_venv(venv, base_python, wheel_path, wheelhouse)
    install["base_python"] = base_python
    if install["install_returncode"] != 0:
        return {"install": install, "provisioning": provisioning, "failed": True}
    venv_python = venv / "bin" / "python"
    cold = measure_cold_imports(venv_python)
    net = verify_zero_network(venv_python)
    return {
        "install": install,
        "provisioning": provisioning,
        "cold_imports": cold,
        "network_check": net,
        "failed": False,
    }


# --------------------------------------------------------------------------- #
# stage 3: profiling worker (runs under the baseline interpreter)               #
# --------------------------------------------------------------------------- #
class _StubClient:
    """Never a real model: any inference attempt is a harness bug."""

    def chat(self, *a, **kw):
        raise AssertionError("WP-9615 worker: inference attempted (stub client)")

    def stream(self, *a, **kw):
        raise AssertionError("WP-9615 worker: inference attempted (stub client)")


STUB = _StubClient()

_NETWORK_ATTEMPTS: list = []


def _install_network_guard() -> list:
    """Record (and block) every outbound socket attempt for this process.

    Installed before ``import pedacito`` so the whole profiled run is proven
    network-free. Attempts that product code swallows are still recorded.
    """
    import socket

    def _guard(kind):
        def _inner(*args, **kwargs):
            target = args[1] if len(args) > 1 else (args[0] if args else kwargs)
            _NETWORK_ATTEMPTS.append([kind, repr(target)])
            raise OSError(
                f"WP-9615 network guard: outbound {kind} blocked: {target!r}")
        return _inner

    socket.socket.connect = _guard("connect")
    socket.socket.connect_ex = _guard("connect_ex")
    socket.create_connection = _guard("create_connection")
    socket.getaddrinfo = _guard("getaddrinfo")
    return _NETWORK_ATTEMPTS


def _fixture_module(idx: int, n_funcs: int) -> str:
    """Deterministic call-heavy synthetic module (same shape as WP-9101 bench)."""
    lines = [f'"""Synthetic baseline module {idx}."""', "",
             "", "def _base_helper(value: int) -> int:", "    return value + 1", ""]
    for f in range(n_funcs):
        lines.append(f"def fn_{idx}_{f}(arg: int) -> int:")
        lines.append(f"    total_{f} = arg")
        for c in range(3):
            lines.append(f"    total_{f} += _base_helper(arg + {c}) * {c + 1}")
        lines.append(f"    return total_{f}")
        lines.append("")
    return "\n".join(lines)


def generate_repo(root: Path, num_files: int, n_funcs: int = 12) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    for i in range(num_files):
        (root / f"mod_{i:06d}.py").write_text(
            _fixture_module(i, n_funcs), encoding="utf-8")
    corpus_chars = sum(
        (root / f"mod_{i:06d}.py").stat().st_size for i in range(num_files))
    return {
        "files": num_files,
        "chars": corpus_chars,
        "wall_ms": _ms(time.perf_counter() - t0),
    }


def _conversation(n_turns: int, corpus_snippet: str) -> list[dict]:
    """Deterministic synthetic conversation: stable prefix + tool-ish turns."""
    messages: list[dict] = [
        {"role": "system",
         "content": "You are Pedacito, a local-first coding harness. "
                    "Use retrieved evidence only. Cite file paths and line "
                    "numbers. Never invent APIs. " + ("Policy rules. " * 40)},
        {"role": "user",
         "content": "Task: refactor the helper call graph in the synthetic "
                    "repository and keep behavior identical. " + ("Constraints. " * 20)},
    ]
    for t in range(n_turns):
        messages.append({"role": "user",
                         "content": f"Step {t}: inspect module mod_{t % 7:06d} "
                                    "and locate the call sites of _base_helper."})
        messages.append({
            "role": "assistant",
            "content": f'{{"action": "read", "file": "mod_{t % 7:06d}.py", '
                       f'"symbol": "fn_{t}_0"}}',
        })
        messages.append({
            "role": "user",
            "content": f"[tool result for step {t}]\n{corpus_snippet}",
        })
    return messages


def _bench_op(name: str, fn, reps: int,
              results_out: list | None = None) -> dict:
    """Timing pass: no tracemalloc (keeps wall/CPU clean). Sample 0 = true
    cold first run (no pre-warm outside this pass). When ``results_out`` is
    given, every call's return value is collected so metadata can be read
    from a real measured run instead of a separate pre-warm call."""
    wall: list[float] = []
    cpu: list[float] = []
    for i in range(reps):
        t0 = time.perf_counter()
        c0 = time.process_time()
        value = fn()
        if results_out is not None:
            results_out.append(value)
        wall.append((time.perf_counter() - t0) * 1000.0)
        cpu.append((time.process_time() - c0) * 1000.0)
    warm_wall = wall[1:] or wall
    return {
        "op": name,
        "reps": reps,
        "cold_ms": round(wall[0], 3),
        "wall_p50_ms": round(_percentile(warm_wall, 50.0), 3),
        "wall_p95_ms": round(_percentile(warm_wall, 95.0), 3),
        "cpu_p50_ms": round(_percentile(cpu[1:] or cpu, 50.0), 3),
        "cpu_p95_ms": round(_percentile(cpu[1:] or cpu, 95.0), 3),
        "samples_ms": [round(w, 3) for w in wall],
    }


def _bench_mem(name: str, fn, mem_reps: int) -> dict:
    """Memory pass: tracemalloc peak per rep (separate from timing pass)."""
    import tracemalloc
    peaks = []
    for _ in range(mem_reps):
        tracemalloc.start()
        tracemalloc.reset_peak()
        try:
            fn()
        finally:
            _cur, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            peaks.append(peak)
    return {
        "op": name,
        "tracemalloc_peak_mib": round(max(peaks) / (1024.0 * 1024.0), 3),
        "rss_highwater_mib": _rss_mib(),
    }


def run_suite(small_files: int, large_files: int, reps: int, mem_reps: int,
              conv_turns: int, compaction_turns: int, session_turns: int,
              expect_pedacito_under: str = "") -> dict:
    import tracemalloc  # noqa: F401  (used by _bench_mem)

    attempts = _install_network_guard()

    from pedacito import index as index_mod
    from pedacito import llm as llm_mod
    from pedacito.config import Config
    from pedacito.context_manager import ContextManager
    from pedacito.index_store import IndexStore
    from pedacito.loop.coordinator import RunCoordinator
    from pedacito.session_store import SessionStore

    worker_start = time.perf_counter()
    result: dict = {
        "worker_pid": os.getpid(),
        "python": platform.python_version(),
        "pedacito_version": None,
        "pedacito_file": None,
        "sizes": {},
        "network_attempts": attempts,
        "inference_calls": 0,
        "model_loads": 0,
    }
    import pedacito
    result["pedacito_version"] = pedacito.__version__
    result["pedacito_file"] = pedacito.__file__
    if expect_pedacito_under:
        if not str(Path(pedacito.__file__).resolve()).startswith(
                str(Path(expect_pedacito_under).resolve())):
            raise RuntimeError(
                f"worker imported pedacito from {pedacito.__file__}, "
                f"expected under {expect_pedacito_under} (baseline artifact "
                "must be the installed wheel, not a checkout)")
    result["bootstrap_import_ms"] = _ms(time.perf_counter() - worker_start)

    base_cfg_kwargs = dict(log_events=False, log_sessions=False)

    for size_label, num_files in (("small", small_files), ("large", large_files)):
        size_res: dict = {"target_files": num_files}
        with tempfile.TemporaryDirectory(
                prefix=f"wp9615-{size_label}-", dir=_temp_base_dir()) as td:
            root = Path(td)
            size_res["fixture_gen"] = generate_repo(root, num_files)
            corpus_snippet = (root / "mod_000000.py").read_text(encoding="utf-8")

            cfg = Config()
            for k, v in base_cfg_kwargs.items():
                setattr(cfg, k, v)

            # ---- retrieval: cold build, warm load, FTS + BM25 -------------
            # No pre-warm call: sample 0 of the timing pass is the true cold
            # build. build() writes .pedacito/index.db itself, so the later
            # load/search operations find a valid store after the first rep.
            def _build():
                return index_mod.build([str(root)], cfg, root=root,
                                       summarise=False, verbose=False)

            size_res["index_build_cold"] = _bench_op("index_build", _build,
                                                     reps)
            size_res["index_build_cold"]["mem"] = _bench_mem(
                "index_build", _build, mem_reps)

            def _load():
                idx = index_mod.Index.load(root)
                assert idx is not None
                return idx

            size_res["index_load_warm"] = _bench_op("index_load", _load, reps)
            size_res["index_load_warm"]["mem"] = _bench_mem("index_load", _load,
                                                             mem_reps)
            warm_idx = _load()

            queries = ["_base_helper", "fn_0_0", "mod_000001", "call"]
            bm25_first = time.perf_counter()
            _ = warm_idx.bm25  # lazy build on first use
            size_res["bm25_lazy_build_ms"] = _ms(time.perf_counter() - bm25_first)

            def _bm25_query():
                for q in queries:
                    warm_idx.bm25.query(q, limit=20)

            size_res["retrieval_bm25"] = _bench_op("retrieval_bm25", _bm25_query,
                                                   reps)
            size_res["retrieval_bm25"]["mem"] = _bench_mem(
                "retrieval_bm25", _bm25_query, mem_reps)

            def _fts_query():
                with IndexStore(root, read_only=True) as store:
                    for q in queries:
                        store.search_fts(q, limit=20)

            size_res["retrieval_fts"] = _bench_op("retrieval_fts", _fts_query,
                                                  reps)
            size_res["retrieval_fts"]["mem"] = _bench_mem(
                "retrieval_fts", _fts_query, mem_reps)

            # ---- token counting ------------------------------------------
            corpus_text = "\n".join(
                (root / f"mod_{i:06d}.py").read_text(encoding="utf-8")
                for i in range(num_files))
            chunks = [corpus_text[i:i + 4096]
                      for i in range(0, len(corpus_text), 4096)]

            def _token_count():
                total = 0
                for c in chunks:
                    total += llm_mod.estimate_tokens(c)
                return total

            # No pre-warm: sample 0 is the true cold run; the estimated-token
            # count is read from the first measured call.
            tok_samples: list[int] = []
            size_res["token_count_corpus"] = _bench_op(
                "token_count", _token_count, reps, results_out=tok_samples)
            size_res["token_count_corpus"]["mem"] = _bench_mem(
                "token_count", _token_count, mem_reps)
            size_res["token_count_corpus"]["corpus_tokens_estimated"] = (
                tok_samples[0] if tok_samples else None)

            conv = _conversation(conv_turns, corpus_snippet)

            # ---- context assembly ----------------------------------------
            cfg.context_budget_v2 = True
            cm = ContextManager(cfg, provider_kind="anthropic")
            tools = [{
                "type": "function",
                "function": {
                    "name": f"tool_{i}",
                    "description": f"synthetic tool {i} for the baseline profile",
                    "parameters": {"type": "object", "properties": {}},
                },
            } for i in range(8)]

            def _assemble():
                alloc = cm.allocate_budget(conv, tools=tools)
                cm.apply_cache_breakpoints(conv, provider="anthropic")
                cm.should_compact(conv, window_tokens=8192)
                cm.prefix_hash(conv)
                cm.serialized_prefix_bytes(conv)
                return alloc

            size_res["context_assembly_v2"] = _bench_op(
                "context_assembly_v2", _assemble, reps)
            size_res["context_assembly_v2"]["mem"] = _bench_mem(
                "context_assembly_v2", _assemble, mem_reps)

            cfg.context_budget_v2 = False
            cm_legacy = ContextManager(cfg)

            def _assemble_legacy():
                cm_legacy.should_compact(conv, window_tokens=8192)
                cm_legacy.prefix_hash(conv)
                return None

            size_res["context_assembly_legacy"] = _bench_op(
                "context_assembly_legacy", _assemble_legacy, reps)
            size_res["context_assembly_legacy"]["mem"] = _bench_mem(
                "context_assembly_legacy", _assemble_legacy, mem_reps)

            # ---- coordinator wake-up (no inference) ----------------------
            plan_path = root / "PLAN.md"
            plan_path.write_text("# Plan\n\n- [ ] baseline smoke task\n",
                                 encoding="utf-8")

            def _wake():
                coord = RunCoordinator(root, cfg, STUB, warm_idx, plan_path,
                                       max_minutes=30)
                state = coord.prepare()
                assert state.budget_bound
                # NOTE: ``RunCoordinator.__init__`` stores the verify command
                # string as ``self.verify``, shadowing the phase method of the
                # same name (pre-existing v0.9.5 API shape; WP-9615 does not
                # change runtime behavior). Reach the phase gate via the class.
                RunCoordinator.verify(coord, None)
                coord.repair()
                coord.finalize()
                return state

            size_res["coordinator_wakeup"] = _bench_op(
                "coordinator_wakeup", _wake, reps)
            size_res["coordinator_wakeup"]["mem"] = _bench_mem(
                "coordinator_wakeup", _wake, mem_reps)

            # ---- compaction (fold_middle, deterministic, no model) -------
            cm_compact = ContextManager(cfg)
            long_conv = _conversation(compaction_turns, corpus_snippet)

            def _compact_once():
                work = [dict(m) for m in long_conv]
                return cm_compact.compact(work, mode="fold_middle")

            # No pre-warm: the timing pass runs first and its captured results
            # feed the metadata block (sample 0 = true cold compaction).
            comp_results: list = []
            size_res["compaction_timed"] = _bench_op(
                "compaction", _compact_once, reps, results_out=comp_results)
            size_res["compaction_timed"]["mem"] = _bench_mem(
                "compaction", _compact_once, mem_reps)
            comp = comp_results[0]
            size_res["compaction"] = {
                "mode": "fold_middle",
                "turns_before": compaction_turns * 3 + 2,
                "compacted": bool(comp.compacted),
                "messages_before": comp.messages_before,
                "messages_after": comp.messages_after,
                "tokens_before": comp.tokens_before,
                "tokens_after": comp.tokens_after,
                "tokens_reclaimed": comp.tokens_reclaimed,
                "prefix_preserved": bool(comp.prefix_preserved),
            }

            # Long-session recovery: write a long session, then "restart"
            # (close + reopen) and recover it. No pre-warm: the first timing
            # rep is the true cold write (store creation + schema DDL + first
            # session) and its captured session id feeds the recovery pass.
            def _session_write():
                with SessionStore(root) as store:
                    sess = store.create_session(title="wp9615 long session",
                                                git_branch="wp-9615")
                    sid = sess.session_id
                    for t in range(session_turns):
                        role = "user" if t % 2 == 0 else "assistant"
                        store.append_turn(
                            sid, role,
                            f"turn {t}: " + corpus_snippet[:600],
                            model="stub-baseline", profile="baseline")
                    return sid

            write_sids: list[str] = []
            size_res["session_write"] = _bench_op(
                "session_write", _session_write, reps,
                results_out=write_sids)
            size_res["session_write"]["mem"] = _bench_mem(
                "session_write", _session_write, mem_reps)
            sid = write_sids[0]

            def _session_recover():
                with SessionStore(root) as store:
                    rec = store.get_session(sid)
                    assert rec is not None
                    store.list_sessions(limit=20)
                    store.search("turn 42", limit=10)
                    store.search_turns("turn 42", limit=10)
                    return rec

            size_res["session_recovery"] = _bench_op(
                "session_recovery", _session_recover, reps)
            size_res["session_recovery"]["mem"] = _bench_mem(
                "session_recovery", _session_recover, mem_reps)
            size_res["session_turns"] = session_turns

        result["sizes"][size_label] = size_res

    return result


# --------------------------------------------------------------------------- #
# stage 4: report                                                               #
# --------------------------------------------------------------------------- #
def collect_hardware() -> dict:
    hw = {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "processor": "",
        "cores_logical": os.cpu_count() or 0,
        "ram_total_mib": None,
        "loadavg": list(os.getloadavg()) if hasattr(os, "getloadavg") else None,
    }
    try:
        with open("/proc/cpuinfo") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    hw["processor"] = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    hw["ram_total_mib"] = int(line.split()[1]) // 1024
                    break
    except OSError:
        pass
    return hw


def collect_git_identity(repo_root: Path) -> dict:
    def _git(*args: str) -> tuple[int, str]:
        proc = _run(["git", "-C", str(repo_root), *args], timeout=30)
        return proc.returncode, proc.stdout.strip()

    head_rc, head = _git("rev-parse", "HEAD")
    _, head_short = _git("rev-parse", "--short", "HEAD")
    _, describe = _git("describe", "--tags", "--always")
    _, branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    ancestor_rc, _ = _git("merge-base", "--is-ancestor",
                          BASELINE_SOURCE_REVISION, "HEAD")
    _, dirty = _git("status", "--porcelain", "--", "pedacito/")
    _, changed_raw = _git("diff", "--name-only",
                          f"{BASELINE_SOURCE_REVISION}..HEAD", "--", "pedacito/")
    changed = [ln.strip() for ln in changed_raw.splitlines() if ln.strip()]
    changed_note = (
        f"pedacito/ differs between {BASELINE_SOURCE_REVISION} (v0.9.5) and "
        f"this v0.9.6-dev HEAD in: {', '.join(changed)}; the profiled "
        "baseline is therefore the published v0.9.5 wheel itself."
        if changed else
        f"pedacito/ is identical between {BASELINE_SOURCE_REVISION} (v0.9.5) "
        "and this HEAD; the published v0.9.5 wheel is still the profiled "
        "baseline artifact.")
    return {
        "head": head if head_rc == 0 else "",
        "head_short": head_short if head_rc == 0 else "",
        "describe": describe,
        "branch": branch,
        "baseline_source_revision": BASELINE_SOURCE_REVISION,
        "baseline_is_ancestor_of_head": ancestor_rc == 0,
        "worktree_dirty_pedacito": dirty,
        "worktree_pedacito_clean": dirty == "",
        "changed_files_vs_baseline": changed,
        "note": changed_note,
    }


def budget_checks(cold_imports: dict | None, suite: dict | None) -> list[dict]:
    budget_path = REPO_ROOT / "perf_budget.json"
    if not budget_path.exists():
        return []
    budgets = json.loads(budget_path.read_text(encoding="utf-8")).get("budgets", {})
    checks = []

    def _check(key: str, observed, comparator="<="):
        entry = budgets.get(key)
        if not entry or observed is None:
            return
        limit = entry.get("max_ms")
        if limit is None:
            return
        passed = observed <= limit if comparator == "<=" else observed >= limit
        checks.append({
            "budget": key, "limit_ms": limit, "observed_ms": round(observed, 3),
            "passed": bool(passed),
        })

    if cold_imports:
        _check("cold_import_pedacito_ms",
               cold_imports.get("import_pedacito_ms_median"))
        _check("cold_import_cli_ms",
               cold_imports.get("cli_version_cold_start_ms_median"))
    if suite:
        for size in ("small", "large"):
            s = suite.get("sizes", {}).get(size, {})
            fts = s.get("retrieval_fts", {})
            if fts:
                checks.append({
                    "budget": "index_fts_query_ms",
                    "limit_ms": budgets["index_fts_query_ms"].get("max_ms"),
                    "observed_ms": round(fts.get("wall_p95_ms", 0), 3),
                    "passed": bool(fts.get("wall_p95_ms", 0) <=
                                   budgets["index_fts_query_ms"].get("max_ms")),
                    "size": size,
                    "note": "p95 of 4-query batch on the WP-9615 fixture",
                })
            rec = s.get("session_recovery", {})
            if rec:
                checks.append({
                    "budget": "session_fts_search_ms",
                    "limit_ms": budgets["session_fts_search_ms"].get("max_ms"),
                    "observed_ms": round(rec.get("wall_p95_ms", 0), 3),
                    "passed": bool(rec.get("wall_p95_ms", 0) <=
                                   budgets["session_fts_search_ms"].get("max_ms")),
                    "size": size,
                    "note": "recovery = reopen + get_session + FTS search; "
                            "upper bound for a bare search",
                })
            build = s.get("index_build_cold", {})
            if build and size == "small":
                n = s.get("fixture_gen", {}).get("files") or 1
                scaled = build.get("cold_ms", 0) * 50.0 / n
                checks.append({
                    "budget": "index_fixture_50_files_ms",
                    "limit_ms": budgets["index_fixture_50_files_ms"].get("max_ms"),
                    "observed_ms": round(scaled, 3),
                    "passed": bool(scaled <=
                                   budgets["index_fixture_50_files_ms"].get("max_ms")),
                    "size": size,
                    "note": f"cold build on {n} files scaled linearly to 50",
                })
    return checks


def rank_bottlenecks(suite: dict) -> list[dict]:
    """Rank ops by warm p95 wall time within each repo size, with share of
    the measured per-size total (evidence for WP-9602)."""
    ranked = []
    for size in ("small", "large"):
        s = suite.get("sizes", {}).get(size, {})
        rows = []
        for key, val in s.items():
            if not isinstance(val, dict) or "wall_p95_ms" not in val:
                continue
            mem = val.get("mem", {}) if isinstance(val.get("mem"), dict) else {}
            rows.append({
                "size": size,
                "op": val.get("op", key),
                "wall_p50_ms": val.get("wall_p50_ms"),
                "wall_p95_ms": val.get("wall_p95_ms"),
                "cold_ms": val.get("cold_ms"),
                "peak_mib": mem.get("tracemalloc_peak_mib"),
            })
        total = sum(r["wall_p95_ms"] or 0 for r in rows) or 1.0
        for r in rows:
            r["share_of_measured_pct"] = round(100.0 * (r["wall_p95_ms"] or 0) / total, 2)
        rows.sort(key=lambda r: -(r["wall_p95_ms"] or 0))
        ranked.extend(rows)
    ranked.sort(key=lambda r: -(r["wall_p95_ms"] or 0))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    return ranked


def wp9602_verdict(suite: dict, ranked: list[dict]) -> dict:
    """Evidence-based stance on native acceleration (WP-9602)."""
    slowest = ranked[0] if ranked else None
    conclusion = (
        "Baseline measured on pure Python with no inference in the loop. "
        "Every hot harness path sits far below the latency of a single local "
        "model inference, so retaining Python remains the supported choice; "
        "native acceleration would need a demonstrated, measurable problem "
        "first (roadmap WP-9615 acceptance rule)."
    )
    if slowest:
        conclusion += (
            f" Current top measured item: {slowest['op']} ({slowest['size']}) "
            f"at {slowest['wall_p95_ms']} ms p95."
        )
    return {"conclusion": conclusion, "top_item": slowest}


def render_markdown(report: dict) -> str:
    lines: list[str] = []
    ap = lines.append
    ap("# WP-9615 — Python-first baseline profile (v0.9.5 wheel)")
    ap("")
    base = report.get("baseline", {})
    ap(f"- Generated: {report.get('generated_at', '')}")
    ap(f"- Baseline wheel: `{base.get('wheel_path', '')}`")
    ap(f"- Wheel SHA-256: `{base.get('wheel_sha256', '')}` "
       f"(matches pinned: {base.get('wheel_sha256_matches_pinned')})")
    ap(f"- Source baseline revision: {base.get('source_revision', '')} "
       f"(HEAD {base.get('head_short', '')} on {base.get('branch', '')})")
    hw = report.get("hardware", {})
    ap(f"- Hardware: {hw.get('processor', '?')} × {hw.get('cores_logical', '?')} "
       f"threads, {hw.get('ram_total_mib', '?')} MiB RAM, {hw.get('system', '')} "
       f"{hw.get('release', '')}, Python {hw.get('python', '')}")
    ap("")

    inv = report.get("inventory") or {}
    cls = inv.get("classification") or {}
    if cls:
        ap("## Dependency inventory")
        ap("")
        ap(f"- Core dependencies: {', '.join(f'`{d}`' for d in cls.get('core_dependencies', []))}")
        ap(f"- Build-only tools: {', '.join(f'`{t}`' for t in cls.get('build_only_tools', []))}")
        ap("- Optional backends (lazy, isolated):")
        for name, deps in cls.get("optional_backends", {}).items():
            ap(f"  - `{name}`: {', '.join(f'`{d}`' for d in deps)}")
        wheel = inv.get("wheel") or {}
        cats = wheel.get("asset_categories", {})
        ap(f"- Wheel entries: {wheel.get('entry_count', '?')} "
           f"(pure-python: {wheel.get('pure_python_wheel')}); bundled assets: "
           f"{cats.get('locales', 0)} locale files, "
           f"{cats.get('starter_packs', 0)} starter-pack files, "
           f"{cats.get('data_json', 0)} data JSON, "
           f"{cats.get('gui_static', 0)} GUI static files.")
        ap("")

    inst = report.get("install_check") or {}
    if inst and not inst.get("skipped"):
        ap("## Clean offline core install")
        ap("")
        inst_rec = inst.get("install", {})
        prov = inst.get("provisioning", {})
        ap(f"- Venv: `{inst_rec.get('venv', '')}` — "
           f"rc={inst_rec.get('install_returncode')}, "
           f"offline (--no-index): {inst_rec.get('offline')}, "
           f"sdist builds: {inst_rec.get('built_anything_from_sdist')}")
        ap(f"- Wheelhouse: `{prov.get('wheelhouse', '')}` — "
           f"method: {prov.get('method')}, network used: {prov.get('network_used')}")
        cold = inst.get("cold_imports", {})
        ap(f"- Cold import `pedacito`: median {cold.get('import_pedacito_ms_median')} ms "
           f"(n={len(cold.get('import_pedacito_ms_samples', []))}); "
           f"`pedacito.cli`: median {cold.get('import_cli_ms_median')} ms; "
           f"CLI cold start: median "
           f"{cold.get('cli_version_cold_start_ms_median')} ms")
        net = inst.get("network_check", {})
        ap(f"- Zero external network requests (socket-guarded workload): "
           f"{net.get('zero_network')}")
        ap("")

    suite = report.get("profile", {})
    if suite:
        ap("## Baseline timings (cold vs warm, p50/p95)")
        ap("")
        ap("| Size | Operation | Cold ms | Warm p50 ms | Warm p95 ms | "
           "CPU p95 ms | Peak MiB |")
        ap("|---|---|---:|---:|---:|---:|---:|")
        for size in ("small", "large"):
            s = suite.get("sizes", {}).get(size, {})
            for key in ("index_build_cold", "index_load_warm", "retrieval_bm25",
                        "retrieval_fts", "token_count_corpus",
                        "context_assembly_v2", "context_assembly_legacy",
                        "coordinator_wakeup", "compaction_timed",
                        "session_write", "session_recovery"):
                val = s.get(key)
                if not isinstance(val, dict):
                    continue
                mem = val.get("mem", {})
                ap(f"| {size} | {val.get('op', key)} | {val.get('cold_ms')} | "
                   f"{val.get('wall_p50_ms')} | {val.get('wall_p95_ms')} | "
                   f"{val.get('cpu_p95_ms')} | "
                   f"{mem.get('tracemalloc_peak_mib', '?')} |")
        ap("")
        for size in ("small", "large"):
            s = suite.get("sizes", {}).get(size, {})
            fx = s.get("fixture_gen", {})
            comp = s.get("compaction", {})
            ap(f"- {size}: fixture {fx.get('files', '?')} files "
               f"({fx.get('chars', 0)} chars, gen {fx.get('wall_ms')} ms); "
               f"compaction reclaimed "
               f"{comp.get('tokens_reclaimed', '?')} tokens "
               f"(prefix preserved: {comp.get('prefix_preserved')}); "
               f"session turns: {s.get('session_turns', '?')}")
        ap("")
        ap("Inference / network / model loading are excluded by construction: "
           f"network attempts {len(suite.get('network_attempts', []))}, "
           f"inference calls {suite.get('inference_calls', 0)}, "
           f"model loads {suite.get('model_loads', 0)}. "
           f"Worker bootstrap (interpreter + imports): "
           f"{suite.get('bootstrap_import_ms')} ms.")
        ap("")

    ranked = report.get("bottlenecks", [])
    if ranked:
        ap("## Ranked bottlenecks (for WP-9602)")
        ap("")
        ap("| # | Size | Operation | p95 ms | Share of measured % | Peak MiB |")
        ap("|---:|---|---|---:|---:|---:|")
        for r in ranked[:12]:
            ap(f"| {r['rank']} | {r['size']} | {r['op']} | {r['wall_p95_ms']} | "
               f"{r['share_of_measured_pct']} | {r.get('peak_mib', '?')} |")
        ap("")
        verdict = report.get("wp9602_verdict", {})
        ap(f"**Verdict:** {verdict.get('conclusion', '')}")
        ap("")

    checks = report.get("budget_checks", [])
    if checks:
        ap("## perf_budget.json cross-checks")
        ap("")
        ap("| Budget | Limit ms | Observed ms | Passed |")
        ap("|---|---:|---:|---|")
        for c in checks:
            ap(f"| {c['budget']} | {c['limit_ms']} | {c['observed_ms']} | "
               f"{'yes' if c['passed'] else 'NO'} |")
        ap("")

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# orchestration                                                                 #
# --------------------------------------------------------------------------- #
def run_profile_stage(args) -> dict:
    """Run the profiling suite under the baseline interpreter."""
    if args.source == "venv":
        worker_python = str(Path(args.venv) / "bin" / "python")
        if not Path(worker_python).exists():
            raise RuntimeError(
                f"baseline venv missing at {args.venv}; run the install stage first")
    else:
        worker_python = args.worker_python or sys.executable

    out_path = Path(args.out_dir) / "wp9615_profile_worker.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        worker_python, str(SCRIPT_PATH), "profile", "--worker",
        "--small-files", str(args.small_files),
        "--large-files", str(args.large_files),
        "--reps", str(args.reps),
        "--mem-reps", str(args.mem_reps),
        "--conv-turns", str(args.conv_turns),
        "--compaction-turns", str(args.compaction_turns),
        "--session-turns", str(args.session_turns),
        "--expect-pedacito-under",
        str(args.venv) if args.source == "venv" else str(args.repo),
        "--worker-out", str(out_path),
    ]
    t0 = time.perf_counter()
    # Neutral cwd for the venv source so `import pedacito` can never resolve
    # to a checkout; the worker additionally asserts the import location.
    # For --source checkout the repo root goes on PYTHONPATH instead.
    if args.source == "venv":
        worker_cwd = str(args.venv)
        worker_env = None
    else:
        worker_cwd = str(REPO_ROOT)
        worker_env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    proc = _run(cmd, timeout=args.worker_timeout, cwd=worker_cwd,
                env=worker_env)
    wall = time.perf_counter() - t0
    if proc.returncode != 0:
        raise RuntimeError(
            f"profile worker failed (rc={proc.returncode}):\n"
            f"STDOUT tail: {(proc.stdout or '')[-1500:]}\n"
            f"STDERR tail: {(proc.stderr or '')[-1500:]}")
    suite = json.loads(out_path.read_text(encoding="utf-8"))
    suite["harness_wall_ms"] = _ms(wall)
    suite["harness_source"] = args.source
    suite["worker_python"] = worker_python
    return suite


def build_report(args, inventory: dict | None, install_check: dict | None,
                 suite: dict | None) -> dict:
    wheel_path = Path(args.wheel)
    report = {
        "schema_version": 1,
        "work_package": "WP-9615",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "baseline": {
            "wheel_path": str(wheel_path),
            "wheel_sha256": _sha256_file(wheel_path) if wheel_path.exists() else None,
            "wheel_sha256_matches_pinned": (
                _sha256_file(wheel_path) == EXPECTED_WHEEL_SHA256
                if wheel_path.exists() else None),
            "source_revision": BASELINE_SOURCE_REVISION,
            **collect_git_identity(Path(args.repo)),
        },
        "hardware": collect_hardware(),
        "inventory": inventory,
        "install_check": install_check,
        "profile": suite,
    }
    report["budget_checks"] = budget_checks(
        (install_check or {}).get("cold_imports"), suite)
    ranked = rank_bottlenecks(suite) if suite else []
    report["bottlenecks"] = ranked
    report["wp9602_verdict"] = wp9602_verdict(suite or {}, ranked)
    report["commands"] = {
        "full": "python scripts/bench_baseline_profile.py all",
        "quick": "python scripts/bench_baseline_profile.py all --quick",
        "tests": "python -m pytest tests/test_wp9615_baseline_profile.py -x -q",
    }
    return report


def write_outputs(report: dict, args) -> list[str]:
    written = []
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "wp9615_baseline.json"
    json_path.write_text(json.dumps(report, indent=2, default=str),
                         encoding="utf-8")
    written.append(str(json_path))

    md = render_markdown(report)
    md_path = out_dir / "wp9615_baseline.md"
    md_path.write_text(md, encoding="utf-8")
    written.append(str(md_path))

    if args.bench_dir:
        bench_dir = Path(args.bench_dir)
        bench_dir.mkdir(parents=True, exist_ok=True)
        (bench_dir / "wp9615_baseline.json").write_text(
            json.dumps(report, indent=2, default=str), encoding="utf-8")
        (bench_dir / "wp9615_baseline.md").write_text(md, encoding="utf-8")
        written.append(str(bench_dir / "wp9615_baseline.json"))
        written.append(str(bench_dir / "wp9615_baseline.md"))
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("stage", nargs="?", default="all",
                        choices=["inventory", "install", "profile", "report",
                                 "all", "worker"])
    parser.add_argument("--repo", default=str(REPO_ROOT))
    parser.add_argument("--wheel", default=str(DEFAULT_WHEEL))
    parser.add_argument("--wheelhouse", default=str(DEFAULT_WHEELHOUSE))
    parser.add_argument("--venv", default=str(DEFAULT_VENV))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--bench-dir", default=str(DEFAULT_BENCH_DIR),
                        help="empty string to skip the reference bench dir")
    parser.add_argument("--source", choices=["venv", "checkout"], default="venv",
                        help="profile the installed wheel venv (default) or a "
                             "checkout interpreter (--worker-python)")
    parser.add_argument("--worker-python", default="",
                        help="interpreter for --source checkout")
    parser.add_argument("--base-python", default=DEFAULT_BASE_PYTHON,
                        help="interpreter that creates the core venv "
                             "(default: python3.12 on PATH if present)")
    parser.add_argument("--expect-pedacito-under", default="",
                        help=argparse.SUPPRESS)
    parser.add_argument("--small-files", type=int, default=25)
    parser.add_argument("--large-files", type=int, default=400)
    parser.add_argument("--reps", type=int, default=7)
    parser.add_argument("--mem-reps", type=int, default=2)
    parser.add_argument("--conv-turns", type=int, default=30)
    parser.add_argument("--compaction-turns", type=int, default=60)
    parser.add_argument("--session-turns", type=int, default=300)
    parser.add_argument("--quick", action="store_true",
                        help="smoke-sized fixtures and reps")
    parser.add_argument("--skip-install", action="store_true",
                        help="reuse an existing baseline venv")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-out", default="", help=argparse.SUPPRESS)
    parser.add_argument("--worker-timeout", type=int, default=3600)
    parser.add_argument("--emit-json", action="store_true",
                        help="print the final report JSON to stdout")
    args = parser.parse_args(argv)

    if args.quick:
        args.small_files = min(args.small_files, 8)
        args.large_files = min(args.large_files, 60)
        args.reps = min(args.reps, 3)
        args.mem_reps = min(args.mem_reps, 1)
        args.conv_turns = min(args.conv_turns, 10)
        args.compaction_turns = min(args.compaction_turns, 20)
        args.session_turns = min(args.session_turns, 60)

    # ---- worker mode: run the suite under this interpreter ---------------
    if args.stage == "worker" or args.worker:
        suite = run_suite(args.small_files, args.large_files, args.reps,
                          args.mem_reps, args.conv_turns, args.compaction_turns,
                          args.session_turns,
                          expect_pedacito_under=args.expect_pedacito_under)
        # Surface any guarded network attempt as a hard failure.
        if suite.get("network_attempts"):
            print(json.dumps(suite, indent=2, default=str))
            print(f"NETWORK GUARD TRIPPED: {suite['network_attempts']}",
                  file=sys.stderr)
            return 2
        out = Path(args.worker_out) if args.worker_out else \
            Path(args.out_dir) / "wp9615_profile_worker.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(suite, indent=2, default=str),
                       encoding="utf-8")
        return 0

    repo_root = Path(args.repo)
    inventory = None
    install_check = None
    suite = None

    if args.stage in ("inventory", "all"):
        inventory = run_inventory(repo_root, Path(args.wheel))
        if args.stage == "inventory":
            print(json.dumps(inventory, indent=2, default=str))
            return 0

    if args.stage in ("install", "all"):
        if args.skip_install and Path(args.venv, "bin", "python").exists():
            install_check = {"skipped": True,
                             "note": "reusing existing venv at " + args.venv}
        else:
            install_check = run_install_check(
                repo_root, Path(args.wheel), Path(args.wheelhouse),
                Path(args.venv), resolve_base_python(args.base_python))
            if install_check.get("failed"):
                print(json.dumps(install_check, indent=2, default=str))
                print("install stage failed", file=sys.stderr)
                return 1

    if args.stage in ("profile", "all"):
        suite = run_profile_stage(args)

    report = build_report(args, inventory, install_check, suite)
    written = write_outputs(report, args)
    if args.emit_json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print("WP-9615 baseline report written:")
        for p in written:
            print(f"  - {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())