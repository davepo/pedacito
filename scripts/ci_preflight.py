#!/usr/bin/env python3
"""WP-9501 / slice 01a: shared fast CI preflight and Actions selection.

This script is the single source of truth for the test selection and static
CI validation used both locally and by ``.github/workflows/ci.yml``:

* ``select-shard`` splits the discovered test files into deterministic,
  disjoint and exhaustive shards (POSIX-normalized, including on Windows)
  and never selects the serial-only modules under xdist.
* ``select-serial`` prints the serial-only modules once for the
  non-xdist ``-n 0`` step.
* ``select-prepush`` partitions the local pre-push suite into a bounded
  parallel non-browser ``unit`` pass and a small low-concurrency/serial
  ``browser`` pass (Playwright/Qt/domcheck + serial-only selections).
* ``validate-ci`` checks workflow YAML syntax, the full CI job coverage,
  matrix/shard consistency, serial-step placement, Playwright cache/version
  wiring and wheel/data-file assets declared in ``pyproject.toml``.
* ``browser`` verifies the Playwright/Chromium installation versions (and
  workflow wiring) with an actionable mismatch diagnostic.
* ``wheel`` validates the pyproject wheel manifest and, when a wheel is
  supplied, the actual wheel archive contents.
* ``portability`` runs the WP-9620 AST checks over the test suite (capability
  guards, parametrization shadowing autouse resets, raw path assertions and
  Windows fixture empty-root assumptions).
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
import ast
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
RELEASE_WORKFLOW = ".github/workflows/release.yml"

SERIAL_ONLY_TESTS: tuple[str, ...] = (
    "tests/test_wp9101_scale_bench.py",
    "tests/test_wp9311_index_links.py",
    "tests/test_buglog2_validation.py",
)

# Wall-clock gates inside otherwise-sharded modules are selected serially by
# node id and explicitly deselected from the xdist shard step (no overlap).
SERIAL_ONLY_NODES: tuple[str, ...] = (
    "tests/test_wp9102_state_polling.py::test_api_state_p95_under_40ms_on_1000_file_repo",
)

# WP-91105A: browser/Qt-heavy modules run in the dedicated low-concurrency
# Pass 2 of the local pre-push gate (Playwright/Chromium, PySide6 QApplication
# and domcheck launches are timing/resource sensitive under xdist). Explicit,
# exhaustive and disjoint from pass 1; the partition is proven by
# `prepush_manifest()`.
BROWSER_HEAVY_TESTS: tuple[str, ...] = (
    "tests/test_browser_crucible.py",
    "tests/test_buglog3_validation.py",
    "tests/test_buglog9_validation.py",
    "tests/test_desktop_linux.py",
    "tests/test_domcheck.py",
    "tests/test_gui_popout_session.py",
    "tests/test_gui_preview_cors.py",
    "tests/test_gui_servers_dialog.py",
    "tests/test_gui_theme_schemes.py",
    "tests/test_gui_views_v082.py",
    "tests/test_high_contrast_v081.py",
    "tests/test_i01_cleanup_order.py",
    "tests/test_r03_gui_review_null_guard.py",
    "tests/test_r03_policy_gui.py",
    "tests/test_tools.py",
    "tests/test_v093_layout_overlaps.py",
    "tests/test_v094_gui_execution_controls.py",
    "tests/test_v094_gui_truthful_previews.py",
    "tests/test_v095_dogfood_fixes.py",
    "tests/test_v096_func10_composer_overlap.py",
    "tests/test_v096_func11_btw_routing.py",
    "tests/test_v096_func6_theme_cancel_focus.py",
    "tests/test_wp3307_gui_tui.py",
    "tests/test_wp9016a_gui_desktop_fixes.py",
    "tests/test_wp9022a_gui_modularization.py",
    "tests/test_wp91000_gui_send.py",
    "tests/test_wp91000_protect_config_split_desktop.py",
    "tests/test_wp91000_settings_layout.py",
    "tests/test_wp91001a_mobile_pairing_viewonly.py",
    "tests/test_wp91001b_mobile_scoped_controls.py",
    "tests/test_wp91002b_lora_adapter_trajectories.py",
    "tests/test_wp9103_review_ui.py",
    "tests/test_wp9103_stop_ui.py",
    "tests/test_wp9104_composer_drafts.py",
    "tests/test_wp9104_onboarding_settings.py",
    "tests/test_wp9104_preview_mcp.py",
    "tests/test_wp9104_sessions_sse.py",
    "tests/test_wp9104_sw_perm_runner.py",
    "tests/test_wp9106_desktop_pyside6.py",
    "tests/test_wp9109_delegation_ux.py",
    "tests/test_wp91102a_calm_workspace_drawer.py",
    "tests/test_wp91103a_tabs_nested_subagents.py",
    "tests/test_wp91103b_live_hosted_telemetry.py",
    "tests/test_wp9112_session_naming_and_nesting.py",
    "tests/test_wp9113_session_status_indicators.py",
    "tests/test_wp9200c_settings_exit_confirm.py",
    "tests/test_wp9200d_gui_ux_modals.py",
    "tests/test_wp9200e_git_runner_notify.py",
    "tests/test_wp9201b2b_stop_w041_surfaces.py",
    "tests/test_wp9202b_remote_pwa_restart.py",
    "tests/test_wp9206a_p2_wargames.py",
    "tests/test_wp9206b_cli_migrations_i18n_ci.py",
    "tests/test_wp92_rep3_frontend_cas_layout.py",
    "tests/test_wp9303_a11y_profiles.py",
    "tests/test_wp9303_virtualization.py",
    "tests/test_wp9308_layout_tui.py",
    "tests/test_wp9308_themes.py",
    "tests/test_wp9316_slice16c.py",
    "tests/test_wp9316_slice16d.py",
    "tests/test_wp9317_workspace_ux.py",
    "tests/test_wp9900_settings_layering.py",
    "tests/test_wp9903_visual_debugging.py",
    "tests/test_wp9905a_gui_self_hosting.py",
)

# Tiered cross-OS test suite (`pytest -m os_matrix`): path handling, Windows &
# macOS portability, subprocess/shell execution, confinement/sandbox/isolation,
# git/worktree, packaging/wheel/release integrity, and GUI/Desktop/TUI/PTY
# platform behavior. Runs on Windows and macOS during PR and dev/* pushes; the
# full suite runs across all OSes on main, release/*, tags, nightly schedule,
# and workflow_dispatch(full_matrix=true).
OS_MATRIX_TESTS: tuple[str, ...] = (
    "tests/test_checkpoints_and_runner.py",
    "tests/test_desktop_app.py",
    "tests/test_desktop_linux.py",
    "tests/test_env_resolve_v041.py",
    "tests/test_external_read.py",
    "tests/test_external_write_security.py",
    "tests/test_external_write_ui_and_desktop.py",
    "tests/test_gui.py",
    "tests/test_gui_no_project.py",
    "tests/test_harness_leases.py",
    "tests/test_isolation.py",
    "tests/test_local_service_broker.py",
    "tests/test_macos_portability.py",
    "tests/test_multi_repo.py",
    "tests/test_packaging_spdx_v042.py",
    "tests/test_regression_edit_path_validation.py",
    "tests/test_release_integrity_workflow.py",
    "tests/test_rpc.py",
    "tests/test_sandbox_dynamic_mounts.py",
    "tests/test_sandbox_parity.py",
    "tests/test_sandbox_windows.py",
    "tests/test_scoped_allowlist.py",
    "tests/test_security_and_permissions.py",
    "tests/test_security_audit.py",
    "tests/test_session_isolation.py",
    "tests/test_smoke.py",
    "tests/test_tui.py",
    "tests/test_tui_input_arrows.py",
    "tests/test_v080_release_hygiene.py",
    "tests/test_v094_permission_restart.py",
    "tests/test_v094_portability_privacy.py",
    "tests/test_v094_protected_host_policy.py",
    "tests/test_v096_r05_two_phase_addopts.py",
    "tests/test_windows_portability.py",
    "tests/test_worktree_isolation.py",
    "tests/test_worktree_lifecycle.py",
    "tests/test_wp8109_cross_platform.py",
    "tests/test_wp9002_sandbox_hardening.py",
    "tests/test_wp9016a_gui_desktop_fixes.py",
    "tests/test_wp91000_protect_config_split_desktop.py",
    "tests/test_wp91001b_mobile_scoped_controls.py",
    "tests/test_wp9101_sqlite_locks.py",
    "tests/test_wp9102_platform_fixes.py",
    "tests/test_wp9106_desktop_pyside6.py",
    "tests/test_wp9107_tui_deadlock_signals.py",
    "tests/test_wp9107_tui_render_clipboard.py",
    "tests/test_wp9108_cli_git_sdk.py",
    "tests/test_wp9108_runner_heartbeat.py",
    "tests/test_wp9109_lh2_cross_process_leases.py",
    "tests/test_wp91101_fast_open_liveness.py",
    "tests/test_wp91102a_calm_workspace_drawer.py",
    "tests/test_wp91102b_ux_polish_4b_cli.py",
    "tests/test_wp9200f_tui_cleanliness.py",
    "tests/test_wp9201a1_edits_review_pathkey.py",
    "tests/test_wp9202c_acp_mcp_sdk_daemon.py",
    "tests/test_wp9307_tui_pty_r2.py",
    "tests/test_wp9308_layout_tui.py",
    "tests/test_wp9319_release_version.py",
    "tests/test_wp9501_ci_preflight.py",
    "tests/test_wp9508_08b_instance_propagation.py",
    "tests/test_wp9620_preflight.py",
    "tests/test_wp9629_confinement.py",
    "tests/test_wp9906_external_move_delete_git.py",
    "tests/test_wp9906_protect_surrogate_async.py",
    "tests/test_wp9906_slice8b.py",
)

# WP-9620: committed-scope CI preflight keeps small diffs targeted, but a
# large merge that selects most of the suite defers the duplicate test run to
# the required full matrix. Workflow validation, lint, portability and wheel
# checks still run; CI logs the selection size and share.
COMMITTED_TEST_SELECTION_THRESHOLD = 0.5

REQUIRED_JOBS: tuple[str, ...] = (
    "preflight",
    "test",
    "test-fast",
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
    "actions/upload-artifact": 4,
    "actions/download-artifact": 4,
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


def _file_shard_weight(rel_path: str, root: Path) -> int:
    """Deterministic file weight (byte size) for balanced LPT sharding."""
    candidate = root / rel_path
    try:
        if candidate.is_file():
            return max(1, int(candidate.stat().st_size))
    except OSError:
        pass
    return 1


def select_shard(
    test_files: Iterable[str],
    shard: int,
    total: int,
    root: str | Path = REPO_ROOT,
) -> list[str]:
    """Return the normalized test files assigned to one shard.

    Non-test paths and the serial-only modules are excluded. The partition is
    deterministic, disjoint across shards, exhaustive over all sharded test
    files, and balanced by file size using Longest-Processing-Time (LPT)
    greedy bin packing so no shard becomes a straggler.
    """
    selected_shard = _shard_index(shard, total)
    total = int(total)
    serial = set(SERIAL_ONLY_TESTS)
    files = sorted({
        normalize_path(f) for f in test_files
        if normalize_path(f) and normalize_path(f) not in serial
    })
    if total == 1:
        return files
    base = Path(root).resolve()
    weighted = sorted(
        ((_file_shard_weight(f, base), f) for f in files),
        key=lambda item: (-item[0], item[1]),
    )
    buckets: list[list[str]] = [[] for _ in range(total)]
    loads = [0] * total
    for weight, rel in weighted:
        target = min(range(total), key=lambda idx: (loads[idx], idx))
        buckets[target].append(rel)
        loads[target] += weight
    return sorted(buckets[selected_shard - 1])


def serial_only_tests(root: str | Path = REPO_ROOT) -> list[str]:
    """The serial-only modules and wall-clock nodes (normalized), including
    missing ones for diagnostics; callers validate existence separately."""
    return sorted(
        [normalize_path(item) for item in SERIAL_ONLY_TESTS]
        + [normalize_path(item) for item in SERIAL_ONLY_NODES])


def browser_heavy_tests(root: str | Path = REPO_ROOT) -> list[str]:
    """Browser/Qt-heavy test modules (normalized), sorted for determinism."""
    return sorted({normalize_path(item) for item in BROWSER_HEAVY_TESTS})


def os_matrix_tests(root: str | Path = REPO_ROOT) -> list[str]:
    """OS-sensitive test modules (normalized), sorted for determinism."""
    return sorted({normalize_path(item) for item in OS_MATRIX_TESTS})


def select_prepush(
    test_files: Iterable[str],
    pass_name: str,
    root: str | Path = REPO_ROOT,
) -> list[str]:
    """WP-91105A local `--prepush` partition.

    ``pass_name="unit"`` returns the non-browser modules for the bounded
    parallel Pass 1 (serial-only modules and serial wall-clock nodes are
    excluded/deselected by the runner); ``pass_name="browser"`` returns the
    dedicated Pass 2 selection: every browser/Qt-heavy module plus the
    serial-only modules and serial-only node selectors. The two file partitions
    are disjoint and exhaustive over all discovered test files.
    """
    name = str(pass_name or "").strip().lower()
    if name not in ("unit", "browser"):
        raise ValueError("pass name must be 'unit' or 'browser'")
    files = sorted({
        normalize_path(f) for f in test_files if normalize_path(f)
    })
    file_set = set(files)
    pass2_modules = {
        normalize_path(item)
        for item in (*SERIAL_ONLY_TESTS, *BROWSER_HEAVY_TESTS)
    }
    if name == "unit":
        return [rel for rel in files if rel not in pass2_modules]
    selected = [rel for rel in files if rel in pass2_modules]
    for node in sorted({normalize_path(item) for item in SERIAL_ONLY_NODES}):
        module = node.split("::", 1)[0]
        if module in file_set and module not in pass2_modules:
            selected.append(node)
    return sorted(selected)


def prepush_manifest(root: str | Path = REPO_ROOT) -> dict[str, Any]:
    """Build and prove the WP-91105A prepush Pass 1 / Pass 2 partition."""
    base = Path(root).resolve()
    universe = discover_test_files(base)
    unit = select_prepush(universe, "unit", base)
    browser = select_prepush(universe, "browser", base)
    browser_modules = [item for item in browser if "::" not in item]
    overlap = sorted(set(unit) & set(browser_modules))
    omitted = sorted(set(universe) - set(unit) - set(browser_modules))
    unexpected = sorted((set(unit) | set(browser_modules)) - set(universe))
    browser_expected = browser_heavy_tests(base)
    browser_missing = [item for item in browser_expected
                       if item not in set(universe)]
    serial_expected = [normalize_path(item) for item in SERIAL_ONLY_TESTS]
    serial_missing = [item for item in serial_expected
                      if item not in set(universe)]
    dupes = sorted({
        item for item in browser if browser.count(item) > 1
    })
    errors: list[str] = []
    if overlap:
        errors.append("prepush passes overlap: " + ", ".join(overlap))
    if omitted:
        errors.append("prepush omitted tests: " + ", ".join(omitted))
    if unexpected:
        errors.append("unexpected prepush tests: " + ", ".join(unexpected))
    if dupes:
        errors.append("duplicated prepush selections: " + ", ".join(dupes))
    if browser_missing:
        errors.append(
            "browser-heavy modules missing: " + ", ".join(browser_missing))
    if serial_missing:
        errors.append(
            "serial-only modules missing: " + ", ".join(serial_missing))
    return {
        "ok": not errors,
        "errors": errors,
        "total_test_files": len(universe),
        "unit": unit,
        "browser": browser,
        "browser_modules": browser_modules,
        "browser_expected": browser_expected,
        "browser_missing": browser_missing,
        "serial_nodes": [normalize_path(item) for item in SERIAL_ONLY_NODES],
        "sha256": hashlib.sha256(
            "\n".join(
                ["unit:" + ",".join(unit),
                 "browser:" + ",".join(browser)]
            ).encode("utf-8")
        ).hexdigest(),
    }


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
        "serial_nodes": [normalize_path(item) for item in SERIAL_ONLY_NODES],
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
# Portability AST checks (WP-9620)
# ---------------------------------------------------------------------------

_CAPABILITY_CALLS = {
    "create_isolated_environment": "native --isolated",
    "apply_isolated_environment": "native --isolated",
    "enforce_isolated": "native --isolated",
    "enforce_after_parse": "native --isolated",
    "cleanup_isolated_environment": "native --isolated",
    "_OwnerBroker": "os.fork",
    "OwnerBroker": "os.fork",
}
_FORK_CALLS = {"fork", "forkpty"}
_GUARD_TOKENS = (
    "platform", "os.name", "hasattr", "supports", "available_backends",
    "MODE_ISOLATED", "fork", "geteuid", "skip",
)
_POSIX_MODE_LITERALS = {0o700, 0o600, 0o640, 0o644, 0o755, 0o777, 0o444, 0o555}
# Existing tests that intentionally assert an OS-native path string (argv
# entries, path lists, daemon output) rather than a POSIX-serialized report.
# New/changed tests should use .as_posix() whenever output is POSIX-shaped.
_PATH_ASSERT_ALLOWLIST = frozenset({
    "tests/test_autopsy_tools_v041.py",
    "tests/test_buglog9_validation.py",
    "tests/test_buglog_validation.py",
    "tests/test_calibration_and_telemetry.py",
    "tests/test_cli_bench.py",
    "tests/test_cli_sessions_picker.py",
    "tests/test_config_editor.py",
    "tests/test_consolidated_followups_7_to_13.py",
    "tests/test_debug_report.py",
    "tests/test_desktop_app.py",
    "tests/test_dogfood_c1_cli_tui.py",
    "tests/test_dogfood_c1_gui_external.py",
    "tests/test_dogfood_c2_gui_external.py",
    "tests/test_dogfood_c3_gui_review.py",
    "tests/test_dogfood_c4_external_write.py",
    "tests/test_dogfood_c4_misc.py",
    "tests/test_dogfood_fixes_cli_v042.py",
    "tests/test_dogfood_r2_fixes.py",
    "tests/test_dogfood_r3_fixes.py",
    "tests/test_dogfood_v051.py",
    "tests/test_dogfood_v051_fixes_a.py",
    "tests/test_dogfood_v051_fixes_b.py",
    "tests/test_dogfood_v051_fixes_c.py",
    "tests/test_env_resolve_v041.py",
    "tests/test_external_read.py",
    "tests/test_external_write_security.py",
    "tests/test_external_write_ui_and_desktop.py",
    "tests/test_gui.py",
    "tests/test_gui_no_project.py",
    "tests/test_isolation.py",
    "tests/test_lang_gates_v051.py",
    "tests/test_leaderboard.py",
    "tests/test_local_service_broker.py",
    "tests/test_loop.py",
    "tests/test_lsp_gate_v041.py",
    "tests/test_multi_repo.py",
    "tests/test_multimodal_input.py",
    "tests/test_recipe_doctor_safemode_v042.py",
    "tests/test_recover_cli_v041.py",
    "tests/test_registry.py",
    "tests/test_remaining.py",
    "tests/test_reported_defects.py",
    "tests/test_reset.py",
    "tests/test_review_provenance.py",
    "tests/test_sandbox_dynamic_mounts.py",
    "tests/test_sandbox_parity.py",
    "tests/test_scheduler_watcher_v042.py",
    "tests/test_scoped_allowlist.py",
    "tests/test_scorecard.py",
    "tests/test_scorecard_v2.py",
    "tests/test_security_audit.py",
    "tests/test_security_audit_dag.py",
    "tests/test_semantic_router.py",
    "tests/test_session_isolation.py",
    "tests/test_skill_doctor_and_pkg_eval.py",
    "tests/test_skills_and_consolidation.py",
    "tests/test_smoke.py",
    "tests/test_sprint_p_surgical_ast.py",
    "tests/test_testsel.py",
    "tests/test_tui.py",
    "tests/test_tui_worktree_and_context.py",
    "tests/test_v040_r2_fixes_cli.py",
    "tests/test_v085_sprint2_external_and_undo.py",
    "tests/test_v092_harnesses.py",
    "tests/test_v093_sh1_integrity.py",
    "tests/test_v094_durable_staged_review.py",
    "tests/test_v094_external_effect_truth.py",
    "tests/test_v094_first_edit_reliability.py",
    "tests/test_v094_gui_review_recovery.py",
    "tests/test_v094_maintenance_contracts.py",
    "tests/test_v094_protected_host_policy.py",
    "tests/test_v094_tui_explicit_root.py",
    "tests/test_voice_and_rate_limit_resume.py",
    "tests/test_webcheck.py",
    "tests/test_windows_portability.py",
    "tests/test_worktree_isolation.py",
    "tests/test_wp8104_gates_runner.py",
    "tests/test_wp9002_sandbox_hardening.py",
    "tests/test_wp9003_recovery_atomic_review.py",
    "tests/test_wp9007_leases_and_routers.py",
    "tests/test_wp9014_cli_onboarding_importers_errors.py",
    "tests/test_wp9016a_gui_desktop_fixes.py",
    "tests/test_wp9020_rlm_and_curriculum.py",
    "tests/test_wp9101_migrations.py",
    "tests/test_wp9102_platform_fixes.py",
    "tests/test_wp9103_queue_safety.py",
    "tests/test_wp9106_desktop_pyside6.py",
    "tests/test_wp9108_cli_git_sdk.py",
    "tests/test_wp9108_scheduler_w036_w040.py",
    "tests/test_wp9201a2_checkpoints_rename_lfs.py",
    "tests/test_wp9201b1_resume_campaign_bwrap.py",
    "tests/test_wp9201c_index_lazy_watcher.py",
    "tests/test_wp9202c_acp_mcp_sdk_daemon.py",
    "tests/test_wp9206a_p2_wargames.py",
    "tests/test_wp9208b1_cli_sdk_budget_wiring.py",
    "tests/test_wp9208b2_gui_tui_daemon_budget.py",
    "tests/test_wp9307_carryover.py",
    "tests/test_wp9312_requirement_evidence.py",
    "tests/test_wp9314_root_task_continuity.py",
    "tests/test_wp9319_telemetry_autopsy.py",
    "tests/test_wp9507_command_aliases.py",
    "tests/test_wp9508_08b_instance_propagation.py",
})


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    cur: Any = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    return ".".join(reversed(parts))


def _is_call_to(node: ast.AST, names: set[str]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    dotted = _dotted_name(node.func)
    leaf = dotted.rsplit(".", 1)[-1]
    return leaf in names or dotted in names


def _is_skip_marker(node: ast.AST) -> bool:
    """True only for an actual pytest skip/skipif/xfail marker node."""
    for sub in ast.walk(node):
        target: ast.AST | None = None
        if isinstance(sub, ast.Call):
            target = sub.func
        elif isinstance(sub, ast.Attribute):
            target = sub
        if target is None:
            continue
        parts = _dotted_name(target).split(".")
        if len(parts) >= 2 and parts[-2] == "mark" and parts[-1] in {
                "skip", "skipif", "xfail"}:
            return True
    return False


def _decorator_has_skip(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(_is_skip_marker(dec) for dec in func.decorator_list)


def _module_has_skip_marker(tree: ast.AST) -> bool:
    """Module-level ``pytestmark = pytest.mark.skip/skipif/xfail(...)``."""
    if not isinstance(tree, ast.Module):
        return False
    for node in tree.body:
        value: ast.AST | None = None
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        if value is None:
            continue
        if any(isinstance(t, ast.Name) and t.id == "pytestmark"
               for t in targets) and _is_skip_marker(value):
            return True
    return False


def _function_guard_text(func: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Only decorators and branch conditions count as guards (not incidental
    API calls or pytest.skip calls for unrelated symlink/setup checks)."""
    chunks: list[str] = []
    for dec in func.decorator_list:
        chunks.append(ast.unparse(dec) if hasattr(ast, "unparse") else ast.dump(dec))
    for node in ast.walk(func):
        if isinstance(node, (ast.If, ast.While)):
            cond = node.test
            chunks.append(ast.unparse(cond) if hasattr(ast, "unparse") else ast.dump(cond))
    return "\n".join(chunks)


