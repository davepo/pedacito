"""WP-8525: regression tests for GUI multi-tab isolation, index auto-load,
and live campaign resume/pause (BUG-012, BUG-013, BUG-016, BUG-017).
"""
# ruff: noqa: F811
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from pedacito import campaign as campaign_mod  # noqa: E402
from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import session_ctx  # noqa: E402
from pedacito.campaign_journal import (load_campaign_journal,  # noqa: E402
                                       make_journal_event_callback,
                                       make_journal_hook)
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs  # noqa: E402
from test_gui import gui  # noqa: F401,E402


@pytest.fixture
def tabs(gui):  # noqa: F811
    yield gui
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)
    core.STATE.__init__()


def _write_two_profile_project(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.py").write_text("def hello():\n    return 'hi'\n",
                                  encoding="utf-8")
    (root / ".pedacito.toml").write_text(
        'default_profile = "prof_a"\n\n'
        '[profiles.prof_a]\n'
        'provider = "openai"\n'
        'model = "model-a"\n'
        'base_url = "https://api.example.com/v1"\n'
        'vram_gb = 16\n\n'
        '[profiles.prof_b]\n'
        'provider = "openai"\n'
        'model = "model-b"\n'
        'base_url = "https://api.example.com/v1"\n'
        'vram_gb = 16\n',
        encoding="utf-8",
    )


def _file_test_command(rel: str, expected: str) -> str:
    return (
        f"python -c \"import pathlib; p = pathlib.Path('{rel}'); "
        f"raise SystemExit(0 if p.is_file() and "
        f"p.read_text(encoding='utf-8').strip() == '{expected}' else 1)\""
    )


def _fake_executor_factory(on_wp=None):
    def factory(cfg, *, index=None, enforcer=None):
        def executor(wp, ctx):
            if on_wp is not None:
                on_wp(wp, ctx)
            fname = f"{wp.wp_id.lower()}.txt"
            ctx.ws.write(fname, f"{wp.wp_id}\n")
            return {"ok": True, "summary": f"{wp.wp_id} applied",
                    "changed_files": [fname]}
        return executor
    return factory


# ------------------------------------------------------------------ BUG-012 --

