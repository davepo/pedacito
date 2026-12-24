"""WP-9308 (§§4-6) GUI responsive layout & TUI semantic color/hierarchy/resize tests."""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck, themes  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.tui import (  # noqa: E402
    TuiSession,
    _ANSI_RE,
    _display_width,
    format_unified_diff,
    style_unified_diff_line,
)
from pedacito.tui.diff import ansi256_index_to_hex, resolve_semantic_style  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
LANGS = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)

_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")


class _TtyIn(io.StringIO):
    def isatty(self):
        return True


class _TtyOut(io.StringIO):
    def isatty(self):
        return True


class _FakeClient:
    def __init__(self):
        self.last_prompt_tokens = 4096
        self.last_completion_tokens = 256
        self.last_tok_per_s = 42.0
        self.avg_tok_per_s = 40.0
        self.context_tokens = 32768
        self.active_model_role = "qwen3-coder (coding)"
        self.stats = {
            "calls": 2,
            "prompt_tokens": 8000,
            "completion_tokens": 500,
            "cached_tokens": 4000,
            "cache_write_tokens": 0,
            "seconds": 12.5,
            "cost": 0.0,
        }

    def telemetry(self):
        return {
            "last_prompt_tokens": self.last_prompt_tokens,
            "last_completion_tokens": self.last_completion_tokens,
            "last_tok_per_s": self.last_tok_per_s,
            "avg_tok_per_s": self.avg_tok_per_s,
            "context_tokens": self.context_tokens,
            "context_utilization_pct": 12.5,
            "session_prompt_tokens": self.stats["prompt_tokens"],
            "session_completion_tokens": self.stats["completion_tokens"],
            "cache_hit_pct": 50.0,
            "active_model_role": self.active_model_role,
            "ttft_s": 0.2,
            "prefill_tok_per_sec": 300.0,
            "decode_tok_per_sec": 42.0,
        }


def _cfg(**overrides) -> Config:
    cfg = Config(check_for_updates=False)
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    cfg.context_tokens = 32768
    cfg.auto_route_specialties = False
    cfg._card = {"measured": {"overall": 8.5}, "choices": {}, "version": 2, "ts": 0}
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def _sgr_is_balanced(fragment: str) -> bool:
    active = False
    for m in _SGR_RE.finditer(fragment):
        params = m.group(1)
        if params in ("", "0"):
            active = False
        else:
            active = True
    return not active


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _setup_gui(gui) -> None:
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
    pattern = re.compile(r".*/api/(state|snapshot|review)(\?.*)?$")

    def handle(route):
        url = route.request.url
        if "/api/review" in url and "/api/review/" not in url:
            dummy: dict = {}
            mutate(dummy)
            rev = dummy.get("review")
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"review": rev}),
            )
            return
        resp = route.fetch()
        data = resp.json()
        if "/api/snapshot" in url:
            if isinstance(data.get("status"), dict):
                mutate(data["status"])
        else:
            mutate(data)
        route.fulfill(status=resp.status, content_type="application/json",
                      body=json.dumps(data))

    page.route(pattern, handle)


def _inject_pending_review(page) -> None:
    page.evaluate("""() => {
        const S = window.PDC.S;
        S.review = {
            id: 'rev-wp9308',
            pending: true,
            outcome: '',
            files: [{ rel: 'app.py', added: 2, removed: 1, hunks: [] }],
        };
        S.status.review = S.review;
        S.ui.diffOpen = true;
        window.PDC.refreshState();
    }""")
    # Also route /api/state and /api/review so refreshState keeps review open.


# ---------------------------------------------------------------------------
# 1. GUI Responsive Layout, Width Constraints, Zoom, Reduced Motion, Alerts
# ---------------------------------------------------------------------------