def _has_capability_guard(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    kind: str = "any",
    *,
    module_skip: bool = False,
    guard_text: str | None = None,
) -> bool:
    """True when the test body/decorators guard the given capability.

    POSIX chmod guards (``if os.name != "nt"``) are not sufficient guards for
    native ``--isolated`` (macOS is POSIX but may lack a native backend), and
    vice versa; each capability class requires its own token.
    """
    if module_skip or _decorator_has_skip(func):
        return True
    if guard_text is None:
        guard_text = _function_guard_text(func)
    if kind == "isolated":
        return any(token in guard_text for token in (
            "MODE_ISOLATED", "supports", "available_backends",
            "_landlock_abi", "select_backend"))
    if kind == "fork":
        return any(token in guard_text for token in (
            "fork", "hasattr", "os.name", "platform"))
    if kind == "posix_mode":
        return any(token in guard_text for token in (
            "os.name", "platform", "posix", "geteuid"))
    return any(token in guard_text for token in _GUARD_TOKENS)


def _collect_param_names(dec: ast.AST) -> set[str]:
    names: set[str] = set()
    if not isinstance(dec, ast.Call):
        return names
    dotted = _dotted_name(dec.func)
    if not dotted.endswith("parametrize"):
        return names
    if not dec.args:
        return names
    first = dec.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        names.update(part.strip() for part in first.value.split(",") if part.strip())
    elif isinstance(first, (ast.List, ast.Tuple)):
        for elt in first.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                names.update(part.strip() for part in elt.value.split(",") if part.strip())
    return names


