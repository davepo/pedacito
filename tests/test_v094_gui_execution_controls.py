"""WP10: exercise the shipped composer and runtime controls in Chromium."""

import pytest

from pedacito import control_ui, domcheck
from pedacito.steering import ControlPlane
from test_wp9104_composer_drafts import mock_gui as server  # noqa: F401

pytestmark = pytest.mark.skipif(not domcheck.available()[0], reason="Requires Chromium + Playwright")
SID = "gui-default"


@pytest.fixture
def page():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            context = browser.new_context(viewport={"width": 1180, "height": 820})
            tab = context.new_page()
            tab.set_default_timeout(6000)
            errors = []
            tab.on("pageerror", lambda error: errors.append(str(error)))
            yield tab
            assert not errors
        finally:
            browser.close()


def _open(page, gui, kind="task"):
    gui.set_session(
        SID, job={"id": 12, "kind": kind, "title": "Building", "cancelled": False},
        allow_steering=True, root="/project", has_index=True,
    )
    plane = ControlPlane(root_task_id="root1")
    plane.start_turn()
    page.route("**/api/control/snapshot", lambda route: route.fulfill(
        json={"ok": True, "control": control_ui.snapshot(plane)}))
    page.add_init_script(f"localStorage.setItem('pedacito_mode', '{kind}')")
    page.goto(gui.base_url, wait_until="domcontentloaded")
    page.locator(".run-controls").get_by_text("Pause", exact=True).wait_for()
    return plane


def _editor(page):
    return page.eval_on_selector("#input", """el => [
        el.value, el.selectionStart, el.selectionEnd, el.selectionDirection
    ]""")


def test_stop_new_keeps_followup_through_project_adoption_and_remount(page, server):  # noqa: F811
    page.set_viewport_size({"width": 720, "height": 480})
    _open(page, server, "new")
    page.fill("#input", "unsent follow-up\nsecond line")
    page.eval_on_selector("#input", "el => el.setSelectionRange(2, 10, 'backward')")
    before = _editor(page)
    with page.expect_request("**/api/stop"):
        page.click("#sendBtn")
    page.wait_for_selector("#input:disabled")

    # The worker can publish a project root even on a cancelled New turn.
    server.set_session(SID, job=None, terminal_status="cancelled", root="/created",
                       active_thread_id="created", new_project_root="/created")
    page.evaluate("""async () => {
        const { RT } = await import('/static/app.js');
        const handlers = {};
        RT.bindCoreSseHandlers((name, fn) => { handlers[name] = fn; });
        handlers.job({state: 'end', job: 12, kind: 'new',
                      terminal_status: 'cancelled', project_root: '/created'});
    }""")
    page.wait_for_selector("#input:enabled")
    page.wait_for_selector("#queueBtn", state="detached")
    assert _editor(page) == before
    page.reload(wait_until="domcontentloaded")
    page.wait_for_function("window.PDC?.S.statusLoaded")
    assert _editor(page) == before


def test_pending_review_is_not_a_permission(page, server):  # noqa: F811
    plane = _open(page, server)
    reviews = [{"review_id": "rv-9", "task": "Check edits", "files": [{"rel": "demo.py"}]}]
    permissions = [{"request_id": "perm-2", "action_summary": "Run checks"}]

    def snapshot(route):
        state = control_ui.snapshot(plane, staged={"reviews": reviews}, permissions=permissions)
        route.fulfill(json={"ok": True, "control": state})

    page.route("**/api/control/snapshot", snapshot)
    controls = page.locator(".run-controls")
    toggle = controls.locator("button[aria-expanded]")
    toggle.click()
    controls.get_by_text("Pending reviews (1)", exact=True).wait_for()
    review = controls.locator("div:has(> b:text-is('Pending reviews (1)'))")
    permission = controls.locator("div:has(> b:text-is('Pending permissions (1)'))")
    assert "rv-9" in review.inner_text() and "perm-2" not in review.inner_text()
    assert "perm-2" in permission.inner_text() and "rv-9" not in permission.inner_text()
    assert "Reviews: 1" in toggle.inner_text() and "Permissions: 1" in toggle.inner_text()
    reviews.clear()
    controls.get_by_text("Pending reviews (0)", exact=True).wait_for()
    assert "rv-9" not in controls.inner_text()
    assert "perm-2" in permission.inner_text()

    # The local GUI bridge supplies an integer marker and a live review
    # instead of passing a queue into the canonical snapshot.
    server.set_session(SID, review={"id": 3, "review_id": "rv-local", "pending": True})
    page.route("**/api/control/snapshot", lambda route: route.fulfill(json={
        "ok": True, "control": control_ui.snapshot(plane, approvals=["Review 3"]),
    }))
    page.evaluate("PDC.refreshState()")
    controls.get_by_text("rv-local", exact=False).wait_for()
    assert "Pending permissions (0)" in controls.inner_text()


