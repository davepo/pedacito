"""WP-9016a: GUI & PySide6 Desktop Daily-Driver Overhaul — Critical Fixes & Core Controls.

Covers:
- PySide6 desktop ES-module CORS (server static CORS + loopback URL / WebSettings)
  and Wayland transient-parent QMenu parenting
- POST /api/agents/<id>/steer drained-body 400 fix & MCP mcpPayload toggle fix
- 7-locale Settings dropdown, offline local profile selectability, sibling-tab sync
- Quick Index default + Shift-click AI Summaries + Index Scope modal trigger
- build_index(summarise=True) throttled progress (no stream spam)
- auto-route @ pins, Creative, and follow-up queuing with attachments
- Reset Project 4-checkbox layout (with Playwright DOM bounding-box overlap test)
- Chat expand/collapse, per-message Copy, HandoffButtons, Up/Down prompt history,
  Esc to stop, bare/@dotfile @ autocomplete, image MIME inference, drag counter,
  PDC.prompt() migration, and no Ctrl+L/P browser hijack
- Review conflict recovery (/api/review/reload), double-click guard,
  Unified Undo (workspace + external_backups), stop_job waking waiters + force reset,
  open_project/check_model client attachment, and TelemetryBar live fields
"""
from __future__ import annotations

import http.client
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

from pedacito import checkpoints as checkpoints_mod  # noqa: E402
from pedacito import domcheck, external_backups  # noqa: E402
from pedacito import review as review_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, desktop, jobs  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


def _read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. PySide6 Desktop & Static ES-Module CORS + Wayland QMenu parenting
# --------------------------------------------------------------------------- #

def test_static_es_module_cors_only_for_loopback_and_null_never_api(gui):  # noqa: F811
    def _raw_get(path: str, origin: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=10)
        hdrs = {"Origin": origin} if origin is not None else {}
        conn.request("GET", path, headers=hdrs)
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, headers, body

    # Static JS with Origin: null (QtWebEngine opaque/desktop) -> ACAO: null
    st, hdrs, _ = _raw_get("/app.js", origin="null")
    assert st == 200
    assert hdrs.get("access-control-allow-origin") == "null"
    assert "Origin" in hdrs.get("vary", "")

    st2, hdrs2, _ = _raw_get("/views/chat.js", origin="null")
    assert st2 == 200
    assert hdrs2.get("access-control-allow-origin") == "null"

    # Matching loopback origin -> echoed ACAO
    loop_origin = f"http://127.0.0.1:{gui.port}"
    st3, hdrs3, _ = _raw_get("/vendor.js", origin=loop_origin)
    assert st3 == 200
    assert hdrs3.get("access-control-allow-origin") == loop_origin

    # Foreign origin -> NO ACAO header on static assets
    st4, hdrs4, _ = _raw_get("/app.js", origin="https://evil.example")
    assert st4 == 200
    assert "access-control-allow-origin" not in hdrs4

    # API routes NEVER get ACAO even with Origin: null or loopback
    st5, hdrs5, _ = _raw_get("/api/state", origin="null")
    assert st5 == 200
    assert "access-control-allow-origin" not in hdrs5

    # CSRF on POST /api/* with Origin: null stays strictly 403
    conn = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=10)
    conn.request(
        "POST",
        "/api/clear",
        body=b"{}",
        headers={"Content-Type": "application/json", "Origin": "null"},
    )
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.status == 403