def test_bug012_tab2_profile_and_project_switch_preserve_tab1(
        tabs, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    _write_two_profile_project(root)
    monkeypatch.setattr(jobs, "_probe_server", lambda client, cfg: None)

    # Open project on Tab 1 (gui-default) with prof_a.
    jobs.open_project(str(root), "prof_a", announce=False)
    tab1 = core.REGISTRY.default()
    assert tab1.cfg.active_profile == "prof_a"

    # Create Tab 2 via /api/gui/sessions/new.
    status, created = tabs.post("/api/gui/sessions/new", {"title": "Tab 2"})
    assert status == 200 and created["ok"] is True
    sid2 = created["session_id"]
    tab2 = core.REGISTRY.get(sid2, create=False)
    assert tab2 is not None and tab2.cfg is not tab1.cfg

    # Switch Tab 2's profile via POST /api/profile with X-Pedacito-Session.
    code, _hdrs, raw = tabs.req(
        "POST", "/api/profile",
        body={"profile": "prof_b"},
        headers={"X-Pedacito-Session": sid2},
    )
    body = json.loads(raw)
    assert code == 200 and body["profile"] == "prof_b"
    assert tab2.cfg.active_profile == "prof_b"
    assert tab1.cfg.active_profile == "prof_a"

    # Re-open project on Tab 2 via POST /api/project with X-Pedacito-Session.
    code, _hdrs, raw = tabs.req(
        "POST", "/api/project",
        body={"path": str(root), "profile": "prof_b"},
        headers={"X-Pedacito-Session": sid2},
    )
    assert code == 200 or code == 202
    assert tabs.wait_idle(5)
    # Wait for tab2's own job to settle too.
    if tab2.job is not None and tab2.job.thread is not None:
        tab2.job.thread.join(timeout=5)
    assert tab2.cfg.active_profile == "prof_b"
    assert tab1.cfg.active_profile == "prof_a"

    # Verify app.js scopes #profile requests via X-Pedacito-Session and clears
    # pendingProfile across tab switches / default selections.
    app_js = (REPO_ROOT / "pedacito" / "gui" / "static" / "app.js").read_text(
        encoding="utf-8")
    assert "headers['X-Pedacito-Session'] = S.activeSessionId" in app_js
    assert "el.dataset.session !== S.activeSessionId" in app_js
    assert "S.ui.pendingProfile = null;" in app_js


# ------------------------------------------------------------------ BUG-013 --

def test_bug013_new_tab_auto_loads_isolated_index_from_disk(
        tabs, tmp_path, monkeypatch):
    root = tmp_path / "indexed_proj"
    _write_two_profile_project(root)
    monkeypatch.setattr(jobs, "_probe_server", lambda client, cfg: None)

    # Build a real .pedacito/index.db on disk without loading it into Tab 1 yet.
    cfg = Config()
    built = index_mod.build([str(root)], cfg, client=None, root=root,
                            summarise=False)
    assert (root / ".pedacito" / "index.db").is_file()
    assert len(built.files) >= 1

    # Open the project on Tab 1 and create Tab 2 via POST /api/gui/sessions/new.
    jobs.open_project(str(root), "prof_a", announce=False)
    tab1 = core.REGISTRY.default()
    assert tab1.idx is not None

    status, created = tabs.post("/api/gui/sessions/new", {"title": "Tab 2"})
    assert status == 200 and created["ok"] is True
    sid2 = created["session_id"]
    tab2 = core.REGISTRY.get(sid2, create=False)
    assert tab2 is not None
    assert tab2.idx is not None
    assert tab2.idx is not tab1.idx
    assert tab2.agent is not None
    assert tab2.index_meta["indexed"] is True

    # Tab 2's /api/state reports indexed=True and _project(need_index=True) passes.
    code, _hdrs, raw = tabs.req("GET", f"/api/state?session_id={sid2}")
    assert code == 200
    st2 = json.loads(raw)
    assert st2["indexed"] is True and st2["has_index"] is True
    with session_ctx.use_session(session_ctx.SessionContext(session_id=sid2)):
        snap = jobs._project(need_index=True)
        assert snap.idx is tab2.idx and snap.agent is tab2.agent

    # Also test when Tab 1 had root set without an in-memory idx (idx=None):
    # a 3rd tab still loads Index.load(root) from disk automatically.
    tab1.idx = None
    tab1.agent = None
    status, created3 = tabs.post("/api/gui/sessions/new", {"title": "Tab 3"})
    assert status == 200
    tab3 = core.REGISTRY.get(created3["session_id"], create=False)
    assert tab3 is not None and tab3.idx is not None and tab3.agent is not None

    # Unindexed directory stays cleanly unindexed.
    unindexed = tmp_path / "no_index_proj"
    unindexed.mkdir()
    tab4 = core.REGISTRY.create_session(session_id="tab-no-idx", root=unindexed)
    assert tab4.idx is None and tab4.agent is None
    assert tab4.index_meta["indexed"] is False
    with session_ctx.use_session(
            session_ctx.SessionContext(session_id="tab-no-idx")):
        with pytest.raises(Exception, match="no index yet"):
            jobs._project(need_index=True)


# ------------------------------------------------------------------ BUG-016 --

def test_bug016_api_campaign_resume_clears_takeover_and_starts_async_runner(
        tabs, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)

    cid = cockpit.plan_campaign_action(
        root, "resume and run",
        [
            {"wp_id": "WP-1", "title": "First", "target_files": ["wp-1.txt"],
             "test_command": _file_test_command("wp-1.txt", "WP-1")},
            {"wp_id": "WP-2", "title": "Second", "dependencies": ["WP-1"],
             "target_files": ["wp-2.txt"],
             "test_command": _file_test_command("wp-2.txt", "WP-2")},
        ],
        max_cost=5.0, max_minutes=10,
    )["campaign_id"]
    assert tabs.post("/api/campaign/approve", {"campaign_id": cid})[0] == 200

    # Run WP-1 for real so it carries observed acceptance evidence, then pause
    # via takeover on WP-2.
    journal = load_campaign_journal(root, cid)
    store = cockpit.verdict_store(root, cid)
    runner = campaign_mod.CampaignRunner(
        journal.plan, cfg=Config(),
        wp_executor=_fake_executor_factory()(Config()),
        journal_hook=make_journal_hook(journal),
        event_callback=make_journal_event_callback(journal),
        run_test_commands=True, verdict_store=store,
    )
    assert runner.execute_wp(journal.plan.work_packages[0])["ok"] is True
    journal = load_campaign_journal(root, cid)
    assert journal.plan.work_packages[0].status == "applied"
    assert store.evaluate("WP-1")["state"] == "Verified"
    status, takeover = tabs.post("/api/campaign/takeover",
                                 {"campaign_id": cid, "wp_id": "WP-2"})
    assert status == 200 and takeover["takeover_wp_id"] == "WP-2"

    entered = threading.Event()
    release = threading.Event()

    def gated_executor(wp, ctx):
        entered.set()
        assert release.wait(timeout=5)

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _fake_executor_factory(on_wp=gated_executor))

    status, resumed = tabs.post("/api/campaign/resume", {"campaign_id": cid})
    assert status == 200 and resumed["ok"] is True
    assert resumed["started"] is True
    assert resumed["async"] is True
    assert resumed["status"] == "running"
    assert resumed["campaign_id"] == cid
    assert resumed["job_id"]
    assert resumed["cleared_takeover_wp_id"] == "WP-2"
    assert entered.wait(timeout=5)

    # While active, another /api/campaign/resume returns 409 immediately.
    busy_code, busy_body = tabs.post("/api/campaign/resume",
                                     {"campaign_id": cid})
    assert busy_code == 409 and busy_body["ok"] is False

    release.set()
    job = core.STATE.job
    assert job is not None and job.thread is not None
    job.thread.join(timeout=5)
    assert not job.thread.is_alive()

    done_journal = load_campaign_journal(root, cid)
    assert done_journal.status == "completed"
    assert done_journal.takeover_wp_id == ""
    assert [w.status for w in done_journal.plan.work_packages] == [
        "applied", "applied"]
    assert cockpit.campaign_verdict_payload(root, cid)["state"] == "Verified"
    assert (root / "wp-2.txt").is_file()


