"""Isolated packaging, updater, and GUI restart tests for WP-9108 (8C)."""

from __future__ import annotations

import importlib
import io
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace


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
    """W095: _restart_argv() preserves --profile and the real --browser flag
    (store_true, no value) even without --project."""
    fake_args = SimpleNamespace(
        port=8765, open_browser=False, browser_only=True,
        profile="work", project=None,
    )
    from pedacito.gui import server as gui_server
    monkeypatch.setattr(gui_server, "_RUN_ARGS", fake_args)
    argv = gui_jobs._restart_argv()
    assert "--port" in argv and "8765" in argv
    assert "--no-open" in argv
    assert "--browser" in argv and "chromium" not in argv
    assert argv[argv.index("--browser") + 1] == "--profile"
    assert "--profile" in argv and "work" in argv


def test_windows_restart_spawns_before_closing_socket(monkeypatch):
    """W095: On Windows, subprocess.Popen() runs BEFORE _close_for_restart();
    a spawn failure leaves the old socket/serving state untouched."""
    events = []
    monkeypatch.setattr(gui_jobs.os, "name", "nt")
    monkeypatch.setattr(gui_jobs.time, "sleep", lambda _: None)
    monkeypatch.setitem(
        gui_jobs._restart_process.__globals__,
        "_close_for_restart",
        lambda: events.append("close"),
    )
    monkeypatch.setattr(
        gui_jobs.subprocess, "Popen",
        lambda argv, *args, **kwargs: events.append("popen"),
    )
    monkeypatch.setattr(gui_jobs.os, "_exit", lambda code: events.append(f"exit:{code}"))

    with gui_jobs.STATE.lock:
        prev_job = gui_jobs.STATE.job
        gui_jobs.STATE.job = None
    try:
        res = gui_jobs._restart_process(["python", "-m", "pedacito", "gui"])
        assert res["ok"] is True
        assert events == ["popen", "close", "exit:0"]
    finally:
        with gui_jobs.STATE.lock:
            gui_jobs.STATE.job = prev_job


def _wait_deps_idle():
    for _ in range(150):
        _, st = gui_jobs._deps_status({})
        if not st["running"]:
            return st
        time.sleep(0.02)
    raise AssertionError("deps install worker did not finish in time")


def _reset_deps_state():
    with gui_jobs._DEPS_LOCK:
        gui_jobs._DEPS_STATE.update({
            "running": False,
            "name": "",
            "argv": [],
            "lines": [],
            "ok": None,
            "returncode": None,
            "detail": "",
            "started_at": 0.0,
            "finished_at": 0.0,
            "cancel": None,
            "post_install_argv": [],
            "post_install_notice": "",
        })


