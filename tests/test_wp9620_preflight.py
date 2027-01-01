"""WP-9620: preflight AST portability checks, serial perf selection and
release-merge preflight capping.

Paired broken/fixed fixtures replay the four v0.9.5 Windows controls from
a470de5 (native --isolated/os.fork, parametrization shadowing an autouse
reset, raw str(Path) assertions against POSIX-serialized output and empty-root
assumptions with APPDATA/LOCALAPPDATA fixtures).
"""
from __future__ import annotations

import itertools
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import ci_preflight  # noqa: E402
from tests.helpers import wp9620_budgets as budgets  # noqa: E402

_real_check_portability = ci_preflight.check_portability


_FIXTURE_SEQ = itertools.count()


def _write_fixture(tmp_path: Path, source: str, name: str = "test_fixture.py") -> Path:
    root = tmp_path / f"case_{next(_FIXTURE_SEQ)}"
    path = root / "tests" / name
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    return root


def _rules(root: Path, name: str = "test_fixture.py") -> set[str]:
    report = ci_preflight.check_portability(
        root, paths=[f"tests/{name}"])
    return {finding["rule"] for finding in report["findings"]}


# ---------------------------------------------------------------------------
# 1. Zero false positives on the existing suite + paired broken/fixed fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def _repo_portability_report():
    """Run the full repo AST portability sweep once per module."""
    return ci_preflight.check_portability(REPO)


def test_existing_suite_has_zero_portability_false_positives(
        _repo_portability_report):
    report = _repo_portability_report
    assert report["ok"], report["errors"][:20]
    assert report["findings"] == []
    assert report["checked_files"] >= 600


def test_repair_added_tests_avoid_raw_path_assertions():
    """Regression: repair-added regression tests must stay portable under the
    raw-path-assertion rule (use .as_posix(), never raw str(Path) in asserts)."""
    paths = ["tests/test_campaign.py", "tests/test_daemon_sessions.py"]
    report = ci_preflight.check_portability(REPO, paths=paths)
    assert report["ok"], report["errors"]
    assert report["findings"] == []


def test_paired_capability_guard_fixtures(tmp_path):
    broken = _write_fixture(
        tmp_path,
        "from pedacito import isolation\n"
        "def test_iso(tmp_path):\n"
        "    iso = isolation.create_isolated_environment(\n"
        "        project_roots=[tmp_path], env={})\n"
        "    assert iso\n",
    )
    assert "missing-capability-guard" in _rules(broken)
    fixed = _write_fixture(
        tmp_path,
        "import pytest\n"
        "from pedacito import isolation\n"
        "def test_iso(tmp_path):\n"
        "    if not any(c.supports(isolation.MODE_ISOLATED)\n"
        "               for c in isolation.available_backends().values()):\n"
        "        pytest.skip('no native --isolated backend')\n"
        "    iso = isolation.create_isolated_environment(\n"
        "        project_roots=[tmp_path], env={})\n"
        "    assert iso\n"
        "def test_broker():\n"
        "    if not hasattr(__import__('os'), 'fork'):\n"
        "        pytest.skip('needs fork')\n"
        "    broker = isolation._OwnerBroker(())\n"
        "    assert broker is not None\n",
    )
    assert "missing-capability-guard" not in _rules(fixed)

    fork_broken = _write_fixture(
        tmp_path,
        "from pedacito import isolation\n"
        "def test_broker():\n"
        "    broker = isolation._OwnerBroker(())\n"
        "    assert broker is not None\n",
    )
    assert "missing-capability-guard" in _rules(fork_broken)


def test_paired_posix_mode_guard_fixture(tmp_path):
    broken = _write_fixture(
        tmp_path,
        "import os, stat\n"
        "def test_mode(tmp_path):\n"
        "    p = tmp_path / 'config.toml'\n"
        "    p.write_text('x', encoding='utf-8')\n"
        "    assert stat.S_IMODE(p.stat().st_mode) == 0o600\n",
    )
    assert "missing-capability-guard" in _rules(broken)
    fixed = _write_fixture(
        tmp_path,
        "import os, stat\n"
        "def test_mode(tmp_path):\n"
        "    p = tmp_path / 'config.toml'\n"
        "    p.write_text('x', encoding='utf-8')\n"
        "    if os.name != 'nt':\n"
        "        assert stat.S_IMODE(p.stat().st_mode) == 0o600\n",
    )
    assert "missing-capability-guard" not in _rules(fixed)


