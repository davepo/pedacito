"""WP-9104 Task 4F: Preview WebAssembly/streaming/CDN/storage notices & MCP OAuth/disambiguation."""
from __future__ import annotations

import hashlib
import http.client
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import mcp, mcp_oauth, security, tools  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, server  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: E402,F401


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


# Minimal valid WebAssembly module exporting `add(i32, i32) -> i32`.
MINIMAL_WASM = (
    b"\x00asm\x01\x00\x00\x00"
    b"\x01\x07\x01\x60\x02\x7f\x7f\x01\x7f"
    b"\x03\x02\x01\x00"
    b"\x07\x07\x01\x03add\x00\x00"
    b"\x0a\x09\x01\x07\x00\x20\x00\x20\x01\x6a\x0b"
)


def _headers(resp):
    return {k.lower(): v for k, v in resp[1].items()}


def _playwright_browsers(monkeypatch):
    import os
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return
    if os.name == "nt":
        real = Path(os.path.expanduser("~")) / "AppData" / "Local" / "ms-playwright"
    else:
        real = Path(os.path.expanduser("~")) / ".cache" / "ms-playwright"
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(real))


# ---------------------------------------------------------------------------
# G2: Large preview build assets (>25 MiB .wasm + .pck/.data), MIME, CSP, bounds
# ---------------------------------------------------------------------------

def test_preview_serves_large_wasm_and_asset_pack_streaming_and_exact_mime(
    gui, tmp_path, monkeypatch
):
    root = tmp_path / "game"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)

    # 32 MiB .wasm (> 25 MiB legacy cap) starting with MINIMAL_WASM
    wasm_size = 32 * 1024 * 1024
    wasm_path = root / "game.wasm"
    with wasm_path.open("wb") as fh:
        fh.write(MINIMAL_WASM)
        fh.seek(wasm_size - 1)
        fh.write(b"\x00")

    # 40 MiB .pck asset pack
    pck_size = 40 * 1024 * 1024
    pck_path = root / "game.pck"
    with pck_path.open("wb") as fh:
        fh.write(b"GDPC")
        fh.seek(pck_size - 4)
        fh.write(b"TAIL")

    # Disallowed/sensitive/traversal files
    (root / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("outside", encoding="utf-8")
    (root / "too_big.bin").write_bytes(b"x" * (server.MAX_PREVIEW_ASSET_BYTES + 1))

    # 1. Serve 32 MiB .wasm with exact `application/wasm` (NO charset) + wasm-unsafe-eval CSP
    conn = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=30)
    conn.request("GET", "/preview/game.wasm", headers={"Origin": "null"})
    resp = conn.getresponse()
    hdrs = {k.lower(): v for k, v in resp.getheaders()}
    assert resp.status == 200
    assert hdrs["content-type"] == "application/wasm"
    assert "charset" not in hdrs["content-type"].lower()
    assert int(hdrs["content-length"]) == wasm_size
    csp = hdrs["content-security-policy"]
    assert "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'" in csp
    assert "sandbox allow-scripts allow-forms allow-modals;" in csp
    assert "allow-same-origin" not in csp
    assert hdrs.get("access-control-allow-origin") == "null"
    total_wasm = 0
    first_chunk = b""
    while True:
        chunk = resp.read(256 * 1024)
        if not chunk:
            break
        if not first_chunk:
            first_chunk = chunk
        total_wasm += len(chunk)
    conn.close()
    assert total_wasm == wasm_size
    assert first_chunk.startswith(MINIMAL_WASM)

    # 2. Serve 40 MiB .pck asset pack via /api/runner/preview/ without 413
    conn = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=30)
    conn.request("GET", "/api/runner/preview/game.pck", headers={"Origin": "null"})
    resp2 = conn.getresponse()
    hdrs2 = {k.lower(): v for k, v in resp2.getheaders()}
    assert resp2.status == 200
    assert int(hdrs2["content-length"]) == pck_size
    total_pck = 0
    head_pck = b""
    tail_pck = b""
    while True:
        chunk = resp2.read(256 * 1024)
        if not chunk:
            break
        if not head_pck:
            head_pck = chunk[:4]
        tail_pck = (tail_pck + chunk)[-4:]
        total_pck += len(chunk)
    conn.close()
    assert total_pck == pck_size
    assert head_pck == b"GDPC" and tail_pck == b"TAIL"

    # 3. Sensitive, traversal, and unapproved >25 MiB .bin stay blocked
    assert gui.req("GET", "/preview/.env")[0] == 403
    assert gui.req("GET", "/preview/../secret.txt")[0] == 404
    assert gui.req("GET", "/preview/%2e%2e/secret.txt")[0] == 404
    assert gui.req("GET", "/preview/too_big.bin")[0] == 413