def test_editor_selection_isolated_by_thread_and_mode(page, server):  # noqa: F811
    _open(page, server)
    page.fill("#input", "task text")
    page.eval_on_selector("#input", "el => el.setSelectionRange(1, 5, 'backward')")
    task = _editor(page)

    def switch_mode(label):
        page.click("#modePill")
        page.locator("#modeMenu").get_by_text(label, exact=True).click()

    switch_mode("Ask")
    page.fill("#input", "ask text")
    page.eval_on_selector("#input", "el => el.setSelectionRange(2, 7)")
    ask = _editor(page)
    switch_mode("Task")
    assert _editor(page) == task

    def switch_thread(thread):
        editor = page.query_selector("#input")
        server.set_session(SID, active_thread_id=thread)
        page.evaluate("PDC.refreshState()")
        page.wait_for_function("el => !el.isConnected", arg=editor)

    switch_thread("other")
    assert page.input_value("#input") == ""
    page.fill("#input", "another thread")
    switch_thread("t-default")
    assert _editor(page) == task
    switch_mode("Ask")
    assert _editor(page) == ask


def test_queue_and_pause_resume_hit_targets_and_settlement(page, server):  # noqa: F811
    server.set_session(SID, prompt_queue=[{"id": str(i), "text": "queued"} for i in range(4)])
    plane = _open(page, server)

    def submit(route):
        body = route.request.post_data_json
        result = plane.submit(body, expected_version=body["expected_version"])
        route.fulfill(json={"ok": result.ok, **result.to_dict()})

    page.route("**/api/control", submit)
    controls = page.locator(".run-controls")
    page.fill("#input", "follow-up")
    page.click("#queueBtn")
    page.wait_for_function("document.querySelector('#input').value === ''")
    assert any(c["kind"] == "queue_next" for c in plane.snapshot()["commands"])
    for label in ("Pause", "Resume"):
        button = controls.get_by_text(label, exact=True)
        page.wait_for_selector(f'.run-controls button:enabled:text-is("{label}")')
        assert button.evaluate("""el => {
            const queue = document.querySelector('#queueBtn');
            const hit = node => {
                const r = node.getBoundingClientRect();
                return document.elementFromPoint(r.x + r.width/2, r.y + r.height/2) === node;
            };
            return hit(el) && hit(queue) &&
                el.getBoundingClientRect().bottom <= queue.getBoundingClientRect().top;
        }""")
        button.click()
        if label == "Pause":
            controls.get_by_text("pause · pending_boundary", exact=True).wait_for()
            plane.end_atomic()
            controls.get_by_text("Paused", exact=False).first.wait_for()
            assert "pending_boundary" not in controls.inner_text()
    controls.get_by_text("Idle", exact=False).first.wait_for()
    assert "pending_boundary" not in controls.inner_text()


def test_ack_expires_on_version_change_and_settled_history_is_not_live(page, server):  # noqa: F811
    plane = _open(page, server)
    page.route("**/api/control", lambda route: route.fulfill(
        json={"ok": False, "status": "rejected", "detail": "old refusal"}))
    controls = page.locator(".run-controls")
    controls.get_by_text("Pause", exact=True).click()
    controls.get_by_text("old refusal", exact=False).wait_for()
    plane.start_turn()
    controls.get_by_text("old refusal", exact=False).wait_for(state="detached")

    # A historical pending command must not show up as active on an idle turn.
    plane.submit({"kind": "pause", "command_id": "old-pause"})
    server.set_session(SID, job=None)
    page.evaluate("PDC.refreshState()")
    page.wait_for_selector("#queueBtn", state="detached")
    controls.locator("button[aria-expanded]").click()
    controls.get_by_text("Compare attempts", exact=True).wait_for()
    assert "pending_boundary" not in controls.inner_text()
    assert "0 pending" in controls.inner_text()


def test_late_reply_cannot_label_another_task(page, server):  # noqa: F811
    plane = _open(page, server)
    requests = []
    page.route("**/api/control", lambda route: requests.append(route))
    controls = page.locator(".run-controls")
    with page.expect_request("**/api/control"):
        controls.get_by_text("Pause", exact=True).click()
    # Identity can change without an accompanying control-version change.
    plane.set_identity(root_task_id="root2")
    plane.end_atomic()
    controls.get_by_text("Idle", exact=False).first.wait_for()
    requests[0].fulfill(json={"ok": False, "status": "rejected", "detail": "previous task"})
    page.wait_for_selector('.run-controls button:enabled:text-is("Pause")')
    assert "previous task" not in controls.inner_text()