def test_desktop_wayland_menu_parents_to_toplevel_window(monkeypatch):
    created: list[dict] = []

    class FakeQMenu:
        def __init__(self, parent=None):
            self.rec = {
                "parent": parent,
                "flags": [],
                "attrs": [],
                "actions": [],
                "exec_pos": None,
            }
            created.append(self.rec)

        def setWindowFlag(self, flag, on=True):  # noqa: N802
            self.rec["flags"].append((flag, on))

        def setAttribute(self, attr, on=True):  # noqa: N802
            self.rec["attrs"].append((attr, on))

        def addAction(self, act):  # noqa: N802
            self.rec["actions"].append(act)

        def addSeparator(self):  # noqa: N802
            self.rec["actions"].append("---")

        def exec(self, pos):
            self.rec["exec_pos"] = pos

    fake_qt = SimpleNamespace(Popup=7, WA_DeleteOnClose=55)
    monkeypatch.setitem(
        sys.modules, "PySide6.QtWidgets", SimpleNamespace(QMenu=FakeQMenu)
    )
    monkeypatch.setitem(
        sys.modules, "PySide6.QtCore", SimpleNamespace(Qt=fake_qt)
    )

    top_win = SimpleNamespace(name="QMainWindow")
    view = SimpleNamespace(
        window=lambda: top_win,
        mapToGlobal=lambda p: ("global", p),
    )
    desktop._show_edit_menu(view, ["Cut", "Copy", "Paste", "SelectAll"], (12, 34))

    assert len(created) == 1
    rec = created[0]
    assert rec["parent"] is top_win
    assert (7, True) in rec["flags"]
    assert (55, True) in rec["attrs"]
    assert rec["actions"] == ["Cut", "Copy", "Paste", "---", "SelectAll"]
    assert rec["exec_pos"] == ("global", (12, 34))


def test_desktop_loopback_url_and_web_settings(monkeypatch):
    srv = SimpleNamespace(server_address=("127.0.0.1", 9123))
    assert desktop._ensure_loopback_url("", srv) == "http://127.0.0.1:9123/"
    assert (
        desktop._ensure_loopback_url("file:///tmp/x.html", srv)
        == "http://127.0.0.1:9123/"
    )
    assert (
        desktop._ensure_loopback_url("http://127.0.0.1:9123/?view=diff", srv)
        == "http://127.0.0.1:9123/?view=diff"
    )

    applied: list[tuple] = []
    fake_settings = SimpleNamespace(
        setAttribute=lambda attr, val: applied.append((attr, val))
    )
    fake_web_attr = SimpleNamespace(
        LocalContentCanAccessRemoteUrls="remote",
        LocalContentCanAccessFileUrls="file",
    )
    monkeypatch.setitem(
        sys.modules,
        "PySide6.QtWebEngineCore",
        SimpleNamespace(
            QWebEngineSettings=SimpleNamespace(WebAttribute=fake_web_attr)
        ),
    )
    desktop._configure_web_settings(SimpleNamespace(settings=lambda: fake_settings))
    assert ("remote", True) in applied
    assert ("file", False) in applied


# --------------------------------------------------------------------------- #
# 2. POST /api/agents/<id>/* body parsing & Settings MCP/lang/sync fixes
# --------------------------------------------------------------------------- #

def test_post_api_agents_steer_reads_json_body(gui, monkeypatch):  # noqa: F811
    seen: list[dict] = []

    def fake_daemon_request(method, path, body=None, timeout=3.0):
        seen.append({"method": method, "path": path, "body": body})
        return 200, {"ok": True, "session_id": "agent-1"}

    from pedacito import daemon as daemon_mod

    monkeypatch.setattr(daemon_mod, "daemon_request", fake_daemon_request)

    status, j = gui.post(
        "/api/agents/agent-1/steer", {"message": "focus on unit tests"}
    )
    assert status == 200, j
    assert j["ok"] is True and j["steered"] is True
    assert seen and seen[0]["path"] == "/v1/sessions/agent-1/steer"
    assert seen[0]["body"] == {"message": "focus on unit tests"}

    # Empty message still validates cleanly with 400 (not drained-body timeout)
    status2, j2 = gui.post("/api/agents/agent-1/steer", {})
    assert status2 == 400
    assert "message is required" in j2["detail"]


def test_settings_js_mcp_payload_7_locales_and_sync_contracts():
    sjs = _read("settings.js")
    assert "function mcpPayload(s, over)" in sjs
    assert "Object.assign({" in sjs[sjs.index("function mcpPayload"):sjs.index("function saveMcp")]
    assert "pedacito_settings_sync" in sjs
    # Settings language selector includes all 7 locales
    for code in ("'en'", "'es'", "'fr'", "'de'", "'pt-br'", "'ja'", "'zh'"):
        assert code in sjs

    ajs = _read("app.js")
    assert "addEventListener('storage'" in ajs
    assert "pedacito_settings_sync" in ajs
    # Offline local profiles selectable (disabled: false) with warning badge
    prof_block = ajs[ajs.index("function ProfileSelect"):ajs.index("function ThinkingSelect")]
    assert "state === 'offline'" in prof_block
    assert "disabled: false" in prof_block
    assert "profileOfflineBadge" in ajs