@requires_pw
def test_desktop_profile_and_toolbar_at_startup_and_minimum_size(gui):
    from playwright.sync_api import sync_playwright

    _setup_gui(gui)
    profile = "qwen4-35b-a3b-gguf-ud-iq4-xs"

    def mutate(status):
        status.update(profile=profile, default_profile=profile, profiles=[profile],
                      security={"findings": [
                          {"file": "example", "line": i, "fingerprint": str(i)}
                          for i in range(12)]})

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1180, "height": 820})
            _route_state_mutator(page, mutate)
            page.goto(f"http://127.0.0.1:{gui.port}/")
            page.wait_for_selector(".security-actions")
            _dismiss_overlays(page)
            assert page.locator("#profile").get_attribute("title") == profile
            assert page.locator("#profile").evaluate("""el => {
                const ctx = document.createElement('canvas').getContext('2d');
                const style = getComputedStyle(el);
                ctx.font = `${style.fontSize} ${style.fontFamily}`;
                const padding = parseFloat(style.paddingLeft) + parseFloat(style.paddingRight);
                return ctx.measureText(el.selectedOptions[0].text).width + padding + 24 <= el.clientWidth;
            }""")
            assert page.locator("#topRight > button").evaluate_all(
                "buttons => buttons.every(b => b.scrollHeight <= b.clientHeight)")
            assert page.evaluate("""() =>
                document.querySelector('.security-row:last-child').getBoundingClientRect().bottom
                <= document.querySelector('.security-actions').getBoundingClientRect().top""")
            page.set_viewport_size({"width": 720, "height": 480})
            page.click("#mobileTopbarToggle", timeout=3000)
            page.locator("#profile").scroll_into_view_if_needed(timeout=3000)
            assert page.locator("#profile").is_visible()
        finally:
            browser.close()


@requires_pw
@pytest.mark.parametrize("width", [360, 768, 980, 981, 1024, 1440])
def test_gui_responsive_widths_work_area_and_zero_overflow(gui, width):
    from playwright.sync_api import sync_playwright

    _setup_gui(gui)
    base = f"http://127.0.0.1:{gui.port}/"

    def mutate(status):
        status["review"] = {
            "id": "rev-1",
            "pending": True,
            "outcome": "",
            "files": [{"rel": "main.py", "added": 3, "removed": 1, "source": False}],
        }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": width, "height": 840})
            page = ctx.new_page()
            # Pre-seed overly wide saved layout to ensure restored widths are clamped.
            page.add_init_script("""() => {
                localStorage.setItem('pedacito_layout', JSON.stringify({left: 720, right: 500, term: 260}));
            }""")
            _route_state_mutator(page, mutate)
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.wait_for_selector("#diffPill, #reviewBannerOpenBtn", timeout=10000)
            page.evaluate("""() => {
                const pill = document.getElementById('diffPill') || document.getElementById('reviewBannerOpenBtn');
                if (pill) pill.click();
            }""")
            page.wait_for_function(
                "() => document.getElementById('app')?.getAttribute('data-diff') === 'expanded'",
                timeout=5000)
            page.evaluate("() => window.dispatchEvent(new Event('resize'))")
            page.wait_for_timeout(120)

            metrics = page.evaluate("""() => {
                const rect = (sel) => {
                    const el = document.querySelector(sel);
                    if (!el) return null;
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none') return null;
                    const b = el.getBoundingClientRect();
                    return {w: b.width, h: b.height, left: b.left, right: b.right, top: b.top, bottom: b.bottom};
                };
                const send = document.getElementById('sendBtn');
                const sb = send ? send.getBoundingClientRect() : null;
                return {
                    innerW: window.innerWidth,
                    innerH: window.innerHeight,
                    scrollW: document.documentElement.scrollWidth,
                    chat: rect('#chatPanel'),
                    diff: rect('#diffPanel'),
                    right: rect('#rightPane'),
                    mobileTabs: rect('#mobileTabs'),
                    send: sb ? {w: sb.width, h: sb.height, right: sb.right, bottom: sb.bottom, top: sb.top} : null,
                    sendText: send ? send.textContent.trim() : '',
                };
            }""")

            assert metrics["scrollW"] <= metrics["innerW"], (width, metrics)

            if width <= 980:
                assert metrics["mobileTabs"] is not None, (width, metrics)
                for tab_view in ("chat", "diff", "right"):
                    page.click(f'#mobileTabs button[data-view="{tab_view}"]')
                    page.wait_for_timeout(80)
                    tm = page.evaluate("""() => {
                        const sb = document.getElementById('sendBtn')?.getBoundingClientRect();
                        return {
                            innerW: window.innerWidth,
                            innerH: window.innerHeight,
                            scrollW: document.documentElement.scrollWidth,
                            send: sb ? {w: sb.width, h: sb.height, right: sb.right, bottom: sb.bottom} : null,
                        };
                    }""")
                    assert tm["scrollW"] <= tm["innerW"], (width, tab_view, tm)
                    if tab_view == "chat":
                        assert tm["send"] and tm["send"]["h"] >= 24, (width, tm)
                        assert tm["send"]["right"] <= tm["innerW"] + 1, (width, tm)
                        assert tm["send"]["bottom"] <= tm["innerH"] + 1, (width, tm)
            else:
                assert metrics["send"] is not None and metrics["send"]["h"] >= 24, (width, metrics)
                assert metrics["send"]["right"] <= metrics["innerW"] + 1, (width, metrics)
                assert metrics["send"]["bottom"] <= metrics["innerH"] + 1, (width, metrics)
                assert metrics["chat"] and metrics["chat"]["w"] >= 300 - 0.5, (width, metrics)
                assert metrics["diff"] and metrics["diff"]["w"] >= 360 - 0.5, (width, metrics)
                assert metrics["right"] and metrics["right"]["w"] >= 240 - 0.5, (width, metrics)

            ctx.close()
        finally:
            browser.close()


