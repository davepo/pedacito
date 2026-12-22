"""WP-9200 §5 real-boundary regressions (9200-E).

Covers:
* R1-NEW-07: explicit non-git state + Initialize real HTTP/Playwright flow
* R1-NEW-09: staged secret findings attributed to real filename:line
* W030: commit approval binding incl. stage_all projected tree, 409 drift,
  full stage/unstage list preservation, no dead expected_* fields
* W017: per-workspace runner state with reattach by run id
* W020: default privacy on webhook + native notify-send argv, GUI _notify_job
"""
# ruff: noqa: E402, F401, F811
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from pedacito import gitops, notify  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from pedacito.gui import core, jobs  # noqa: E402
from test_gui import gui  # noqa: F401,E402

STATIC_DIR = ROOT / "pedacito" / "gui" / "static"
SECRET = "ghp_" + "a" * 36
CANARY = "sk-canary-round7-1234567890abcdef"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        encoding="utf-8", errors="replace", shell=False)


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    assert _git(root, "init", "-b", "main").returncode == 0
    assert _git(root, "config", "user.email", "t@example.com").returncode == 0
    assert _git(root, "config", "user.name", "Test").returncode == 0
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    assert _git(root, "add", "README.md").returncode == 0
    assert _git(root, "commit", "-qm", "chore: initial").returncode == 0
    return root


def _set_root(root: Path) -> None:
    with core.STATE.lock:
        core.STATE.root = root
        core.STATE.cfg = Config(model="")


# --------------------------------------------------------------------------
# R1-NEW-07 non-git explicit status + Initialize
# --------------------------------------------------------------------------

def test_non_git_status_explicit_and_initialize_real_http(gui, tmp_path):
    proj = tmp_path / "notgit"
    proj.mkdir()
    (proj / "hello.txt").write_text("hi\n", encoding="utf-8")
    _set_root(proj)

    code, body = gui.get("/api/git/status")
    assert code == 200 and body.get("ok") is True
    assert body.get("not_git") is True
    assert body.get("is_git") is False
    assert "not a git repository" in str(body.get("detail", "")).lower()

    code, body = gui.post("/api/git/init", {})
    assert code == 200 and body.get("ok") is True, body
    assert body.get("initialized") is True
    assert (proj / ".git").is_dir()
    assert "hello.txt" in body.get("untracked", [])

    # Idempotent on a real repository now.
    code, body = gui.post("/api/git/init", {})
    assert code == 200 and body.get("ok") is True
    assert body.get("initialized") is False

    code, status = gui.get("/api/git/status")
    assert code == 200 and status.get("ok") is True
    assert status.get("branch") == "main"


def test_playwright_non_git_dialog_shows_state_and_initializes(gui, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    proj = tmp_path / "uiproj"
    proj.mkdir()
    (proj / "hello.txt").write_text("hi\n", encoding="utf-8")
    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model", "vram_gb": "8",
    })
    assert st == 200
    _set_root(proj)
    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 860})
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#gitBtn:not([disabled])", state="visible", timeout=15000)
            page.click("#gitBtn")
            page.wait_for_function(
                "() => (document.querySelector('.git-dialog')?.textContent || '').includes('Not a Git repository')",
                timeout=5000,
            )
            assert "Loading git status" not in page.locator(".git-dialog").inner_text()
            page.click("#gitInitBtn")
            page.wait_for_function(
                "() => { const d = document.querySelector('.git-dialog'); return d && d.textContent.includes('hello.txt'); }",
                timeout=5000,
            )
            assert (proj / ".git").is_dir()
            assert not errors, errors
        finally:
            browser.close()


# --------------------------------------------------------------------------
# R1-NEW-09 real filename:line secret attribution
# --------------------------------------------------------------------------

def test_staged_secret_findings_real_filename_line(gui, tmp_path):
    root = _repo(tmp_path)
    src = root / "src"
    src.mkdir()
    leak = src / "leak.py"
    leak.write_text(
        "line1 = 1\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\n"
        "line6 = 6\n"
        f'TOKEN = "{SECRET}"\n',
        encoding="utf-8",
    )
    assert _git(root, "add", "src/leak.py").returncode == 0
    _set_root(root)
    for f in ("a.py",):
        (root / f).write_text("x = 1\n", encoding="utf-8")

    findings = gitops.scan_staged_secrets(root)
    assert findings
    hit = [f for f in findings if f.kind == "github_token"]
    assert hit and hit[0].file == "src/leak.py" and hit[0].line == 7

    code, status = gui.get("/api/git/status")
    assert code == 200 and status["ok"] is True
    assert status["findings"][0]["file"] == "src/leak.py"
    assert status["findings"][0]["line"] == 7

    with pytest.raises(gitops.GitOpsError) as exc:
        gitops.create_commit(root, "feat: leak")
    text = str(exc.value)
    assert "src/leak.py:7" in text
    assert "<staged diff>" not in text

    code, body = gui.post("/api/git/commit", {
        "message": "feat: leak",
        "staged_tree": status["staged_tree"], "branch": status["branch"]})
    assert code == 400 and body.get("ok") is False
    assert "src/leak.py:7" in body["detail"]
    assert "<staged diff>" not in body["detail"]