# ------------------------------------------------------------------ BUG-017 --

def test_bug017_campaign_runner_pauses_cleanly_between_wps(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    cid = cockpit.plan_campaign_action(
        root, "two step goal",
        [
            {"wp_id": "WP-1", "title": "Step 1", "target_files": ["one.txt"]},
            {"wp_id": "WP-2", "title": "Step 2", "dependencies": ["WP-1"],
             "target_files": ["two.txt"]},
        ],
        max_cost=5.0, max_minutes=10,
    )["campaign_id"]
    cockpit.approve_campaign(root, cid)
    journal = load_campaign_journal(root, cid)
    journal.status = "running"
    journal.save()

    ran: list[str] = []
    wp1_started = threading.Event()
    allow_wp1_finish = threading.Event()

    def executor(wp, ctx):
        ran.append(wp.wp_id)
        if wp.wp_id == "WP-1":
            wp1_started.set()
            assert allow_wp1_finish.wait(timeout=5)
        ctx.ws.write(f"{wp.wp_id.lower()}.txt", "ok\n")
        return {"ok": True, "summary": f"{wp.wp_id} done",
                "changed_files": [f"{wp.wp_id.lower()}.txt"]}

    runner = campaign_mod.CampaignRunner(
        journal.plan, cfg=Config(), wp_executor=executor,
        journal_hook=make_journal_hook(journal),
        event_callback=make_journal_event_callback(journal),
    )

    result_box: dict = {}

    def _run():
        result_box["summary"] = runner.run()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    assert wp1_started.wait(timeout=5)

    # Pause while WP-1 is executing, then allow WP-1 to finish.
    pause_res = cockpit.pause_campaign(root, cid)
    assert pause_res["status"] == "paused"
    allow_wp1_finish.set()
    t.join(timeout=5)
    assert not t.is_alive()

    assert ran == ["WP-1"]
    assert result_box["summary"]["status"] == "paused"
    persisted = load_campaign_journal(root, cid)
    assert persisted.status == "paused"
    by_id = {wp.wp_id: wp for wp in persisted.plan.work_packages}
    assert by_id["WP-1"].status == "applied"
    assert by_id["WP-2"].status == "pending"
    assert (root / "wp-1.txt").is_file()
    assert not (root / "wp-2.txt").exists()


def test_bug017_api_campaign_run_pauses_before_wp2_and_resumes_to_completion(
        tabs, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)

    cid = cockpit.plan_campaign_action(
        root, "pause and resume live",
        [
            {"wp_id": "WP-1", "title": "First", "target_files": ["wp-1.txt"],
             "test_command": _file_test_command("wp-1.txt", "WP-1")},
            {"wp_id": "WP-2", "title": "Second", "dependencies": ["WP-1"],
             "target_files": ["wp-2.txt"],
             "test_command": _file_test_command("wp-2.txt", "WP-2")},
        ],
        max_cost=5.0, max_minutes=10,
    )["campaign_id"]
    assert tabs.post("/api/campaign/approve", {"campaign_id": cid})[0] == 200

    ran: list[str] = []
    wp1_entered = threading.Event()
    wp1_release = threading.Event()

    def gated_on_wp(wp, ctx):
        ran.append(wp.wp_id)
        if wp.wp_id == "WP-1":
            wp1_entered.set()
            assert wp1_release.wait(timeout=5)
            # Pause already recorded the on-disk boundary; let this in-flight
            # WP's observed acceptance command finish instead of aborting on
            # the job's cancellation token.
            job = core.STATE.job
            event = getattr(job, "cancel_event", None) if job is not None else None
            if event is not None:
                event.clear()

    monkeypatch.setattr(campaign_mod, "build_agent_wp_executor",
                        _fake_executor_factory(on_wp=gated_on_wp))

    status, start = tabs.post("/api/campaign/run", {"campaign_id": cid})
    assert status == 200 and start["started"] is True
    assert wp1_entered.wait(timeout=5)

    p_status, p_body = tabs.post("/api/campaign/pause", {"campaign_id": cid})
    assert p_status == 200 and p_body["status"] == "paused"
    wp1_release.set()

    job = core.STATE.job
    assert job is not None and job.thread is not None
    job.thread.join(timeout=15)
    assert not job.thread.is_alive()

    # Wait briefly for end_job on worker thread to settle.
    deadline = time.time() + 2.0
    while core.STATE.job is not None and core.STATE.job.active and time.time() < deadline:
        time.sleep(0.01)

    assert ran == ["WP-1"]
    paused_journal = load_campaign_journal(root, cid)
    assert paused_journal.status == "paused"
    assert paused_journal.plan.work_packages[0].status == "applied"
    assert paused_journal.plan.work_packages[1].status == "pending"

    # Now resume via /api/campaign/resume: WP-2 runs and completes.
    r_status, r_body = tabs.post("/api/campaign/resume", {"campaign_id": cid})
    assert r_status == 200 and r_body["started"] is True
    job2 = core.STATE.job
    assert job2 is not None and job2.thread is not None
    job2.thread.join(timeout=15)
    assert not job2.thread.is_alive()

    assert ran == ["WP-1", "WP-2"]
    done_journal = load_campaign_journal(root, cid)
    assert done_journal.status == "completed"
    assert [w.status for w in done_journal.plan.work_packages] == [
        "applied", "applied"]
    assert cockpit.campaign_verdict_payload(root, cid)["state"] == "Verified"
    assert (root / "wp-2.txt").is_file()
