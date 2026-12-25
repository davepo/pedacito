"""WP12: selections, approvals and probe results must describe the current input."""

import tomllib

import pytest

from pedacito import domcheck, mcp, modelcard, review
from pedacito.config import Config
from pedacito.gui import settings_api
from test_gui import gui  # noqa: F401
from test_wp9103_review_ui import _stage_file_diffs

# ruff: noqa: F811


@pytest.mark.parametrize("endpoint", ["setup", "setup-hosted"])
def test_onboarding_refuses_placeholder_before_creating_config(gui, endpoint):
    for model in ("model-id", "  ", "https://example.com/v1", "a\nb"):
        status, body = gui.post("/api/settings/" + endpoint, {
            "base_url": "http://localhost:1234/v1", "model": model, "vram_gb": 8,
        })
        assert status == 400 and not body["ok"]
        assert not gui.cfg_path.exists()


def test_settings_does_not_advertise_old_image_probe_or_mutate_cache(monkeypatch):
    cached = dict(is_image_model=True, calibrated=True, image_ok=True,
                  image_latency_s=3, card_score=10, card_choices={"temperature": 1})
    cards = {"stale": dict(cached, calibrated_stale=True),
             "invalid": dict(cached, image_invalidated="missing_fingerprint"),
             "failed": dict(cached, image_ok=False), "fresh": cached}
    monkeypatch.setattr(modelcard, "calibration_map", lambda cfg: cards)
    result = settings_api._calibration_map(None, {})
    for name in ("stale", "invalid", "failed"):
        assert not result[name]["image_ok"]
        assert result[name]["card_score"] == result[name]["image_latency_s"] == 0
    assert result["stale"]["card_choices"] == {}
    assert result["fresh"]["image_ok"]
    assert cards["stale"]["image_ok"] and "specialties" not in cached


def test_stale_thinking_probe_cannot_be_reused_for_another_profile(monkeypatch):
    cfg = Config(profiles={"old": {"model": "model-a"}, "fresh": {"model": "model-b"}})
    card = {"thinking_verified": True, "thinking_mode": "toggle",
            "supported_thinking_levels": ["off", "on"]}
    monkeypatch.setattr(modelcard, "load", lambda profile: card)
    specs = settings_api._thinking_specs(cfg, {"calibration": {
        "old": {"calibrated": True, "calibrated_stale": True},
        "fresh": {"calibrated": True},
    }})
    assert not specs["old"]["verified"]
    assert specs["fresh"]["verified"]


def test_hosted_setup_checks_model_before_storing_key(gui, monkeypatch):
    monkeypatch.setattr(settings_api, "probe_provider", lambda body: {
        "ok": True, "models": [{"id": "first"}, {"id": "other"}],
    })
    status, body = gui.post("/api/settings/setup-hosted", {
        "base_url": "https://example.org/v1", "model": "firstother",
        "api_key": "example", "verify": True,
    })
    assert status == 400 and "model ID" in body["detail"]
    assert not gui.cfg_path.exists()


def test_mcp_inventory_does_not_probe_an_old_config_under_a_new_name(gui, monkeypatch):
    active = Config(mcp_servers={"docs": {"command": "old"}})
    monkeypatch.setattr(settings_api, "_mcp_config", lambda: active)
    monkeypatch.setattr(settings_api, "_mcp_specs", lambda path: {"docs": {"command": "new"}})
    seen = []
    monkeypatch.setattr(mcp, "list_mcp_tools", lambda cfg: seen.extend(mcp.named_servers(cfg)) or [])
    listing = settings_api.mcp_servers_payload()
    assert not seen and not listing["servers"][0]["live"]
    assert active.mcp_servers["docs"]["command"] == "old"


def test_mcp_test_uses_only_selected_transport(monkeypatch):
    monkeypatch.setattr(mcp, "probe_named_server", lambda name, raw, **kw: raw)
    spec = settings_api.test_mcp_server({
        "name": "docs", "file": "user", "transport": "stdio", "command": "python",
        "args": ["docs.py"], "url": "http://localhost:1234/previous",
    })
    assert spec["command"] == "python" and not spec["url"]


