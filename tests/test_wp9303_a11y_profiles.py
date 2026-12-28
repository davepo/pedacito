"""WP-9303 (03B): W008 screen-reader/keyboard accessibility & Settings profiles
organization (Local vs Hosted separation, auto-sorting, manual ordering,
picker consistency, and CAS revision preservation).
"""
from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import config as config_mod  # noqa: E402
from pedacito import domcheck, i18n, modelcard  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, settings_api  # noqa: E402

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


def _seed_mixed_profiles(gui, tmp_path: Path) -> Path:
    """Create a realistic config with Local, Hosted, and Image profiles plus
    calibration cards, and open a tiny project."""
    _setup_config(gui)
    real_cards = modelcard._path()
    real_cards.parent.mkdir(parents=True, exist_ok=True)
    cards = {
        "http://127.0.0.1:1/v1|qwen-small": {
            "version": modelcard.CARD_VERSION,
            "ts": 10**10,
            "measured": {"overall": 0.62, "tok_per_s": 40.0},
            "choices": {},
        },
        "http://127.0.0.1:1/v1|qwen-large": {
            "version": modelcard.CARD_VERSION,
            "ts": 10**10,
            "measured": {"overall": 0.94, "tok_per_s": 22.0},
            "choices": {},
        },
    }
    real_cards.write_text(json.dumps(cards), encoding="utf-8")

    # Replace config.toml cleanly with mixed local, hosted, and image profiles.
    cfg_text = (
        'default_profile = "local_alpha"\n\n'
        '[universal]\n'
        'vram_gb = 16\n\n'
        '[profiles.local_alpha]\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        'model = "qwen-small"\n'
        'provider = "lmstudio"\n'
        'tier = "small"\n\n'
        '[profiles.local_beta]\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        'model = "qwen-large"\n'
        'provider = "lemonade"\n'
        'tier = "large"\n\n'
        '[profiles.hosted_openai]\n'
        'base_url = "https://api.openai.com/v1"\n'
        'model = "gpt-5.4"\n'
        'provider = "openai"\n'
        'tier = "hosted"\n\n'
        '[profiles.hosted_anthropic]\n'
        'base_url = "https://api.anthropic.com/v1"\n'
        'model = "claude-sonnet-4-5"\n'
        'provider = "anthropic"\n'
        'tier = "hosted"\n\n'
        '[profiles.img_sd]\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        'model = "flux-schnell"\n'
        'modality = "image"\n'
    )
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(cfg_text, encoding="utf-8")
    with modelcard._calibration_map_lock:
        modelcard._calibration_map_cache.clear()

    proj = tmp_path / "wp9303_proj"
    proj.mkdir(exist_ok=True)
    (proj / "app.py").write_text("print('ok')\n", encoding="utf-8")
    st_p, _ = gui.post("/api/project", {"path": str(proj), "profile": ""})
    assert st_p in (200, 202)
    gui.wait_idle()
    return proj


# ------------------------------------------------------------ Unit / API tests


