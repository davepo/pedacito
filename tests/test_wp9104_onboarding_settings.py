"""WP-9104 (Task 4A): First-Run Onboarding, Settings Integrity, Raw TOML Concurrency,
Masked Key Rotate, In-Place Settings Reload & Real Chromium Playwright E2E.
"""
from __future__ import annotations

import json
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, settings as gui_settings, settings_api  # noqa: E402
from pedacito.llm import LLMError  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
SETTINGS_JS = STATIC / "settings.js"
PROVIDERS_JS = STATIC / "views" / "settings_providers.js"
SECURITY_JS = STATIC / "views" / "security.js"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _install_fake_keyring(monkeypatch, initial=None):
    store = dict(initial or {})

    class PasswordDeleteError(Exception):
        pass

    fake = SimpleNamespace(
        errors=SimpleNamespace(PasswordDeleteError=PasswordDeleteError),
        get_password=lambda svc, acc: store.get((svc, acc)),
        set_password=lambda svc, acc, val: store.__setitem__((svc, acc), val),
        delete_password=lambda svc, acc: (
            store.pop((svc, acc)) if (svc, acc) in store
            else (_ for _ in ()).throw(PasswordDeleteError("missing"))),
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)
    from pedacito import secrets_store
    with secrets_store._cache_lock:
        secrets_store._cache.clear()
    return store