def test_paired_parametrize_shadows_autouse_fixture(tmp_path):
    broken = _write_fixture(
        tmp_path,
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def isolated(monkeypatch):\n"
        "    monkeypatch.setenv('X', '1')\n"
        "@pytest.mark.parametrize('isolated,expected', [(True, 'on')])\n"
        "def test_modes(isolated, expected):\n"
        "    assert isolated is True\n",
    )
    assert "parametrize-shadows-autouse" in _rules(broken)
    fixed = _write_fixture(
        tmp_path,
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def _isolate(monkeypatch):\n"
        "    monkeypatch.setenv('X', '1')\n"
        "@pytest.mark.parametrize('isolated,expected', [(True, 'on')])\n"
        "def test_modes(isolated, expected):\n"
        "    assert isolated is True\n",
    )
    assert "parametrize-shadows-autouse" not in _rules(fixed)


def test_paired_raw_and_shell_quoted_path_assertions(tmp_path):
    broken = _write_fixture(
        tmp_path,
        "import shlex\n"
        "def test_report(tmp_path):\n"
        "    config = tmp_path / 'user.toml'\n"
        "    report = 'saved ' + config.as_posix()\n"
        "    recovery = f'--config {shlex.quote(config.as_posix())}'\n"
        "    assert str(config) in report\n"
        "    assert f'--config {shlex.quote(str(config))}' in recovery\n",
    )
    assert "raw-path-assertion" in _rules(broken)
    fixed = _write_fixture(
        tmp_path,
        "import shlex\n"
        "def test_report(tmp_path):\n"
        "    config = tmp_path / 'user.toml'\n"
        "    report = 'saved ' + config.as_posix()\n"
        "    recovery = f'--config {shlex.quote(config.as_posix())}'\n"
        "    assert config.as_posix() in report\n"
        "    assert f'--config {shlex.quote(config.as_posix())}' in recovery\n",
    )
    assert "raw-path-assertion" not in _rules(fixed)


def test_paired_empty_root_assumption_fixture(tmp_path):
    broken = _write_fixture(
        tmp_path,
        "from pedacito import modelcard\n"
        "def test_bounded():\n"
        "    card_dir = modelcard._path().parent\n"
        "    assert not card_dir.exists() or not list(card_dir.glob('*'))\n",
    )
    assert "empty-root-assumption" in _rules(broken)
    fixed = _write_fixture(
        tmp_path,
        "from pedacito import modelcard\n"
        "def test_bounded():\n"
        "    card_path = modelcard._path()\n"
        "    card_dir = card_path.parent\n"
        "    before = set(card_dir.rglob('*')) if card_dir.exists() else set()\n"
        "    assert not card_path.exists()\n"
        "    after = set(card_dir.rglob('*')) if card_dir.exists() else set()\n"
        "    assert after == before\n",
    )
    assert "empty-root-assumption" not in _rules(fixed)


