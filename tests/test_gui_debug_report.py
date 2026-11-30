"""WP-5306: the GUI Debug Report route, its modal and the manual-share guarantee.

The route returns the same redacted report `pdc debug-report` writes. These
tests pin the open-project success path (sections, filename, redaction), the
no-project refusal, the loopback/Origin guard, and the static promises of the
modal: text nodes only, no network call, and a revoked Blob URL after save.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito.gui import core, server, settings_api  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "pedacito" / "gui" / "static" / "app.js"
PLAN_JS = ROOT / "pedacito" / "gui" / "static" / "views" / "plan.js"

SECTIONS = (
    "## Environment & Config",
    "## Failure Timeline",
    "## Classified Findings",
    "## Suspected Harness vs. Environment Causes",
    "## Redacted Evidence Excerpts",
)


class Client:
    def __init__(self, port):
        self.port = port

    def req(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        data = raw if raw is not None else (
            None if body is None and method == "GET" else json.dumps(body or {}))
        conn.request(method, path, body=data, headers=hdrs)
        r = conn.getresponse()
        payload = r.read()
        out = (r.status, dict(r.getheaders()), payload)
        conn.close()
        return out

    def post(self, path, body=None, headers=None):
        status, _h, data = self.req("POST", path, body or {}, headers=headers)
        return status, json.loads(data)


@pytest.fixture
def gui(tmp_path, monkeypatch):
    """A fresh GUI server on a free loopback port with an isolated config."""
    cfg_path = tmp_path / "cfg" / "config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(core, "RECENT_FILE", tmp_path / "cfg" / "gui_recent.json")
    for var in [k for k in os.environ if k.startswith("PEDACITO_")]:
        monkeypatch.delenv(var)
    core.STATE.__init__()
    srv = server.create_server(0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True,
                              name="pedacito-debug-report-gui")
    thread.start()
    client = Client(srv.server_address[1])
    client.tmp = tmp_path
    yield client
    core.STATE.bus.close()
    srv.shutdown()
    srv.server_close()
    thread.join(5)
    core.STATE.__init__()
    core.STATE.bus.close()


def _project(tmp_path: Path) -> Path:
    """A project whose log and events carry a secret and a home path."""
    root = tmp_path / "proj"
    events = root / ".pedacito" / "events"
    events.mkdir(parents=True)
    records = [
        {"t": 1.0, "kind": "gate_error", "session_id": "s1", "seq": 1,
         "gate": "syntax", "file": "a.py"},
        {"t": 2.0, "kind": "exit", "session_id": "s1", "seq": 2, "code": 1},
    ]
    (events / "20260101-000000-1.jsonl").write_text(
        "".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
    secret = "sk-" + "a" * 30
    (root / ".pedacito" / "log.txt").write_text(
        f"start\nERROR: token {secret} in {Path.home()}/proj/a.py\n"
        "WARNING: retrying\nall done\n", encoding="utf-8")
    (root / "PLAN.md").write_text(
        "# Plan\n- [x] done task\n- [!] failed task\n- [ ] open task\n",
        encoding="utf-8")
    return root


@pytest.fixture
def project(gui, tmp_path):
    root = _project(tmp_path)
    with core.STATE.lock:
        core.STATE.root = root
    return root


def _section_of(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


def test_debug_report_route_returns_redacted_markdown(gui, project):
    status, body = gui.post("/api/debug-report", {"use_model": False})
    assert status == 200 and body["ok"] is True
    markdown = body["markdown"]
    for heading in SECTIONS:
        assert heading in markdown, heading
    assert body["schema"] == "pedacito.debug-report/1"
    assert body["model_status"] == "skipped"
    assert re.fullmatch(r"pedacito-debug-report-\d{8}-\d{6}\.md", body["filename"])
    stats = body["redaction_stats"]
    assert stats.get("redacted", 0) + stats.get("masked", 0) >= 1
    assert stats.get("home_paths", 0) >= 1
    assert "sk-" + "a" * 30 not in json.dumps(body)
    assert str(Path.home()) not in json.dumps(body)
    assert "<HOME>" in markdown
    assert "nothing was uploaded" in markdown


def test_debug_report_route_defaults_to_last_run(gui, project):
    status, body = gui.post("/api/debug-report", {"use_model": False, "run": "  "})
    assert status == 200 and body["ok"] is True
    assert "Run: `last`" in body["markdown"]


def test_debug_report_route_refuses_without_an_open_project(gui):
    with core.STATE.lock:
        core.STATE.root = None
    status, body = gui.post("/api/debug-report", {"use_model": False})
    assert status == 400
    assert body["ok"] is False and body["detail"]


def test_debug_report_route_refuses_foreign_origin(gui, project):
    status, _h, _b = gui.req("POST", "/api/debug-report", {"use_model": False},
                             headers={"Origin": "http://evil.example"})
    assert status == 403
    status, _h, _b = gui.req("POST", "/api/debug-report", {"use_model": False},
                             headers={"Origin": "null"})
    assert status == 403
    status, body = gui.post("/api/debug-report", {"use_model": False},
                            headers={"Origin": f"http://127.0.0.1:{gui.port}"})
    assert status == 200 and body["ok"] is True


def test_debug_report_route_is_post_only():
    assert "/api/debug-report" in server.POST_ROUTES
    assert "/api/debug-report" not in server.GET_ROUTES


def test_debug_report_modal_is_text_only_and_manual_share():
    js = APP_JS.read_text(encoding="utf-8")
    section = _section_of(js, "function debugReportDialog() {",
                          "PDC.openDebugReport = debugReportDialog;")
    assert "innerHTML" not in section
    assert "outerHTML" not in section
    assert "textContent = markdown" in section
    assert "PDC.api('/api/debug-report'" in section
    assert "copyText(markdown)" in section
    assert "text/markdown;charset=utf-8" in section
    assert "URL.revokeObjectURL(url)" in section
    assert "download: filename" in section
    assert "fetch(" not in section
    assert "github" not in section.lower()
    assert "gui.debug_report.include_model" in section
    assert "PDC.openDebugReport = debugReportDialog" in js


def test_debug_report_entry_points_are_wired():
    js = APP_JS.read_text(encoding="utf-8")
    plan = PLAN_JS.read_text(encoding="utf-8")
    menu = js.index("gui.menu.autopsy', null, 'Why did this fail?")
    item = js.index("gui.menu.debug_report', null, 'Debug Report", menu)
    row = js[item:item + 400]
    assert "action=${debugReportDialog}" in row
    assert "disabled=${!s.root}" in row
    assert "PDC.openDebugReport && PDC.openDebugReport()" in plan
    assert "ilv-card finish" in plan
    autopsy = _section_of(js, "function autopsyDialog() {",
                          "// On-demand project checks")
    assert "debugReportDialog()" in autopsy