def _fake_hosted_server():
    """Fake hosted API server: `sk-good` passes /v1/models and /v1/chat/completions."""
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            auth = (self.headers.get("Authorization") or "") + "|" + (
                self.headers.get("x-api-key") or "")
            seen.append({"method": "GET", "path": self.path, "auth": auth})
            if "sk-good" in auth:
                body = json.dumps({"data": [
                    {"id": "openai/gpt-5.4"},
                    {"id": "gpt-4o-mini"},
                ]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b'{"error":{"message":"invalid api key"}}'
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length) if length else b""
            auth = (self.headers.get("Authorization") or "") + "|" + (
                self.headers.get("x-api-key") or "")
            seen.append({"method": "POST", "path": self.path, "auth": auth})
            if "sk-good" in auth:
                body = json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": "ok"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(401)
                self.end_headers()

        def log_message(self, *a):
            pass

    srv = LocalHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def _open_page(browser, base: str, errors: list[str]):
    page = browser.new_page(viewport={"width": 1400, "height": 900})
    page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
    page.on(
        "console",
        lambda msg: errors.append(f"console: {msg.text}")
        if msg.type == "error"
        else None,
    )
    page.goto(base, wait_until="domcontentloaded", timeout=15000)
    page.wait_for_selector("#sendBtn", state="visible", timeout=15000)
    # settings.js is lazy-loaded by app.js; wait for the runtime settings API
    # before tests invoke PDC.openSettings under xdist load.
    page.wait_for_function(
        "() => window.PDC && typeof window.PDC.openSettings === 'function'",
        timeout=15000,
    )
    return page


# --------------------------------------------------------------------------- #
# Static ES-module & code contracts                                           #
# --------------------------------------------------------------------------- #

def test_static_es_module_and_security_contracts():
    sjs = SETTINGS_JS.read_text(encoding="utf-8")
    pjs = PROVIDERS_JS.read_text(encoding="utf-8")
    secjs = SECURITY_JS.read_text(encoding="utf-8")

    # Goal 2: hcVisible imported in settings.js & exported by settings_providers.js
    assert "hcVisible" in sjs.split("from './views/settings_providers.js'")[0]
    assert "hcVisible" in pjs.split("export {")[1]

    # Goal 3: credRotate must never call PDC.prompt(..., true) and must use password input
    rotate_block = pjs[pjs.index("function credRotate"):pjs.index("function credentialsTab")]
    assert "PDC.prompt(" not in rotate_block
    assert "promptSecret(" in rotate_block
    assert "type: 'password'" in pjs[pjs.index("function promptSecret"):pjs.index("function credRotate")]

    # Goal 5e: security.js lines 108, 114 fixed with ${...}
    assert "key={kind" not in secjs
    assert "key={'grant:'" not in secjs
    assert "key=${kind + ':' + value}" in secjs
    assert "key=${'grant:' + g.category + ':' + g.key}" in secjs

    # Goal 5d: busy-flagged actions have .catch() / .finally() error recovery
    for fn_name in ("whzTest", "whzCreate", "hcProbe", "doScan", "doImport", "autotuneTab"):
        idx = pjs.index(f"function {fn_name}")
        nxt = pjs.find("\nfunction ", idx + 1)
        chunk = pjs[idx:nxt if nxt != -1 else len(pjs)]
        assert ".catch(" in chunk, fn_name
    hc_imp = sjs[sjs.index("function hcImport"):sjs.index("function hcRenderRows")]
    assert ".catch(" in hc_imp and ".finally(" in hc_imp

    # Goal 5c: dirty edit guard in settings.js
    assert "hasDirtyEdits" in sjs
    sync_fn = sjs[sjs.index("PDC.syncSettingsFromState"):sjs.index("function refreshSettingsSnapshot")]
    assert "hasDirtyEdits()" in sync_fn

    # Goal 4: routes/settings.py never spawns a "project" job on save
    routes_src = (ROOT / "pedacito" / "gui" / "routes" / "settings.py").read_text(encoding="utf-8")
    reload_block = routes_src[routes_src.index("def _reload_after_settings"):routes_src.index("def _settings_write")]
    assert "jobs.spawn" not in reload_block
    assert "reload_config_in_place" in reload_block


# --------------------------------------------------------------------------- #
# Backend unit / API tests                                                    #
# --------------------------------------------------------------------------- #

def test_setup_hosted_atomic_n2_invalid_key_rollback_and_retry(gui, monkeypatch):
    kr_store = _install_fake_keyring(monkeypatch)
    srv, seen = _fake_hosted_server()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        # First attempt with invalid key + verify=True must fail and leave ZERO state
        st, body = gui.post("/api/settings/setup-hosted", {
            "preset_id": "custom",
            "base_url": base,
            "model": "gpt-4o-mini",
            "api_key": "sk-bad",
            "credential_id": "custom:first_run",
            "verify": True,
        })
        assert st == 400 and body["ok"] is False
        assert not gui.cfg_path.exists()
        assert kr_store == {}

        # Even if write_config fails after storing keyring secret, rollback removes keyring entry
        with monkeypatch.context() as mp:
            mp.setattr(
                settings_api, "write_config",
                lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")),
            )
            with pytest.raises(OSError, match="disk full"):
                settings_api.create_hosted_config(
                    base, "gpt-4o-mini", "openai",
                    api_key="sk-good", preset_id="custom",
                    credential_id="custom:first_run", verify=True,
                )
        assert not gui.cfg_path.exists()
        assert kr_store == {}

        # Retry with corrected key succeeds atomically
        st, body = gui.post("/api/settings/setup-hosted", {
            "preset_id": "custom",
            "base_url": base,
            "model": "gpt-4o-mini",
            "api_key": "sk-good",
            "credential_id": "custom:first_run",
            "verify": True,
        })
        assert st == 200 and body["ok"] is True, body
        assert gui.cfg_path.exists()
        parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
        assert parsed["default_profile"] == "gpt-4o-mini"
        assert parsed["profiles"]["gpt-4o-mini"]["api_key_ref"] == "custom:first_run"
        assert "vram_gb" not in parsed["profiles"]["gpt-4o-mini"]
        assert "sk-good" not in gui.cfg_path.read_text(encoding="utf-8")
        assert kr_store[("pedacito", "credential:custom:first_run")] == "sk-good"
        assert any(s["method"] == "GET" for s in seen)
    finally:
        srv.shutdown()
        srv.server_close()


def test_inplace_settings_reload_preserves_review_plan_and_project_overrides_w092(
        gui, tmp_path, monkeypatch):
    # Setup initial user config
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "qwen3-8b",
        "vram_gb": "8",
    })
    assert st == 200 and body["ok"]

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("print(1)\n", encoding="utf-8")
    plan_file = proj / "PLAN.md"
    plan_file.write_text("# Plan\n", encoding="utf-8")

    # Open project
    jobs.open_project(str(proj), "", announce=False)
    sentinel_review = core.STATE.stage_review({
        "task": "demo", "diffs": [], "writer": lambda *a, **kw: None,
    })
    with core.STATE.lock:
        core.STATE.plan_path = plan_file
        old_client = core.STATE.client

    spawn_calls = []
    monkeypatch.setattr(
        jobs, "spawn",
        lambda *a, **kw: spawn_calls.append(a) or None,
    )
    refresh_calls = []
    monkeypatch.setattr(
        jobs.cli_mod, "_refresh",
        lambda *a, **kw: refresh_calls.append(a),
    )

    # External project config change (W092)
    proj_cfg = proj / ".pedacito.toml"
    proj_cfg.write_text("max_steps = 42\ntemperature = 0.7\n", encoding="utf-8")

    # Edit global user setting (non-endpoint/model/key)
    st, body = gui.post("/api/settings/set", {
        "file": "user",
        "changes": {"auto_verify": "pytest -q"},
    })
    assert st == 200 and body["ok"] is True
    assert body["reloaded"] is True
    assert spawn_calls == []
    assert refresh_calls == []
    assert core.STATE.review is sentinel_review
    assert core.STATE.plan_path == plan_file
    assert core.STATE.client is old_client  # not swapped when endpoint/model/key unchanged
    assert core.STATE.cfg.auto_verify == "pytest -q"
    # W092: external project config preserved on disk and loaded into STATE.cfg
    assert "max_steps = 42" in proj_cfg.read_text(encoding="utf-8")
    assert core.STATE.cfg.max_steps == 42
    assert core.STATE.cfg.temperature == 0.7

    # Edit model -> client IS swapped, review & plan_path STILL preserved
    st, body = gui.post("/api/settings/set", {
        "file": "user",
        "profile": "qwen3-8b",
        "changes": {"model": "qwen3-14b"},
    })
    assert st == 200 and body["ok"] is True
    assert spawn_calls == []
    assert core.STATE.client is not old_client
    assert core.STATE.cfg.model == "qwen3-14b"
    assert core.STATE.review is sentinel_review
    assert core.STATE.plan_path == plan_file


