"""WP-9615 unit/smoke tests for the baseline profiling harness.

Hermetic by design: no network, no disposable venv, no wheel downloads. The
inventory parser is exercised against a synthetic pyproject.toml + wheel built
in tmp_path; the profiling worker is exercised end-to-end through a subprocess
smoke run at smoke scale.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "bench_baseline_profile.py"


def _load_harness():
    spec = importlib.util.spec_from_file_location(
        "bench_baseline_profile", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def harness():
    return _load_harness()


# --------------------------------------------------------------------------- #
# helpers                                                                     #
# --------------------------------------------------------------------------- #
def test_percentile_known_values(harness):
    samples = [1.0, 2.0, 3.0, 4.0]
    assert harness._percentile(samples, 50.0) == pytest.approx(2.5)
    assert harness._percentile(samples, 0.0) == pytest.approx(1.0)
    assert harness._percentile(samples, 100.0) == pytest.approx(4.0)
    assert harness._percentile([], 50.0) == 0.0
    assert harness._median([3.0, 1.0, 2.0]) == pytest.approx(2.0)


def test_norm_spec_is_order_and_case_insensitive(harness):
    a = harness._norm_spec("tree-sitter>=0.23,<0.26")
    b = harness._norm_spec("tree_sitter <0.26, >=0.23")
    assert a == b
    assert a[0] == "tree_sitter"
    assert sorted(a[1]) == ["<0.26", ">=0.23"]


# --------------------------------------------------------------------------- #
# inventory against a synthetic pyproject + wheel                             #
# --------------------------------------------------------------------------- #
SYNTH_PYPROJECT = """\
[project]
name = "synthpkg"
version = "1.2.3"
requires-python = ">=3.11"
dependencies = [
    "requests>=2.31",
    "tree-sitter>=0.23,<0.26",
]

[project.optional-dependencies]
vision = ["Pillow>=10"]

[build-system]
requires = ["setuptools>=77.0.3"]
build-backend = "setuptools.build_meta"

[tool.setuptools.package-data]
"synthpkg" = ["locales/*.json"]
"""

SYNTH_METADATA = """\
Metadata-Version: 2.1
Name: synthpkg
Version: 1.2.3
Requires-Python: >=3.11
Requires-Dist: requests>=2.31
Requires-Dist: tree-sitter<0.26,>=0.23
Requires-Dist: Pillow>=10; extra == "vision"
Provides-Extra: vision
"""

SYNTH_ENTRY_POINTS = """\
[console_scripts]
synth = synthpkg.cli:main
"""


def _build_synthetic_wheel(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("synthpkg/__init__.py", "VERSION = '1.2.3'\n")
        zf.writestr("synthpkg/cli.py", "def main():\n    return 0\n")
        zf.writestr("synthpkg/locales/en.json", "{}")
        zf.writestr("synthpkg/gui/static/app.js", "// local asset\n")
        zf.writestr("synthpkg-1.2.3.dist-info/METADATA", SYNTH_METADATA)
        zf.writestr("synthpkg-1.2.3.dist-info/entry_points.txt",
                    SYNTH_ENTRY_POINTS)
        zf.writestr("synthpkg-1.2.3.data/scripts/synth", "#!/usr/bin/env python\n")


def test_inventory_synthetic_pair_is_consistent(harness, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(SYNTH_PYPROJECT, encoding="utf-8")
    wheel = tmp_path / "synthpkg-1.2.3-py3-none-any.whl"
    _build_synthetic_wheel(wheel)

    inv = harness.run_inventory(repo, wheel)
    assert inv["consistency"]["core_requires_match"] is True
    assert inv["consistency"]["extras_match"] is True
    assert inv["consistency"]["notes"] == []
    assert inv["pyproject"]["core_dependencies"] == [
        "requests>=2.31", "tree-sitter>=0.23,<0.26"]
    assert inv["pyproject"]["build_only_tools"] == ["setuptools>=77.0.3"]
    assert "vision" in inv["pyproject"]["optional_dependencies"]
    assert inv["wheel"]["console_scripts"] == ["synth"]
    assert inv["wheel"]["pure_python_wheel"] is True
    cats = inv["wheel"]["asset_categories"]
    assert cats["python_modules"] == 2
    assert cats["locales"] == 1
    assert cats["gui_static"] == 1
    assert cats["console_scripts"] == 1
    assert cats["compiled_extensions"] == 0


def test_inventory_flags_sha_mismatch(harness, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(SYNTH_PYPROJECT, encoding="utf-8")
    wheel = tmp_path / "synthpkg-1.2.3-py3-none-any.whl"
    _build_synthetic_wheel(wheel)
    inv = harness.run_inventory(repo, wheel)
    # Synthetic wheel is not the pinned baseline artifact.
    assert inv["wheel_sha_matches_pinned"] is False


def test_inventory_real_repo_pyproject(harness):
    """The checkout's own pyproject must classify as expected."""
    pyproject = harness.parse_pyproject(REPO_ROOT / "pyproject.toml")
    assert pyproject["name"] == "pedacito"
    core = " ".join(pyproject["core_dependencies"])
    for dep in ("requests", "tree-sitter", "pytest", "ruff"):
        assert dep in core
    assert any("setuptools" in t for t in pyproject["build_only_tools"])
    extras = pyproject["optional_dependencies"]
    for extra in ("vision", "browser", "keyring", "voice", "router",
                  "desktop", "full"):
        assert extra in extras


