"""WP-9104 Task 4E tests: sw.js (W093), permission.js (W006, W012), runner_drawer.js (W001, W002, W017, W087, G5)."""

from __future__ import annotations

import pathlib
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler

import pytest

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "pedacito" / "gui" / "static"


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def static_server():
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


def test_w093_sw_cache_ownership_and_network_first():
    """W093: sw.js uses PED_VERSION, network-first for /static/*.js|css, and only deletes owned caches."""
    sw_src = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    assert "PED_VERSION" in sw_src
    assert "pedacito-shell-" in sw_src
    assert "k.startsWith(CACHE_PREFIX)" in sw_src

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        result = page.evaluate(
            """(swSrc) => {
                const listeners = {};
                const deleted = [];
                const opened = [];
                const cacheData = {
                    'pedacito-shell-0.9.0': {'/static/app.js': 'old'},
                    'unrelated-sentinel-cache': {'/other': 'keep'},
                };
                const selfMock = {
                    location: { origin: 'http://127.0.0.1:8000' },
                    addEventListener: (ev, fn) => { listeners[ev] = fn; },
                    skipWaiting: () => {},
                    clients: { claim: () => Promise.resolve() },
                };
                const cachesMock = {
                    keys: () => Promise.resolve(Object.keys(cacheData)),
                    delete: (k) => { deleted.push(k); delete cacheData[k]; return Promise.resolve(true); },
                    open: (name) => {
                        opened.push(name);
                        return Promise.resolve({
                            addAll: () => Promise.resolve(),
                            put: () => Promise.resolve(),
                            match: (req) => Promise.resolve(new Response('cached-' + name)),
                        });
                    },
                    match: () => { throw new Error('global caches.match must not be used'); },
                };
                let fetchCalls = 0;
                const fetchMock = (req) => {
                    fetchCalls++;
                    return Promise.resolve(new Response('network-fresh', { status: 200 }));
                };
                const fn = new Function('self', 'caches', 'fetch', 'Response', swSrc);
                fn(selfMock, cachesMock, fetchMock, Response);

                let activatePromise = Promise.resolve();
                listeners.activate({ waitUntil: (pr) => { activatePromise = pr; } });

                let fetchRespPromise = Promise.resolve();
                listeners.fetch({
                    request: { method: 'GET', url: 'http://127.0.0.1:8000/static/views/permission.js' },
                    respondWith: (pr) => { fetchRespPromise = pr; },
                });

                return Promise.all([activatePromise, fetchRespPromise]).then(async ([, resp]) => ({
                    deleted,
                    remainingKeys: Object.keys(cacheData),
                    fetchCalls,
                    body: await resp.text(),
                    opened,
                }));
            }""",
            sw_src,
        )
        browser.close()

    assert result["deleted"] == ["pedacito-shell-0.9.0"]
    assert "unrelated-sentinel-cache" in result["remainingKeys"]
    assert result["fetchCalls"] == 1
    assert result["body"] == "network-fresh"