def test_check_model_sets_model_ok_false_and_error_on_llm_error(gui, tmp_path):
    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "qwen3-8b",
        "vram_gb": "8",
    })
    assert st == 200
    proj = tmp_path / "proj"
    proj.mkdir()

    class FailingClient:
        def __init__(self, cfg):
            self.cfg = cfg
            self.cancel_event = None

        def check(self, warn=False):
            raise LLMError("connection refused by 127.0.0.1:1234")

        def warmup(self):
            raise AssertionError("should not reach warmup")

    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = Config(base_url="http://127.0.0.1:1234/v1", model="qwen3-8b")
        core.STATE.client = FailingClient(core.STATE.cfg)
        core.STATE.model_ok = True
        core.STATE.model_status = "stale green"

    job = core.Job(1, "check", "checking model")
    with pytest.raises(LLMError, match="connection refused"):
        jobs.check_model(job)

    assert core.STATE.model_checked is True
    assert core.STATE.model_ok is False
    assert "connection refused" in core.STATE.model_status


def test_w091_raw_toml_revision_check_before_restore_secrets(gui, monkeypatch):
    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "qwen3-8b",
        "vram_gb": "8",
    })
    assert st == 200
    # Store a secret in user config
    st, _ = gui.post("/api/settings/set", {
        "file": "user",
        "profile": "qwen3-8b",
        "changes": {"api_key": "sk-original-secret"},
    })
    assert st == 200

    _, p1 = gui.get("/api/settings")
    rev1 = p1["user"]["revision"]
    redacted_text1 = p1["user"]["text"]
    assert "sk-original-secret" not in redacted_text1
    assert "***REDACTED***" in redacted_text1

    # Window 1 saves a new profile with a secret
    new_text_w1 = redacted_text1 + '\n[profiles.win1]\nbase_url = "http://127.0.0.1:1234/v1"\nmodel = "m1"\napi_key = "sk-win1-secret"\n'
    st, res1 = gui.post("/api/settings/raw", {
        "file": "user",
        "text": new_text_w1,
        "revision": rev1,
    })
    assert st == 200 and res1["ok"] is True
    rev2 = res1["user"]["revision"]
    assert rev2 != rev1

    # Window 2 tries to save stale rev1; restore_secrets must NOT be called!
    restore_calls = []
    orig_restore = gui_settings.restore_secrets
    monkeypatch.setattr(
        gui_settings, "restore_secrets",
        lambda *a, **kw: restore_calls.append(1) or orig_restore(*a, **kw),
    )
    stale_text_w2 = redacted_text1.replace("vram_gb = 8", "vram_gb = 16") + '\n# my draft secret\n'
    st, conflict = gui.post("/api/settings/raw", {
        "file": "user",
        "text": stale_text_w2 + '\n[profiles.w2]\napi_key = "sk-w2-secret"\n',
        "revision": rev1,
    })
    assert st == 409
    assert conflict["ok"] is False and conflict["stale"] is True
    assert conflict["expected_revision"] == rev1
    assert conflict["current_revision"] == rev2
    assert restore_calls == [], "restore_secrets must NOT run on stale 409"
    # Comparison texts are redacted
    assert "sk-original-secret" not in conflict["current_text"]
    assert "sk-win1-secret" not in conflict["current_text"]
    assert "sk-w2-secret" not in conflict["submitted_text"]
    assert "***REDACTED***" in conflict["current_text"]
    assert "***REDACTED***" in conflict["submitted_text"]
    # On-disk config retains window 1's profile and original secret
    disk = gui.cfg_path.read_text(encoding="utf-8")
    assert "[profiles.win1]" in disk
    assert "sk-original-secret" in disk
    assert "sk-win1-secret" in disk
    assert "vram_gb = 16" not in disk