def test_os_lang_and_lc_all_precedence(gui, monkeypatch):
    # 1. Pure i18n.detect_lang precedence
    assert i18n.detect_lang(None, None, env={"LANG": "es_ES.UTF-8"}) == "es"
    assert i18n.detect_lang(
        None, None, env={"LC_MESSAGES": "fr_FR.UTF-8", "LANG": "es_ES.UTF-8"}
    ) == "fr"
    assert i18n.detect_lang(
        None, None,
        env={"LC_ALL": "de_DE.UTF-8", "LC_MESSAGES": "fr_FR.UTF-8",
             "LANG": "es_ES.UTF-8"},
    ) == "de"
    assert i18n.detect_lang(
        None, None, env={"LC_ALL": "pt_BR.UTF-8"}
    ) == "pt-br"
    # POSIX C / POSIX under LC_ALL overrides LANG and resolves to English
    assert i18n.detect_lang(
        None, None, env={"LC_ALL": "C", "LANG": "es_ES.UTF-8"}
    ) == "en"
    assert i18n.detect_lang(
        None, None, env={"LC_ALL": "POSIX", "LANG": "ja_JP.UTF-8"}
    ) == "en"
    # PEDACITO_LANGUAGE / PEDACITO_LANG beat LC_ALL & LANG
    assert i18n.detect_lang(
        None, None,
        env={"PEDACITO_LANGUAGE": "ja", "LC_ALL": "de_DE.UTF-8", "LANG": "fr"},
    ) == "ja"
    assert i18n.detect_lang(
        None, None,
        env={"PEDACITO_LANG": "zh", "PEDACITO_LANGUAGE": "ja", "LC_ALL": "de"},
    ) == "zh"

    # 2. Config with default/unset/auto language yields to OS LC_ALL/LANG
    default_cfg = Config()
    default_cfg.sources["language"] = "default"
    assert i18n.detect_lang(None, default_cfg, env={"LANG": "es_MX.UTF-8"}) == "es"
    auto_cfg = Config(language="auto")
    assert i18n.detect_lang(None, auto_cfg, env={"LC_ALL": "fr_CA.UTF-8"}) == "fr"

    # Explicit user-configured language beats LC_ALL / LANG
    explicit_cfg = Config(language="en")
    explicit_cfg.sources["language"] = "user config (test)"
    assert i18n.detect_lang(
        None, explicit_cfg, env={"LC_ALL": "es_ES.UTF-8", "LANG": "fr_FR.UTF-8"}
    ) == "en"

    # 3. GUI /api/i18n and State.user_language() honor LC_ALL / LANG when unset
    _setup_config(gui)
    monkeypatch.delenv("PEDACITO_LANG", raising=False)
    monkeypatch.delenv("PEDACITO_LANGUAGE", raising=False)
    monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")
    monkeypatch.setenv("LANG", "es_ES.UTF-8")
    with core.STATE.lock:
        core.STATE.cfg = None
        core.STATE._user_cfg = None
        core.STATE._user_cfg_stamp = None
    st, body = gui.get("/api/i18n")
    assert st == 200 and body["lang"] == "fr", body


def test_css_prefers_contrast_and_forced_colors_rules():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert "@media (prefers-contrast: more)" in css
    assert "@media (forced-colors: active)" in css
    assert "Highlight" in css and "ButtonBorder" in css
    assert ".skip-link:focus" in css
    assert "#mainContent" in css