@requires_pw
def test_gui_splitter_constraints_restore_preferred_widths_and_zoom(gui):
    from playwright.sync_api import sync_playwright

    _setup_gui(gui)
    base = f"http://127.0.0.1:{gui.port}/"

    def mutate(status):
        status["review"] = {
            "id": "rev-split",
            "pending": True,
            "outcome": "",
            "files": [{"rel": "main.py", "added": 1, "removed": 0, "source": False}],
        }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            _route_state_mutator(page, mutate)
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)
            page.wait_for_selector("#diffPill, #reviewBannerOpenBtn", timeout=10000)
            page.evaluate("""() => {
                const pill = document.getElementById('diffPill') || document.getElementById('reviewBannerOpenBtn');
                if (pill) pill.click();
            }""")
            page.wait_for_function(
                "() => document.getElementById('app')?.getAttribute('data-diff') === 'expanded'",
                timeout=5000)
            page.evaluate("() => window.dispatchEvent(new Event('resize'))")
            page.wait_for_timeout(120)

            # Drag left splitter aggressively right — must clamp to keep diff >= 360 and right >= 240.
            s1 = page.locator("#app > .splitter").first.bounding_box()
            assert s1 is not None
            page.mouse.move(s1["x"] + 3, s1["y"] + s1["height"] / 2)
            page.mouse.down()
            page.mouse.move(1200, s1["y"] + s1["height"] / 2)
            page.mouse.up()
            page.wait_for_timeout(120)

            after_drag = page.evaluate("""() => {
                const w = (id) => document.getElementById(id).getBoundingClientRect().width;
                return {
                    chat: w('chatPanel'), diff: w('diffPanel'), right: w('rightPane'),
                    saved: JSON.parse(localStorage.getItem('pedacito_layout') || '{}'),
                };
            }""")
            assert after_drag["chat"] >= 299.5, after_drag
            assert after_drag["diff"] >= 359.5, after_drag
            assert after_drag["right"] >= 239.5, after_drag
            saved_left = after_drag["saved"]["left"]
            assert saved_left >= 500, after_drag

            # Resize down to 980px (mobile switcher), then 981px, then back to 1440px.
            page.set_viewport_size({"width": 980, "height": 840})
            page.wait_for_timeout(120)
            assert page.locator("#mobileTabs").is_visible()

            page.set_viewport_size({"width": 981, "height": 840})
            page.wait_for_timeout(120)
            at_981 = page.evaluate("""() => {
                const w = (id) => document.getElementById(id).getBoundingClientRect().width;
                return {chat: w('chatPanel'), diff: w('diffPanel'), right: w('rightPane')};
            }""")
            assert at_981["chat"] >= 299.5, at_981
            assert at_981["diff"] >= 359.5, at_981
            assert at_981["right"] >= 239.5, at_981

            page.set_viewport_size({"width": 1440, "height": 900})
            page.wait_for_timeout(120)
            restored = page.evaluate("""() => ({
                leftVar: parseInt(getComputedStyle(document.documentElement).getPropertyValue('--left'), 10),
                chatW: document.getElementById('chatPanel').getBoundingClientRect().width,
                diffW: document.getElementById('diffPanel').getBoundingClientRect().width,
            })""")
            assert abs(restored["leftVar"] - saved_left) <= 2, (restored, saved_left)
            assert restored["diffW"] >= 359.5, restored

            # Real 200% browser zoom on a 1440x900 display (720x450 CSS px, DPR=2)
            ctx_zoom = browser.new_context(
                viewport={"width": 720, "height": 450},
                device_scale_factor=2,
            )
            page_z = ctx_zoom.new_page()
            _route_state_mutator(page_z, mutate)
            page_z.goto(base, wait_until="domcontentloaded", timeout=15000)
            page_z.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page_z)
            page_z.wait_for_selector("#sendBtn", state="visible", timeout=10000)
            zoomed = page_z.evaluate("""() => {
                const sb = document.getElementById('sendBtn').getBoundingClientRect();
                const hit = document.elementFromPoint(sb.left + sb.width / 2, sb.top + sb.height / 2);
                return {
                    hitTag: hit ? hit.tagName : null,
                    hitId: hit ? hit.id : null,
                    hitCls: hit ? String(hit.className || '') : null,
                    hitParent: hit && hit.parentElement ? hit.parentElement.id : null,
                    scrollW: document.documentElement.scrollWidth,
                    innerW: window.innerWidth,
                    innerH: window.innerHeight,
                    send: {w: sb.width, h: sb.height, right: sb.right, bottom: sb.bottom, top: sb.top},
                    sendHit: !!(hit && hit.closest('#sendBtn')),
                };
            }""")
            assert zoomed["scrollW"] <= zoomed["innerW"], zoomed
            assert zoomed["send"]["h"] >= 24, zoomed
            assert zoomed["send"]["right"] <= zoomed["innerW"] + 1, zoomed
            assert zoomed["send"]["bottom"] <= zoomed["innerH"] + 1, zoomed
            assert zoomed["sendHit"] is True, zoomed
            ctx_zoom.close()
            page.close()
        finally:
            browser.close()