@pytest.fixture
def page():
    if not domcheck.available()[0]:
        pytest.skip("Requires Playwright and Chromium")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            tab = browser.new_page(viewport={"width": 1440, "height": 940})
            tab.set_default_timeout(8000)
            errors = []
            tab.on("pageerror", lambda exc: errors.append(str(exc)))
            yield tab
            assert not errors
        finally:
            browser.close()


def _open(page, gui):
    page.goto(f"http://127.0.0.1:{gui.port}/", wait_until="domcontentloaded")
    page.wait_for_selector("#sendBtn")


def test_playwright_selected_preview_matches_wp02_and_written_file(gui, page, tmp_path):
    pad = "".join(f"pad {i}\n" for i in range(35))
    before = f"old\n{pad}remove me\n{pad}end\n"
    after = f"new 🚀\nextra\n{pad}{pad}insert me\nend\n"
    rv = _stage_file_diffs(gui, tmp_path, [("example.txt", before, after)])
    assert len(rv.diffs[0].hunks) == 3
    _open(page, gui)
    page.wait_for_selector("#panes")
    page.evaluate("""() => {
        navigator.clipboard.writeText = async text => { window.copied = text; };
    }""")

    def check(selection):
        expected = review.reconstruct_from_hunks(before, after, selection)
        page.click("#copyTargetBtn")
        assert page.evaluate("window.copied") == expected
        # Include collapsed context but not synthetic markers or deletion spacers.
        rows = page.locator("#panes .pane:last-child .code .l:not(.blank):not(.del) .t")
        assert "\n".join(rows.all_text_contents()) == expected
        return expected

    def hunk(n):
        return page.locator(f'.pane:last-child .hunk-chk[data-hunk="{n}"]')

    check([0, 1, 2])
    hunk(0).uncheck()
    check([1, 2])
    hunk(1).uncheck()
    check([2])
    hunk(2).uncheck()
    check([])
    assert page.is_disabled("#acceptReviewBtn")
    hunk(1).check()
    expected = check([1])
    page.click("#editBtn")
    page.wait_for_selector("#editBox", state="visible")
    assert page.input_value("#editBox") == expected
    page.click("#editBtn")
    page.wait_for_selector("#editBox", state="hidden")
    page.click("#diffViewToggle button:last-child")
    page.wait_for_selector("#panes.unified")
    check([1])
    page.click("#acceptReviewBtn")
    page.wait_for_selector(".badge-out.applied")
    assert (tmp_path / "example.txt").read_text(encoding="utf-8") == expected
    check([1])


def test_playwright_prefill_replace_and_validate_before_save(gui, page):
    from playwright.sync_api import expect

    page.route("**/api/settings/models", lambda route: route.fulfill(
        json={"ok": True, "models": ["first", "other:7b"]}))
    _open(page, gui)
    form = page.locator(".settings-modal .form")
    form.get_by_text("Test", exact=True).click()
    model = form.locator("input[list=modelOptions]")
    expect(model).to_have_value("first")
    form.locator("#wizardVram").fill("8")
    model.fill("firstother:7b")
    form.locator("button.primary").click()
    assert "not reported" in form.locator(".note-box.err").inner_text()
    assert not gui.cfg_path.exists()
    form.get_by_text("Replace model").click()
    page.keyboard.insert_text("other:7b")
    assert model.input_value() == "other:7b"
    form.locator("button.primary").click()
    page.wait_for_selector(".settings-modal .prow-name")
    parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
    assert parsed["default_profile"] == "other-7b"
    assert parsed["profiles"]["other-7b"]["model"] == "other:7b"


