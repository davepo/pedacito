"""WP-9200-C: Settings load resilience, structured TOML locking/CAS, honest
Exit/shutdown, destructive confirmation labels and 7-locale parity.

Real-boundary tests: real files on disk, real threads, the real GUI HTTP
server and real Chromium Playwright DOM.
"""
from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from pedacito.config import ConfigError  # noqa: E402
from pedacito.gui import settings_api, settings as gui_settings  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
LANGS = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)

NEW_LOCALE_KEYS = (
    "common.retry",
    "common.send",
    "common.restore",
    "gui.confirm_title",
    "gui.mode.auto-route.send",
    "gui.exit_failed_title",
    "gui.exit_failed",
    "gui.exit_failed_hint",
    "gui.settings_load_failed",
    "settings.load_failed",
    "settings.load_timeout",
    "settings.reset.title",
    "settings.reset.desc",
    "settings.reset.confirm",
    "settings.reset.confirm_ok",
    "settings.reset.done",
    "settings.reset.failed",
    "settings.reset.switch_user",
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _setup_config(gui) -> None:
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert st == 200 and body.get("ok") is True, body


def _run_concurrently(fns):
    barrier = threading.Barrier(len(fns))
    errors: list[BaseException] = []

    def run(fn):
        try:
            barrier.wait(timeout=10)
            fn()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(fn,), daemon=True)
               for fn in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive(), "concurrent mutator thread did not finish"
    assert errors == [], errors


def test_structured_toml_mutators_serialize_concurrent_read_modify_write(gui):
    _setup_config(gui)
    # Seed profiles for the rename phase.
    for i in range(4):
        settings_api.profile_action("user", "create", f"seed{i}", {
            "base_url": "http://127.0.0.1:1/v1", "model": f"m{i}",
        })

    changes = (
        {"timeout": 77.0},
        {"max_concurrency": 2},
        {"load_wait_seconds": 11},
        {"max_consecutive_failures": 5},
        {"max_prefill_seconds": 1.5},
        {"best_of": 3},
        {"fuzzy_match": False},
        {"step_reasoning_first": False},
    )
    _run_concurrently([
        (lambda ch=ch: settings_api.apply_changes("user", None, ch, []))
        for ch in changes
    ])
    text = gui.cfg_path.read_text(encoding="utf-8")
    for ch in changes:
        key, value = next(iter(ch.items()))
        assert re.search(rf"(?m)^{re.escape(key)}\s*=", text), (key, text)

    # profile_action: every concurrently created profile must survive.
    names = [f"c{i}" for i in range(5)]
    _run_concurrently([
        (lambda n=n: settings_api.profile_action("user", "create", n, {
            "base_url": "http://127.0.0.1:1/v1", "model": n,
        }))
        for n in names
    ])
    text = gui.cfg_path.read_text(encoding="utf-8")
    present = gui_settings.profile_names(text)
    assert all(n in present for n in names), (names, present)

    # rename_profile: concurrent renames from seeded profiles all persist.
    pairs = [(f"seed{i}", f"ren{i}") for i in range(4)]
    _run_concurrently([
        (lambda old=old, new=new: settings_api.rename_profile(
            "user", old, new))
        for old, new in pairs
    ])
    text = gui.cfg_path.read_text(encoding="utf-8")
    present = gui_settings.profile_names(text)
    for old, new in pairs:
        assert new in present and old not in present, (old, new, present)

    # save_theme interleaved with structured setting edits must not lose either.
    theme_names = ("nord", "slate", "nord", "slate")
    calls = []
    for idx, theme in enumerate(theme_names):
        calls.append(lambda th=theme: settings_api.save_theme(th))
        # distinct values are not needed; each apply must leave gui_theme intact
        calls.append(lambda v=100 + idx: settings_api.apply_changes(
            "user", None, {"max_output_tokens": v}, []))
    _run_concurrently(calls)
    text = gui.cfg_path.read_text(encoding="utf-8")
    assert re.search(r'(?m)^gui_theme\s*=\s*"(?:nord|slate)"', text), text
    assert re.search(r"(?m)^max_output_tokens\s*=", text), text


