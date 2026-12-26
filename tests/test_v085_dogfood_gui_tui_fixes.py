"""WP-8515: regression tests for v0.8.5 GUI, TUI & CLI dogfood fixes.

Covers:
- BUG-005: `pdc campaign plan --spec <markdown>` preserves full WP descriptions.
- BUG-016: `POST /api/campaign/plan` `spec` support + async `POST /api/campaign/run`.
- BUG-015: GUI stall watchdog pauses while a Permission or Review modal is open.
- BUG-013: `POST /api/themes/select` persists `gui_theme` and syncs `data-theme`.
- BUG-017: `pdc tui --headless --no-apply` shows `writes` as off (dry run).
"""
# ruff: noqa: F811
from __future__ import annotations

import io
import json
import sys
import threading
import time
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from pedacito import config as config_mod  # noqa: E402
from pedacito import themes  # noqa: E402
from pedacito.campaign_journal import load_campaign_journal  # noqa: E402
from pedacito.cli import dispatch  # noqa: E402
from pedacito.gui import core, jobs, settings_api  # noqa: E402
from test_gui import gui  # noqa: F401,E402


# ------------------------------------------------------------------ BUG-005 --

def test_bug005_cli_campaign_plan_markdown_spec_preserves_descriptions(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    spec = tmp_path / "spec.md"
    spec.write_text(
        "# Ship auth hardening\n\n"
        "## WP-1: Token parser\n"
        "files: auth.py\n"
        "tier: worker_systems\n\n"
        "Parse JWT claims strictly.\n"
        "- Reject expired tokens\n"
        "- Require audience match\n\n"
        "## WP-2: Integration tests\n"
        "files: tests/test_auth.py\n"
        "deps: WP-1\n\n"
        "Cover happy path and expired token failure.\n",
        encoding="utf-8",
    )

    code = dispatch.main(["campaign", "plan", "--spec", str(spec), "--json"])
    out, err = capsys.readouterr()
    assert code == 0, err
    planned = json.loads(out)
    assert planned["goal"] == "Ship auth hardening"
    by_id = {wp["wp_id"]: wp for wp in planned["work_packages"]}
    assert "Parse JWT claims strictly." in by_id["WP-1"]["description"]
    assert "- Reject expired tokens" in by_id["WP-1"]["description"]
    assert "- Require audience match" in by_id["WP-1"]["description"]
    assert by_id["WP-2"]["description"] == (
        "Cover happy path and expired token failure.")
    assert by_id["WP-2"]["dependencies"] == ["WP-1"]

    journal = load_campaign_journal(tmp_path, planned["campaign_id"])
    j_by_id = {wp.wp_id: wp for wp in journal.plan.work_packages}
    assert "- Reject expired tokens" in j_by_id["WP-1"].description


# ------------------------------------------------------------------ BUG-016 --

def test_bug016_api_campaign_plan_accepts_markdown_spec_without_goal(
        gui, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)

    spec_md = (
        "## WP-1: Build core module\n"
        "files: core.py\n\n"
        "Create helper functions with clean docstrings.\n\n"
        "## WP-2: Add unit tests\n"
        "files: tests/test_core.py\n"
        "deps: WP-1\n\n"
        "Verify edge cases for core helpers.\n"
    )
    status, data = gui.post("/api/campaign/plan", {"spec": spec_md})
    assert status == 200 and data["ok"] is True
    assert data["order"] == ["WP-1", "WP-2"]

    journal = load_campaign_journal(root, data["campaign_id"])
    by_id = {wp.wp_id: wp for wp in journal.plan.work_packages}
    assert by_id["WP-1"].description == (
        "Create helper functions with clean docstrings.")
    assert by_id["WP-2"].description == "Verify edge cases for core helpers."
    assert by_id["WP-2"].dependencies == ["WP-1"]


def test_bug016_api_campaign_run_is_non_blocking_async(
        gui, tmp_path, monkeypatch):
    import pedacito.campaign as campaign_mod

    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)

    status, planned = gui.post("/api/campaign/plan", {
        "spec": "## WP-1: Write file\nfiles: out.txt\n\nWrite ok.\n"})
    assert status == 200
    cid = planned["campaign_id"]
    assert gui.post("/api/campaign/approve", {"campaign_id": cid})[0] == 200

    entered = threading.Event()
    release = threading.Event()

    def gated_factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            entered.set()
            assert release.wait(timeout=5)
            ctx.ws.write("out.txt", "done\n")
            return {"ok": True, "summary": "done", "changed_files": ["out.txt"]}
        return executor

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor", gated_factory)

    # HTTP POST returns immediately while the background job is still blocked.
    status, resp = gui.post("/api/campaign/run", {"campaign_id": cid})
    assert status == 200
    assert resp["ok"] is True
    assert resp["started"] is True
    assert resp["async"] is True
    assert resp["campaign_id"] == cid
    assert resp["job_id"]
    assert entered.wait(timeout=5)

    # A concurrent /api/campaign/run while active returns 409 immediately.
    busy_status, busy_data = gui.post("/api/campaign/run", {"campaign_id": cid})
    assert busy_status == 409 and "running" in busy_data["detail"].lower()

    release.set()
    job = core.STATE.job
    assert job is not None and job.thread is not None
    job.thread.join(timeout=5)
    assert not job.thread.is_alive()

    status, detail = gui.get(f"/api/campaign/detail?id={cid}")
    assert status == 200
    # WP-9627 fail-closed: no authoritative acceptance check ran, so the
    # journal must not claim completed and the verdict stays Implemented.
    assert detail["campaign"]["status"] == "failed"
    assert detail["verdict"]["state"] == "Implemented"
    assert detail["work_packages"][0]["status"] == "applied"
    assert (root / "out.txt").read_text(encoding="utf-8") == "done\n"


