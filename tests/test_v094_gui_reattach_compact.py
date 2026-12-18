"""R09 browser reattachment and R01 compact/keyboard regressions."""

import pytest
from test_v094_gui_execution_controls import SID, _editor, _open, page  # noqa: F401
from test_wp9104_composer_drafts import mock_gui as server  # noqa: F401

from pedacito import domcheck

pytestmark = pytest.mark.skipif(not domcheck.available()[0], reason="Requires Chromium + Playwright")


@pytest.mark.parametrize("start,end,direction", [(7, 7, "none"), (2, 8, "backward")])
def test_new_tab_reattaches_editor(page, server, start, end, direction):  # noqa: F811
    context = page.context
    _open(page, server)
    page.fill("#input", "R09 draft")
    page.eval_on_selector("#input", "(el, range) => el.setSelectionRange(...range)",
                          [start, end, direction])
    before = _editor(page)
    page.close()

    errors = []
    fresh = context.new_page()
    fresh.on("pageerror", lambda error: errors.append(str(error)))
    fresh.set_default_timeout(6000)
    _open(fresh, server)
    assert _editor(fresh) == before
    fresh.focus("#input")
    fresh.keyboard.insert_text("!")
    assert fresh.input_value("#input") == "R09 draft"[:start] + "!" + "R09 draft"[end:]
    assert errors == []


def test_escape_dismisses_one_layer_before_stopping(page, server):  # noqa: F811
    _open(page, server)
    stops = []
    page.on("request", lambda req: stops.append(req) if req.url.endswith("/api/stop") else None)

    def dismiss(selector):
        page.wait_for_selector(selector)
        page.keyboard.press("Escape")
        page.wait_for_selector(selector, state="detached")
        assert not stops
        assert not page.evaluate("PDC.S.status.job.cancelled")

    page.click("#helpBtn")
    page.wait_for_selector("#helpInput:focus")
    page.click("#projMenuBtn")
    dismiss(".dropdown")
    dismiss("#helpDrawer")
    page.click("#optsBtn")
    page.click("#modePill")
    dismiss("#modeMenu")
    dismiss("#optsBox")
    page.click("#btwBtn")
    page.wait_for_selector("#btwOverlay")
    page.evaluate("() => { PDC.prompt('Question'); }")
    dismiss(".overlay")
    dismiss("#btwOverlay")
    page.fill("#input", "@app")
    dismiss("#ctxMenu")
    page.keyboard.press("Control+k")
    dismiss(".pal-overlay")
    page.fill("#inThreadSearch", "needle")
    page.keyboard.press("Escape")
    assert page.input_value("#inThreadSearch") == ""
    assert not stops
    page.focus("#input")
    with page.expect_request("**/api/stop"):
        page.keyboard.press("Escape")
    assert len(stops) == 1


def test_compact_expanded_toolbar_keeps_prompt_and_controls_reachable(page, server):  # noqa: F811
    page.set_viewport_size({"width": 720, "height": 480})
    _open(page, server)
    page.click("#mobileTopbarToggle")
    page.wait_for_selector('#topbar[data-tb-expanded="1"]')
    page.click(".run-controls button[aria-expanded]")
    page.wait_for_selector('.run-controls button:text-is("Compare attempts")')
    hit = """el => {
        const r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    }"""
    for selector in ("#input", "#queueBtn", "#sendBtn", '.run-controls button:text-is("Pause")'):
        assert page.locator(selector).evaluate(hit), selector
    page.click("#input")
    page.keyboard.insert_text("compact follow-up")
    assert page.input_value("#input") == "compact follow-up"
    page.hover("#topbar")
    page.mouse.wheel(0, 300)
    page.wait_for_function("document.querySelector('#topbar').scrollTop > 0")

    server.set_session(SID, prompt_queue=[{"id": str(i), "text": "queued"} for i in range(4)])
    page.evaluate("PDC.refreshState()")
    page.wait_for_selector("#promptQueue .queue-item")
    assert page.locator("#input").evaluate(hit)
    page.hover("#promptQueue")
    page.mouse.wheel(0, 100)
    page.wait_for_function("document.querySelector('#promptQueue').scrollTop > 0")
    assert page.locator("#input").evaluate(hit)
    page.click("#input")
    assert page.locator("#input:focus").count() == 1
    assert page.locator("#queueBtn").evaluate(hit)


def test_compact_stopped_queue_keeps_next_task_editor_clickable(page, server):  # noqa: F811
    page.set_viewport_size({"width": 720, "height": 480})
    _open(page, server)
    with page.expect_request("**/api/stop"):
        page.click("#sendBtn")
    page.wait_for_selector("#input:disabled")
    server.set_session(SID, job=None, prompt_queue=[
        {"id": "held", "mode": "task", "text": "Previous follow-up", "held": True},
    ])
    page.evaluate("PDC.refreshState()")
    page.wait_for_selector('#promptQueue .queue-item:has-text("Stopped")')

    server.set_session(SID, job={"id": 13, "kind": "task", "title": "Next", "cancelled": False})
    page.evaluate("PDC.refreshState()")
    page.wait_for_selector("#queueBtn:enabled")
    page.click("#mobileTopbarToggle")
    page.wait_for_selector('#topbar[data-tb-expanded="1"]')
    page.wait_for_selector('.run-controls button:text-is("Pause")')

    # Locator.click() would scroll a clipped editor into view before clicking.
    editor = page.locator("#input")
    for fraction, text in ((0.1, "left"), (0.5, "center"), (0.9, "right")):
        editor.blur()
        box = editor.bounding_box()
        x, y = box["x"] + fraction * box["width"], box["y"] + box["height"] / 2
        assert page.evaluate("([x, y]) => document.elementFromPoint(x, y)?.id", [x, y]) == "input"
        page.mouse.click(x, y)
        assert page.locator("#input:focus").count() == 1
        page.keyboard.press("Control+a")
        page.keyboard.type(text)
        assert editor.input_value() == text