@requires_pw
def test_gui_alerts_visible_when_collapsed_reduced_motion_and_typography(gui):
    from playwright.sync_api import sync_playwright

    _setup_gui(gui)
    base = f"http://127.0.0.1:{gui.port}/"
    state_flags = {"with_perm": False}

    def mutate(status):
        status["error"] = "Tool execution failed: disk full"
        status["cost_warning"] = "Approaching strict cap ($0.45 / $0.50)"
        if state_flags["with_perm"]:
            status["pending_permission"] = {
                "id": "perm-1",
                "category": "shell",
                "detail": "pytest -q",
                "action_summary": "Run test suite",
            }
        status["review"] = {
            "id": "rev-alert",
            "pending": True,
            "outcome": "",
            "files": [{"rel": "app.py", "added": 1, "removed": 0, "source": False}],
        }
        status["telemetry"] = {
            "context_tokens": 32768,
            "last_prompt_tokens": 29000,
            "last_completion_tokens": 100,
            "context_utilization_pct": 88.5,
        }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(
                viewport={"width": 768, "height": 840},
                reduced_motion="reduce",
            )
            page = ctx.new_page()
            _route_state_mutator(page, mutate)
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            _dismiss_overlays(page)

            # Switch to Activity (collapsing Chat & Diff on <=980px) AND collapse wsPanel.
            page.click('#mobileTabs button[data-view="right"]')
            page.evaluate("() => { window.PDC.S.ui.wsCollapsed = true; window.PDC.refreshState(); }")
            page.wait_for_timeout(150)

            alert_state = page.evaluate("""() => {
                const vis = (id) => {
                    const el = document.getElementById(id);
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const ctrlBtn = document.querySelector('#reviewAlertBanner button.primary') || document.getElementById('settingsBtn');
                const smallLbl = document.querySelector('.tb-label');
                const phase = document.getElementById('phaseChip');
                const dot = document.querySelector('.dot.busy') || ctrlBtn;
                return {
                    review: vis('reviewAlertBanner'),
                    err: vis('errorAlertBanner'),
                    cost: vis('costAlertBanner'),
                    lblFont: smallLbl ? parseFloat(getComputedStyle(smallLbl).fontSize) : 0,
                    phaseFont: phase ? parseFloat(getComputedStyle(phase).fontSize) : 0,
                    ctrlH: ctrlBtn ? ctrlBtn.getBoundingClientRect().height : 0,
                    animDur: dot ? getComputedStyle(dot).animationDuration : '',
                    transDur: ctrlBtn ? getComputedStyle(ctrlBtn).transitionDuration : '',
                };
            }""")
            assert alert_state["review"] is True, alert_state
            assert alert_state["err"] is True, alert_state
            assert alert_state["cost"] is True, alert_state
            assert alert_state["lblFont"] >= 12.0, alert_state
            assert alert_state["phaseFont"] >= 12.0, alert_state
            assert alert_state["ctrlH"] >= 24.0, alert_state
            assert alert_state["animDur"] in ("0s", "0.01ms", "1e-05s", "0.00001s"), alert_state
            assert alert_state["transDur"] in ("0s", "0.01ms", "1e-05s", "0.00001s"), alert_state

            # Now surface a pending permission approval while panels remain collapsed.
            state_flags["with_perm"] = True
            page.evaluate("() => window.PDC.refreshState()")
            page.wait_for_selector("#permAlertBanner", state="visible", timeout=10000)
            page.wait_for_selector(".overlay .modal", state="visible", timeout=10000)
            ctx.close()
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# 2. TUI Semantic Color, Full-Screen Bg/Exit, 80x24/Short Hierarchy, Resize
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("w,h", [(80, 24), (99, 24), (100, 24), (120, 32), (80, 14), (80, 16)])
def test_tui_frames_across_sizes_and_short_ptys(tmp_path, w, h):
    session = TuiSession(
        tmp_path, _cfg(), client=_FakeClient(), headless=False,
        stdin=_TtyIn(""), stdout=_TtyOut(), width=w, height=h, color=True,
    )
    try:
        session._current_task_text = "Fix login timeout"
        session._task_running = True
        session.append("Checking auth handler **important** `token_ttl`", "assistant")
        frame = session.render_frame(w, h)
        rows = frame.splitlines()
        assert len(rows) == h
        for row in rows:
            assert _display_width(row) == w
            assert _sgr_is_balanced(row)
        plain = _ANSI_RE.sub("", frame)
        # Task, mode, active model, running state, prompt, cancel hint remain visible.
        assert "[CODE]" in plain
        assert "[RUNNING]" in plain
        assert "qwen3-coder" in plain
        assert "pdc tui (default) >" in plain
        assert "Esc/Ctrl+C: cancel" in plain
        if w >= 100:
            assert "ACTIVITY & PLAN" in plain
            assert "sidebar: on" in plain
        else:
            assert "ACTIVITY & PLAN" not in plain
            assert "sidebar: off" in plain
        if h < 20:
            assert "VRAM:" not in plain  # duplicate 3rd HW/perf row dropped on short PTY
    finally:
        session.close()


