"""WP-9016b: GUI OpenChamber-Parity Power Features tests.

Covers:
1. Unified Command Palette (Ctrl/Cmd+K, views/palette.js)
2. Inline Live-Streaming Reasoning & Tool-Call Timeline Cards (gui/core.py, gui/jobs.py, views/chat.js)
3. Interactive Streaming Command Runner (POST /api/runner/start, GET /api/runner/stream, POST /api/runner/stop)
4. Workspace File Tree & Line-Numbered Offline Viewer (views/file_viewer.js)
5. Full GFM Markdown + Offline Syntax Highlighting + Code Copy (views/markdown.js)
6. Inline Diff-Review Hunk Comments + Request Revision (POST /api/review/request-revision, views/review.js)
7. Curated Offline MCP Recipes (GET /api/mcp/recipes, POST /api/mcp/recipes/add, settings.js)
8. Custom Slash Prompt Templates (GET /api/commands, views/chat.js)
9. Inline Subagent Tree & Web Attention Alerts (gui/core.py, views/chat.js, app.js)
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

from pedacito import config as config_mod  # noqa: E402
from pedacito import review as review_mod  # noqa: E402
from pedacito.gui import core, jobs, server  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"


def _read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


def _open_proj(gui, proj: Path) -> None:
    gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": 8,
    })
    gui.wait_idle()
    st, body = gui.post("/api/project", {"path": str(proj), "profile": ""})
    assert st in (200, 202) and body["ok"], (st, body)
    gui.wait_idle()
    assert gui.get("/api/state")[1]["root"] == str(proj)


# --------------------------------------------------------------------------- #
# 1. Command Palette & Offline Static Modules
# --------------------------------------------------------------------------- #

def test_new_view_modules_exist_precached_and_clean():
    sw = _read("sw.js")
    for mod in ("markdown.js", "palette.js", "runner_drawer.js", "file_viewer.js"):
        src = _read(f"views/{mod}")
        assert src.strip(), mod
        assert f"/views/{mod}" in sw, mod
        assert "innerHTML" not in src, mod
        assert "window.PDC" not in src, mod
        assert "require(" not in src, mod
        assert "node_modules" not in src, mod

    app_js = _read("app.js")
    assert len(app_js.splitlines()) < 4823
    assert "CommandPalette" in app_js
    assert "cmdPaletteBtn" in app_js
    assert "e.key === 'k' || e.key === 'K'" in app_js

    pal = _read("views/palette.js")
    for expected in (
        "fuzzyScore",
        "thinking_spec",
        "/api/sessions/",
        "openFileViewer",
        "openRunnerDrawer",
        "openIndexScopeModal",
        "clearPlanAction",
        "openExternalRoots",
        "setHighContrast",
    ):
        assert expected in pal, expected


# --------------------------------------------------------------------------- #
# 2. Inline Reasoning, Tool-Call Timeline & Subagent Tree
# --------------------------------------------------------------------------- #

def test_core_and_jobs_record_inline_reasoning_tool_timeline_and_subagents():
    st = core.State(session_id="gui-test-inline", load_global_threads=False)
    job = st.begin_job("task", "test inline cards")
    assert job is not None

    st.note_event("llm_stream", {
        "delta_reasoning": "Let me inspect main.py first.",
        "delta_content": "",
        "phase": "reasoning",
        "tokens_so_far": 12,
        "tok_per_sec": 42.5,
    })
    st.note_event("tool_start", {
        "id": "call_1",
        "tool": "read",
        "args": {"file": "main.py"},
    })
    st.note_event("tool_done", {
        "id": "call_1",
        "tool": "read",
        "ok": True,
        "output_preview": "print('secret sk-1234567890abcdefghij1234567890')",
        "duration_ms": 18,
        "exit_code": 0,
    })
    st.note_event("step", {
        "n": 1,
        "action": "grep",
        "detail": "pattern=foo",
        "obs_chars": 90,
        "preview": "main.py:1:def foo():",
    })
    st.note_event("subagent_started", {
        "session_id": "sub-1",
        "role": "explore",
        "task": "Inspect tests",
    })
    st.note_event("subagent_finished", {
        "session_id": "sub-1",
        "role": "explore",
        "ok": True,
    })

    snap = st.status()
    jdata = snap["job"]
    assert "Let me inspect main.py first." in jdata["reasoning_text"]
    assert len(jdata["tool_timeline"]) == 2
    first_card = jdata["tool_timeline"][0]
    assert first_card["tool"] == "read"
    assert first_card["status"] == "ok"
    assert first_card["exit_code"] == 0
    assert "sk-1234567890abcdefghij1234567890" not in first_card["output_preview"]
    assert len(jdata["subagents"]) == 1
    assert jdata["subagents"][0]["status"] == "done"

    meta = jobs._job_inline_meta(job)
    assert meta["reasoning_text"] == jdata["reasoning_text"]
    assert len(meta["tool_timeline"]) == 2
    assert len(meta["subagents"]) == 1
    assert "reasoning_text" in core._THREAD_MSG_EXTRA_KEYS
    assert "tool_timeline" in core._THREAD_MSG_EXTRA_KEYS
    assert "subagents" in core._THREAD_MSG_EXTRA_KEYS

    st.end_job(job)

    chat_js = _read("views/chat.js")
    for marker in ("ReasoningBlock", "ToolTimelineCard", "SubagentTree", "LiveInlineActivity"):
        assert marker in chat_js, marker


# --------------------------------------------------------------------------- #
# 3. Streaming Command Runner (/api/runner/start, /stream, /stop)
# --------------------------------------------------------------------------- #

def test_runner_stream_executes_streams_and_stops(gui, tmp_path):  # noqa: F811
    proj = tmp_path / "proj_runner"
    proj.mkdir()
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")

    _open_proj(gui, proj)

    # Empty command rejected
    st, body = gui.post("/api/runner/start", {"command": ""})
    assert st == 400 and not body["ok"]

    # Stream a short python command (including a secret that must be redacted)
    cmd = [
        sys.executable, "-c",
        "import sys; print('line1'); print('token sk-1234567890abcdefghijklmnop'); sys.stdout.flush()",
    ]
    st, start_res = gui.post("/api/runner/start", {"command": cmd, "timeout": 15})
    assert st == 202 and start_res["ok"], (st, start_res)
    rid = start_res["id"]

    collected = ""
    offset = 0
    deadline = time.time() + 10.0
    final_stream = None
    while time.time() < deadline:
        st, sres = gui.get(f"/api/runner/stream?id={rid}&offset={offset}")
        assert st == 200 and sres["ok"]
        if sres["chunk"]:
            collected += sres["chunk"]
        offset = sres["next_offset"]
        final_stream = sres
        if not sres["running"]:
            break
        time.sleep(0.05)

    assert final_stream is not None
    assert not final_stream["running"]
    assert final_stream["exit_code"] == 0
    assert "line1" in collected
    assert "sk-1234567890abcdefghijklmnop" not in collected

    # Long command can be stopped cleanly via POST /api/runner/stop
    long_cmd = [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"]
    st, long_res = gui.post("/api/runner/start", {"command": long_cmd, "timeout": 30})
    assert st == 202 and long_res["ok"]
    long_id = long_res["id"]
    time.sleep(0.15)
    st, stop_res = gui.post("/api/runner/stop", {"id": long_id})
    assert st == 200 and stop_res["ok"] and stop_res["stopped"]
    st, after_res = gui.get(f"/api/runner/stream?id={long_id}&offset=0")
    assert st == 200 and not after_res["running"] and after_res["cancelled"]


def test_runner_start_enforces_safe_mode_plan_mode_and_shell_deny(gui, tmp_path):  # noqa: F811
    proj = tmp_path / "proj_runner_sec"
    proj.mkdir()
    (proj / "a.py").write_text("x = 1\n", encoding="utf-8")
    _open_proj(gui, proj)

    with core.STATE.lock:
        cfg = core.STATE.cfg

    # 1. safe_mode blocks execution
    cfg.safe_mode = True
    try:
        st, res = gui.post("/api/runner/start", {"command": [sys.executable, "-c", "print(1)"]})
        assert st == 403 and not res["ok"]
    finally:
        cfg.safe_mode = False

    # 2. permission_mode=plan blocks execution
    orig_mode = cfg.permission_mode
    cfg.permission_mode = "plan"
    try:
        st, res = gui.post("/api/runner/start", {"command": [sys.executable, "-c", "print(1)"]})
        assert st == 403 and not res["ok"]
    finally:
        cfg.permission_mode = orig_mode

    # 3. shell_deny blocks matching command
    orig_deny = cfg.shell_deny
    cfg.shell_deny = ("*dangerous_token*",)
    try:
        st, res = gui.post("/api/runner/start", {"command": "echo dangerous_token"})
        assert st == 403 and not res["ok"]
    finally:
        cfg.shell_deny = orig_deny


# --------------------------------------------------------------------------- #
# 4. Workspace File Tree, File Viewer & Markdown Contracts
# --------------------------------------------------------------------------- #

def test_markdown_and_file_viewer_contracts():
    md_src = _read("views/markdown.js")
    for feature in (
        "highlightCode",
        "CodeBlock",
        "parseTableSeparator",
        "parseListTree",
        "parseLinkAt",
        "isSafeHref",
        "blockquote",
        "md-task",
        "md-copy-btn",
        "`{3,}",
    ):
        assert feature in md_src, feature

    fv_src = _read("views/file_viewer.js")
    for feature in (
        "WorkspaceFilesView",
        "openFileViewer",
        "buildTree",
        "highlightCode",
        "insertFileRef",
        "askAboutSelection",
        "shiftKey",
    ):
        assert feature in fv_src, feature


# --------------------------------------------------------------------------- #
# 5. Inline Diff-Review Hunk Comments + Request Revision
# --------------------------------------------------------------------------- #

def test_review_request_revision_rejects_and_launches_targeted_revision(gui, tmp_path, monkeypatch):  # noqa: F811
    proj = tmp_path / "proj_rev"
    proj.mkdir()
    (proj / "app.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    _open_proj(gui, proj)

    before = "def a():\n    return 1\n"
    after = "def a():\n    return 2\n"
    rows, added, removed, hunks = review_mod.build_diff(before, after)
    diff = review_mod.FileDiff(
        rel="app.py",
        rows=rows,
        added=added,
        removed=removed,
        sha=review_mod._sha(before),
        after_text=after,
        message="ok",
        hunks=hunks,
        before_text=before,
    )
    rv = core.STATE.stage_review({
        "task": "Update return value",
        "diffs": [diff],
        "writer": lambda: (True, "ok"),
    })
    rid = rv.id

    # Empty comments refused
    st, res = gui.post("/api/review/request-revision", {"id": rid, "comments": []})
    assert st == 400 and not res["ok"]

    spawned_opts: list[dict] = []

    def fake_run_task(job, opts):
        spawned_opts.append(dict(opts))

    monkeypatch.setattr(jobs, "run_task", fake_run_task)

    st, res = gui.post("/api/review/request-revision", {
        "id": rid,
        "comments": [{"file": "app.py", "hunk": 0, "text": "Return 3 instead of 2."}],
    })
    assert st == 200 and res["ok"]
    assert res["rejected"] is True
    assert "app.py (Hunk #1): Return 3 instead of 2." in res["prompt"]
    assert core.STATE.review.outcome == "cancelled"
    gui.wait_idle()
    assert spawned_opts and "Return 3 instead of 2." in spawned_opts[0]["text"]

    rev_js = _read("views/review.js")
    assert "requestRevisionBtn" in rev_js
    assert "/api/review/request-revision" in rev_js
    assert "hunk-cmt-btn" in rev_js


# --------------------------------------------------------------------------- #
# 6. Curated Offline MCP Recipes
# --------------------------------------------------------------------------- #

def test_mcp_recipes_list_and_add_never_write_secrets_or_trust(gui, tmp_path):  # noqa: F811
    st, body = gui.get("/api/mcp/recipes")
    assert st == 200 and body["ok"]
    names = {r["name"] for r in body["recipes"]}
    assert {"filesystem", "github", "sqlite", "postgres", "playwright", "fetch"} <= names
    assert all(r["trusted"] is False for r in body["recipes"])

    # Unknown recipe -> 400
    st, bad = gui.post("/api/mcp/recipes/add", {"name": "nonexistent_recipe"})
    assert st == 400 and not bad["ok"]

    # Add github recipe -> writes user config with trusted=false & blank token placeholder
    st, added = gui.post("/api/mcp/recipes/add", {"name": "github", "file": "user"})
    assert st == 200 and added["ok"]
    assert added["added"] == "github"
    assert added["trusted"] is False
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" in added["env_keys"]

    cfg_text = config_mod.USER_CONFIG.read_text(encoding="utf-8")
    assert "[mcp_servers.github]" in cfg_text
    assert "trusted = false" in cfg_text
    assert 'GITHUB_PERSONAL_ACCESS_TOKEN = ""' in cfg_text

    # Duplicate add without force -> 400
    st, dup = gui.post("/api/mcp/recipes/add", {"name": "github", "file": "user"})
    assert st == 400 and not dup["ok"]

    settings_js = _read("settings.js")
    assert "mcpRecipeSelect" in settings_js
    assert "/api/mcp/recipes/add" in settings_js


# --------------------------------------------------------------------------- #
# 7. Custom Slash Prompt Templates (/api/commands)
# --------------------------------------------------------------------------- #

def test_custom_slash_commands_scan_containment_and_precedence(gui, tmp_path):  # noqa: F811
    proj = tmp_path / "proj_cmds"
    proj.mkdir()
    (proj / "main.py").write_text("pass\n", encoding="utf-8")

    # User-scope command
    user_cmds = config_mod.USER_CONFIG.parent / "commands"
    user_cmds.mkdir(parents=True, exist_ok=True)
    (user_cmds / "audit.md").write_text(
        "---\ndescription: User audit template\n---\nAudit everything carefully.\n",
        encoding="utf-8",
    )
    (user_cmds / "onlyuser.md").write_text("# User Only\nRun user check.\n", encoding="utf-8")

    # Project-scope command overriding `audit`
    proj_cmds = proj / ".pedacito" / "commands"
    proj_cmds.mkdir(parents=True, exist_ok=True)
    (proj_cmds / "audit.md").write_text(
        "---\ndescription: Project audit override\n---\nAudit project with pytest.\n",
        encoding="utf-8",
    )

    # Escaping symlink must be ignored cleanly
    outside = tmp_path / "outside_secret.md"
    outside.write_text("secret leak", encoding="utf-8")
    escape_link = proj_cmds / "escape.md"
    try:
        os.symlink(outside, escape_link)
    except OSError:
        pass

    _open_proj(gui, proj)

    st, res = gui.get("/api/commands")
    assert st == 200 and res["ok"]
    by_name = {c["name"]: c for c in res["commands"]}
    assert "audit" in by_name
    assert by_name["audit"]["scope"] == "project"
    assert by_name["audit"]["description"] == "Project audit override"
    assert by_name["audit"]["body"] == "Audit project with pytest."
    assert "onlyuser" in by_name
    assert by_name["onlyuser"]["scope"] == "user"
    assert "escape" not in by_name

    chat_js = _read("views/chat.js")
    assert "slashMenu" in chat_js
    assert "/api/commands" in chat_js
    assert "insertSlashCommand" in chat_js


# --------------------------------------------------------------------------- #
# 8. Attention Alerts & Route Registry
# --------------------------------------------------------------------------- #

def test_attention_alerts_and_routes_registered():
    app_js = _read("app.js")
    for marker in ("alertToggleBtn", "toggleWebAlerts", "fireWebNotification", "visibilitychange"):
        assert marker in app_js, marker

    for path in ("/api/commands", "/api/runner/stream", "/api/mcp/recipes"):
        assert path in server.GET_ROUTES, path
    for path in ("/api/runner/start", "/api/runner/stop", "/api/review/request-revision", "/api/mcp/recipes/add"):
        assert path in server.POST_ROUTES, path


def test_runner_reports_real_nonzero_exit_after_child_reaped(gui, tmp_path):  # noqa: F811
    """FUNC-8: a reaped child's exit code must survive list/reap polling so the
    Runner reports the real code (7) instead of OK · exit 0."""
    from pedacito import processes
    proj = tmp_path / "proj_runner_exit7"
    proj.mkdir()
    _open_proj(gui, proj)
    cmd = [sys.executable, "-c",
           "print('ALPHA_CRASH', flush=True); raise SystemExit(7)"]
    st, start_res = gui.post("/api/runner/start",
                             {"command": cmd, "timeout": 15})
    assert st == 202 and start_res["ok"], (st, start_res)
    rid = start_res["id"]
    # Force the reaper path deterministically while the job is finishing.
    deadline = time.time() + 5.0
    while time.time() < deadline:
        processes.list_procs(proj)
        st, sres = gui.get(f"/api/runner/stream?id={rid}&offset=0")
        assert st == 200 and sres["ok"]
        if not sres["running"]:
            break
        time.sleep(0.02)
    assert not sres["running"]
    assert sres["exit_code"] == 7, sres
    # The persisted registry record also keeps the real return code.
    recs = [r for r in processes.list_procs(proj)
            if str(r.get("name") or "").startswith("runner-")]
    assert recs and recs[0].get("returncode") == 7, recs
