"""WP-9109 (Task 9H): GUI & TUI Delegation UX, Run Preflight, Live Subagent Events,
Child Control (inspect/cancel-one/cancel-all/retry-failed/follow-up), Cross-Project
Refusal, and Real Chromium Playwright E2E tests."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck, session_store  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs as gui_jobs  # noqa: E402
from pedacito.gui.routes import jobs as jobs_routes  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    with core.STATE.lock:
        core.STATE.last_resolved_route = ""
    yield _shared_gui
    with core.STATE.lock:
        core.STATE.last_resolved_route = ""


def _multi_profile_cfg(
    *,
    allow_subagents: bool = False,
    auto_route_allow_hosted: bool = False,
    allow_write: bool = False,
    allow_shell: bool = False,
    local_only: bool = False,
    safe_mode: bool = False,
    max_cost: float = 0.0,
) -> Config:
    cfg = Config()
    cfg.active_profile = "qwen35_local"
    cfg.base_url = "http://127.0.0.1:8080/v1"
    cfg.model = "Qwen3.5-35B-A3B"
    cfg.allow_subagents = allow_subagents
    cfg.auto_route_allow_hosted = auto_route_allow_hosted
    cfg.allow_write = allow_write
    cfg.allow_shell = allow_shell
    cfg.local_only = local_only
    cfg.safe_mode = safe_mode
    cfg.max_cost = max_cost
    cfg.profiles = {
        "qwen35_local": {
            "model": "Qwen3.5-35B-A3B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["Qwen 35B"],
        },
        "qwen27_local": {
            "model": "Qwen3-27B",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["Qwen 27B"],
        },
        "deepseek_strata": {
            "model": "DeepSeek-Flash",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "aliases": ["DeepSeek Flash"],
        },
        "gemini_hydrogen": {
            "model": "gemini-4-hydrogen",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "provider": "gemini",
            "api_key": "test-gemini-key",
            "supported_thinking_levels": ["low", "medium", "high"],
            "price_input_per_mtok": 0.50,
            "price_output_per_mtok": 2.00,
            "aliases": ["Gemini Hydrogen"],
        },
        "no_think_local": {
            "model": "plain-7b",
            "base_url": "http://127.0.0.1:8080/v1",
            "provider": "openai",
            "server": "strata",
            "supported_thinking_levels": [],
            "aliases": ["Plain 7B"],
        },
    }
    return cfg


def _setup_multi_project(gui, proj: Path, cfg: Config | None = None, *, git_init: bool = False) -> Config:
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    if git_init:
        import subprocess
        subprocess.run(["git", "init"], cwd=proj, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=proj, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True, capture_output=True)
        subprocess.run(["git", "add", "app.py"], cwd=proj, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=proj, check=True, capture_output=True)
    gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "Qwen3.5-35B-A3B",
        "vram_gb": "16",
    })
    eff_cfg = cfg or _multi_profile_cfg()
    eff_cfg._root = str(proj)
    core.STATE.set_root(proj)
    with core.STATE.lock:
        core.STATE.cfg = eff_cfg
        core.STATE.last_resolved_route = ""
        core.STATE.index_meta = {"indexed": True, "files": 1, "chunks": 1, "time": time.time()}
        core.STATE.idx = SimpleNamespace(root=proj, files={"app.py": {}}, chunks=[])
        core.STATE.agent = SimpleNamespace(index=core.STATE.idx, cfg=eff_cfg)
    return eff_cfg


def _clear_child_state() -> None:
    with jobs_routes._CHILD_LOCK:
        jobs_routes._CHILD_RECORDS.clear()
        jobs_routes._CHILD_CANCEL_EVENTS.clear()
        jobs_routes._CHILD_CANCELLED_IDS.clear()


def _open_page(browser, url: str, errors: list[str]):
    page = browser.new_page(viewport={"width": 1360, "height": 900})
    page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
    page.on(
        "console",
        lambda msg: errors.append(f"console: {msg.text}")
        if msg.type == "error"
        else None,
    )
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_function(
        "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded",
        timeout=8000,
    )
    return page


# --------------------------------------------------------------------------- #
# 1. Backend: Upfront Run Preflight Confirmation & Isolated Grant Enforcement
# --------------------------------------------------------------------------- #


def test_preflight_endpoint_roster_authority_and_blockers(gui, tmp_path):
    proj = tmp_path / "proj_pf"
    _setup_multi_project(gui, proj)

    prompt = (
        "Refactor the project in stages. Have local Qwen 35B orchestrate and "
        "delegate to a separate Qwen 35B worker, Qwen 27B and DeepSeek Flash "
        "on local Strata. Have hosted Gemini Hydrogen review at low effort. "
        "Preserve my edits, run the project checks and finish unattended."
    )
    st, body = gui.post("/api/delegation/preflight", {"prompt": prompt})
    assert st == 200 and body["ok"] is True
    assert body["is_delegation"] is True
    assert body["valid"] is True
    assert body["can_launch"] is True
    assert body["execution_mode"] == "auto"
    assert body["parent"]["profile_name"] == "qwen35_local"
    assert [w["profile"]["profile_name"] for w in body["workers"]] == [
        "qwen35_local", "qwen27_local", "deepseek_strata", "gemini_hydrogen"
    ]
    assert len(body["local_workers"]) == 3
    assert len(body["hosted_workers"]) == 1
    assert body["hosted_context_sharing"]["requires_opt_in"] is True
    assert body["hosted_context_sharing"]["hosted_profiles"] == ["gemini_hydrogen"]
    assert body["auto_apply"]["enabled"] is True
    assert body["auto_apply"]["checkpoint_enabled"] is True
    assert body["auto_apply"]["preserve_user_edits"] is True
    assert body["verification_command"] == "python -m pytest"
    assert body["budgets"]["max_task_seconds"] == 900
    assert body["budgets"]["max_wait_seconds"] >= 900
    assert body["requires_confirmation"] is True
    assert body["prior_authority_sufficient"] is False
    assert set(body["missing_authorities"]) == {
        "allow_subagents", "auto_route_allow_hosted", "allow_write",
        "allow_shell", "auto_resume_rate_limits",
    }

    # With prior authority already sufficient -> requires_confirmation=False
    cfg_auth = _multi_profile_cfg(
        allow_subagents=True,
        auto_route_allow_hosted=True,
        allow_write=True,
        allow_shell=True,
    )
    cfg_auth.auto_resume_rate_limits = True
    _setup_multi_project(gui, proj, cfg_auth)
    st2, body2 = gui.post("/api/delegation/preflight", {"prompt": prompt})
    assert st2 == 200 and body2["valid"] is True
    assert body2["requires_confirmation"] is False
    assert body2["prior_authority_sufficient"] is True

    # Blockers: missing profile, unavailable profile, invalid effort, local_only
    st_miss, b_miss = gui.post("/api/delegation/preflight", {
        "prompt": "Have local Qwen 35B orchestrate and delegate to UnknownWorker99."
    })
    assert st_miss == 200 and b_miss["valid"] is False and b_miss["can_launch"] is False
    assert any(i["code"] == "missing_profile" for i in b_miss["blockers"])

    st_unavail, b_unavail = gui.post("/api/delegation/preflight", {
        "prompt": "Have local Qwen 35B orchestrate and delegate to Qwen 27B.",
        "available_profiles": {"qwen35_local": "available", "qwen27_local": "unavailable"},
    })
    assert st_unavail == 200 and b_unavail["valid"] is False
    assert any(i["code"] == "unavailable_profile" for i in b_unavail["blockers"])

    st_eff, b_eff = gui.post("/api/delegation/preflight", {
        "prompt": "Have local Qwen 35B orchestrate. Have Plain 7B review at high effort."
    })
    assert st_eff == 200 and b_eff["valid"] is False
    assert any(i["code"] == "unsupported_thinking_effort" for i in b_eff["blockers"])

    _setup_multi_project(gui, proj, _multi_profile_cfg(local_only=True))
    st_loc, b_loc = gui.post("/api/delegation/preflight", {"prompt": prompt})
    assert st_loc == 200 and b_loc["valid"] is False
    assert any(i["code"] == "hosted_denied" for i in b_loc["blockers"])


def test_approved_grants_isolated_to_run_config_never_mutate_global(gui, tmp_path, monkeypatch):
    proj = tmp_path / "proj_isolated"
    cfg = _setup_multi_project(gui, proj, _multi_profile_cfg())

    prompt = (
        "Refactor the project in stages. Have local Qwen 35B orchestrate and "
        "delegate to Qwen 27B. Have hosted Gemini Hydrogen review at low effort."
    )
    st, pf = gui.post("/api/delegation/preflight", {"prompt": prompt})
    assert st == 200 and pf["valid"] is True

    captured_cfg = {}

    def fake_run_auto(job, opts):
        p = gui_jobs._project(need_index=False)
        gui_jobs._apply_security_choices(p.cfg, opts)
        captured_cfg["is_same_as_state"] = (p.cfg is core.STATE.cfg)
        captured_cfg["allow_subagents"] = p.cfg.allow_subagents
        captured_cfg["auto_route_allow_hosted"] = p.cfg.auto_route_allow_hosted
        captured_cfg["allow_write"] = p.cfg.allow_write
        captured_cfg["allow_shell"] = p.cfg.allow_shell
        captured_cfg["has_plan"] = getattr(p.cfg, "_delegation_plan", None) is not None

    monkeypatch.setattr(gui_jobs, "run_auto", fake_run_auto)
    st_run, run_body = gui.post("/api/auto", {
        "text": prompt,
        "delegation_plan_id": pf["plan_id"],
        "approved_grants": {
            "allow_subagents": True,
            "auto_route_allow_hosted": True,
            "allow_write": True,
            "allow_shell": True,
        },
        "force_auto": True,
    })
    assert st_run == 202 and run_body["ok"] is True

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not captured_cfg:
        time.sleep(0.02)

    assert captured_cfg["is_same_as_state"] is False
    assert captured_cfg["allow_subagents"] is True
    assert captured_cfg["auto_route_allow_hosted"] is True
    assert captured_cfg["allow_write"] is True
    assert captured_cfg["allow_shell"] is True
    assert captured_cfg["has_plan"] is True

    # Global / STATE.cfg MUST remain untouched
    assert cfg.allow_subagents is False
    assert cfg.auto_route_allow_hosted is False
    assert cfg.allow_write is False
    assert cfg.allow_shell is False

    # Wait for job to settle cleanly
    while core.STATE.job is not None and core.STATE.job.active:
        time.sleep(0.02)

    # Explicit local_only=True cannot be overridden by approved_grants
    _setup_multi_project(gui, proj, _multi_profile_cfg(local_only=True))
    st_refused, body_refused = gui.post("/api/auto", {
        "text": prompt,
        "approved_grants": {"auto_route_allow_hosted": True, "allow_subagents": True},
    })
    assert st_refused == 403 and body_refused["ok"] is False


# --------------------------------------------------------------------------- #
# 2. Backend: Child Events, Inspect, Cancel-One, Cancel-All, Retry, Followup
# --------------------------------------------------------------------------- #


def test_child_events_and_control_endpoints_preserve_siblings_and_block_cross_project(
    gui, tmp_path, monkeypatch
):
    _clear_child_state()
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    _setup_multi_project(gui, proj_a, _multi_profile_cfg(allow_subagents=True, allow_write=True))

    # Simulate an active job + all 5 frozen event types
    job = core.STATE.begin_job("auto", "delegated run")
    assert job is not None
    try:
        core.STATE.note_event("subagent_start", {
            "event": "subagent_start",
            "ts": 1765560000.0,
            "run_id": "dplan_test1",
            "parent_session_id": "ses_parent",
            "child_id": "sub_done",
            "role": "explore",
            "brief": "Inspect auth module",
            "profile": "qwen27_local",
            "model": "Qwen3-27B",
            "is_hosted": False,
            "status": "running",
        })
        core.STATE.note_event("subagent_finished", {
            "event": "subagent_finished",
            "ts": 1765560010.0,
            "run_id": "dplan_test1",
            "parent_session_id": "ses_parent",
            "child_id": "sub_done",
            "role": "explore",
            "profile": "qwen27_local",
            "model": "Qwen3-27B",
            "ok": True,
            "status": "done",
            "files_touched": ["app.py"],
            "checks": [{"command": "python -m pytest", "ok": True}],
            "cost_usd": 0.0012,
            "duration_s": 10.0,
            "digest_preview": "Verified add() signature.",
        })
        core.STATE.note_event("subagent_start", {
            "event": "subagent_start",
            "ts": 1765560011.0,
            "run_id": "dplan_test1",
            "parent_session_id": "ses_parent",
            "child_id": "sub_run1",
            "role": "general",
            "brief": "Refactor helper",
            "profile": "qwen35_local",
            "model": "Qwen3.5-35B-A3B",
            "is_hosted": False,
            "status": "running",
        })
        core.STATE.note_event("subagent_step", {
            "event": "subagent_step",
            "ts": 1765560012.0,
            "run_id": "dplan_test1",
            "child_id": "sub_run1",
            "step_index": 1,
            "action": "read",
            "summary": "read app.py:1-20",
            "status": "running",
            "tokens_in": 400,
            "tokens_out": 50,
            "cost_usd": 0.0,
        })
        core.STATE.note_event("subagent_swap", {
            "event": "subagent_swap",
            "ts": 1765560013.0,
            "run_id": "dplan_test1",
            "from_state": "SUSPENDING_PARENT",
            "to_state": "PARENT_UNLOADED",
            "unloaded_model": "Qwen3.5-35B-A3B",
            "loaded_model": "Qwen3-27B",
            "same_server": True,
            "kv_saved": True,
            "kv_restored": False,
        })
        core.STATE.note_event("subagent_start", {
            "event": "subagent_start",
            "ts": 1765560014.0,
            "run_id": "dplan_test1",
            "child_id": "sub_run2",
            "role": "verifier",
            "brief": "Verify changes",
            "profile": "gemini_hydrogen",
            "model": "gemini-4-hydrogen",
            "is_hosted": True,
            "status": "queued",
        })
        core.STATE.note_event("subagent_conflict", {
            "event": "subagent_conflict",
            "ts": 1765560015.0,
            "run_id": "dplan_test1",
            "child_id": "sub_run1",
            "conflict_kind": "hash_drift",
            "paths": ["app.py"],
            "recoverable_patch_path": ".pedacito/recovery/sub_run1.patch",
            "resolution_hint": "Parent file changed externally.",
        })

        # List & Inspect
        st_list, b_list = gui.get("/api/agents")
        assert st_list == 200 and len(b_list["agents"]) == 3
        st_ins, b_ins = gui.get("/api/agents/sub_done")
        assert st_ins == 200
        assert b_ins["agent"]["child_id"] == "sub_done"
        assert b_ins["agent"]["model"] == "Qwen3-27B"
        assert b_ins["agent"]["checks"] == [{"command": "python -m pytest", "ok": True}]
        assert b_ins["agent"]["cost_usd"] == pytest.approx(0.0012)

        # Cancel-one on sub_run2 preserves sub_done (done) and sub_run1 (review)
        st_c1, b_c1 = gui.post("/api/agents/sub_run2/cancel", {})
        assert st_c1 == 200 and b_c1["cancelled"] is True
        assert b_c1["agent"]["status"] == "cancelled"

        # Mark sub_run1 running again and test cancel-all preserves sub_done!
        core.STATE.note_event("subagent_start", {
            "child_id": "sub_run1", "role": "general", "brief": "Refactor helper",
            "model": "Qwen3.5-35B-A3B", "status": "running",
        })
        st_ca, b_ca = gui.post("/api/agents/cancel-all", {})
        assert st_ca == 200
        assert "sub_run1" in b_ca["cancelled_ids"]
        assert "sub_done" in b_ca["preserved_ids"]
        assert gui.get("/api/agents/sub_done")[1]["agent"]["status"] == "done"

        # Retry failed/cancelled child (sub_run2) and follow-up completed child (sub_done)
        from pedacito.tools import execution as exec_mod
        calls = []

        def fake_dispatch(idx, cfg, client, args):
            calls.append((dict(args), getattr(cfg, "_root", "")))
            if args.get("session_id"):
                return "FOLLOWUP OK"
            return "RETRY OK"

        monkeypatch.setattr(exec_mod, "tool_task_dispatch", fake_dispatch)

        # Refuses retry on done child
        st_ref, _ = gui.post("/api/agents/sub_done/retry", {})
        assert st_ref == 409

        st_ret, b_ret = gui.post("/api/agents/sub_run2/retry", {})
        assert st_ret == 202 and b_ret["retrying"] is True

        st_fu, b_fu = gui.post("/api/agents/sub_done/followup", {"message": "Check edge cases"})
        assert st_fu == 202 and b_fu["followup"] is True

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(calls) < 2:
            time.sleep(0.02)
        assert len(calls) == 2
        assert gui.get("/api/agents/sub_run2")[1]["agent"]["status"] == "done"
        assert gui.get("/api/agents/sub_done")[1]["agent"]["digest_preview"] == "FOLLOWUP OK"

        # Cross-project refusal across inspect, cancel, retry, followup
        _setup_multi_project(gui, proj_b, _multi_profile_cfg(allow_subagents=True))
        for method, path, body in (
            ("GET", "/api/agents/sub_done", None),
            ("POST", "/api/agents/sub_done/cancel", {}),
            ("POST", "/api/agents/sub_run2/retry", {}),
            ("POST", "/api/agents/sub_done/followup", {"message": "hi"}),
        ):
            code, res = gui.get(path) if method == "GET" else gui.post(path, body)
            assert code == 403 and res["ok"] is False
    finally:
        core.STATE.end_job(job, "")
        _clear_child_state()


# --------------------------------------------------------------------------- #
# 3. Real Chromium Playwright E2E: Run Preflight, Live Events & Agents Modal
# --------------------------------------------------------------------------- #


@requires_pw
def test_playwright_run_preflight_blockers_approve_and_live_subagent_ux(gui, tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    _clear_child_state()
    proj = tmp_path / "proj_pw"
    cfg = _setup_multi_project(gui, proj, git_init=True)

    launched = []

    def fake_run_auto(job, opts):
        p = gui_jobs._project(need_index=False)
        gui_jobs._apply_security_choices(p.cfg, opts)
        launched.append({
            "allow_subagents": p.cfg.allow_subagents,
            "auto_route_allow_hosted": p.cfg.auto_route_allow_hosted,
            "allow_write": p.cfg.allow_write,
            "allow_shell": p.cfg.allow_shell,
            "has_plan": getattr(p.cfg, "_delegation_plan", None) is not None,
        })
        core.STATE.note_event("subagent_start", {
            "event": "subagent_start",
            "run_id": "dplan_pw",
            "child_id": "sub_pw_1",
            "role": "general",
            "brief": "Refactor module",
            "profile": "qwen27_local",
            "model": "Qwen3-27B",
            "is_hosted": False,
            "status": "running",
        })
        core.STATE.note_event("subagent_step", {
            "event": "subagent_step",
            "run_id": "dplan_pw",
            "child_id": "sub_pw_1",
            "step_index": 1,
            "action": "edit",
            "summary": "updated app.py",
            "status": "running",
        })
        core.STATE.note_event("subagent_swap", {
            "event": "subagent_swap",
            "run_id": "dplan_pw",
            "from_state": "SUSPENDING_PARENT",
            "to_state": "PARENT_UNLOADED",
            "unloaded_model": "Qwen3.5-35B-A3B",
            "loaded_model": "Qwen3-27B",
        })
        time.sleep(0.25)

    monkeypatch.setattr(gui_jobs, "run_auto", fake_run_auto)

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, url, errors)

            # 1. Blocked prompt -> Run Preflight card shows blockers and disables Approve & Run
            page.locator("#input").fill(
                "Have local Qwen 35B orchestrate and delegate to NonExistentProfile."
            )
            page.locator("#sendBtn").click()
            page.wait_for_selector("#runPreflightCard", state="visible", timeout=5000)
            page.wait_for_selector("#delegationBlockers", state="visible", timeout=5000)
            assert page.locator("#approvePreflightBtn").is_disabled() is True
            page.locator("#cancelPreflightBtn").click()
            page.wait_for_selector("#runPreflightCard", state="detached", timeout=5000)

            # 2. Valid multi-profile prompt -> Run Preflight card shows roster + Approve & Run
            page.locator("#input").fill(
                "Refactor the project in stages. Have local Qwen 35B orchestrate and "
                "delegate to Qwen 27B on local Strata. Have hosted Gemini Hydrogen "
                "review at low effort. Run the project checks."
            )
            page.locator("#sendBtn").click()
            page.wait_for_selector("#runPreflightCard", state="visible", timeout=5000)
            card_txt = page.locator("#runPreflightCard").inner_text()
            assert "qwen35_local" in card_txt
            assert "qwen27_local" in card_txt
            assert "gemini_hydrogen" in card_txt
            assert page.locator("#approvePreflightBtn").is_disabled() is False
            page.locator("#approvePreflightBtn").click()

            # 3. Live inline subagent card appears from SSE events
            page.wait_for_selector(
                "#liveInlineCard .inline-subagent-tree [data-child-id='sub_pw_1']",
                state="visible",
                timeout=8000,
            )
            inline_txt = page.locator("#liveInlineCard .inline-subagent-tree").inner_text()
            assert "Qwen3-27B" in inline_txt
            assert "sub_pw_1" in inline_txt

            # 4. Open Agents dialog -> inspect child, cancel child, verify status badge
            page.locator("#agentsBtn").click()
            page.wait_for_selector(
                ".overlay .modal [data-child-id='sub_pw_1']",
                state="visible",
                timeout=5000,
            )
            row = page.locator(".overlay .modal [data-child-id='sub_pw_1']")
            row.locator("button", has_text="Cancel").click()
            page.wait_for_function(
                """() => {
                    const el = document.querySelector(".overlay .modal [data-child-id='sub_pw_1']");
                    return el && el.getAttribute('data-status') === 'cancelled';
                }""",
                timeout=5000,
            )
            row.locator("button", has_text="Inspect").click()
            page.wait_for_selector(".child-inspect-body", state="visible", timeout=5000)
            assert "sub_pw_1" in page.locator(".child-inspect-body").inner_text()
            page.locator(".overlay .modal button", has_text="Close").last.click()
            page.locator(".overlay .modal button", has_text="Close").first.click()
            page.close()
        finally:
            browser.close()

    assert errors == [], errors
    assert len(launched) == 1
    assert launched[0]["allow_subagents"] is True
    assert launched[0]["auto_route_allow_hosted"] is True
    assert launched[0]["has_plan"] is True
    # Global config never mutated
    assert cfg.allow_subagents is False
    assert cfg.auto_route_allow_hosted is False
    _clear_child_state()


def test_gui_static_js_cleanliness():
    for rel in ("views/agents.js", "views/chat.js"):
        lines = (STATIC / rel).read_text(encoding="utf-8").splitlines()
        code = "\n".join(ln for ln in lines if not ln.lstrip().startswith("//"))
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            assert banned not in code, f"{rel} must not contain {banned}"


# --------------------------------------------------------------------------- #
# 4. TUI: /agents inspect, cancel, cancel all, retry, followup (EN/ES)
# --------------------------------------------------------------------------- #


def test_tui_agents_commands_en_es_and_cross_project_refusal(tmp_path, monkeypatch):
    proj_a = tmp_path / "tui_proj_a"
    proj_b = tmp_path / "tui_proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    cfg = _multi_profile_cfg(allow_subagents=True, allow_write=True)

    # Seed persisted child sessions in proj_a and proj_b
    with session_store.SessionStore(proj_a) as st_a:
        st_a.create_session(
            title="Investigate parser",
            mode="task",
            session_id="sub_a_done",
            metadata={"subagent": True, "role": "explore", "profile": "qwen27_local", "model": "Qwen3-27B"},
        )
        st_a.append_turn("sub_a_done", "user", "Investigate parser")
        st_a.append_turn("sub_a_done", "assistant", "Parser is clean.")

    with session_store.SessionStore(proj_b) as st_b:
        st_b.create_session(
            title="Other project child",
            mode="task",
            session_id="sub_b_secret",
            metadata={"subagent": True, "role": "explore", "profile": "qwen27_local", "model": "Qwen3-27B"},
        )

    # Also write live subagent events in proj_a's events.jsonl
    ev_dir = proj_a / ".pedacito"
    ev_dir.mkdir(parents=True, exist_ok=True)
    ev_lines = [
        json.dumps({
            "event": "subagent_start", "ts": 100.0, "run_id": "r1",
            "child_id": "sub_a_run", "role": "general", "brief": "Update utils",
            "profile": "qwen35_local", "model": "Qwen3.5-35B-A3B", "status": "running",
        }),
        json.dumps({
            "event": "subagent_start", "ts": 101.0, "run_id": "r1",
            "child_id": "sub_a_fail", "role": "verifier", "brief": "Audit utils",
            "profile": "gemini_hydrogen", "model": "gemini-4-hydrogen", "status": "running",
        }),
        json.dumps({
            "event": "subagent_finished", "ts": 102.0, "run_id": "r1",
            "child_id": "sub_a_fail", "role": "verifier", "profile": "gemini_hydrogen",
            "model": "gemini-4-hydrogen", "ok": False, "status": "failed",
            "error": "timeout", "files_touched": ["utils.py"],
        }),
    ]
    (ev_dir / "events.jsonl").write_text("\n".join(ev_lines) + "\n", encoding="utf-8")

    sess = TuiSession(proj_a, cfg, headless=True, lang="en")
    try:
        # List
        assert sess.handle_line("/agents") is True
        txt = "\n".join(m[1] for m in sess.transcript)
        assert "sub_a_done" in txt and "sub_a_run" in txt and "sub_a_fail" in txt

        # Inspect
        sess.handle_line("/agents inspect sub_a_done")
        assert "Parser is clean." in sess.transcript[-1][1]

        # Cancel one active child (preserves siblings)
        sess.handle_line("/agents cancel sub_a_run")
        assert "sub_a_run" in sess.transcript[-1][1]
        assert "siblings preserved" in sess.transcript[-1][1]

        # Cancel all when another active child exists
        sess._tui_child_store()["sub_a_run2"] = {
            "child_id": "sub_a_run2", "role": "explore", "brief": "Scan tests",
            "model": "Qwen3-27B", "status": "running",
        }
        sess.handle_line("/agents cancel all")
        assert "Cancelled 1 active" in sess.transcript[-1][1]

        # Retry failed & Follow-up completed
        from pedacito.tools import execution as exec_mod
        dispatched = []

        def fake_dispatch(idx, c, client, args):
            dispatched.append(dict(args))
            return "TUI CHILD OK"

        monkeypatch.setattr(exec_mod, "tool_task_dispatch", fake_dispatch)
        monkeypatch.setattr(sess, "_ensure_backend", lambda: (SimpleNamespace(), None, None))

        sess.handle_line("/agents retry sub_a_fail")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(dispatched) < 1:
            time.sleep(0.02)
        assert dispatched[0]["role"] == "verifier"

        sess.handle_line("/agents followup sub_a_done Check edge cases")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(dispatched) < 2:
            time.sleep(0.02)
        assert dispatched[1]["session_id"] == "sub_a_done"
        assert dispatched[1]["content"] == "Check edge cases"

        # Cross-project refusal (sub_b_secret belongs to proj_b!)
        # Seed global store pointer to proj_b so cross-project lookup detects it
        with session_store.SessionStore(None) as gst:
            gst.create_session(
                title="Other project child",
                mode="task",
                session_id="sub_b_secret",
                metadata={"subagent": True, "role": "explore"},
            )
            with gst.write_transaction():
                gst._conn.execute(
                    "UPDATE sessions SET project_root = ? WHERE session_id = ?",
                    (proj_b.as_posix(), "sub_b_secret"),
                )
        sess.handle_line("/agents inspect sub_b_secret")
        assert "Refused cross-project" in sess.transcript[-1][1]
        sess.handle_line("/agents followup sub_b_secret steal")
        assert "Refused cross-project" in sess.transcript[-1][1]

        # Spanish parity check
        sess.handle_line("/lang es")
        sess.handle_line("/agents")
        assert "Subagentes" in sess.transcript[-1][1]
        sess.handle_line("/agents inspect sub_b_secret")
        assert "Rechazado" in sess.transcript[-1][1]
    finally:
        sess.close()


# --------------------------------------------------------------------------- #
# 5. Gate G (9H) Regressions: Live Scheduler Cancel & run_auto Preflight Grants
# --------------------------------------------------------------------------- #


def test_gate_g_9h_gui_and_tui_cancel_invoke_live_scheduler_hooks(gui, tmp_path, monkeypatch):
    """GUI /api/agents/<id>/cancel, /api/agents/cancel-all, and TUI /agents cancel
    must invoke subagent.cancel_active_child / subagent.cancel_all_active_children
    so live SubagentScheduler child cancel_events are actually set."""
    import threading
    from pedacito import subagent

    _clear_child_state()
    proj = tmp_path / "proj_live_cancel"
    cfg = _setup_multi_project(gui, proj, _multi_profile_cfg(allow_subagents=True, allow_write=True))

    ev_1 = threading.Event()
    ev_2 = threading.Event()
    calls_one: list[str] = []
    calls_all: list[str] = []

    def _cancel_one(cid: str) -> bool:
        calls_one.append(cid)
        if cid in ("sub_live_1", "sub_tui_1"):
            ev_1.set()
            return True
        if cid in ("sub_live_2", "sub_tui_2"):
            ev_2.set()
            return True
        return False

    def _cancel_all(root=None):
        calls_all.append("all")
        ev_1.set()
        ev_2.set()
        return ["sub_live_2"]

    monkeypatch.setattr(subagent, "cancel_active_child", _cancel_one, raising=False)
    monkeypatch.setattr(subagent, "cancel_all_active_children", _cancel_all, raising=False)

    job = core.STATE.begin_job("auto", "live cancel test")
    assert job is not None
    try:
        core.STATE.note_event("subagent_start", {
            "child_id": "sub_live_done", "role": "explore", "brief": "done",
            "model": "Qwen3-27B", "status": "running",
        })
        core.STATE.note_event("subagent_finished", {
            "child_id": "sub_live_done", "role": "explore", "model": "Qwen3-27B",
            "ok": True, "status": "done",
        })
        core.STATE.note_event("subagent_start", {
            "child_id": "sub_live_1", "role": "general", "brief": "worker 1",
            "model": "Qwen3-27B", "status": "running",
        })
        core.STATE.note_event("subagent_start", {
            "child_id": "sub_live_2", "role": "general", "brief": "worker 2",
            "model": "Qwen3-27B", "status": "running",
        })

        st1, b1 = gui.post("/api/agents/sub_live_1/cancel", {})
        assert st1 == 200 and b1["cancelled"] is True
        assert calls_one == ["sub_live_1"]
        assert ev_1.is_set() is True
        assert ev_2.is_set() is False

        st_all, b_all = gui.post("/api/agents/cancel-all", {})
        assert st_all == 200
        assert calls_all == ["all"]
        assert ev_2.is_set() is True
        assert "sub_live_done" in b_all["preserved_ids"]
    finally:
        core.STATE.end_job(job, "")
        _clear_child_state()

    # TUI /agents cancel <id> and /agents cancel all
    ev_1.clear()
    ev_2.clear()
    calls_one.clear()
    calls_all.clear()
    sess = TuiSession(proj, cfg, headless=True, lang="en")
    try:
        sess._tui_child_store()["sub_tui_1"] = {
            "child_id": "sub_tui_1", "role": "general", "brief": "tui 1",
            "model": "Qwen3-27B", "status": "running",
        }
        sess._tui_child_store()["sub_tui_2"] = {
            "child_id": "sub_tui_2", "role": "general", "brief": "tui 2",
            "model": "Qwen3-27B", "status": "running",
        }
        sess.handle_line("/agents cancel sub_tui_1")
        assert calls_one == ["sub_tui_1"]
        assert ev_1.is_set() is True
        assert ev_2.is_set() is False

        sess.handle_line("/agents cancel all")
        assert calls_all == ["all"]
        assert ev_2.is_set() is True
    finally:
        sess.close()


def test_gate_g_9h_run_auto_preserves_preflight_grants_and_readonly_posture(
    gui, tmp_path, monkeypatch
):
    """run_auto() must NOT unconditionally force allow_write=True / allow_shell=True
    when DelegationRunPlan / preflight grants or safe_mode / plan posture is active."""
    import contextlib
    from pedacito import leases

    proj = tmp_path / "proj_auto_grants"
    base_cfg = _multi_profile_cfg(allow_subagents=False, allow_write=False, allow_shell=False)
    _setup_multi_project(gui, proj, base_cfg, git_init=True)

    seen_runs: list[dict] = []

    class _DummyLease:
        def release(self):
            pass

    class _DummyMgr:
        def acquire(self, *a, **kw):
            return _DummyLease()

    @contextlib.contextmanager
    def _fake_session(p, job, **kw):
        p.client = SimpleNamespace(
            cfg=p.cfg, site="", stream_callback=None, echo_stream=False,
            stats={"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "seconds": 0.0},
            warmup=lambda: None, cancel=lambda: None,
        )
        yield SimpleNamespace(end_stream=lambda: None)

    monkeypatch.setattr(leases, "default_lease_manager", lambda: _DummyMgr())
    monkeypatch.setattr(gui_jobs, "_evict_other_servers", lambda cfg: None)
    monkeypatch.setattr(gui_jobs, "session", _fake_session)
    monkeypatch.setattr(gui_jobs, "_ensure_index", lambda job: None)
    monkeypatch.setattr(gui_jobs, "_refresh_index", lambda p: None)

    def _fake_cmd_auto(ns, cfg, client, idx, root):
        seen_runs.append({
            "allow_subagents": bool(cfg.allow_subagents),
            "allow_write": bool(cfg.allow_write),
            "allow_shell": bool(cfg.allow_shell),
            "safe_mode": bool(cfg.safe_mode),
            "permission_mode": str(getattr(cfg, "permission_mode", "")),
        })
        return 0

    monkeypatch.setattr(gui_jobs.cli_mod, "_cmd_auto", _fake_cmd_auto)

    # 1. Preflight grants with allow_write=True ONLY (allow_shell omitted/False):
    #    run_auto must preserve allow_shell=False!
    prompt = (
        "Refactor the project in stages. Have local Qwen 35B orchestrate and "
        "delegate to Qwen 27B. Have hosted Gemini Hydrogen review at low effort."
    )
    st_pf, pf = gui.post("/api/delegation/preflight", {"prompt": prompt})
    assert st_pf == 200 and pf["valid"] is True

    st_run, run_body = gui.post("/api/auto", {
        "text": prompt,
        "delegation_plan_id": pf["plan_id"],
        "approved_grants": {
            "allow_subagents": True,
            "auto_route_allow_hosted": True,
            "allow_write": True,
        },
        "force_auto": True,
    })
    assert st_run == 202 and run_body["ok"] is True

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not seen_runs:
        if core.STATE.job is None or not core.STATE.job.active:
            break
        time.sleep(0.02)
    while core.STATE.job is not None and core.STATE.job.active:
        time.sleep(0.02)

    assert len(seen_runs) == 1, f"run_auto did not invoke _cmd_auto; messages={core.STATE.messages!r}"
    assert seen_runs[0]["allow_subagents"] is True
    assert seen_runs[0]["allow_write"] is True
    assert seen_runs[0]["allow_shell"] is False

    # 2. Empty preflight grants ({}): both allow_write and allow_shell remain False
    seen_runs.clear()
    job2 = core.STATE.begin_job("auto", "empty grants")
    assert job2 is not None
    try:
        gui_jobs.run_auto(job2, {"text": "check", "_delegation_grants": {}, "force_auto": True})
    finally:
        core.STATE.end_job(job2, "")
    assert seen_runs[-1]["allow_write"] is False
    assert seen_runs[-1]["allow_shell"] is False

    # 3. safe_mode=True: run_auto must NOT force allow_write or allow_shell
    _setup_multi_project(
        gui, proj,
        _multi_profile_cfg(safe_mode=True, allow_write=False, allow_shell=False),
        git_init=False,
    )
    seen_runs.clear()
    job3 = core.STATE.begin_job("auto", "safe mode")
    assert job3 is not None
    try:
        gui_jobs.run_auto(job3, {"text": "check safe", "force_auto": True})
    finally:
        core.STATE.end_job(job3, "")
    assert seen_runs[-1]["allow_write"] is False
    assert seen_runs[-1]["allow_shell"] is False

    # 4. permission_mode="plan": run_auto must NOT force allow_write or allow_shell
    plan_cfg = _multi_profile_cfg(allow_write=False, allow_shell=False)
    plan_cfg.permission_mode = "plan"
    _setup_multi_project(gui, proj, plan_cfg, git_init=False)
    seen_runs.clear()
    job4 = core.STATE.begin_job("auto", "plan posture")
    assert job4 is not None
    try:
        gui_jobs.run_auto(job4, {"text": "check plan", "force_auto": True})
    finally:
        core.STATE.end_job(job4, "")
    assert seen_runs[-1]["allow_write"] is False
    assert seen_runs[-1]["allow_shell"] is False
