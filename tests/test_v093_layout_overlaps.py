"""RP-05 / v0.9.3 layout-overlap regressions.

Static CSS invariants plus real headless Chromium geometry checks at 981x820
and 1180x820 with a tall Security Notice, an open telemetry drawer, queued
prompts and the mode menu open.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


def _first_rule(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{(.*?)\}", css, re.S)
    assert match is not None, selector
    return match.group(1)


def _setup_config(gui) -> None:
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert st == 200 and body.get("ok") is True, body


def _dismiss_overlays(page) -> None:
    for _ in range(3):
        if page.locator(".overlay").count() == 0:
            return
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)


def _route_state_mutator(page, mutate) -> None:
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


# --------------------------------------------------------------- static CSS


def test_app_css_layout_overlap_invariants():
    css = _read("app.css")

    app_rule = _first_rule(css, "#app")
    assert "grid-template-rows: minmax(0, 1fr)" in app_rule
    assert "overflow: hidden" in app_rule
    assert "z-index" not in app_rule

    notice = _first_rule(css, "#securityNotice")
    assert "max-height: 30vh" in notice
    assert "overflow: auto" in notice
    notice_z = int(re.search(r"z-index:\s*(\d+)", notice).group(1))
    assert notice_z <= 1, notice_z
    assert re.search(
        r"@media\s*\(max-height:\s*860px\)\s*\{\s*#securityNotice\s*\{"
        r"[^}]*max-height:\s*min\(22vh,\s*140px\)",
        css,
        re.S,
    ), "missing <=860px Security Notice cap"

    composer = _first_rule(css, "#composer")
    assert "flex: 0 1 auto" in composer
    assert "overflow-y: auto" in composer
    assert "max-height: 55vh; overflow-y: auto" in css
    assert "max-height: min(55%, calc(100% - 48px))" in css

    btns = _first_rule(css, "#composerBtns")
    assert "position: sticky" in btns
    assert "bottom: 0" in btns

    assert re.search(
        r"@media\s*\(min-width:\s*981px\)\s*and\s*\(max-width:\s*1220px\)\s*\{"
        r"\s*#chatPanel\s*>\s*\.panel-head\s*\{\s*gap:\s*4px;\s*padding:\s*5px 8px;",
        css,
        re.S,
    ), "missing compact chat header rule at 981-1220px"


def test_components_css_telemetry_bounds():
    css = _read("styles/components.css")
    drawer = _first_rule(css, ".tele-drawer")
    assert "max-height: min(22vh, 150px)" in drawer
    assert "overflow-y: auto" in drawer
    row = _first_rule(css, ".tele-row")
    assert "flex-wrap: nowrap" in row
    assert "overflow-x: auto" in row
    assert "scrollbar-width: thin" in row


# ------------------------------------------------------- live browser probes


@requires_pw
@pytest.mark.parametrize("width", [981, 1180])
def test_layout_overlaps_geometry_981_and_1180(gui, tmp_path, width):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    proj = tmp_path / f"layout_{width}"
    proj.mkdir()
    (proj / "app.py").write_text("print('hi')\n", encoding="utf-8")
    st_p, _ = gui.post("/api/project", {"path": str(proj), "profile": ""})
    assert st_p in (200, 202)
    gui.wait_idle()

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
    queue_items = [
        {
            "id": "q_layout_1", "mode": "task", "text": "Queued layout probe one",
            "options": {}, "attachments": [], "pinned": [],
            "creative": False, "profile": "",
        },
        {
            "id": "q_layout_2", "mode": "ask", "text": "Queued layout probe two",
            "options": {}, "attachments": [], "pinned": [],
            "creative": False, "profile": "",
        },
    ]
    session_rows = [
        {"session_id": "gui-default", "title": "Main", "attention_state": "idle"},
        {"session_id": "sess-layout-alpha", "title": "Layout Alpha",
         "attention_state": "idle"},
        {"session_id": "sess-layout-beta", "title": "Layout Beta",
         "attention_state": "idle"},
    ]

    def mutate(status):
        status["security"] = {
            "findings": findings,
            "unignored_sensitive_files": [],
            "unignored_env": [],
        }
        status["prompt_queue"] = queue_items
        status["gui_sessions"] = session_rows
        status["telemetry"] = {
            "context_tokens": 4096,
            "last_prompt_tokens": 1200,
            "last_completion_tokens": 30,
            "last_tok_per_s": 42.0,
            "avg_tok_per_s": 40.0,
            "context_utilization_pct": 30,
            "session_prompt_tokens": 1200,
            "session_completion_tokens": 30,
            "cache_hit_pct": 50.0,
            "active_model_role": {"model": "test-model", "role": "worker"},
            "ttft_s": 0.2,
            "prefill_tok_per_sec": 300.0,
            "decode_tok_per_sec": 42.0,
        }

    base = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": width, "height": 820})
            page.add_init_script(
                "localStorage.setItem('pedacito_setup_shown','1');")
            _route_state_mutator(page, mutate)
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.wait_for_selector("#securityNotice .security-row",
                                   timeout=10000)
            page.wait_for_selector("#promptQueue .queue-item", timeout=10000)
            page.wait_for_selector("#telemetryBar .tele-row", timeout=10000)

            # Open the telemetry drawer so it takes its maximum vertical budget.
            page.locator("#telemetryBar .tele-row").click()
            page.wait_for_selector("#teleDrawer", state="visible",
                                   timeout=5000)
            page.wait_for_timeout(120)

            pre_menu = page.evaluate("""() => {
                const box = (el) => {
                    if (!el) return null;
                    const b = el.getBoundingClientRect();
                    return {x: b.x, y: b.y, top: b.top, bottom: b.bottom,
                            left: b.left, right: b.right,
                            w: b.width, h: b.height};
                };
                const hit = (el) => {
                    if (!el) return null;
                    const b = el.getBoundingClientRect();
                    const at = document.elementFromPoint(
                        b.left + b.width / 2, b.top + b.height / 2);
                    return at;
                };
                const send = document.getElementById('sendBtn');
                const sendHit = hit(send);
                const clear = document.querySelector(
                    '#promptQueue .queue-head button');
                const clearHit = hit(clear);
                const notice = document.getElementById('securityNotice');
                const teleBar = document.getElementById('telemetryBar');
                return {
                    innerW: innerWidth,
                    innerH: innerHeight,
                    scrollW: document.documentElement.scrollWidth,
                    send: box(send),
                    sendHitSend: !!(sendHit && sendHit.closest('#sendBtn')),
                    sendHitTag: sendHit ? sendHit.tagName : null,
                    sendHitId: sendHit ? sendHit.id : null,
                    sendHitClass: sendHit ? String(sendHit.className || '') : '',
                    clear: box(clear),
                    clearHitClear: !!(clearHit && clearHit === clear),
                    clearHitInsideQueue: !!(clearHit && clearHit.closest('#promptQueue')),
                    clearHitClass: clearHit ? String(clearHit.className || '') : '',
                    clearHitTag: clearHit ? clearHit.tagName : null,
                    noticeH: notice ? notice.clientHeight : 0,
                    noticeScrollH: notice ? notice.scrollHeight : 0,
                    telemetry: box(teleBar),
                    teleDrawer: box(document.getElementById('teleDrawer')),
                };
            }""")

            assert pre_menu["scrollW"] <= pre_menu["innerW"], pre_menu
            assert pre_menu["noticeH"] <= 160, pre_menu
            assert pre_menu["noticeScrollH"] > pre_menu["noticeH"], pre_menu
            assert pre_menu["send"] is not None, pre_menu
            assert pre_menu["sendHitSend"] is True, pre_menu
            assert pre_menu["send"]["bottom"] <= pre_menu["innerH"] + 1, pre_menu
            assert pre_menu["send"]["bottom"] <= pre_menu["telemetry"]["top"] + 1, pre_menu
            assert pre_menu["teleDrawer"] is not None, pre_menu
            assert pre_menu["teleDrawer"]["h"] <= 151, pre_menu
            assert pre_menu["clear"] is not None, pre_menu
            assert pre_menu["clearHitClear"] is True, pre_menu
            assert pre_menu["clearHitInsideQueue"] is True, pre_menu
            assert "sess-tab-close" not in pre_menu["clearHitClass"], pre_menu

            # Open the mode menu and confirm its items sit above the notice.
            page.locator("#modePill").click()
            page.wait_for_selector("#modeMenu", state="visible", timeout=5000)
            page.wait_for_timeout(80)

            menu = page.evaluate("""() => {
                const items = Array.from(
                    document.querySelectorAll('#modeMenu .mode-item'));
                const rows = items.map((item) => {
                    const b = item.getBoundingClientRect();
                    const at = document.elementFromPoint(
                        b.left + b.width / 2, b.top + b.height / 2);
                    return {
                        label: (item.textContent || '').trim().split('\\n')[0],
                        hitMenu: !!(at && at.closest('#modeMenu')),
                        hitId: at ? at.id : null,
                        hitTag: at ? at.tagName : null,
                        hitClass: at ? String(at.className || '') : '',
                        top: b.top,
                        bottom: b.bottom,
                    };
                });
                const menuEl = document.getElementById('modeMenu');
                const mb = menuEl ? menuEl.getBoundingClientRect() : null;
                return {
                    items: rows,
                    menu: mb ? {top: mb.top, bottom: mb.bottom} : null,
                    scrollW: document.documentElement.scrollWidth,
                    innerW: innerWidth,
                };
            }""")
            assert menu["scrollW"] <= menu["innerW"], menu
            labels = " | ".join(i["label"] for i in menu["items"])
            for expected in ("Ask", "Task/Edit", "Auto"):
                assert expected in labels, menu
            for item in menu["items"]:
                assert item["hitMenu"] is True, item
                assert item["hitId"] != "securityNotice", item
            page.keyboard.press("Escape")
        finally:
            browser.close()