def test_w006_w012_permission_repeat_ime_and_language_switch(static_server: str):
    """W006: repeat/IME ignored, fresh key works. W012: language switch preserves request_id & expiry, no dup."""
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f"{static_server}/index.html")
        # Evaluate permission.js in isolation with mocked app.js-like globals via route or direct module test
        res = page.evaluate(
            """async () => {
                // Create a minimal DOM host and test permission.js logic
                const { showPermissionModal, syncPermissionModal, decidePermission } = await import('/views/permission.js');
                const { PDC } = await import('/app.js');

                const calls = [];
                PDC.api = (path, body) => {
                    if (path.includes('permission')) calls.push({ path, body });
                    return Promise.resolve({ ok: true });
                };
                PDC.decidePermission = (id, decision) => decidePermission(id, decision);
                PDC.modal = (title, body, buttons, opts) => {
                    const box = document.createElement('div');
                    box.className = 'modal';
                    box.appendChild(body);
                    document.body.appendChild(box);
                    return { box, close: () => box.remove() };
                };

                const pp = {
                    id: 'req-w006-1',
                    category: 'shell',
                    action_summary: 'Run pytest',
                    detail: 'pytest -q',
                    expires_at: Math.floor(Date.now() / 1000) + 90,
                };
                syncPermissionModal({ pending_permission: pp, pending_permission_count: 1 });

                // 1. Held key repeat MUST be ignored
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 's', repeat: true, bubbles: true }));
                // 2. IME composition MUST be ignored
                document.dispatchEvent(new KeyboardEvent('keydown', { key: 'y', isComposing: true, bubbles: true }));
                const afterIgnored = calls.length;

                // 3. Language switch re-sync with same request_id must not duplicate or reset
                syncPermissionModal({ pending_permission: pp, pending_permission_count: 1 });
                const afterLangSwitch = calls.length;

                if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
                window.__permTest = { calls, decidePermission };
                return { afterIgnored, afterLangSwitch };
            }"""
        )
        # 4. Fresh deliberate 'y' key grants once
        page.keyboard.press("y")
        res2 = page.evaluate(
            """() => {
                const { calls, decidePermission } = window.__permTest;
                const afterFresh = calls.length;
                // 5. Duplicate decidePermission for same id is blocked
                decidePermission('req-w006-1', 'allow_session');
                const afterDup = calls.length;
                return { afterFresh, afterDup, calls };
            }"""
        )
        browser.close()

    assert res["afterIgnored"] == 0
    assert res["afterLangSwitch"] == 0
    assert res2["afterFresh"] == 1
    assert res2["afterDup"] == 1
    assert res2["calls"][0]["body"] == {"id": "req-w006-1", "decision": "allow_once"}


def test_w001_w002_w017_w087_g5_runner_drawer(static_server: str):
    """W001/W002/W017/W087/G5: runner_drawer privacy, workspace isolation, >200k truncation, stick-to-bottom."""
    runner_src = (STATIC_DIR / "views" / "runner_drawer.js").read_text(encoding="utf-8")

    # Static assertions for W001/W002/W017/W087/G5
    assert "isSensitiveCommand" in runner_src
    assert "truncatedChars" in runner_src
    assert "scrollHeight - el.scrollTop - el.clientHeight) < 40" in runner_src
    assert "RUNNERS = new Map()" in runner_src
    assert "reattachRunnerRun" in runner_src

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f"{static_server}/index.html")
        res = page.evaluate(
            """async () => {
                const { PDC, S } = await import('/app.js');
                // Seed legacy sensitive history before importing runner_drawer
                S.status.root = '/proj/alpha';
                localStorage.setItem('pedacito_runner_history:/proj/alpha', JSON.stringify([
                    'pytest -q',
                    'curl --token=secret123 https://example.com',
                    'API_KEY=sk-live-999 python app.py',
                    'git status',
                ]));

                const mod = await import('/views/runner_drawer.js');

                // Test W002: sensitive commands are scrubbed on read & never persisted
                mod.openRunnerDrawer();
                const cmdEl = document.querySelector('#runnerCmdInput');
                cmdEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }));
                const histAfterScrub = JSON.parse(localStorage.getItem('pedacito_runner_history:/proj/alpha'));

                // Test W017 & W087: mock PDC.api for /api/runner/start and /api/runner/stream
                let lastPrompt = '';
                PDC.api = (path, body) => {
                    if (path === '/api/runner/start') {
                        return Promise.resolve({ ok: true, id: 'run-1', command: body.command });
                    }
                    if (path.startsWith('/api/runner/stream')) {
                        const big = 'A'.repeat(200500) + 'TAIL_ERR';
                        return Promise.resolve({
                            ok: true,
                            chunk: big,
                            next_offset: big.length,
                            running: false,
                            exit_code: 2,
                        });
                    }
                    return Promise.resolve({ ok: true });
                };

                // Run in /proj/alpha
                cmdEl.value = 'pytest -k fail';
                cmdEl.dispatchEvent(new Event('input', { bubbles: true }));
                await new Promise((r) => setTimeout(r, 50));
                document.querySelector('#runnerRunBtn').click();

                await new Promise((r) => setTimeout(r, 150));

                const banner = document.querySelector('.runner-trunc-banner');
                const bannerText = banner ? banner.textContent : '';
                const preText = document.querySelector('.runner-pre')?.textContent || '';

                // Switch workspace to /proj/beta (W017): beta has no run; alpha state is retained
                S.status.root = '/proj/beta';
                mod.openRunnerDrawer();
                let wraps = document.querySelectorAll('.runner-modal-wrap');
                const betaPre = wraps[wraps.length - 1].querySelector('.runner-pre');

                // Switch back to /proj/alpha: output + Fix This Crash remain bound there
                S.status.root = '/proj/alpha';
                mod.openRunnerDrawer();
                wraps = document.querySelectorAll('.runner-modal-wrap');
                const alphaWrap = wraps[wraps.length - 1];
                const alphaPre = alphaWrap.querySelector('.runner-pre');
                const alphaFix = Array.from(alphaWrap.querySelectorAll('button'))
                    .find((b) => /Fix This Crash/i.test(b.textContent || ''));
                const alphaText = alphaPre ? alphaPre.textContent : '';

                return {
                    histAfterScrub,
                    bannerText,
                    hasTail: preText.includes('TAIL_ERR'),
                    preLen: preText.length,
                    betaCleared: betaPre === null,
                    alphaRetainedTail: alphaText.includes('TAIL_ERR'),
                    alphaRetainedLen: alphaText.length,
                    alphaFixVisible: !!alphaFix,
                };
            }"""
        )
        browser.close()

    assert res["histAfterScrub"] == ["pytest -q", "git status"]
    assert "truncated" in res["bannerText"].lower()
    assert res["hasTail"] is True
    assert res["preLen"] == 200000
    assert res["betaCleared"] is True
    assert res["alphaRetainedTail"] is True
    assert res["alphaRetainedLen"] == 200000
    assert res["alphaFixVisible"] is True