def _is_autouse_fixture(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in func.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        dotted = _dotted_name(dec.func)
        if not dotted.endswith("fixture"):
            continue
        for kw in dec.keywords:
            if kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                return True
    return False


def _path_vars_for_function(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names = {"tmp_path", "tmp_path_factory"}
    for arg in [*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs]:
        label = arg.arg.lower()
        if (label in {"home", "cfg_path", "config_path", "user_config",
                      "project_dir", "state_dir", "config_dir", "root_dir"}
                or label.endswith(("_path", "_dir"))):
            names.add(arg.arg)
    assigns = [node for node in ast.walk(func)
               if isinstance(node, ast.Assign)]
    changed = True
    while changed:
        changed = False
        for node in assigns:
            value = node.value
            uses_path = (
                isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div)
                or isinstance(value, ast.Call) and (
                    _dotted_name(value.func).endswith(("_path", "Path", "path"))
                    or any(_dotted_name(value.func).endswith(x)
                           for x in ("resolve", "expanduser", "with_name", "with_suffix")))
                or isinstance(value, ast.Attribute) and value.attr in (
                    "parent", "resolve", "root", "config_dir", "state_dir",
                    "identity", "home", "tmp_dir", "cfg_path")
                or isinstance(value, ast.Name) and value.id in names
                or isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name)
                   and value.value.id in names
            )
            if uses_path:
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in names:
                        names.add(target.id)
                        changed = True
    return names


def _expr_uses_path_var(node: ast.AST, path_vars: set[str]) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in path_vars:
            return True
    return False


def _contains_raw_path_string(node: ast.AST, path_vars: set[str]) -> bool:
    """True when node contains str(<path>) or shlex.quote(<path>)."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            dotted = _dotted_name(sub.func)
            leaf = dotted.rsplit(".", 1)[-1]
            if leaf == "str" and sub.args and _expr_uses_path_var(sub.args[0], path_vars):
                return True
            if leaf == "quote" and sub.args:
                arg = sub.args[0]
                if _expr_uses_path_var(arg, path_vars):
                    # .as_posix() is the portable form and is not raw str().
                    if not any(isinstance(x, ast.Call)
                               and _dotted_name(x.func).endswith("as_posix")
                               for x in ast.walk(arg)):
                        return True
    return False


def _is_whole_root_listing(call: ast.Call) -> bool:
    leaf = _dotted_name(call.func).rsplit(".", 1)[-1]
    if leaf == "iterdir":
        return True
    if leaf in ("glob", "rglob"):
        return bool(call.args) and isinstance(call.args[0], ast.Constant) \
            and call.args[0].value in ("*", "*.*")
    return False


def _assert_checks_empty_root(node: ast.Assert, root_vars: set[str]) -> bool:
    for sub in ast.walk(node.test):
        if isinstance(sub, ast.Compare):
            left = sub.left
            if isinstance(left, ast.UnaryOp) and isinstance(left.op, ast.Not):
                left = left.operand
            if isinstance(left, ast.Call) and _is_whole_root_listing(left) \
                    and _expr_uses_path_var(left, root_vars):
                return True
        if isinstance(sub, ast.Call):
            leaf = _dotted_name(sub.func).rsplit(".", 1)[-1]
            if leaf == "exists" and not sub.args:
                if not _expr_uses_path_var(sub.func, root_vars):
                    continue
                if any(
                    isinstance(anc, ast.UnaryOp)
                    and isinstance(anc.op, ast.Not)
                    and sub in ast.walk(anc.operand)
                    for anc in ast.walk(node.test)
                ):
                    return True
            if leaf in ("list", "any", "sorted", "set") and sub.args:
                for call in ast.walk(sub.args[0]):
                    if isinstance(call, ast.Call) and _is_whole_root_listing(call):
                        if _expr_uses_path_var(call, root_vars):
                            return True
    return False


def _is_user_file_path_expr(expr: ast.AST, file_paths: set[str]) -> bool:
    if isinstance(expr, ast.Name) and expr.id in file_paths:
        return True
    if isinstance(expr, ast.Attribute):
        if expr.attr == "USER_CONFIG":
            return True
        if expr.attr == "parent":
            return False
        if expr.attr == "resolve":
            return _is_user_file_path_expr(expr.value, file_paths)
    if isinstance(expr, ast.Call):
        leaf = _dotted_name(expr.func).rsplit(".", 1)[-1]
        if leaf == "_path" or leaf.endswith("config_path"):
            return True
        if leaf in {"Path", "PurePath", "expanduser", "resolve"} and expr.args:
            return _is_user_file_path_expr(expr.args[0], file_paths)
    return False


def _is_user_root_dir_expr(expr: ast.AST, dir_names: set[str],
                           file_paths: set[str]) -> bool:
    dir_roots = {
        "USER_STATE_DIR", "APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE",
    }
    if isinstance(expr, ast.Name) and expr.id in dir_names:
        return True
    if isinstance(expr, ast.Attribute):
        if expr.attr in dir_roots:
            return True
        if expr.attr == "parent":
            return _is_user_file_path_expr(expr.value, file_paths)
        if expr.attr == "resolve":
            return _is_user_root_dir_expr(expr.value, dir_names, file_paths)
    if isinstance(expr, ast.Call):
        leaf = _dotted_name(expr.func).rsplit(".", 1)[-1]
        if leaf in {"Path", "PurePath", "expanduser", "resolve"} and expr.args:
            return _is_user_root_dir_expr(
                expr.args[0], dir_names, file_paths)
        if leaf in {"_path_dir", "user_state_dir", "user_config_dir"}:
            return True
    return False


def _root_vars_for_function(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Names that refer to a user-config/state directory (not a file path)."""
    dir_names: set[str] = set()
    file_paths: set[str] = set()
    assigns = [node for node in ast.walk(func)
               if isinstance(node, ast.Assign)]
    changed = True
    while changed:
        changed = False
        for node in assigns:
            value = node.value
            suspicious_dir = _is_user_root_dir_expr(
                value, dir_names, file_paths)
            suspicious_file = _is_user_file_path_expr(value, file_paths)
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    continue
                if suspicious_dir and target.id not in dir_names:
                    dir_names.add(target.id)
                    changed = True
                if suspicious_file and target.id not in file_paths:
                    file_paths.add(target.id)
                    changed = True
    return dir_names


def _line_of(node: ast.AST) -> int:
    return int(getattr(node, "lineno", 0) or 0)


# Linux -> Windows guards used by the local pre-push gate. Existing baseline
# files are allowlisted only where the legacy shape predates the guard; new or
# changed files are always checked.
_ENCODING_ALLOWLIST = frozenset({
    "scripts/bench_baseline_profile.py",
    "scripts/dogfood/lanes_nongpu.py",
})
_RAW_REPLACE_ALLOWLIST = frozenset({
    # Test fixtures writing scratch files inside tmp workspaces and the
    # WinError-32 simulator regression exercises, not app state/catalog/cache
    # persistence.
    "tests/test_wp9314_revision_evidence_and_root_task_undo.py",
    "tests/test_wp9805b_onboarding_and_polish.py",
})
_REPLACE_HELPER_NAMES = frozenset({
    "_os_replace", "_atomic_replace", "atomic_replace",
    "_replace_with_retry",
})


def _attr_root_name(node: ast.AST) -> str:
    cur: Any = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else ""


def _call_keyword(call: ast.Call, name: str):
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _open_call_mode(call: ast.Call) -> str | None:
    """Literal mode of an open() call ('r' when omitted), None if unknown."""
    mode = "r"
    if len(call.args) >= 2:
        arg = call.args[1]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            mode = arg.value
        else:
            return None
    mode_kw = _call_keyword(call, "mode")
    if mode_kw is not None:
        if isinstance(mode_kw, ast.Constant) and isinstance(mode_kw.value, str):
            mode = mode_kw.value
        else:
            return None
    return mode


def _encoding_findings_for_tree(
    tree: ast.AST, rel: str, *,
    nodes: Sequence[ast.AST] | None = None,
) -> list[dict[str, Any]]:
    """Flag text I/O missing explicit ``encoding=`` (Windows cp1252 guard)."""
    if normalize_path(rel) in _ENCODING_ALLOWLIST:
        return []
    findings: list[dict[str, Any]] = []

    def add(node: ast.AST, message: str) -> None:
        findings.append({
            "file": normalize_path(rel),
            "line": _line_of(node),
            "rule": "missing-encoding",
            "message": message,
        })

    for node in (nodes if nodes is not None else ast.walk(tree)):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        is_builtin_open = (
            (isinstance(fn, ast.Name) and fn.id == "open")
            or (isinstance(fn, ast.Attribute) and fn.attr == "open"
                and _attr_root_name(fn) in ("builtins", "io"))
        )
        if is_builtin_open:
            mode = _open_call_mode(node)
            if mode is not None and "b" in mode:
                continue
            if _call_keyword(node, "encoding") is None:
                add(node, "open() without explicit encoding= (would use the "
                          "locale encoding, e.g. cp1252 on Windows)")
            continue
        if isinstance(fn, ast.Attribute) and \
                fn.attr in ("read_text", "write_text"):
            # fileio.read_text/write_text own their byte-level encoding.
            if _attr_root_name(fn) == "fileio":
                continue
            if _call_keyword(node, "encoding") is None:
                add(node, f".{fn.attr}() without explicit encoding= (would "
                          "use the locale encoding, e.g. cp1252 on Windows)")
    return findings


def _enclosing_function(node: ast.AST,
                        parents: dict[int, ast.AST]) -> ast.AST | None:
    cur: ast.AST | None = node
    while cur is not None and id(cur) in parents:
        cur = parents[id(cur)]
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return cur
    return None


