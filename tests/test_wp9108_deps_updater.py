"""Isolated packaging, updater, and GUI restart tests for WP-9108 (8C)."""

from __future__ import annotations

import importlib
import io
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedacito import deps, update
from pedacito.cli import cmd_tools
from pedacito.gui.routes import jobs as gui_jobs


def test_separate_venv_not_misclassified_as_pipx(monkeypatch, tmp_path):
    """W094: An active venv must NOT be classified as pipx merely because
    pedacito is also installed globally via pipx."""
    fake_pkg = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "pedacito"
    fake_pkg.mkdir(parents=True)
    monkeypatch.setattr(update, "_package_dirs", lambda: [fake_pkg])
    monkeypatch.setattr(update, "_editable_finder_active", lambda: False)
    monkeypatch.setattr(update, "_pyvenv_cfg_mentions_pipx", lambda: False)
    monkeypatch.setattr(update, "_pipx_list_has_pedacito", lambda: True)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(sys, "base_prefix", "/usr")

    assert update.detect_install_method(query_pipx=True) == "venv"


def test_uv_venv_fallback_when_pip_absent(monkeypatch):
    """N5: When pip is absent in a uv venv, deps falls back to uv pip install."""
    monkeypatch.setattr(deps.update_mod, "detect_install_method", lambda: "venv")
    monkeypatch.setattr(deps, "_has_pip", lambda: False)
    monkeypatch.setattr(deps.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)

    st = deps.extra_status("browser")
    assert st.install_method == "pip"
    assert st.install_argv == (
        "/usr/bin/uv", "pip", "install", "--python", sys.executable, "playwright>=1.40"
    )


def test_user_pip_preserves_user_flag_and_pep668(monkeypatch):
    """user-pip includes --user and flags PEP 668 externally-managed on failure."""
    monkeypatch.setattr(deps.update_mod, "detect_install_method", lambda: "user-pip")
    monkeypatch.setattr(deps.update_mod, "externally_managed", lambda: True)
    monkeypatch.setattr(deps.update_mod, "run_upgrade", lambda *a, **kw: 1)

    res = deps.install_extra("vision", confirm=True)
    assert res["ok"] is False
    assert "--user" in res["argv"]
    assert res.get("pep668_externally_managed") is True


def test_all_extras_status_caches_install_method(monkeypatch):
    """all_extras_status() calls detect_install_method() once, not 7 times."""
    calls = 0

    def _detect():
        nonlocal calls
        calls += 1
        return "venv"

    monkeypatch.setattr(deps.update_mod, "detect_install_method", _detect)
    statuses = deps.all_extras_status()
    assert len(statuses) == len(deps.EXTRAS)
    assert calls == 1


def test_install_extra_invalidates_caches_and_offers_playwright_notice(monkeypatch):
    """install_extra() calls importlib.invalidate_caches() and returns
    playwright chromium install notice for browser."""
    invalidated = []
    monkeypatch.setattr(deps.update_mod, "detect_install_method", lambda: "venv")
    monkeypatch.setattr(deps.update_mod, "run_upgrade", lambda *a, **kw: 0)
    monkeypatch.setattr(importlib, "invalidate_caches", lambda: invalidated.append(True))

    res = deps.install_extra("browser", confirm=True)
    assert res["ok"] is True
    assert invalidated == [True]
    assert res["post_install_argv"] == [
        sys.executable, "-m", "playwright", "install", "chromium"
    ]
    assert "playwright install chromium" in res["post_install_notice"]


def test_cli_deps_install_streams_and_prints_error_tail(monkeypatch, capsys):
    """pdc deps install streams live output and prints error tail on failure."""
    monkeypatch.setattr(deps.update_mod, "detect_install_method", lambda: "venv")

    def _fake_run_upgrade(argv, on_line=None, timeout=None, cancel=None):
        if on_line:
            on_line("Collecting foo...\n")
            on_line("ERROR: Could not find a version that satisfies foo\n")
        return 1

    monkeypatch.setattr(deps.update_mod, "run_upgrade", _fake_run_upgrade)
    args = SimpleNamespace(
        action="install", extra="vision", yes=True, dry_run=False, json=False, timeout=60
    )
    rc = cmd_tools._cmd_deps(args)
    assert rc == 1
    captured = capsys.readouterr()
    assert "Collecting foo..." in captured.out
    assert "Install of 'vision' failed (exit 1)." in captured.err
    assert "ERROR: Could not find a version that satisfies foo" in captured.err


def test_run_upgrade_passes_stdin_devnull(monkeypatch):
    """run_upgrade() passes stdin=subprocess.DEVNULL to Popen."""
    seen = {}

    class _FakeProc:
        pid = 12345
        stdout = io.StringIO("ok\n")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def _fake_popen(argv, **kwargs):
        seen.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    rc = update.run_upgrade(["echo", "hi"])
    assert rc == 0
    assert seen.get("stdin") is subprocess.DEVNULL


def test_failed_update_reports_active_version_and_blocks_restart(monkeypatch):
    """W094: Failed update reports active version & recovery, and restart is blocked."""
    msg = update.failed_upgrade_summary(1, "pip install --upgrade pedacito", version="0.9.1")
    assert "0.9.1" in msg
    assert "exit 1" in msg
    assert "pip install --upgrade pedacito" in msg

    with gui_jobs.STATE.lock:
        prev_run = dict(gui_jobs.STATE.update_run)
        prev_job = gui_jobs.STATE.job
        gui_jobs.STATE.update_run = {"ok": False, "running": False}
        gui_jobs.STATE.job = None
    try:
        status, body = gui_jobs._update_restart({})
        assert status == 409
        assert body["ok"] is False
        assert "No successful upgrade" in body["detail"]
    finally:
        with gui_jobs.STATE.lock:
            gui_jobs.STATE.update_run = prev_run
            gui_jobs.STATE.job = prev_job


def test_restart_argv_preserves_profile_and_browser_without_project(monkeypatch):
    """W095: _restart_argv() preserves --profile and --browser even without --project."""
    fake_args = SimpleNamespace(
        port=8765, open_browser=False, browser="chromium", profile="work", project=None
    )
    from pedacito.gui import server as gui_server
    monkeypatch.setattr(gui_server, "_RUN_ARGS", fake_args)
    argv = gui_jobs._restart_argv()
    assert "--port" in argv and "8765" in argv
    assert "--no-open" in argv
    assert "--browser" in argv and "chromium" in argv
    assert "--profile" in argv and "work" in argv


def test_windows_restart_closes_socket_before_spawning(monkeypatch):
    """W095: On Windows, _close_for_restart() runs BEFORE subprocess.Popen()."""
    events = []
    monkeypatch.setattr(gui_jobs.os, "name", "nt")
    monkeypatch.setattr(gui_jobs.time, "sleep", lambda _: None)
    monkeypatch.setitem(
        gui_jobs._restart_process.__globals__,
        "_close_for_restart",
        lambda: events.append("close"),
    )
    monkeypatch.setattr(
        gui_jobs.subprocess, "Popen", lambda argv: events.append("popen")
    )
    monkeypatch.setattr(gui_jobs.os, "_exit", lambda code: events.append(f"exit:{code}"))

    with gui_jobs.STATE.lock:
        prev_job = gui_jobs.STATE.job
        gui_jobs.STATE.job = None
    try:
        res = gui_jobs._restart_process(["python", "-m", "pedacito", "gui"])
        assert res["ok"] is True
        assert events == ["close", "popen", "exit:0"]
    finally:
        with gui_jobs.STATE.lock:
            gui_jobs.STATE.job = prev_job