def test_playwright_mcp_edit_refresh_and_late_test_results(gui, page):
    status, _ = gui.post("/api/settings/setup", {
        "base_url": "http://localhost:1234/v1", "model": "local", "vram_gb": 8,
    })
    assert status == 200
    _open(page, gui)
    page.evaluate("""async () => {
        await import('/static/settings.js');
        const api = PDC.api;
        window.pending = [];
        let listing = 0;
        PDC.api = (url, body) => {
            if (url === '/api/mcp/servers/test') return new Promise(resolve => pending.push(resolve));
            if (url === '/api/mcp/servers') return Promise.resolve({ok:true, enabled:true,
                servers:[{name:'docs', command:'cmd' + ++listing, enabled:true, transport:'stdio'}]});
            return api(url, body);
        };
        PDC.openSettings({tab:'mcp'});
    }""")
    settings = page.locator(".settings-modal")
    test = settings.get_by_text("Test", exact=True)
    test.click()
    settings.get_by_text("Refresh tools").click()
    settings.get_by_text("command: cmd2").wait_for()
    test.click()

    def finish(name):
        page.evaluate("""name => pending.shift()({ok:true, name:'docs', tools:[{name}]})""", name)

    finish("obsolete")
    assert "obsolete" not in settings.inner_text()
    assert settings.get_by_text("Testing…").is_disabled()
    finish("fresh-tool")
    settings.get_by_text("fresh-tool").wait_for()
    settings.get_by_text("Refresh tools").click()
    settings.get_by_text("command: cmd3").wait_for()
    assert "fresh-tool" not in settings.inner_text()
    settings.get_by_text("Edit", exact=True).click()
    editor = page.locator(".modal:not(.settings-modal)").last
    probe = editor.locator(".modal-foot").get_by_text("Test", exact=True)
    probe.click()
    finish("previous-tool")
    editor.get_by_text("previous-tool").wait_for()
    command = editor.locator("input[placeholder='e.g. python or npx']")
    command.fill("new-command")
    assert "previous-tool" not in editor.inner_text()
    probe.click()
    editor.locator("textarea").first.fill("--new-argument")
    finish("late-tool")
    assert "late-tool" not in editor.inner_text()


def test_playwright_mode_and_write_are_separate_and_blocked_paths_deny_only(gui, page):
    _open(page, gui)
    result = page.evaluate("""async () => {
        const {syncPermissionModal: sync} = await import('/static/views/permission.js');
        const calls = [];
        const api = PDC.api;
        PDC.api = (url, body) => {
            if (url !== '/api/permission/decide') return api(url, body);
            calls.push(body);
            return new Promise(() => {});
        };
        const show = pp => sync({pending_permission: pp});
        const mode = {id:'one', category:'mode_escalation', detail:'edit'};
        show(mode);
        const first = PDC.topModal().box;
        show(mode);
        const same = PDC.topModal().box === first;
        const modeText = first.textContent;
        first.querySelector('button.primary').click();
        show(mode);
        const repeated = !!document.querySelector('.perm');
        const write = {id:'two', category:'external_write', detail:'edit', diff_preview:'+hello'};
        show(write);
        const second = PDC.topModal().box;
        const writeText = second.textContent;
        second.querySelector('button.primary').click();
        show({...write, id:'three', target_path:'~/.bashrc', always_allow_blocked:true});
        const blocked = PDC.topModal().box;
        for (const key of ['y','s','p']) document.dispatchEvent(new KeyboardEvent('keydown', {key}));
        const buttons = Array.from(blocked.querySelectorAll('.modal-foot button'), b => b.textContent);
        blocked.querySelector('.danger').click();
        return {same, repeated, modeText, writeText, blocked:blocked.textContent, buttons, calls};
    }""")
    assert result["same"] and not result["repeated"]
    assert "does not approve a specific file write" in result["modeText"]
    assert "actual file write" in result["writeText"] and "+hello" in result["writeText"]
    assert "cannot be approved" in result["blocked"]
    assert len(result["buttons"]) == 1 and "Deny" in result["buttons"][0]
    assert result["calls"] == [{"id": "one", "decision": "allow_once"},
                               {"id": "two", "decision": "allow_once"},
                               {"id": "three", "decision": "deny"}]


def test_playwright_image_badge_and_tooltip_require_current_success(gui, page):
    _open(page, gui)
    rows = page.evaluate("""async () => {
        const {calLine, calTitle} = await import('/static/views/settings_providers.js');
        const base = {calibrated:true, is_image_model:true, card_score:10, image_ok:true};
        return [{calibrated_stale:true}, {image_ok:false}, {image_invalidated:'drift'}, {}]
            .map(flags => [calLine({...base, ...flags}), calTitle({...base, ...flags})]);
    }""")
    assert all("verified" not in text.lower() for pair in rows[:-1] for text in pair)
    assert all("verified" in text.lower() for text in rows[-1])