def test_profile_grouping_sorting_manual_order_and_cas_conflict(gui, tmp_path):
    _seed_mixed_profiles(gui, tmp_path)

    # 1. Settings payload & /api/state group Local, Hosted, and Image separately
    st, settings_p = gui.get("/api/settings")
    assert st == 200
    org = settings_p["profile_organization"]
    assert set(org["group_names"]["local"]) == {"local_alpha", "local_beta"}
    assert set(org["group_names"]["hosted"]) == {"hosted_anthropic", "hosted_openai"}
    assert org["group_names"]["image"] == ["img_sd"]

    st_state, state_p = gui.get("/api/state")
    assert st_state == 200
    assert state_p["profile_groups"] == org["group_names"]

    # 2. Automatic sorting modes work independently for Local vs Hosted
    st, p1 = gui.post("/api/settings/profiles/order", {
        "file": "user", "group": "local", "sort_mode": "calibration_score",
    })
    assert st == 200 and p1["ok"] is True
    assert p1["profile_organization"]["group_names"]["local"] == [
        "local_beta", "local_alpha"
    ]
    # Hosted group remains unaffected (manual/name order)
    assert p1["profile_organization"]["sort"]["hosted"] == "manual"
    assert p1["profile_organization"]["group_names"]["hosted"] == [
        "hosted_anthropic", "hosted_openai"
    ]

    # provider_tier: lemonade < lmstudio alphabetically -> local_beta then local_alpha;
    # hosted_anthropic (anthropic) < hosted_openai (openai)
    st, p2 = gui.post("/api/settings/profiles/order", {
        "file": "user", "group": "local", "sort_mode": "provider_tier",
    })
    assert st == 200
    assert p2["profile_organization"]["group_names"]["local"] == [
        "local_beta", "local_alpha"
    ]
    st, p3 = gui.post("/api/settings/profiles/order", {
        "file": "user", "group": "hosted", "sort_mode": "name",
    })
    assert st == 200
    assert p3["profile_organization"]["group_names"]["hosted"] == [
        "hosted_anthropic", "hosted_openai"
    ]

    # recently_used: switch to local_alpha after local_beta -> local_alpha leads
    settings_api.record_profile_used("local_beta", ts=1000.0)
    settings_api.record_profile_used("local_alpha", ts=2000.0)
    st, p4 = gui.post("/api/settings/profiles/order", {
        "file": "user", "group": "local", "sort_mode": "recently_used",
    })
    assert st == 200
    assert p4["profile_organization"]["group_names"]["local"] == [
        "local_alpha", "local_beta"
    ]

    # 3. Manual ordering with expected_revision CAS + persistence in config.toml
    rev = gui.get("/api/settings")[1]["user"]["revision"]
    st, p5 = gui.post("/api/settings/profiles/order", {
        "file": "user",
        "group": "local",
        "sort_mode": "manual",
        "order": ["local_beta", "local_alpha"],
        "expected_revision": rev,
    })
    assert st == 200 and p5["ok"] is True
    assert p5["profile_organization"]["group_names"]["local"] == [
        "local_beta", "local_alpha"
    ]
    parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
    assert parsed["profiles"]["local_beta"]["sort_order"] == 0
    assert parsed["profiles"]["local_alpha"]["sort_order"] == 1
    assert parsed["default_profile"] == "local_alpha"  # preserved!

    # Stale expected_revision must fail with 409 CAS conflict and preserve file
    st_stale, err = gui.post("/api/settings/profiles/order", {
        "file": "user",
        "group": "local",
        "sort_mode": "manual",
        "order": ["local_alpha", "local_beta"],
        "expected_revision": rev,
    })
    assert st_stale == 409 and err["stale"] is True
    parsed_after = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
    assert parsed_after["profiles"]["local_beta"]["sort_order"] == 0
    assert parsed_after["profiles"]["local_alpha"]["sort_order"] == 1

    # 4. Old settings without ordering fields remain valid
    raw_old = gui.cfg_path.read_text(encoding="utf-8")
    assert config_mod.load(root=None, require_hardware=False, warn_budgets=False)
    cleaned_old = re.sub(r"(?m)^sort_order\s*=.*\n?", "", raw_old)
    gui.cfg_path.write_text(cleaned_old, encoding="utf-8")
    prefs_file = settings_api._profile_prefs_path()
    if prefs_file.exists():
        prefs_file.unlink()
    st_old, old_settings = gui.get("/api/settings")
    assert st_old == 200
    assert set(old_settings["profile_organization"]["group_names"]["local"]) == {
        "local_alpha", "local_beta"
    }


# ------------------------------------------------------------ Playwright E2E