def test_structured_toml_mutators_reject_stale_revision(gui):
    _setup_config(gui)
    before = gui.cfg_path.read_bytes()
    rev = settings_api.file_info("user")["revision"]
    stale = "0" * 64

    calls = {
        "apply_changes": lambda: settings_api.apply_changes(
            "user", None, {"timeout": 99.0}, [], expected_revision=stale),
        "profile_action": lambda: settings_api.profile_action(
            "user", "create", "blocked", {
                "base_url": "http://x/v1", "model": "m"},
            expected_revision=stale),
        "rename_profile": lambda: settings_api.rename_profile(
            "user", "default", "blockedname", expected_revision=stale),
        "save_theme": lambda: settings_api.save_theme(
            "nord", expected_revision=stale),
    }
    for name, fn in calls.items():
        with pytest.raises((settings_api.RawConfigConflictError, ConfigError)) as ei:
            fn()
        assert isinstance(ei.value, settings_api.RawConfigConflictError), name
        assert ei.value.expected_revision == stale, name
        assert ei.value.current_revision == rev, name
        assert gui.cfg_path.read_bytes() == before, f"{name} touched disk"

    # A current revision is accepted and changes the on-disk revision token.
    rev1 = settings_api.file_info("user")["revision"]
    settings_api.apply_changes("user", None, {"timeout": 88.0}, [],
                               expected_revision=rev1)
    rev2 = settings_api.file_info("user")["revision"]
    assert rev2 != rev1
    settings_api.profile_action("user", "create", "okp", {
        "base_url": "http://x/v1", "model": "m"}, expected_revision=rev2)
    rev3 = settings_api.file_info("user")["revision"]
    assert rev3 != rev2
    settings_api.rename_profile("user", "okp", "okp2", expected_revision=rev3)
    rev4 = settings_api.file_info("user")["revision"]
    assert rev4 != rev3
    settings_api.save_theme("nord", expected_revision=rev4)
    assert settings_api.file_info("user")["revision"] != rev4


def test_shutdown_server_closes_windows_and_server_when_bus_close_fails(
        monkeypatch, caplog):
    from pedacito.gui import desktop, server

    events: list[str] = []

    class FailingBus:
        def close(self):
            events.append("bus_close")
            raise RuntimeError("bus close exploded")

    class FakeServer:
        def shutdown(self):
            events.append("server_shutdown")

    monkeypatch.setattr(server, "STATE", type("S", (), {
        "bus": FailingBus()})())
    monkeypatch.setattr(server, "DESKTOP_ACTIVE", True)
    monkeypatch.setattr(server.time, "sleep", lambda _s: None)
    monkeypatch.setattr(desktop, "close_windows",
                        lambda: (events.append("close_windows"), 1)[1])
    monkeypatch.setattr(server, "_SERVER", FakeServer())
    with caplog.at_level("ERROR"):
        server.shutdown_server()
    assert events == ["bus_close", "close_windows", "server_shutdown"]
    assert any("closing the GUI event bus failed" in rec.getMessage()
               and rec.exc_info for rec in caplog.records)


def test_new_settings_exit_locale_keys_parity_and_placeholders():
    en = json.loads((LOCALES / "en.json").read_text(encoding="utf-8"))
    for lang in LANGS:
        data = json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))
        assert set(data) == set(en), f"{lang}.json key mismatch"
        for key in NEW_LOCALE_KEYS:
            assert isinstance(data.get(key), str) and data[key].strip(), (
                lang, key)
        # New Spanish strings are actually translated, not copied English.
        if lang == "es":
            for key in ("common.retry", "common.send", "common.restore",
                        "gui.confirm_title", "gui.mode.auto-route.send",
                        "gui.exit_failed_title", "settings.load_failed",
                        "settings.reset.title"):
                assert data[key] != en[key], key
    for key in NEW_LOCALE_KEYS:
        ph = set(re.findall(r"\{([A-Za-z0-9_]+)\}", en[key]))
        for lang in LANGS[1:]:
            other = json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))
            assert set(re.findall(r"\{([A-Za-z0-9_]+)\}", other[key])) == ph, (
                lang, key)


@requires_pw
def test_playwright_settings_failure_retry_and_duplicate_open_guard(gui):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            seen = {"settings": 0}

            def handle_settings(route):
                seen["settings"] += 1
                if seen["settings"] == 1:
                    route.fulfill(
                        status=500, content_type="application/json",
                        body=json.dumps({
                            "ok": False,
                            "detail": "settings backend exploded",
                        }))
                else:
                    route.continue_()

            page.route(re.compile(r".*/api/settings$"), handle_settings)
            page.goto(url)
            page.wait_for_selector("#settingsBtn", timeout=10000)
            page.click("#settingsBtn")
            page.wait_for_selector("#settingsRetryBtn", timeout=10000)
            assert "settings backend exploded" in page.locator(
                "#settingsLoadError").inner_text()
            page.click("#settingsRetryBtn")
            page.wait_for_selector(".settings-modal .stabs", timeout=10000)

            # Calling openSettings while it is open must not stack overlays.
            count = page.evaluate(
                "() => { PDC.openSettings(); PDC.openSettings();"
                " return document.querySelectorAll('.settings-modal').length; }")
            assert count == 1
            page.wait_for_selector(".settings-modal .stabs", timeout=10000)
            assert page.locator(".settings-modal").count() == 1
            assert page.locator(".overlay .settings-modal").count() == 1
        finally:
            browser.close()