def _is_retry_replace_helper(func: ast.AST) -> bool:
    """True when a raw replace lives inside an atomic retry helper."""
    name = str(getattr(func, "name", "") or "")
    if name in _REPLACE_HELPER_NAMES:
        return True
    has_permission = False
    has_retry = False
    for sub in ast.walk(func):
        if isinstance(sub, (ast.For, ast.While)):
            has_retry = True
        elif isinstance(sub, ast.ExceptHandler):
            exc_type = sub.type
            names: list[str] = []
            if isinstance(exc_type, ast.Name):
                names = [exc_type.id]
            elif isinstance(exc_type, ast.Tuple):
                names = [e.id for e in exc_type.elts
                         if isinstance(e, ast.Name)]
            if any(name in ("PermissionError", "OSError") for name in names):
                has_permission = True
    return has_permission and has_retry


def _is_path_replace_call(call: ast.Call) -> bool:
    fn = call.func
    if not isinstance(fn, ast.Attribute) or fn.attr != "replace":
        return False
    if _dotted_name(fn) == "os.replace":
        return False
    # Path.replace(target) takes exactly one target argument; str.replace takes
    # two, datetime.replace takes keywords and dataclasses.replace takes >=2.
    if len(call.args) == 1 and not call.keywords:
        return True
    if not call.args and any(kw.arg == "target" for kw in call.keywords):
        return True
    return False


