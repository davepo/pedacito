"""WP-9206-A real-boundary regression tests for the focused P2 wargames.

Covers W049 (remote permission receipts + dead HMAC branch), W005 (read-only
checkout diagnosis + writable copy), W065 (full CSV/TSV csv.reader parsing),
W067 (CommonMark fence scanner for /copy code), W088 (truncated JSONL trace
surfacing through real HTTP + trace.js banner), W036/W039 (missed scheduler
occurrences, max_minutes=0 semantics, fractional auto --max-minutes), W050
(visualViewport keyboard inset) and the two RV-9200 cleanups.
"""
from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_gui import gui as _shared_gui  # noqa: E402,F401

from pedacito import config as config_mod  # noqa: E402
from pedacito import domcheck  # noqa: E402
from pedacito import events as events_mod  # noqa: E402
from pedacito import remote_server as rs  # noqa: E402
from pedacito import references, scheduler, workspace  # noqa: E402
from pedacito.cli.parser import build_parser  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core as gui_core  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from pedacito.tui import commands as tui_commands  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _http(port: int, method: str, path: str, body=None, headers=None):
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    data = json.dumps(body) if body is not None else None
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read()
    out = (resp.status, dict(resp.getheaders()), raw)
    conn.close()
    return out


# ---------------------------------------------------------------------------
# W049 — remote permission receipts (200 matching retry / 409 conflict)
# ---------------------------------------------------------------------------

def _start_remote(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "cfg" / "config.toml")
    manager = rs.RemoteManager(token_ttl_s=3600, read_only=False)
    rs.install_routes(manager)
    handler = rs.RemoteHandler.make(manager)
    srv = LocalHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return manager, srv, thread, srv.server_address[1]


def _pair_remote(port: int, manager) -> tuple[str, str]:
    code = manager.pairing.issue_code()
    st, _h, raw = _http(port, "POST", "/api/remote/pair", {"code": code})
    assert st == 200, raw
    body = json.loads(raw)
    return body["token"], body["csrf"]


def _park_permission(category: str = "shell", summary: str = "Run `echo ok`"):
    result: dict = {}

    def worker():
        ok, detail = gui_core.STATE.request_permission({
            "category": category,
            "action_summary": summary,
            "detail": "echo ok",
            "key": summary,
        })
        result.update(ok=ok, detail=detail)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    deadline = time.monotonic() + 5.0
    pending = None
    while time.monotonic() < deadline:
        pending = gui_core.STATE.pending_permission
        if pending and pending.get("id"):
            break
        time.sleep(0.02)
    assert pending and pending.get("id"), "permission request never parked"
    return str(pending["id"]), t, result


def test_w049_permission_receipts_match_200_conflict_409_and_dead_hmac_branch(
        gui, tmp_path, monkeypatch):
    manager, srv, thread, port = _start_remote(tmp_path, monkeypatch)
    try:
        token, csrf = _pair_remote(port, manager)
        headers = {"Authorization": "Bearer " + token,
                   "X-Pedacito-CSRF": csrf}

        pid, worker, result = _park_permission()
        st, _h, raw = _http(port, "POST", "/api/remote/permission",
                            {"request_id": pid, "decision": "allow_once"},
                            headers=headers)
        assert st == 200, raw
        assert json.loads(raw)["decided"] == "allow_once"
        worker.join(timeout=5)
        assert result.get("ok") is True

        # Matching retry confirms the already-applied decision without error.
        st, _h, raw = _http(port, "POST", "/api/remote/permission",
                            {"request_id": pid, "decision": "allow_once"},
                            headers=headers)
        assert st == 200, raw
        body = json.loads(raw)
        assert body["ok"] is True and body.get("idempotent") is True

        # Conflicting retry for the same request_id is a distinct 409.
        st, _h, raw = _http(port, "POST", "/api/remote/permission",
                            {"request_id": pid, "decision": "deny"},
                            headers=headers)
        assert st == 409, raw
        conflict = json.loads(raw)
        assert conflict["ok"] is False and conflict.get("conflict") is True
        assert "conflicting decision" in conflict["detail"].lower()

        # The old dead HMAC signature branch returned 200 without applying the
        # decision. Even with a relay object claiming a valid signature, the
        # real broker must receive and apply the decision.
        class _AcceptingRelay:
            def verify_callback(self, *args, **kwargs):
                return True

        manager.relay = _AcceptingRelay()
        pid2, worker2, result2 = _park_permission(summary="Run `echo sig`")
        st, _h, raw = _http(port, "POST", "/api/remote/permission",
                            {"request_id": pid2, "decision": "deny",
                             "signature": "not-a-real-signature"},
                            headers=headers)
        assert st == 200, raw
        assert json.loads(raw)["decided"] == "deny"
        worker2.join(timeout=5)
        assert result2.get("ok") is False
        assert gui_core.STATE.pending_permission is None
    finally:
        if gui_core.STATE.pending_permission:
            try:
                gui_core.STATE.decide_permission(
                    gui_core.STATE.pending_permission["id"], "deny")
            except Exception:
                pass
        srv.shutdown()
        srv.server_close()
        thread.join(5)