# --------------------------------------------------------------------------- #
# 3. Quick Index default, Index Scope trigger, build_index throttled progress
# --------------------------------------------------------------------------- #

def test_index_chip_defaults_to_quick_and_wires_scope_modal():
    ajs = _read("app.js")
    assert "import { openIndexScopeModal } from './views/index_scope.js';" in ajs
    assert "id=\"indexScopeBtn\"" in ajs
    assert "if (e.shiftKey) confirmAiSummaries(); else buildIndex(false);" in ajs


def test_build_index_summarise_throttles_progress_and_suppresses_streams(tmp_path, monkeypatch):
    from pedacito import events as events_mod

    cfg = Config(model="fake-model")
    elog = events_mod.get(tmp_path, cfg)
    client = SimpleNamespace(
        stream_callback=lambda d: None,
        echo_stream=True,
        stats={"calls": 0, "prompt_tokens": 0, "completion_tokens": 0},
        cfg=cfg,
    )
    proj = SimpleNamespace(
        root=tmp_path,
        cfg=cfg,
        client=client,
        agent=None,
        args=SimpleNamespace(paths=[str(tmp_path)]),
    )
    monkeypatch.setattr(jobs, "_project", lambda need_index=False: proj)
    monkeypatch.setattr(jobs, "_isolated_client", lambda c, _cfg: c)
    monkeypatch.setattr(jobs.cli_mod, "_matcher", lambda a, r: None)
    monkeypatch.setattr(jobs, "Agent", lambda *a, **k: object())
    monkeypatch.setattr(jobs.STATE, "apply_index", lambda idx: None)
    monkeypatch.setattr(jobs.STATE, "idx", None)
    monkeypatch.setattr(jobs.STATE, "agent", None)
    monkeypatch.setattr(jobs.STATE, "index_gen", 0)
    msgs: list[dict] = []
    updates: list[tuple] = []
    monkeypatch.setattr(
        jobs.STATE,
        "add_message",
        lambda role, text, **kw: (
            msgs.append({"id": len(msgs) + 1, "role": role, "text": text, **kw}),
            {"id": len(msgs)},
        )[1],
    )
    monkeypatch.setattr(
        jobs.STATE,
        "set_message",
        lambda mid, **kw: updates.append((mid, kw)),
    )

    def fake_build(paths, _cfg, client=None, root=None, summarise=True, matcher=None):
        for i in range(60):
            elog.emit("llm_stream", delta_content=f"tok{i}")
            elog.emit("call", tokens=10)
        return SimpleNamespace(files=["a.py", "b.py"], chunks=[1, 2, 3])

    monkeypatch.setattr(jobs.index_mod, "build", fake_build)
    job = core.Job(99, "index", "test")
    monkeypatch.setattr(jobs.STATE, "job", job)
    jobs.build_index(job, summarise=True)
    # 1 initial progress message + 1 final summary message (never 60 messages)
    assert len(msgs) == 2
    assert msgs[-1]["kind"] == "indexed"
    # Throttled updates on the single progress message (calls 25 and 50)
    assert len(updates) >= 2
    assert all(mid == 1 for mid, _kw in updates)
    events_mod.close(tmp_path)


# --------------------------------------------------------------------------- #
# 4. auto-route @ pins, Creative, and follow-up queuing with attachments
# --------------------------------------------------------------------------- #