# --------------------------------------------------------------------------- #
# network guard + stub client                                                 #
# --------------------------------------------------------------------------- #
def test_network_guard_blocks_and_records(harness):
    import socket
    orig = {
        "connect": socket.socket.connect,
        "connect_ex": socket.socket.connect_ex,
        "create_connection": socket.create_connection,
        "getaddrinfo": socket.getaddrinfo,
    }
    attempts = harness._install_network_guard()
    try:
        attempts.clear()
        sock = socket.socket()
        with pytest.raises(OSError):
            sock.connect(("example.invalid", 80))
        assert len(attempts) == 1
        assert attempts[0][0] == "connect"
        with pytest.raises(OSError):
            sock.connect_ex(("example.invalid", 80))
        assert len(attempts) == 2
        assert attempts[1][0] == "connect_ex"
        with pytest.raises(OSError):
            socket.create_connection(("example.invalid", 80))
        assert len(attempts) == 3
    finally:
        # Restore ALL FOUR patched callables so the guard never leaks into
        # later tests in the same process.
        socket.socket.connect = orig["connect"]
        socket.socket.connect_ex = orig["connect_ex"]
        socket.create_connection = orig["create_connection"]
        socket.getaddrinfo = orig["getaddrinfo"]
        attempts.clear()
    # Post-conditions: every patched callable is back to its original object.
    assert socket.socket.connect is orig["connect"]
    assert socket.socket.connect_ex is orig["connect_ex"]
    assert socket.create_connection is orig["create_connection"]
    assert socket.getaddrinfo is orig["getaddrinfo"]


def test_stub_client_refuses_inference(harness):
    with pytest.raises(AssertionError):
        harness.STUB.chat([{"role": "user", "content": "x"}])
    with pytest.raises(AssertionError):
        harness.STUB.stream()


# --------------------------------------------------------------------------- #
# fixtures + analysis helpers                                                 #
# --------------------------------------------------------------------------- #
def test_fixture_generator_deterministic_and_parsable(harness, tmp_path):
    r1 = tmp_path / "a"
    r2 = tmp_path / "b"
    gen1 = harness.generate_repo(r1, 4, n_funcs=3)
    gen2 = harness.generate_repo(r2, 4, n_funcs=3)
    assert gen1["files"] == gen2["files"] == 4
    for i in range(4):
        c1 = (r1 / f"mod_{i:06d}.py").read_text(encoding="utf-8")
        c2 = (r2 / f"mod_{i:06d}.py").read_text(encoding="utf-8")
        assert c1 == c2
        ast.parse(c1)  # fixture must be valid Python for the AST chunker


def test_conversation_fixture_shape(harness):
    conv = harness._conversation(5, "snippet")
    assert conv[0]["role"] == "system"
    assert conv[1]["role"] == "user"
    # stable prefix + 3 messages per turn
    assert len(conv) == 2 + 5 * 3