def _raw_replace_findings_for_tree(
    tree: ast.AST,
    rel: str,
    *,
    parents: dict[int, ast.AST] | None = None,
    nodes: Sequence[ast.AST] | None = None,
) -> list[dict[str, Any]]:
    """Flag raw os.replace()/Path.replace() outside the retry helper."""
    norm = normalize_path(rel)
    if norm == "pedacito/fileio.py" or norm in _RAW_REPLACE_ALLOWLIST:
        return []
    if nodes is None:
        nodes = list(ast.walk(tree))
    if parents is None:
        parents = {}
        for parent in nodes:
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent
    os_modules = {"os"}
    replace_names: set[str] = set()
    for sub in nodes:
        if isinstance(sub, ast.Import):
            for alias in sub.names:
                if alias.name == "os":
                    os_modules.add(alias.asname or "os")
        elif isinstance(sub, ast.ImportFrom) and sub.module == "os":
            for alias in sub.names:
                if alias.name == "replace":
                    replace_names.add(alias.asname or "replace")
    findings: list[dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        dotted = _dotted_name(node.func)
        is_os_replace = (
            dotted == "os.replace"
            or (isinstance(node.func, ast.Attribute)
                and node.func.attr == "replace"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in os_modules)
            or (isinstance(node.func, ast.Name)
                and node.func.id in replace_names)
        )
        is_path_replace = _is_path_replace_call(node)
        if not (is_os_replace or is_path_replace):
            continue
        func = _enclosing_function(node, parents)
        if func is not None and _is_retry_replace_helper(func):
            continue
        label = "os.replace()" if is_os_replace else "Path.replace()"
        findings.append({
            "file": norm,
            "line": _line_of(node),
            "rule": "raw-replace",
            "message": (f"raw {label} on a file outside fileio.py's "
                        "Windows-retry atomic helper; use fileio.write/"
                        "write_bytes/_os_replace to retry WinError 5/32"),
        })
    return findings


# Linux -> Windows fake-binary PATH shim and drive-path assumption guards.
_FAKE_BINARY_ALLOWLIST = frozenset({
    # The npx fake here only asserts it is NOT invoked; a static extensionless
    # script is intentionally present and harmless on Windows.
    "tests/test_wp9207a_loop_eval_evolve.py",
    # Pre-existing ripgrep fake-binary fixture (tracked baseline).
    "tests/test_graph_search_rank.py",
})
_DRIVE_PATH_ALLOWLIST = frozenset({
    # Exercises path-variant string handling by passing a Path object through
    # a helper that handles Windows drive spellings explicitly.
    "tests/test_autopsy_v041.py",
})
_WINDOWS_PLATFORM_GUARDS = ("os.name", "sys.platform", "IS_WINDOWS",
                            "platform.system")


def _str_literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _windows_platform_guard(node: ast.AST) -> bool:
    """True when AST subtree mentions a Windows platform guard."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr in ("platform",):
            if isinstance(sub.value, ast.Name) and sub.value.id == "sys":
                return True
        if isinstance(sub, ast.Attribute) and sub.attr == "name":
            if isinstance(sub.value, ast.Name) and sub.value.id == "os":
                return True
        if isinstance(sub, ast.Name) and sub.id == "IS_WINDOWS":
            return True
    return False


def _has_windows_shim_marker(node: ast.AST) -> bool:
    """True when a subtree contains .exe/.cmd/.bat shim handling."""
    for sub in ast.walk(node):
        lit = _str_literal(sub)
        if lit and re.search(r"\.(?:exe|cmd|bat|com)\b", lit,
                             re.IGNORECASE):
            return True
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            if re.search(r"\.(?:exe|cmd|bat|com)$", sub.value,
                         re.IGNORECASE):
                return True
    return False


def _function_skips_windows(func: ast.AST) -> bool:
    """Decorators or body explicitly skip/handle Windows."""
    for dec in getattr(func, "decorator_list", []) or ():
        for sub in ast.walk(dec):
            if isinstance(sub, ast.Compare):
                text = ast.unparse(sub) if hasattr(ast, "unparse") else ""
                if ("os.name" in text or "sys.platform" in text) and (
                        "nt" in text or "win32" in text):
                    return True
    for sub in ast.walk(func):
        if isinstance(sub, ast.Compare):
            try:
                text = ast.unparse(sub)
            except Exception:
                text = ""
            if ("os.name" in text or "sys.platform" in text) and (
                    "nt" in text or "win32" in text):
                return True
        if isinstance(sub, (ast.If, ast.IfExp)):
            if _windows_platform_guard(sub.test):
                return True
    return False


def _path_tail_info(expr: ast.AST) -> tuple[str | None, list[str], bool]:
    """(literal filename tail, path part strings, windows-aware expr)."""
    aware = _has_windows_shim_marker(expr) or _windows_platform_guard(expr)
    lit = _str_literal(expr)
    if lit is not None:
        return Path(lit).name if ("/" in lit or "\\" in lit) else lit, [lit], aware
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
        right = expr.right
        tail, parts, waware = _path_tail_info(right)
        left_tail, left_parts, lware = _path_tail_info(expr.left)
        all_parts = [*left_parts, *parts]
        if tail is None and isinstance(right, (ast.Name, ast.JoinedStr)):
            # e.g. bin_dir / name or bin_dir / f"{name}": dynamic filename.
            tail = "<dynamic>"
        if tail is None and left_tail:
            tail = left_tail
        return tail, all_parts, bool(aware or waware or lware)
    if isinstance(expr, ast.Call):
        fn = _dotted_name(expr.func)
        if fn in ("os.path.join", "posixpath.join", "ntpath.join",
                  "pathlib.PurePosixPath", "Path", "pathlib.Path",
                  "PurePosixPath"):
            parts: list[str] = []
            tails = []
            for arg in expr.args:
                lit = _str_literal(arg)
                if lit is not None:
                    parts.append(lit)
                    tails.append(lit)
            if expr.args:
                tail, tparts, waware = _path_tail_info(expr.args[-1])
                if tail is None and tails:
                    tail = tails[-1]
                return tail, [*parts, *tparts], bool(aware or waware)
        if fn in ("str", "Path", "pathlib.Path") and len(expr.args) == 1:
            return _path_tail_info(expr.args[0])
        if isinstance(expr.func, ast.Attribute) and expr.func.attr in (
                "joinpath", "with_suffix", "with_name"):
            receiver = expr.func.value
            if expr.func.attr == "joinpath" and expr.args:
                tail, parts, waware = _path_tail_info(expr.args[-1])
                _, rparts, rw = _path_tail_info(receiver)
                return tail, [*rparts, *parts], bool(aware or waware or rw)
            if expr.func.attr == "with_suffix" and expr.args:
                suffix = _str_literal(expr.args[0]) or ""
                rtail, rparts, rw = _path_tail_info(receiver)
                if suffix in (".exe", ".cmd", ".bat", ".com"):
                    return (rtail or "") + suffix, rparts, True
                return rtail, rparts, rw
    if isinstance(expr, ast.IfExp):
        # e.g. f"{name}.exe" if os.name == "nt" else name
        b1 = _has_windows_shim_marker(expr.body)
        b2 = _has_windows_shim_marker(expr.orelse)
        if b1 or b2 or _windows_platform_guard(expr.test):
            tail, parts, _w = _path_tail_info(expr.body)
            return tail, parts, True
    return None, [], aware


def _expr_has_path_env(expr: ast.AST) -> bool:
    for sub in ast.walk(expr):
        lit = _str_literal(sub)
        if lit == "PATH":
            return True
        if isinstance(sub, ast.Attribute) and sub.attr == "PATH":
            return True
        if isinstance(sub, ast.Subscript):
            key = _str_literal(sub.slice)
            if key == "PATH":
                return True
    return False


def _fake_binary_findings_for_tree(
        tree: ast.AST, rel: str, *,
        nodes: Sequence[ast.AST] | None = None,
        skip_windows_cache: dict[int, bool] | None = None,
) -> list[dict[str, Any]]:
    """Flag extensionless fake-binary scripts used as PATH shims without a
    Windows .exe/.cmd shim (Windows shutil.which/CreateProcess needs PATHEXT)."""
    norm = normalize_path(rel)
    if norm in _FAKE_BINARY_ALLOWLIST:
        return []
    findings: list[dict[str, Any]] = []
    all_nodes = nodes if nodes is not None else list(ast.walk(tree))

    def add(node: ast.AST, message: str) -> None:
        findings.append({
            "file": norm,
            "line": _line_of(node),
            "rule": "bare-fake-binary",
            "message": message,
        })

    def _skips_windows(func: ast.AST) -> bool:
        if skip_windows_cache is None:
            return _function_skips_windows(func)
        key = id(func)
        hit = skip_windows_cache.get(key)
        if hit is None:
            hit = _function_skips_windows(func)
            skip_windows_cache[key] = hit
        return hit

    for func in all_nodes:
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        func_nodes = list(ast.walk(func))
        calls = [node for node in func_nodes if isinstance(node, ast.Call)]
        write_calls: list[tuple[ast.Call, ast.AST, list[ast.AST]]] = []
        for node in calls:
            fn = node.func
            target_expr = None
            content_nodes: list[ast.AST] = []
            if isinstance(fn, ast.Attribute) and fn.attr in (
                    "write_text", "write_bytes"):
                target_expr = fn.value
                content_nodes = list(node.args) + [
                    kw.value for kw in node.keywords
                    if kw.arg in ("data", "s")]
            elif _dotted_name(fn) in ("open", "builtins.open", "io.open"):
                if node.args:
                    target_expr = node.args[0]
                    content_nodes = list(node.args[1:2]) + [
                        kw.value for kw in node.keywords
                        if kw.arg in ("data",)]
            if target_expr is not None:
                write_calls.append((node, target_expr, content_nodes))
        if not write_calls:
            continue
        if _skips_windows(func) or _has_windows_shim_marker(func):
            continue
        # Does this function manipulate PATH or is it a fake-bin helper?
        path_env = _expr_has_path_env(func)
        helper_name = func.name.lower()
        arg_names = [str(getattr(a, "arg", "") or "").lower()
                     for a in getattr(getattr(func, "args", None),
                                      "args", []) or []]
        bin_arg = any("bin" in name or "tool_dir" in name
                      for name in arg_names)
        bin_helper = "fake" in helper_name or "write_exec" in helper_name \
            or (bin_arg and any(tok in helper_name for tok in (
                "tool", "shim", "exec", "bin", "write", "make", "create",
                "script")))
        var_info: dict[str, tuple[str | None, list[str], bool]] = {}
        # Collect simple assignments and direct writes.
        for node in func_nodes:
            if isinstance(node, ast.Assign):
                tail, parts, aware = _path_tail_info(node.value)
                if tail is not None or parts:
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            var_info[tgt.id] = (tail, parts, aware)
        chmodded = any(
            isinstance(other.func, ast.Attribute)
            and other.func.attr == "chmod"
            for other in calls)
        for node, target_expr, content_nodes in write_calls:
            tail, parts, aware = None, [], False
            if isinstance(target_expr, ast.Name):
                tail, parts, aware = var_info.get(
                    target_expr.id, (None, [], False))
            else:
                tail, parts, aware = _path_tail_info(target_expr)
            if not tail or aware:
                continue
            if tail != "<dynamic>" and "." in tail:
                continue
            content = " ".join(
                str(_str_literal(c) or "")
                for c in content_nodes if _str_literal(c) is not None)
            has_shebang = ("#!" in content or "@echo off" in
                           content.lower())
            if not (has_shebang or (
                    chmodded and (path_env or bin_helper))):
                continue
            if not (path_env or bin_helper):
                continue
            add(node, (
                f"{func.name}: bare fake-binary script {tail!r} "
                + ("on PATH " if path_env else "in a fake-bin helper ")
                + "is missing a Windows .exe/.cmd PATH shim; add a "
                ".cmd/.exe sibling (or a Windows branch) and skip the "
                "script test on win32"))
    return findings


def _drive_path_findings_for_tree(
        tree: ast.AST, rel: str, *,
        parents: dict[int, ast.AST] | None = None,
        nodes: Sequence[ast.AST] | None = None,
        skip_windows_cache: dict[int, bool] | None = None,
) -> list[dict[str, Any]]:
    """Flag POSIX-only assumptions about Windows drive-letter paths."""
    norm = normalize_path(rel)
    if norm in _DRIVE_PATH_ALLOWLIST:
        return []
    findings: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    # Match a Windows drive prefix even when a test wrote a non-raw
    # backslash literal ("C:\\repo" parses \r as a control character).
    drive_re = re.compile(r"^[A-Za-z]:")
    all_nodes = nodes if nodes is not None else list(ast.walk(tree))

    # Fast path: no drive-letter string literal anywhere in the file.
    has_drive = False
    for node in all_nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and drive_re.match(node.value):
            has_drive = True
            break
    if not has_drive:
        return []

    if parents is None:
        parents = {}
        for parent in all_nodes:
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent

    # Precompute whether each node lives under a Windows-platform guard in
    # ONE top-down pass (the old ancestor walk called _windows_platform_guard
    # millions of times on Windows-parity tests).
    inside_guard: set[int] = set()
    stack: list[tuple[ast.AST, bool]] = [(tree, False)]
    while stack:
        node, guarded = stack.pop()
        if guarded:
            inside_guard.add(id(node))
        guard_children = guarded
        if isinstance(node, ast.If) and _windows_platform_guard(node.test):
            guard_children = True
        elif isinstance(node, ast.IfExp) \
                and _windows_platform_guard(node.test):
            guard_children = True
        for child in ast.iter_child_nodes(node):
            stack.append((child, guard_children))

    def inside_windows_guard(node: ast.AST) -> bool:
        return id(node) in inside_guard

    def _skips_windows(func: ast.AST) -> bool:
        if skip_windows_cache is None:
            return _function_skips_windows(func)
        key = id(func)
        hit = skip_windows_cache.get(key)
        if hit is None:
            hit = _function_skips_windows(func)
            skip_windows_cache[key] = hit
        return hit

    def is_drive_literal(node: ast.AST) -> bool:
        lit = _str_literal(node)
        return bool(lit and drive_re.match(lit))

    def add(node: ast.AST, message: str) -> None:
        line = _line_of(node)
        key = (line, message)
        if key in seen:
            return
        seen.add(key)
        findings.append({
            "file": norm,
            "line": line,
            "rule": "drive-path-assumption",
            "message": message,
        })

    module_drive_vars: set[str] = set()
    for stmt in getattr(tree, "body", []) or []:
        if isinstance(stmt, ast.Assign) and is_drive_literal(stmt.value):
            if not inside_windows_guard(stmt):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        module_drive_vars.add(tgt.id)
    funcs = [f for f in all_nodes
             if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))]
    scopes: list[ast.AST] = funcs or [tree]
    for scope in scopes:
        if _skips_windows(scope):
            continue
        scope_nodes = list(ast.walk(scope))
        drive_vars: set[str] = set(module_drive_vars)
        path_result_vars: set[str] = set()
        parsed_vars: set[str] = set()
        for node in scope_nodes:
            if inside_windows_guard(node):
                continue
            if isinstance(node, ast.Assign) and is_drive_literal(node.value):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        drive_vars.add(tgt.id)
            if isinstance(node, ast.Assign):
                val = node.value
                if isinstance(val, ast.Call):
                    fn = _dotted_name(val.func)
                    arg = val.args[0] if val.args else None
                    drive_arg = bool(
                        arg is not None and (
                            is_drive_literal(arg)
                            or (isinstance(arg, ast.Name)
                                and arg.id in drive_vars)))
                    if fn in ("Path", "pathlib.Path", "PurePosixPath",
                              "pathlib.PurePosixPath") and drive_arg:
                        for tgt in node.targets:
                            if isinstance(tgt, ast.Name):
                                path_result_vars.add(tgt.id)
                    if fn in ("urlparse", "urlsplit",
                              "urllib.parse.urlparse",
                              "urllib.parse.urlsplit") and drive_arg:
                        for tgt in node.targets:
                            if isinstance(tgt, ast.Name):
                                parsed_vars.add(tgt.id)
        for node in scope_nodes:
            if inside_windows_guard(node):
                continue
            if isinstance(node, ast.Call):
                fn = _dotted_name(node.func)
                arg0 = node.args[0] if node.args else None
                drive_arg = bool(
                    arg0 is not None and (
                        is_drive_literal(arg0)
                        or (isinstance(arg0, ast.Name)
                            and arg0.id in drive_vars)))
                if fn in ("Path", "pathlib.Path", "PurePosixPath",
                          "pathlib.PurePosixPath") and drive_arg:
                    add(node, (
                        f"POSIX-only drive-path assumption: {fn}() on a "
                        "Windows drive path behaves differently per "
                        "platform; use PureWindowsPath/ntpath or a "
                        "platform-conditional fixture"))
                if fn in ("urlparse", "urlsplit", "urllib.parse.urlparse",
                          "urllib.parse.urlsplit") and drive_arg:
                    add(node, (
                        "urlparse/urlsplit treats a Windows drive prefix "
                        "(C:\\) as a URL scheme; guard drive paths with a "
                        "regex or PureWindowsPath before URL parsing"))
                if fn in ("os.path.isabs", "os.path.splitdrive",
                          "os.path.abspath") and drive_arg:
                    add(node, (
                        f"{fn} has POSIX-only semantics for Windows drive "
                        "paths; use PureWindowsPath or ntpath"))
            if isinstance(node, ast.Attribute) and isinstance(node.value,
                                                              ast.Name):
                if node.value.id in path_result_vars and node.attr in (
                        "drive", "anchor", "root", "is_absolute", "parts",
                        "as_posix", "name", "parent", "suffix", "resolve"):
                    add(node, (
                        f"Path(...).{node.attr} on a Windows drive literal "
                        "assumes platform path semantics; use "
                        "PureWindowsPath / ntpath or a platform guard"))
                if node.value.id in parsed_vars and node.attr in (
                        "scheme", "netloc", "hostname", "path"):
                    add(node, (
                        f"urlparse(...).{node.attr} on a Windows drive "
                        "literal treats the drive as a URL scheme; handle "
                        "drive paths before URL parsing"))
    return findings


def _portability_findings_for_tree(
    tree: ast.AST,
    rel: str,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    def add(rule: str, node: ast.AST, message: str) -> None:
        findings.append({
            "file": normalize_path(rel),
            "line": _line_of(node),
            "rule": rule,
            "message": message,
        })

    module_skip = _module_has_skip_marker(tree)
    module_autouse: set[str] = set()
    for node in tree.body if isinstance(tree, ast.Module) else []:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and _is_autouse_fixture(node):
            module_autouse.add(node.name)
    class_autouse: dict[int, set[str]] = {}
    all_nodes = list(ast.walk(tree))
    parents: dict[int, ast.AST] = {}
    for parent_node in all_nodes:
        for child in ast.iter_child_nodes(parent_node):
            parents[id(child)] = parent_node
        if isinstance(parent_node, ast.ClassDef):
            class_autouse[id(parent_node)] = {
                stmt.name for stmt in parent_node.body
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                and _is_autouse_fixture(stmt)
            }
    skip_windows_cache: dict[int, bool] = {}
    rel_norm = normalize_path(rel)

    for node in all_nodes:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue
        sub_nodes = list(ast.walk(node))
        guarded: dict[str, bool] = {}

        def _guarded(kind: str) -> bool:
            if kind not in guarded:
                guarded[kind] = _has_capability_guard(
                    node, kind, module_skip=module_skip)
            return guarded[kind]

        monkeypatched_backend = any(
            isinstance(sub, ast.Call)
            and _dotted_name(sub.func).endswith("setattr")
            and any(isinstance(a, ast.Constant) and a.value == "select_backend"
                    for a in sub.args)
            for sub in sub_nodes
        )
        asserts = [sub for sub in sub_nodes if isinstance(sub, ast.Assert)]
        # 1. Capability guards: native --isolated, os.fork, POSIX modes.
        for sub in sub_nodes:
            if isinstance(sub, ast.Call):
                dotted = _dotted_name(sub.func)
                leaf = dotted.rsplit(".", 1)[-1]
                if leaf in _CAPABILITY_CALLS:
                    kind = "fork" if "fork" in _CAPABILITY_CALLS[leaf].lower() \
                        else "isolated"
                    if not _guarded(kind) and not (
                            leaf == "enforce_isolated"
                            and monkeypatched_backend):
                        add(
                            "missing-capability-guard", sub,
                            f"{node.name}: calls {leaf} without a platform/"
                            "capability guard (native --isolated/os.fork)")
                if dotted.startswith(("os.", "pty.")) and leaf in _FORK_CALLS:
                    if not _guarded("fork"):
                        add(
                            "missing-capability-guard", sub,
                            f"{node.name}: calls {dotted} without an "
                            "os.fork/POSIX guard")
            if isinstance(sub, ast.Assert):
                mode_literal = False
                for cmp_node in ast.walk(sub):
                    if isinstance(cmp_node, ast.Compare) and (
                            isinstance(cmp_node.left, ast.Constant)
                            and cmp_node.left.value in _POSIX_MODE_LITERALS
                            or any(
                                isinstance(c, ast.Constant)
                                and c.value in _POSIX_MODE_LITERALS
                                for c in cmp_node.comparators)):
                        mode_literal = True
                mode_expr = any(
                    (isinstance(c, ast.Attribute) and c.attr in ("st_mode", "S_IMODE"))
                    or (isinstance(c, ast.Call)
                        and _dotted_name(c.func).endswith("S_IMODE"))
                    or (isinstance(c, ast.BinOp) and isinstance(c.op, ast.BitAnd)
                        and any(isinstance(x, ast.Attribute) and x.attr == "st_mode"
                                for x in ast.walk(c)))
                    for c in ast.walk(sub)
                )
                if mode_literal and mode_expr and not _guarded("posix_mode"):
                    add(
                        "missing-capability-guard", sub,
                        f"{node.name}: asserts POSIX permission bits without "
                        "an os.name/skipif guard")
        # 2. Parametrization shadowing an autouse reset fixture (module or
        # enclosing class scope).
        autouse_here = set(module_autouse)
        scope_node: ast.AST | None = node
        while id(scope_node) in parents:
            scope_node = parents[id(scope_node)]
            if isinstance(scope_node, ast.ClassDef):
                autouse_here |= class_autouse.get(id(scope_node), set())
                break
        for dec in node.decorator_list:
            for pname in _collect_param_names(dec):
                if pname in autouse_here:
                    add(
                        "parametrize-shadows-autouse", dec,
                        f"{node.name}: parametrize arg {pname!r} shadows "
                        "an autouse fixture reset")
        # 3. Raw/shell-quoted str(Path) assertions.
        if asserts and rel_norm not in _PATH_ASSERT_ALLOWLIST:
            path_vars = _path_vars_for_function(node)
            for sub in asserts:
                test = sub.test
                for cmp_node in ast.walk(test):
                    if not isinstance(cmp_node, ast.Compare):
                        continue
                    for op, comparator in zip(cmp_node.ops, cmp_node.comparators):
                        if not isinstance(op, (ast.In, ast.Eq)):
                            continue
                        if _contains_raw_path_string(cmp_node.left, path_vars) or \
                                _contains_raw_path_string(comparator, path_vars):
                            add(
                                "raw-path-assertion", sub,
                                f"{node.name}: asserts raw str(Path)/shlex.quote "
                                "path against serialized output; use .as_posix()")
                            break
                    else:
                        continue
                    break
        # 4. Empty-root assumptions where Windows fixtures create APPDATA/LOCALAPPDATA.
        if asserts:
            root_vars = _root_vars_for_function(node)
            if root_vars:
                for sub in asserts:
                    if _assert_checks_empty_root(sub, root_vars):
                        add(
                            "empty-root-assumption", sub,
                            f"{node.name}: assumes user-config/state root is empty or "
                            "missing; snapshot before/after instead (Windows fixtures "
                            "create APPDATA/LOCALAPPDATA)")
    # 5. Cross-platform text-encoding and atomic-replace guards (whole file,
    # including helpers and non-test modules when scanned explicitly).
    findings.extend(_encoding_findings_for_tree(tree, rel, nodes=all_nodes))
    findings.extend(_raw_replace_findings_for_tree(
        tree, rel, parents=parents, nodes=all_nodes))
    findings.extend(_fake_binary_findings_for_tree(
        tree, rel, nodes=all_nodes,
        skip_windows_cache=skip_windows_cache))
    findings.extend(_drive_path_findings_for_tree(
        tree, rel, parents=parents, nodes=all_nodes,
        skip_windows_cache=skip_windows_cache))
    return findings

def check_portability(
    root: str | Path = REPO_ROOT,
    paths: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Lightweight AST portability checks over the test suite (WP-9620)."""
    base = Path(root).resolve()
    if paths is not None:
        rels = [normalize_path(p) for p in paths]
    else:
        rels = discover_test_files(base)
    findings: list[dict[str, Any]] = []
    errors: list[str] = []
    checked: list[str] = []
    for rel in rels:
        if not rel.endswith(".py"):
            continue
        path = base / rel
        if not path.is_file():
            continue
        checked.append(rel)
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError) as exc:
            errors.append(f"{rel}: cannot parse for portability checks: {exc}")
            continue
        for finding in _portability_findings_for_tree(tree, rel):
            findings.append(finding)
    rule_counts: dict[str, int] = {}
    for finding in findings:
        rule_counts[finding["rule"]] = rule_counts.get(finding["rule"], 0) + 1
        errors.append(
            f"{finding['file']}:{finding['line']}: [{finding['rule']}] "
            f"{finding['message']}")
    return {
        "ok": not errors,
        "errors": errors,
        "findings": findings,
        "checked_files": len(checked),
        "rule_counts": rule_counts,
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
    elif not matrix.get("include"):
        combos.append({})
    original = [dict(combo) for combo in combos]
    for include in matrix.get("include", []) or []:
        if not isinstance(include, dict):
            continue
        matched = False
        if keys:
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


def _validate_ci_triggers(data: Mapping[str, Any], errors: list[str]) -> None:
    """Validate the tiered CI triggers: push branches/tags + PR + schedule + dispatch."""
    on_block = _workflow_on_block(data)
    if not isinstance(on_block, Mapping):
        errors.append("ci.yml: missing or invalid 'on' trigger block")
        return
    push = on_block.get("push")
    branches: list[str] = []
    tags: list[str] = []
    if isinstance(push, Mapping):
        raw = push.get("branches")
        if isinstance(raw, list):
            branches = [str(b) for b in raw]
        elif isinstance(raw, str):
            branches = [raw]
        raw_tags = push.get("tags")
        if isinstance(raw_tags, list):
            tags = [str(t) for t in raw_tags]
        elif isinstance(raw_tags, str):
            tags = [raw_tags]
    for required in ("main", "dev/*", "release/*"):
        if required not in branches:
            errors.append(
                f"ci.yml: push.branches must include {required!r} for the "
                "full/fast CI tier split")
    if "v*" not in tags:
        errors.append(
            "ci.yml: push.tags must include 'v*' so release tags run the "
            "full cross-OS matrix")
    if "pull_request" not in on_block:
        errors.append("ci.yml: missing pull_request trigger")
    schedule = on_block.get("schedule")
    if not isinstance(schedule, list) or not schedule:
        errors.append("ci.yml: missing nightly schedule trigger")
    dispatch = on_block.get("workflow_dispatch")
    if not isinstance(dispatch, Mapping):
        errors.append("ci.yml: missing workflow_dispatch trigger")
        return
    inputs = dispatch.get("inputs")
    if not isinstance(inputs, Mapping):
        errors.append("ci.yml: workflow_dispatch must declare inputs")
        return
    full = inputs.get("full_matrix")
    if not isinstance(full, Mapping):
        errors.append(
            "ci.yml: workflow_dispatch must declare the boolean "
            "`full_matrix` input")
        return
    kind = str(full.get("type") or "").strip().lower()
    if kind != "boolean":
        errors.append(
            "ci.yml: workflow_dispatch.inputs.full_matrix must have "
            "type: boolean")
    default = full.get("default")
    if not (default is True or str(default).strip().lower() in
            ("true", "yes", "on", "1")):
        errors.append(
            "ci.yml: workflow_dispatch.inputs.full_matrix default must be "
            "true")


_JOB_IF_CONTEXT_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)\.")