def test_w002_w087_runner_post_accept_history_legacy_scrub_and_crash_redaction(static_server: str):
    """W002/W087: no history before accept, legacy key scrubbed with project open, -u/positional secrets redacted."""
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f"{static_server}/index.html")
        res = page.evaluate(
            """async () => {
                const { PDC, S } = await import('/app.js');
                // Seed legacy global key while a project is open
                S.status.root = '/proj/classA';
                localStorage.setItem('pedacito_runner_history', JSON.stringify([
                    'pytest -q',
                    'deploy --token=OLD_LEAK',
                    'curl -u user:pass https://example.com',
                    'cli sk-secret123',
                    'cli ghp_secretToken99',
                    'cli AIzaSyAbcdef123456',
                    'curl -H "Authorization: Bearer tok123456" https://example.com',
                ]));
                localStorage.setItem('pedacito_runner_history:/proj/classA', JSON.stringify([
                    'git status',
                ]));

                const mod = await import('/views/runner_drawer.js');

                mod.openRunnerDrawer();

                // Legacy key must be scrubbed on load/open even when S.status.root is set
                const legacyAfterLoad = JSON.parse(localStorage.getItem('pedacito_runner_history') || '[]');

                // Rejected /api/runner/start must NOT push into history
                PDC.api = (path, body) => {
                    if (path === '/api/runner/start') {
                        if (body.command.includes('rejected-cmd')) {
                            return Promise.resolve({ ok: false, detail: 'denied by policy' });
                        }
                        if (body.command.includes('network-drop-cmd')) {
                            return Promise.reject(new Error('connection dropped'));
                        }
                        return Promise.resolve({ ok: true, id: 'run-ok', command: body.command });
                    }
                    if (path.startsWith('/api/runner/stream')) {
                        return Promise.resolve({
                            ok: true,
                            chunk: 'boom\\n',
                            next_offset: 5,
                            running: false,
                            exit_code: 1,
                        });
                    }
                    return Promise.resolve({ ok: true });
                };

                const cmdEl = document.querySelector('#runnerCmdInput');
                const runBtn = document.querySelector('#runnerRunBtn');

                // 1. Rejected command -> not persisted
                cmdEl.value = 'echo rejected-cmd';
                cmdEl.dispatchEvent(new Event('input', { bubbles: true }));
                await new Promise((r) => setTimeout(r, 30));
                runBtn.click();
                await new Promise((r) => setTimeout(r, 60));
                const histAfterReject = JSON.parse(localStorage.getItem('pedacito_runner_history:/proj/classA') || '[]');

                // 2. Network error command -> not persisted
                cmdEl.value = 'echo network-drop-cmd';
                cmdEl.dispatchEvent(new Event('input', { bubbles: true }));
                await new Promise((r) => setTimeout(r, 30));
                runBtn.click();
                await new Promise((r) => setTimeout(r, 60));
                const histAfterNetErr = JSON.parse(localStorage.getItem('pedacito_runner_history:/proj/classA') || '[]');

                // 3. Accepted safe command -> persisted
                cmdEl.value = 'pytest tests/test_ok.py';
                cmdEl.dispatchEvent(new Event('input', { bubbles: true }));
                await new Promise((r) => setTimeout(r, 30));
                runBtn.click();
                await new Promise((r) => setTimeout(r, 80));
                const histAfterAccept = JSON.parse(localStorage.getItem('pedacito_runner_history:/proj/classA') || '[]');

                // 4. Sensitive commands accepted by runner -> NEVER persisted to history AND redacted in fixRunnerCrash()
                const sensitiveCmds = [
                    'curl -u user:pass https://api.example.com/v1',
                    'curl --user admin:s3cr3t https://api.example.com/v1',
                    'tool sk-secret123 --flag',
                    'tool ghp_tokenAbc123',
                    'tool AIzaSyKey987654',
                    'curl -H "Bearer bearerTok999" https://api.example.com',
                    'deploy --token=SUPERSECRET_XYZ --password mypass API_KEY=k123456',
                ];
                const crashDrafts = [];
                for (const sc of sensitiveCmds) {
                    cmdEl.value = sc;
                    cmdEl.dispatchEvent(new Event('input', { bubbles: true }));
                    await new Promise((r) => setTimeout(r, 30));
                    document.querySelector('#runnerRunBtn').click();
                    await new Promise((r) => setTimeout(r, 80));
                    mod.fixRunnerCrash();
                    crashDrafts.push(S.drafts.task || '');
                }
                const histAfterSensitive = JSON.parse(localStorage.getItem('pedacito_runner_history:/proj/classA') || '[]');

                return {
                    legacyAfterLoad,
                    histAfterReject,
                    histAfterNetErr,
                    histAfterAccept,
                    histAfterSensitive,
                    crashDrafts,
                    sensitiveCheck: sensitiveCmds.map((c) => mod.isSensitiveCommand(c)),
                    safeCheck: mod.isSensitiveCommand('git push -u origin main'),
                };
            }"""
        )
        browser.close()

    assert res["legacyAfterLoad"] == ["pytest -q"]
    assert res["histAfterReject"] == ["git status"]
    assert res["histAfterNetErr"] == ["git status"]
    assert res["histAfterAccept"] == ["git status", "pytest tests/test_ok.py"]
    assert res["histAfterSensitive"] == ["git status", "pytest tests/test_ok.py"]
    assert all(res["sensitiveCheck"]) is True
    assert res["safeCheck"] is False

    leaked_tokens = [
        "user:pass",
        "admin:s3cr3t",
        "sk-secret123",
        "ghp_tokenAbc123",
        "AIzaSyKey987654",
        "bearerTok999",
        "SUPERSECRET_XYZ",
        "mypass",
        "k123456",
    ]
    for draft in res["crashDrafts"]:
        assert "[REDACTED]" in draft
        for secret in leaked_tokens:
            assert secret not in draft