# ---------------------------------------------------------------------------
# W005 — read-only checkout diagnosis, source preservation, writable copy
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod semantics")
def test_w005_read_only_checkout_diagnosis_and_writable_copy(tmp_path):
    repo = tmp_path / "ro_repo"
    repo.mkdir()
    src = repo / "app.py"
    src.write_text("VALUE = 7\n", encoding="utf-8")
    before = src.read_bytes()
    repo_mode = repo.stat().st_mode
    src_mode = src.stat().st_mode
    try:
        src.chmod(0o444)
        repo.chmod(0o555)
        diag = workspace.diagnose_state_dir(repo)
        assert diag["writable"] is False
        assert str(repo.resolve() / ".pedacito") in diag["guidance"]
        assert "writable copy" in diag["guidance"]
        assert "worktree" in diag["guidance"]

        with pytest.raises(workspace.WorkspaceReadOnlyError) as excinfo:
            workspace.ensure(repo)
        err = excinfo.value
        assert isinstance(err, config_mod.ConfigError)
        assert isinstance(err, PermissionError)
        assert str(repo.resolve() / ".pedacito") in str(err)
        assert "--root" in str(err) and "worktree" in str(err)
        assert err.source_preserved is True

        with pytest.raises(workspace.WorkspaceReadOnlyError):
            workspace.acquire_lock(repo)

        # Source bytes and tree are untouched: no .pedacito or ignore file.
        assert src.read_bytes() == before
        assert not (repo / ".pedacito").exists()
        assert not (repo / ".pedacitoignore").exists()

        copy_path = workspace.create_writable_copy(
            repo, tmp_path / "writable_copy")
        assert (copy_path / "app.py").read_bytes() == before
        assert not (copy_path / ".pedacito").exists()
        assert copy_path.stat().st_mode & 0o200
        assert src.read_bytes() == before
        # The writable copy can be initialized normally.
        assert workspace.ensure(copy_path) == copy_path / ".pedacito"
    finally:
        repo.chmod(repo_mode)
        src.chmod(src_mode)


# ---------------------------------------------------------------------------
# W065 — full quoted/multiline CSV and TSV parsed with csv.reader
# ---------------------------------------------------------------------------

def _write_delimited(path: Path, delim: str, nrows: int) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter=delim)
        w.writerow(["id", "name", "note"])
        for i in range(1, nrows + 1):
            note = f"row {i} first line\nsecond line, with comma"
            w.writerow([str(i), f"Item {i}, quoted", note])


def test_w065_multiline_quoted_csv_and_tsv_parse_full_logical_records(tmp_path):
    csv_path = tmp_path / "multiline.csv"
    _write_delimited(csv_path, ",", 60)
    physical = csv_path.read_text(encoding="utf-8").count("\n")
    assert physical > 100                       # >50 physical lines + embedded
    (chunk,) = references.chunk_reference("multiline.csv", csv_path)
    assert chunk.signature == "table: 3 columns x 60 data rows"
    assert chunk.start == 1 and chunk.end == physical
    assert "row 1 first line second line, with comma" in chunk.docline
    assert "Item 60" in chunk.docline          # last logical row is sampled
    source_rows = list(csv.reader(io.StringIO(chunk.source)))
    assert source_rows[0] == ["id", "name", "note"]
    assert source_rows[1][0] == "1"

    tsv_path = tmp_path / "multiline.tsv"
    _write_delimited(tsv_path, "\t", 57)
    (chunk_tsv,) = references.chunk_reference("multiline.tsv", tsv_path)
    assert chunk_tsv.signature == "table: 3 columns x 57 data rows"
    assert "row 57 first line second line, with comma" in chunk_tsv.docline