def _validate_job_if(job_id: str, job: Mapping[str, Any],
                     errors: list[str], *, mode: str) -> None:
    """Validate a job-level `if` uses only GitHub-valid contexts.

    GitHub Actions does NOT expose the `matrix` context in
    `jobs.<job_id>.if` (only github, needs, vars and inputs are available).
    The full `test` job runs on main/release/*/v*-dev/tags, nightly schedule,
    and workflow_dispatch(full_matrix!=false); `test-fast` runs on
    pull_request, dev/* pushes, and workflow_dispatch(full_matrix=false).
    """
    expr = str(job.get("if") or "").strip()
    if not expr:
        errors.append(f"ci.yml: {job_id} job must have a job-level `if`")
        return
    if "matrix." in expr:
        errors.append(
            f"ci.yml: {job_id} job-level `if` must not reference `matrix` "
            "(not available in jobs.<job_id>.if)")
    contexts = set(_JOB_IF_CONTEXT_RE.findall(expr))
    invalid = sorted(c for c in contexts
                     if c not in ("github", "needs", "vars", "inputs"))
    if invalid:
        errors.append(
            f"ci.yml: {job_id} job-level `if` uses unavailable context(s): "
            + ", ".join(invalid))
    if mode == "full":
        for token in ("github.event_name", "refs/heads/dev/",
                      "schedule", "workflow_dispatch", "full_matrix"):
            if token not in expr:
                errors.append(
                    f"ci.yml: {job_id} job-level `if` must run the full matrix "
                    f"on main/release/*/v*-dev/tags, schedule, and "
                    f"workflow_dispatch (missing {token!r})")
        if "'push'" not in expr and '"push"' not in expr:
            errors.append(
                f"ci.yml: {job_id} job-level `if` must distinguish push "
                "events for the dev/* split")
    elif mode == "fast":
        for token in ("github.event_name", "pull_request", "refs/heads/dev/",
                      "workflow_dispatch", "inputs.", "full_matrix"):
            if token not in expr:
                errors.append(
                    f"ci.yml: {job_id} job-level `if` must run the fast tier "
                    f"on pull_request, dev/* pushes, and "
                    f"workflow_dispatch(false) (missing {token!r})")
        if "'push'" not in expr and '"push"' not in expr:
            errors.append(
                f"ci.yml: {job_id} job-level `if` must check the push event")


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
        elif job_id not in ("test", "test-fast"):
            job_if = str(job.get("if") or "")
            if "matrix." in job_if:
                errors.append(
                    f"ci.yml: job {job_id!r} job-level `if` must not reference "
                    "`matrix`")
    _validate_ci_triggers(data, errors)

    test_job = jobs.get("test")
    if isinstance(test_job, dict):
        _validate_job_if("test", test_job, errors, mode="full")
        matrix = (test_job.get("strategy", {}) or {}).get("matrix", {})
        combos = _matrix_combinations(matrix)
        if not combos:
            errors.append("ci.yml: test job has no matrix combinations")
        by_os: dict[str, list[dict[str, Any]]] = {}
        for combo in combos:
            by_os.setdefault(str(combo.get("os")), []).append(combo)
        ubuntu = by_os.get("ubuntu-latest", [])
        ubuntu_by_ver: dict[str, list[dict[str, Any]]] = {}
        for combo in ubuntu:
            ubuntu_by_ver.setdefault(str(combo.get("python-version")), []).append(combo)
        expected_versions = {"3.11", "3.12", "3.13", "3.14"}
        if set(ubuntu_by_ver) != expected_versions:
            errors.append(
                "ci.yml: ubuntu python-version matrix must stay "
                f"{sorted(expected_versions)}, got {sorted(ubuntu_by_ver)}")
        for ver, items in sorted(ubuntu_by_ver.items()):
            totals = {int(c.get("total_shards", -1)) for c in items}
            if len(totals) != 1 or next(iter(totals)) < 1:
                errors.append(
                    f"ci.yml: ubuntu python {ver} must have a single valid total_shards >= 1")
                continue
            expected_total = next(iter(totals))
            shards = sorted(int(c.get("shard", -1)) for c in items)
            valid_shards = [0] if expected_total == 1 and shards == [0] else list(range(1, expected_total + 1))
            if shards != valid_shards:
                errors.append(
                    f"ci.yml: ubuntu python {ver} shards must be {valid_shards}, got {shards}")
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
        if not macos:
            errors.append("ci.yml: expected at least one macOS matrix job, got 0")
        else:
            macos_names = sorted({name for name, _ in macos})
            if "macos-15" not in macos_names:
                errors.append(
                    "ci.yml: macOS matrix must run on macos-15; got "
                    f"{macos_names}")
            older = [name for name in macos_names if name != "macos-15"]
            if older:
                errors.append(
                    "ci.yml: macOS matrix must use macos-15 only; got "
                    f"{older}")
        if macos:
            macos_totals = {int(combo.get("total_shards", -1)) for _, combo in macos}
            if len(macos_totals) != 1 or next(iter(macos_totals)) < 1:
                errors.append("ci.yml: macOS jobs must share a single valid total_shards >= 1")
            else:
                expected_macos_total = next(iter(macos_totals))
                macos_shards = sorted(int(combo.get("shard", -1)) for _, combo in macos)
                valid_macos = (
                    [0] if expected_macos_total == 1 and macos_shards == [0]
                    else list(range(1, expected_macos_total + 1))
                )
                if macos_shards != valid_macos:
                    errors.append(
                        f"ci.yml: macOS shards must be {valid_macos}, got {macos_shards}")
            for _, combo in macos:
                if str(combo.get("python-version")) != "3.12":
                    errors.append("ci.yml: macOS jobs must run python 3.12")
                    break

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
            for node in SERIAL_ONLY_NODES:
                if f"--deselect {node}" not in shard_run:
                    errors.append(
                        "ci.yml: sharded test step must deselect serial-only "
                        f"wall-clock node: {node}")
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

    fast_job = jobs.get("test-fast")
    if isinstance(fast_job, dict):
        _validate_job_if("test-fast", fast_job, errors, mode="fast")
        matrix = (fast_job.get("strategy", {}) or {}).get("matrix", {})
        combos = _matrix_combinations(matrix)
        expected_fast = (
            {("ubuntu-latest", "3.12", "unit", s, 2) for s in (1, 2)}
            | {("windows-latest", "3.12", "os_matrix", 0, 1)}
            | {("macos-15", "3.12", "os_matrix", 0, 1)}
        )
        actual_fast = {
            (str(c.get("os")), str(c.get("python-version")),
             str(c.get("tier") or ""),
             int(c.get("shard", -1)), int(c.get("total_shards", -1)))
            for c in combos
        }
        if not combos or actual_fast != expected_fast:
            errors.append(
                "ci.yml: test-fast matrix must be Ubuntu 3.12 unit shards "
                "1..2 plus Windows 3.12 and macos-15 3.12 os_matrix jobs")
        steps = _job_steps(fast_job)
        all_run = "\n".join(_step_run(step) for step in steps)
        if "ruff check pedacito/ tests/ scripts/" not in all_run:
            errors.append(
                "ci.yml: test-fast job must keep the full ruff lint check")
        if "pedacito-tests" not in all_run or "TEMP=" not in all_run \
                or not any("runner.os == 'Windows'" in str(step.get("if") or "")
                           for step in steps):
            errors.append(
                "ci.yml: test-fast job must keep the Windows scratch TEMP "
                "isolation step")
        if "glob.glob(\"tests/test_*.py\")" in all_run:
            errors.append(
                "ci.yml: test-fast job: inline test globbing is forbidden; "
                "use the shared ci_preflight selection")
        if "files[shard - 1::total]" in all_run:
            errors.append("ci.yml: test-fast job: inline shard slicing is forbidden")
        shard_steps = [
            step for step in steps
            if "select-shard" in _step_run(step)
            and "scripts/ci_preflight.py" in _step_run(step)
        ]
        if len(shard_steps) != 1:
            errors.append(
                "ci.yml: test-fast job must select Linux fast unit shards "
                "through `python scripts/ci_preflight.py select-shard`")
        if shard_steps:
            shard_run = _step_run(shard_steps[0])
            for serial in SERIAL_ONLY_TESTS:
                if serial in shard_run:
                    errors.append(
                        "ci.yml: test-fast job serial-only module listed in "
                        f"sharded test step: {serial}")
            for node in SERIAL_ONLY_NODES:
                if f"--deselect {node}" not in shard_run:
                    errors.append(
                        "ci.yml: test-fast job sharded test step must deselect "
                        f"serial-only wall-clock node: {node}")
            env = shard_steps[0].get("env")
            if not isinstance(env, dict) or "SHARD" not in env \
                    or "TOTAL_SHARDS" not in env:
                errors.append(
                    "ci.yml: test-fast sharded test step must pass SHARD and "
                    "TOTAL_SHARDS")
        os_matrix_steps = [
            step for step in steps
            if "select-os-matrix" in _step_run(step)
            and "scripts/ci_preflight.py" in _step_run(step)
        ]
        if len(os_matrix_steps) != 1:
            errors.append(
                "ci.yml: test-fast job must select Windows/macOS OS-matrix "
                "tests through `python scripts/ci_preflight.py select-os-matrix`")
        else:
            os_run = _step_run(os_matrix_steps[0])
            if "os_matrix" not in os_run:
                errors.append(
                    "ci.yml: test-fast OS-matrix step must filter with the "
                    "`os_matrix` marker")
        redteam = next(
            (step for step in steps
             if "pedacito redteam --mode deterministic" in _step_run(step)),
            None,
        )
        if redteam is None:
            errors.append(
                "ci.yml: test-fast deterministic prompt-injection redteam "
                "step is missing")
        # Validate every declared OS_MATRIX_TESTS module resolves in the repo
        # when checking the real repository (minimal synthetic repos may not
        # populate all 63 OS-matrix modules).
        if len(discover_test_files(root)) >= len(OS_MATRIX_TESTS):
            missing_os = [
                rel for rel in os_matrix_tests(root)
                if not (root / rel).is_file()
            ]
            if missing_os:
                errors.append(
                    "os_matrix modules missing: " + ", ".join(missing_os))
    elif "test-fast" in jobs:
        errors.append("ci.yml: test-fast job must be a mapping")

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