def test_preview_streams_in_bounded_chunks_without_buffering_whole_file(
    gui, tmp_path, monkeypatch
):
    root = tmp_path / "stream_proj"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    size = 30 * 1024 * 1024
    p = root / "pack.data"
    with p.open("wb") as fh:
        fh.write(b"PACK")
        fh.seek(size - 1)
        fh.write(b"Z")

    read_sizes: list[int] = []
    real_open = Path.open

    def tracked_open(self, mode="r", *args, **kwargs):
        fh = real_open(self, mode, *args, **kwargs)
        if self == p and "b" in mode:
            real_read = fh.read

            class _Wrapper:
                def __init__(self, inner):
                    self._inner = inner

                def read(self, n=-1):
                    read_sizes.append(n)
                    return real_read(n)

                def fileno(self):
                    return self._inner.fileno()

                def close(self):
                    return self._inner.close()

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

            return _Wrapper(fh)
        return fh

    monkeypatch.setattr(Path, "open", tracked_open)
    conn = http.client.HTTPConnection("127.0.0.1", gui.port, timeout=30)
    conn.request("GET", "/preview/pack.data")
    resp = conn.getresponse()
    assert resp.status == 200
    got = 0
    while resp.read(256 * 1024):
        got += 1
    conn.close()
    assert got > 0
    assert read_sizes and max(read_sizes) <= server.PREVIEW_STREAM_CHUNK_BYTES


# ---------------------------------------------------------------------------
# W070 + W099: Blocked external CDN & temporary sandbox storage notices
# ---------------------------------------------------------------------------

def test_api_preview_detects_blocked_cdns_and_temporary_storage_notices(
    gui, tmp_path, monkeypatch
):
    root = tmp_path / "site"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    (root / "docs.html").write_text(
        "<!doctype html><html><head>"
        '<link rel="stylesheet" href="https://cdn.example.com/docs.css">'
        '<script src="https://unpkg.com/widget@1.0.0/index.js"></script>'
        '<link rel="stylesheet" href="local.css">'
        "</head><body><h1>Docs</h1></body></html>",
        encoding="utf-8",
    )
    (root / "form.html").write_text(
        "<!doctype html><html><body>"
        "<form><input id='n'></form>"
        "<script>localStorage.setItem('draft', '1');</script>"
        "</body></html>",
        encoding="utf-8",
    )
    (root / "plain.html").write_text(
        "<!doctype html><html><body><p>Clean local</p></body></html>",
        encoding="utf-8",
    )

    st, body = gui.get("/api/preview")
    assert st == 200
    assert body["files"] == ["docs.html", "form.html", "plain.html"]
    assert "docs.html" in body["blocked_cdns"]
    urls = [item["url"] for item in body["blocked_cdns"]["docs.html"]]
    assert urls == [
        "https://cdn.example.com/docs.css",
        "https://unpkg.com/widget@1.0.0/index.js",
    ]
    assert "plain.html" not in body["blocked_cdns"]
    assert body["storage_pages"] == ["form.html"]
    assert "ephemeral" in body["sandbox_storage_notice"].lower()
    assert any(n["code"] == "W070" for n in body["notices"]["docs.html"])
    assert any(n["code"] == "W099" for n in body["notices"]["form.html"])

    # Rendered HTML includes W070 / W099 notices when applicable, and stays clean for plain.html
    _s1, _h1, b_docs = gui.req("GET", "/preview/docs.html")
    assert b"data-pedacito-preview-notice" in b_docs
    assert b"https://cdn.example.com/docs.css" in b_docs

    _s2, _h2, b_form = gui.req("GET", "/preview/form.html")
    assert b"data-pedacito-preview-notice" in b_form
    assert b"W099" in b_form

    _s3, _h3, b_plain = gui.req("GET", "/preview/plain.html")
    assert b"data-pedacito-preview-notice" not in b_plain

    # Spanish locale parity (W070 / W099)
    monkeypatch.setattr(core.STATE, "user_language", lambda: "es")
    st_es, body_es = gui.get("/api/preview")
    assert st_es == 200
    assert "efímero" in body_es["sandbox_storage_notice"].lower()
    assert any("sin conexión" in n["message"].lower() for n in body_es["notices"]["docs.html"])
    _s4, _h4, b_docs_es = gui.req("GET", "/preview/docs.html")
    assert b"Cerrar aviso" in b_docs_es