# ---------------------------------------------------------------------------
# W067 — CommonMark line-based nested fence scanner for /copy code
# ---------------------------------------------------------------------------

def _tui_session(tmp_path: Path) -> TuiSession:
    cfg = Config(check_for_updates=False)
    cfg.model = "stub"
    cfg.context_tokens = 32768
    cfg.auto_route_specialties = False
    cfg.auto_evict_servers = False
    return TuiSession(tmp_path, cfg, client=None, headless=True,
                      stdin=io.StringIO(""), stdout=io.StringIO())


def test_w067_copy_code_nested_4_backtick_and_tilde_fences(tmp_path, monkeypatch):
    session = _tui_session(tmp_path)
    copied: list[bytes] = []

    def fake_run(argv, input=b"", capture_output=False, timeout=None, **kw):
        copied.append(input)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(tui_commands.os, "name", "posix")
    monkeypatch.setattr(tui_commands.sys, "platform", "linux")
    monkeypatch.setattr(tui_commands.subprocess, "run", fake_run)
    try:
        nested = (
            "Answer:\n"
            "````markdown\n"
            "# Demo\n"
            "  ```python\n"
            "  print(\"hello\")\n"
            "  ```\n"
            "~~~\n"
            "tilde stays literal\n"
            "~~~\n"
            "````\n"
        )
        session.append(nested, "assistant")
        session.handle_line("/copy code")
        expected = (
            "# Demo\n"
            "  ```python\n"
            "  print(\"hello\")\n"
            "  ```\n"
            "~~~\n"
            "tilde stays literal\n"
            "~~~\n"
        )
        assert copied[-1].decode("utf-8") == expected

        tilde = "Text\n~~~bash\necho tilde\n~~~\n"
        session.append(tilde, "assistant")
        session.handle_line("/copy code")
        assert copied[-1].decode("utf-8") == "echo tilde\n"
    finally:
        session.close()


# ---------------------------------------------------------------------------
# W088 — truncated JSONL diagnostics through /api/trace/runs, /api/trace, JS
# ---------------------------------------------------------------------------

def test_w088_truncated_jsonl_surfaces_through_real_trace_api_and_banner(
        gui, tmp_path):
    root = tmp_path / "trace_proj"
    ev_dir = root / ".pedacito" / events_mod.EVENT_DIR
    ev_dir.mkdir(parents=True)
    log = ev_dir / "20261214-234555-337206.jsonl"
    records = [
        {"t": 0.01, "kind": "step", "session_id": "s1", "seq": 1,
         "action": "read", "file": "app.py"},
        {"t": 0.02, "kind": "call", "session_id": "s1", "seq": 2,
         "prompt_tokens": 10, "completion_tokens": 2,
         "model": "m", "provider": "p"},
        {"t": 0.03, "kind": "exit", "session_id": "s1", "seq": 3, "code": 0},
    ]
    log.write_text(
        "".join(json.dumps(r) + "\n" for r in records)
        + '{"t": 999.0, "kind": "finish", "ok": true, "summary": "TRUNCATED_RECORD',
        encoding="utf-8",
    )
    with gui_server.STATE.lock:
        old_root, old_sid = gui_server.STATE.root, gui_server.STATE.session_id
        gui_server.STATE.root = root
        gui_server.STATE.session_id = "s1"
    try:
        st, runs = gui.get("/api/trace/runs?limit=30")
        assert st == 200 and runs["ok"] is True, runs
        assert runs["malformed_count"] >= 1
        assert runs["truncated_count"] >= 1
        assert runs["incomplete"] is True
        run = next(r for r in runs["runs"] if r["run_id"] == "s1")
        assert run["malformed_count"] >= 1
        assert run["truncated_count"] >= 1
        assert run["incomplete"] is True

        st, trace_resp = gui.get("/api/trace?run=s1")
        assert st == 200 and trace_resp["ok"] is True, trace_resp
        assert trace_resp["malformed_count"] >= 1
        assert trace_resp["truncated_count"] >= 1
        assert trace_resp["incomplete"] is True
        nested = trace_resp["trace"]
        assert nested["malformed_count"] >= 1
        assert nested["truncated_count"] >= 1
        assert nested["incomplete"] is True
        assert any(s["kind"] == "tool" for s in nested["spans"])
    finally:
        with gui_server.STATE.lock:
            gui_server.STATE.root = old_root
            gui_server.STATE.session_id = old_sid

    # The GUI trace view renders an explicit visible incomplete-trace banner
    # and preserves the malformed/truncated counts from the API payload.
    js = (STATIC / "views" / "trace.js").read_text(encoding="utf-8")
    assert "function incompleteBanner" in js
    assert 'id="traceIncomplete"' in js
    assert "incompleteBanner(d)" in js
    assert "malformed_count" in js and "truncated_count" in js
    assert "not silently dropped" in js