# --------------------------------------------------------------------------
# W030 stage/unstage full list + stage_all projected tree cold binding
# --------------------------------------------------------------------------

def test_stage_unstage_preserve_full_lists(gui, tmp_path):
    root = _repo(tmp_path)
    _set_root(root)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "b.txt").write_text("b\n", encoding="utf-8")
    (root / "c.txt").write_text("c\n", encoding="utf-8")

    code, staged_a = gui.post("/api/git/stage", {"paths": ["a.txt"]})
    assert code == 200 and staged_a["staged"] == ["a.txt"]
    code, staged_ab = gui.post("/api/git/stage", {"paths": ["b.txt"]})
    assert code == 200 and staged_ab["staged"] == ["a.txt", "b.txt"]

    # Unstaging one file must preserve the full remaining staged list and the
    # full unstaged list (not just the path passed in).
    (root / "README.md").write_text("# changed\n", encoding="utf-8")
    code, unstaged = gui.post("/api/git/unstage", {"paths": ["a.txt"]})
    assert code == 200 and unstaged["staged"] == ["b.txt"]
    assert "README.md" in unstaged["unstaged"]
    assert "a.txt" in unstaged["untracked"]
    assert "c.txt" in unstaged["untracked"]


def test_stage_all_commit_binds_projected_tree_and_rejects_drift_409(gui, tmp_path):
    root = _repo(tmp_path)
    _set_root(root)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "b.txt").write_text("b\n", encoding="utf-8")
    assert _git(root, "add", "a.txt").returncode == 0

    # Fresh stage_all preview computes the projected post-stage tree.
    code, preview = gui.get("/api/git/status?stage_all=1")
    assert code == 200 and preview["ok"] is True
    tree = preview["staged_tree"]
    index_tree = preview["index_tree"]
    branch = preview["branch"]
    assert tree and preview["projected_tree"] == tree
    assert tree != index_tree  # b.txt is projected, not currently staged

    # Missing preview binding under stage_all is refused (no unreviewed commit).
    code, body = gui.post("/api/git/commit", {
        "message": "feat: no preview", "stage_all": True, "branch": branch})
    assert code == 409 and body.get("stale") is True
    assert _git(root, "rev-list", "--count", "HEAD").stdout.strip() == "1"

    # Working tree drift after preview -> 409, no commit.
    (root / "c.txt").write_text("unreviewed c\n", encoding="utf-8")
    code, body = gui.post("/api/git/commit", {
        "message": "feat: stage all", "stage_all": True,
        "staged_tree": tree, "branch": branch})
    assert code == 409 and body.get("stale") is True
    assert body["staged_tree"] != tree
    assert _git(root, "rev-list", "--count", "HEAD").stdout.strip() == "1"
    assert "c.txt" not in _git(root, "ls-tree", "-r", "--name-only", "HEAD").stdout

    # Fresh preview after drift can commit.
    code, fresh = gui.get("/api/git/status?stage_all=1")
    assert code == 200
    tree2, branch2 = fresh["staged_tree"], fresh["branch"]
    assert tree2 != tree
    code, done = gui.post("/api/git/commit", {
        "message": "feat: stage all fresh", "stage_all": True,
        "staged_tree": tree2, "branch": branch2})
    assert code == 200 and done.get("ok") is True, done
    committed = _git(root, "ls-tree", "-r", "--name-only", "HEAD").stdout.split()
    assert {"README.md", "a.txt", "b.txt", "c.txt"} <= set(committed)

    # Staged-tree drift even when projected tree is unchanged -> 409.
    (root / "e.txt").write_text("e\n", encoding="utf-8")
    code, preview_e = gui.get("/api/git/status?stage_all=1")
    assert code == 200
    tree_e, index_e, branch_e = (
        preview_e["staged_tree"], preview_e["index_tree"], preview_e["branch"])
    assert _git(root, "add", "e.txt").returncode == 0  # changes index only
    assert _git(root, "write-tree").stdout.strip() != index_e
    code, body = gui.post("/api/git/commit", {
        "message": "feat: stage e", "stage_all": True,
        "staged_tree": tree_e, "branch": branch_e})
    assert code == 409 and body.get("stale") is True
    assert _git(root, "rev-list", "--count", "HEAD").stdout.strip() == "2"

    # Fresh preview now accepts and commits the projected tree.
    code, fresh_e = gui.get("/api/git/status?stage_all=1")
    assert code == 200
    code, done_e = gui.post("/api/git/commit", {
        "message": "feat: stage e fresh", "stage_all": True,
        "staged_tree": fresh_e["staged_tree"], "branch": fresh_e["branch"]})
    assert code == 200 and done_e.get("ok") is True, done_e
    assert "e.txt" in _git(root, "ls-tree", "-r", "--name-only", "HEAD").stdout