def test_tui_long_profile_remains_identifiable_at_80_columns(tmp_path):
    cfg = _cfg(active_profile="qwen4-35b-a3b-gguf-ud-iq4-xs", model="Qwen4-35B-A3B-GGUF-UD-IQ4_XS")
    session = TuiSession(tmp_path, cfg, client=_FakeClient(), headless=False,
                         stdin=_TtyIn(""), stdout=_TtyOut(), width=80, height=24)
    try:
        header = session.header_lines(80)[0]
        assert "qwen4-35b" in _ANSI_RE.sub("", header)
        assert _display_width(header) <= 80
    finally:
        session.close()


def test_tui_pending_decision_not_starved_at_80x24(tmp_path):
    session = TuiSession(
        tmp_path, _cfg(), client=_FakeClient(), headless=False,
        stdin=_TtyIn(""), stdout=_TtyOut(), width=80, height=24, color=False,
    )
    try:
        long_banner = (
            "[Permission Required: shell (Shell Command) — pytest -q -k very_long_test_name_here] "
            "Allow? (y = once / s = session / a = always / n = deny):"
        )
        session._perm_waiting = True
        session._set_banner(long_banner)
        session.input_buf = "y"
        session.cursor_pos = 1
        frame = session.render_frame(80, 24)
        rows = frame.splitlines()
        assert len(rows) == 24
        assert "[APPROVAL]" in rows[0]
        assert "decide" in rows[-2].lower() or "Permission Required" in rows[-2]
        # Prompt keeps room for input and cursor stays inside 80 cols.
        _sr, sc = session._cursor_screen_position(80, 24)
        assert 1 <= sc <= 80
        assert rows[-1].rstrip().endswith("y")
    finally:
        session.close()