# --------------------------------------------------------------------------- #
# Playwright E2E tests (real Chromium)                                        #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_first_run_hosted_wizard_n2_rollback_retry_and_success(gui, monkeypatch):
    from playwright.sync_api import sync_playwright

    kr_store = _install_fake_keyring(monkeypatch)
    srv, seen = _fake_hosted_server()
    base_api = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = _open_page(browser, url, errors)
                # First-run auto-opens Settings wizard when needs_setup is true
                page.wait_for_selector(".settings-modal .form", state="visible", timeout=5000)

                # Switch to Hosted API Provider tab
                page.locator(".settings-modal .stabs button", has_text="Hosted API Provider").click()
                form = page.locator(".settings-modal .form")
                form.locator("select").select_option("custom")
                inputs = form.locator("input")
                inputs.nth(0).fill(base_api)         # Base URL
                inputs.nth(1).fill("gpt-4o-mini")    # Model
                inputs.nth(2).fill("sk-bad")         # Invalid API key

                # Click Create config -> must reject without creating config.toml or keyring slot
                page.locator(".settings-modal .form button.primary").click()
                page.wait_for_selector(".settings-modal .note-box.err", state="visible", timeout=5000)
                assert not gui.cfg_path.exists()
                assert kr_store == {}

                # Retry in the SAME wizard with corrected key
                inputs.nth(2).fill("sk-good")
                page.locator(".settings-modal .form button.primary").click()

                # Transitions out of wizard into Settings discovery/profiles view
                page.wait_for_selector(".settings-modal .prow-name", state="visible", timeout=5000)
                assert gui.cfg_path.exists()
                parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
                assert parsed["default_profile"] == "gpt-4o-mini"
                assert parsed["profiles"]["gpt-4o-mini"]["api_key_ref"] == "custom:first_run"
                assert kr_store[("pedacito", "credential:custom:first_run")] == "sk-good"

                # Verify /api/state reflects setup complete
                st_code, st_payload = gui.get("/api/state")
                assert st_code == 200 and st_payload["needs_setup"] is False
                assert st_payload["model"] == "gpt-4o-mini"
                page.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()

    unexpected = [e for e in errors if "400 (Bad Request)" not in e]
    assert unexpected == [], unexpected