def test_gui_deps_install_invalidates_caches_and_exposes_chromium_post_install(monkeypatch):
    """N5: GUI _deps_install calls invalidate_caches(), exposes post_install_notice/argv
    for browser/full, and gates Chromium install behind explicit consent."""
    invalidated = []
    seen_argvs = []

    monkeypatch.setattr(deps.update_mod, "detect_install_method", lambda: "venv")
    monkeypatch.setattr(importlib, "invalidate_caches", lambda: invalidated.append(True))

    def _fake_run_upgrade(argv, on_line=None, timeout=300.0, cancel=None):
        seen_argvs.append(list(argv))
        if on_line:
            on_line("Installed OK")
        return 0

    monkeypatch.setattr(gui_jobs.update_mod, "run_upgrade", _fake_run_upgrade)
    _reset_deps_state()
    try:
        # 1. Install `browser` extra -> invalidates caches & exposes post_install_*
        code, body = gui_jobs._deps_install({}, {"name": "browser", "confirm": True})
        assert code == 200
        assert body["ok"] is True
        assert body["started"] is True
        st = _wait_deps_idle()
        assert st["done"] is True
        assert st["success"] is True
        assert invalidated == [True]
        expected_chromium_argv = [
            sys.executable, "-m", "playwright", "install", "chromium"
        ]
        assert st["post_install_argv"] == expected_chromium_argv
        assert "playwright install chromium" in st["post_install_notice"]

        # 2. Unconfirmed post_install request is refused (consent gate)
        r_code, r_body = gui_jobs._deps_install({}, {"post_install": "browser"})
        assert r_code == 200
        assert r_body["ok"] is False
        assert r_body["refused"] is True
        assert r_body["argv"] == expected_chromium_argv

        r_code2, r_body2 = gui_jobs._deps_install({}, {"extra": "playwright-chromium"})
        assert r_code2 == 200
        assert r_body2["ok"] is False
        assert r_body2["refused"] is True

        # Dry-run previews argv without spawning
        d_code, d_body = gui_jobs._deps_install(
            {}, {"post_install": "browser", "dry_run": True}
        )
        assert d_code == 200
        assert d_body["ok"] is True
        assert d_body["dry_run"] is True
        assert d_body["argv"] == expected_chromium_argv
        assert len(seen_argvs) == 1

        # 3. Consent-gated Chromium post-install executes asynchronously
        c_code, c_body = gui_jobs._deps_install(
            {}, {"post_install": "browser", "confirm": True}
        )
        assert c_code == 200
        assert c_body["ok"] is True
        assert c_body["started"] is True
        assert c_body["argv"] == expected_chromium_argv
        st2 = _wait_deps_idle()
        assert st2["done"] is True
        assert st2["success"] is True
        assert seen_argvs[-1] == expected_chromium_argv
        assert invalidated == [True, True]
        assert st2["post_install_argv"] == []
        assert st2["post_install_notice"] == ""

        # 4. Also support {"extra": "playwright-chromium", "confirm": True}
        c2_code, c2_body = gui_jobs._deps_install(
            {}, {"extra": "playwright-chromium", "confirm": True}
        )
        assert c2_code == 200
        assert c2_body["ok"] is True
        assert c2_body["started"] is True
        st3 = _wait_deps_idle()
        assert st3["success"] is True
        assert seen_argvs[-1] == expected_chromium_argv
        assert invalidated == [True, True, True]
    finally:
        _reset_deps_state()


def test_gui_deps_chromium_install_supports_cancel_and_preserves_notice(monkeypatch):
    """N5: Chromium post-install uses the same tracked status/cancel pipeline."""
    started = threading.Event()
    release = threading.Event()
    invalidated = []

    monkeypatch.setattr(deps.update_mod, "detect_install_method", lambda: "venv")
    monkeypatch.setattr(importlib, "invalidate_caches", lambda: invalidated.append(True))

    def _fake_run_upgrade(argv, on_line=None, timeout=300.0, cancel=None):
        started.set()
        if on_line:
            on_line("Downloading Chromium...")
        while not release.is_set():
            if cancel is not None and cancel.is_set():
                return 1
            time.sleep(0.01)
        return 0

    monkeypatch.setattr(gui_jobs.update_mod, "run_upgrade", _fake_run_upgrade)
    _reset_deps_state()
    try:
        # Seed post_install notice as after `browser` install
        with gui_jobs._DEPS_LOCK:
            gui_jobs._DEPS_STATE["post_install_argv"] = [
                sys.executable, "-m", "playwright", "install", "chromium"
            ]
            gui_jobs._DEPS_STATE["post_install_notice"] = "Run playwright install chromium"

        code, body = gui_jobs._deps_install(
            {}, {"post_install": "browser", "confirm": True}
        )
        assert code == 200 and body["started"] is True
        assert started.wait(timeout=2.0)

        # Duplicate click returns 409
        dup_code, _ = gui_jobs._deps_install(
            {}, {"post_install": "browser", "confirm": True}
        )
        assert dup_code == 409

        # Cancel stops the Chromium install and preserves retry notice
        can_code, can_body = gui_jobs._deps_cancel({})
        assert can_code == 200 and can_body["cancelled"] is True
        st = _wait_deps_idle()
        assert st["success"] is False
        assert invalidated == []
        assert st["post_install_argv"] == [
            sys.executable, "-m", "playwright", "install", "chromium"
        ]
        assert "playwright install chromium" in st["post_install_notice"]
    finally:
        release.set()
        _reset_deps_state()


def test_settings_providers_js_has_chromium_post_install_button():
    """N5: settings_providers.js renders the consent-gated EN/ES Chromium button."""
    js_path = (
        Path(__file__).resolve().parents[1]
        / "pedacito" / "gui" / "static" / "views" / "settings_providers.js"
    )
    src = js_path.read_text(encoding="utf-8")
    assert "post_install_notice" in src
    assert "post_install_argv" in src
    assert "post_install: 'browser'" in src
    assert "Install Chromium" in src
    assert "Instalar Chromium" in src
    assert "PDC.confirm(" in src