def test_actual_v095_windows_controls_are_caught_and_fixed_copies_clean(tmp_path):
    """Replay the historical a470de5^ versions in a controlled repo copy."""
    try:
        parent = subprocess.check_output(
            ["git", "rev-parse", "a470de5^"], cwd=str(REPO), text=True,
            encoding="utf-8", errors="replace",
            stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git history unavailable")
    expected = {
        "tests/test_isolation.py": "missing-capability-guard",
        "tests/test_instance_ui.py": "parametrize-shadows-autouse",
        "tests/test_wp9502_setup_recovery.py": "raw-path-assertion",
        "tests/test_wp9503_slice03a.py": "empty-root-assumption",
    }
    root = tmp_path / "historical"
    for rel, rule in expected.items():
        text = subprocess.check_output(
            ["git", "show", f"{parent}:{rel}"], cwd=str(REPO), text=True,
            encoding="utf-8", errors="replace")
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        report = ci_preflight.check_portability(root, paths=[rel])
        assert rule in {f["rule"] for f in report["findings"]}, (rel, report)
    fixed = ci_preflight.check_portability(REPO, paths=list(expected))
    assert fixed["ok"], fixed["errors"]


def test_parametrize_named_skip_does_not_bypass_capability_guard(tmp_path):
    broken = _write_fixture(
        tmp_path,
        "import pytest\n"
        "from pedacito import isolation\n"
        "@pytest.mark.parametrize('skip_cache', [True])\n"
        "def test_iso(tmp_path, skip_cache):\n"
        "    iso = isolation.create_isolated_environment(\n"
        "        project_roots=[tmp_path], env={})\n"
        "    assert iso\n",
    )
    assert "missing-capability-guard" in _rules(broken)
    skipped = _write_fixture(
        tmp_path,
        "import pytest\n"
        "from pedacito import isolation\n"
        "@pytest.mark.skipif(not hasattr(__import__('os'), 'fork'),\n"
        "                    reason='needs fork')\n"
        "def test_broker():\n"
        "    broker = isolation._OwnerBroker(())\n"
        "    assert broker is not None\n",
    )
    assert "missing-capability-guard" not in _rules(skipped)


def test_module_pytestmark_skip_guards_capability_call(tmp_path):
    root = _write_fixture(
        tmp_path,
        "import pytest\n"
        "from pedacito import isolation\n"
        "pytestmark = pytest.mark.skipif(\n"
        "    not hasattr(__import__('os'), 'fork'), reason='needs fork')\n"
        "def test_broker():\n"
        "    broker = isolation._OwnerBroker(())\n"
        "    assert broker is not None\n",
    )
    assert "missing-capability-guard" not in _rules(root)


def test_class_scoped_autouse_fixture_shadowing(tmp_path):
    broken = _write_fixture(
        tmp_path,
        "import pytest\n"
        "class TestGroup:\n"
        "    @pytest.fixture(autouse=True)\n"
        "    def reset(self):\n"
        "        yield\n"
        "    @pytest.mark.parametrize('reset', [1, 2])\n"
        "    def test_case(self, reset):\n"
        "        assert reset\n",
    )
    assert "parametrize-shadows-autouse" in _rules(broken)
    fixed = _write_fixture(
        tmp_path,
        "import pytest\n"
        "class TestGroup:\n"
        "    @pytest.fixture(autouse=True)\n"
        "    def _reset(self):\n"
        "        yield\n"
        "    @pytest.mark.parametrize('reset', [1, 2])\n"
        "    def test_case(self, reset):\n"
        "        assert reset\n",
    )
    assert "parametrize-shadows-autouse" not in _rules(fixed)


def test_empty_root_negated_exists_alone_is_caught(tmp_path):
    broken = _write_fixture(
        tmp_path,
        "from pedacito import modelcard\n"
        "def test_bounded():\n"
        "    card_dir = modelcard._path().parent\n"
        "    assert not card_dir.exists()\n",
    )
    assert "empty-root-assumption" in _rules(broken)
    fixed = _write_fixture(
        tmp_path,
        "from pedacito import modelcard\n"
        "def test_bounded():\n"
        "    card_path = modelcard._path()\n"
        "    assert not card_path.exists()\n"
        "    card_dir = card_path.parent\n"
        "    before = set(card_dir.rglob('*')) if card_dir.exists() else set()\n"
        "    after = set(card_dir.rglob('*')) if card_dir.exists() else set()\n"
        "    assert after == before\n",
    )
    assert "empty-root-assumption" not in _rules(fixed)


# ---------------------------------------------------------------------------
# 2. Serial performance selection / wall-clock gates
# ---------------------------------------------------------------------------

def test_serial_perf_modules_are_selected_once_outside_xdist_shards():
    manifest = ci_preflight.shard_manifest(REPO)
    assert manifest["ok"], manifest["errors"]
    for module in budgets.SERIAL_PERF_MODULES:
        assert module in ci_preflight.SERIAL_ONLY_TESTS
        assert module in manifest["serial_present"]
        assert module not in manifest["single"]
        for files in manifest["windows"].values():
            assert module not in files
    for node in budgets.SERIAL_PERF_NODES:
        assert node in ci_preflight.serial_only_tests(REPO)
        assert node in ci_preflight.SERIAL_ONLY_NODES
    flattened = [item for files in manifest["windows"].values()
                 for item in files]
    assert len(flattened) == len(set(flattened))
    assert set(flattened) == set(manifest["single"])

    workflow = ci_preflight.load_workflow(REPO / ci_preflight.CI_WORKFLOW)
    test_job = workflow["jobs"]["test"]
    matrix = ((test_job.get("strategy") or {}).get("matrix") or {})
    combos = ci_preflight._matrix_combinations(matrix)
    serial_steps = [
        step for step in ci_preflight._job_steps(test_job)
        if "select-serial" in ci_preflight._step_run(step)
        and "scripts/ci_preflight.py" in ci_preflight._step_run(step)
    ]
    assert len(serial_steps) == 1
    run = ci_preflight._step_run(serial_steps[0])
    assert "-n 0" in run and "python -m pytest" in run
    assert "select-shard" not in run
    all_runs = "\n".join(ci_preflight._step_run(step)
                          for step in ci_preflight._job_steps(test_job))
    for node in budgets.SERIAL_PERF_NODES:
        assert f"--deselect {node}" in all_runs
    counts: dict[str, int] = {}
    for combo in combos:
        if ci_preflight.evaluate_condition(serial_steps[0].get("if"),
                                           {"matrix": combo}):
            os_name = str(combo.get("os"))
            counts[os_name] = counts.get(os_name, 0) + 1
            # Never inside a multi-shard Windows job that runs xdist shards
            # concurrently with the same serial selection.
            if str(combo.get("os")) == "windows-latest":
                assert int(combo.get("shard", 0)) == 1
    assert counts == {
        "ubuntu-latest": 1,
        "windows-latest": 1,
        "macos-15": 1,
    }


def test_explicit_linux_windows_macos_intel_budget_table():
    for gate, metrics in budgets.BUDGETS.items():
        for metric, values in metrics.items():
            assert {"linux", "windows", "macos-intel"} <= set(values), (gate, metric)
            assert values["windows"] >= values["linux"]
            assert values["macos-intel"] >= values["linux"]
    assert budgets.budget_ms(
        "wp9102_state_p95", "api_state_p95_ms", "windows") == 100.0
    assert budgets.budget_ms(
        "wp9101_scale_bench", "full_save_ms", "macos-intel") == 20000.0
    assert budgets.budget_ms(
        "wp9311_index_links", "incremental_reindex_ms", "linux") == 500.0
    assert set(budgets.JUSTIFICATION) >= {"windows", "macos-intel", "linux"}
    # The serial gates live in CI once per OS config with -n 0.
    report = ci_preflight.validate_workflows(REPO)
    assert report["ok"], report["errors"]


# ---------------------------------------------------------------------------
# 3. Release-merge committed-scope cap
# ---------------------------------------------------------------------------

def _merge_changed_files() -> list[str]:
    try:
        text = subprocess.check_output(
            ["git", "diff", "--name-only", "6f707d0^1", "6f707d0"],
            cwd=str(REPO), text=True, encoding="utf-8", errors="replace",
            stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        # Shallow CI clones (fetch-depth: 1) lack the merge parent. Fall back
        # to the real discoverable test paths (>50% of the suite) so the cap
        # still triggers against the actual repository tree without inventing
        # nonexistent paths.
        return sorted(ci_preflight.discover_test_files(REPO))
    changed = [line for line in text.splitlines() if line.strip()]
    # The replayed merge predates the public-tree cleanup that moved
    # development-only files (e.g. RELEASE.md) out of the tree, so some
    # replayed paths no longer resolve on disk. Keep only paths present in
    # the current tree so the cap replays real, resolvable files; if nothing
    # survives, fall back to discovery (never hand the planner dead paths).
    existing = [rel for rel in changed if (REPO / rel).is_file()]
    return existing or sorted(ci_preflight.discover_test_files(REPO))


def test_137_file_merge_replay_caps_tests_and_keeps_static_checks(
        monkeypatch, _repo_portability_report):
    monkeypatch.setattr(
        ci_preflight, "check_browser_install",
        lambda *a, **k: {"ok": True, "errors": [], "skipped": True},
    )
    monkeypatch.setattr(
        ci_preflight, "check_portability",
        lambda root=REPO, paths=None: (
            _repo_portability_report if paths is None and Path(root).resolve() == REPO.resolve()
            else _real_check_portability(root, paths=paths)),
    )
    changed = _merge_changed_files()
    assert changed
    assert all((REPO / rel).is_file() for rel in changed)
    plan = ci_preflight.build_preflight_plan(
        REPO, changed, scope="committed")
    assert plan["ok"], plan["errors"][:10]
    assert plan["tests_deferred"] is True
    assert plan["selection"]["capped"] is True
    assert plan["selection"]["changed_files"] == len(changed)
    assert plan["selection"]["selected_tests"] > (
        plan["selection"]["total_tests"]
        * ci_preflight.COMMITTED_TEST_SELECTION_THRESHOLD)
    assert plan["deferred_tests"] == plan["affected_tests"]
    assert plan["affected_tests_parallel"] == []
    assert plan["affected_tests_serial"] == []
    names = {cmd["name"] for cmd in plan["commands"]}
    assert "lint" in names
    assert "affected-tests" not in names
    assert "affected-tests-serial" not in names
    assert plan["workflows"]["ok"] is True
    assert plan["portability"]["ok"] is True
    assert "deferred=" in plan["selection"]["log"]
    # Full matrix coverage remains complete/disjoint/overlap-free.
    manifest = ci_preflight.shard_manifest(REPO)
    flattened = [item for files in manifest["windows"].values()
                 for item in files]
    assert manifest["ok"]
    assert len(flattened) == len(set(flattened))
    assert set(flattened) | set(manifest["serial_present"]) == set(
        ci_preflight.discover_test_files(REPO))


def test_small_committed_diff_stays_targeted(
        monkeypatch, _repo_portability_report):
    monkeypatch.setattr(
        ci_preflight, "check_browser_install",
        lambda *a, **k: {"ok": True, "errors": [], "skipped": True},
    )
    monkeypatch.setattr(
        ci_preflight, "check_portability",
        lambda root=REPO, paths=None: (
            _repo_portability_report if paths is None and Path(root).resolve() == REPO.resolve()
            else _real_check_portability(root, paths=paths)),
    )
    plan = ci_preflight.build_preflight_plan(
        REPO, ["pedacito/testsel.py", "tests/test_testsel.py"],
        scope="committed")
    assert plan["ok"], plan["errors"]
    assert plan["tests_deferred"] is False
    assert plan["selection"]["capped"] is False
    assert plan["deferred_tests"] == []
    names = {cmd["name"] for cmd in plan["commands"]}
    assert "lint" in names and "affected-tests" in names
    assert "tests/test_testsel.py" in plan["affected_tests"]


def test_merge_changed_files_shallow_fallback_caps_selection(
        monkeypatch, _repo_portability_report):
    def no_git(*args, **kwargs):
        raise subprocess.CalledProcessError(128, "git")

    monkeypatch.setattr(subprocess, "check_output", no_git)
    monkeypatch.setattr(
        ci_preflight, "check_browser_install",
        lambda *a, **k: {"ok": True, "errors": [], "skipped": True},
    )
    monkeypatch.setattr(
        ci_preflight, "check_portability",
        lambda root=REPO, paths=None: (
            _repo_portability_report if paths is None and Path(root).resolve() == REPO.resolve()
            else _real_check_portability(root, paths=paths)),
    )
    all_tests = ci_preflight.discover_test_files(REPO)
    changed = _merge_changed_files()
    assert len(changed) > len(all_tests) / 2
    assert set(changed) <= set(all_tests)
    assert all((REPO / rel).is_file() for rel in changed)
    plan = ci_preflight.build_preflight_plan(
        REPO, changed, scope="committed")
    assert plan["ok"], plan["errors"][:10]
    assert plan["selection"]["capped"] is True
    assert plan["tests_deferred"] is True
    assert plan["deferred_tests"] == plan["affected_tests"]
    assert plan["affected_tests_parallel"] == []
    assert plan["affected_tests_serial"] == []


def test_cli_portability_and_committed_preflight_logs_selection(
        tmp_path, monkeypatch, capsys, _repo_portability_report):
    broken = _write_fixture(
        tmp_path,
        "def test_iso():\n"
        "    import os\n"
        "    os.fork()\n",
    )
    rc = ci_preflight.main([
        "portability", "--root", str(broken), "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert any(f["rule"] == "missing-capability-guard"
               for f in payload["findings"])

    monkeypatch.setattr(
        ci_preflight, "check_browser_install",
        lambda *a, **k: {"ok": True, "errors": [], "skipped": True},
    )
    monkeypatch.setattr(
        ci_preflight, "check_portability",
        lambda root=REPO, paths=None: (
            _repo_portability_report if paths is None and Path(root).resolve() == REPO.resolve()
            else _real_check_portability(root, paths=paths)),
    )
    changed = _merge_changed_files()
    rc = ci_preflight.main([
        "preflight", "--root", str(REPO), "--scope", "committed",
        "--files", *changed, "--dry-run", "--json"])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["selection"]["capped"] is True
    assert plan["selection"]["log"].startswith("preflight selection:")