@requires_pw
def test_playwright_add_hosted_provider_hcvisible_probe_and_import(gui):
    from playwright.sync_api import sync_playwright

    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "vram_gb": "8",
    })
    assert st == 200

    srv, _ = _fake_hosted_server()
    base_api = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = _open_page(browser, url, errors)
                page.evaluate("() => window.PDC.openSettings()")
                page.wait_for_selector(".settings-modal", state="visible", timeout=5000)

                page.locator(".settings-modal button", has_text="Add Hosted Provider").click()
                hp = page.locator(".hp-wrap")
                hp.wait_for(state="visible", timeout=5000)

                hp_inputs = hp.locator(".hp-form input")
                hp_inputs.nth(0).fill(base_api)   # Base URL
                hp_inputs.nth(1).fill("sk-good")  # API key

                hp.locator("button", has_text="Connect & Fetch Models").click()
                # Renders model table via hcVisible() with zero ReferenceError!
                hp.locator(".hp-models table.scan-table tbody tr").first.wait_for(
                    state="visible", timeout=5000)
                rows_count = hp.locator(".hp-models table.scan-table tbody tr").count()
                assert rows_count == 2

                # Exercise search filter (exercises hcVisible())
                hp.locator("input.hp-search").fill("gpt-4o-mini")
                assert hp.locator(".hp-models table.scan-table tbody tr").count() == 1
                hp.locator("input.hp-search").fill("")
                assert hp.locator(".hp-models table.scan-table tbody tr").count() == 2

                import_btn = hp.locator(".hp-foot button.primary", has_text="Import Selected")
                assert import_btn.is_enabled()
                import_btn.click()

                # Rows marked already imported and profiles written to config.toml
                hp.locator(".hp-models .tag", has_text="already imported").first.wait_for(
                    state="visible", timeout=5000)
                parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
                assert "gpt-4o-mini" in parsed["profiles"]
                page.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()

    assert errors == [], errors


@requires_pw
def test_playwright_masked_empty_key_rotate_and_w091_raw_conflict(gui, monkeypatch):
    from playwright.sync_api import sync_playwright

    kr_store = _install_fake_keyring(monkeypatch)
    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "qwen3-8b",
        "vram_gb": "8",
    })
    assert st == 200
    st, _ = gui.post("/api/settings/credentials", {
        "id": "deepseek:payg",
        "provider": "deepseek",
        "label": "PayG",
        "billing_mode": "payg",
        "store": "keyring",
        "secret": "sk-initial-111",
        "file": "user",
    })
    assert st == 200

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, url, errors)
            page.evaluate("() => window.PDC.openSettings({ tab: 'credentials' })")
            page.wait_for_selector(".settings-modal", state="visible", timeout=5000)

            # Rotate button opens masked empty password modal (NOT plaintext "true")
            page.locator(".settings-modal button", has_text="Rotate").first.click()
            rotate_modal = page.locator(".modal.narrow")
            rotate_modal.wait_for(state="visible", timeout=5000)
            pw_input = rotate_modal.locator("input")
            assert pw_input.get_attribute("type") == "password"
            assert pw_input.input_value() == ""
            pw_input.fill("sk-rotated-999")
            rotate_modal.locator("button.primary").click()
            rotate_modal.wait_for(state="detached", timeout=5000)
            assert kr_store[("pedacito", "credential:deepseek:payg")] == "sk-rotated-999"

            # Now test W091 raw TOML conflict in the UI
            page.locator(".settings-modal .stabs button", has_text="Raw file / reset").click()
            page.wait_for_selector("#rawText", state="visible", timeout=5000)
            orig_val = page.locator("#rawText").input_value()
            draft_val = orig_val + "\n# user unsaved buffer\n"
            page.locator("#rawText").fill(draft_val)

            # External concurrent save adds a profile with a secret
            _, snap = gui.get("/api/settings")
            st2, _ = gui.post("/api/settings/raw", {
                "file": "user",
                "text": snap["user"]["text"] + '\n[profiles.ext]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "ext"\napi_key = "sk-ext-secret"\n',
                "revision": snap["user"]["revision"],
            })
            assert st2 == 200

            # Clicking Validate & save hits 409, retains user's unsaved buffer, shows redacted comparison
            page.click("#rawSaveBtn")
            page.wait_for_selector("#rawConflictBanner", state="visible", timeout=5000)
            assert page.locator("#rawText").input_value() == draft_val
            assert "sk-ext-secret" not in page.locator("#rawConflictDisk").inner_text()
            assert "[profiles.ext]" in page.locator("#rawConflictDisk").inner_text()
            assert "# user unsaved buffer" in page.locator("#rawConflictDraft").inner_text()

            # Compare toggle hides & restores comparison
            page.click("#rawCompareBtn")
            page.wait_for_selector("#rawConflictCompare", state="detached", timeout=5000)
            page.click("#rawCompareBtn")
            page.wait_for_selector("#rawConflictCompare", state="visible", timeout=5000)

            # Reload disk version updates buffer cleanly
            page.click("#rawReloadBtn")
            page.wait_for_selector("#rawConflictBanner", state="detached", timeout=5000)
            assert "[profiles.ext]" in page.locator("#rawText").input_value()
            page.close()
        finally:
            browser.close()

    unexpected = [e for e in errors if "409 (Conflict)" not in e]
    assert unexpected == [], unexpected


