"""WP-91102A (test slice): Calm workspace shell — collapsible right drawer,
per-panel maximize/pop-out, the quiet git status bar, collapsed inline tool
groups and the in-stream "Thinking…" indicator.

Covers:
  A. static ES-module/CSS contract hooks (no browser),
  B. backend routes over the real loopback server:
     GET/POST /api/gui/layout and GET /api/git/summary,
  C. real Playwright/Chromium surfaces: drawer toggle (pointer, reload,
     keyboard, Alt+Shift+D), per-panel maximize + Escape, ?popout= routes,
     collapsed tool-group behavior, inline thinking, the git status bar at
     wide and narrow viewports, and the Spanish real-surface render,
  D. 7-locale parity of the 22 WP-91102A keys.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs  # noqa: E402

# ruff: noqa: F811
from test_gui import gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
APP_JS = STATIC / "app.js"
WORKSPACE_JS = STATIC / "views" / "workspace.js"
PLAN_JS = STATIC / "views" / "plan.js"
CHAT_JS = STATIC / "views" / "chat.js"
WS_CSS = STATIC / "styles" / "workspace.css"
COMPONENTS_CSS = STATIC / "styles" / "components.css"
LOCALES = ROOT / "pedacito" / "locales"
LANGS = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


def _loopback_bindable() -> bool:
    """Can this environment bind a loopback HTTP socket at all? Confinement
    sandboxes deny it, so the live-server surfaces skip honestly instead of
    erroring (the same install-hint philosophy as domcheck.available())."""
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        return True
    except OSError:
        return False
    finally:
        sock.close()


requires_server = pytest.mark.skipif(
    not _loopback_bindable(),
    reason="loopback HTTP bind is blocked in this sandbox"
)

NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node not installed")
HAS_GIT = shutil.which("git") is not None
requires_git = pytest.mark.skipif(not HAS_GIT, reason="git binary not installed")


# --------------------------------------------------------------------------- #
# Shared helpers                                                              #
# --------------------------------------------------------------------------- #

def _setup_project(c, tmp_path: Path, name: str = "proj") -> Path:
    st, body = c.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert st == 200 and body["ok"], body
    proj = tmp_path / name
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = Config(model="demo-model")
    return proj


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(
        os.environ,
        HOME=str(repo), USERPROFILE=str(repo),
        XDG_CONFIG_HOME=str(repo / "_xdg_config"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="calm", GIT_AUTHOR_EMAIL="calm@example.com",
        GIT_COMMITTER_NAME="calm", GIT_COMMITTER_EMAIL="calm@example.com",
    )
    proc = subprocess.run(["git", *args], cwd=str(repo), env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=30, check=False)
    assert proc.returncode == 0, (args, proc.stderr)
    return proc


def _make_git_repo(path: Path) -> str:
    """A real repo on branch `feature-calm`, one commit ("calm bar seed"),
    one modified tracked file and one untracked file. Returns HEAD short."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "symbolic-ref", "HEAD", "refs/heads/feature-calm")
    (path / "tracked.py").write_text("value = 1\n", encoding="utf-8")
    _git(path, "add", "tracked.py")
    _git(path, "commit", "-q", "-m", "calm bar seed")
    (path / "tracked.py").write_text("value = 1\nvalue = 2\n", encoding="utf-8")
    (path / "untracked.txt").write_text("fresh\n", encoding="utf-8")
    return _git(path, "rev-parse", "--short", "HEAD").stdout.strip()


def _spawn_stuck_job(kind: str = "task", title: str = "Calm workspace job",
                     tool_timeline: list[dict] | None = None
                     ) -> tuple[core.Job, threading.Event]:
    """A real GUI job that keeps running until `release.set()`."""
    release = threading.Event()
    started = threading.Event()

    def _worker(_job: core.Job):
        started.set()
        while not release.is_set():
            try:
                release.wait(0.1)
            except KeyboardInterrupt:
                continue

    job = jobs.spawn(kind, title, _worker)
    assert job is not None
    assert started.wait(5.0)
    if tool_timeline is not None:
        job.tool_timeline = list(tool_timeline)
    return job, release