def _workflow_on_block(data: Mapping[str, Any]) -> Any:
    for key in ("on", True, "True"):
        if key in data:
            return data[key]
    return None


def _validate_release_action_ref(uses: str, errors: list[str], rel: str) -> None:
    if not isinstance(uses, str) or "@" not in uses:
        return
    action, ref = uses.rsplit("@", 1)
    if action.startswith("./"):
        return
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return
    if action.startswith("actions/"):
        match = re.fullmatch(r"v(\d+)(?:\.\d+)*", ref)
        if match is None:
            errors.append(
                f"{rel}: action {uses} is not pinned to an immutable commit "
                "SHA or major version tag")
            return
        minimum = _MIN_ACTION_MAJORS.get(action)
        if minimum is not None and int(match.group(1)) < minimum:
            errors.append(
                f"{rel}: {action}@v{match.group(1)} is older than required "
                f"minimum v{minimum}")
        return
    # Third-party actions: immutable commit SHA or an exact release tag.
    # Mutable branches (release/v1, main, master) and bare unpinned refs are
    # rejected. Commit-SHA resolution requires network access; exact tags are
    # the documented offline fallback until SHAs can be verified.
    if re.fullmatch(r"v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", ref):
        return
    errors.append(
        f"{rel}: third-party action {uses} must be pinned to an immutable "
        "commit SHA or exact release tag (mutable branch refs are forbidden)")