# ------------------------------------------------------------------ BUG-015 --

def test_bug015_stall_watchdog_pauses_and_resets_around_permission_modal(
        monkeypatch):
    monkeypatch.setattr(jobs, "_STALL_POLL_S", 0.01)
    # Generous margins so a loaded CI runner cannot overshoot the "still
    # paused/reset" sleep past the watchdog threshold (macOS CI flake).
    monkeypatch.setattr(jobs, "STALL_NOTE_AFTER_S", 1.2)
    job = core.Job(11, "task", "edit")
    job.started = time.time() - 10.0  # already past threshold if unpaused
    messages: list[str] = []
    published: list[str] = []
    state = types.SimpleNamespace(
        lock=threading.RLock(),
        llm_call={"model": "local-7b"},
        note="",
        pending_permission={"id": "perm-1", "category": "mode_escalation"},
        review=None,
        bus=types.SimpleNamespace(publish=lambda kind, **kw: published.append(kind)),
        add_message=lambda role, text="", **extra: messages.append(text),
    )
    watcher = threading.Thread(target=jobs._watch_stall, args=(job, state),
                               daemon=True)
    watcher.start()
    try:
        # While permission modal is open, no stall message is emitted.
        time.sleep(0.30)
        assert messages == []
        assert state.note == ""

        # Decide the permission: timer must reset cleanly from 0s.
        with state.lock:
            state.pending_permission = None
        time.sleep(0.30)
        assert messages == []
        assert state.note == ""

        # After a fresh STALL_NOTE_AFTER_S with no tokens, it emits once.
        deadline = time.time() + 4.0
        while not messages and time.time() < deadline:
            time.sleep(0.01)
        assert messages and messages[0].startswith("waiting on model")
    finally:
        job.active = False
        watcher.join(5)
    assert not watcher.is_alive()


def test_bug015_stall_watchdog_pauses_while_review_modal_is_open(monkeypatch):
    monkeypatch.setattr(jobs, "_STALL_POLL_S", 0.01)
    monkeypatch.setattr(jobs, "STALL_NOTE_AFTER_S", 0.0)
    job = core.Job(12, "task", "review")
    job.started = time.time() - 60.0
    messages: list[str] = []
    state = types.SimpleNamespace(
        lock=threading.RLock(),
        llm_call={"model": "local-7b"},
        note="",
        pending_permission=None,
        review=types.SimpleNamespace(outcome=""),
        bus=types.SimpleNamespace(publish=lambda kind, **kw: None),
        add_message=lambda role, text="", **extra: messages.append(text),
    )
    watcher = threading.Thread(target=jobs._watch_stall, args=(job, state),
                               daemon=True)
    watcher.start()
    try:
        time.sleep(0.08)
        assert messages == []
        assert state.note == ""
    finally:
        job.active = False
        watcher.join(5)


# ------------------------------------------------------------------ BUG-013 --

def test_bug013_themes_select_persists_gui_theme_and_syncs_state(
        gui, tmp_path, monkeypatch):
    monkeypatch.setattr(themes, "THEMES_FILE", tmp_path / "cfg" / "themes.json")
    cfg_path = tmp_path / "cfg" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "USER_CONFIG", cfg_path)

    # Seed config.toml with jazz_solo first.
    assert gui.post("/api/settings/theme", {"gui_theme": "jazz_solo"})[0] == 200
    assert gui.get("/api/state")[1]["gui_theme"] == "jazz_solo"

    # Switch via /api/themes/select to nord.
    status, body = gui.post("/api/themes/select", {"name": "nord"})
    assert status == 200 and body["ok"] is True
    assert body["active_theme"] == "nord"
    assert body["gui_theme"] == "nord"

    # config.toml, /api/state, /api/themes, and GET / HTML all reflect nord.
    assert 'gui_theme = "nord"' in cfg_path.read_text(encoding="utf-8")
    assert gui.get("/api/state")[1]["gui_theme"] == "nord"
    assert gui.get("/api/themes")[1]["gui_theme"] == "nord"
    st_code, _hdrs, html = gui.req("GET", "/")
    assert st_code == 200
    assert b'data-theme="nord"' in html

    # app.js selectTheme handles CSS schemes & sets data-theme cleanly.
    app_js = (REPO_ROOT / "pedacito" / "gui" / "static" / "app.js").read_text(
        encoding="utf-8")
    assert "document.documentElement.setAttribute('data-theme', css)" in app_js
    assert "if (isCssScheme(st.active))" in app_js


# ------------------------------------------------------------------ BUG-017 --

def test_bug017_tui_headless_no_apply_shows_writes_off(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("/status\n/quit\n"))
    code = dispatch.main(["tui", str(tmp_path), "--headless", "--no-apply"])
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "writes  : off (dry run)" in out
    assert "writes  : ON" not in out

    monkeypatch.setattr(sys, "stdin", io.StringIO("/status\n/quit\n"))
    code = dispatch.main(["tui", str(tmp_path), "--headless"])
    out2, err2 = capsys.readouterr()
    assert code == 0, err2
    assert "writes  : ON" in out2
