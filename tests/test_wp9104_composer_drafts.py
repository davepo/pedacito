"""WP-9104 (Task 4B): Guarded Web Storage (W001), Scoped Drafts & Options (W003, Item 10),
Scratchpad First Question (N1, Item 8), Busy Side Commands / Steering Ack / Multiline Queue Editor
& Password Prompt (Item 9), Attachment & Voice Ownership (N3, I1), Multimodal & Text Limits
(I2, P2), Duplicate Submit Guard (W100), IME Guard (W011), Honest Clipboard (I3), and LH5 Pill Sync.
"""
from __future__ import annotations

import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)

# Minimal valid 1x1 PNG bytes for image attachment tests
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)


class _MockGuiServer:
    """Thread-safe configurable HTTP server serving real static GUI assets + mocked APIs."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.status_by_session: dict[str, dict] = {
            "gui-default": self._default_status("gui-default"),
        }
        self.messages_by_session: dict[str, list[dict]] = {
            "gui-default": [],
        }
        self.next_msg_id = 1
        self.steer_ok = True
        self.steer_detail = "allow_steering is off."
        self.chat_delay_s = 0.0
        self.scan_delay_s = 0.0
        self.voice_delay_s = 0.0
        self.voice_text = "dictated draft text"
        self.suggest_items = [
            {"kind": "file", "label": "src/app.py", "insert": "@src/app.py", "detail": "workspace file"},
            {"kind": "file", "label": "src/mi módulo.py", "insert": "@src/mi módulo.py", "detail": "workspace file"},
            {"kind": "file", "label": "docs/設計.md", "insert": "@docs/設計.md", "detail": "workspace file"},
            {"kind": "file", "label": ".env.example", "insert": "@.env.example", "detail": "workspace file"},
        ]
        self.server = None
        self.base_url = ""

    def _default_status(self, sid: str, root: str = "", thread_id: str = "t-default") -> dict:
        return {
            "session_id": sid,
            "root": root,
            "has_index": bool(root),
            "indexed": bool(root),
            "active_thread_id": thread_id,
            "thread_title": "Main",
            "threads": [{"id": thread_id, "title": "Main", "message_count": 0}],
            "profile": "default",
            "default_profile": "default",
            "profiles": ["default", "vision"],
            "profile_models": {"default": "qwen3-8b", "vision": "qwen2.5-vl-7b"},
            "profile_details": [
                {"name": "default", "model": "qwen3-8b", "modality": "text", "vision": False},
                {"name": "vision", "model": "qwen2.5-vl-7b", "modality": "text", "vision": True},
            ],
            "calibration": {
                "default": {"is_hosted": False, "is_image_model": False, "modality": "text", "capabilities": {"images": False}},
                "vision": {"is_hosted": False, "is_image_model": False, "modality": "text", "capabilities": {"images": True}},
            },
            "model": "qwen3-8b",
            "model_ok": True,
            "needs_setup": False,
            "job": None,
            "allow_steering": False,
            "prompt_queue": [],
            "gui_sessions": [
                {"session_id": k, "title": k, "root": v.get("root", ""), "attention_state": "idle"}
                for k, v in getattr(self, "status_by_session", {}).items()
            ] or [{"session_id": "gui-default", "title": "Main", "root": root, "attention_state": "idle"}],
            "recent": [],
            "snapshots": [],
            "messages": list(getattr(self, "messages_by_session", {}).get(sid, [])),
        }

    def set_session(self, sid: str, **updates):
        with self.lock:
            cur = self.status_by_session.get(sid) or self._default_status(sid)
            cur.update(updates)
            self.status_by_session[sid] = cur
            self.messages_by_session.setdefault(sid, [])
            for s in self.status_by_session.values():
                s["gui_sessions"] = [
                    {"session_id": k, "title": k, "root": v.get("root", ""), "attention_state": "idle"}
                    for k, v in self.status_by_session.items()
                ]

    def start(self):
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _sid(self, parsed, body=None) -> str:
                hdr = self.headers.get("X-Pedacito-Session") or ""
                if hdr:
                    return hdr
                qs = parse_qs(parsed.query)
                if qs.get("session_id"):
                    return qs["session_id"][0]
                if isinstance(body, dict) and body.get("session_id"):
                    return str(body["session_id"])
                return "gui-default"

            def _send_json(self, code: int, data: dict):
                raw = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _serve_static(self, rel: str):
                target = (STATIC / rel.lstrip("/")).resolve()
                if not target.is_file() or STATIC.resolve() not in target.parents and target != STATIC.resolve():
                    self.send_response(404)
                    self.end_headers()
                    return
                ext = target.suffix.lower()
                ctype = {
                    ".html": "text/html; charset=utf-8",
                    ".js": "application/javascript; charset=utf-8",
                    ".css": "text/css; charset=utf-8",
                    ".svg": "image/svg+xml",
                    ".png": "image/png",
                    ".json": "application/json",
                }.get(ext, "application/octet-stream")
                data = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _redact_q(self, q_list):
                out = []
                for x in q_list or []:
                    d = dict(x)
                    d["text"] = str(d.get("text") or "").replace("sk-secretvalue1234567890", "<REDACTED_SECRET>")
                    out.append(d)
                return out

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path
                if path == "/":
                    return self._serve_static("index.html")
                if path == "/sw.js":
                    return self._serve_static("sw.js")
                if path.startswith("/static/"):
                    return self._serve_static(path[len("/static/"):])
                if path == "/manifest.webmanifest":
                    return self._send_json(200, {"name": "pedacito"})
                if path == "/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except OSError:
                        pass
                    return
                sid = self._sid(parsed)
                with mock.lock:
                    mock.requests.append({"method": "GET", "path": path, "query": parsed.query, "sid": sid})
                    st = dict(mock.status_by_session.get(sid) or mock._default_status(sid))
                    st["messages"] = list(mock.messages_by_session.get(sid, []))
                    st["prompt_queue"] = self._redact_q(st.get("prompt_queue"))
                if path == "/api/snapshot":
                    return self._send_json(200, {"seq": 1, "messages": st["messages"], "term": "", "status": st})
                if path == "/api/state":
                    return self._send_json(200, st)
                if path == "/api/i18n":
                    return self._send_json(200, {"ok": True, "lang": "en", "supported": ["en", "es"], "catalogs": {"en": {}, "es": {}}})
                if path == "/api/themes":
                    return self._send_json(200, {"ok": True, "active_theme": "slate", "gui_theme": "slate", "themes": {"slate": {}}, "builtin_names": ["slate"], "css_schemes": ["slate"]})
                if path == "/api/voice/status":
                    return self._send_json(200, {"ok": True, "available": True})
                if path == "/api/context/suggest":
                    q = (parse_qs(parsed.query).get("q") or [""])[0].lower()
                    items = [x for x in mock.suggest_items if q in x["label"].lower()]
                    return self._send_json(200, {"ok": True, "items": items, "suggestions": items})
                if path == "/api/commands":
                    return self._send_json(200, {"ok": True, "commands": []})
                if path == "/api/agents":
                    return self._send_json(200, {"ok": True, "agents": []})
                if path in ("/api/review", "/api/plan", "/api/files", "/api/preview", "/api/backups", "/api/checkpoints", "/api/runner/targets"):
                    return self._send_json(200, {"ok": True, "files": [], "indexed": [], "exists": False, "tasks": [], "backups": [], "checkpoints": [], "targets": []})
                return self._send_json(200, {"ok": True})

            def do_POST(self):
                parsed = urlparse(self.path)
                path = parsed.path
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    body = {}
                sid = self._sid(parsed, body)
                with mock.lock:
                    mock.requests.append({
                        "method": "POST", "path": path, "sid": sid,
                        "body": body, "raw_bytes": len(raw_body),
                    })
                if path == "/api/security/scan":
                    if mock.scan_delay_s:
                        time.sleep(mock.scan_delay_s)
                    return self._send_json(200, {"ok": True, "needs_confirmation": False, "findings": []})
                if path == "/api/mode-check":
                    return self._send_json(200, {"ok": True, "mismatch": False, "reason": ""})
                if path in ("/api/chat", "/api/run"):
                    if mock.chat_delay_s:
                        time.sleep(mock.chat_delay_s)
                    prompt = str(body.get("prompt") or body.get("text") or "(attached)")
                    with mock.lock:
                        msgs = mock.messages_by_session.setdefault(sid, [])
                        mid1 = mock.next_msg_id
                        mid2 = mid1 + 1
                        mock.next_msg_id += 2
                        msgs.append({"id": mid1, "role": "user", "mode": body.get("mode", "ask"), "text": prompt})
                        msgs.append({"id": mid2, "role": "assistant", "kind": "answer", "resolved_route": "ask", "text": "Scratchpad answer: " + prompt})
                    return self._send_json(200, {"ok": True, "job": 1, "resolved_route": "ask"})
                if path == "/api/btw":
                    return self._send_json(200, {"ok": True, "answer": "Side answer", "model": "mock-4b"})
                if path == "/api/how":
                    return self._send_json(200, {"ok": True, "answer": "How answer", "text": "How answer", "sources": []})
                if path == "/api/steer":
                    with mock.lock:
                        ok = mock.steer_ok
                        detail = mock.steer_detail
                    if not ok:
                        return self._send_json(409, {"ok": False, "detail": detail})
                    return self._send_json(200, {"ok": True})
                if path.startswith("/api/sessions/") and path.endswith("/queue"):
                    target_sid = path.split("/")[3]
                    action = str(body.get("action") or "enqueue")
                    with mock.lock:
                        st = mock.status_by_session.setdefault(target_sid, mock._default_status(target_sid))
                        q = st.setdefault("prompt_queue", [])
                        if action == "enqueue":
                            txt = str(body.get("text") or "")
                            qid = f"q_{len(q) + 1}"
                            raw_item = {
                                "id": qid,
                                "text": txt,
                                "mode": body.get("mode", "task"),
                                "attachments": body.get("attachments") or [],
                                "pinned": body.get("pinned") or [],
                            }
                            q.append(raw_item)
                            view_txt = txt.replace("sk-secretvalue1234567890", "<REDACTED_SECRET>")
                            view_item = dict(raw_item, text=view_txt)
                            return self._send_json(200, {"ok": True, "item": view_item, "queue": [dict(x, text=x["text"].replace("sk-secretvalue1234567890", "<REDACTED_SECRET>")) for x in q]})
                        if action == "edit":
                            iid = str(body.get("item_id") or "")
                            txt = str(body.get("text") or "")
                            for item in q:
                                if item["id"] == iid:
                                    item["text"] = txt
                                    view = dict(item, text=txt.replace("sk-secretvalue1234567890", "<REDACTED_SECRET>"))
                                    return self._send_json(200, {"ok": True, "item": view, "queue": [dict(x, text=x["text"].replace("sk-secretvalue1234567890", "<REDACTED_SECRET>")) for x in q]})
                            return self._send_json(404, {"ok": False, "detail": "not found"})
                        if action == "cancel":
                            iid = str(body.get("item_id") or "")
                            st["prompt_queue"] = [x for x in q if x["id"] != iid]
                            return self._send_json(200, {"ok": True, "queue": st["prompt_queue"]})
                        if action == "clear":
                            st["prompt_queue"] = []
                            return self._send_json(200, {"ok": True, "queue": []})
                    return self._send_json(200, {"ok": True})
                if path == "/api/project":
                    root = str(body.get("path") or "")
                    short = Path(root).name.replace("proj-", "") if root else "default"
                    mock.set_session(sid, root=root, has_index=True, indexed=True, active_thread_id="t-" + short)
                    return self._send_json(200, {"ok": True})
                if path == "/api/profile":
                    prof = str(body.get("profile") or "default")
                    with mock.lock:
                        st = mock.status_by_session.setdefault(sid, mock._default_status(sid))
                        st["profile"] = prof
                        st["model"] = (st.get("profile_models") or {}).get(prof, st.get("model", ""))
                    return self._send_json(200, {"ok": True, "profile": prof})
                if path == "/api/voice/transcribe":
                    if mock.voice_delay_s:
                        time.sleep(mock.voice_delay_s)
                    return self._send_json(200, {"ok": True, "text": mock.voice_text})
                if path == "/api/gui/sessions/new":
                    new_sid = "tab-2"
                    mock.set_session(new_sid, root="/tmp/proj-b", active_thread_id="t-b")
                    with mock.lock:
                        sessions = mock.status_by_session[sid]["gui_sessions"]
                    return self._send_json(200, {"ok": True, "session_id": new_sid, "sessions": sessions})
                return self._send_json(200, {"ok": True})

        self.server = LocalHTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


@pytest.fixture()
def mock_gui():
    srv = _MockGuiServer().start()
    try:
        yield srv
    finally:
        srv.stop()


def _open_page(context, url: str, errors: list[str]):
    page = context.new_page()
    page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
    page.on(
        "console",
        lambda msg: errors.append(f"console.error: {msg.text}")
        if msg.type == "error"
        else None,
    )
    page.goto(url, wait_until="domcontentloaded", timeout=15000)
    page.wait_for_selector("#sendBtn", state="visible", timeout=15000)
    page.wait_for_function("() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded === true", timeout=15000)
    return page


# --------------------------------------------------------------------------- #
# W001: Denied Web Storage                                                    #
# --------------------------------------------------------------------------- #

@requires_pw
def test_w001_denied_web_storage_works_in_memory_and_warns(mock_gui):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        ctx.add_init_script("""
            const deny = () => { throw new DOMException('Access denied', 'SecurityError'); };
            Object.defineProperty(window, 'localStorage', { get: deny, configurable: true });
            Object.defineProperty(window, 'sessionStorage', { get: deny, configurable: true });
        """)
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            notice = page.locator("#storageDeniedNotice")
            notice.wait_for(state="visible", timeout=5000)
            txt = notice.inner_text()
            assert "will not persist" in txt.lower() or "in memory" in txt.lower()

            # Composer works in memory and sends cleanly despite denied storage
            page.fill("#input", "How do Python generators work?")
            page.click("#sendBtn")
            page.wait_for_function(
                "() => window.PDC.S.msgs.some(m => m.role === 'assistant')",
                timeout=8000,
            )
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# W003 & Item 10: Scoped options + workspace/session/thread/mode draft owner  #
# --------------------------------------------------------------------------- #

@requires_pw
def test_w003_per_project_option_isolation(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            # Switch to Task mode & set direct writes ('apply') in Project A
            page.click("#modePill")
            page.click('#modeMenu [role="menuitemradio"] >> nth=2')
            page.click("#optsBtn")
            page.select_option('#optsBox select >> nth=0', "apply")

            # Switch to Auto mode & set project-specific verify command in Project A
            page.click("#modePill")
            # Regression: opening the mode menu must close the Options popover
            # (#optsBox), or it intercepts pointer events over the menu items.
            page.wait_for_selector("#optsBox", state="hidden", timeout=5000)
            page.click('#modeMenu [role="menuitemradio"] >> nth=3')
            page.click("#optsBtn")
            page.fill('#optsBox input[placeholder*="pytest"]', "pytest tests/test_proj_a.py")

            # Open Project B -> must inherit NEITHER direct writes NOR Project A's verify command
            page.fill("#path", "/tmp/proj-b")
            page.click("#openBtn")
            page.wait_for_function("() => window.PDC.S.status.root === '/tmp/proj-b'", timeout=8000)

            page.click("#modePill")
            page.wait_for_selector("#optsBox", state="hidden", timeout=5000)
            page.click('#modeMenu [role="menuitemradio"] >> nth=2')
            page.click("#optsBtn")
            write_val_b = page.locator('#optsBox select >> nth=0').input_value()
            assert write_val_b == "review", f"Project B leaked Task write={write_val_b}"

            page.click("#modePill")
            page.wait_for_selector("#optsBox", state="hidden", timeout=5000)
            page.click('#modeMenu [role="menuitemradio"] >> nth=3')
            page.click("#optsBtn")
            verify_val_b = page.locator('#optsBox input[placeholder*="pytest"]').input_value()
            assert verify_val_b == "", f"Project B leaked verify={verify_val_b!r}"

            # Switch back to Project A -> Project A still retains its own scoped preferences
            page.fill("#path", "/tmp/proj-a")
            page.click("#openBtn")
            page.wait_for_function("() => window.PDC.S.status.root === '/tmp/proj-a'", timeout=8000)
            verify_val_a = page.locator('#optsBox input[placeholder*="pytest"]').input_value()
            assert verify_val_a == "pytest tests/test_proj_a.py"
            assert errors == []
        finally:
            browser.close()


@requires_pw
def test_item10_draft_ownership_two_windows_reverse_reload_and_stale_response(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    mock_gui.set_session("tab-2", root="/tmp/proj-b", active_thread_id="t-b")
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()

        win1 = _open_page(ctx, mock_gui.base_url, errors)
        win2 = _open_page(ctx, mock_gui.base_url, errors)
        try:
            # Point win2 to tab-2 (proj-b)
            win2.click('#sessionTabs .sess-tab:has-text("tab-2") .sess-tab-main')
            win2.wait_for_function("() => window.PDC.S.status.root === '/tmp/proj-b'", timeout=8000)

            win1.fill("#input", "Confidential draft for project A")
            win2.fill("#input", "Confidential draft for project B")
            win1.eval_on_selector("#input", "el => el.setSelectionRange(1, 8, 'backward')")
            win2.eval_on_selector("#input", "el => el.setSelectionRange(7, 7)")

            # Reload in reverse order: win2 first, then win1
            win2.reload(wait_until="domcontentloaded")
            win2.wait_for_function("() => window.PDC.S.statusLoaded === true", timeout=10000)
            win1.reload(wait_until="domcontentloaded")
            win1.wait_for_function("() => window.PDC.S.statusLoaded === true", timeout=10000)

            assert win2.input_value("#input") == "Confidential draft for project B"
            assert win1.input_value("#input") == "Confidential draft for project A"
            selection = "el => [el.selectionStart, el.selectionEnd, el.selectionDirection]"
            assert win1.eval_on_selector("#input", selection) == [1, 8, "backward"]
            assert win2.eval_on_selector("#input", selection)[:2] == [7, 7]

            # Switching win1 to proj-c must not expose A's or B's draft
            win1.fill("#path", "/tmp/proj-c")
            win1.click("#openBtn")
            win1.wait_for_function("() => window.PDC.S.status.root === '/tmp/proj-c'", timeout=8000)
            assert win1.input_value("#input") == ""

            # Stale snapshot/state response must never erase newer typed input
            win1.evaluate("""() => {
                const stale = Object.assign({}, window.PDC.S.status);
                window.PDC.S.drafts[window.PDC.S.mode] = 'Fresh user edit';
                document.getElementById('input').value = 'Fresh user edit';
                window.PDC.refreshState();
            }""")
            win1.wait_for_timeout(150)
            assert win1.input_value("#input") == "Fresh user edit"
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# N1 & Item 8: First question in Scratchpad                                   #
# --------------------------------------------------------------------------- #

@requires_pw
def test_n1_scratchpad_first_spanish_question_and_edit_project_prompt(mock_gui):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            # Default mode is auto-route, no project open
            mode = page.evaluate("() => window.PDC.S.mode")
            assert mode == "auto-route"
            hint = page.locator("#modeHint").inner_text()
            assert "Scratchpad" in hint
            assert "Open a project first" not in hint

            # Ask a Spanish question in Scratchpad without opening/indexing a project
            page.fill("#input", "¿Cómo funciona el recolector de basura en Python?")
            page.click("#sendBtn")
            page.wait_for_function(
                "() => window.PDC.S.msgs.some(m => m.role === 'assistant')",
                timeout=8000,
            )
            chat_reqs = [r for r in mock_gui.requests if r["path"] == "/api/chat"]
            assert len(chat_reqs) == 1
            assert chat_reqs[0]["body"]["mode"] == "auto-route"

            # Now type an edit request in Scratchpad auto-route -> offers Open/Create Project and keeps draft!
            edit_draft = "Create src/helper.py and add parse_csv()"
            page.fill("#input", edit_draft)
            page.click("#sendBtn")
            page.wait_for_selector('.modal:has-text("Project needed for edits")', timeout=5000)
            assert page.input_value("#input") == edit_draft

            # Click "Create project…" -> switches to 'new' mode while keeping the draft
            page.click('.modal button:has-text("Create project")')
            assert page.evaluate("() => window.PDC.S.mode") == "new"
            assert page.input_value("#input") == edit_draft
            assert len([r for r in mock_gui.requests if r["path"] in ("/api/chat", "/api/run")]) == 1
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# Item 9: Busy composer /btw /how, steering ack, multiline queue + password   #
# --------------------------------------------------------------------------- #

@requires_pw
def test_item9_busy_side_commands_steering_ack_multiline_queue_and_password_prompt(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session(
        "gui-default",
        root="/tmp/proj-a",
        active_thread_id="t-a",
        job={"id": 42, "kind": "auto", "title": "running auto", "cancelled": False},
        allow_steering=False,
    )
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            # 1. /btw and /how during non-steerable job must NOT queue or hit main job
            page.fill("#input", "/btw what is the body cap?")
            page.press("#input", "Enter")
            page.wait_for_selector("#btwOverlay", timeout=5000)

            page.fill("#input", "/how do I undo?")
            page.press("#input", "Enter")
            page.wait_for_function("() => window.PDC.S.howDrawer.open === true", timeout=5000)

            # Clicking #queueBtn with /btw also intercepts cleanly
            page.fill("#input", "/btw quick check")
            page.click("#queueBtn")
            page.wait_for_timeout(120)

            queue_reqs = [r for r in mock_gui.requests if r["path"].endswith("/queue")]
            assert queue_reqs == [], f"Side command leaked into queue: {queue_reqs}"

            # Close the /btw overlay before testing main-task composer flows
            # (FUNC-11: while #btwOverlay is open, Enter routes to /api/btw).
            page.click('#btwOverlay button[aria-label="Close"]')
            page.wait_for_selector("#btwOverlay", state="detached", timeout=5000)

            # 2. Multiline queue editor + redaction preservation
            code_with_secret = 'def f():\n    token = "sk-secretvalue1234567890"\n    return 1'
            page.fill("#input", code_with_secret)
            page.click("#queueBtn")
            page.wait_for_selector("#promptQueue .queue-item", timeout=5000)

            # Server returns <REDACTED_SECRET> in queue display; open Edit modal
            page.click('#promptQueue .queue-item button:has-text("Edit")')
            ta = page.locator('.modal textarea.queue-edit-ta')
            ta.wait_for(state="visible", timeout=5000)
            shown = ta.input_value()
            assert "<REDACTED_SECRET>" in shown
            assert "\n    return 1" in shown

            # Edit line 3 keeping indentation & <REDACTED_SECRET> intact
            ta.fill(shown.replace("    return 1", "    return 2"))
            page.click('.modal button.primary:has-text("Save")')
            page.wait_for_timeout(150)

            edit_reqs = [
                r for r in mock_gui.requests
                if r["path"].endswith("/queue") and r["body"].get("action") == "edit"
            ]
            assert len(edit_reqs) == 1
            saved_txt = edit_reqs[0]["body"]["text"]
            assert "sk-secretvalue1234567890" in saved_txt
            assert "<REDACTED_SECRET>" not in saved_txt
            assert "\n    return 2" in saved_txt

            # 3. Steering ack: retain note on failure and retry cleanly
            mock_gui.steer_ok = False
            mock_gui.steer_detail = "Job ended before delivery."
            mock_gui.set_session(
                "gui-default",
                root="/tmp/proj-a",
                active_thread_id="t-a",
                job={"id": 43, "kind": "task", "title": "running task", "cancelled": False},
                allow_steering=True,
            )
            page.evaluate("() => window.PDC.refreshState()")
            page.wait_for_function("() => window.PDC.S.status.allow_steering === true", timeout=5000)

            page.fill("#input", "Keep existing public API intact")
            page.press("#input", "Enter")
            page.wait_for_selector("#steerRetryBar", timeout=5000)
            # Retained in composer on failed steer!
            assert page.input_value("#input") == "Keep existing public API intact"

            mock_gui.steer_ok = True
            page.click('#steerRetryBar button.primary')
            page.wait_for_function("() => document.getElementById('input').value === ''", timeout=5000)

            # 4. PDC.prompt({ password: true }) renders <input type="password">
            prompt_res = page.evaluate("""async () => {
                const p = window.PDC.prompt('API Key', '', 'Save', 'Paste key', { password: true });
                const inp = document.querySelector('.modal input[type="password"]');
                if (!inp) return { hasPasswordInput: false };
                inp.value = '  sk-test-pw  ';
                document.querySelector('.modal button.primary').click();
                const val = await p;
                return { hasPasswordInput: true, val };
            }""")
            assert prompt_res["hasPasswordInput"] is True
            assert prompt_res["val"] == "sk-test-pw"
            unexpected = [e for e in errors if "409 (Conflict)" not in e]
            assert unexpected == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# N3: Cross-project attachment read cancellation                              #
# --------------------------------------------------------------------------- #

@requires_pw
def test_n3_cross_project_attachment_read_cancellation(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            # Install controllable FileReader that holds its onload until manually triggered
            page.evaluate("""() => {
                window.__pendingReaders = [];
                window.FileReader = class MockFileReader {
                    constructor() { this.readyState = 0; this.result = null; }
                    readAsDataURL(file) {
                        this.readyState = 1;
                        this._file = file;
                        window.__pendingReaders.push(this);
                    }
                    abort() { this.readyState = 2; }
                };
            }""")

            # Start attaching private.png in Project A (stays pending)
            page.evaluate("""(b64) => {
                const bin = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
                const f = new File([bin], 'private-a.png', { type: 'image/png' });
                const dt = new DataTransfer();
                dt.items.add(f);
                const inp = document.getElementById('filePick');
                inp.files = dt.files;
                inp.dispatchEvent(new Event('change', { bubbles: true }));
            }""", base64.b64encode(_TINY_PNG).decode("ascii"))
            page.wait_for_function("() => window.__pendingReaders.length === 1", timeout=5000)

            # Switch to Project B before FileReader finishes
            page.fill("#path", "/tmp/proj-b")
            page.click("#openBtn")
            page.wait_for_function("() => window.PDC.S.status.root === '/tmp/proj-b'", timeout=8000)

            # Now fire the delayed FileReader.onload from Project A while in Project B
            page.evaluate("""(b64) => {
                const r = window.__pendingReaders[0];
                r.readyState = 2;
                r.result = 'data:image/png;base64,' + b64;
                if (typeof r.onload === 'function') r.onload();
            }""", base64.b64encode(_TINY_PNG).decode("ascii"))
            page.wait_for_timeout(100)

            assert page.evaluate("() => window.PDC.S.attachments.length") == 0

            # Send in Project B -> zero attachment reaches B
            page.fill("#input", "Explain module B")
            page.click("#sendBtn")
            page.wait_for_function(
                "() => window.PDC.S.msgs.some(m => m.role === 'assistant')",
                timeout=8000,
            )
            b_chats = [r for r in mock_gui.requests if r["path"] == "/api/chat"]
            assert len(b_chats) == 1
            assert b_chats[0]["body"]["attachments"] == []

            # Switch back to Project A -> cancellation is reported in A, no orphaned attachment
            page.fill("#path", "/tmp/proj-a")
            page.click("#openBtn")
            page.wait_for_function("() => window.PDC.S.status.root === '/tmp/proj-a'", timeout=8000)
            assert page.evaluate("() => window.PDC.S.attachments.length") == 0
            notice = page.locator("#attachCancelledNotice")
            notice.wait_for(state="visible", timeout=5000)
            assert "private-a.png" in notice.inner_text()
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# I1: Voice dictation ownership                                               #
# --------------------------------------------------------------------------- #

@requires_pw
def test_i1_voice_dictation_switch_conversation_stops_tracks_and_discards_transcript(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    mock_gui.voice_delay_s = 0.5
    mock_gui.voice_text = "PRIVATE DICTATION FROM CONVO A"
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        ctx.add_init_script("""
            window.__stoppedTracks = 0;
            Object.defineProperty(navigator, 'mediaDevices', {
                value: {
                    getUserMedia: async () => ({
                        getTracks: () => [{ stop: () => { window.__stoppedTracks += 1; } }]
                    })
                },
                configurable: true,
            });
            window.MediaRecorder = class MockRecorder {
                constructor(stream) { this.stream = stream; this.mimeType = 'audio/webm'; }
                start() {}
                stop() {
                    if (this.ondataavailable) this.ondataavailable({ data: new Blob(['abc'], { type: 'audio/webm' }) });
                    if (this.onstop) this.onstop();
                }
            };
            window.AudioContext = class MockAudioCtx {
                async decodeAudioData() { return { duration: 0.1 }; }
                async close() {}
            };
            window.OfflineAudioContext = class MockOfflineCtx {
                createBufferSource() { return { buffer: null, connect() {}, start() {} }; }
                async startRendering() { return { getChannelData: () => new Float32Array(160) }; }
            };
        """)
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            page.wait_for_selector("#micBtn:not([hidden])", timeout=5000)
            # Start recording in Conversation A
            page.click("#micBtn")
            page.wait_for_function("() => document.getElementById('micBtn').classList.contains('recording')", timeout=5000)
            # Stop recording -> transcription request is now pending (0.5s delay)
            page.click("#micBtn")

            # Immediately switch to a new tab/conversation before transcription returns
            page.click("#newGuiSession")
            page.wait_for_function("() => window.PDC.S.activeSessionId === 'tab-2'", timeout=5000)

            # Wait past voice_delay_s
            page.wait_for_timeout(700)
            assert page.input_value("#input") == ""
            assert page.evaluate("() => window.__stoppedTracks >= 1") is True
            assert page.evaluate("() => !document.getElementById('micBtn').classList.contains('recording')") is True
            assert [r for r in mock_gui.requests if r["path"] in ("/api/chat", "/api/run")] == []
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# I2: 4 x 8 MiB images single representation, order, slot reserve, vision     #
# --------------------------------------------------------------------------- #

@requires_pw
def test_i2_four_8mib_images_single_repr_order_cap_and_text_only_rejection(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            # First verify text-only profile rejects image attachment BEFORE dispatch & keeps draft
            page.evaluate("""(b64) => {
                window.PDC.S.drafts[window.PDC.S.mode] = 'Check this screenshot';
                document.getElementById('input').value = 'Check this screenshot';
                window.PDC.S.attachments.push({
                    kind: 'image', name: 'shot.png', mime: 'image/png',
                    data_b64: b64, bytes: 100, thumb: ''
                });
            }""", base64.b64encode(_TINY_PNG).decode("ascii"))
            page.click("#sendBtn")
            page.wait_for_selector(".toast.err", timeout=5000)
            assert "text-only" in page.locator(".toast.err").last.inner_text().lower()
            assert [r for r in mock_gui.requests if r["path"] in ("/api/chat", "/api/run")] == []
            assert page.input_value("#input") == "Check this screenshot"
            assert page.evaluate("() => window.PDC.S.attachments.length") == 1

            # Clear attachments and switch to vision profile
            page.evaluate("() => { window.PDC.S.attachments = []; }")
            page.select_option("#profile", "vision")
            page.wait_for_function("() => window.PDC.S.status.profile === 'vision'", timeout=5000)

            # Test staggered concurrent FileReader completion preserving input order + slot cap
            page.evaluate("""() => {
                const origFR = window.FileReader;
                window.__mockDelayMap = { 'a0.png': 80, 'a1.png': 40, 'a2.png': 60, 'a3.png': 10, 'a4.png': 5 };
                window.FileReader = class StaggeredFR {
                    constructor() { this.readyState = 0; this.result = ''; }
                    readAsDataURL(file) {
                        this.readyState = 1;
                        const delay = window.__mockDelayMap[file.name] || 5;
                        setTimeout(() => {
                            this.readyState = 2;
                            // Simulate an 8 MiB PNG payload (approx 10.67 MB base64)
                            const raw = new Uint8Array(8 * 1024 * 1024);
                            raw[0] = 0x89; raw[1] = 0x50; raw[2] = 0x4E; raw[3] = 0x47;
                            let b = '';
                            const chunk = 'AAAA'.repeat(2048);
                            const targetLen = Math.ceil((8 * 1024 * 1024 * 4) / 3);
                            while (b.length < targetLen) b += chunk;
                            this.result = 'data:image/png;base64,' + b.slice(0, targetLen);
                            if (this.onload) this.onload();
                        }, delay);
                    }
                    abort() { this.readyState = 2; }
                };
            }""")

            # Attach 5 images (first 4 should reserve slots in order; 5th must be rejected!)
            page.evaluate("""() => {
                const mk = (name) => {
                    const f = new File([new Uint8Array([0x89, 0x50, 0x4E, 0x47])], name, { type: 'image/png' });
                    Object.defineProperty(f, 'size', { value: 8 * 1024 * 1024 });
                    return f;
                };
                const dt1 = new DataTransfer();
                ['a0.png', 'a1.png'].forEach(n => dt1.items.add(mk(n)));
                const dt2 = new DataTransfer();
                ['a2.png', 'a3.png', 'a4.png'].forEach(n => dt2.items.add(mk(n)));
                const inp = document.getElementById('filePick');
                inp.files = dt1.files;
                inp.dispatchEvent(new Event('change', { bubbles: true }));
                inp.files = dt2.files;
                inp.dispatchEvent(new Event('change', { bubbles: true }));
            }""")

            page.wait_for_function(
                "() => window.PDC.S.attachments.length === 4 && window.PDC.S.attachments.every(a => !a._pending)",
                timeout=8000,
            )
            names = page.evaluate("() => window.PDC.S.attachments.map(a => a.name)")
            assert names == ["a0.png", "a1.png", "a2.png", "a3.png"]
            has_dup = page.evaluate("() => window.PDC.S.attachments.some(a => 'data_url' in a)")
            assert has_dup is False

            # Send all 4 x 8 MiB images -> total POST body must stay well under 60 MiB
            page.fill("#input", "Compare these four screenshots")
            page.click("#sendBtn")
            page.wait_for_function(
                "() => window.PDC.S.msgs.some(m => m.role === 'assistant')",
                timeout=10000,
            )
            chat_reqs = [r for r in mock_gui.requests if r["path"] == "/api/chat"]
            assert len(chat_reqs) == 1
            assert chat_reqs[0]["raw_bytes"] < 60 * 1024 * 1024
            sent_atts = chat_reqs[0]["body"]["attachments"]
            assert [a["name"] for a in sent_atts] == ["a0.png", "a1.png", "a2.png", "a3.png"]
            assert all("data_url" not in a and "data_b64" in a for a in sent_atts)
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# P2: 150 KB CSV pre-send warning & retained range decision                   #
# --------------------------------------------------------------------------- #

@requires_pw
def test_p2_150kb_csv_presend_warning_and_explicit_decision(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            # Attach a 150 KB CSV whose final row reverses the conclusion
            page.evaluate("""() => {
                const row = 'id,amount,status\\n';
                let body = row;
                for (let i = 1; i <= 12000; i++) {
                    body += i + ',100,ok\\n';
                }
                body += '12001,-9999999,CRITICAL_REVERSAL\\n';
                const f = new File([body], 'ledger.csv', { type: 'text/csv' });
                const dt = new DataTransfer();
                dt.items.add(f);
                const inp = document.getElementById('filePick');
                inp.files = dt.files;
                inp.dispatchEvent(new Event('change', { bubbles: true }));
            }""")
            page.wait_for_selector("#attachLimitWarn", timeout=5000)

            page.fill("#input", "Compute total amount across the whole CSV")
            page.click("#sendBtn")
            modal = page.locator('.modal:has-text("60,000-character limit")')
            modal.wait_for(state="visible", timeout=5000)
            modal_txt = modal.inner_text()
            assert "60,000" in modal_txt
            assert "Retained range" in modal_txt

            # Cancel & narrow -> zero submission, draft & CSV preserved
            page.click('.modal button:has-text("Cancel")')
            assert [r for r in mock_gui.requests if r["path"] in ("/api/chat", "/api/run")] == []
            assert page.input_value("#input") == "Compute total amount across the whole CSV"
            assert page.evaluate("() => window.PDC.S.attachments.length") == 1

            # Explicit opt-in "Send clipped" proceeds
            page.click("#sendBtn")
            modal.wait_for(state="visible", timeout=5000)
            page.click('.modal button:has-text("Send clipped")')
            page.wait_for_function(
                "() => window.PDC.S.msgs.some(m => m.role === 'assistant')",
                timeout=8000,
            )
            assert len([r for r in mock_gui.requests if r["path"] == "/api/chat"]) == 1
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# W100: Double-click duplicate submit guard                                   #
# --------------------------------------------------------------------------- #

@requires_pw
def test_w100_double_click_send_produces_single_request_and_transcript(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.scan_delay_s = 0.25
    mock_gui.chat_delay_s = 0.2
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            page.fill("#input", "What is a Python decorator?")
            # Trigger rapid double-click / concurrent send() calls during slow preflight
            page.evaluate("""() => {
                window.PDC.S.drafts[window.PDC.S.mode] = 'What is a Python decorator?';
                const btn = document.getElementById('sendBtn');
                btn.click();
                btn.click();
            }""")
            page.wait_for_function(
                "() => window.PDC.S.msgs.some(m => m.role === 'assistant')",
                timeout=8000,
            )
            page.wait_for_timeout(150)
            scans = [r for r in mock_gui.requests if r["path"] == "/api/security/scan"]
            chats = [r for r in mock_gui.requests if r["path"] == "/api/chat"]
            assert len(scans) == 1
            assert len(chats) == 1
            assert chats[0]["body"].get("idempotency_key")
            user_msgs = page.evaluate("() => window.PDC.S.msgs.filter(m => m.role === 'user').length")
            assert user_msgs == 1
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# W011: Japanese IME Enter composition guard during @ autocomplete            #
# --------------------------------------------------------------------------- #

@requires_pw
def test_w011_ime_enter_does_not_confirm_autocomplete_or_submit(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            page.focus("#input")
            page.fill("#input", "@app")
            page.wait_for_selector("#ctxMenu", timeout=5000)

            # Simulate IME composition + Enter (keyCode 229 / isComposing true)
            page.evaluate("""() => {
                const ta = document.getElementById('input');
                ta.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: 'a' }));
                const ev = new KeyboardEvent('keydown', { key: 'Enter', keyCode: 229, bubbles: true, cancelable: true });
                Object.defineProperty(ev, 'isComposing', { get: () => true });
                ta.dispatchEvent(ev);
            }""")
            page.wait_for_timeout(100)
            # Autocomplete must NOT have inserted @src/app.py and send must NOT have fired!
            assert page.evaluate("() => window.PDC.S.pinned.length") == 0
            assert page.input_value("#input") == "@app"
            assert [r for r in mock_gui.requests if r["path"] in ("/api/chat", "/api/run")] == []

            # End composition, then real Enter selects the autocomplete item
            page.evaluate("""() => {
                const ta = document.getElementById('input');
                ta.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: 'app' }));
                ta.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', keyCode: 13, bubbles: true, cancelable: true }));
            }""")
            page.wait_for_function("() => window.PDC.S.pinned.length === 1", timeout=5000)
            assert "@src/app.py" in page.input_value("#input")
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# I3: Honest clipboard failure & focus restoration                            #
# --------------------------------------------------------------------------- #

@requires_pw
def test_i3_honest_clipboard_failure_never_shows_copied_and_restores_focus(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    with mock_gui.lock:
        mock_gui.messages_by_session["gui-default"] = [
            {"id": 1, "role": "assistant", "kind": "answer", "text": "Exact snippet to copy"},
        ]
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        ctx.add_init_script("""
            Object.defineProperty(navigator, 'clipboard', {
                value: { writeText: () => Promise.reject(new DOMException('Denied', 'NotAllowedError')) },
                configurable: true,
            });
            document.execCommand = () => false;
        """)
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            copy_btn = page.locator(".msg-copy-btn").first
            copy_btn.wait_for(state="visible", timeout=5000)
            copy_btn.focus()
            copy_btn.click()

            # Selectable manual-copy modal opens with the text, button NEVER shows "Copied"
            manual_ta = page.locator('.modal textarea[readonly]')
            manual_ta.wait_for(state="visible", timeout=5000)
            assert manual_ta.input_value() == "Exact snippet to copy"
            assert "Copied" not in copy_btn.inner_text()
            assert all("Copied" not in t for t in page.locator(".toast").all_inner_texts())

            # Closing modal restores focus back to the copy button
            page.click('.modal button:has-text("Close")')
            focused_is_copy = page.evaluate("() => document.activeElement && document.activeElement.classList.contains('msg-copy-btn')")
            assert focused_is_copy is True
            assert errors == []
        finally:
            browser.close()


# --------------------------------------------------------------------------- #
# LH5: Pin pill removal syncs quoted / Unicode / dotfile @ tokens             #
# --------------------------------------------------------------------------- #

@requires_pw
def test_lh5_pin_pill_removal_syncs_quoted_unicode_and_dotfile_tokens(mock_gui):
    from playwright.sync_api import sync_playwright

    mock_gui.set_session("gui-default", root="/tmp/proj-a", has_index=True, indexed=True, active_thread_id="t-a")
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = _open_page(ctx, mock_gui.base_url, errors)
        try:
            # 1. Quoted path with space & Unicode: src/mi módulo.py
            page.focus("#input")
            page.fill("#input", "check @módulo")
            page.wait_for_selector("#ctxMenu", timeout=5000)
            page.click('#ctxMenu .ctx-item:has-text("mi módulo.py")')
            assert '@"src/mi módulo.py"' in page.input_value("#input")

            # 2. Unicode path without spaces: docs/設計.md
            ta_val = page.input_value("#input")
            page.fill("#input", ta_val + "and @設計")
            page.wait_for_selector('#ctxMenu .ctx-item:has-text("docs/設計.md")', timeout=5000)
            page.click('#ctxMenu .ctx-item:has-text("docs/設計.md")')
            assert "@docs/設計.md" in page.input_value("#input")

            # 3. Dotfile: .env.example
            ta_val = page.input_value("#input")
            page.fill("#input", ta_val + "plus @.env")
            page.wait_for_selector('#ctxMenu .ctx-item:has-text(".env.example")', timeout=5000)
            page.click('#ctxMenu .ctx-item:has-text(".env.example")')
            assert "@.env.example" in page.input_value("#input")
            page.wait_for_function("() => document.querySelectorAll('#pinnedRow .pin').length === 3", timeout=5000)

            # Remove the quoted space+Unicode pill -> removes @"src/mi módulo.py" from text
            page.locator('#pinnedRow .pin:has-text("mi módulo.py") button').click()
            page.wait_for_function("() => document.querySelectorAll('#pinnedRow .pin').length === 2", timeout=5000)
            val_after_1 = page.input_value("#input")
            assert "mi módulo.py" not in val_after_1
            assert "@docs/設計.md" in val_after_1
            assert "@.env.example" in val_after_1

            # Remove the Unicode pill -> removes @docs/設計.md
            page.locator('#pinnedRow .pin:has-text("設計.md") button').click()
            page.wait_for_function("() => document.querySelectorAll('#pinnedRow .pin').length === 1", timeout=5000)
            val_after_2 = page.input_value("#input")
            assert "設計.md" not in val_after_2
            assert "@.env.example" in val_after_2

            # Clear remaining pill via clear button -> removes @.env.example, preserves surrounding words
            page.click("#pinnedRow .pin-clear")
            page.wait_for_function("() => document.querySelectorAll('#pinnedRow .pin').length === 0", timeout=5000)
            val_after_3 = page.input_value("#input")
            assert ".env.example" not in val_after_3
            assert "check" in val_after_3 and "and" in val_after_3 and "plus" in val_after_3
            assert page.locator("#pinnedRow").count() == 0
            assert errors == []
        finally:
            browser.close()