@requires_pw
def test_pw_a11y_landmarks_skip_link_log_roving_tabs_and_focus_return(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _seed_mixed_profiles(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    page_errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 840})
            page.add_init_script("localStorage.setItem('pedacito_setup_shown','1');")
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000,
            )
            _dismiss_overlays(page)

            # 1. Landmarks & skip-link
            landmarks = page.evaluate("""() => ({
                header: !!document.querySelector('header#topbar'),
                navSessions: !!document.querySelector('nav#sessionArea'),
                navMobile: !!document.querySelector('nav#mobileTabs'),
                main: !!document.querySelector('main#mainContent[tabindex="-1"]'),
                aside: !!document.querySelector('aside#rightPane'),
                skipHref: document.querySelector('a.skip-link')?.getAttribute('href'),
                msgRole: document.querySelector('#messages')?.getAttribute('role'),
                msgLive: document.querySelector('#messages')?.getAttribute('aria-live'),
                msgRelevant: document.querySelector('#messages')?.getAttribute('aria-relevant'),
            })""")
            assert landmarks["header"] is True
            assert landmarks["navSessions"] is True
            assert landmarks["navMobile"] is True
            assert landmarks["main"] is True
            assert landmarks["aside"] is True
            assert landmarks["skipHref"] == "#mainContent"
            assert landmarks["msgRole"] == "log"
            assert landmarks["msgLive"] == "polite"
            assert landmarks["msgRelevant"] == "additions"

            # Activate skip-link via Tab + Enter -> focuses #mainContent
            page.keyboard.press("Tab")
            assert page.evaluate("() => document.activeElement?.className") == "skip-link"
            page.keyboard.press("Enter")
            assert page.evaluate("() => document.activeElement?.id") == "mainContent"

            # 2. Non-duplicate streaming announcements on #messages (real SSE stream)
            page.evaluate("""() => {
                const msgEl = document.getElementById('messages');
                window.__wp9303Added = [];
                window.__wp9303Obs = new MutationObserver((muts) => {
                    for (const m of muts) {
                        for (const n of m.addedNodes) {
                            if (n.nodeType === 1) window.__wp9303Added.push(n.className);
                        }
                    }
                });
                window.__wp9303Obs.observe(msgEl, { childList: true });
            }""")
            s_msg = core.STATE.add_message("stream", "tok1", site="answer", job=0)
            mid = s_msg["id"]
            page.wait_for_selector("#messages .msg.stream", state="attached", timeout=5000)
            stream_live = page.evaluate(
                "() => document.querySelector('#messages .msg.stream')?.getAttribute('aria-live')"
            )
            assert stream_live == "off", stream_live
            core.STATE.append_message(mid, " tok2")
            core.STATE.append_message(mid, " tok3")
            page.wait_for_timeout(120)
            # Transition stream -> settled assistant once
            core.STATE.set_message(mid, role="assistant", text="tok1 tok2 tok3 final")
            page.wait_for_selector("#messages .msg.assistant", state="visible", timeout=5000)
            # Metadata-only update on settled assistant -> must NOT re-insert DOM node
            core.STATE.set_message(mid, stats={"calls": 1, "tokens_in": 10, "tokens_out": 5})
            page.wait_for_timeout(120)
            added_classes = page.evaluate("""() => {
                window.__wp9303Obs.disconnect();
                return window.__wp9303Added;
            }""")
            assert added_classes.count("msg assistant") == 1, added_classes

            # 3. Roving tablist arrow-key navigation on #wsTabs
            first_ws_tab = page.locator('#wsTabs [role="tab"]').first
            first_ws_tab.focus()
            page.keyboard.press("ArrowRight")
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('#wsTabs [role=\"tab\"]')).findIndex((t) => t.getAttribute('aria-selected') === 'true') === 1",
                timeout=5000,
            )
            second_selected = page.evaluate("""() => {
                const tabs = Array.from(document.querySelectorAll('#wsTabs [role="tab"]'));
                return {
                    activeIdx: tabs.indexOf(document.activeElement),
                    selectedIdx: tabs.findIndex((t) => t.getAttribute('aria-selected') === 'true'),
                    tabIndices: tabs.map((t) => t.tabIndex),
                };
            }""")
            assert second_selected["activeIdx"] == 1, second_selected
            assert second_selected["selectedIdx"] == 1, second_selected
            assert second_selected["tabIndices"][1] == 0
            assert second_selected["tabIndices"][0] == -1
            page.keyboard.press("End")
            page.wait_for_function(
                "() => { const tabs = Array.from(document.querySelectorAll('#wsTabs [role=\"tab\"]')); return tabs.findIndex((t) => t.getAttribute('aria-selected') === 'true') === tabs.length - 1; }",
                timeout=5000,
            )
            end_state = page.evaluate("""() => {
                const tabs = Array.from(document.querySelectorAll('#wsTabs [role="tab"]'));
                return tabs.indexOf(document.activeElement) === tabs.length - 1;
            }""")
            assert end_state is True
            page.keyboard.press("Home")
            page.wait_for_function(
                "() => Array.from(document.querySelectorAll('#wsTabs [role=\"tab\"]')).findIndex((t) => t.getAttribute('aria-selected') === 'true') === 0",
                timeout=5000,
            )
            assert page.evaluate(
                "() => Array.from(document.querySelectorAll('#wsTabs [role=\"tab\"]')).indexOf(document.activeElement)"
            ) == 0

            # 4. Settings roving tablist + modal focus return
            page.locator("#settingsBtn").focus()
            page.keyboard.press("Enter")
            page.wait_for_selector('.modal.settings-modal .stabs [role="tab"]', timeout=10000)
            stabs_first = page.locator('.modal.settings-modal .stabs [role="tab"]').first
            stabs_first.focus()
            page.keyboard.press("ArrowRight")
            stab_state = page.evaluate("""() => {
                const tabs = Array.from(document.querySelectorAll('.modal.settings-modal .stabs [role="tab"]'));
                return {
                    activeIdx: tabs.indexOf(document.activeElement),
                    selectedIdx: tabs.findIndex((t) => t.getAttribute('aria-selected') === 'true'),
                };
            }""")
            assert stab_state == {"activeIdx": 1, "selectedIdx": 1}, stab_state
            page.keyboard.press("Escape")
            page.wait_for_selector(".modal.settings-modal", state="detached", timeout=5000)
            assert page.evaluate("() => document.activeElement?.id") == "settingsBtn"

            # 5. Command Palette focus return
            page.locator("#cmdPaletteBtn").focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#cmdPaletteInput", timeout=5000)
            page.keyboard.press("Escape")
            page.wait_for_selector("#cmdPaletteOverlay", state="detached", timeout=5000)
            page.wait_for_timeout(40)
            assert page.evaluate("() => document.activeElement?.id") == "cmdPaletteBtn"

            # 6. /btw overlay Escape + focus return
            page.locator("#btwBtn").focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#btwOverlay", timeout=5000)
            page.wait_for_function(
                "() => !!document.activeElement?.closest('#btwOverlay')",
                timeout=5000,
            )
            page.keyboard.press("Escape")
            page.wait_for_selector("#btwOverlay", state="detached", timeout=5000)
            assert page.evaluate("() => document.activeElement?.id") == "btwBtn"

            # 7. Help drawer Escape + focus return to #helpBtn
            page.locator("#helpBtn").focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#helpDrawer", timeout=5000)
            page.wait_for_function(
                "() => !!document.activeElement?.closest('#helpDrawer')",
                timeout=5000,
            )
            page.keyboard.press("Escape")
            page.wait_for_selector("#helpDrawer", state="detached", timeout=5000)
            assert page.evaluate("() => document.activeElement?.id") == "helpBtn"

            # 8. Dropdown menu item -> modal -> Escape returns focus to #projMenuBtn
            page.locator("#projMenuBtn").click()
            page.wait_for_selector(".dropdown .menuitem", timeout=5000)
            page.locator(".dropdown .menuitem", has_text="Memory").first.click()
            page.wait_for_selector(".overlay .modal", timeout=5000)
            page.keyboard.press("Escape")
            page.wait_for_selector(".overlay", state="detached", timeout=5000)
            assert page.evaluate("() => document.activeElement?.id") == "projMenuBtn"

            assert page_errors == [], page_errors
        finally:
            browser.close()