def test_rank_bottlenecks_orders_and_shares(harness):
    suite = {"sizes": {"small": {
        "op_a": {"op": "op_a", "wall_p95_ms": 10.0, "wall_p50_ms": 5.0,
                 "cold_ms": 8.0, "mem": {"tracemalloc_peak_mib": 1.0}},
        "op_b": {"op": "op_b", "wall_p95_ms": 30.0, "wall_p50_ms": 20.0,
                 "cold_ms": 25.0, "mem": {"tracemalloc_peak_mib": 2.0}},
    }}}
    ranked = harness.rank_bottlenecks(suite)
    assert [r["op"] for r in ranked] == ["op_b", "op_a"]
    assert ranked[0]["rank"] == 1
    assert ranked[0]["share_of_measured_pct"] == 75.0
    assert ranked[1]["share_of_measured_pct"] == 25.0


def test_budget_checks_empty_without_data(harness):
    assert harness.budget_checks(None, None) == []


def test_write_outputs_creates_json_and_md(harness, tmp_path):
    report = {"work_package": "WP-9615", "generated_at": "test",
              "baseline": {}, "hardware": {},
              "inventory": None, "install_check": None, "profile": None,
              "budget_checks": [], "bottlenecks": [],
              "wp9602_verdict": {"conclusion": "x"}}
    args = SimpleNamespace(out_dir=str(tmp_path / "out"), bench_dir="")
    written = harness.write_outputs(report, args)
    assert len(written) == 2
    data = json.loads((tmp_path / "out" / "wp9615_baseline.json").read_text(encoding="utf-8"))
    assert data["work_package"] == "WP-9615"
    md = (tmp_path / "out" / "wp9615_baseline.md").read_text(encoding="utf-8")
    assert md.startswith("# WP-9615")


def test_cli_help_exits_zero():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0
    assert "baseline" in proc.stdout.lower()


# --------------------------------------------------------------------------- #
# end-to-end worker smoke (subprocess, smoke scale)                           #
# --------------------------------------------------------------------------- #
@pytest.mark.slow
def test_worker_subprocess_smoke(tmp_path):
    out = tmp_path / "worker.json"
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "profile", "--worker",
         "--small-files", "3", "--large-files", "5",
         "--reps", "2", "--mem-reps", "1",
         "--conv-turns", "4", "--compaction-turns", "6",
         "--session-turns", "10",
         "--worker-out", str(out)],
        cwd=str(REPO_ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert proc.returncode == 0, proc.stderr[-2000:]
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["network_attempts"] == []
    assert data["inference_calls"] == 0
    assert data["model_loads"] == 0
    for size in ("small", "large"):
        s = data["sizes"][size]
        assert s["index_build_cold"]["wall_p95_ms"] >= 0
        assert s["retrieval_fts"]["op"] == "retrieval_fts"
        assert s["compaction"]["prefix_preserved"] in (True, False)
        assert s["session_recovery"]["wall_p50_ms"] >= 0
        assert s["coordinator_wakeup"]["cold_ms"] >= 0
        assert s["context_assembly_v2"]["op"] == "context_assembly_v2"
        # Measurement accuracy: full rep counts, no cut-down passes, and the
        # legacy context path carries its own memory measurement.
        assert s["index_build_cold"]["reps"] >= 2
        assert s["session_write"]["reps"] >= 2
        assert s["context_assembly_legacy"].get("mem", {}).get(
            "tracemalloc_peak_mib") is not None


@pytest.mark.slow
def test_verify_zero_network_offline_edit():
    """The guarded workload must exercise the real edit engine offline.

    Environment-aware: skipped when the disposable baseline venv is absent
    (e.g. CI without the WP-9615 install stage).
    """
    venv_python = Path("/tmp/opencode/wp9615-core-venv/bin/python")
    if not venv_python.exists():
        pytest.skip("baseline venv not provisioned")
    harness = _load_harness()
    result = harness.verify_zero_network(venv_python)
    assert result["returncode"] == 0, result["stderr_tail"]
    assert result["attempts"] == []
    assert result["offline_edit_ok"] is True
    assert result["offline_edit_content_ok"] is True
    assert result["zero_network"] is True