def test_review_js_drops_dead_expected_fields():
    src = (STATIC_DIR / "views" / "review.js").read_text(encoding="utf-8")
    assert "payload.expected_staged_tree" not in src
    assert "payload.expected_branch" not in src
    assert "staged_tree: previewTree" in src
    assert "branch: previewBranch" in src
    assert "Not a Git repository" in src


# --------------------------------------------------------------------------
# W017 runner per-workspace state / reattach
# --------------------------------------------------------------------------

class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def runner_static_server():
    from pedacito.local_server import LocalHTTPServer
    handler = partial(_QuietHandler, directory=str(STATIC_DIR))
    server = LocalHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_runner_reattach_by_run_id_and_stop_binding(runner_static_server: str):
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(runner_static_server and f"{runner_static_server}/index.html")
            res = page.evaluate(
                """async () => {
                    const { PDC, S } = await import('/app.js');
                    S.status.root = '/proj/alpha';
                    const calls = [];
                    const stopBodies = [];
                    let stopped = false;
                    PDC.api = (path, body) => {
                        if (path.startsWith('/api/runner/stream')) {
                            calls.push(path);
                            return Promise.resolve({
                                ok: true,
                                command: 'python crash.py',
                                chunk: stopped ? '' : 'partial output\\n',
                                next_offset: stopped ? 15 : 15,
                                running: !stopped,
                                exit_code: stopped ? 1 : null,
                                duration_ms: stopped ? 12 : 0,
                            });
                        }
                        if (path === '/api/runner/stop') {
                            stopBodies.push(body);
                            stopped = true;
                            return Promise.resolve({ ok: true, processes: [] });
                        }
                        if (path === '/api/procs') {
                            return Promise.resolve({ ok: true, processes: [] });
                        }
                        return Promise.resolve({ ok: true });
                    };
                    const mod = await import('/views/runner_drawer.js');
                    mod.reattachRunnerRun('run-reattach', '/proj/alpha');
                    mod.openRunnerDrawer();
                    await new Promise((r) => setTimeout(r, 120));
                    const alphaWrap = () => {
                        const wraps = document.querySelectorAll('.runner-modal-wrap');
                        return wraps[wraps.length - 1];
                    };
                    const alphaStopVisible = !!alphaWrap().querySelector('#runnerStopBtn');
                    const alphaOut = alphaWrap().querySelector('.runner-pre')?.textContent || '';
                    // Switch away to beta: alpha output/Stop are not shown there.
                    S.status.root = '/proj/beta';
                    mod.openRunnerDrawer();
                    const betaStop = !!alphaWrap().querySelector('#runnerStopBtn');
                    const betaPre = !!alphaWrap().querySelector('.runner-pre');
                    // Switch back to alpha: retained state, click Stop bound to run id.
                    S.status.root = '/proj/alpha';
                    mod.openRunnerDrawer();
                    await new Promise((r) => setTimeout(r, 60));
                    alphaWrap().querySelector('#runnerStopBtn')?.click();
                    await new Promise((r) => setTimeout(r, 150));
                    const stopVisibleAfter = !!alphaWrap().querySelector('#runnerStopBtn');
                    const fixShown = Array.from(alphaWrap().querySelectorAll('button'))
                        .some((b) => /Fix This Crash/i.test(b.textContent || ''));
                    return {
                        calls, stopBodies, alphaStopVisible, alphaOut,
                        betaStop, betaPre, stopVisibleAfter, fixShown,
                    };
                }"""
            )
        finally:
            browser.close()

    assert res["alphaStopVisible"] is True
    assert "partial output" in res["alphaOut"]
    assert res["betaStop"] is False
    assert res["betaPre"] is False
    assert res["stopBodies"] and res["stopBodies"][0].get("id") == "run-reattach"
    assert any("id=run-reattach" in c for c in res["calls"])
    assert res["stopVisibleAfter"] is False
    assert res["fixShown"] is True


# --------------------------------------------------------------------------
# W020 notification privacy parity (loopback webhook + real notify-send argv)
# --------------------------------------------------------------------------

class _WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        self.server.received.append(raw.decode("utf-8"))  # type: ignore[attr-defined]
        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def webhook_server():
    srv = LocalHTTPServer(("127.0.0.1", 0), _WebhookHandler)
    srv.received = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv, f"http://127.0.0.1:{srv.server_address[1]}/notify"
    finally:
        srv.shutdown()
        srv.server_close()