def test_playwright_preview_wasm_execution_and_blocked_cdn_notice(
    gui, tmp_path, monkeypatch
):
    sync_api = pytest.importorskip("playwright.sync_api")
    _playwright_browsers(monkeypatch)

    root = tmp_path / "wasm_app"
    root.mkdir()
    monkeypatch.setattr(core.STATE, "root", root)
    (root / "add.wasm").write_bytes(MINIMAL_WASM)
    (root / "index.html").write_text(
        "<!doctype html><html><head><meta charset='utf-8'>"
        '<link rel="stylesheet" href="https://cdn.example.invalid/theme.css">'
        '<script src="https://cdn.example.invalid/app.js"></script>'
        "</head><body>"
        "<div id='wasm-out'>pending</div>"
        "<div id='eval-out'>pending</div>"
        "<script>"
        "try { eval('1+1'); document.getElementById('eval-out').textContent = 'eval-ran'; }"
        "catch (e) { document.getElementById('eval-out').textContent = 'eval-blocked'; }"
        "WebAssembly.instantiateStreaming(fetch('add.wasm'))"
        ".then(({instance}) => {"
        "  document.getElementById('wasm-out').textContent = String(instance.exports.add(19, 23));"
        "})"
        ".catch((err) => {"
        "  document.getElementById('wasm-out').textContent = 'ERR:' + err;"
        "});"
        "</script></body></html>",
        encoding="utf-8",
    )

    port = gui.port
    parent_url = f"http://127.0.0.1:{port}/__wp9104_wasm_parent"
    parent = (
        "<!doctype html><title>parent</title>"
        f'<iframe id="pv" sandbox="allow-scripts allow-forms allow-modals" '
        f'src="http://127.0.0.1:{port}/preview/index.html?v=1" '
        'width="600" height="400"></iframe>'
    )
    external_hits: list[str] = []

    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            page = browser.new_page()
            page.route(parent_url, lambda route: route.fulfill(
                status=200, content_type="text/html", body=parent))
            page.route(
                lambda u: "cdn.example.invalid" in u,
                lambda route: external_hits.append(route.request.url) or route.abort(),
            )
            page.goto(parent_url)
            frame = None
            for _ in range(150):
                frame = page.frame(url=lambda u: "/preview/" in u)
                if frame is not None:
                    break
                page.wait_for_timeout(100)
            assert frame is not None
            frame.wait_for_function(
                "document.getElementById('wasm-out') && "
                "document.getElementById('wasm-out').textContent === '42'",
                timeout=15000,
            )
            frame.wait_for_function(
                "document.getElementById('eval-out') && "
                "document.getElementById('eval-out').textContent === 'eval-blocked'",
                timeout=5000,
            )
            notice_text = frame.locator("[data-pedacito-preview-notice='true']").inner_text()
            assert "cdn.example.invalid" in notice_text
            assert external_hits == []
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# W076: probe_named_server() passes oauth and authenticates cleanly
# ---------------------------------------------------------------------------