def _finish_job(job: core.Job, release: threading.Event, c) -> None:
    release.set()
    try:
        job.done_event.wait(5.0)
    except Exception:
        pass
    assert c.wait_idle(timeout=15)


def _open_page(browser, base: str, errors: list[str], *, url: str = "",
               wait_sel: str = "#sendBtn", width: int = 1400, height: int = 900):
    page = browser.new_page(viewport={"width": width, "height": height})
    page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
    page.on(
        "console",
        lambda msg: errors.append(f"console: {msg.text}")
        if msg.type == "error"
        else None,
    )
    page.goto(url or base, wait_until="domcontentloaded", timeout=15000)
    if wait_sel:
        page.wait_for_selector(wait_sel, state="visible", timeout=15000)
    return page


_TOOL_ITEMS = [
    {"id": "tc-1", "tool": "read", "args_preview": "app.py",
     "output_preview": "quiet ok body", "status": "ok", "ok": True,
     "duration_ms": 12, "exit_code": 0, "chars": 12},
    {"id": "tc-2", "tool": "run", "args_preview": "pytest -q",
     "output_preview": "boom-91102-error", "status": "error", "ok": False,
     "duration_ms": 30, "exit_code": 1, "chars": 16},
]


# --------------------------------------------------------------------------- #
# A. Static contracts (no browser)                                            #
# --------------------------------------------------------------------------- #

def test_calm_workspace_static_contracts():
    app = APP_JS.read_text(encoding="utf-8")
    ws = WORKSPACE_JS.read_text(encoding="utf-8")
    pl = PLAN_JS.read_text(encoding="utf-8")
    ch = CHAT_JS.read_text(encoding="utf-8")
    wcss = WS_CSS.read_text(encoding="utf-8")
    ccss = COMPONENTS_CSS.read_text(encoding="utf-8")

    # app.js: drawer toggle button + shell attributes + git bar mount
    assert 'id="drawerToggle"' in app
    assert 'aria-controls="rightPane"' in app
    assert "data-drawer=" in app
    assert "data-max-panel=" in app
    assert "GitStatusBar" in app          # imported AND rendered
    assert "toggleDrawer" in app
    assert "restorePanelMax" in app
    assert "initLayoutSync" in app
    assert "pedacito_drawer_collapsed" in app or "pedacito_drawer_collapsed" in ws
    # Alt+Shift+D keyboard chord lives in app.js
    assert "e.altKey && e.shiftKey" in app

    # workspace.js: layout sync, panel head buttons, pop-out + git bar
    assert "data-panel-max=" in ws
    assert "data-panel-popout=" in ws
    assert "/api/git/summary" in ws
    assert "/api/gui/layout" in ws
    assert "pedacito_drawer_collapsed" in ws
    assert 'id="gitStatusBar"' in ws
    assert 'data-git=' in ws
    assert "function toggleDrawer" in ws
    assert "function initLayoutSync" in ws
    assert "function PanelHeadButtons" in ws
    assert "function GitStatusBar" in ws
    assert "popout" in ws and "buildPopoutUrl" in ws

    # chat.js: collapsed tool group + inline thinking
    assert "data-tool-group=" in ch
    assert "inline-tool-group-head" in ch
    assert 'id="chatThinking"' in ch
    assert "gui.chat.thinking" in ch
    assert "gui.tools.group_done" in ch
    assert "isInternalBootJob" in ch      # boot jobs never show Thinking…

    # plan.js wires the shared maximize/pop-out buttons into its panel heads
    assert "import { PanelHeadButtons } from './workspace.js'" in pl
    assert '<${PanelHeadButtons} name="activity" />' in pl
    assert '<${PanelHeadButtons} name="plan" />' in pl
    assert 'id="activityPanel"' in pl
    assert 'id="planPanel"' in pl

    # app.js pop-out route mount
    assert 'id="popout"' in app
    assert "data-popout=" in app

    # styles: drawer / maximize / thinking / git bar rules
    assert '#app[data-drawer="collapsed"]' in wcss
    assert "#app[data-drawer=\"collapsed\"] #rightPane" in wcss
    assert 'data-max-panel="plan"' in wcss
    assert "#popout[data-popout=\"plan\"]" in wcss
    assert ".git-status-bar" in wcss
    assert ".chat-thinking" in ccss
    assert ".inline-tool-group" in ccss
    assert '[data-tool-group="open"]' in ccss