def test_fold_msg_stick_to_bottom_and_idempotency_retry_and_allow_truncate(static_server: str):
    """Gate H: FoldMsg <40px stickRef, stable idempotency_key on lost-ack retry, and allow_truncate=true."""
    chat_src = (STATIC_DIR / "views" / "chat.js").read_text(encoding="utf-8")
    app_src = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "el.scrollHeight - el.scrollTop - el.clientHeight) < 40" in chat_src
    assert "allow_truncate = true" in chat_src
    assert "allow_truncate = true" in app_src

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context()
        page = ctx.new_page()

        chat_requests: list[dict] = []
        fail_mode = {"mode": "abort"}

        def handle_route(route):
            url = route.request.url
            if "/static/" in url:
                from urllib.parse import urlparse as _urlparse
                rel = _urlparse(url).path.split("/static/", 1)[1]
                target = (STATIC_DIR / rel).resolve()
                if target.is_file() and (STATIC_DIR.resolve() in target.parents or target == STATIC_DIR.resolve()):
                    ctype = {
                        ".js": "application/javascript; charset=utf-8",
                        ".css": "text/css; charset=utf-8",
                        ".svg": "image/svg+xml",
                        ".png": "image/png",
                        ".html": "text/html; charset=utf-8",
                    }.get(target.suffix.lower(), "application/octet-stream")
                    route.fulfill(status=200, content_type=ctype, body=target.read_bytes())
                    return
                route.fulfill(status=404, body=b"not found")
                return
            if url.endswith("/manifest.webmanifest"):
                route.fulfill(status=200, content_type="application/json", body='{"name":"pedacito"}')
                return
            if "/events" in url:
                route.fulfill(status=200, content_type="text/event-stream", body=": ok\n\n")
                return
            if url.endswith("/api/state") or "/api/state?" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"session_id":"gui-default","root":"","active_thread_id":"t1","profile":"default","default_profile":"default","profiles":["default"],"model":"qwen3","model_ok":true,"needs_setup":false,"job":null,"messages":[],"gui_sessions":[{"session_id":"gui-default","title":"Main","root":""}]}',
                )
                return
            if url.endswith("/api/snapshot") or "/api/snapshot?" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"seq":1,"messages":[],"term":"","status":{"session_id":"gui-default","root":"","active_thread_id":"t1","profile":"default","default_profile":"default","profiles":["default"],"model":"qwen3","model_ok":true,"needs_setup":false,"job":null,"messages":[],"gui_sessions":[{"session_id":"gui-default","title":"Main","root":""}]}}',
                )
                return
            if url.endswith("/api/security/scan"):
                route.fulfill(status=200, content_type="application/json", body='{"ok":true,"needs_confirmation":false,"findings":[]}')
                return
            if url.endswith("/api/chat"):
                import json as _json
                body = _json.loads(route.request.post_data or "{}")
                chat_requests.append(body)
                if fail_mode["mode"] == "abort":
                    route.abort("connectionreset")
                elif fail_mode["mode"] == "err":
                    route.fulfill(status=502, content_type="application/json", body='{"ok":false,"detail":"bad gateway"}')
                else:
                    route.fulfill(status=200, content_type="application/json", body='{"ok":true,"job":1}')
                return
            if "/api/" in url:
                route.fulfill(status=200, content_type="application/json", body='{"ok":true,"catalogs":{"en":{},"es":{}},"themes":{"slate":{}},"commands":[]}')
                return
            route.continue_()

        page.route("**/*", handle_route)
        page.goto(f"{static_server}/index.html", wait_until="domcontentloaded")
        page.wait_for_function("() => window.PDC && window.PDC.S && window.PDC.S.statusLoaded === true", timeout=10000)

        # 1. Lost-ack retry keeps identical idempotency_key; success clears; editing generates new key
        page.fill("#input", "Explain async generators")
        page.click("#sendBtn")
        page.wait_for_function("() => !window.PDC.S.ui.preflightBusy && !document.getElementById('sendBtn').disabled", timeout=5000)
        assert len(chat_requests) == 1
        key1 = chat_requests[0]["idempotency_key"]

        # Retry after dropped connection -> SAME idempotency_key
        fail_mode["mode"] = "err"
        page.click("#sendBtn")
        page.wait_for_function("() => !window.PDC.S.ui.preflightBusy && !document.getElementById('sendBtn').disabled", timeout=5000)
        assert len(chat_requests) == 2
        assert chat_requests[1]["idempotency_key"] == key1

        # Retry after 502 error -> STILL SAME idempotency_key, now succeeds
        fail_mode["mode"] = "ok"
        page.click("#sendBtn")
        page.wait_for_function("() => !window.PDC.S.ui.preflightBusy && !document.getElementById('sendBtn').disabled && document.getElementById('input').value === ''", timeout=5000)
        assert len(chat_requests) == 3
        assert chat_requests[2]["idempotency_key"] == key1

        # Sending a new draft (even identical text after ack) gets a NEW idempotency_key
        page.fill("#input", "Explain async generators")
        page.click("#sendBtn")
        page.wait_for_function("() => !window.PDC.S.ui.preflightBusy && !document.getElementById('sendBtn').disabled && document.getElementById('input').value === ''", timeout=5000)
        assert len(chat_requests) == 4
        assert chat_requests[3]["idempotency_key"] != key1

        # Editing draft after a lost ack generates a NEW idempotency_key
        fail_mode["mode"] = "abort"
        page.fill("#input", "Draft A")
        page.click("#sendBtn")
        page.wait_for_function("() => !window.PDC.S.ui.preflightBusy && !document.getElementById('sendBtn').disabled", timeout=5000)
        key_a = chat_requests[4]["idempotency_key"]
        page.fill("#input", "Draft A edited")
        fail_mode["mode"] = "ok"
        page.click("#sendBtn")
        page.wait_for_function("() => !window.PDC.S.ui.preflightBusy && !document.getElementById('sendBtn').disabled && document.getElementById('input').value === ''", timeout=5000)
        assert chat_requests[5]["idempotency_key"] != key_a

        # 1b. >60,000 chars "Send clipped" sends both acknowledge_truncation=true and allow_truncate=true
        page.evaluate("""() => {
            const big = 'x'.repeat(60100);
            const ta = document.getElementById('input');
            ta.value = big;
            ta.dispatchEvent(new Event('input', { bubbles: true }));
        }""")
        page.click("#sendBtn")
        page.locator('.modal button:has-text("Send clipped")').click()
        page.wait_for_function("() => !window.PDC.S.ui.preflightBusy && !document.getElementById('sendBtn').disabled && document.getElementById('input').value === ''", timeout=5000)
        assert len(chat_requests) == 7
        assert chat_requests[6].get("acknowledge_truncation") is True
        assert chat_requests[6].get("allow_truncate") is True

        # 2. FoldMsg <40px stick-to-bottom check: scrolled-back user is NOT yanked to bottom
        fold_res = page.evaluate(
            """async () => {
                const { S, emit } = await import('/static/app.js');
                const lines = Array.from({ length: 80 }, (_, i) => 'line ' + i).join('\\n');
                S.msgs = [{ id: 99, role: 'stream', job: 1, uiOpen: true, rev: 1, text: lines }];
                S.msgTick++;
                emit();
                await new Promise((r) => setTimeout(r, 80));

                const pre = document.querySelector('.msg.stream pre');
                pre.style.maxHeight = '100px';
                pre.style.overflow = 'auto';
                pre.scrollTop = 10;
                pre.dispatchEvent(new Event('scroll'));
                await new Promise((r) => setTimeout(r, 30));

                const topBefore = pre.scrollTop;
                S.msgs = [{ id: 99, role: 'stream', job: 1, uiOpen: true, rev: 2, text: lines + '\\nline 80\\nline 81' }];
                S.msgTick++;
                emit();
                await new Promise((r) => setTimeout(r, 80));
                const topAfter = pre.scrollTop;
                return { topBefore, topAfter, scrollHeight: pre.scrollHeight };
            }"""
        )
        browser.close()

    assert fold_res["scrollHeight"] > 200
    assert fold_res["topAfter"] == fold_res["topBefore"]