@requires_pw
def test_pw_profiles_grouping_sorting_reorder_and_pickers_consistency(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _seed_mixed_profiles(gui, tmp_path)
    base = f"http://127.0.0.1:{gui.port}/"
    page_errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 840})
            page = ctx.new_page()
            page.add_init_script("localStorage.setItem('pedacito_setup_shown','1');")
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000,
            )
            _dismiss_overlays(page)

            # 1. Open Settings -> Profiles: verify Local, Hosted, Image separation
            page.click("#settingsBtn")
            page.wait_for_selector('.modal.settings-modal .stabs', timeout=10000)
            # WP-9900B Slice 2B: Settings opens on Essential; the profiles tab
            # sits behind the Show Advanced Settings toggle.
            if page.locator('.modal.settings-modal .stabs [data-stab="profiles"]').count() == 0:
                page.click("#settingsShowAdvanced")
            page.wait_for_selector('.modal.settings-modal .stabs [data-stab="profiles"]', timeout=10000)
            page.click('.modal.settings-modal .stabs [data-stab="profiles"]')
            page.wait_for_selector('.pgroup[data-profile-group="local"]', timeout=5000)

            groups = page.evaluate("""() => {
                const namesOf = (grp) => Array.from(
                    document.querySelectorAll(`.pgroup[data-profile-group="${grp}"] .pitem`)
                ).map((el) => el.getAttribute('data-profile'));
                return {
                    local: namesOf('local'),
                    hosted: namesOf('hosted'),
                    image: namesOf('image'),
                };
            }""")
            assert groups["local"] == ["local_alpha", "local_beta"], groups
            assert groups["hosted"] == ["hosted_anthropic", "hosted_openai"], groups
            assert groups["image"] == ["img_sd"], groups

            # 2. Automatic sort on Local (calibration_score) leaves Hosted untouched
            with page.expect_response(
                lambda r: r.url.endswith("/api/settings/profiles/order")
            ) as resp_sort:
                page.select_option('.pgroup-sort[data-group="local"]', "calibration_score")
            assert resp_sort.value.status == 200
            page.wait_for_function(
                """() => {
                    const items = Array.from(document.querySelectorAll('.pgroup[data-profile-group="local"] .pitem'))
                        .map((el) => el.getAttribute('data-profile'));
                    return items[0] === 'local_beta' && items[1] === 'local_alpha';
                }""",
                timeout=5000,
            )

            # 3. Manual move up/down in Hosted group + persistence across reload
            with page.expect_response(
                lambda r: r.url.endswith("/api/settings/profiles/order")
            ) as resp_mv:
                page.locator(
                    '.pgroup[data-profile-group="hosted"] .pitem[data-profile="hosted_openai"] .pmove-up'
                ).click()
            assert resp_mv.value.status == 200
            page.wait_for_function(
                """() => {
                    const items = Array.from(document.querySelectorAll('.pgroup[data-profile-group="hosted"] .pitem'))
                        .map((el) => el.getAttribute('data-profile'));
                    return items[0] === 'hosted_openai' && items[1] === 'hosted_anthropic';
                }""",
                timeout=5000,
            )

            # 3b. Drag-and-drop reorder inside Local group
            with page.expect_response(
                lambda r: r.url.endswith("/api/settings/profiles/order")
            ) as resp_drag:
                page.drag_and_drop(
                    '.pgroup[data-profile-group="local"] .pitem[data-profile="local_alpha"]',
                    '.pgroup[data-profile-group="local"] .pitem[data-profile="local_beta"]',
                )
            assert resp_drag.value.status == 200
            page.wait_for_function(
                """() => {
                    const items = Array.from(document.querySelectorAll('.pgroup[data-profile-group="local"] .pitem'))
                        .map((el) => el.getAttribute('data-profile'));
                    return items[0] === 'local_alpha' && items[1] === 'local_beta';
                }""",
                timeout=5000,
            )

            # Move local_beta back up so subsequent picker checks verify local_beta first
            with page.expect_response(
                lambda r: r.url.endswith("/api/settings/profiles/order")
            ) as resp_mv_back:
                page.locator(
                    '.pgroup[data-profile-group="local"] .pitem[data-profile="local_beta"] .pmove-up'
                ).click()
            assert resp_mv_back.value.status == 200
            page.wait_for_function(
                """() => {
                    const items = Array.from(document.querySelectorAll('.pgroup[data-profile-group="local"] .pitem'))
                        .map((el) => el.getAttribute('data-profile'));
                    return items[0] === 'local_beta' && items[1] === 'local_alpha';
                }""",
                timeout=5000,
            )

            # Close Settings and verify Topbar, Benchmarks, Arena, and Architect
            # all share exact Local/Hosted grouping & ordering!
            page.keyboard.press("Escape")
            page.wait_for_selector(".modal.settings-modal", state="detached", timeout=5000)
            page.wait_for_timeout(150)

            def read_optgroups(sel_selector: str) -> dict[str, list[str]]:
                return page.evaluate("""(sel) => {
                    const el = document.querySelector(sel);
                    if (!el) return null;
                    const out = {};
                    el.querySelectorAll('optgroup').forEach((og) => {
                        out[og.label] = Array.from(og.querySelectorAll('option')).map((o) => o.value);
                    });
                    return out;
                }""", sel_selector)

            topbar_groups = read_optgroups("#profile")
            assert topbar_groups == {
                "Local": ["local_beta", "local_alpha"],
                "Hosted": ["hosted_openai", "hosted_anthropic"],
                "Image Generators": ["img_sd"],
            }, topbar_groups

            # Benchmarks picker
            page.click("#toolsMenuBtn")
            page.click("#benchBtn")
            page.wait_for_selector("#benchProfile optgroup", state="attached", timeout=5000)
            bench_groups = read_optgroups("#benchProfile")
            assert bench_groups == {
                "Local": ["local_beta", "local_alpha"],
                "Hosted": ["hosted_openai", "hosted_anthropic"],
            }, bench_groups
            page.keyboard.press("Escape")
            page.wait_for_selector("#benchProfile", state="detached", timeout=5000)

            # Arena pickers
            page.click("#toolsMenuBtn")
            page.click("#arenaBtn")
            page.wait_for_selector("#arenaA optgroup", state="attached", timeout=5000)
            arena_a = read_optgroups("#arenaA")
            arena_b = read_optgroups("#arenaB")
            assert arena_a == {
                "Local": ["local_beta", "local_alpha"],
                "Hosted": ["hosted_openai", "hosted_anthropic"],
            }, arena_a
            assert arena_b == arena_a
            page.keyboard.press("Escape")
            page.wait_for_selector("#arenaA", state="detached", timeout=5000)

            # Architect picker in Task Options
            page.click("#modePill")
            page.wait_for_selector("#modeMenu", timeout=5000)
            page.locator('#modeMenu [role="menuitemradio"]').nth(2).click()
            page.click("#optsBtn")
            page.wait_for_selector("#optsBox select", timeout=5000)
            arch_groups = page.evaluate("""() => {
                const sels = Array.from(document.querySelectorAll('#optsBox select'));
                const arch = sels.find((s) => Array.from(s.options).some((o) => o.textContent.includes('None (single-model runs)')));
                if (!arch) return null;
                const out = {};
                arch.querySelectorAll('optgroup').forEach((og) => {
                    out[og.label] = Array.from(og.querySelectorAll('option')).map((o) => o.value);
                });
                return out;
            }""")
            assert arch_groups == {
                "Local": ["local_beta", "local_alpha"],
                "Hosted": ["hosted_openai", "hosted_anthropic"],
            }, arch_groups
            page.keyboard.press("Escape")

            # 4. Reload persists ordering & concurrent CAS conflict triggers Reload banner
            page2 = ctx.new_page()
            page2.add_init_script("localStorage.setItem('pedacito_setup_shown','1');")
            page2.goto(base, wait_until="domcontentloaded", timeout=15000)
            page2.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000,
            )
            _dismiss_overlays(page2)

            for pg in (page, page2):
                pg.click("#settingsBtn")
                pg.wait_for_selector('.modal.settings-modal .stabs', timeout=10000)
                # The advanced toggle persists per page via sessionStorage;
                # only flip it on when the profiles tab is hidden.
                if pg.locator('.modal.settings-modal .stabs [data-stab="profiles"]').count() == 0:
                    pg.click("#settingsShowAdvanced")
                pg.wait_for_selector('.modal.settings-modal .stabs [data-stab="profiles"]', timeout=10000)
                pg.click('.modal.settings-modal .stabs [data-stab="profiles"]')
                pg.wait_for_selector('.pgroup[data-profile-group="local"]', timeout=5000)

            # Confirm reloaded page2 sees persisted Hosted order
            assert page2.evaluate("""() => Array.from(
                document.querySelectorAll('.pgroup[data-profile-group="hosted"] .pitem')
            ).map((el) => el.getAttribute('data-profile'))""") == [
                "hosted_openai", "hosted_anthropic"
            ]

            # page1 moves local_alpha up -> 200
            with page.expect_response(
                lambda r: r.url.endswith("/api/settings/profiles/order")
            ) as r1:
                page.locator(
                    '.pgroup[data-profile-group="local"] .pitem[data-profile="local_alpha"] .pmove-up'
                ).click()
            assert r1.value.status == 200

            # page2 has stale revision -> moves hosted_anthropic up -> 409 conflict banner!
            with page2.expect_response(
                lambda r: r.url.endswith("/api/settings/profiles/order")
            ) as r2:
                page2.locator(
                    '.pgroup[data-profile-group="hosted"] .pitem[data-profile="hosted_anthropic"] .pmove-up'
                ).click()
            assert r2.value.status == 409
            page2.wait_for_selector("#settingsConflictBanner", timeout=5000)
            page2.click("#settingsConflictReloadBtn")
            page2.wait_for_selector("#settingsConflictBanner", state="detached", timeout=5000)

            assert page_errors == [], page_errors
            ctx.close()
        finally:
            browser.close()