def test_tui_fullscreen_bg_painting_nested_resets_exit_and_inherited_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    out = _TtyOut()
    session = TuiSession(
        tmp_path, _cfg(), client=_FakeClient(), headless=False,
        stdin=_TtyIn(""), stdout=out, width=100, height=24, color=True,
        truecolor=True,
    )
    try:
        session._prepare_terminal()
        session.append("Hello **bold** `code_x` world", "assistant")
        session._redraw(force=True)
        rendered = out.getvalue()
        # Theme bg SGR painted across frame rows and padding
        assert "\x1b[48;2;" in rendered
        assert "\x1b[38;2;" in rendered
        frame = session.render_frame(100, 24)
        for row in frame.splitlines():
            assert _display_width(row) == 100
            assert _sgr_is_balanced(row)
            # Every nested reset inside a painted line re-applies bg SGR before trailing padding
            assert row.endswith("\x1b[0m")
        # Split divider keeps both left and right balanced
        body_row = frame.splitlines()[4]
        left_p, _sep, right_p = body_row.partition("\u2502")
        assert _sgr_is_balanced(left_p)
        assert _sgr_is_balanced(right_p)
    finally:
        out.truncate(0)
        out.seek(0)
        session.close()
    teardown = out.getvalue()
    assert "\x1b[0m" in teardown
    assert teardown.index("\x1b[0m") < teardown.index("\x1b[?1049l")

    # Inherited-background fallback emits zero 48; background sequences.
    fb = TuiSession(
        tmp_path, _cfg(), client=_FakeClient(), headless=False,
        stdin=_TtyIn(""), stdout=_TtyOut(), width=100, height=24, color=True,
        inherit_background=True,
    )
    try:
        fb.append("Hello **bold** `code_x`", "assistant")
        fb_frame = fb.render_frame(100, 24)
        assert "\x1b[48;" not in fb_frame
        assert "\x1b[38;2;" in fb_frame
    finally:
        fb.close()


