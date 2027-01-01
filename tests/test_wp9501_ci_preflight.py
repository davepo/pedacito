"""WP-9501 slice 01a: shared CI preflight and matching Actions selection.

Covers:
* Windows path normalization and disjoint/exhaustive shard selection;
* no serial-only test module is ever selected under xdist;
* workflow syntax/coverage validation detects shard, serial-step, browser and
  job regressions;
* Playwright/Chromium version wiring and mismatch diagnostics;
* relevant wheel/data-file assets in pyproject and built wheel archives;
* changed-area preflight planning (lint targets and affected tests) without
  executing anything in dry-run mode.
"""
from __future__ import annotations

import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import ci_preflight  # noqa: E402


def _workflow_repo(tmp_path: Path, ci_text: str | None = None) -> Path:
    """Minimal checkout with a valid CI workflow and shardable tests."""
    root = tmp_path / "repo"
    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    source = (REPO / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8")
    (wf_dir / "ci.yml").write_text(
        ci_text if ci_text is not None else source, encoding="utf-8")
    release_source = (REPO / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8")
    (wf_dir / "release.yml").write_text(release_source, encoding="utf-8")
    tests = root / "tests"
    tests.mkdir()
    for rel in ci_preflight.SERIAL_ONLY_TESTS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("def test_placeholder():\n    assert True\n",
                                encoding="utf-8")
    for name in ("test_alpha.py", "test_beta.py", "test_gamma.py",
                 "test_delta.py"):
        (tests / name).write_text("def test_ok():\n    assert True\n",
                                  encoding="utf-8")
    return root


@pytest.fixture
def _fast_repo_scans(monkeypatch):
    """Neutralize the two whole-repo scans that dominate preflight runtime.

    ``check_portability`` AST-parses every test file (~14s on the full repo)
    and ``check_browser_install`` shells out to Playwright. Neither is the
    subject of the planning tests below, which assert lint-target selection
    and affected-test mapping; running them repeatedly under xdist made the
    module flaky against the 120s timeout. Portability rules have dedicated
    coverage in tests/test_wp9620_preflight.py.
    """
    monkeypatch.setattr(
        ci_preflight, "check_browser_install",
        lambda *a, **k: {"ok": True, "errors": [], "skipped": True},
    )
    monkeypatch.setattr(
        ci_preflight, "check_portability",
        lambda *a, **k: {
            "ok": True,
            "errors": [],
            "findings": [],
            "checked_files": 0,
            "rule_counts": {},
        },
    )


# ---------------------------------------------------------------------------
# Paths, shards and serial-only modules
# ---------------------------------------------------------------------------

def test_normalize_path_handles_windows_and_relative_spellings():
    assert ci_preflight.normalize_path(r"tests\test_alpha.py") == "tests/test_alpha.py"
    assert ci_preflight.normalize_path(r".\tests\test_alpha.py") == "tests/test_alpha.py"
    assert ci_preflight.normalize_path("tests//sub/../test_beta.py") == "tests/test_beta.py"
    assert ci_preflight.normalize_path(r"C:\repo\tests\test_gamma.py") == "repo/tests/test_gamma.py"
    assert ci_preflight.normalize_path("") == ""


def test_windows_paths_shard_disjoint_exhaustive_and_exclude_serial():
    files = [
        r"tests\test_alpha.py",
        r".\tests\test_beta.py",
        "tests/test_gamma.py",
        r"tests\test_wp9101_scale_bench.py",
        "tests/test_wp9311_index_links.py",
        r"tests\test_buglog2_validation.py",
    ]
    shards = {
        index: ci_preflight.select_shard(files, index, 3)
        for index in (1, 2, 3)
    }
    flattened = [item for items in shards.values() for item in items]
    expected = ["tests/test_alpha.py", "tests/test_beta.py", "tests/test_gamma.py"]
    assert all("\\" not in item for item in flattened)
    assert sorted(flattened) == expected
    assert len(flattened) == len(set(flattened))
    for serial in ci_preflight.SERIAL_ONLY_TESTS:
        assert serial not in flattened
    assert ci_preflight.select_shard(files, 0, 1) == expected
    assert ci_preflight.select_shard(files, 1, 1) == expected
    with pytest.raises(ValueError):
        ci_preflight.select_shard(files, 4, 3)
    with pytest.raises(ValueError):
        ci_preflight.select_shard(files, 0, 3)


def test_shard_manifest_on_repo_is_complete_and_hashed():
    report = ci_preflight.shard_manifest(REPO)
    assert report["ok"], report["errors"]
    assert report["serial_present"] == list(ci_preflight.SERIAL_ONLY_TESTS)
    flattened = [item for files in report["windows"].values() for item in files]
    assert len(flattened) == report["sharded_test_files"]
    assert len(flattened) == len(set(flattened))
    assert set(flattened) == set(report["single"])
    assert len(report["sha256"]) == 64


def test_prepush_partition_is_exhaustive_disjoint_and_routes_browser_modules():
    report = ci_preflight.prepush_manifest(REPO)
    assert report["ok"], report["errors"]
    universe = set(ci_preflight.discover_test_files(REPO))
    unit = set(report["unit"])
    browser_modules = set(report["browser_modules"])
    assert not (unit & browser_modules), sorted(unit & browser_modules)[:10]
    assert unit | browser_modules == universe
    for rel in ci_preflight.BROWSER_HEAVY_TESTS:
        assert rel in browser_modules, f"browser module missing from pass 2: {rel}"
    for rel in ci_preflight.SERIAL_ONLY_TESTS:
        assert rel not in unit
        assert rel in report["browser"]
    for node in ci_preflight.SERIAL_ONLY_NODES:
        assert node in report["browser"]
        module = node.split("::", 1)[0]
        if module not in browser_modules:
            assert module in unit
    # Browser-heavy modules must not leak into the bounded xdist Pass 1.
    assert "tests/test_domcheck.py" not in unit
    assert "tests/test_wp9106_desktop_pyside6.py" not in unit
    assert "tests/test_domcheck.py" in browser_modules
    assert "tests/test_wp9106_desktop_pyside6.py" in browser_modules


def test_cli_select_prepush_unit_and_browser_outputs(tmp_path, capsys):
    rc = ci_preflight.main([
        "select-prepush", "--pass", "unit", "--json", "--root", str(REPO),
    ])
    assert rc == 0
    unit_payload = json.loads(capsys.readouterr().out)
    assert unit_payload["ok"] is True
    assert unit_payload["files"]
    assert unit_payload["manifest"]["ok"] is True
    assert not set(unit_payload["files"]) & set(
        ci_preflight.BROWSER_HEAVY_TESTS)

    rc = ci_preflight.main([
        "select-prepush", "--pass", "browser", "--json", "--root", str(REPO),
    ])
    assert rc == 0
    browser_payload = json.loads(capsys.readouterr().out)
    assert browser_payload["ok"] is True
    for rel in ci_preflight.BROWSER_HEAVY_TESTS:
        assert rel in browser_payload["files"]
    for node in ci_preflight.SERIAL_ONLY_NODES:
        assert node in browser_payload["files"]
    assert set(unit_payload["files"]).isdisjoint(
        {f for f in browser_payload["files"] if "::" not in f})


def test_shard_manifest_detects_missing_serial_module_and_empty_shards(tmp_path):
    root = _workflow_repo(tmp_path)
    (root / ci_preflight.SERIAL_ONLY_TESTS[0]).unlink()
    report = ci_preflight.shard_manifest(root)
    assert not report["ok"]
    assert any("missing" in err for err in report["errors"])

    tiny = tmp_path / "tiny"
    (tiny / "tests").mkdir(parents=True)
    for rel in ci_preflight.SERIAL_ONLY_TESTS:
        (tiny / rel).parent.mkdir(parents=True, exist_ok=True)
        (tiny / rel).write_text("", encoding="utf-8")
    (tiny / "tests" / "test_only.py").write_text("", encoding="utf-8")
    report = ci_preflight.shard_manifest(tiny)
    assert not report["ok"]
    assert any("empty Windows shards" in err for err in report["errors"])


# ---------------------------------------------------------------------------
# Workflow validation controls
# ---------------------------------------------------------------------------

def test_workflow_validation_passes_for_repository():
    report = ci_preflight.validate_workflows(REPO)
    assert report["ok"], report["errors"]
    assert {".github/workflows/ci.yml", ".github/workflows/release.yml"} <= set(
        report["files"])


def test_workflow_validation_falls_back_without_pyyaml(tmp_path, monkeypatch):
    root = _workflow_repo(tmp_path / "noyaml")
    monkeypatch.setitem(sys.modules, "yaml", None)
    report = ci_preflight.validate_workflows(root)
    assert report["ok"], report["errors"]


def test_workflow_validation_detects_duplicate_and_omitted_windows_shards(
        tmp_path):
    source = (REPO / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8")
    duplicate = _workflow_repo(
        tmp_path / "dup",
        source.replace("shard: 2", "shard: 1", 1))
    report = ci_preflight.validate_workflows(duplicate)
    assert not report["ok"]
    assert any("windows shards" in err for err in report["errors"])

    omitted = _workflow_repo(
        tmp_path / "omitted",
        source.replace("shard: 3", "shard: 2", 1))
    report = ci_preflight.validate_workflows(omitted)
    assert not report["ok"]
    assert any("windows shards" in err for err in report["errors"])


def test_workflow_validation_rejects_serial_step_omission_and_xdist(tmp_path):
    source = (REPO / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8")
    condition = "if: matrix.python-version == '3.12' && matrix.shard <= 1"
    missing_windows = source.replace(
        condition,
        "if: matrix.python-version == '3.12' && matrix.shard == 0",
        1)
    root = _workflow_repo(tmp_path / "cond", missing_windows)
    report = ci_preflight.validate_workflows(root)
    assert not report["ok"]
    assert any("serial-only step must run exactly once on windows-latest" in err
               for err in report["errors"])

    parallel = source.replace(
        "python -m pytest -q -n 0 $TESTS",
        "python -m pytest -q $TESTS",
        1)
    root = _workflow_repo(tmp_path / "xdist", parallel)
    report = ci_preflight.validate_workflows(root)
    assert not report["ok"]
    assert any("serial-only step must run with `-n 0`" in err
               for err in report["errors"])

    inline = source.replace(
        "python scripts/ci_preflight.py select-shard",
        "python -c 'import glob; files = sorted(glob.glob(\"tests/test_*.py\")); "
        "print(\" \".join(files[shard - 1::total]))'",
        1)
    root = _workflow_repo(tmp_path / "inline", inline)
    report = ci_preflight.validate_workflows(root)
    assert not report["ok"]
    assert any("inline test globbing is forbidden" in err
               for err in report["errors"])


def test_workflow_validation_detects_syntax_error_and_missing_coverage(tmp_path):
    root = _workflow_repo(tmp_path / "syntax", "name: CI\njobs:\n\tbad: [\n")
    report = ci_preflight.validate_workflows(root)
    assert not report["ok"]
    assert any("syntax" in err.lower() or "indentation" in err.lower()
               for err in report["errors"])

    source = (REPO / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8")
    reduced = source.replace("wheel-smoke:", "wheel-smoke-removed:", 1)
    reduced = reduced.replace("actions/checkout@v6", "actions/checkout@v4", 1)
    root = _workflow_repo(tmp_path / "coverage", reduced)
    report = ci_preflight.validate_workflows(root)
    assert not report["ok"]
    assert any("wheel-smoke" in err for err in report["errors"])
    assert any("older than required" in err for err in report["errors"])


def test_workflow_validation_detects_browser_wiring_mismatch(tmp_path):
    source = (REPO / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8")
    stale_cache = source.replace(
        "steps.playwright.outputs.version", "1.64.1", 1)
    root = _workflow_repo(tmp_path / "cache", stale_cache)
    report = ci_preflight.validate_workflows(root)
    assert not report["ok"]
    assert any("cache key" in err for err in report["errors"])

    no_resolve = source.replace(
        'run: echo "version=$(python -m playwright --version)" >> "$GITHUB_OUTPUT"',
        'run: echo "version=Version 1.64.1" >> "$GITHUB_OUTPUT"',
        1)
    root = _workflow_repo(tmp_path / "resolve", no_resolve)
    report = ci_preflight.validate_workflows(root)
    assert not report["ok"]
    assert any("resolve Playwright" in err for err in report["errors"])


# ---------------------------------------------------------------------------
# macOS runner baseline (WP-91000: restore macos-15, drop macos-26)
# ---------------------------------------------------------------------------

def test_ci_matrix_uses_macos_15_not_macos_26():
    source = (REPO / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8")
    assert "macos-26" not in source, (
        "ci.yml must not reference the retired macos-26 runner label")
    assert "os: macos-15" in source, (
        "ci.yml full matrix must run macOS jobs on macos-15")


def test_validate_ci_guard_accepts_macos_15_matrix(tmp_path):
    source = (REPO / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8")
    normalized = re.sub(r"os: macos-\d+", "os: macos-15", source)
    root = _workflow_repo(tmp_path / "macos15", normalized)
    report = ci_preflight.validate_workflows(root)
    assert report["ok"], report["errors"]


def test_validate_ci_guard_rejects_legacy_macos_26_matrix(tmp_path):
    source = (REPO / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8")
    legacy = re.sub(r"os: macos-\d+", "os: macos-26", source)
    root = _workflow_repo(tmp_path / "macos26", legacy)
    report = ci_preflight.validate_workflows(root)
    assert not report["ok"]
    assert any("macos-15" in err for err in report["errors"]), (
        f"guard must name the required macos-15 baseline: {report['errors']}")


def test_select_os_matrix_cli_and_markers(capsys):
    rc = ci_preflight.main(["select-os-matrix", "--root", str(REPO), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["missing"] == []
    assert payload["count"] == len(ci_preflight.OS_MATRIX_TESTS)
    assert "tests/test_windows_portability.py" in payload["files"]
    assert "tests/test_macos_portability.py" in payload["files"]
    assert "tests/test_v096_r05_two_phase_addopts.py" in payload["files"]
    assert "tests/test_security_audit.py" in payload["files"]
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    for marker in ("unit:", "os_matrix:", "integration:", "slow:"):
        assert marker in pyproject, marker


# ---------------------------------------------------------------------------
# --prepush Windows portability checks (WP-91000 negative controls)
# ---------------------------------------------------------------------------

def test_bare_fake_binary_without_windows_shim_is_flagged(tmp_path):
    """A PATH shim script with no .exe/.cmd sibling must fail --prepush."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_fakebin.py").write_text(
        "import os\n"
        "\n"
        "def test_bare_fake(tmp_path):\n"
        "    bin_dir = tmp_path / 'bin'\n"
        "    bin_dir.mkdir()\n"
        "    script = bin_dir / 'fake_tool'\n"
        "    script.write_text('#!/bin/sh\\necho hi\\n', encoding='utf-8')\n"
        "    script.chmod(0o755)\n"
        "    env = dict(os.environ)\n"
        "    env['PATH'] = str(bin_dir)\n"
        "    assert env['PATH']\n",
        encoding="utf-8")
    report = ci_preflight.check_portability(
        tmp_path, paths=["tests/test_fakebin.py"])
    assert not report["ok"]
    assert any("bare-fake-binary" in err for err in report["errors"]), \
        report["errors"]


def test_windows_shimmed_fake_binary_passes_portability(tmp_path):
    """The same script WITH a .cmd shim + win32 branch must pass."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_fakebin_ok.py").write_text(
        "import os\n"
        "import shutil\n"
        "\n"
        "def test_fake_tool_with_shim(tmp_path):\n"
        "    bin_dir = tmp_path / 'bin'\n"
        "    bin_dir.mkdir()\n"
        "    script = bin_dir / 'fake_tool'\n"
        "    script.write_text('#!/bin/sh\\necho hi\\n', encoding='utf-8')\n"
        "    script.chmod(0o755)\n"
        "    if os.name == 'nt':\n"
        "        shim = bin_dir / 'fake_tool.cmd'\n"
        "        shim.write_text('@echo off\\n', encoding='utf-8')\n"
        "    env = dict(os.environ)\n"
        "    env['PATH'] = str(bin_dir)\n"
        "    assert shutil.which('fake_tool')\n",
        encoding="utf-8")
    report = ci_preflight.check_portability(
        tmp_path, paths=["tests/test_fakebin_ok.py"])
    assert not any("bare-fake-binary" in err for err in report["errors"]), \
        report["errors"]


def test_posix_only_drive_path_assumption_is_flagged(tmp_path):
    """Path/urlparse on a C:\\ literal without a platform guard must fail."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_drivepath.py").write_text(
        "from pathlib import Path\n"
        "from urllib.parse import urlparse\n"
        "\n"
        "def test_drive_literal():\n"
        "    p = Path('C:\\\\repo\\\\data')\n"
        "    assert p.drive == 'C:'\n"
        "    u = urlparse('C:\\\\repo')\n"
        "    assert u.path\n",
        encoding="utf-8")
    report = ci_preflight.check_portability(
        tmp_path, paths=["tests/test_drivepath.py"])
    assert not report["ok"]
    assert any("drive-path-assumption" in err for err in report["errors"]), \
        report["errors"]


def test_guarded_drive_path_fixture_passes_portability(tmp_path):
    """Drive literals behind an os.name == 'nt' guard are portable."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_drivepath_ok.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "\n"
        "def test_drive_literal_windows_only():\n"
        "    if os.name == 'nt':\n"
        "        p = Path('C:\\\\repo\\\\data')\n"
        "        assert p.drive == 'C:'\n"
        "    else:\n"
        "        assert True\n",
        encoding="utf-8")
    report = ci_preflight.check_portability(
        tmp_path, paths=["tests/test_drivepath_ok.py"])
    assert not any("drive-path-assumption" in err
                   for err in report["errors"]), report["errors"]


# ---------------------------------------------------------------------------
# Browser version checks
# ---------------------------------------------------------------------------

def test_evaluate_browser_state_detects_missing_or_mismatched_chromium(tmp_path):
    present = tmp_path / "chrome"
    present.write_text("", encoding="utf-8")
    good = ci_preflight.evaluate_browser_state(
        playwright_version="1.64.1",
        chromium_executable=str(present),
    )
    assert good["ok"], good["errors"]
    missing = ci_preflight.evaluate_browser_state(
        playwright_version="1.64.1",
        chromium_executable=str(tmp_path / "chromium-old" / "chrome"),
    )
    assert not missing["ok"]
    assert any("different Playwright revision" in err
               for err in missing["errors"])


def test_check_browser_install_uses_injected_version_and_executable(tmp_path):
    root = _workflow_repo(tmp_path / "repo")
    missing = ci_preflight.check_browser_install(
        root,
        require=True,
        version_getter=lambda: "9.9.9",
        executable_getter=lambda: str(tmp_path / "missing-chromium"),
    )
    assert not missing["ok"]
    assert any("different Playwright revision" in err
               for err in missing["errors"])

    present = tmp_path / "chrome"
    present.write_text("", encoding="utf-8")
    ok = ci_preflight.check_browser_install(
        root,
        require=True,
        version_getter=lambda: "9.9.9",
        executable_getter=lambda: str(present),
    )
    assert ok["ok"], ok["errors"]
    assert ok["playwright_version"] == "9.9.9"


# ---------------------------------------------------------------------------
# Wheel manifest and wheel archive assets
# ---------------------------------------------------------------------------

def test_wheel_manifest_and_archive_assets(tmp_path):
    manifest = ci_preflight.validate_wheel_manifest(REPO)
    assert manifest["ok"], manifest["errors"]
    assert manifest["version"]

    wheel = tmp_path / f"pedacito-{manifest['version']}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for asset in manifest["shared_assets"]:
            archive.writestr(
                f"pedacito-{manifest['version']}.data/data/share/pedacito/{asset}",
                "x")
        package_assets = set(manifest["package_assets"]) | {
            asset for asset in ci_preflight.REQUIRED_WHEEL_ASSETS
            if asset.startswith("pedacito/")
        }
        for asset in sorted(package_assets):
            archive.writestr(asset, "x")
        archive.writestr(
            f"pedacito-{manifest['version']}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: pedacito\nVersion: {manifest['version']}\n",
        )
    good = ci_preflight.validate_wheel_file(wheel, REPO)
    assert good["ok"], good["errors"]
    assert len(good["sha256"]) == 64

    broken = tmp_path / "broken" / wheel.name
    broken.parent.mkdir()
    with zipfile.ZipFile(wheel) as source, zipfile.ZipFile(broken, "w") as out:
        for item in source.infolist():
            if item.filename.endswith("/README.md"):
                continue
            out.writestr(item, source.read(item.filename))
    bad = ci_preflight.validate_wheel_file(broken, REPO)
    assert not bad["ok"]
    assert any("README.md" in err for err in bad["errors"])


def test_wheel_manifest_detects_missing_pattern_and_required_assets(tmp_path):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "README.md").write_text("x", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname="pedacito"\nversion="1.0.0"\nreadme="README.md"\n'
        'license-files=["LICENSE"]\n'
        '[tool.setuptools.package-data]\n'
        '"pedacito" = ["locales/*.json"]\n'
        '[tool.setuptools.data-files]\n'
        '"share/pedacito" = ["README.md", "QUICKSTART.md"]\n'
        '"share/pedacito/docs" = ["docs/*.md"]\n',
        encoding="utf-8",
    )
    report = ci_preflight.validate_wheel_manifest(root)
    assert not report["ok"]
    assert any("license-file is missing" in err for err in report["errors"])
    assert any("matches no files" in err for err in report["errors"])
    assert any("QUICKSTART.md" in err for err in report["errors"])
    assert any("docs/ARCHITECTURE.md" in err for err in report["errors"])


# ---------------------------------------------------------------------------
# Changed-area preflight
# ---------------------------------------------------------------------------

def test_affected_tests_map_changed_source_workflow_and_docs():
    tests = ci_preflight.compute_affected_tests(
        REPO, ["pedacito/testsel.py"])
    assert "tests/test_testsel.py" in tests

    workflow = ci_preflight.compute_affected_tests(
        REPO, [".github/workflows/ci.yml"])
    assert "tests/test_quality_gates_v042.py" in workflow
    assert "tests/test_wp9501_ci_preflight.py" in workflow

    quality = ci_preflight.compute_affected_tests(
        REPO, ["scripts/quality_gate.py"])
    assert "tests/test_quality_gates_v042.py" in quality

    docs = ci_preflight.compute_affected_tests(REPO, ["docs/CONFIG.md"])
    assert "tests/test_doc_sync.py" in docs


def test_preflight_plan_lint_targets_affected_tests_and_dry_run(
        tmp_path, monkeypatch, _fast_repo_scans):
    plan = ci_preflight.build_preflight_plan(
        REPO, ["pedacito/testsel.py", "tests/test_testsel.py"])
    assert plan["ok"], plan["errors"]
    assert plan["lint_targets"] == [
        "pedacito/testsel.py", "tests/test_testsel.py"]
    assert "tests/test_testsel.py" in plan["affected_tests"]
    names = [command["name"] for command in plan["commands"]]
    assert "lint" in names and "affected-tests" in names
    assert "affected-tests-serial" not in names
    assert any("testsel.py" in " ".join(cmd["argv"])
               for cmd in plan["commands"] if cmd["name"] == "affected-tests")

    pyproject_plan = ci_preflight.build_preflight_plan(
        REPO, ["pyproject.toml"])
    assert pyproject_plan["lint_targets"] == ["pedacito/", "tests/", "scripts/"]

    serial_plan = ci_preflight.build_preflight_plan(
        REPO, ["tests/test_wp9101_scale_bench.py"])
    assert "tests/test_wp9101_scale_bench.py" in serial_plan["affected_tests_serial"]
    assert "tests/test_wp9101_scale_bench.py" not in serial_plan["affected_tests_parallel"]


def test_cli_select_shard_and_dry_run_json(
        tmp_path, monkeypatch, capsys, _fast_repo_scans):
    monkeypatch.setattr(sys, "argv", ["ci_preflight.py"])
    rc = ci_preflight.main([
        "select-shard", "--shard", "1", "--total", "3", "--json",
        "--root", str(REPO),
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["files"]
    assert all(not item.startswith("tests\\") for item in payload["files"])
    assert not set(payload["files"]) & set(ci_preflight.SERIAL_ONLY_TESTS)

    rc = ci_preflight.main([
        "preflight", "--files", "pedacito/testsel.py",
        "--dry-run", "--json", "--root", str(REPO),
    ])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["ok"] is True
    assert "pedacito/testsel.py" in plan["lint_targets"]
    assert "results" not in plan