@requires_node
def test_calm_workspace_js_files_pass_node_syntax_check():
    for rel in ("app.js", "views/workspace.js", "views/chat.js", "views/plan.js"):
        res = subprocess.run(
            [NODE, "--check", str(STATIC / rel)],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        assert res.returncode == 0, f"node --check failed for {rel}: {res.stderr}"


# --------------------------------------------------------------------------- #
# B. Backend routes over the real loopback server                             #
# --------------------------------------------------------------------------- #

@requires_server
def test_gui_layout_defaults_persist_and_sanitize(gui, tmp_path):
    # Defaults before any project is open.
    st, body = gui.get("/api/gui/layout")
    assert st == 200 and body["ok"] is True, body
    assert body["drawer_collapsed"] is False
    assert body["maximized_panel"] == ""

    proj = tmp_path / "proj_layout"
    proj.mkdir()
    with core.STATE.lock:
        core.STATE.root = proj

    st, body = gui.post("/api/gui/layout", {
        "drawer_collapsed": True, "maximized_panel": "plan",
    })
    assert st == 200 and body["ok"] is True, body
    assert body["drawer_collapsed"] is True
    assert body["maximized_panel"] == "plan"

    st, body = gui.get("/api/gui/layout")
    assert st == 200
    assert body["drawer_collapsed"] is True
    assert body["maximized_panel"] == "plan"

    # An unknown panel is sanitized to "" (refused), not persisted.
    st, body = gui.post("/api/gui/layout", {"maximized_panel": "bogus"})
    assert st == 200 and body["maximized_panel"] == "", body
    st, body = gui.get("/api/gui/layout")
    assert body["maximized_panel"] == ""
    # drawer flag survives the merge
    assert body["drawer_collapsed"] is True


@requires_server
@requires_git
def test_git_summary_real_repo(gui, tmp_path):
    repo = tmp_path / "repo_calm"
    head_short = _make_git_repo(repo)
    with core.STATE.lock:
        core.STATE.root = repo
    st, body = gui.get("/api/git/summary?refresh=1")
    assert st == 200 and body["ok"] is True, body
    assert body["is_git"] is True
    assert body["branch"] == "feature-calm"
    assert body["detached"] is False
    assert body["dirty_count"] == 2          # one modified + one untracked
    assert body["untracked_count"] == 1
    assert body["unstaged_count"] == 1
    assert body["head_short"] == head_short, body["head_short"]
    assert body["head_subject"] == "calm bar seed"
    assert body["ahead"] == 0
    assert body["behind"] == 0
    assert "error" not in body or not body["error"]


@requires_server
def test_git_summary_non_git_dir(gui, tmp_path):
    plain = tmp_path / "plain_calm"
    plain.mkdir()
    (plain / "notes.txt").write_text("no repo here\n", encoding="utf-8")
    with core.STATE.lock:
        core.STATE.root = plain
    st, body = gui.get("/api/git/summary?refresh=1")
    assert st == 200, st
    assert body["ok"] is True
    assert body["is_git"] is False
    assert body["branch"] == ""
    assert body["dirty_count"] == 0
    assert body["untracked_count"] == 0
    assert body["ahead"] == 0 and body["behind"] == 0
    assert not body.get("detail") and not body.get("error"), body


@requires_server
def test_git_summary_no_project_open(gui):
    with core.STATE.lock:
        assert core.STATE.root is None
    st, body = gui.get("/api/git/summary")
    assert st == 200, st
    assert body["is_git"] is False
    assert body["dirty_count"] == 0
    assert body["branch"] == ""


# --------------------------------------------------------------------------- #
# C1. Drawer collapse / expand (real Chromium)                                #
# --------------------------------------------------------------------------- #

@requires_pw
@requires_server
def test_playwright_drawer_toggle_pointer_reload_keyboard(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors)
            toggle = page.locator("#drawerToggle")
            assert toggle.get_attribute("aria-controls") == "rightPane"
            assert toggle.get_attribute("aria-expanded") == "true"
            assert page.get_attribute("#app", "data-drawer") == "open"

            chat_before = page.evaluate(
                "document.getElementById('chatPanel').getBoundingClientRect().width")
            page.click("#drawerToggle")
            page.wait_for_function(
                "() => document.getElementById('app').dataset.drawer === 'collapsed'")
            assert page.locator("#rightPane").is_hidden()
            assert toggle.get_attribute("aria-expanded") == "false"
            assert page.evaluate("localStorage.getItem('pedacito_drawer_collapsed')") == "1"
            chat_after = page.evaluate(
                "document.getElementById('chatPanel').getBoundingClientRect().width")
            assert chat_after > chat_before + 100, (chat_before, chat_after)

            # Reload keeps the collapsed state (localStorage wins).
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#drawerToggle", state="visible", timeout=15000)
            page.wait_for_function(
                "() => document.getElementById('app').dataset.drawer === 'collapsed'")
            assert page.locator("#rightPane").is_hidden()

            # Second click restores the drawer.
            page.click("#drawerToggle")
            page.wait_for_function(
                "() => document.getElementById('app').dataset.drawer === 'open'")
            assert page.locator("#rightPane").is_visible()
            assert page.evaluate("localStorage.getItem('pedacito_drawer_collapsed')") == "0"

            # Keyboard: Enter on the focused toggle activates it.
            page.focus("#drawerToggle")
            page.keyboard.press("Enter")
            page.wait_for_function(
                "() => document.getElementById('app').dataset.drawer === 'collapsed'")
            assert page.locator("#rightPane").is_hidden()

            # Alt+Shift+D chord toggles back.
            page.keyboard.press("Alt+Shift+D")
            page.wait_for_function(
                "() => document.getElementById('app').dataset.drawer === 'open'")
            assert page.locator("#rightPane").is_visible()
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# C2. Per-panel maximize + Escape                                             #
# --------------------------------------------------------------------------- #

@requires_pw
@requires_server
def test_playwright_per_panel_maximize_and_escape_restores(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors)
            for name in ("activity", "plan", "workspace"):
                assert page.locator(f'[data-panel-max="{name}"]').count() == 1, name
                assert page.locator(f'[data-panel-popout="{name}"]').count() == 1, name

            page.click('[data-panel-max="plan"]')
            page.wait_for_function(
                "() => document.getElementById('app').dataset.maxPanel === 'plan'")
            assert page.locator("#activityPanel").is_hidden()
            assert page.locator("#wsPanel").is_hidden()
            assert page.locator("#planPanel").is_visible()

            # Escape restores: attribute gone, all three panels back.
            # (Focus is on the maximize button, never a typing target.)
            page.keyboard.press("Escape")
            page.wait_for_function(
                "() => !document.getElementById('app')"
                ".hasAttribute('data-max-panel')")
            assert page.locator("#activityPanel").is_visible()
            assert page.locator("#planPanel").is_visible()
            assert page.locator("#wsPanel").is_visible()
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# C3. ?popout= routes                                                         #
# --------------------------------------------------------------------------- #

@requires_pw
@requires_server
def test_playwright_panel_popout_routes(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for panel in ("plan", "workspace"):
                page = _open_page(
                    browser, base, errors,
                    url=f"{base}?popout={panel}", wait_sel=None)
                page.wait_for_selector(
                    f'#popout[data-popout="{panel}"]', state="attached", timeout=15000)
                inner = "#planPanel" if panel == "plan" else "#wsPanel"
                page.wait_for_selector(
                    f'#popout[data-popout="{panel}"] {inner}',
                    state="visible", timeout=15000)
                assert page.locator(f'#popout[data-popout="{panel}"] {inner}').count() == 1
                page.close()
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# C4. Collapsed inline tool groups                                            #
# --------------------------------------------------------------------------- #

@requires_pw
@requires_server
def test_playwright_collapsed_tool_group_surfaces_failures(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    job, release = _spawn_stuck_job("task", "Tool group job",
                                    tool_timeline=_TOOL_ITEMS)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = _open_page(browser, base, errors)
                page.wait_for_selector(
                    "#liveInlineCard .inline-tool-group[data-tool-group='collapsed']",
                    state="visible", timeout=15000)
                group = page.locator("#liveInlineCard .inline-tool-group")
                head = group.locator(".inline-tool-group-head")
                assert head.get_attribute("aria-expanded") == "false"
                label = (head.locator(".inline-tool-group-label").text_content() or "").strip()
                assert label == "Ran 2 tools", label

                ok_card = group.locator(".inline-tool-group-body .inline-tool-card.st-ok")
                assert ok_card.count() == 1
                assert ok_card.first.is_hidden()

                fail_card = group.locator(".inline-tool-group-errors .inline-tool-card.st-error")
                assert fail_card.count() == 1
                assert fail_card.first.is_visible()
                assert "boom-91102-error" in (fail_card.first.text_content() or "")

                head.click()
                page.wait_for_function(
                    "() => document.querySelector('#liveInlineCard .inline-tool-group')"
                    ".dataset.toolGroup === 'open'")
                assert head.get_attribute("aria-expanded") == "true"
                page.wait_for_selector(
                    "#liveInlineCard .inline-tool-group-body .inline-tool-card.st-ok",
                    state="visible", timeout=5000)
                assert not errors, errors
            finally:
                browser.close()
    finally:
        _finish_job(job, release, gui)


# --------------------------------------------------------------------------- #
# C5. Inline "Thinking…" indicator                                            #
# --------------------------------------------------------------------------- #

@requires_pw
@requires_server
def test_playwright_inline_thinking_appears_and_clears(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path)
    job, release = _spawn_stuck_job("task", "Thinking job")
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = _open_page(browser, base, errors)
                page.wait_for_selector("#chatThinking", state="visible", timeout=15000)
                assert page.locator("#chatThinking").get_attribute("role") == "status"
                txt = (page.locator("#chatThinking").text_content() or "").strip()
                assert txt == "Thinking…", txt
                # The indicator lives inside the chat stream, not only the side pane.
                assert page.locator("#messages #chatThinking").count() == 1
            finally:
                browser.close()
    finally:
        _finish_job(job, release, gui)

    # Job finished → the indicator is gone on a fresh render of the idle state.
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors)
            page.wait_for_function(
                "() => !document.getElementById('chatThinking')", timeout=15000)
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# C6. Git status bar (wide + narrow, repo + non-git)                          #
# --------------------------------------------------------------------------- #

@requires_pw
@requires_git
@requires_server
def test_playwright_git_status_bar_wide_and_narrow(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model", "vram_gb": "8",
    })
    assert st == 200
    repo = tmp_path / "proj_git_bar"
    head_short = _make_git_repo(repo)
    with core.STATE.lock:
        core.STATE.root = repo
        core.STATE.cfg = Config(model="demo-model")
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors, width=1280, height=900)
            page.wait_for_selector("#gitStatusBar[data-git='repo']",
                                   state="visible", timeout=15000)
            branch = page.locator("#gitStatusBar .git-bar-branch")
            assert (branch.text_content() or "").strip() == "feature-calm"
            dirty = page.locator("#gitStatusBar #gitDirtyCount")
            assert "2 changed" in (dirty.text_content() or ""), \
                dirty.text_content()
            commit = page.locator("#gitStatusBar .git-bar-commit")
            commit_txt = (commit.text_content() or "").strip()
            assert head_short in commit_txt, (head_short, commit_txt)
            assert "calm bar seed" in commit_txt, commit_txt

            # Narrow viewport: single calm line, no horizontal document overflow.
            page.set_viewport_size({"width": 480, "height": 800})
            page.wait_for_timeout(300)
            metrics = page.evaluate("""() => {
              const b = document.getElementById('gitStatusBar');
              const de = document.documentElement;
              return {barH: b.getBoundingClientRect().height,
                      barSW: b.scrollWidth, barCW: b.clientWidth,
                      docSW: de.scrollWidth, docCW: de.clientWidth};
            }""")
            assert metrics["barH"] <= 32, metrics
            assert metrics["barSW"] <= metrics["barCW"] + 2, metrics
            assert metrics["docSW"] <= metrics["docCW"] + 2, metrics

            # Non-git project: calm italic text, no danger styling.
            plain = tmp_path / "proj_nongit_bar"
            plain.mkdir()
            with core.STATE.lock:
                core.STATE.root = plain
            page.set_viewport_size({"width": 1280, "height": 900})
            page.goto(base, wait_until="domcontentloaded")
            page.wait_for_selector("#gitStatusBar[data-git='none'] .git-bar-none",
                                   state="visible", timeout=15000)
            none_txt = page.locator("#gitStatusBar .git-bar-none").text_content()
            assert (none_txt or "").strip() == "Not a git repository", none_txt
            classes = page.evaluate(
                "document.getElementById('gitStatusBar').className")
            assert "danger" not in classes and "error" not in classes, classes
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# C7. Spanish real-surface render                                             #
# --------------------------------------------------------------------------- #