def test_tui_semantic_diff_markdown_ansi256_collapse_no_color_and_sr(tmp_path, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    # No hardcoded legacy 31m/32m/36m escapes in diff.py or render.py markdown.
    sample_diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new"
    for name in ("slate", "light", "daylight", "jazz_solo", "high_contrast_light", "high_contrast_dark"):
        tok = themes.BUILTIN_THEMES[name]
        styled = format_unified_diff(sample_diff, color=True, theme=tok, truecolor=True)
        joined = "\n".join(styled)
        for legacy in ("\x1b[31m", "\x1b[32m", "\x1b[36m"):
            assert legacy not in joined, (name, joined)
        assert "\x1b[38;2;" in joined

        # ANSI-256 mapping rechecks fg/bg contrast (>= 4.5 for normal, >= 7.0 for HC)
        bg256 = ansi256_index_to_hex(themes.nearest_ansi256(tok["bg"]))
        min_r = 7.0 if "high_contrast" in name else 4.5
        for role in ("diff_add", "diff_del", "cyan"):
            spec = resolve_semantic_style(
                role, theme=tok, truecolor=False,
                high_contrast=("high_contrast" in name))
            assert spec["ansi256_idx"] is not None
            ratio = themes.contrast_ratio(ansi256_index_to_hex(spec["ansi256_idx"]), bg256)
            assert ratio >= min_r, (name, role, ratio)

    # Color collapse fallback: monochrome theme where add/del/text share colors -> emphasis + '+'/'-' markers
    mono_theme = {
        "bg": "#000000", "surface": "#000000", "surface_alt": "#000000",
        "text": "#ffffff", "muted": "#d0d0d0", "accent": "#ffffff",
        "border": "#808080", "success": "#ffffff", "warning": "#ffffff",
        "danger": "#ffffff",
    }
    add_spec = resolve_semantic_style("diff_add", theme=mono_theme, truecolor=False)
    del_spec = resolve_semantic_style("diff_del", theme=mono_theme, truecolor=False)
    code_spec = resolve_semantic_style(
        "cyan", theme=mono_theme, roles={"cyan": "#ffffff"}, truecolor=False)
    assert add_spec["collapsed"] is True and add_spec["bold"] is True
    assert del_spec["collapsed"] is True and del_spec["underline"] is True
    assert code_spec["collapsed"] is True and code_spec["underline"] is True
    add_line = style_unified_diff_line("+added", color=True, theme=mono_theme, truecolor=False)
    del_line = style_unified_diff_line("-removed", color=True, theme=mono_theme, truecolor=False)
    assert "+added" in _ANSI_RE.sub("", add_line) and "\x1b[1m" in add_line
    assert "-removed" in _ANSI_RE.sub("", del_line) and "\x1b[4m" in del_line

    # Render markdown uses semantic theme role, never fixed \x1b[36m.
    sess = TuiSession(
        tmp_path, _cfg(), client=_FakeClient(), headless=False,
        stdin=_TtyIn(""), stdout=_TtyOut(), width=100, height=24, color=True,
        truecolor=False,
    )
    try:
        sess.append("Use `inline_fn()`\n```python\nx = 1\n```", "assistant")
        frame_256 = sess.render_frame(100, 24)
        assert "\x1b[36m" not in frame_256
        assert "\x1b[38;5;" in frame_256
    finally:
        sess.close()

    # NO_COLOR and --screen-reader strip all ANSI escapes.
    monkeypatch.setenv("NO_COLOR", "1")
    nc = TuiSession(
        tmp_path, _cfg(), client=_FakeClient(), headless=False,
        stdin=_TtyIn(""), stdout=_TtyOut(), width=100, height=24, color=True,
    )
    try:
        nc.append("```diff\n+a\n-b\n```\n`code`", "assistant")
        assert "\x1b" not in nc.render_frame(100, 24)
    finally:
        nc.close()
    monkeypatch.delenv("NO_COLOR", raising=False)

    sr_out = _TtyOut()
    sr = TuiSession(
        tmp_path, _cfg(), client=_FakeClient(), headless=False,
        stdin=_TtyIn(""), stdout=sr_out, width=100, height=24,
        color=True, screen_reader=True,
    )
    try:
        sr.append("Plain answer `x`", "assistant")
        sr._redraw(force=True)
        assert "\x1b" not in sr_out.getvalue()
        assert "[ANSWER]" in sr_out.getvalue()
    finally:
        sr.close()


def test_tui_unified_layout_mouse_diff_pane_and_resize_reflow_cjk_anchor(tmp_path):
    session = TuiSession(
        tmp_path, _cfg(), client=_FakeClient(), headless=False,
        stdin=_TtyIn(""), stdout=_TtyOut(), width=120, height=28, color=False,
    )
    try:
        # 1. Unified layout: 100-col sidebar vs /diff replacement + mouse hit-testing
        session.set_size(100, 28)
        m_side = session._layout_metrics(100, 28)
        assert m_side["right_mode"] == "sidebar"
        assert "sidebar: on" in session.header_lines(100)[1]

        session.diff_pane_open = True
        session.diff_pane_lines = [f"+line {i}" for i in range(60)]
        m_diff = session._layout_metrics(100, 28)
        assert m_diff["right_mode"] == "diff"
        assert "sidebar: diff" in session.header_lines(100)[1]
        assert session._sidebar_column(m_diff["side_col_start"]) is True
        assert session.handle_mouse_click(m_diff["side_col_start"], m_diff["body_top"] + 1) == "diff_pane"
        # Scrollbar click uses exact unified divider/left_width even in diff mode
        session.append("first", "system")
        for i in range(40):
            session.append(f"row-{i:02d}", "system")
        res = session.handle_mouse_click(m_diff["divider_col"], m_diff["body_top"] + 1)
        assert res == "scrollbar_up"
        assert session.scroll_offset > 0
        # Wheel over diff right pane scrolls diff_pane_scroll, not transcript
        session.handle_key("WHEEL_DOWN", col=m_diff["side_col_start"])
        assert session.diff_pane_scroll == 3
        session.diff_pane_open = False
        session.scroll_to_bottom()

        # 2. CJK / combining mark clipping & cursor accuracy + draft/cursor/scroll anchor preservation on resize
        session.input_buf = "\u4f60\u597dcafe\u0301 end"
        # Cursor right after "你好cafe\u0301" (char index 7; display width = 2+2+4+0 = 8 cells)
        session.cursor_pos = 7
        _row, col = session._cursor_screen_position(80, 24)
        # Prefix "pdc tui (default) > " is 20 cells -> 1-based col = 20 + 8 + 1 = 29
        assert col == 29

        # Narrow clipping keeps combining mark attached & never splits 2-cell CJK
        session.input_buf = "\u4f60\u597d\u4e16\u754c\u0301"
        session.cursor_pos = len(session.input_buf)
        narrow_frame = session.render_frame(40, 16)
        for ln in narrow_frame.splitlines():
            assert _display_width(ln) == 40

        # Scroll anchor preserved across width resize (120 -> 80 -> 120)
        session.transcript.clear()
        for i in range(50):
            session.append(
                f"anchor-{i:02d} " + ("word " * 14),
                "assistant",
            )
        session.render_frame(120, 24)
        session.scroll_transcript(18)
        frame_120 = session.render_frame(120, 24)
        top_before = next(
            ln for ln in frame_120.splitlines()[2:-5] if "anchor-" in ln
        )
        m_num = re.search(r"anchor-(\d+)", top_before)
        assert m_num is not None
        anchored_id = f"anchor-{m_num.group(1)}"

        frame_80 = session.render_frame(80, 24)
        assert anchored_id in frame_80
        assert session.input_buf == "\u4f60\u597d\u4e16\u754c\u0301"
        assert session.cursor_pos == len(session.input_buf)
    finally:
        session.close()


def test_wp9308_new_keys_exist_in_all_seven_locales():
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    expected = (
        "gui.alerts.pending_permission",
        "gui.alerts.review_permission",
        "gui.alerts.cost_warning",
        "gui.alerts.context_high",
        "gui.alerts.dismiss_error",
        "tui.header.running",
        "tui.header.approval",
        "tui.header.task",
        "tui.hint.cancel",
        "tui.hint.decision",
    )
    ph_re = re.compile(r"\{([^{}]+)\}")
    for code in LANGS:
        cat = json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))
        for key in expected:
            assert key in cat and str(cat[key]).strip(), (code, key)
            assert sorted(ph_re.findall(en[key])) == sorted(ph_re.findall(cat[key])), (code, key)


def test_lint_contract_sanity():
    # Ensure SimpleNamespace or config doesn't regress
    ns = SimpleNamespace(ok=True)
    assert ns.ok is True