def validate_release_workflow_data(
    data: Mapping[str, Any],
    errors: list[str] | None = None,
    *,
    rel: str = RELEASE_WORKFLOW,
) -> list[str]:
    """Enforce the WP-9319 release.yml integrity invariants on parsed YAML."""
    errors = [] if errors is None else errors

    on_block = _workflow_on_block(data)
    if not isinstance(on_block, Mapping):
        errors.append(f"{rel}: missing 'on' trigger mapping")
    else:
        dispatch = on_block.get("workflow_dispatch")
        if dispatch is None:
            errors.append(f"{rel}: missing workflow_dispatch trigger")
        else:
            inputs = dispatch.get("inputs") if isinstance(dispatch, Mapping) else None
            if not isinstance(inputs, Mapping):
                inputs = {}
            for name in (
                "promote_tag", "expected_commit", "expected_wheel_sha256",
                "expected_sdist_sha256", "build_run_id",
                "approve_publication",
            ):
                if name not in inputs:
                    errors.append(
                        f"{rel}: workflow_dispatch input {name!r} is missing")
            approve = inputs.get("approve_publication")
            if isinstance(approve, Mapping):
                options = approve.get("options") or []
                if "approve" not in options:
                    errors.append(
                        f"{rel}: approve_publication options must include "
                        "'approve'")
                if approve.get("default") != "deny":
                    errors.append(
                        f"{rel}: approve_publication default must be 'deny'")
            else:
                errors.append(
                    f"{rel}: approve_publication input must be a choice")

    jobs = data.get("jobs")
    if not isinstance(jobs, dict):
        errors.append(f"{rel}: jobs must be a mapping")
        return errors
    for required_job in ("build", "publish"):
        if required_job not in jobs:
            errors.append(f"{rel}: required job {required_job!r} is missing")
    if not isinstance(jobs.get("build"), dict) or not isinstance(
            jobs.get("publish"), dict):
        return errors

    build_job = jobs["build"]
    publish_job = jobs["publish"]
    all_steps: list[dict[str, Any]] = []
    for job in jobs.values():
        if isinstance(job, Mapping):
            all_steps.extend(_job_steps(job))
    all_runs = "\n".join(_step_run(step) for step in all_steps)

    # No in-place README mutation during build.
    if re.search(
            r"readme\.write_text|_rewrite_html_img|_rewrite_md_img|"
            r"_rewrite_md_link", all_runs):
        errors.append(
            f"{rel}: build must not mutate README.md in place")

    # Action pinning across the workflow.
    for step in all_steps:
        uses = step.get("uses")
        if isinstance(uses, str):
            _validate_release_action_ref(uses, errors, rel)

    # Tag pushes must never publish.
    cond = str(publish_job.get("if") or "")
    if not re.search(
            r"github\.event_name\s*==\s*['\"]workflow_dispatch['\"]", cond):
        errors.append(
            f"{rel}: publish must require github.event_name == "
            "'workflow_dispatch'")
    if not re.search(
            r"inputs\.approve_publication\s*==\s*['\"]approve['\"]", cond):
        errors.append(
            f"{rel}: publish must require inputs.approve_publication == "
            "'approve'")
    base_inputs = {
        "promote_tag": "v0.9.6",
        "expected_commit": "a" * 40,
        "expected_wheel_sha256": "b" * 64,
        "expected_sdist_sha256": "c" * 64,
        "build_run_id": "12345",
        "approve_publication": "approve",
    }
    contexts = {
        "dispatch_approve": {
            "github": {"event_name": "workflow_dispatch",
                       "ref": "refs/heads/main"},
            "inputs": dict(base_inputs),
        },
        "dispatch_deny": {
            "github": {"event_name": "workflow_dispatch",
                       "ref": "refs/heads/main"},
            "inputs": {**base_inputs, "approve_publication": "deny"},
        },
        "tag_push": {
            "github": {"event_name": "push", "ref": "refs/tags/v0.9.6"},
            # Even if an approval-like input were present, a tag push must
            # still be refused by the event_name condition.
            "inputs": dict(base_inputs),
        },
    }
    expected = {"dispatch_approve": True, "dispatch_deny": False,
                "tag_push": False}
    for name, context in contexts.items():
        try:
            result = evaluate_condition(cond, context)
        except ValueError as exc:
            errors.append(f"{rel}: cannot evaluate publish condition: {exc}")
            break
        if result is not expected[name]:
            errors.append(
                f"{rel}: publish condition must evaluate to "
                f"{str(expected[name]).lower()} for {name} context")

    env = publish_job.get("environment")
    env_name = env.get("name") if isinstance(env, Mapping) else env
    if env_name != "release-publication":
        errors.append(
            f"{rel}: publish must use environment 'release-publication'")
    permissions = publish_job.get("permissions") or {}
    if not isinstance(permissions, Mapping) or \
            permissions.get("id-token") != "write":
        errors.append(
            f"{rel}: publish must request id-token: write for OIDC publishing")

    publish_steps = _job_steps(publish_job)
    publish_run = "\n".join(_step_run(step) for step in publish_steps)
    publish_blob = json.dumps(publish_job, default=str)
    full_blob = json.dumps(data, default=str)

    # Trusted validator code must come from main while notes come from the
    # tagged commit.
    checkout_steps = [
        step for step in publish_steps
        if str(step.get("uses") or "").startswith("actions/checkout@")
    ]
    if not checkout_steps or not any(
            isinstance(step.get("with"), Mapping)
            and step["with"].get("ref") == "main"
            for step in checkout_steps):
        errors.append(
            f"{rel}: publish must checkout the trusted validator from main")

    if "--clobber" in full_blob:
        errors.append(f"{rel}: --clobber is forbidden")
    if "--skip-existing" in all_runs:
        errors.append(f"{rel}: --skip-existing is forbidden")

    # skip-existing must be explicitly false on the PyPI publish action.
    pypi_steps = [
        step for step in publish_steps
        if str(step.get("uses") or "").startswith(
            "pypa/gh-action-pypi-publish@")
    ]
    for step in publish_steps:
        with_block = step.get("with")
        if isinstance(with_block, Mapping) and "skip-existing" in with_block:
            value = with_block.get("skip-existing")
            if value is True or str(value).strip().lower() in (
                    "true", "yes", "1"):
                errors.append(
                    f"{rel}: skip-existing: true is forbidden")
    if pypi_steps:
        for step in pypi_steps:
            with_block = step.get("with")
            if not isinstance(with_block, Mapping):
                errors.append(
                    f"{rel}: PyPI publish step must set skip-existing: false")
                continue
            value = with_block.get("skip-existing")
            if not (value is False or str(value).strip().lower() == "false"):
                errors.append(
                    f"{rel}: PyPI publish step must set skip-existing: false")

    # External owner digest verification.
    for token in (
        "expected_commit", "expected_wheel_sha256",
        "expected_sdist_sha256", "build_run_id",
    ):
        if token not in publish_blob:
            errors.append(
                f"{rel}: publish must verify/use {token}")
    if not re.search(r"hashlib\.sha256|sha256sum", publish_blob):
        errors.append(
            f"{rel}: publish must verify actual artifact SHA-256 digests")
    if not re.search(r"git\s+(?:rev-parse|rev-list)", publish_run):
        errors.append(
            f"{rel}: publish must bind the tag to the expected commit")

    # Trusted validator re-verification and CI-green gate.
    if not re.search(r"evidence_validator\.py\s+manifest\s+verify",
                     publish_run):
        errors.append(
            f"{rel}: publish must run evidence_validator.py manifest verify")
    if "ci.yml" not in publish_run or not (
            "--workflow ci.yml" in publish_run
            or "--workflow=ci.yml" in publish_run):
        errors.append(
            f"{rel}: publish must verify the required ci.yml run")
    for token in ("conclusion", "success", "headSha"):
        if token not in (publish_run + publish_blob):
            errors.append(
                f"{rel}: publish CI gate must check {token}")

    # Release notes must come from the tagged commit, never default-branch
    # working tree CHANGELOG.md.
    if not re.search(
            r"git\s+show\s+[^\n]*\$\{?COMMIT\}?:CHANGELOG\.md",
            publish_run):
        errors.append(
            f"{rel}: release notes must be read from the tagged commit "
            "(`git show \"${COMMIT}:CHANGELOG.md\"`)")

    # Existing published GitHub Releases must fail closed (no overwrite).
    if "gh release upload" in publish_run:
        errors.append(
            f"{rel}: publish must not upload/overwrite existing release "
            "assets")
    if "gh release create" in publish_run:
        if "gh release view" not in publish_run or "exit 1" not in publish_run:
            errors.append(
                f"{rel}: publish must refuse an existing GitHub Release")

    # Explicit provenance run id for artifact download + artifact minimums.
    download_steps = [
        step for step in publish_steps
        if str(step.get("uses") or "").startswith(
            "actions/download-artifact@")
    ]
    if not download_steps:
        errors.append(
            f"{rel}: publish must download the prebuilt bundle with "
            "actions/download-artifact")
    for step in download_steps:
        uses = str(step.get("uses"))
        match = re.search(r"@v(\d+)", uses)
        if match and int(match.group(1)) < 4:
            errors.append(
                f"{rel}: actions/download-artifact must be v4 or newer")
        with_block = step.get("with")
        run_id = with_block.get("run-id") if isinstance(
            with_block, Mapping) else None
        if not isinstance(run_id, str) or "build_run_id" not in run_id:
            errors.append(
                f"{rel}: download-artifact must use explicit build_run_id "
                "provenance")
    upload_steps = [
        step for step in _job_steps(build_job)
        if str(step.get("uses") or "").startswith(
            "actions/upload-artifact@")
    ]
    if not upload_steps:
        errors.append(
            f"{rel}: build must upload the prebuilt bundle with "
            "actions/upload-artifact")
    for step in upload_steps:
        uses = str(step.get("uses"))
        match = re.search(r"@v(\d+)", uses)
        if match and int(match.group(1)) < 4:
            errors.append(
                f"{rel}: actions/upload-artifact must be v4 or newer")

    # Any other job must not publish (tag push safety).
    for job_id, job in jobs.items():
        if job_id == "publish" or not isinstance(job, Mapping):
            continue
        blob = json.dumps(job, default=str)
        if any(token in blob for token in (
                "gh-action-pypi-publish", "twine upload",
                "gh release create", "gh release upload")):
            errors.append(
                f"{rel}: job {job_id!r} contains publishing steps; only the "
                "manual approval-gated publish job may publish")

    # SBOMs must be generated from an isolated venv with the exact wheel.
    if "cyclonedx-py" in all_runs:
        if "python -m venv" not in all_runs or not re.search(
                r"pip install[^\n]*dist/\*\.whl", all_runs):
            errors.append(
                f"{rel}: SBOM generation must use an isolated venv installing "
                "the exact built wheel")
        if re.search(r"(?m)^\s*cyclonedx-py\s+environment", all_runs):
            errors.append(
                f"{rel}: cyclonedx-py must not run against the build-tooling "
                "environment")
        if not re.search(r"venv/bin/cyclonedx-py\s+environment", all_runs):
            errors.append(
                f"{rel}: SBOM generation must invoke cyclonedx-py from the "
                "isolated venv")
    return errors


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
    release_rel = normalize_path(RELEASE_WORKFLOW)
    if release_rel not in parsed:
        if not any(RELEASE_WORKFLOW in msg for msg in errors):
            errors.append(f"{RELEASE_WORKFLOW}: missing or unparsable")
    else:
        validate_release_workflow_data(parsed[release_rel], errors,
                                       rel=release_rel)
    return {
        "ok": not errors,
        "errors": sorted(set(errors)),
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
                "TECHNIQUES.md", "CHANGELOG.md",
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
    scope: str = "local",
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
    all_tests = discover_test_files(base)
    total_tests = len(all_tests)
    selected_count = len(affected)
    selection_share = (selected_count / total_tests) if total_tests else 0.0
    deferred_tests: list[str] = []
    tests_deferred = False
    if (scope == "committed" and selected_count
            and selection_share > COMMITTED_TEST_SELECTION_THRESHOLD):
        tests_deferred = True
        deferred_tests = list(affected)
        affected_serial = []
        affected_parallel = []
    workflow_report = validate_workflows(base)
    browser_report = check_browser_install(base, require=False)
    wheel_report = check_wheels(base, wheel_paths=wheel_paths, dist_dir=dist_dir)
    portability_report = check_portability(base)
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
        + portability_report["errors"]
    )
    selection_log = (
        f"preflight selection: scope={scope} changed={len(changed_norm)} "
        f"tests={selected_count}/{total_tests} "
        f"share={selection_share:.1%} "
        f"threshold={COMMITTED_TEST_SELECTION_THRESHOLD:.0%} "
        f"deferred={len(deferred_tests)}")
    selection = {
        "scope": scope,
        "changed_files": len(changed_norm),
        "selected_tests": selected_count,
        "total_tests": total_tests,
        "share": round(selection_share, 4),
        "threshold": COMMITTED_TEST_SELECTION_THRESHOLD,
        "capped": tests_deferred,
        "deferred_tests": deferred_tests,
        "log": selection_log,
    }
    return {
        "ok": not static_errors,
        "root": normalize_path(base),
        "changed_files": changed_norm,
        "lint_targets": lint_targets,
        "affected_tests": affected,
        "affected_tests_parallel": affected_parallel,
        "affected_tests_serial": affected_serial,
        "deferred_tests": deferred_tests,
        "tests_deferred": tests_deferred,
        "selection": selection,
        "portability": {
            "ok": portability_report["ok"],
            "errors": portability_report["errors"],
            "checked_files": portability_report["checked_files"],
            "rule_counts": portability_report["rule_counts"],
        },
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

    prepush = sub.add_parser(
        "select-prepush",
        help="Print one WP-91105A prepush pass (unit or browser/serial).")
    _add_common_root(prepush)
    prepush.add_argument("--pass", dest="pass_name",
                         choices=("unit", "browser"), required=True)
    prepush.add_argument("--json", action="store_true")

    os_matrix = sub.add_parser(
        "select-os-matrix",
        help="Print the cross-OS targeted test modules (paths, subprocess, packaging, GUI/TUI).")
    _add_common_root(os_matrix)
    os_matrix.add_argument("--json", action="store_true")

    manifest = sub.add_parser("manifest", help="Emit and prove the shard manifest.")
    _add_common_root(manifest)
    manifest.add_argument("--windows-total", type=int, default=3)
    manifest.add_argument("--json", action="store_true")

    validate = sub.add_parser("validate-ci", help="Validate workflows, shards and assets.")
    _add_common_root(validate)
    validate.add_argument("--json", action="store_true")

    portability = sub.add_parser(
        "portability", help="Run WP-9620 AST portability checks over tests.")
    _add_common_root(portability)
    portability.add_argument("--files", nargs="*", default=None,
                             help="specific test files to inspect")
    portability.add_argument("--json", action="store_true")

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
        missing = [
            item for item in files
            if not (root / item.split("::", 1)[0]).is_file()]
        if json_out:
            _print_json({"ok": not missing, "files": files, "missing": missing})
        else:
            if missing:
                print("missing serial-only modules: " + ", ".join(missing),
                      file=sys.stderr)
                return 1
            print(" ".join(files))
        return 1 if missing else 0

    if args.command == "select-prepush":
        root = Path(args.root).resolve()
        try:
            files = select_prepush(
                discover_test_files(root), args.pass_name, root=root)
        except ValueError as exc:
            if json_out:
                _print_json({"ok": False, "error": str(exc)})
            else:
                print(f"error: {exc}", file=sys.stderr)
            return 2
        missing = [
            item for item in files
            if not (root / item.split("::", 1)[0]).is_file()]
        if json_out:
            _print_json({
                "ok": not missing,
                "pass": args.pass_name,
                "files": files,
                "missing": missing,
                "manifest": prepush_manifest(root),
            })
        else:
            if missing:
                print("missing prepush tests: " + ", ".join(missing),
                      file=sys.stderr)
                return 1
            print(" ".join(files))
        return 1 if missing else 0

    if args.command == "select-os-matrix":
        root = Path(args.root).resolve()
        files = os_matrix_tests(root)
        missing = [item for item in files if not (root / item).is_file()]
        if json_out:
            _print_json({
                "ok": not missing,
                "files": files,
                "missing": missing,
                "count": len(files),
            })
        else:
            if missing:
                print("missing os_matrix modules: " + ", ".join(missing),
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
        prepush = prepush_manifest(args.root)
        wheel_report = validate_wheel_manifest(args.root)
        browser_report = check_browser_install(args.root, require=False)
        portability_report = check_portability(args.root)
        errors = sorted(set(
            report["errors"] + manifest["errors"] + prepush["errors"]
            + wheel_report["errors"] + browser_report.get("errors", [])
            + portability_report["errors"]))
        payload = {
            "ok": not errors,
            "errors": errors,
            "workflows": report,
            "shard_manifest": manifest,
            "prepush_manifest": prepush,
            "wheel": wheel_report,
            "browser": browser_report,
            "portability": portability_report,
        }
        if json_out:
            _print_json(payload)
        else:
            print(f"validate-ci: {'PASS' if not errors else 'FAIL'}")
            for err in errors:
                print(f"  - {err}")
        return 0 if not errors else 1

    if args.command == "portability":
        report = check_portability(args.root, paths=args.files)
        if json_out:
            _print_json(report)
        else:
            print(f"portability: {'PASS' if report['ok'] else 'FAIL'} "
                  f"(checked={report['checked_files']} "
                  f"findings={len(report['findings'])})")
            for err in report["errors"]:
                print(f"  - {err}")
        return 0 if report["ok"] else 1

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
            root, changed, wheel_paths=args.wheel, dist_dir=args.dist,
            scope=args.scope)
        if args.dry_run or args.plan_only:
            if json_out:
                _print_json(plan)
            else:
                print(
                    f"preflight plan: changed={len(plan['changed_files'])} "
                    f"lint={len(plan['lint_targets'])} "
                    f"tests={len(plan['affected_tests'])} "
                    f"errors={len(plan['errors'])}")
                print(plan["selection"]["log"])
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
            print(plan["selection"]["log"])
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