class _PlatformSys:
    """Proxy so notify sees sys.platform='linux' without mutating global sys
    (shutil.which on Windows still needs the real win32 PATHEXT search)."""

    def __init__(self, platform: str) -> None:
        self.platform = platform

    def __getattr__(self, name: str):
        return getattr(sys, name)


def _fake_notify_send(tmp_path: Path, monkeypatch) -> Path:
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    capture = tmp_path / "desktop_notify.txt"
    if sys.platform == "win32":
        # Windows CreateProcess cannot execute the POSIX sh script; use a
        # real executable .cmd shim that captures the forwarded argv.
        script = bindir / "notify-send.cmd"
        script.write_text(
            "@echo off\n"
            ">>\"%PEDACITO_NOTIFY_CAPTURE%\" echo %*\n",
            encoding="utf-8",
        )
    else:
        script = bindir / "notify-send"
        script.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$@\" >> \"$PEDACITO_NOTIFY_CAPTURE\"\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | 0o111)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PEDACITO_NOTIFY_CAPTURE", str(capture))
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("PEDACITO_NOTIFY_DETAILED", raising=False)
    monkeypatch.setattr(notify, "sys", _PlatformSys("linux"))
    return capture


def _notify_cfg(url: str) -> Config:
    return Config(
        notify_desktop=True,
        notify_bell=False,
        notify_gui=True,
        notify_webhook_url=url,
        notify_webhook_events=["done", "failed", "permission", "budget"],
        fetch_allowed_hosts=("127.0.0.1",),
    )


def _assert_no_leak(text: str) -> None:
    for bad in (
        "secret_client_project", "/tmp/private-app/secret_client_project/app.py",
        "sess-secret-1234", CANARY, "Auth failed", "sk-canary",
    ):
        assert bad not in text, (bad, text)


def test_notification_privacy_default_and_explicit_opt_in(
        gui, tmp_path, monkeypatch, webhook_server):
    srv, url = webhook_server
    capture = _fake_notify_send(tmp_path, monkeypatch)
    cfg = _notify_cfg(url)
    body = (f"Finished editing /tmp/private-app/secret_client_project/app.py "
            f"with key {CANARY}")
    note = notify.make_notification(
        "failed", body, session_id="sess-secret-1234",
        project="secret_client_project", cost_usd=0.0123)
    gui_seen: list[dict] = []
    result = notify.dispatch(cfg, note, gui_sink=gui_seen.append)
    assert result["desktop"] == "sent" and result["webhook"] == "sent", result
    assert gui_seen

    assert len(srv.received) == 1
    hook = srv.received[0]
    _assert_no_leak(hook)
    payload = json.loads(hook)
    assert payload["event"] == "failed"
    assert payload["project"] == "" and payload["session_id"] == ""
    assert "Finished editing" not in payload["body"]

    desktop = capture.read_text(encoding="utf-8")
    _assert_no_leak(desktop)
    _assert_no_leak(json.dumps(gui_seen[-1], ensure_ascii=False))

    # GUI _notify_job path: real Job + real dispatch_async -> wire/argv capture.
    srv.received.clear()
    capture.write_text("", encoding="utf-8")
    job = core.Job(42, "task", "Edit /tmp/private-app/secret_client_project/app.py")
    job.terminal_status = "failed"
    err = (f"Auth failed for /tmp/private-app/secret_client_project/app.py "
           f"using key {CANARY}")
    jobs._notify_job(job, err, cfg, "secret_client_project", "sess-secret-1234")
    deadline = time.time() + 5.0
    while time.time() < deadline and (
            not srv.received or not capture.read_text(encoding="utf-8").strip()):
        time.sleep(0.05)
    assert srv.received and capture.read_text(encoding="utf-8").strip()
    _assert_no_leak(srv.received[-1])
    _assert_no_leak(capture.read_text(encoding="utf-8"))
    job_payload = json.loads(srv.received[-1])
    assert job_payload["event"] == "failed"
    assert job_payload["project"] == "" and job_payload["session_id"] == ""
    assert "Auth failed" not in job_payload["body"]

    # Explicit opt-in keeps redacted detail (secret still redacted).
    opt_in = Config(notify_desktop=False, notify_bell=False, notify_gui=True)
    opt_in.notify_detailed = True
    seen: list[dict] = []
    note2 = notify.make_notification(
        "failed", body, session_id="sess-secret-1234",
        project="secret_client_project")
    notify.dispatch(opt_in, note2, gui_sink=seen.append)
    detailed = seen[-1]
    assert detailed["project"] == ""
    assert detailed["session_id"] == "sess-secret-1234"
    assert "Finished editing" in detailed["body"]
    assert "/tmp/private-app/secret_client_project/app.py" not in detailed["body"]
    assert "secret_client_project" not in json.dumps(detailed)
    assert CANARY not in json.dumps(detailed)
