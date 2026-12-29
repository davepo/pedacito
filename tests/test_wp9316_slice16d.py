"""Compact workspace acceptance on Chromium, native Qt WebEngine and a POSIX PTY."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_gui import gui  # noqa: E402,F401
from test_wp9308_layout_tui import (  # noqa: E402
    _FakeClient, _cfg, _dismiss_overlays, _setup_gui, requires_pw,
)

from pedacito.gui import core  # noqa: E402
from pedacito.tui import TuiSession, _ANSI_RE, _display_width  # noqa: E402

SIZES = [(1180, 820), (980, 700), (720, 480), (390, 844), (812, 375),
         (1920, 1080), (1180, 820), (944, 656)]


@pytest.fixture
def workspace(gui, monkeypatch):  # noqa: F811
    _setup_gui(gui)
    original = core.State.status
    state = {}
    profile = 'Übersetzungsprofil-' + '長い名前' * 24

    def status(self, **kwargs):
        result = original(self, **kwargs)
        result.update(profile=profile, profiles=[profile], default_profile=profile,
                      session_cost_usd=1.2345,
                      telemetry={'context_tokens': 32000, 'context_utilization_pct': 23},
                      security={'findings': [dict(file='x' * 180, line=i, fingerprint=str(i))
                                             for i in range(60)]})
        result.update(state)
        return result

    monkeypatch.setattr(core.State, 'status', status)
    return gui.port, state


# Test the actual topmost hit target, including clipping by ancestor scrollports.
PROBE = """() => {
  const problems = [];
  const modal = document.querySelector('.perm');
  const targets = modal ? document.querySelectorAll('.modal:has(.perm) .modal-foot button')
    : document.querySelectorAll('#input, #sendBtn, .tele-row');
  if (!targets.length) problems.push('no actions');
  for (const el of targets) {
    const r = el.getBoundingClientRect();
    const hit = document.elementFromPoint(r.x+r.width/2, r.y+r.height/2);
    if (r.height < 24 || r.width < 24 || r.bottom > innerHeight+1 || r.right > innerWidth+1 || !el.contains(hit))
      problems.push([el.id || el.textContent, r.y, r.bottom, hit?.id || hit?.className]);
  }
  if (document.documentElement.scrollWidth > innerWidth) problems.push('horizontal overflow');
  const bar = document.querySelector('.tele-row');
  if (!bar || bar.scrollWidth > bar.clientWidth+1 || !bar.textContent.includes('77.0%') || !bar.textContent.includes('$1.2345')) problems.push('telemetry');
  if (document.querySelector('.security-row:last-child').getBoundingClientRect().bottom > document.querySelector('.security-actions').getBoundingClientRect().top) problems.push('findings overlap');
  return problems;
}"""


def _states():
    yield {}, '#sendBtn:not(.danger)'
    yield {'job': {'id': 54, 'kind': 'task', 'active': True}}, '#sendBtn.danger'
    yield {'pending_permission': {'id': 'gate', 'category': 'shell',
                                  'action_summary': 'Prüfung ' * 80, 'detail': 'x' * 800}}, '.perm'


@requires_pw
def test_browser_compact(workspace):
    from playwright.sync_api import sync_playwright
    port, state = workspace
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={'width': 1180, 'height': 820}, locale='de-DE')
        page.goto(f'http://127.0.0.1:{port}/')
        page.wait_for_selector('.security-actions')
        _dismiss_overlays(page)
        page.focus('#toolsMenuBtn')
        page.keyboard.press('ArrowDown')
        page.wait_for_selector('#alertToggleBtn:focus', timeout=3000)
        page.keyboard.press('Escape')
        assert page.locator('#toolsMenuBtn:focus').count()
        page.locator('.tele-row').press('Space')
        page.wait_for_selector('#teleDrawer')
        assert 'tok/s' in page.inner_text('#teleDrawer')
        page.locator('.tele-row').press('Enter')
        page.evaluate("""async () => {
          const {S, emit} = await import('/static/app.js');
          S.plan = {exists:true, tasks:[{status:'done',title:'archive'}, {status:'todo',title:'next item'}]};
          S.status.engine = {actions:Array.from({length:80}, (_,i) => ({tool:'read', detail:`file-${i}`}))};
          emit();
        }""")
        page.wait_for_selector('.pane-summary[title="next item"]')
        assert page.locator('#activityBody').is_hidden()
        assert page.locator('#wsFiles input').is_visible()
        page.locator('[aria-controls="activityBody"]').click()
        assert page.locator('#activityBody .actrow').count() == 80
        page.locator('[aria-controls="activityBody"]').click()
        page.locator('[aria-controls="planBody"]').click()
        assert page.locator('#planBody .ptask').count() == 2
        page.locator('[aria-controls="planBody"]').click()
        failures = []
        for update, selector in _states():
            state.update(update)
            page.evaluate('PDC.refreshState()')
            page.wait_for_selector(selector, timeout=5000)
            page.evaluate("document.querySelector('#attachBtn').textContent='Angehängte Dateien auswählen und hinzufügen'")
            for w, h in SIZES:
                page.set_viewport_size({'width': w, 'height': h})
                page.wait_for_timeout(90)
                problems = page.evaluate(PROBE)
                if problems:
                    failures.append((selector, w, h, problems))
        browser.close()
        assert not failures, str(failures)


def test_native_qt_compact(workspace, monkeypatch):
    if not os.environ.get('QT_QPA_PLATFORM') and sys.platform.startswith('linux') \
            and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    pytest.importorskip('PySide6.QtWebEngineWidgets')
    from PySide6.QtCore import QEvent, QUrl
    from PySide6.QtTest import QTest
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QMainWindow
    from pedacito.gui import desktop

    port, state = workspace
    app = desktop._ensure_qapplication()
    win = QMainWindow()
    view = QWebEngineView(win)
    page = desktop._install_desktop_page(view, expected_port=port)
    desktop._configure_web_settings(view)
    win.setCentralWidget(view)
    win.resize(1180, 820)
    win.show()
    view.setUrl(QUrl(f'http://127.0.0.1:{port}/'))

    def js(code):
        result = []
        page.runJavaScript(code, result.append)
        deadline = time.monotonic() + 4
        while not result and time.monotonic() < deadline:
            QTest.qWait(10)
        return result[0]

    def wait_size(w, h, zoom=1.0, exact=True):
        """Wait until the page's CSS viewport matches the requested size.

        showMaximized() -> showNormal() + resize() can take longer than the
        old fixed 120 ms wait, so the probe used to measure a stale window
        (e.g. the 812x375 layout) and report 125%-zoom overlaps that do not
        exist at the real 1180x820 size. Measure the settled geometry instead
        (WP-91000 Slice 1B 125%-zoom stabilization). `exact=False` (used for
        showMaximized, whose size depends on the virtual screen) only waits
        for two consecutive stable readings."""
        deadline = time.monotonic() + 4
        want = json.dumps([round(w / zoom), round(h / zoom)],
                          separators=(',', ':'))
        while time.monotonic() < deadline:
            got = js('JSON.stringify([window.innerWidth, window.innerHeight])')
            if got == want or not exact:
                QTest.qWait(60)     # one extra settle frame for reflow
                again = js('JSON.stringify([window.innerWidth, window.innerHeight])')
                if again == got or (exact and again == want):
                    return True
            QTest.qWait(40)
        return False

    failures = []
    try:
        for update, selector in _states():
            state.update(update)
            if update:
                js('PDC.refreshState()')
            for _ in range(100):
                if js(f"!!document.querySelector('{selector}') && !!document.querySelector('.security-actions')"):
                    break
                QTest.qWait(60)
            else:
                pytest.fail(f'Qt did not show {selector}')
            if not update:
                js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true}))")
            js("document.querySelector('#attachBtn').textContent='Angehängte Dateien auswählen und hinzufügen'")
            for w, h in SIZES[:5] + [(0, 0), (1180, 820)]:
                if not w:
                    win.showMaximized()
                    assert wait_size(0, 0, exact=False), \
                        'maximized viewport did not settle'
                else:
                    win.showNormal()
                    # After showMaximized the first resize can be swallowed
                    # (the restored normal geometry wins); re-issue it until
                    # the page's viewport actually matches.
                    for _attempt in range(5):
                        win.resize(w, h)
                        if wait_size(w, h):
                            break
                    else:
                        got = js('JSON.stringify([window.innerWidth, window.innerHeight])')
                        pytest.fail(f'viewport {w}x{h} did not settle (got {got})')
                problems = json.loads(js(f'JSON.stringify(({PROBE})())'))
                if problems != []:
                    failures.append((selector, w, h, problems))
                if w == 1180:
                    view.setZoomFactor(1.25)
                    assert wait_size(w, h, zoom=1.25), \
                        '1180x820 viewport did not settle at 125% zoom'
                    problems = json.loads(js(f'JSON.stringify(({PROBE})())'))
                    if problems != []:
                        failures.append((selector, '125%', problems))
                    view.setZoomFactor(1)
                    assert wait_size(w, h), \
                        '1180x820 viewport did not settle after zoom reset'
        assert not failures, str(failures)
    finally:
        view.stop()
        page.deleteLater()
        win.close()
        win.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


@pytest.mark.skipif(sys.platform == 'win32' or sys.version_info < (3, 11),
                    reason='POSIX terminal with tcsetwinsize')
def test_pty_resize_stream(tmp_path, monkeypatch):
    import pty
    import select
    import termios
    from pedacito.tui import common, render

    master, slave = pty.openpty()
    monkeypatch.setattr(common.shutil, 'get_terminal_size', lambda default: os.get_terminal_size(slave))
    with os.fdopen(master, 'rb') as reader, os.fdopen(slave, 'w', encoding='utf8') as out:
        session = TuiSession(tmp_path, _cfg(active_profile='漢字プロファイル' * 5),
                             stdin=reader, stdout=out, client=_FakeClient(), headless=False, color=False)
        try:
            session._task_running = True
            session.activity.extend([f'read {i}' for i in range(80)])
            session._plan_path().write_text('- [x] finished\n- [ ] next task\n',
                                            encoding="utf-8")
            import threading
            for i, width in enumerate((55, 80, 99, 100, 99, 100, 55)):
                termios.tcsetwinsize(slave, (24, width))
                session._apply_event('llm_stream', {'tokens_so_far': i, 'delta_content': '中文例文'})
                redraw_errors = []

                def _redraw():
                    try:
                        session._redraw(force=True)
                    except BaseException as exc:
                        redraw_errors.append(exc)

                worker = threading.Thread(target=_redraw)
                worker.start()
                raw = b''
                while not raw.endswith(render._SYNC_OFF.encode()):
                    assert select.select([master], [], [], 2)[0], 'incomplete PTY paint'
                    raw += os.read(master, 8192)
                worker.join(timeout=2)
                if redraw_errors:
                    raise redraw_errors[0]
                text = _ANSI_RE.sub('', raw.decode())
                assert len(text.splitlines()) == 24
                assert all(_display_width(line) == width for line in text.splitlines())
                assert '中文例文' in text and '漢字' in text
                assert '87.5% left' in text and '$0.0000' in text and '/status' in text
                assert 'tok/s' not in text
                assert ('Next: next task' in text) == (width >= 100)
                assert ('read 79' in text) == (width >= 100)
        finally:
            session.close()