@requires_pw
def test_playwright_destructive_cancel_ignores_persona_packs(gui):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            for pack in ("the_captain", "the_maverick"):
                st, body = gui.post("/api/settings/set", {
                    "file": "user", "changes": {"persona_pack": pack},
                })
                assert st == 200 and body.get("ok") is True, body
                page.goto(url)
                page.wait_for_function(
                    "(pack) => window.PDC && PDC.S && PDC.S.status"
                    " && PDC.S.status.persona_pack === pack",
                    arg=pack, timeout=10000)
                page.wait_for_selector("#exitBtn", timeout=10000)
                page.click("#exitBtn")
                page.wait_for_selector(".overlay .modal-foot", timeout=10000)
                assert page.locator(".overlay .modal-head h3").inner_text() == (
                    "Please confirm")
                buttons = page.locator(
                    ".overlay .modal-foot button").all_inner_texts()
                assert buttons == ["Cancel", "Stop server"], (pack, buttons)
                assert "Stand down" not in buttons
                assert "Abort maneuver" not in buttons
                page.locator(
                    ".overlay .modal-foot button", has_text="Cancel").click()
                page.wait_for_selector(".overlay", state="detached",
                                       timeout=5000)
                assert page.locator("#exitBtn").count() == 1

            # noPersona bypasses persona labels on both buttons.
            st, body = gui.post("/api/settings/set", {
                "file": "user", "changes": {"persona_pack": "the_captain"},
            })
            assert st == 200 and body.get("ok") is True, body
            page.goto(url)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.status"
                " && PDC.S.status.persona_pack === 'the_captain'",
                timeout=10000)
            page.evaluate(
                "() => { window.__pdcConfirmResult = null;"
                " window.__pdcConfirmPromise = PDC.confirm('Proceed?',"
                " 'Confirm', { danger: true, noPersona: true });"
                " window.__pdcConfirmPromise.then("
                " v => { window.__pdcConfirmResult = v; }); }")
            page.wait_for_selector(".overlay .modal-foot", timeout=5000)
            assert page.locator(
                ".overlay .modal-foot button").all_inner_texts() == [
                    "Cancel", "Confirm"]
            page.locator(
                ".overlay .modal-foot button", has_text="Cancel").click()
            page.wait_for_function(
                "() => window.__pdcConfirmResult === false", timeout=5000)
        finally:
            browser.close()


@requires_pw
def test_playwright_failed_shutdown_shows_retry_not_stopped(gui):
    from playwright.sync_api import sync_playwright

    _setup_config(gui)
    url = f"http://127.0.0.1:{gui.port}/"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            for mode, expected in (
                ("http500", "shutdown refused"),
                ("network", "Could not reach the server."),
            ):
                seen = {"shutdown": 0}

                def handle_shutdown(route, *args, mode=mode, seen=seen):
                    seen["shutdown"] += 1
                    if seen["shutdown"] == 1:
                        if mode == "http500":
                            route.fulfill(
                                status=500, content_type="application/json",
                                body=json.dumps({
                                    "ok": False, "detail": "shutdown refused"}))
                        else:
                            route.abort("failed")
                    else:
                        route.fulfill(
                            status=200, content_type="application/json",
                            body=json.dumps({"ok": True}))

                page.route(re.compile(r".*/api/shutdown$"), handle_shutdown)
                page.goto(url)
                page.wait_for_selector("#exitBtn", timeout=10000)
                page.click("#exitBtn")
                page.wait_for_selector(".overlay .modal-foot", timeout=10000)
                page.locator(
                    ".overlay .modal-foot button",
                    has_text="Stop server").click()
                page.wait_for_selector("#exitError", timeout=10000)
                assert seen["shutdown"] == 1, seen
                assert expected in page.locator("#exitError").inner_text()
                body_text = page.locator("body").inner_text()
                assert "pedacito gui has stopped" not in body_text
                retry = page.locator(
                    ".overlay .modal-foot button", has_text="Retry")
                assert retry.count() == 1
                retry.click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('pedacito gui has stopped')",
                    timeout=10000)
                page.unroute(re.compile(r".*/api/shutdown$"))
        finally:
            browser.close()