@requires_pw
@requires_server
def test_playwright_es_locale_renders_calm_workspace_surfaces(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_project(gui, tmp_path, name="proj_es")
    st, body = gui.post("/api/settings/language", {"language": "es"})
    assert st == 200 and body["ok"] is True, body
    job, release = _spawn_stuck_job("task", "Tranquilo", tool_timeline=_TOOL_ITEMS)
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = _open_page(browser, base, errors)   # fresh profile: no ls override
                page.wait_for_function(
                    "() => window.PDC && window.PDC.lang === 'es'", timeout=15000)
                assert page.evaluate("document.documentElement.lang") == "es"

                # Drawer toggle label in Spanish, not the raw key.
                toggle_txt = page.locator("#drawerToggle").inner_text().strip()
                assert toggle_txt == "Panel del espacio de trabajo", toggle_txt

                # Tool group label in Spanish.
                page.wait_for_selector(
                    "#liveInlineCard .inline-tool-group[data-tool-group='collapsed']",
                    state="visible", timeout=15000)
                label = page.locator(
                    "#liveInlineCard .inline-tool-group-label").text_content()
                assert (label or "").strip() == "Se ejecutaron 2 herramientas", label

                # Inline thinking in Spanish.
                page.wait_for_selector("#chatThinking", state="visible", timeout=15000)
                think = page.locator("#chatThinking .chat-thinking-label").text_content()
                assert (think or "").strip() == "Pensando…", think

                # Non-git bar in Spanish.
                page.wait_for_selector("#gitStatusBar[data-git='none'] .git-bar-none",
                                       state="visible", timeout=15000)
                non_git = page.locator("#gitStatusBar .git-bar-none").text_content()
                assert (non_git or "").strip() == "No es un repositorio git", non_git
                assert "gui." not in (toggle_txt + (label or "") + (think or "")), \
                    "raw i18n key leaked into the UI"
            finally:
                browser.close()
    finally:
        _finish_job(job, release, gui)


# --------------------------------------------------------------------------- #
# C8. WP-91102B real-surface welcome / path / placeholder guard              #
# --------------------------------------------------------------------------- #

@requires_pw
@requires_server
def test_playwright_wp91102b_welcome_path_and_placeholder_guard(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model", "vram_gb": "8",
    })
    assert st == 200 and body["ok"], body
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, base, errors, width=420, height=800)
            # Unclipped .hello welcome copy at a phone-width viewport.
            page.wait_for_selector(".hello", state="visible", timeout=15000)
            metrics = page.evaluate("""() => {
              const h = document.querySelector('.hello');
              const r = h.getBoundingClientRect();
              const de = document.documentElement;
              const st = getComputedStyle(h);
              return {sw: h.scrollWidth, cw: h.clientWidth,
                      left: r.left, right: r.right,
                      docSW: de.scrollWidth, docCW: de.clientWidth,
                      overflow: st.overflow, textOverflow: st.textOverflow};
            }""")
            assert metrics["sw"] <= metrics["cw"] + 1, metrics
            assert metrics["left"] >= -1, metrics
            assert metrics["right"] <= metrics["docCW"] + 1, metrics
            assert metrics["docSW"] <= metrics["docCW"] + 1, metrics
            assert metrics["overflow"] != "hidden", metrics
            assert not metrics["textOverflow"] or metrics["textOverflow"] == "clip" \
                and metrics["sw"] <= metrics["cw"] + 1, metrics

            # #path autofocuses and Enter opens the typed project.
            page.set_viewport_size({"width": 1280, "height": 900})
            page.wait_for_function(
                "() => document.activeElement && document.activeElement.id === 'path'",
                timeout=15000)
            proj = tmp_path / "welcomed-proj"
            proj.mkdir()
            page.locator("#path").fill(str(proj))
            with page.expect_response(
                    lambda r: r.url.rstrip("/").endswith("/api/project")
                    and r.request.method == "POST") as resp_info:
                page.locator("#path").press("Enter")
            assert resp_info.value.status in (200, 202)
            assert gui.wait_for(
                lambda s: bool(s.get("root")), timeout=20)

            # Guarded REPLACE_WITH_MODEL_ID placeholder row in Settings.
            gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
            gui.cfg_path.write_text(
                "[universal]\nvram_gb = 8\n\n[profiles.default]\n"
                'model = "REPLACE_WITH_MODEL_ID"\n', encoding="utf-8")
            page.evaluate("() => window.PDC.openSettings()")
            page.wait_for_selector("#settingsEssential", state="visible",
                                   timeout=15000)
            guard = page.locator(
                ".settings-modal .note-box",
                has_text="REPLACE_WITH_MODEL_ID")
            guard.first.wait_for(state="visible", timeout=15000)
            text = guard.first.text_content() or ""
            assert "REPLACE_WITH_MODEL_ID" in text
            assert "starter placeholder" in text
            assert guard.first.locator("button").count() == 0
            assert "gui." not in text, "raw i18n key leaked into the UI"
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# D. 7-locale parity of the 22 WP-91102A keys                                 #
# --------------------------------------------------------------------------- #

