"""R03 cross-window diff popout: bind to the active GUI session.

A secondary ``+ New Tab`` session has its own review queue.  Opening the diff
popout from that tab must carry its ``session_id`` (browser and native desktop
bridge) and render/accept that session's pending review instead of falling
back to ``gui-default``'s last review.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import domcheck  # noqa: E402
from pedacito import review as review_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _stage_secondary_review(gui, tmp_path: Path):
    status, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert status == 200
    proj = tmp_path / "proj"
    proj.mkdir()
    before = "old line\n"
    after = "new line\n"
    (proj / "task.py").write_text(before, encoding="utf-8")
    with core.STATE.lock:
        core.STATE.root = proj
        core.STATE.cfg = Config(model="fake")

    status, created = gui.post("/api/gui/sessions/new", {"title": "Secondary"})
    assert status == 200 and created["ok"], created
    sid = created["session_id"]
    assert sid != core.REGISTRY.default_id
    st = core.REGISTRY.get(sid, create=False)
    assert st is not None

    rows, added, removed, hunks = review_mod.build_diff(before, after)
    diff = review_mod.FileDiff(
        rel="task.py",
        rows=rows,
        added=added,
        removed=removed,
        sha=hashlib.sha256(before.encode("utf-8")).hexdigest(),
        after_text=after,
        message="update task.py",
        before_text=before,
        hunks=hunks,
    )

    def writer():
        return review_mod.write_files(
            proj, rv.diffs, proj / ".pedacito" / "backups")

    rv = st.stage_review({
        "task": "Secondary popout task",
        "diffs": [diff],
        "writer": writer,
        "partial_ok": True,
    })
    assert rv.task == "Secondary popout task"
    return sid, proj, st


@requires_pw
def test_diff_popout_binds_active_session_and_accepts_cross_window(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    sid, proj, st = _stage_secondary_review(gui, tmp_path)
    default_st = core.REGISTRY.get(core.REGISTRY.default_id, create=False)
    assert default_st is not None and default_st.review is None
    base = f"http://127.0.0.1:{gui.port}/"
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 840})
            page = ctx.new_page()
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.add_init_script(
                "sessionStorage.setItem('pedacito_active_session', "
                + json.dumps(sid) + ");")
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_function(
                "() => window.PDC && PDC.S && PDC.S.statusLoaded === true",
                timeout=15000)
            assert page.evaluate("() => PDC.S.activeSessionId") == sid

            with ctx.expect_page(timeout=10000) as pop_info:
                page.evaluate("() => PDC.popout('diff', 'Diff Review')")
            pop = pop_info.value
            pop.on("pageerror", lambda err: errors.append(f"popup pageerror: {err}"))
            pop.wait_for_selector("#popout #reviewBar", state="visible",
                                  timeout=15000)
            assert f"session_id={sid}" in pop.url
            pop.wait_for_function(
                """() => {
                  const el = document.querySelector('#popout #reviewTitle');
                  return !!(el && el.textContent.includes('Secondary popout task'));
                }""",
                timeout=10000)
            assert (pop.locator("#popout #reviewTitle").inner_text()
                    == "Secondary popout task")
            assert pop.locator("#popout #acceptReviewBtn").count() == 1

            pop.locator("#popout #acceptReviewBtn").click()
            deadline = time.time() + 15
            while time.time() < deadline:
                if (proj / "task.py").read_text(encoding="utf-8") == "new line\n":
                    break
                pop.wait_for_timeout(100)
            assert (proj / "task.py").read_text(encoding="utf-8") == "new line\n"
            with st.lock:
                assert st.review is not None and st.review.outcome == "applied"
            with default_st.lock:
                assert default_st.review is None
        finally:
            browser.close()
    assert errors == [], errors


def test_desktop_bridge_popout_carries_session_id(monkeypatch):
    import webbrowser as _wb

    from pedacito.gui.desktop import DesktopBridge

    monkeypatch.setattr("pedacito.gui.desktop._find_spec", lambda m: False)
    opened: list[str] = []
    monkeypatch.setattr(_wb, "open", lambda url: opened.append(url))
    bridge = DesktopBridge(base_url="http://127.0.0.1:8756/")
    out = bridge.popout_window("diff", title="Diff", session_id="gui-abc123")
    assert out["ok"] is True
    assert "view=diff" in out["url"] and "popout=1" in out["url"]
    assert "session_id=gui-abc123" in out["url"]
    assert opened == [out["url"]]
    default_out = bridge.popout_window("diff")
    assert "session_id=" not in default_out["url"]
