"""WP-92-REP-3: Frontend repair batch 3 regression tests.

Real-boundary Chromium Playwright tests for:
- structured Settings CAS (settings/profile/rename/theme) with conflict Reload
- mobile landscape 812x375 composer/Stop reachability + 375x812 Settings fit
- 171-row Security Notice bounded layout and #sendBtn hit-testing
- popout windows bounded (no persistent EventSource) SSE connection usage
- ES Reset project / Checkpoints Restore dialogs + literal Queue/Probe buttons
  and plan_only badge
- Local Wizard vram_gb auto-detect from /api/hardware and Preview refresh
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
LANGS = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _setup_config(gui) -> dict:
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert st == 200 and body.get("ok") is True, body
    return body


def _dismiss_overlays(page) -> None:
    for _ in range(3):
        if page.locator(".overlay").count() == 0:
            return
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)


def _route_state_mutator(page, mutate) -> None:
    """Fetch the real /api/state or /api/snapshot and let the test mutate it."""
    pattern = re.compile(r".*/api/(state|snapshot)(\?.*)?$")

    def handle(route):
        resp = route.fetch()
        data = resp.json()
        if "/api/snapshot" in route.request.url:
            if isinstance(data.get("status"), dict):
                mutate(data["status"])
        else:
            mutate(data)
        route.fulfill(status=resp.status, content_type="application/json",
                      body=json.dumps(data))

    page.route(pattern, handle)


@requires_pw
def test_structured_settings_cas_two_tabs_and_theme_conflict(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    st, body = gui.post("/api/settings/profile", {
        "file": "user", "action": "create", "name": "casprof",
        "values": {"base_url": "http://127.0.0.1:1/v1", "model": "cas-model"},
    })
    assert st == 200 and body.get("ok") is True, body

    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 840})
            page_a = ctx.new_page()
            page_b = ctx.new_page()
            post_a: list[dict] = []
            post_b: list[dict] = []

            def record(page, sink, paths):
                def on_req(req):
                    if req.method == "POST" and any(req.url.endswith(x) for x in paths):
                        sink.append({"url": req.url.split("/api/", 1)[1],
                                     "body": req.post_data_json})
                page.on("request", on_req)

            paths = ("/api/settings/set", "/api/profiles/rename",
                     "/api/settings/profile")
            record(page_a, post_a, paths)
            record(page_b, post_b, paths)
            for page in (page_a, page_b):
                page.goto(base, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_function(
                    "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                    timeout=15000)
                _dismiss_overlays(page)
                page.click("#settingsBtn")
                page.wait_for_selector(".modal.settings-modal .stabs", timeout=10000)

            loaded_rev = gui.get("/api/settings")[1]["user"]["revision"]
            assert loaded_rev

            # ---- structured universal setting CAS -------------------------
            for page in (page_a, page_b):
                # WP-9900B Slice 2B: Settings opens on Essential; the All
                # settings tab sits behind the Show Advanced Settings toggle.
                if page.locator(".modal.settings-modal .stabs button",
                                has_text="All settings").count() == 0:
                    page.click("#settingsShowAdvanced")
                page.locator(".modal.settings-modal .stabs button",
                             has_text="All settings").click()
                page.wait_for_selector(".modal.settings-modal .set-row",
                                       state="attached", timeout=10000)

            def set_temperature(page, value):
                page.evaluate(
                    """(v) => {
                        const row = Array.from(document.querySelectorAll(
                            '.modal.settings-modal .set-row')).find(
                            (r) => r.querySelector('.name')?.textContent === 'temperature');
                        if (!row) throw new Error('temperature row missing');
                        const inp = row.querySelector('input');
                        inp.value = v;
                        inp.dispatchEvent(new Event('input', { bubbles: true }));
                    }""", value)

            set_temperature(page_a, "0.31")
            with page_a.expect_response(
                    lambda r: r.url.endswith("/api/settings/set")) as resp_a:
                page_a.click("#savePending")
            assert resp_a.value.status == 200
            assert post_a[-1]["body"].get("expected_revision") == loaded_rev, post_a[-1]
            assert "0.31" in gui.cfg_path.read_text(encoding="utf-8")

            set_temperature(page_b, "0.32")
            with page_b.expect_response(
                    lambda r: r.url.endswith("/api/settings/set")) as resp_b:
                page_b.click("#savePending")
            assert resp_b.value.status == 409
            assert post_b[-1]["body"].get("expected_revision") == loaded_rev, post_b[-1]
            assert resp_b.value.json().get("stale") is True
            page_b.wait_for_selector("#settingsConflictBanner", timeout=5000)
            assert "changed" in page_b.locator("#settingsConflictDetail").inner_text().lower()
            assert page_b.locator("#settingsConflictReloadBtn").is_visible()
            cfg_mid = gui.cfg_path.read_text(encoding="utf-8")
            assert "0.31" in cfg_mid and "0.32" not in cfg_mid

            # Reload clears the conflict, loads A's value, and updates revision.
            with page_b.expect_response(
                    lambda r: r.url.endswith("/api/settings")) as reload_resp:
                page_b.click("#settingsConflictReloadBtn")
            assert reload_resp.value.status == 200
            page_b.wait_for_selector("#settingsConflictBanner", state="detached",
                                     timeout=5000)
            if page_b.locator(".modal.settings-modal .stabs button",
                              has_text="All settings").count() == 0:
                page_b.click("#settingsShowAdvanced")
            page_b.locator(".modal.settings-modal .stabs button",
                           has_text="All settings").click()
            page_b.wait_for_selector(".modal.settings-modal .set-row",
                                     state="attached", timeout=10000)
            shown = page_b.evaluate(
                """() => {
                    const row = Array.from(document.querySelectorAll(
                        '.modal.settings-modal .set-row')).find(
                        (r) => r.querySelector('.name')?.textContent === 'temperature');
                    return row ? row.querySelector('input').value : null;
                }""")
            assert float(shown) == 0.31, shown

            rev_after_a = gui.get("/api/settings")[1]["user"]["revision"]
            assert rev_after_a != loaded_rev
            set_temperature(page_b, "0.33")
            with page_b.expect_response(
                    lambda r: r.url.endswith("/api/settings/set")) as resp_b2:
                page_b.click("#savePending")
            assert resp_b2.value.status == 200
            assert post_b[-1]["body"].get("expected_revision") == rev_after_a, post_b[-1]
            rev_after_b = gui.get("/api/settings")[1]["user"]["revision"]
            assert rev_after_b != rev_after_a

            # Revision is updated again after B's successful save.
            if page_b.locator(".modal.settings-modal .stabs button",
                              has_text="All settings").count() == 0:
                page_b.click("#settingsShowAdvanced")
            page_b.locator(".modal.settings-modal .stabs button",
                           has_text="All settings").click()
            page_b.wait_for_selector(".modal.settings-modal .set-row",
                                     state="attached", timeout=10000)
            set_temperature(page_b, "0.34")
            with page_b.expect_response(
                    lambda r: r.url.endswith("/api/settings/set")) as resp_b3:
                page_b.click("#savePending")
            assert resp_b3.value.status == 200
            assert post_b[-1]["body"].get("expected_revision") == rev_after_b, post_b[-1]

            # ---- profile rename CAS (two stale-then-current tabs) ---------
            for page in (page_a, page_b):
                _dismiss_overlays(page)
                page.click("#settingsBtn")
                page.wait_for_selector(".modal.settings-modal .stabs", timeout=10000)
                # The advanced toggle persists per page via sessionStorage;
                # only flip it on when the Profiles tab is hidden.
                if page.locator(".modal.settings-modal .stabs button",
                                has_text="Profiles").count() == 0:
                    page.click("#settingsShowAdvanced")
                page.locator(".modal.settings-modal .stabs button",
                             has_text="Profiles").click()
                page.wait_for_selector(".modal.settings-modal .pitem", timeout=10000)
            rename_rev = gui.get("/api/settings")[1]["user"]["revision"]
            post_a.clear()
            post_b.clear()

            def rename_a():
                page = page_a
                page.locator(".modal.settings-modal .pitem",
                             has_text="casprof").first.click()
                page.locator(".modal.settings-modal button",
                             has_text=re.compile(r"^Rename$")).first.click()
                page.wait_for_selector(".overlay .modal input.grow", timeout=5000)
                page.locator(".overlay .modal input.grow").last.fill("casprof_a")
                with page.expect_response(
                        lambda r: r.url.endswith("/api/profiles/rename")):
                    page.locator(".overlay .modal-foot button",
                                 has_text="OK").click()

            def rename_b():
                page = page_b
                page.locator(".modal.settings-modal .pitem",
                             has_text="casprof").first.click()
                page.locator(".modal.settings-modal button",
                             has_text=re.compile(r"^Rename$")).first.click()
                page.wait_for_selector(".overlay .modal input.grow", timeout=5000)
                page.locator(".overlay .modal input.grow").last.fill("casprof_b")
                with page.expect_response(
                        lambda r: r.url.endswith("/api/profiles/rename")) as rb:
                    page.locator(".overlay .modal-foot button",
                                 has_text="OK").click()
                return rb.value

            rename_a()
            assert post_a[-1]["url"] == "profiles/rename", post_a[-1]
            assert post_a[-1]["body"].get("expected_revision") == rename_rev
            resp_rename_b = rename_b()
            assert resp_rename_b.status == 409
            assert post_b[-1]["body"].get("expected_revision") == rename_rev, post_b[-1]
            page_b.wait_for_selector("#settingsConflictBanner", timeout=5000)
            cfg_now = gui.cfg_path.read_text(encoding="utf-8")
            assert "[profiles.casprof_a]" in cfg_now
            assert "[profiles.casprof_b]" not in cfg_now

            # ---- theme CAS: stale tab gets 409 + Reload dialog -------------
            page_c = ctx.new_page()
            page_d = ctx.new_page()
            theme_posts_c: list[dict] = []
            theme_posts_d: list[dict] = []
            for pg, sink in ((page_c, theme_posts_c), (page_d, theme_posts_d)):
                pg.on("request", lambda req, s=sink: s.append({
                    "url": req.url, "body": req.post_data_json})
                    if req.method == "POST" and "/api/settings/theme" in req.url
                    else None)
                pg.goto(base, wait_until="domcontentloaded", timeout=15000)
                pg.wait_for_function(
                    "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                    timeout=15000)
                pg.wait_for_timeout(250)
                _dismiss_overlays(pg)
            theme_rev = gui.get("/api/settings")[1]["user"]["revision"]
            assert theme_rev

            page_c.click("#themeBtn")
            page_c.wait_for_selector("#themeGrid .theme-pill", timeout=10000)
            with page_c.expect_response(
                    lambda r: r.url.endswith("/api/settings/theme")) as tc:
                page_c.locator("#themeGrid .theme-pill[title='nord']").click()
            assert tc.value.status == 200
            assert theme_posts_c[-1]["body"].get("expected_revision") == theme_rev
            assert 'gui_theme = "nord"' in gui.cfg_path.read_text(encoding="utf-8")

            page_d.click("#themeBtn")
            page_d.wait_for_selector("#themeGrid .theme-pill", timeout=10000)
            with page_d.expect_response(
                    lambda r: r.url.endswith("/api/settings/theme")) as td:
                page_d.locator("#themeGrid .theme-pill[title='light']").click()
            assert td.value.status == 409
            assert theme_posts_d[-1]["body"].get("expected_revision") == theme_rev, theme_posts_d[-1]
            page_d.wait_for_selector("#settingsConflictDialog", timeout=5000)
            assert page_d.locator(
                "#settingsConflictDialog ~ .modal-foot button, .overlay .modal-foot button",
                has_text="Reload").count() >= 1
            assert 'gui_theme = "nord"' in gui.cfg_path.read_text(encoding="utf-8")
            with page_d.expect_response(
                    lambda r: r.url.split("?")[0].endswith("/api/settings")):
                page_d.locator(".modal-foot button", has_text="Reload").last.click()
            page_d.wait_for_selector("#settingsConflictDialog", state="detached",
                                     timeout=5000)
            page_d.wait_for_timeout(200)
            assert page_d.evaluate(
                "() => document.documentElement.dataset.themeName") == "nord"

            new_theme_rev = gui.get("/api/settings")[1]["user"]["revision"]
            with page_d.expect_response(
                    lambda r: r.url.endswith("/api/settings/theme")) as td2:
                page_d.locator("#themeGrid .theme-pill[title='light']").click()
            assert td2.value.status == 200
            assert theme_posts_d[-1]["body"].get("expected_revision") == new_theme_rev
            ctx.close()
        finally:
            browser.close()


@requires_pw
def test_mobile_landscape_reachability_and_settings_overflow(gui):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            # ---- 812x375 landscape: chatPanel, composer, Send/Stop reachable
            page = browser.new_page(viewport={"width": 812, "height": 375})
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.wait_for_selector("#sendBtn", state="visible", timeout=10000)
            metrics = page.evaluate("""() => {
                const r = (sel) => {
                    const el = document.querySelector(sel);
                    if (!el) return null;
                    const b = el.getBoundingClientRect();
                    return {x: b.x, y: b.y, w: b.width, h: b.height,
                            top: b.top, bottom: b.bottom, left: b.left, right: b.right};
                };
                const send = document.getElementById('sendBtn');
                const sb = send.getBoundingClientRect();
                const hit = document.elementFromPoint(sb.left + sb.width / 2,
                                                      sb.top + sb.height / 2);
                return {
                    innerW: innerWidth, innerH: innerHeight,
                    topbar: r('#topbar'), chat: r('#chatPanel'),
                    composer: r('#composer'), input: r('#input'), send: r('#sendBtn'),
                    sendHit: !!(hit && hit.closest('#sendBtn')),
                    docScrollW: document.documentElement.scrollWidth,
                };
            }""")
            assert metrics["chat"]["h"] > 80, metrics
            assert metrics["composer"]["top"] >= 0, metrics
            assert metrics["send"]["bottom"] <= 375, metrics
            assert metrics["send"]["top"] >= 0, metrics
            assert metrics["send"]["right"] <= 812, metrics
            assert metrics["input"]["bottom"] <= 375, metrics
            assert metrics["sendHit"] is True, metrics
            assert metrics["docScrollW"] <= 812, metrics
            page.click("#sendBtn")
            page.close()

            # ---- 375x812 Settings modal zero horizontal overflow ----------
            page = browser.new_page(viewport={"width": 375, "height": 812})
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.click("#settingsBtn")
            page.wait_for_selector(".modal.settings-modal .stabs", timeout=10000)
            # WP-9900B Slice 2B: the default Essential view shows 2 tab
            # buttons; reveal the full legacy bar so every tab keeps its
            # zero-overflow guarantee at 375x812.
            page.click("#settingsShowAdvanced")
            tabs = page.locator(".modal.settings-modal .stabs button")
            count = tabs.count()
            assert count == 10, count
            for idx in range(count):
                tabs.nth(idx).click()
                page.wait_for_timeout(120)
                m = page.evaluate("""() => {
                    const mod = document.querySelector('.modal.settings-modal');
                    const body = mod && mod.querySelector('.modal-body');
                    const stabs = mod && mod.querySelector('.stabs');
                    const q = (el) => el ? {
                        sw: el.scrollWidth, cw: el.clientWidth,
                        sr: el.getBoundingClientRect().right,
                    } : null;
                    const br = body && body.getBoundingClientRect();
                    const bad = [];
                    if (body) body.querySelectorAll('*').forEach((el) => {
                        const r = el.getBoundingClientRect();
                        if (br && r.width > 0 && r.right > br.right + 1) {
                            bad.push({tag: el.tagName, cls: String(el.className || ''),
                                      id: el.id, w: Math.round(r.width),
                                      right: Math.round(r.right),
                                      text: (el.textContent || '').slice(0, 40)});
                        }
                    });
                    return {
                        mod: q(mod), body: q(body), stabs: q(stabs),
                        docSW: document.documentElement.scrollWidth,
                        vw: innerWidth, bad: bad.slice(0, 10),
                    };
                }""")
                assert m["mod"]["sw"] <= m["mod"]["cw"] + 1, (idx, m)
                assert m["body"]["sw"] <= m["body"]["cw"] + 1, (idx, m["bad"], m)
                assert m["stabs"]["sw"] <= m["stabs"]["cw"] + 1, (idx, m)
                assert m["docSW"] <= m["vw"] + 1, (idx, m)
            page.close()
        finally:
            browser.close()


@requires_pw
def test_security_notice_171_rows_does_not_cover_send_button(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    proj = tmp_path / "notice_proj"
    proj.mkdir()
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    st_p, _ = gui.post("/api/project", {"path": str(proj), "profile": ""})
    assert st_p in (200, 202)
    gui.wait_idle()
    base = f"http://127.0.0.1:{gui.port}/"
    findings = [
        {
            "fingerprint": f"fp-{i}",
            "file": f"config/secrets_{i:03d}.env",
            "line": i + 1,
            "kind": "api_key",
            "masked_preview": "sk-****" + f"{i:04d}",
        }
        for i in range(171)
    ]

    def mutate(status):
        status["security"] = {
            "findings": findings,
            "unignored_sensitive_files": [],
            "unignored_env": [],
        }
        status["telemetry"] = {
            "context_tokens": 4096,
            "last_prompt_tokens": 1200,
            "last_completion_tokens": 30,
            "context_utilization_pct": 30,
            "session_prompt_tokens": 1200,
            "session_completion_tokens": 30,
        }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1180, "height": 820})
            _route_state_mutator(page, mutate)
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.wait_for_selector("#securityNotice .security-row", timeout=10000)
            row_count = page.locator("#securityNotice .security-row").count()
            assert row_count >= 171, row_count
            page.wait_for_selector("#sendBtn", state="visible", timeout=10000)
            m = page.evaluate("""() => {
                const send = document.getElementById('sendBtn');
                const sb = send.getBoundingClientRect();
                const hit = document.elementFromPoint(sb.left + sb.width / 2,
                                                      sb.top + sb.height / 2);
                const notice = document.getElementById('securityNotice');
                const nb = notice.getBoundingClientRect();
                const tel = document.getElementById('telemetryBar').getBoundingClientRect();
                const comp = document.getElementById('composer').getBoundingClientRect();
                return {
                    hitId: hit && (hit.id || hit.closest('[id]')?.id || hit.tagName),
                    hitSend: !!(hit && hit.closest('#sendBtn')),
                    send: {top: sb.top, bottom: sb.bottom, left: sb.left, right: sb.right},
                    notice: {top: nb.top, bottom: nb.bottom, clientH: notice.clientHeight,
                             scrollH: notice.scrollHeight},
                    telemetry: {top: tel.top, bottom: tel.bottom},
                    composer: {top: comp.top, bottom: comp.bottom},
                    innerH: innerHeight,
                };
            }""")
            assert m["hitSend"] is True, m
            assert m["send"]["bottom"] <= m["innerH"], m
            assert m["send"]["bottom"] <= m["composer"]["bottom"] + 1, m
            assert m["notice"]["clientH"] <= 200, m
            assert m["notice"]["scrollH"] > m["notice"]["clientH"], m
            assert m["telemetry"]["top"] >= m["composer"]["bottom"] - 1, m
            page.click("#sendBtn")
        finally:
            browser.close()


@requires_pw
def test_popout_windows_do_not_starve_event_stream_pool(gui):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": 1180, "height": 820})
            main = ctx.new_page()
            main_events: list[str] = []
            main.on("request", lambda req: main_events.append(req.url)
                    if "/events" in req.url else None)
            main.goto(base, wait_until="domcontentloaded", timeout=15000)
            main.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            pageerrors: list[str] = []
            main.on("pageerror", lambda err: pageerrors.append(str(err)))
            _dismiss_overlays(main)

            popouts = []
            popout_events: list[str] = []
            views = ["agent", "diff", "trace", "agent", "diff", "trace"]
            for view in views:
                pg = ctx.new_page()
                pg.on("request", lambda req: popout_events.append(req.url)
                      if "/events" in req.url else None)
                pg.on("pageerror", lambda err: pageerrors.append(str(err)))
                pg.goto(base + f"?view={view}&popout=1",
                        wait_until="domcontentloaded", timeout=15000)
                pg.wait_for_selector("#popout", state="visible", timeout=10000)
                if view == "diff":
                    pg.wait_for_selector("#popout .review-pane", timeout=10000)
                else:
                    pg.wait_for_selector("#popout .popout-head h2", timeout=10000)
                popouts.append(pg)
            main.wait_for_timeout(700)
            assert popout_events == [], popout_events
            assert len(main_events) <= 1, main_events

            elapsed = main.evaluate(
                """async () => {
                    const t0 = performance.now();
                    const r = await fetch('/api/state');
                    await r.json();
                    return performance.now() - t0;
                }""")
            assert elapsed < 2000, elapsed

            shutdown_seen = []
            main.route(re.compile(r".*/api/shutdown$"),
                       lambda route: (shutdown_seen.append(time.time()),
                                      route.fulfill(status=200,
                                                    content_type="application/json",
                                                    body=json.dumps({"ok": True}))))
            main.click("#exitBtn")
            main.wait_for_selector(".overlay .modal-foot", timeout=5000)
            t0 = time.time()
            main.locator(".overlay .modal-foot button",
                         has_text="Stop server").click()
            main.wait_for_function(
                "() => document.body.innerText.includes('pedacito gui has stopped')",
                timeout=5000)
            assert shutdown_seen, "shutdown request was not issued"
            assert time.time() - t0 < 2.0
            assert pageerrors == [], pageerrors
            ctx.close()
        finally:
            browser.close()


def test_rep3_locale_keys_parity_and_spanish_reset_restore():
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    keys = (
        "settings.conflict.title", "settings.conflict.detail",
        "settings.conflict.hint", "settings.conflict.reload",
        "settings.conflict.reloaded", "gui.queue.plan_only",
        "gui.queue.plan_only_title", "gui.reset.body", "gui.reset.keep_memory",
        "gui.reset.keep_config", "gui.reset.reindex", "gui.reset.confirm",
        "gui.reset.preview_dry_run", "gui.reset.confirm_ok",
        "gui.reset.tick_confirm", "gui.reset.preview_nothing",
        "gui.reset.complete", "gui.reset.preview_files", "gui.reset.done_files",
        "gui.reset.done", "gui.restore_backup.body", "gui.cp.title",
        "gui.cp.restore_all", "gui.cp.restore_all_confirm",
        "gui.cp.restore_all_ext", "gui.cp.restore_selected",
        "gui.cp.restore_selected_confirm", "gui.cp.restore_file",
    )
    es = None
    for lang in LANGS:
        data = json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))
        assert set(data) == set(en), lang
        for key in keys:
            assert isinstance(data.get(key), str) and data[key].strip(), (lang, key)
        if lang == "es":
            es = data
    assert es is not None
    for key in ("gui.reset.body", "gui.reset.keep_memory",
                "gui.reset.preview_dry_run", "gui.reset.confirm_ok",
                "gui.cp.restore_all", "gui.cp.restore_all_confirm",
                "gui.cp.restore_selected", "gui.cp.restore_file",
                "settings.conflict.reload"):
        assert es[key] != en[key], key


@requires_pw
def test_playwright_es_reset_restore_queue_probe_and_plan_only(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    st, _ = gui.post("/api/settings/set", {
        "file": "user", "changes": {"persona_pack": "the_captain"},
    })
    assert st == 200
    proj = tmp_path / "rep3_proj"
    proj.mkdir()
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    st_p, _ = gui.post("/api/project", {"path": str(proj), "profile": ""})
    assert st_p in (200, 202)
    gui.wait_idle()
    st_cp, cp_body = gui.post("/api/checkpoints/create", {"label": "base"})
    assert st_cp == 200 and cp_body.get("ok") is True, cp_body

    queue_item = {
        "id": "q_planonly", "mode": "auto", "text": "PLANONLY queued row",
        "options": {"plan_only": True, "apply": False},
        "attachments": [], "pinned": [], "creative": False, "profile": "",
    }

    def mutate(status):
        status["prompt_queue"] = [queue_item]
        cal = dict(status.get("calibration") or {})
        cal["imgprof"] = {
            "is_image_model": True, "is_hosted": False, "calibrated": False,
        }
        status["calibration"] = cal
        status["profile_models"] = dict(status.get("profile_models") or {},
                                        imgprof="flux-image")
        status["profile"] = status.get("profile") or "default"
        status["persona_pack"] = "the_captain"
        status["picard_mode"] = True
        status["persona_labels"] = {
            "action": "Make It So", "cancel": "Stand down",
            "confirm": "Make It So",
        }

    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            # ---- Queue plan_only badge + literal Queue Edit buttons ------
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            page.add_init_script("localStorage.setItem('pedacito_setup_shown','1');")
            _route_state_mutator(page, mutate)
            # Keep English for the literal-label assertions; inject status.
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.wait_for_selector("#promptQueue .queue-item", timeout=10000)
            row_text = page.locator("#promptQueue .queue-item").first.inner_text()
            assert "plan only" in row_text.lower(), row_text
            assert page.locator("#promptQueue .queue-plan-only").count() == 1
            page.locator("#promptQueue .queue-item button",
                         has_text="Edit").first.click()
            page.wait_for_selector(".overlay .modal-foot button", timeout=5000)
            edit_btns = page.locator(".overlay .modal-foot button").all_inner_texts()
            assert edit_btns == ["Cancel", "Save"], edit_btns
            page.keyboard.press("Escape")
            page.wait_for_selector(".overlay", state="detached", timeout=5000)

            # ---- Probe image confirm uses literal Probe image / Cancel ----
            page.evaluate("""async () => {
                const d = await import('/static/views/dialogs.js');
                d.calibrateProfile('imgprof');
            }""")
            page.wait_for_selector(".overlay .modal-foot button", timeout=5000)
            probe_btns = page.locator(".overlay .modal-foot button").all_inner_texts()
            assert probe_btns == ["Cancel", "Probe image"], probe_btns
            page.keyboard.press("Escape")
            page.wait_for_selector(".overlay", state="detached", timeout=5000)
            page.close()

            # ---- Spanish Reset project dialog ----------------------------
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            page.add_init_script(
                "localStorage.setItem('pedacito_lang','es');"
                "localStorage.setItem('pedacito_setup_shown','1');")
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.lang === 'es' && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.click("#projMenuBtn")
            page.wait_for_selector(".dropdown .menuitem", timeout=5000)
            page.locator(".dropdown .menuitem",
                         has_text="Restablecer estado del proyecto").first.click()
            page.wait_for_selector(".overlay .modal", timeout=5000)
            reset_text = page.locator(".overlay .modal").inner_text()
            assert "Elimina el estado de ejecución" in reset_text, reset_text
            assert "Deletes this project" not in reset_text
            assert "Keep remembered facts" not in reset_text
            assert "Preview (Dry Run)" not in reset_text
            reset_btns = page.locator(".overlay .modal-foot button").all_inner_texts()
            assert reset_btns == [
                "Cancelar", "Vista previa (simulación)", "Restablecer",
            ], reset_btns
            page.keyboard.press("Escape")
            page.wait_for_selector(".overlay", state="detached", timeout=5000)

            # ---- Spanish Checkpoints / Undo Restore Entire workspace ------
            page.click("#checkpointsBtn")
            page.wait_for_selector(".overlay .cp-dialog", timeout=10000)
            page.wait_for_timeout(300)
            cp_head = page.locator(".overlay .modal-head h3").inner_text()
            assert cp_head == "Checkpoints / Deshacer", cp_head
            restore_all = page.locator(".overlay button",
                                       has_text="Restaurar todo el espacio de trabajo")
            assert restore_all.count() == 1
            restore_all.click()
            page.wait_for_selector(".overlay .modal .modal-foot", timeout=5000)
            # topmost modal is the confirm dialog
            top = page.locator(".overlay").last
            confirm_text = top.inner_text()
            assert "Restaurar todo el espacio de trabajo" in confirm_text, confirm_text
            assert "Restore the whole workspace" not in confirm_text
            assert "Dirty changes are saved" not in confirm_text
            confirm_btns = top.locator(".modal-foot button").all_inner_texts()
            assert confirm_btns == ["Cancelar", "Restaurar"], confirm_btns
            page.keyboard.press("Escape")
            page.wait_for_timeout(100)
            page.close()
        finally:
            browser.close()


@requires_pw
def test_wizard_vram_prefill_and_preview_refresh(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            # ---- fresh config: Local Wizard gets VRAM from /api/hardware ---
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            hw_requests: list[str] = []
            page.on("request", lambda req: hw_requests.append(req.url)
                    if "/api/hardware" in req.url else None)
            page.route(re.compile(r".*/api/hardware$"), lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({
                    "ok": True,
                    "memory": {
                        "vram": {
                            "total_gb": 24.48, "used_gb": 1.0,
                            "cards": [{"name": "test-gpu", "total_gb": 24.48}],
                        },
                        "ram": {"total_gb": 32.0, "used_gb": 4.0},
                    },
                })))
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector(".modal.settings-modal #wizardVram",
                                   timeout=10000)
            page.wait_for_function(
                "() => { const el = document.getElementById('wizardVram');"
                " return el && el.value === '24'; }", timeout=10000)
            assert hw_requests, "wizard did not fetch /api/hardware"
            vram_state = page.evaluate(
                "() => { const el = document.getElementById('wizardVram');"
                " return { value: el.value, placeholder: el.placeholder }; }")
            assert vram_state["value"] == "24", vram_state
            assert "auto-detected" in vram_state["placeholder"], vram_state
            page.close()

            # ---- Files Refresh also refreshes S.status / Preview ws.pages --
            _setup_config(gui)
            proj = tmp_path / "preview_refresh_proj"
            proj.mkdir()
            (proj / "README.md").write_text("# demo\n", encoding="utf-8")
            st_p, _ = gui.post("/api/project", {"path": str(proj), "profile": ""})
            assert st_p in (200, 202)
            gui.wait_idle()
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            page.add_init_script("localStorage.setItem('pedacito_setup_shown','1');")
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.wait_for_function(
                "() => PDC.S.ws.files.includes('README.md')", timeout=10000)
            assert page.evaluate("() => PDC.S.ws.pages") == []
            (proj / "index.html").write_text(
                "<!doctype html><html><body><h1>hi</h1></body></html>\n",
                encoding="utf-8")
            page.locator("#wsFiles .ws-tools button[title='rescan the project folder']").click()
            page.wait_for_function(
                "() => PDC.S.ws.files.includes('index.html')"
                " && PDC.S.ws.pages.includes('index.html')", timeout=10000)
            assert page.locator("#wsTabs button",
                                has_text="Preview").count() == 1
            page.close()
        finally:
            browser.close()