@requires_pw
def test_playwright_settings_save_preserves_review_and_dirty_guard(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    st, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "qwen3-8b",
        "vram_gb": "8",
    })
    assert st == 200
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    plan_file = proj / "PLAN.md"
    plan_file.write_text("# Plan\n", encoding="utf-8")
    jobs.open_project(str(proj), "", announce=False)
    rv = core.STATE.stage_review({
        "task": "demo", "diffs": [], "writer": lambda *a, **kw: None,
    })
    with core.STATE.lock:
        core.STATE.plan_path = plan_file

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, url, errors)
            page.evaluate("() => window.PDC.openSettings({ tab: 'all' })")
            page.wait_for_selector(".settings-modal #savePending", state="visible", timeout=5000)
            page.locator(".settings-modal input[placeholder*='search']").fill("temperature")

            # Make a pending edit in All settings -> Save 1 change enabled
            temp_input = page.locator(".settings-modal .set-row", has_text="temperature").first.locator("input")
            temp_input.fill("0.45")
            page.wait_for_function("() => !document.getElementById('savePending').disabled", timeout=5000)

            # syncSettingsFromState must NOT clobber dirty X.pending edits!
            page.evaluate("""() => window.PDC.syncSettingsFromState({
              calibration: { default: { calibrated_at: '2026-12-12', card_score: 0.9 } },
              job: null,
            })""")
            assert temp_input.input_value() == "0.45"
            assert not page.locator("#savePending").is_disabled()

            # Save the setting -> reloads in-place without wiping STATE.review or STATE.plan_path
            page.click("#savePending")
            page.wait_for_function("() => document.getElementById('savePending').disabled", timeout=5000)
            assert core.STATE.review is rv
            assert core.STATE.plan_path == plan_file
            assert abs(core.STATE.cfg.temperature - 0.45) < 1e-6
            page.close()
        finally:
            browser.close()

    assert errors == [], errors


@requires_pw
def test_playwright_local_wizard_vram_validation(gui):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    url = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_page(browser, url, errors)
            # First-run auto-opens Settings wizard when needs_setup is true
            page.wait_for_selector(".settings-modal .form", state="visible", timeout=5000)

            form = page.locator(".settings-modal .form")
            inputs = form.locator("input")
            inputs.nth(1).fill("qwen3-8b")   # model
            inputs.nth(2).fill("")           # clear vram_gb to test inline validation
            form.locator("button.primary").click()

            # Inline validation blocks submission and leaves config.toml uncreated
            page.wait_for_selector(".settings-modal .form .note-box.err", state="visible", timeout=5000)
            assert not gui.cfg_path.exists()

            # Providing whole GB succeeds
            inputs.nth(2).fill("12")
            form.locator("button.primary").click()
            page.wait_for_selector(".settings-modal .prow-name", state="visible", timeout=5000)
            assert gui.cfg_path.exists()
            parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
            assert parsed["universal"]["vram_gb"] == 12
            page.close()
        finally:
            browser.close()

    assert errors == [], errors