# ---------------------------------------------------------------------------
# W036 / W039 — scheduler missed due minutes, 0 semantics, fractional auto cap
# ---------------------------------------------------------------------------

def _noop_guard(monkeypatch):
    monkeypatch.setattr(scheduler.workspace, "acquire_lock",
                        lambda *a, **k: "lock")
    monkeypatch.setattr(scheduler.workspace, "release_lock",
                        lambda *a, **k: None)
    monkeypatch.setattr(scheduler.sandbox, "enforce_unattended_gate",
                        lambda *a, **k: None)
    monkeypatch.setattr(scheduler.notify, "dispatch", lambda c, note: {})


def test_w036_missed_due_minutes_across_poller_pause_are_recorded(
        tmp_path, monkeypatch):
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    _noop_guard(monkeypatch)
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", tmp_path / "state")
    spec = scheduler.ScheduleSpec(
        "pause", "3 2 * * *", str(tmp_path), "task")
    monkeypatch.setattr(scheduler, "load_schedules", lambda: [spec])
    dispatched: list = []
    monkeypatch.setattr(
        scheduler, "run_due",
        lambda s, c, now, **k: dispatched.append(now) or {"event": "done"})

    times = [datetime(2026, 1, 1, 2, 0), datetime(2026, 1, 1, 2, 6)]
    step = {"i": 0}

    def _now():
        return times[min(step["i"], len(times) - 1)]

    def _sleep(_seconds):
        step["i"] += 1

    def _stop():
        return step["i"] >= len(times)

    result = scheduler.run_scheduler(
        cfg, poll_seconds=1.0, stop=_stop, _now=_now, _sleep=_sleep)
    assert dispatched == []
    assert result == {"ran": 0, "missed": 1}
    missed_due = datetime(2026, 1, 1, 2, 3)
    rec_path = scheduler._occurrence_path("pause", missed_due)
    assert rec_path.is_file()
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    assert rec["state"] == "missed" and rec["event"] == "missed"
    assert rec["ok"] is False
    assert "paused" in rec["error"]


def test_w039_max_minutes_zero_is_no_limit_in_scheduler_and_runner(
        tmp_path, monkeypatch):
    cfg = Config()
    cfg.log_events = False
    cfg.log_sessions = False
    _noop_guard(monkeypatch)
    ran = []

    def runner(workdir, task, c, **kw):
        ran.append(kw.get("max_minutes"))
        return {"ok": True, "output": "", "cost_usd": 0.0}

    out = scheduler.run_task_guarded(
        cfg, tmp_path, "task", max_minutes=0, runner=runner,
        session_id="zero-cap")
    assert out["ok"] is True and out["event"] == "done"
    assert ran == [0.0]

    captured: dict = {}

    def fake_run(argv, *, timeout=None, cwd=None, env=None):
        captured.update(argv=list(argv), timeout=timeout)
        return {"returncode": 0, "stdout": "{}", "stderr": "",
                "timed_out": False, "spawn_error": False}

    monkeypatch.setattr(scheduler, "run_command", fake_run)
    scheduler.default_runner(tmp_path, "task", None, max_minutes=0)
    idx = captured["argv"].index("--max-minutes")
    assert captured["argv"][idx + 1] == "0"
    assert captured["timeout"] is None

    # Real argparse parser accepts fractional floats for `pdc auto --max-minutes`.
    parsed = build_parser().parse_args(
        ["auto", ".", "--max-minutes", "0.5"])
    assert parsed.max_minutes == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# W050 — visualViewport keyboard-inset handling (real browser when available)