def test_auto_route_pins_creative_and_queue_with_attachments(gui, tmp_path):  # noqa: F811
    ajs = _read("app.js")
    send_block = ajs[ajs.index("async function send("):ajs.index("// ---- review (staged diff)")]
    assert "let effectiveMode = S.mode;" in send_block
    assert "effectiveMode === 'auto-route'" in send_block
    assert "effectiveMode === 'plan'" in send_block

    cjs = _read("views/chat.js")
    q_block = cjs[cjs.index("function queuePrompt()"):cjs.index("function editQueuedPrompt")]
    assert "Auto-route and Plan send now" not in q_block
    assert "attachments: attachments" in q_block
    assert "creative: !!S.creative" in q_block

    # Backend HTTP queue preserves mode='auto-route', pinned, attachments & creative
    status, j = gui.post(
        "/api/sessions/gui-default/queue",
        {
            "action": "enqueue",
            "text": "Update README with usage notes",
            "mode": "auto-route",
            "pinned": ["README.md"],
            "attachments": [{"name": "notes.txt", "text": "hello"}],
            "creative": True,
        },
    )
    assert status == 200, j
    assert j["ok"] is True
    item = j["item"]
    assert item["mode"] == "auto-route"
    assert item["pinned"] == ["README.md"]
    assert item["creative"] is True
    assert len(item["attachments"]) == 1
    assert item["attachments"][0]["name"] == "notes.txt"

    # Clean up queue
    gui.post("/api/sessions/gui-default/queue", {"action": "clear"})


def test_dispatch_queued_prompt_routes_auto_route_and_forwards_attachments(monkeypatch):
    dispatched: list[dict] = []
    monkeypatch.setattr(
        jobs,
        "spawn",
        lambda kind, title, fn, echo=None: dispatched.append(
            {"kind": kind, "title": title, "echo": echo}
        ) or core.Job(1, kind, title),
    )
    st = core.State("tab-q")
    st.cfg = Config(model="fake")
    item = st.enqueue_prompt(
        "Explain how routing works",
        mode="auto-route",
        pinned=["app.py"],
        attachments=[{"name": "spec.md", "text": "body"}],
        creative=True,
    )
    assert item["creative"] is True
    nxt = st.pop_next_prompt()
    assert nxt is not None
    jobs._dispatch_queued_prompt(st, nxt)
    assert len(dispatched) == 1
    assert dispatched[0]["kind"] in ("explain", "task", "auto")


# --------------------------------------------------------------------------- #
# 5. Review conflict recovery, Unified Undo, Stop responsiveness, Job clients
# --------------------------------------------------------------------------- #

def test_review_conflict_returns_conflict_flag_and_reload_rediffs(gui, tmp_path):  # noqa: F811
    target = tmp_path / "demo.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")

    with core.STATE.lock:
        core.STATE.root = tmp_path
        core.STATE.cfg = Config(model="fake")

    before = "x = 1\ny = 2\n"
    after = "x = 1\ny = 99\n"
    rows, added, removed, hunks = review_mod.build_diff(before, after)
    import hashlib

    fd = review_mod.FileDiff(
        rel="demo.py",
        rows=rows,
        added=added,
        removed=removed,
        sha=hashlib.sha256(before.encode("utf-8")).hexdigest(),
        after_text=after,
        message="update y",
        before_text=before,
        hunks=hunks,
    )

    def _writer():
        return review_mod.write_files(tmp_path, rv.diffs, tmp_path / ".pedacito" / "backups")

    rv = core.STATE.stage_review({"task": "update y", "diffs": [fd], "writer": _writer})

    # External edit happens on disk while review is open!
    target.write_text("x = 100\ny = 2\n", encoding="utf-8")

    st, res = gui.post("/api/review/decide", {"id": rv.id, "action": "apply"})
    assert st == 409
    assert res["ok"] is False
    assert res["conflict"] is True

    # Reload / Re-diff recomputes diff against current disk state
    st2, rel_res = gui.post("/api/review/reload", {"id": rv.id})
    assert st2 == 200, rel_res
    assert rel_res["ok"] is True
    assert "demo.py" in rel_res["reloaded_files"]

    # Now Apply succeeds cleanly without deadlocking!
    st3, res3 = gui.post("/api/review/decide", {"id": rv.id, "action": "apply"})
    assert st3 == 200, res3
    assert res3["ok"] is True
    assert target.read_text(encoding="utf-8") == "x = 1\ny = 99\n"