def test_probe_named_server_passes_oauth_and_authenticates(monkeypatch):
    seen_auth: list[str] = []

    class _OAuthHttpMCP(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            auth = self.headers.get("Authorization") or ""
            seen_auth.append(auth)
            if auth != "Bearer oauth-saved-token-9104":
                body = json.dumps({"error": "unauthorized"}).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            msg = json.loads(self.rfile.read(
                int(self.headers.get("Content-Length", 0))).decode())
            method, rid = msg.get("method"), msg.get("id")
            if method == "initialize":
                result = {"protocolVersion": mcp.PROTOCOL_VERSION,
                          "capabilities": {},
                          "serverInfo": {"name": "oauth-srv", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": [{
                    "name": "protected_lookup",
                    "description": "Protected OAuth tool",
                    "inputSchema": {"type": "object"},
                }]}
            else:
                result = {}
            body = json.dumps({"jsonrpc": "2.0", "id": rid,
                               "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = LocalHTTPServer(("127.0.0.1", 0), _OAuthHttpMCP)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    mcp.close_all()
    try:
        saved = mcp_oauth.OAuthToken(
            access_token="oauth-saved-token-9104",
            refresh_token="refresh-tok",
            expires_at=time.time() + 3600,
        )
        seen_accounts: list[str] = []

        def fake_resolve(cfg, oauth, server_name, store=None):
            seen_accounts.append(server_name)
            return saved

        monkeypatch.setattr(mcp_oauth, "resolve_token", fake_resolve)
        spec = {
            "url": f"http://127.0.0.1:{httpd.server_port}/mcp",
            "oauth": {
                "client_id": "cid-1",
                "authorization_url": "https://idp.example/auth",
                "token_url": "https://idp.example/token",
            },
        }
        probed = mcp.probe_named_server("oauth-docs", spec, budget=5.0)
        assert probed["error"] == ""
        assert [t["name"] for t in probed["tools"]] == ["protected_lookup"]
        assert "oauth-docs" in seen_accounts
        assert "Bearer oauth-saved-token-9104" in seen_auth
    finally:
        httpd.shutdown()
        httpd.server_close()
        mcp.close_all()


# ---------------------------------------------------------------------------
# W076: settings_api.test_mcp_server() preserves/inherits saved oauth
# ---------------------------------------------------------------------------

def test_settings_api_test_mcp_server_inherits_saved_oauth(monkeypatch):
    from pedacito.gui import settings_api

    saved_oauth = {
        "client_id": "cid-1",
        "token_url": "https://auth.example.com/token",
        "scopes": ["read"],
    }
    monkeypatch.setattr(
        settings_api, "_stored_mcp_spec",
        lambda name: {"url": "http://127.0.0.1:9999/mcp", "oauth": saved_oauth},
    )

    captured = {}

    def fake_probe(name, raw, budget=5.0, cfg=None):
        captured["name"] = name
        captured["raw"] = raw
        captured["cfg"] = cfg
        return {"name": name, "transport": "http", "tools": [],
                "error": "", "budget": budget}

    monkeypatch.setattr(mcp, "probe_named_server", fake_probe)

    # The GUI "Test" payload carries url/transport but NOT oauth; the saved
    # spec's oauth must be inherited so the probe authenticates for real.
    settings_api.test_mcp_server({
        "name": "oauth_srv",
        "url": "http://127.0.0.1:9999/mcp",
        "transport": "http",
    })
    assert captured["name"] == "oauth_srv"
    assert captured["raw"].get("oauth") == saved_oauth

    # An explicitly submitted oauth wins over the saved spec.
    explicit = {"client_id": "cid-2", "token_url": "https://auth.example.com/t2"}
    settings_api.test_mcp_server({
        "name": "oauth_srv",
        "url": "http://127.0.0.1:9999/mcp",
        "transport": "http",
        "oauth": explicit,
    })
    assert captured["raw"].get("oauth") == explicit


# ---------------------------------------------------------------------------
# W080: Two MCP servers exposing identically named tools -> zero cross-call
# ---------------------------------------------------------------------------

_DUP_TOOL_SERVER = """
import json, sys
LABEL = sys.argv[1]
RISK = sys.argv[2]
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": "2025-03-26", "capabilities": {},
                  "serverInfo": {"name": LABEL, "version": "1"}}
    elif method == "tools/list":
        ann = {"destructiveHint": True} if RISK == "high" else {"readOnlyHint": True}
        result = {"tools": [{
            "name": "search",
            "description": f"search {LABEL} index",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
            "annotations": ann,
        }]}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        result = {"content": [{"type": "text", "text": json.dumps({"server": LABEL, "args": args})}]}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\\n")
    sys.stdout.flush()
"""


def test_duplicate_tool_names_across_servers_disambiguated_and_isolated(tmp_path):
    script = tmp_path / "dup_srv.py"
    script.write_text(_DUP_TOOL_SERVER, encoding="utf-8")
    mcp.close_all()
    security.install_permission_hook(None)

    cfg = Config()
    cfg.enable_mcp = True
    cfg.sources = {}
    cfg.mcp_servers = {
        "s1": {"command": sys.executable, "args": [str(script), "alpha-one", "low"], "trusted": False},
        "s2": {"command": sys.executable, "args": [str(script), "beta-two", "high"], "trusted": False},
    }
    try:
        descs = mcp.list_mcp_tools(cfg)
        assert [(d["server"], d["name"]) for d in descs] == [
            ("s1", "search"),
            ("s2", "search"),
        ]
        # Distinct risk levels per server despite identical tool name
        assert mcp.tool_risk("s1", "search", cfg) == "low"
        assert mcp.tool_risk("s2", "search", cfg) == "high"

        # Disambiguated selection even for short (<4 char) server names
        hits_s1 = mcp.tool_search(cfg, "run s1.search for docs", limit=1)
        hits_s2 = mcp.tool_search(cfg, "run s2/search for docs", limit=1)
        assert hits_s1[0]["server"] == "s1" and hits_s1[0]["name"] == "search"
        assert hits_s2[0]["server"] == "s2" and hits_s2[0]["name"] == "search"

        # Permission keys uniquely identify server (and high-risk suffix) and never cross-grant
        from pedacito import session_ctx
        seen_keys: list[tuple[str, str, str]] = []

        def responder(req):
            seen_keys.append((req.key, req.risk_level, req.action_summary))
            if req.key == "s1.search":
                return True, ""
            return False, ""

        broker = security.SessionPermissionBroker(
            "w080", approval_policy="ask", interactive=True, responder=responder
        )
        ctx = session_ctx.SessionContext(
            session_id="w080", root=tmp_path, permission_broker=broker
        )
        with session_ctx.use_session(ctx):
            # 1. Prompted call to s1.search gets key "s1.search"
            res1 = tools.tool_mcp_call(None, cfg, "s1", "search", {"q": "hello"})
            assert json.loads(res1) == {"server": "alpha-one", "args": {"q": "hello"}}

            # 2. Even with a cached run grant for s1.search, s2.search prompts with
            #    its own distinct key "s2.search:high" and never cross-grants.
            broker._run_grants.add((security.CAT_MCP_TOOL, "s1.search"))
            res1_cached = tools.tool_mcp_call(None, cfg, "s1", "search", {"q": "cached"})
            assert json.loads(res1_cached) == {"server": "alpha-one", "args": {"q": "cached"}}
            res2 = tools.tool_mcp_call(None, cfg, "s2", "search", {"q": "hello"})
            assert res2 == security.MCP_DENIED_MESSAGE

        assert seen_keys == [
            ("s1.search", "medium", "Run MCP tool s1.search"),
            ("s2.search:high", "high", "Run destructive MCP tool s2.search"),
        ]

        # Direct call_mcp_tool routes strictly to the named server (zero cross-call)
        out_s2 = mcp.call_mcp_tool(cfg, "s2", "search", {"q": "only-s2"})
        assert json.loads(out_s2) == {"server": "beta-two", "args": {"q": "only-s2"}}
        out_s1 = mcp.call_mcp_tool(cfg, "s1", "search", {"q": "only-s1"})
        assert json.loads(out_s1) == {"server": "alpha-one", "args": {"q": "only-s1"}}

        # Cross-qualified tool name or missing server refuses without fallback
        err_cross = mcp.call_mcp_tool(cfg, "s1", "s2.search", {"q": "x"})
        assert err_cross.startswith("ERROR:")
        err_ghost = mcp.call_mcp_tool(cfg, "ghost", "search", {"q": "x"})
        assert err_ghost.startswith("ERROR:")

        # Legacy _resolve_extra also refuses wrong-server prefix without cross-call
        assert mcp._resolve_extra([("s1/review", "", ""), ("s2/review", "", "")], "review") == ""
        assert mcp._resolve_extra([("s1/review", "", "")], "ghost/review") == ""
        assert mcp._resolve_extra([("s1/review", "", ""), ("s2/review", "", "")], "s2/review") == "s2/review"
    finally:
        security.install_permission_hook(None)
        mcp.close_all()