# ---------------------------------------------------------------------------

def test_w050_chat_js_has_visual_viewport_keyboard_inset_handling():
    js = (STATIC / "views" / "chat.js").read_text(encoding="utf-8")
    assert "window.visualViewport" in js
    assert "visualViewport" in js
    assert "--keyboard-inset" in js
    assert "keyboard-open" in js
    assert "addEventListener('resize'" in js
    assert "addEventListener('scroll'" in js
    assert "sendBtn" in js


@requires_pw
def test_w050_visual_viewport_keyboard_keeps_composer_reachable(gui):
    from playwright.sync_api import sync_playwright

    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert st == 200 and body.get("ok") is True, body
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 375, "height": 812})
            page.add_init_script("""
                (() => {
                  const listeners = {};
                  const vv = {
                    height: 420,
                    width: 375,
                    offsetTop: 0,
                    offsetLeft: 0,
                    addEventListener(type, fn) {
                      (listeners[type] || (listeners[type] = [])).push(fn);
                    },
                    removeEventListener(type, fn) {
                      const arr = listeners[type] || [];
                      const i = arr.indexOf(fn);
                      if (i >= 0) arr.splice(i, 1);
                    },
                    fire(type) {
                      (listeners[type] || []).slice().forEach((fn) => fn({ type }));
                    }
                  };
                  Object.defineProperty(window, 'visualViewport', {
                    configurable: true, value: vv
                  });
                  window.__vv = vv;
                })();
            """)
            page.goto(f"http://127.0.0.1:{gui.port}/",
                      wait_until="domcontentloaded")
            page.wait_for_function(
                "() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded === true",
                timeout=15000)
            page.wait_for_selector("#sendBtn")
            page.wait_for_selector("#input")
            if page.locator(".overlay").count():
                page.keyboard.press("Escape")
                page.wait_for_function(
                    "() => !document.querySelector('.overlay')", timeout=5000)
            page.click("#input")
            page.keyboard.type("draft survives keyboard")
            page.evaluate("() => window.__vv.fire('resize')")
            metrics = page.evaluate("""() => {
                const send = document.getElementById('sendBtn').getBoundingClientRect();
                const inp = document.getElementById('input').getBoundingClientRect();
                const rootStyle = getComputedStyle(document.documentElement);
                return {
                    inset: rootStyle.getPropertyValue('--keyboard-inset').trim(),
                    kbClass: document.body.classList.contains('keyboard-open'),
                    sendBottom: send.bottom,
                    inpBottom: inp.bottom,
                    draft: document.getElementById('input').value,
                };
            }""")
            assert metrics["inset"] == "392px", metrics
            assert metrics["kbClass"] is True
            # 420px visual viewport height: composer controls stay above it.
            assert metrics["sendBottom"] <= 422, metrics
            assert metrics["inpBottom"] <= 422, metrics
            assert metrics["draft"] == "draft survives keyboard"

            # Rotation with the keyboard still open keeps controls reachable.
            page.set_viewport_size({"width": 812, "height": 375})
            page.evaluate("() => { window.__vv.height = 220; window.__vv.fire('resize'); }")
            rotated = page.evaluate("""() => {
                const send = document.getElementById('sendBtn').getBoundingClientRect();
                const inp = document.getElementById('input').getBoundingClientRect();
                return { sendBottom: send.bottom, inpBottom: inp.bottom,
                         sendRight: send.right };
            }""")
            assert rotated["sendBottom"] <= 222, rotated
            assert rotated["inpBottom"] <= 222, rotated
            assert rotated["sendRight"] <= 812, rotated
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# RV-9200 minor cleanups
# ---------------------------------------------------------------------------

def test_rv9200_duplicate_checkpoint_diff_removed_and_import_fixed():
    git_src = (ROOT / "pedacito" / "gui" / "routes" / "git.py").read_text(
        encoding="utf-8")
    assert git_src.count('@get("/api/checkpoints/diff")') == 0
    proj_src = (ROOT / "pedacito" / "gui" / "routes" / "projects.py").read_text(
        encoding="utf-8")
    assert "from .. import external_backups" not in proj_src
    assert "from pedacito import external_backups" in proj_src