_WP91102A_EN = {
    "gui.drawer.toggle": "Workspace drawer",
    "gui.drawer.collapse": "Collapse the workspace drawer",
    "gui.drawer.expand": "Expand the workspace drawer",
    "gui.panel.maximize": "Maximize",
    "gui.panel.restore": "Restore",
    "gui.panel.popout": "Pop out",
    "gui.panel.workspace": "Workspace",
    "gui.tools.group_running": "Running tools ({n})…",
    "gui.tools.group_done": "Ran {n} tools",
    "gui.tools.group_failed": "{n} failed",
    "gui.tools.group_toggle": "Show or hide the individual tool calls",
    "gui.chat.thinking": "Thinking…",
    "gui.git.bar.label": "Git workspace status",
    "gui.git.bar.non_git": "Not a git repository",
    "gui.git.bar.dirty": "{n} changed",
    "gui.git.bar.clean": "Clean",
    "gui.git.bar.ahead": "{n} ahead",
    "gui.git.bar.behind": "{n} behind",
    "gui.git.bar.detached": "detached HEAD",
    "gui.git.bar.commit": "Latest commit",
    "gui.tool.timeline": "Tool calls",
    "gui.a11y.workspace_aside": "Activity, plan and workspace",
}


def test_wp91102a_locale_parity_all_seven_catalogs():
    assert len(_WP91102A_EN) == 22
    catalogs: dict[str, dict] = {}
    for code in LANGS:
        path = LOCALES / f"{code}.json"
        assert path.is_file(), path
        catalogs[code] = json.loads(path.read_text(encoding="utf-8"))

    def placeholders(val: str) -> list[str]:
        return sorted(re.findall(r"\{([A-Za-z0-9_]+)\}", val))

    for key, en_val in _WP91102A_EN.items():
        for code in LANGS:
            val = catalogs[code].get(key)
            assert isinstance(val, str) and val.strip(), (code, key)
            assert placeholders(val) == placeholders(en_val), (code, key, val)
        # EN values are the exact implemented strings.
        assert catalogs["en"][key] == en_val, key

    # ES genuinely translates (differs from EN) on a sample of the keys.
    for key in ("gui.drawer.toggle", "gui.chat.thinking", "gui.git.bar.non_git",
                "gui.tools.group_done", "gui.panel.popout"):
        assert catalogs["es"][key] != catalogs["en"][key], key
