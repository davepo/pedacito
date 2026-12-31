"""R03-096-policy: GUI model-policy preview/save/cancel/reload surface.

Covers the dedicated Settings panel (all six modes, preview/save/cancel/reload,
uncertainty/stale recommendation/override/revoke, keyboard/focus and narrow
layout) plus the read-only backend draft preview endpoint. All offline: no
inference, no calibration, no paid probes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from pedacito import model_policy as mp  # noqa: E402
from pedacito.config import Config  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed")


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _cfg(tmp_path, **kw):
    cfg = Config()
    cfg.base_url = "https://api.acme.test/v1"
    cfg.model = "cheap"
    cfg.provider = "acme"
    cfg.active_profile = "cheap"
    cfg.log_events = False
    cfg._model_policy_store = mp.CapabilityStore(tmp_path / "cap.json")
    cfg.profiles = {
        "cheap": {
            "base_url": "https://api.acme.test/v1", "model": "cheap",
            "provider": "acme", "price_input_per_mtok": 0.1,
            "price_output_per_mtok": 0.2,
        },
        "good": {
            "base_url": "https://api.acme.test/v1", "model": "good",
            "provider": "acme", "price_input_per_mtok": 5.0,
            "price_output_per_mtok": 15.0,
        },
        "local": {
            "base_url": "http://127.0.0.1:1234/v1", "model": "local-7b",
            "provider": "local",
        },
    }
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# --------------------------------------------------------------- static entry


def test_policy_view_is_a_real_module_wired_into_settings_and_sw():
    settings_js = (STATIC / "settings.js").read_text(encoding="utf-8")
    policy_js = (STATIC / "views" / "settings_policy.js").read_text(
        encoding="utf-8")
    sw_js = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert "settings_policy.js" in settings_js
    assert "policyPanel" in settings_js and "resetPolicy" in settings_js
    assert "/views/settings_policy.js" in sw_js
    for needle in (
        "/api/settings/policy", "/api/settings/policy/preview",
        "model_policy_mode", "model_policy_pin", "model_policy_override",
        "model_policy_rules", "hybrid_consent", "hybrid_consent_revoked",
        "policyPreviewPanel", "policyPreviewBtn", "policySaveBtn",
        "policyCancelBtn", "policyReloadBtn", "policyRevokeBtn",
        "policyMode-", "'economy'", "'balanced'", "'performance'",
        "'fixed_model'", "'hybrid'", "'custom'",
        "Cost uncertainty", "Stale recommendation", "Manual override",
        "Hybrid consent & revoke destination", "Model policy preview",
    ):
        assert needle in policy_js, needle
    assert "innerHTML" not in policy_js
    assert "window.PDC" not in policy_js


# ------------------------------------------------------------- backend routes


def test_policy_preview_is_read_only_and_returns_six_modes(tmp_path,
                                                            monkeypatch):
    from pedacito.gui import settings_api
    from pedacito.gui.routes import settings as route
    cfg = _cfg(tmp_path, model_policy_mode="fixed_model")
    monkeypatch.setattr(route.STATE, "cfg", cfg)
    calls = []
    monkeypatch.setattr(settings_api, "apply_changes",
                        lambda *a, **k: calls.append((a, k)) or {})

    status, body = route._settings_policy_get(None)
    assert status == 200 and body["ok"] is True
    assert body["policy_modes"] == list(mp.POLICY_MODES)
    assert set(body["modes"]) == set(mp.POLICY_MODES)
    assert len(body["modes"]) == 6
    assert body["resolved"]["allowed"] is False
    assert "fixed_model_requires_pin" in body["resolved"]["decision"]["reasons"]

    # Preview Economy without persisting: no apply_changes, cfg untouched.
    status, preview = route._settings_policy_preview(
        None, {"model_policy_mode": "economy"})
    assert status == 200 and preview["ok"] and preview["preview"] is True
    assert preview["mode"] == "economy"
    assert cfg.model_policy_mode == "fixed_model"
    assert calls == []

    # Fixed model without a pin must say so and never fall back.
    status, preview = route._settings_policy_preview(
        None, {"model_policy_mode": "fixed_model"})
    assert status == 200 and preview["resolved"]["allowed"] is False
    reasons = preview["resolved"]["decision"]["reasons"]
    assert "fixed_model_requires_pin" in reasons
    assert "requires an explicit model+endpoint pin" in (
        preview["resolved"]["decision"]["explanation"].lower())

    # With a pin, fixed model resolves exactly to the pinned route.
    status, preview = route._settings_policy_preview(
        None, {"model_policy_mode": "fixed_model",
               "model_policy_pin": "local"})
    assert status == 200 and preview["resolved"]["allowed"] is True
    assert preview["resolved"]["route"]["model"] == "local-7b"
    assert "fixed_model_pinned" in preview["resolved"]["decision"]["reasons"]

    # Manual override wins over mode ranking but stays explicit.
    status, preview = route._settings_policy_preview(
        None, {"model_policy_mode": "economy",
               "model_policy_override": "good"})
    assert status == 200 and preview["resolved"]["allowed"] is True
    assert preview["resolved"]["route"]["model"] == "good"
    assert "manual_override" in preview["resolved"]["decision"]["reasons"]

    # Custom without rules is refused; invalid payload is a 400, no write.
    status, preview = route._settings_policy_preview(
        None, {"model_policy_mode": "custom", "model_policy_rules": []})
    assert status == 200 and preview["resolved"]["allowed"] is False
    assert "no_custom_rules" in preview["resolved"]["decision"]["reasons"]
    status, bad = route._settings_policy_preview(
        None, {"model_policy_mode": "not-a-mode"})
    assert status == 400 and bad["ok"] is False
    assert calls == []


def test_policy_uncertainty_and_stale_recommendation_payload(tmp_path,
                                                              monkeypatch):
    from pedacito.gui.routes import settings as route
    endpoint = "https://api.invalid.example/v1"
    store = mp.CapabilityStore(tmp_path / "cap.json")
    store.apply_documented(endpoint, "hosted-model", "catalog", {
        "price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0,
    }, price_version="p1")
    cfg = Config()
    cfg.base_url = endpoint
    cfg.model = "hosted-model"
    cfg.provider = "acme"
    cfg.active_profile = "hosted"
    cfg.log_events = False
    cfg.auto_route_allow_hosted = True
    cfg.model_policy_mode = "economy"
    cfg._model_policy_store = store
    cfg.profiles = {"hosted": {
        "base_url": endpoint, "model": "hosted-model", "provider": "acme",
        "tier": "hosted",
    }}
    monkeypatch.setattr(route.STATE, "cfg", cfg)

    # Fresh documented card: no stale recommendation, deterministic rec.
    status, body = route._settings_policy_get(None)
    assert status == 200 and body["ok"] is True
    assert body["resolved"]["allowed"] is True
    assert body["resolved"]["stale_cards"] == []
    assert body["recommendation"]["stale"] is False
    assert body["recommendation"]["settings"]

    # Price change invalidates the card: stale recommendation and withheld
    # settings; cost uncertainty is surfaced instead of guessing.
    store.on_price_change(endpoint, "hosted-model", "p2")
    status, body = route._settings_policy_get(None)
    assert status == 200 and body["ok"] is True
    assert any("price_version_changed" in s
               for s in body["resolved"]["stale_cards"])
    assert body["recommendation"]["stale"] is True
    assert body["recommendation"]["settings"] == {}
    assert "price unknown" in " ".join(
        body["resolved"]["decision"]["uncertainty"]).lower()

    # Model version change also invalidates a recommendation.
    cfg2 = _cfg(tmp_path, model_policy_mode="economy")
    monkeypatch.setattr(route.STATE, "cfg", cfg2)
    store2 = cfg2._model_policy_store
    store2.apply_documented("https://api.acme.test/v1", "cheap", "catalog", {
        "latency_p50_s": 3.0, "tool_reliability": 0.9,
    }, model_version="mv1")
    store2.on_model_version_change(
        "https://api.acme.test/v1", "cheap", "mv2")
    status, body = route._settings_policy_get(None)
    assert status == 200
    assert any("model_version_changed" in s
               for s in body["resolved"]["stale_cards"])


def test_policy_post_persists_revoke_and_returns_user_revision(
        tmp_path, monkeypatch):
    from pedacito.gui import settings_api
    from pedacito.gui.routes import settings as route
    cfg = _cfg(tmp_path, model_policy_mode="hybrid")
    monkeypatch.setattr(route.STATE, "cfg", cfg)
    calls = []

    def fake_apply(which, profile, changes, removes, *args, **kwargs):
        calls.append((which, profile, dict(changes), list(removes), kwargs))
        return {"user": {"revision": "rev-after-revoke"}}

    monkeypatch.setattr(settings_api, "apply_changes", fake_apply)
    status, body = route._settings_policy_post(None, {
        "hybrid_consent": True,
        "hybrid_consent_provider": "local",
        "hybrid_consent_revoked": True,
        "expected_revision": "rev-before",
    })
    assert status == 200 and body["ok"] is True
    assert body["user_revision"] == "rev-after-revoke"
    assert calls and calls[0][2]["hybrid_consent_revoked"] is True
    assert calls[0][2]["hybrid_consent_provider"] == "local"
    assert calls[0][4].get("expected_revision") == "rev-before"
    assert cfg.hybrid_consent_revoked is True
    assert cfg.hybrid_consent_provider == "local"


# ------------------------------------------------------------------ GUI flow


def _setup_gui_config(gui):
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1/v1",
        "model": "test-model",
        "vram_gb": "8",
    })
    assert st == 200 and body.get("ok") is True, body
    st, body = gui.post("/api/settings/profile", {
        "file": "user", "action": "create", "name": "hosted",
        "values": {
            "base_url": "https://api.invalid.example/v1",
            "model": "hosted-model", "tier": "hosted",
        },
    })
    assert st == 200 and body.get("ok") is True, body


@requires_pw
def test_gui_policy_preview_six_modes_save_cancel_reload_revoke_and_narrow(
        gui):
    from playwright.sync_api import sync_playwright
    _setup_gui_config(gui)
    base = f"http://127.0.0.1:{gui.port}/"
    modes = ["economy", "balanced", "performance", "fixed_model",
             "hybrid", "custom"]
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.add_init_script(
                "localStorage.setItem('pedacito_setup_shown','1');")
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            for _ in range(3):
                if page.locator(".overlay").count() == 0:
                    break
                page.keyboard.press("Escape")
                page.wait_for_timeout(60)
            page.click("#settingsBtn")
            page.wait_for_selector(".modal.settings-modal .stabs",
                                   timeout=10000)
            # WP-9900B Slice 2B: the policy preview panel lives in the
            # discovery tab, behind the Show Advanced Settings toggle now.
            page.click("#settingsShowAdvanced")
            page.wait_for_selector("#policyPreviewPanel", timeout=10000)
            page.wait_for_function(
                "() => !!document.querySelector('#policyPreviewBtn')",
                timeout=10000)
            panel = page.locator("#policyPreviewPanel")
            text = panel.inner_text()
            for label in (
                "Economy", "Balanced", "Performance", "Fixed model",
                "Hybrid", "Custom", "cost uncertainty",
                "stale recommendation", "manual override",
                "revoke destination", "policy preview", "preview",
            ):
                assert label.lower() in text.lower(), (label, text[:800])
            for btn in ("#policyPreviewBtn", "#policySaveBtn",
                        "#policyCancelBtn", "#policyReloadBtn",
                        "#policyRevokeBtn"):
                assert page.locator(btn).count() == 1, btn
            assert page.locator("#policyPreviewJumpBtn").get_attribute(
                "data-setting") == "model_policy_mode"

            # Keyboard: radio group arrow changes the draft mode and saves
            # remain blocked; viewport narrow layout is checked at the end.
            page.check("#policyMode-balanced")
            page.focus("#policyMode-balanced")
            page.keyboard.press("ArrowRight")
            assert page.is_checked("#policyMode-performance")
            assert "Unsaved changes" in page.locator("#policyStatus").inner_text()

            # Preview every one of the six modes without saving anything.
            for mode in modes:
                page.check(f"#policyMode-{mode}")
                with page.expect_response(
                        lambda r: r.url.endswith(
                            "/api/settings/policy/preview")) as resp:
                    page.click("#policyPreviewBtn")
                assert resp.value.status == 200
                body = resp.value.json()
                assert body.get("ok") is True and body.get("preview") is True
                assert body.get("mode") == mode, body
                assert panel.inner_text().lower().find(
                    "mode preview:") >= 0
                if mode == "fixed_model":
                    assert "fixed_model_requires_pin" in panel.inner_text()
                    assert "no silent fallback" in panel.inner_text().lower()
                    page.fill("#policyPin", "test-model")
                    with page.expect_response(
                            lambda r: r.url.endswith(
                                "/api/settings/policy/preview")) as resp2:
                        page.click("#policyPreviewBtn")
                    assert resp2.value.status == 200
                    assert "fixed_model_pinned" in panel.inner_text()
                if mode == "custom":
                    page.fill("#policyRules", json.dumps([
                        {"when": {"min_cumulative_spend_usd": 0},
                         "profile": "test-model", "name": "always"},
                    ]))
                    with page.expect_response(
                            lambda r: r.url.endswith(
                                "/api/settings/policy/preview")) as resp3:
                        page.click("#policyPreviewBtn")
                    assert resp3.value.status == 200
                    assert resp3.value.json()["resolved"]["allowed"] is True

            # Preview never persisted any draft mode.
            assert gui.get("/api/settings/policy")[1]["mode"] == ""

            # Cancel discards the draft and restores saved fields.
            page.click("#policyCancelBtn")
            page.wait_for_function(
                "() => (document.getElementById('policyStatus')?.textContent || '').includes('discarded')",
                timeout=5000)
            assert page.evaluate(
                "() => document.querySelectorAll('#policyPreviewPanel input[name=policyMode]:checked').length"
            ) == 0
            assert page.input_value("#policyPin") == ""
            assert page.input_value("#policyOverride") == ""
            assert page.input_value("#policyRules").strip() == "[]"

            # Save a mode + manual override; verify persistence and CAS update.
            page.check("#policyMode-performance")
            page.fill("#policyOverride", "test-model")
            with page.expect_response(
                    lambda r: r.url.endswith("/api/settings/policy")) as saved:
                page.click("#policySaveBtn")
            assert saved.value.status == 200
            assert saved.value.json().get("ok") is True
            page.wait_for_function(
                "() => (document.getElementById('policyStatus')?.textContent || '').includes('saved')",
                timeout=5000)
            got = gui.get("/api/settings/policy")[1]
            assert got["mode"] == "performance"
            assert got["override"] == "test-model"
            assert got["resolved"]["allowed"] is True
            assert "manual_override" in got["resolved"]["decision"]["reasons"]
            cfg_text = gui.cfg_path.read_text(encoding="utf-8")
            assert 'model_policy_mode = "performance"' in cfg_text
            assert 'model_policy_override = "test-model"' in cfg_text
            assert "Manual override retained" in panel.inner_text()

            # External change + Reload policy picks up hybrid state.
            st, _ = gui.post("/api/settings/policy", {
                "model_policy_mode": "hybrid",
                "hybrid_consent": True,
                "hybrid_consent_provider": "local",
                "hybrid_consent_revoked": False,
            })
            assert st == 200
            with page.expect_response(
                    lambda r: r.url.endswith("/api/settings/policy")) as reloaded:
                page.click("#policyReloadBtn")
            assert reloaded.value.status == 200
            page.wait_for_function(
                "() => { const el = document.getElementById('policyMode-hybrid');"
                " return el && el.checked; }",
                timeout=5000)
            assert page.input_value("#policyHybridProvider") == "local"
            assert page.is_checked("#policyHybridConsent")
            assert not page.is_checked("#policyHybridRevoked")

            # Revoke destination persists immediately and blocks hosted rescue.
            with page.expect_response(
                    lambda r: r.url.endswith("/api/settings/policy")) as revoked:
                page.click("#policyRevokeBtn")
            assert revoked.value.status == 200
            body = revoked.value.json()
            assert body["hybrid_consent_revoked"] is True
            assert body["hybrid_consent_provider"] == "local"
            assert body["hybrid_consent_status"] == "revoked"
            page.wait_for_function(
                "() => !!document.querySelector('#policyHybridRevoked')?.checked",
                timeout=5000)
            got = gui.get("/api/settings/policy")[1]
            assert got["hybrid_consent_revoked"] is True
            assert got["hybrid_consent_provider"] == "local"
            assert "revoked" in panel.inner_text().lower()

            # Stale recommendation + uncertainty from a real invalidated card.
            from pedacito.gui import core
            cfg = core.STATE.cfg or core.STATE.global_config()
            store = mp.CapabilityStore(gui.tmp / "cap_store.json")
            cfg._model_policy_store = store
            with core.STATE.lock:
                core.STATE.cfg = cfg
            endpoint = cfg.profiles["test-model"]["base_url"]
            model = cfg.profiles["test-model"]["model"]
            store.apply_documented(endpoint, model, "catalog", {
                "price_input_per_mtok": 1.0,
                "price_output_per_mtok": 2.0,
            }, price_version="p1")
            store.on_price_change(endpoint, model, "p2")
            st, _ = gui.post("/api/settings/policy", {
                "model_policy_mode": "economy",
            })
            assert st == 200
            with page.expect_response(
                    lambda r: r.url.endswith("/api/settings/policy")):
                page.click("#policyReloadBtn")
            page.wait_for_function(
                "() => (document.getElementById('policyPreviewPanel')?.innerText || '').includes('Stale recommendation:')",
                timeout=5000)
            text = panel.inner_text()
            assert "cost uncertainty" in text.lower()
            assert "stale recommendation" in text.lower()
            assert "price_version_changed" in text or "invalidated" in text

            # Keyboard activation of Preview and Escape/focus restoration.
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame("
                "() => requestAnimationFrame(r)))")
            page.focus("#policyPreviewBtn")
            with page.expect_response(
                    lambda r: r.url.endswith("/api/settings/policy/preview")):
                page.keyboard.press("Enter")
            page.keyboard.press("Escape")
            page.wait_for_selector(".modal.settings-modal", state="detached",
                                   timeout=5000)
            assert page.evaluate(
                "() => document.activeElement && document.activeElement.id"
            ) == "settingsBtn"

            # Dedicated narrow layout: no horizontal overflow in the panel.
            page.set_viewport_size({"width": 375, "height": 812})
            page.click("#settingsBtn")
            page.wait_for_selector(".modal.settings-modal .stabs",
                                   timeout=10000)
            # The reopened modal remembers the advanced toggle (sessionStorage)
            # but lands on the Essential tab; the policy panel lives in
            # discovery.
            page.locator(".modal.settings-modal .stabs [data-stab='discovery']") \
                .click()
            page.wait_for_selector("#policyPreviewPanel", timeout=10000)
            page.wait_for_selector("#policyPreviewBtn", timeout=10000)
            metrics = page.evaluate("""() => {
              const panel = document.querySelector('#policyPreviewPanel');
              const body = document.querySelector('.modal.settings-modal .modal-body');
              const br = body ? body.getBoundingClientRect() : null;
              const bad = [];
              if (body) body.querySelectorAll('*').forEach((el) => {
                const r = el.getBoundingClientRect();
                if (br && r.width > 0 && r.right > br.right + 1) {
                  bad.push({tag: el.tagName, id: el.id,
                            cls: String(el.className || ''),
                            right: Math.round(r.right)});
                }
              });
              const overflow = [];
              if (panel) panel.querySelectorAll('*').forEach((el) => {
                if (el.scrollWidth > el.clientWidth + 1 && el.clientWidth > 0) {
                  overflow.push({tag: el.tagName, id: el.id, cls: String(el.className || ''),
                    sw: el.scrollWidth, cw: el.clientWidth});
                }
              });
              return {
                panelSW: panel ? panel.scrollWidth : -1,
                panelCW: panel ? panel.clientWidth : -1,
                docSW: document.documentElement.scrollWidth,
                vw: window.innerWidth,
                bad: bad.slice(0, 10),
                overflow: overflow.slice(0, 10),
                actionsVisible: Array.from(document.querySelectorAll(
                  '#policyPreviewBtn,#policySaveBtn,#policyCancelBtn,#policyReloadBtn,#policyRevokeBtn'
                )).every((b) => {
                  const r = b.getBoundingClientRect();
                  return r.width > 0 && r.left >= 0 && r.right <= window.innerWidth + 1;
                }),
              };
            }""")
            assert metrics["panelSW"] <= metrics["panelCW"] + 1, metrics
            assert metrics["docSW"] <= metrics["vw"] + 1, metrics
            assert metrics["bad"] == [], metrics
            assert metrics["actionsVisible"] is True, metrics
            assert errors == []
        finally:
            browser.close()