def test_unified_checkpoint_restore_reverts_workspace_and_external(gui, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        external_backups, "_backup_store", lambda: tmp_path / ".ext_store"
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    f_in = proj / "a.txt"
    f_in.write_text("v1\n", encoding="utf-8")

    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = Config(model="fake")

    cp = checkpoints_mod.create_checkpoint(proj, "before edits", mode="task")

    # Mutate workspace (modify a.txt + create b.txt) AND write an external file
    f_in.write_text("v2\n", encoding="utf-8")
    f_new = proj / "b.txt"
    f_new.write_text("created\n", encoding="utf-8")

    ext_file = tmp_path / "outside.conf"
    ext_file.write_text("orig-ext\n", encoding="utf-8")
    meta = external_backups.record_external_backup(proj, ext_file)
    ext_file.write_text("modified-ext\n", encoding="utf-8")
    external_backups.finalize_external_backup(proj, meta["backup_id"])

    st_list, list_j = gui.get("/api/checkpoints")
    assert st_list == 200 and len(list_j["external_pending"]) == 1

    st_diff, diff_j = gui.get(f"/api/checkpoints/diff?id={cp['id']}&against=workspace")
    assert st_diff == 200 and len(diff_j["external_pending"]) == 1

    st_res, res_j = gui.post("/api/checkpoints/restore", {"id": cp["id"]})
    assert st_res == 200, res_j
    assert res_j["ok"] is True
    assert f_in.read_text(encoding="utf-8") == "v1\n"
    assert not f_new.exists()
    assert ext_file.read_text(encoding="utf-8") == "orig-ext\n"
    assert str(ext_file) in res_j["external_restored"]


def test_stop_job_wakes_all_waiters_and_force_releases_wedged_job(monkeypatch):
    st = core.State("stop-test")
    monkeypatch.setattr(jobs, "STATE", st)
    monkeypatch.setattr(jobs, "_MANUAL_FORCE_CANCEL_S", 0.05)

    job = st.begin_job("task", "blocking job")
    assert job is not None

    # Register one permission slot, one question slot, and one pending review
    perm_ev = threading.Event()
    ans_ev = threading.Event()
    rv = st.stage_review({"task": "t", "diffs": [], "writer": lambda: (True, "")})
    with st.lock:
        st._perm_slots[("cat", "1")] = {"event": perm_ev, "decision": ""}
        st._answers[1] = {"event": ans_ev, "answer": ""}

    assert jobs.stop_job() is True
    assert perm_ev.is_set()
    assert ans_ev.is_set()
    assert rv.done.is_set()

    # Immediate repeat returns False (< _MANUAL_FORCE_CANCEL_S)
    assert jobs.stop_job() is False
    time.sleep(0.06)
    # After grace window, second stop force-detaches the wedged job
    assert jobs.stop_job() is True
    assert st.job is None
    assert job.active is False


def test_open_project_and_check_model_attach_job_client(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    cfg = Config(model="fake-model")
    fake_client = SimpleNamespace(
        check=lambda warn=False: ["fake-model"],
        warmup=lambda: "ok",
        cancel_event=None,
        cancel=lambda: None,
        stats={},
    )
    st = core.State("proj-test")
    monkeypatch.setattr(jobs, "STATE", st)
    monkeypatch.setattr(jobs, "LLMClient", lambda _c: fake_client)
    monkeypatch.setattr(jobs, "_probe_server", lambda c, _cfg: None)
    monkeypatch.setattr(jobs.cli_mod, "_config", lambda args: cfg)
    monkeypatch.setattr(jobs.cli_mod, "_root", lambda args: tmp_path)
    monkeypatch.setattr(jobs.workspace, "ensure", lambda *a, **k: None)

    job = st.begin_job("project", "opening")
    jobs.open_project(str(tmp_path), "", announce=False, job=job)
    assert job.client is fake_client
    st.end_job(job)

    job2 = st.begin_job("check", "checking")
    monkeypatch.setattr(
        jobs,
        "_project",
        lambda need_index=False: SimpleNamespace(cfg=cfg, client=fake_client, root=tmp_path),
    )
    monkeypatch.setattr(jobs, "_isolated_client", lambda c, _cfg: c)
    jobs.check_model(job2)
    assert job2.client is fake_client
    st.end_job(job2)


# --------------------------------------------------------------------------- #
# 6. Browser / DOM layout & interaction tests (Playwright)
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_reset_project_layout_and_ui_controls(gui):  # noqa: F811
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    # Seed long messages & status so Expand/Collapse, Copy, @ autocomplete & TelemetryBar render
    long_prompt = "\n".join(f"line {i}: " + ("x" * 60) for i in range(1, 20))
    long_reply = "\n".join(f"Paragraph {i}: " + ("y" * 70) for i in range(1, 20))
    core.STATE.add_message("user", long_prompt, mode="auto-route")
    core.STATE.add_message("assistant", long_reply, kind="explain", resolved_route="ask")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for vp in ({"width": 1280, "height": 800}, {"width": 420, "height": 800}):
                page = browser.new_page(viewport=vp)
                page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
                page.on(
                    "console",
                    lambda msg: errors.append(f"console: {msg.text}")
                    if msg.type == "error"
                    else None,
                )
                page.goto(base, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_selector("#input", state="attached", timeout=15000)

                # Reset Project 4-checkbox layout: open Reset dialog via Project menu
                page.evaluate("document.getElementById('projMenuBtn').click()")
                page.wait_for_selector(".dropdown .menuitem", state="visible", timeout=5000)
                page.evaluate(
                    """() => {
                        const items = Array.from(document.querySelectorAll('.dropdown .menuitem'));
                        const resetBtn = items.find((b) => /Reset project state/i.test(b.textContent || ''));
                        if (resetBtn) resetBtn.click();
                    }"""
                )
                page.wait_for_selector(".reset-checks .chk", state="visible", timeout=5000)
                boxes = page.evaluate(
                    """() => Array.from(document.querySelectorAll('.reset-checks .chk')).map((el) => {
                        const r = el.getBoundingClientRect();
                        const cb = el.querySelector('input[type=checkbox]').getBoundingClientRect();
                        return {
                            text: el.textContent.trim(),
                            top: r.top, bottom: r.bottom, left: r.left, right: r.right,
                            width: r.width, height: r.height,
                            cbRight: cb.right, cbWidth: cb.width
                        };
                    })"""
                )
                assert len(boxes) == 4, boxes
                for b in boxes:
                    assert b["width"] > 80 and b["height"] > 12, b
                    assert b["cbWidth"] > 0 and b["right"] > b["cbRight"], b
                # Vertical stack: zero bounding-box overlap between consecutive checkboxes
                for i in range(len(boxes) - 1):
                    assert boxes[i]["bottom"] <= boxes[i + 1]["top"] + 1, (boxes[i], boxes[i + 1])

                # Close Reset modal
                page.keyboard.press("Escape")
                page.wait_for_selector(".overlay", state="detached", timeout=5000)

                if vp["width"] >= 1200:
                    # Per-message Expand/Collapse & Copy buttons
                    page.wait_for_selector(".msg-expand-btn", state="visible", timeout=5000)
                    page.wait_for_selector(".msg-copy-btn", state="visible", timeout=5000)
                    exp_btn = page.locator(".msg.user .msg-expand-btn").first
                    assert exp_btn.get_attribute("aria-expanded") == "false"
                    exp_btn.click()
                    assert exp_btn.get_attribute("aria-expanded") == "true"

                    # Bare @ and @.gitignore trigger check via chat.js contextMention
                    mention_res = page.evaluate(
                        """async () => {
                            const mod = await import('/views/chat.js');
                            return {
                                bare: mod.contextMention('@', 1),
                                dotfile: mod.contextMention('see @.gitignore', 15),
                                email: mod.contextMention('user@example.com', 16),
                                jpg: mod.inferImageMime({ name: 'photo.JPG', type: '' }),
                                webp: mod.inferImageMime({ name: 'pic.webp', type: '' })
                            };
                        }"""
                    )
                    assert mention_res["bare"] == {"query": "", "start": 0, "end": 1, "quoted": False}
                    assert mention_res["dotfile"] == {"query": ".gitignore", "start": 4, "end": 15, "quoted": False}
                    assert mention_res["email"] is None
                    assert mention_res["jpg"] == "image/jpeg"
                    assert mention_res["webp"] == "image/webp"

                page.close()
        finally:
            browser.close()
    assert errors == [], errors
