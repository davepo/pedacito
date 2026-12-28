"""WP-9906 Slice 8B: ultra-fast local sensor auto-detection, 5s-async
live-tail steering surfaces (GUI/TUI) and the i18n language-reset guard.

Everything here is strictly LOCAL: sensor detection resolves real binaries
through ``shutil.which`` / venv helpers and never invokes ``npx``, never
probes the network and never downloads anything (proved by the
``proc.run``-must-stay-silent assertions below).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import diagnostics, workspace
from pedacito.config import Config


def _conftest_module():
    """Load ``tests/conftest.py`` even though ``tests`` is not a package."""
    spec = importlib.util.spec_from_file_location(
        "_slice8b_conftest",
        Path(__file__).with_name("conftest.py"))
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# ===========================================================================
# 1. Sensor auto-detection (diagnostics.detect / run / detected_sensors)
# ===========================================================================

def test_detect_wires_local_ty_as_a_zero_config_check(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    monkeypatch.setattr(diagnostics.shutil, "which",
                        lambda name: "/usr/bin/" + name
                        if name in ("ruff", "ty") else "")
    checks = diagnostics.detect(tmp_path, ["a.py"])
    ty = next(c for c in checks if c.label == "ty")
    assert ty.argv == ["ty", "check", "a.py"]
    # the configured-only type checkers stay absent without project config
    assert not any(c.label in ("mypy", "pyright") for c in checks)


def test_detect_without_ty_binary_is_unchanged(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    monkeypatch.setattr(diagnostics.shutil, "which",
                        lambda name: "/usr/bin/ruff" if name == "ruff" else "")
    labels = [c.label for c in diagnostics.detect(tmp_path, ["a.py"])]
    assert labels == ["ruff"]


def test_detect_prefers_local_tsgo_over_npx_tsc(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"name": "x"}', encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(diagnostics.shutil, "which",
                        lambda name: "/usr/bin/tsgo" if name == "tsgo" else "")
    checks = diagnostics.detect(tmp_path, [])
    assert [(c.label, c.argv) for c in checks] == \
        [("tsgo", ["tsgo", "--noEmit"])]
    # zero downloads: no npx anywhere in the wired argv
    assert not any("npx" in str(a) for c in checks for a in c.argv)


def test_detect_falls_back_to_npx_tsc_without_tsgo(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"name": "x"}', encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(diagnostics.shutil, "which",
                        lambda name: "/usr/bin/npx" if name == "npx" else "")
    checks = diagnostics.detect(tmp_path, [])
    assert [(c.label, c.argv) for c in checks] == \
        [("tsc", ["npx", "--no-install", "tsc", "--noEmit"])]


def test_run_executes_local_tsgo_directly(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"name": "x"}', encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(diagnostics.shutil, "which",
                        lambda name: "/usr/bin/tsgo" if name == "tsgo" else "")
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return 0, "", "", 0.1

    monkeypatch.setattr(diagnostics.proc, "run", fake_run)
    ok, report = diagnostics.run(tmp_path, Config(), [])
    assert ok
    assert calls == [["tsgo", "--noEmit"]]
    assert "CHECK tsgo: PASS" in report


def test_detected_sensors_structured_zero_download(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.shutil, "which",
                        lambda name: "/usr/bin/ty" if name == "ty" else "")
    executed: list[list[str]] = []
    monkeypatch.setattr(diagnostics.proc, "run",
                        lambda argv, **kw: executed.append(list(argv))
                        or (0, "", "", 0.0))
    sensors = diagnostics.detected_sensors(tmp_path)
    assert executed == []          # detection resolves, never executes
    by = {s["name"]: s for s in sensors}
    assert {"ty", "ruff", "mypy", "pyright", "tsgo", "tsc"} <= set(by)
    assert by["ty"]["available"] is True
    assert by["ty"]["path"].replace("\\", "/") == "/usr/bin/ty"
    assert by["ty"]["kind"] == "type_checker"
    assert by["ty"]["activation"] == "zero-config"
    assert by["ty"]["source"] == "local"
    assert by["ruff"]["available"] is False and by["ruff"]["path"] == ""
    assert by["mypy"]["activation"] == "configured-only"
    assert by["pyright"]["activation"] == "configured-only"
    for s in sensors:
        assert s["downloads"] == 0 and s["network_calls"] == 0


def test_missing_lang_tools_skips_tsc_when_tsgo_is_local(tmp_path,
                                                         monkeypatch):
    from pedacito import lang_gates
    monkeypatch.setattr(lang_gates, "_resolve_cmd",
                        lambda *a, **k: None)
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(diagnostics.shutil, "which",
                        lambda name: "/usr/bin/tsgo" if name == "tsgo" else "")
    # tsgo supersedes the structured tsc gate: it must never be reported
    # missing while the alias is installed.
    assert diagnostics._missing_lang_tools(tmp_path, ["a.ts"]) == ["eslint"]
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "")
    assert "tsc" in diagnostics._missing_lang_tools(tmp_path, ["a.ts"])


def test_no_detected_checker_message_lists_the_new_sensors(tmp_path,
                                                           monkeypatch):
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "")
    ok, report = diagnostics.run(tmp_path, Config())
    assert ok
    assert "No linter/type checker detected" in report
    assert "ty" in report and "tsgo" in report


# ===========================================================================
# 2. Workspace fast local sensor detection (project open)
# ===========================================================================

def test_workspace_detects_tsgo_and_pyright_from_local_bins(tmp_path,
                                                            monkeypatch):
    node_bin = tmp_path / "node_modules" / ".bin"
    node_bin.mkdir(parents=True)
    (node_bin / "tsgo").write_text("#!/bin/sh\n", encoding="utf-8")
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "pyright").write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: None)
    checks = workspace._detect_project_checks(tmp_path)
    by = {c["name"]: c for c in checks}
    assert by["tsgo"]["command"] == "tsgo --noEmit"
    assert by["tsgo"]["kind"] == "type_checker"
    assert by["tsgo"]["path"].endswith("tsgo")
    assert by["pyright"]["command"] == "pyright ."
    assert all(c["source"] == "local" and c["available"] for c in checks)
    # a bare PATH tsc is still refused (npx --no-install guard, unchanged)
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr("shutil.which",
                        lambda name: "/usr/bin/tsc" if name == "tsc" else None)
    assert workspace._detect_project_checks(empty) == []


def test_detect_project_environment_reports_sensors(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(workspace, "_detect_local_inference_servers",
                        lambda *a, **k: [])
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "ruff").write_text("#!/bin/sh\n", encoding="utf-8")
    node_bin = tmp_path / "node_modules" / ".bin"
    node_bin.mkdir(parents=True)
    (node_bin / "tsgo").write_text("#!/bin/sh\n", encoding="utf-8")
    det = workspace.detect_project_environment(tmp_path)
    assert det["linter"] == "ruff check ."
    assert any(c["name"] == "tsgo" and c["kind"] == "type_checker"
               for c in det["type_checkers"])
    assert det["network_calls"] == 0 and det["downloads"] == 0


# ===========================================================================
# 3. i18n language-reset guard (tests/conftest.py autouse fixture)
# ===========================================================================

def test_i18n_autouse_fixture_resets_leaks_and_restores_previous():
    i18n = pytest.importorskip("pedacito.i18n")
    fixture = _conftest_module()._isolate_i18n_language
    # pytest forbids calling fixtures directly; the raw generator behind the
    # decorator is exercised so the exact setup/teardown contract is proven.
    raw = getattr(fixture, "__wrapped__", None)
    assert raw is not None, "pytest fixture lost its __wrapped__"
    i18n.set_current_lang("es")
    gen = raw()
    next(gen)                            # setup
    # a leaked language from a previous (crashed) test is reset to the default
    assert i18n.get_current_lang() == i18n.DEFAULT_LANGUAGE
    i18n.set_current_lang("ja")          # the test body switches language
    gen.close()                          # teardown
    # the pre-test language is restored afterwards
    assert i18n.get_current_lang() == "es"
    i18n.set_current_lang(i18n.DEFAULT_LANGUAGE)   # leave the process clean


def test_i18n_autouse_fixture_restores_a_stubbed_catalog_cache():
    i18n = pytest.importorskip("pedacito.i18n")
    fixture = _conftest_module()._isolate_i18n_language
    raw = getattr(fixture, "__wrapped__", None)
    assert raw is not None
    i18n.load_catalog("en")              # the real catalog is cached first
    gen = raw()
    next(gen)
    try:
        # A stub key present in NO shipped catalog (WP-9906 added real
        # gui.runner.backgrounded keys, so the probe must not collide).
        i18n._catalogs["en"] = {"wp9906.slice8b.stub": "STUBBED"}
        assert i18n.t("wp9906.slice8b.stub") == "STUBBED"
    finally:
        gen.close()
    # the mutated catalog never leaks into later tests in the same worker
    assert "wp9906.slice8b.stub" not in i18n._catalogs["en"]
    assert i18n._catalogs["en"], "the real en catalog is still cached"


# ===========================================================================
# 4. 5s async backgrounding: TUI surfacing (defensive field consumption)
# ===========================================================================

commands = pytest.importorskip("pedacito.tui.commands")


class _FakeTui:
    """Just the surface `_run_command` / `_procs` / notices need."""

    def __init__(self, root):
        self.root = root
        self.lines: list[tuple[str, str]] = []
        self._cancel_event = None
        self._dirty = False
        self.redrawn = 0

    def _append(self, text, kind="system"):
        self.lines.append((kind, str(text)))

    def _redraw(self, force=False):
        self.redrawn += 1

    def _dispatch_task(self, work, on_done):
        holder = {"result": work()}
        on_done(holder)


def _texts(fake):
    return [t for _, t in fake.lines]


_FakeTui._backgrounded_run_notice = \
    commands.CommandsMixin._backgrounded_run_notice


def test_backgrounded_job_defensive_shapes():
    f = commands._backgrounded_job
    assert f(None) is None
    assert f({}) is None
    assert f({"ok": True, "stdout": "x"}) is None
    job = f({"backgrounded": True, "job_id": "j-1", "status": "running",
             "tail": "line1\nline2", "threshold_ms": 5000})
    assert job == {"job_id": "j-1", "name": "j-1", "status": "running",
                   "tail": "line1\nline2", "threshold_ms": 5000.0}
    # async_job object spellings (id / job_id / task_id), with or without a
    # top-level flag
    assert f({"async_job": {"id": "j2"}})["job_id"] == "j2"
    assert f({"async_job": {"job_id": "j3"}})["job_id"] == "j3"
    assert f({"auto_backgrounded": True}) is not None
    assert f({"background_name": "sleep-10"})["name"] == "sleep-10"
    assert f({"task_id": "t9"})["job_id"] == "t9"
    # non-background results with unrelated ids are not misread as jobs
    assert f({"id": "run-1", "ok": True}) is None


def test_run_command_surfaces_auto_backgrounded_result(tmp_path, monkeypatch):
    from pedacito import runner as runner_mod
    fake = _FakeTui(tmp_path)
    monkeypatch.setattr(runner_mod, "run_project_command",
                        lambda root, cmd: {"backgrounded": True,
                                           "job_id": "sleep-1",
                                           "threshold_ms": 5000,
                                           "tail": "warming up"})
    commands.CommandsMixin._run_command(fake, "sleep 10")
    texts = _texts(fake)
    assert any("auto-backgrounded" in t and "sleep-1" in t for t in texts)
    assert any("/procs follow sleep-1" in t for t in texts)
    assert any("/procs stop sleep-1" in t for t in texts)
    assert "warming up" in texts          # initial live-tail surfaced
    # a plain result still renders the normal exit report (behavior preserved)
    monkeypatch.setattr(runner_mod, "run_project_command",
                        lambda root, cmd: {"ok": True, "stdout": "done",
                                           "exit_code": 0,
                                           "duration_ms": 12, "command": "x"})
    fake2 = _FakeTui(tmp_path)
    commands.CommandsMixin._run_command(fake2, "echo hi")
    assert any("run: ok" in t for t in _texts(fake2))
    assert not any("auto-backgrounded" in t for t in _texts(fake2))


def test_follow_background_log_polls_until_exit(tmp_path):
    calls = {"n": 0}

    def list_procs(root):
        calls["n"] += 1
        running = calls["n"] < 3
        return [{"name": "j", "status": "running" if running else "done"}]

    def logs(root, name, tail=4000):
        return "tail text"

    out = commands._follow_background_log(
        tmp_path, "j", max_seconds=10, poll=0.01,
        list_procs=list_procs, logs=logs)
    assert out == "tail text"
    assert calls["n"] >= 2          # it polled until the task stopped running

    stopped = commands._follow_background_log(
        tmp_path, "j", max_seconds=10, poll=0.01,
        should_stop=lambda: True, list_procs=list_procs, logs=logs)
    assert stopped == "tail text"   # Esc/Ctrl+C still reports the tail


def test_procs_follow_reports_bounded_live_tail(tmp_path, monkeypatch):
    fake = _FakeTui(tmp_path)
    monkeypatch.setattr(commands, "_follow_background_log",
                        lambda root, name, **kw: "out line")
    commands.CommandsMixin._procs(fake, "follow sleep-1")
    texts = _texts(fake)
    assert any(t.startswith("following sleep-1") for t in texts)
    assert texts[-1] == "out line"


def test_procs_usage_lists_follow(tmp_path):
    fake = _FakeTui(tmp_path)
    commands.CommandsMixin._procs(fake, "bogus")
    assert any("follow" in t for t in _texts(fake))
