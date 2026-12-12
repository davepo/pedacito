"""WP-9104 Task 4E tests: sw.js (W093), permission.js (W006, W012), runner_drawer.js (W001, W002, W017, W087, G5)."""

from __future__ import annotations

import pathlib
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "pedacito" / "gui" / "static"


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="module")
def static_server():
    handler = partial(_QuietHandler, directory=str(STATIC_DIR))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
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
    assert "RUNNER.root" in runner_src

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

                // Switch workspace to /proj/beta (W017): must isolate and clear /proj/alpha output
                S.status.root = '/proj/beta';
                mod.openRunnerDrawer();
                const wraps = document.querySelectorAll('.runner-modal-wrap');
                const betaPre = wraps[wraps.length - 1].querySelector('.runner-pre');

                return {
                    histAfterScrub,
                    bannerText,
                    hasTail: preText.includes('TAIL_ERR'),
                    preLen: preText.length,
                    betaCleared: betaPre === null,
                };
            }"""
        )
        browser.close()

    assert res["histAfterScrub"] == ["pytest -q", "git status"]
    assert "truncated" in res["bannerText"].lower()
    assert res["hasTail"] is True
    assert res["preLen"] == 200000
    assert res["betaCleared"] is True
