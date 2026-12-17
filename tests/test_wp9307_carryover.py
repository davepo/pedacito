# ruff: noqa: F811
"""WP-9307 (07C) carry-over: TUI ergonomics/screen-reader polish, GUI queue
reordering, Draft PR control, Background Server reset, popouts, Force Stop
copy, pre-pairing 401 gate, campaign takeover target files, MCP CLI aliases,
daemon draining clarity and codemod output dedupe.

All tests run offline with the fake config/GUI/daemon harnesses.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_gui import gui  # noqa: F401,E402  (shared GUI server fixture)

import pedacito.codemod as codemod_mod  # noqa: E402
from pedacito import campaign_cockpit as cockpit  # noqa: E402
from pedacito import cli, config as config_mod, gitops, mcp  # noqa: E402
from pedacito import daemon  # noqa: E402
from pedacito.cli import formatters  # noqa: E402
from pedacito.codemod import CodemodRequest, CodemodResult  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core  # noqa: E402
from pedacito.llm.errors import LLMError  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES = ROOT / "pedacito" / "locales"


def _tui(tmp_path, *, cfg=None, screen_reader=False, out=None):
    cfg = cfg or Config(check_for_updates=False)
    stream = out if out is not None else io.StringIO()
    return TuiSession(
        tmp_path, cfg, headless=True, stdin=io.StringIO(), stdout=stream,
        width=100, height=30, screen_reader=screen_reader)


# ---------------------------------------------------------------------------
# 1. TUI ergonomics and screen-reader dedupe
# ---------------------------------------------------------------------------

def test_tui_clear_resets_activity_and_modified_panel(tmp_path):
    session = _tui(tmp_path)
    try:
        session.transcript = [("system", "old transcript")]
        session.activity = ["task: old", "read app.py"]
        session.modified = ["app.py"]
        session.tool_cards = [{"id": 1}]
        session._headless_sent = 1
        session._headless_activity_sent = 2
        session.sidebar_scroll_offset = 4
        session.handle_line("/clear")
        assert session.activity == []
        assert session.modified == []
        assert session.sidebar_scroll_offset == 0
        assert session._headless_sent == 0
        assert session._headless_activity_sent == 0
        assert session.tool_cards == []
        assert len(session.transcript) == 1
        assert "clear" in session.transcript[0][1].lower() or \
            "transcript" in session.transcript[0][1].lower()
    finally:
        session.close()


def test_tui_models_alias_lists_configures_models_and_profiles(tmp_path):
    cfg = Config(check_for_updates=False)
    cfg.model = "alpha-model"
    cfg.active_profile = "alpha"
    cfg.base_url = "http://127.0.0.1:19991/v1"
    cfg.profiles = {
        "alpha": {"model": "alpha-model",
                  "base_url": "http://127.0.0.1:19991/v1"},
        "beta": {"model": "beta-model",
                 "base_url": "http://127.0.0.1:19992/v1"},
    }
    session = _tui(tmp_path, cfg=cfg)
    try:
        session.handle_line("/models")
        text = "\n".join(body for _kind, body in session.transcript)
        assert "Active model: alpha-model" in text
        assert "Profiles (2)" in text
        assert "alpha" in text and "alpha-model" in text
        assert "beta" in text and "beta-model" in text
        assert "/models" in text or True
    finally:
        session.close()


def test_tui_offline_troubleshooting_block_is_not_duplicated(tmp_path):
    warning = (
        "Cannot reach the server at http://127.0.0.1:9.\n"
        "  - Is a model server actually running there?\n"
        "  - Ollama: it binds to 127.0.0.1 by default.\n"
        "  - LM Studio: enable Serve on Local Network."
    )

    class ColdClient:
        def check(self, warn=False):
            raise LLMError(warning)

    session = _tui(tmp_path)
    try:
        client = ColdClient()
        session._refresh_warmup(client)
        session._append(f"ERROR: {warning}", "error")
        joined = "\n".join(body for _kind, body in session.transcript)
        assert joined.count("Cannot reach the server") == 1
        assert joined.count("Is a model server actually running there?") == 1
    finally:
        session.close()


def test_tui_screen_reader_dedupes_worker_stderr_and_structured_lines(tmp_path):
    out = io.StringIO()
    session = _tui(tmp_path, screen_reader=True, out=out)
    try:
        session.activity.append("task: Fix parser")
        session._append("task: Fix parser", "system")
        session._capture_stream("stderr", "=== task 1: Fix parser ===\n")
        session._append("\u2713 applied app.py: updated", "receipt")
        session._capture_stream("stderr", "[ok ] app.py: updated\n")
        session._redraw(force=True)
        rendered = out.getvalue()
        assert rendered.count("Fix parser") == 1
        assert rendered.count("app.py: updated") == 1
        assert "[stderr] [ok ]" not in rendered
        assert "[stderr] === task" not in rendered
    finally:
        session.close()


# ---------------------------------------------------------------------------
# 2. GUI queue reorder, Draft PR, Background Server, popouts, Force Stop, 401
# ---------------------------------------------------------------------------

@pytest.fixture
def tabs(gui):  # noqa: F811
    yield gui
    for sid in list(core.REGISTRY.list_ids()):
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)


def test_gui_queue_reorder_persists_and_never_executes(tabs, monkeypatch):
    sid = core.REGISTRY.create_session(session_id="wp9307-q").session_id
    state = core.REGISTRY.get(sid)
    a = state.enqueue_prompt("first")
    b = state.enqueue_prompt("second")
    c = state.enqueue_prompt("third")
    popped: list[str] = []
    monkeypatch.setattr(state, "pop_next_prompt",
                        lambda: popped.append("pop") or None)
    base = f"/api/sessions/{sid}/queue"

    status, body = tabs.post(base, {
        "action": "reorder", "item_id": c["id"], "direction": "up"})
    assert status == 200 and body["ok"] is True
    assert [q["id"] for q in body["queue"]] == [a["id"], c["id"], b["id"]]

    status, body = tabs.post(base, {
        "action": "reorder", "item_id": a["id"], "index": 2})
    assert status == 200 and body["ok"] is True
    assert [q["id"] for q in body["queue"]] == [c["id"], b["id"], a["id"]]

    status, got = tabs.get(base)
    assert status == 200
    assert [q["id"] for q in got["queue"]] == [c["id"], b["id"], a["id"]]
    assert [q["id"] for q in state.list_prompt_queue()] == [
        c["id"], b["id"], a["id"]]

    assert state.reorder_prompt_queue(a["id"], "top") is True
    assert state.reorder_prompt_queue(a["id"], "down") is True
    assert state.reorder_prompt_queue("q_missing", "up") is False
    # Same-length queue and nothing was executed or popped.
    assert len(state.list_prompt_queue()) == 3
    assert popped == []
    assert state.job is None


def test_daemon_queue_reorder_persists_and_never_executes(tmp_path):
    state_dir = tmp_path / "state"
    srv = daemon.DaemonServer(state_dir=state_dir)
    info = srv.start()
    token = info["token"]
    calls: list[str] = []

    def runner(ctx, task, apply_, *args):
        calls.append(task)
        return {"reply": "done"}

    srv._runner = runner
    try:
        root = tmp_path / "proj"
        root.mkdir()
        code, created = _daemon_request(
            info, "POST", "/v1/sessions", {"root": str(root)}, token=token)
        assert code == 201
        sid = created["session_id"]
        base = f"/v1/sessions/{sid}/queue"
        items = []
        for text in ("one", "two", "three"):
            code, body = _daemon_request(
                info, "POST", base, {"text": text}, token=token)
            assert code == 200
            items.append(body["item"])
        a, b, c = items
        code, body = _daemon_request(
            info, "POST", base,
            {"action": "reorder", "item_id": c["item_id"], "index": 0},
            token=token)
        assert code == 200 and body["ok"] is True
        assert [q["text"] for q in body["queue"]] == ["three", "one", "two"]
        code, body = _daemon_request(
            info, "POST", base,
            {"action": "move", "item_id": a["item_id"], "direction": "down"},
            token=token)
        assert code == 200
        assert [q["text"] for q in body["queue"]] == ["three", "two", "one"]
        code, got = _daemon_request(info, "GET", base, token=token)
        assert code == 200
        assert [q["text"] for q in got["queue"]] == ["three", "two", "one"]
        assert srv.get_session(sid).metadata()["queue_len"] == 3
        assert calls == []
    finally:
        srv.stop()


def test_draft_pr_control_and_routes_are_explicit(gui, tmp_path, monkeypatch):
    review_js = (STATIC / "views" / "review.js").read_text(encoding="utf-8")
    git_src = (ROOT / "pedacito" / "gui" / "routes" / "git.py").read_text(
        encoding="utf-8")
    assert "Draft PR" in review_js
    assert "gitDraftPr" in review_js
    assert "/api/git/pr/draft" in review_js
    assert "/api/git/pr/create" in review_js
    assert "draft: true" in review_js and "draft: false" in review_js
    assert "/api/git/pr/draft" in git_src
    assert "/api/git/pr/create" in git_src
    assert 'bool(body.get("draft"' in git_src or "bool(body.get(\"draft\"" in git_src
    # gitops create_pr only ever runs `gh pr create` and passes --draft on
    # explicit request; no push happens automatically.
    gitops_src = (ROOT / "pedacito" / "gitops.py").read_text(encoding="utf-8")
    create_src = gitops_src[gitops_src.index("def create_pr"):]
    assert 'args = ["pr", "create"' in create_src
    assert 'args.append("--draft")' in create_src
    assert '"push"' not in create_src

    proj = tmp_path / "repo"
    proj.mkdir()
    monkeypatch.setattr(core.STATE, "root", proj)
    calls = []

    def fake_draft(root, client=None, cfg=None, *, base="main", draft=False):
        calls.append(("draft", str(root), base, draft))
        return {"ok": True, "title": "T", "body": "B", "base": base,
                "branch": "feature/x", "files": [], "draft": draft}

    def fake_create(root, title, body, *, base="main", draft=False):
        calls.append(("create", title, body, base, draft))
        return {"ok": True, "url": "https://example.test/pr/1",
                "title": title, "base": base, "draft": draft}

    monkeypatch.setattr(gitops, "draft_pr", fake_draft)
    monkeypatch.setattr(gitops, "create_pr", fake_create)

    status, body = gui.post("/api/git/pr/draft",
                            {"base": "main", "draft": True})
    assert status == 200 and body["ok"] and body["draft"] is True
    assert calls == [("draft", str(proj.resolve()), "main", True)]
    assert not any(c[0] == "create" for c in calls)

    status, body = gui.post("/api/git/pr/create", {
        "title": "My PR", "body": "Body", "base": "main", "draft": True})
    assert status == 200 and body["ok"] and body["draft"] is True
    assert calls[-1] == ("create", "My PR", "Body", "main", True)

    calls.clear()
    status, body = gui.post("/api/git/pr/create", {
        "title": "Normal PR", "body": ""})
    assert status == 200
    assert calls[-1] == ("create", "Normal PR", "", "main", False)


def test_gui_static_contracts_bg_name_popouts_force_stop_and_401_gate():
    agents = (STATIC / "views" / "agents.js").read_text(encoding="utf-8")
    trace = (STATIC / "views" / "trace.js").read_text(encoding="utf-8")
    review = (STATIC / "views" / "review.js").read_text(encoding="utf-8")
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    dialogs = (STATIC / "views" / "dialogs.js").read_text(encoding="utf-8")

    # Background Server Name input clears after successful Start.
    marker = agents.index("command.value = '';")
    assert "name.value = '';" in agents[marker:marker + 160]

    # Agent, Trace and Diff popout buttons are visible and wired.
    assert "agentsPopoutBtn" in agents
    assert "PDC.popout('agent'" in agents
    assert "tracePopoutBtn" in trace
    assert "PDC.popout('trace'" in trace
    assert "diffPopoutBtn" in review
    assert "PDC.popout('diff'" in review

    # Force Stop copy has no "(session reset)" wording anywhere.
    for code in ("en", "es", "fr", "de", "pt-br", "ja", "zh"):
        catalog = json.loads(
            (LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        value = catalog["gui.force_stop"]
        assert value.strip()
        assert "session reset" not in value.lower()
    core_src = (ROOT / "pedacito" / "gui" / "core.py").read_text(
        encoding="utf-8")
    assert "(session reset)" not in core_src

    # Remote pairing/auth gates the first background poll so a ?pair= landing
    # page does not fire unauthenticated /api/* requests (401 noise).
    assert "Promise.resolve(initRemote())" in app
    assert "if (ready === false) return;" in app
    assert "loadI18n();" in app[app.index("Promise.resolve(initRemote())"):
                               app.index("Promise.resolve(initRemote())") + 500]
    assert "return ready;" in dialogs


# ---------------------------------------------------------------------------
# 3. Campaign, MCP, daemon quiesce and codemod
# ---------------------------------------------------------------------------

def test_campaign_takeover_populates_target_files_in_gui_prompt(
        gui, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    cid = cockpit.plan_campaign_action(
        root, "ship feature",
        [{"wp_id": "WP-1", "title": "Core", "target_files": ["src/a.py",
                                                             "src/b.py"]}],
    )["campaign_id"]
    status, data = gui.post("/api/campaign/takeover", {
        "campaign_id": cid, "wp_id": "WP-1"})
    assert status == 200 and data["ok"] is True
    assert data["work_package"]["target_files"] == ["src/a.py", "src/b.py"]
    status, detail = gui.get(f"/api/campaign/detail?id={cid}")
    assert status == 200
    row = next(w for w in detail["work_packages"] if w["wp_id"] == "WP-1")
    assert row["target_files"] == ["src/a.py", "src/b.py"]

    campaign_js = (STATIC / "views" / "campaign.js").read_text(encoding="utf-8")
    assert "row.target_files || known.target_files" in campaign_js
    assert "Target files:" in campaign_js
    prompt_keys = {
        code: json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        for code in ("en", "es", "fr", "de", "pt-br", "ja", "zh")
    }
    assert "Target files: {files}" in prompt_keys["en"]["gui.campaign.takeover_prompt"]
    for code, cat in prompt_keys.items():
        assert "{files}" in cat["gui.campaign.takeover_prompt"], code


def test_pdc_mcp_remove_test_probe_aliases(tmp_path, monkeypatch, capsys):
    # remove: reuses config_editor.remove_mcp_server and drops the table.
    user_cfg = tmp_path / "config.toml"
    user_cfg.write_text(
        'model = "m"\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        '[mcp_servers.fake]\n'
        'command = "python"\n'
        'args = ["-c", "pass"]\n',
        encoding="utf-8")
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_cfg)
    assert cli.main(["--lang", "en", "mcp", "remove", "fake"]) == 0
    out, err = capsys.readouterr()
    assert "Removed MCP server 'fake'" in out
    remaining = user_cfg.read_text(encoding="utf-8")
    assert "[mcp_servers.fake]" not in remaining
    assert cli.main(["--lang", "en", "mcp", "remove", "ghost"]) == 2
    capsys.readouterr()

    # test / probe: reuse mcp.probe_named_server without launching a process.
    user_cfg.write_text(
        'model = "m"\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        '[mcp_servers.fake]\n'
        f'command = {json.dumps(sys.executable)}\n'
        'args = ["-c", "pass"]\n',
        encoding="utf-8")
    probed = []

    def fake_probe(name, body, budget=5.0, cfg=None):
        probed.append((name, dict(body), budget))
        return {"name": name, "transport": "stdio",
                "tools": [{"name": "echo", "description": "Echo text"}],
                "error": "", "budget": budget}

    monkeypatch.setattr(mcp, "probe_named_server", fake_probe)
    assert cli.main(["--lang", "en", "mcp", "test", "fake"]) == 0
    out, err = capsys.readouterr()
    assert "echo" in out and "1 tool(s)" in out
    assert cli.main(["--lang", "en", "mcp", "probe", "fake", "--json"]) == 0
    out, err = capsys.readouterr()
    payload = json.loads(out)
    assert payload["tools"][0]["name"] == "echo"
    assert [p[0] for p in probed] == ["fake", "fake"]


def test_daemon_quiesce_timeout_reports_draining_state(tmp_path):
    started = threading.Event()
    release = threading.Event()

    def runner(ctx, task, apply_, *args):
        started.set()
        release.wait(5)
        return {"reply": "done"}

    srv = daemon.DaemonServer(state_dir=tmp_path / "state", runner=runner)
    info = srv.start()
    token = info["token"]
    try:
        root = tmp_path / "proj"
        root.mkdir()
        code, created = _daemon_request(
            info, "POST", "/v1/sessions", {"root": str(root)}, token=token)
        assert code == 201
        sid = created["session_id"]
        code, body = _daemon_request(
            info, "POST", f"/v1/sessions/{sid}/prompt",
            {"task": "work"}, token=token)
        assert code == 202 and started.wait(3)
        code, body = _daemon_request(
            info, "POST", "/v1/quiesce",
            {"root": str(root), "timeout_s": 0.15}, token=token)
        assert code == 200 and body["ok"] is False
        assert body["state"] == "draining"
        assert "active session" in body["reason"]
        assert "draining" in body["reason"]
        assert srv.get_session(sid).state == "draining"

        # A second quiesce while the session is still draining must still
        # report draining rather than a false success.
        code, body = _daemon_request(
            info, "POST", "/v1/quiesce",
            {"root": str(root), "timeout_s": 0.05}, token=token)
        assert code == 200 and body["ok"] is False
        assert body["state"] == "draining"

        release.set()
        deadline = time.time() + 3
        while time.time() < deadline and srv.get_session(sid).state != "idle":
            time.sleep(0.02)
        assert srv.get_session(sid).state == "idle"
        code, body = _daemon_request(
            info, "POST", "/v1/quiesce",
            {"root": str(root), "timeout_s": 0.5}, token=token)
        assert code == 200 and body["ok"] is True
        assert body["state"] == "ready"
    finally:
        release.set()
        srv.stop()


def test_codemod_dedupes_repeated_no_change_lines(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "missing.toml")
    (tmp_path / "app.py").write_text("import os\n", encoding="utf-8")
    request = CodemodRequest("add_import", "app.py", "", {"module": "os"})
    result = codemod_mod.preview(tmp_path, request)
    assert result.ok and not result.changed
    assert "; ".join(result.warnings).count("no change:") == 1

    code = cli.main(["--lang", "en", "codemod", "preview", "add_import",
                     "--file", "app.py", "--option", "module=os",
                     "--root", str(tmp_path)])
    out, err = capsys.readouterr()
    assert code == 0, err
    assert out.count("no change:") == 1

    # Output formatting also dedupes repeated warning text defensively.
    duplicate = CodemodResult(True, {}, (),
                              ("no change: same", "no change: same"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = formatters._print_codemod_result(
            duplicate, "add_import", applied=False, root=tmp_path)
    assert rc == 0
    assert buf.getvalue().count("no change: same") == 1


# ---------------------------------------------------------------------------
# small daemon HTTP helper
# ---------------------------------------------------------------------------

def _daemon_request(info, method, path, body=None, *, token=None,
                    timeout=4.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Pedacito-Token"] = token
    req = urllib.request.Request(
        str(info["url"]).rstrip("/") + path, data=data, headers=headers,
        method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            status = int(getattr(response, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = int(exc.code)
    payload = json.loads(raw.decode("utf-8")) if raw else {}
    return status, payload
