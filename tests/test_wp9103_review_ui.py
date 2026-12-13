"""WP-9103 (Task 3D): Hardened GUI Diff Review editor tests.

Covers W026 (content-anchored revision comments + revision token + stale
detection/re-attach), W027 (preserve unsaved edit buffer on HTTP 400/422/500
with inline error + Retry + beforeunload), W028 (in-flight decision locking &
409 already_resolved handling), W029 (deletion-only hunk selection & approval),
and W013 (Unicode/RTL logical text preservation on render & copy).
"""
from __future__ import annotations

import hashlib
import json
import sys
import threading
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
from test_gui import gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]
REVIEW_JS = ROOT / "pedacito" / "gui" / "static" / "views" / "review.js"

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)

PAD10 = "".join(f"# pad {i}\n" for i in range(10))
PAD15 = "".join(f"# pad {i}\n" for i in range(15))


def _stage_file_diffs(gui, tmp_path: Path, specs: list[tuple[str, str, str]],
                      task: str = "Review task") -> core.Review:
    status, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert status == 200
    diffs = []
    for rel, before, after in specs:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(before, encoding="utf-8")
        rows, added, removed, hunks = review_mod.build_diff(before, after)
        diffs.append(review_mod.FileDiff(
            rel=rel,
            rows=rows,
            added=added,
            removed=removed,
            sha=hashlib.sha256(before.encode("utf-8")).hexdigest(),
            after_text=after,
            message=f"update {rel}",
            before_text=before,
            hunks=hunks,
        ))

    with core.STATE.lock:
        core.STATE.root = tmp_path
        core.STATE.cfg = Config(model="fake")

    def _writer():
        return review_mod.write_files(tmp_path, rv.diffs, tmp_path / ".pedacito" / "backups")

    rv = core.STATE.stage_review({
        "task": task,
        "diffs": diffs,
        "writer": _writer,
        "partial_ok": True,
    })
    return rv


def _open_review_page(browser, base: str, errors: list[str]):
    page = browser.new_page(viewport={"width": 1360, "height": 860})
    page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
    page.on(
        "console",
        lambda msg: errors.append(f"console: {msg.text}")
        if msg.type == "error"
        else None,
    )
    page.goto(base, wait_until="domcontentloaded", timeout=15000)
    page.wait_for_selector("#reviewBar", state="visible", timeout=15000)
    page.wait_for_selector("#panes", state="visible", timeout=15000)
    return page


# --------------------------------------------------------------------------- #
# Static contract checks                                                      #
# --------------------------------------------------------------------------- #

def test_review_js_static_hardening_contracts():
    src = REVIEW_JS.read_text(encoding="utf-8")
    assert "window.PDC" not in src
    assert "innerHTML" not in src
    assert "buildHunkAnchor" in src
    assert "computeRevisionToken" in src
    assert "reanchorFileComments" in src
    assert "isAlreadyResolvedResponse" in src
    assert "hasUnsavedEditDraft" in src
    assert "beforeunload" in src
    assert "unicode-bidi:isolate" in src
    assert ".finally(" in src
    # EN/ES parity for new UI strings
    assert "PDC.lang === 'es'" in src
    # W030 staged-tree binding in openGitDialog
    assert "staged_tree" in src
    assert "expected_staged_tree" in src
    assert "gitDriftBanner" in src
    assert "gitCommitBtn" in src
    assert "gitDraftBtn" in src
    # Preserve existing dogfood slice contract: decide -> const editBox
    d_start = src.index("function decide(action)")
    d_end = src.index("const editBox", d_start)
    decide_src = src[d_start:d_end]
    assert ".catch(" in decide_src
    assert "refreshState()" in decide_src


# --------------------------------------------------------------------------- #
# W026: Content-anchored revision comments (Playwright E2E)                   #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_w026_comment_hunk3_then_split_hunk1_reanchors_by_content(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    # Hunk 1 has 14 contiguous lines so reverting middle lines 2..11 (10 lines > 2*CONTEXT=8)
    # splits it into two separate hunks (old Hunk 3 -> new Hunk 4).
    h1_before = "".join(f"h1_{i} = {i}\n" for i in range(14))
    h1_after = "".join(f"h1_{i} = {i + 100}\n" for i in range(14))
    h1_split = (
        "h1_0 = 100\n"
        "h1_1 = 101\n"
        + "".join(f"h1_{i} = {i}\n" for i in range(2, 12))
        + "h1_12 = 112\n"
        "h1_13 = 113\n"
    )
    before = h1_before + PAD10 + "h2 = 2\n" + PAD10 + "h3 = 3\n"
    after = h1_after + PAD10 + "h2 = 20\n" + PAD10 + "h3 = 30\n"

    _stage_file_diffs(gui, tmp_path, [("mod.py", before, after)], task="Split hunk test")

    captured_rev_req: list[dict] = []
    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_review_page(browser, base, errors)

            # Initially 3 hunks (indices 0, 1, 2)
            page.wait_for_selector('.pane:last-child .hunk-head[data-hunk="2"]', state="visible")

            # Comment on Hunk 3 (data-hunk="2")
            page.locator('.pane:last-child .hunk-head[data-hunk="2"] .hunk-cmt-btn').click()
            page.wait_for_selector('.hunk-cmt-box[data-hunk="2"] textarea.hunk-cmt-input', state="visible")
            page.locator('.hunk-cmt-box[data-hunk="2"] textarea.hunk-cmt-input').fill("Fix hunk three logic")
            page.locator('.hunk-cmt-box[data-hunk="2"] button.primary').click()
            page.wait_for_selector('.hunk-cmt-box[data-hunk="2"] .hunk-cmt-preview', state="visible")

            # Now hand-edit file to split Hunk 1 into two hunks
            page.click("#editBtn")
            page.wait_for_selector("#editBox", state="visible")
            split_text = h1_split + PAD10 + "h2 = 20\n" + PAD10 + "h3 = 30\n"
            page.locator("#editBox").fill(split_text)
            page.click("#editBtn")
            page.wait_for_selector("#editBox", state="hidden")

            # Now there are 4 hunks: 0, 1, 2, 3!
            page.wait_for_selector('.pane:last-child .hunk-head[data-hunk="3"]', state="visible")

            # Comment MUST be re-anchored onto Hunk 4 (data-hunk="3"), NOT stuck on Hunk 3 (data-hunk="2")!
            assert page.locator('.hunk-cmt-box[data-hunk="2"]').count() == 0
            assert page.locator('.hunk-cmt-box[data-hunk="3"] .hunk-cmt-preview').inner_text().strip().endswith("Fix hunk three logic")
            assert page.locator("#staleCommentsBanner").count() == 0

            # Intercept /api/review/request-revision to verify exact payload
            def handle_rev(route):
                captured_rev_req.append(json.loads(route.request.post_data or "{}"))
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "queued": False, "started": True}),
                )

            page.route("**/api/review/request-revision", handle_rev)
            page.click("#requestRevisionBtn")
            page.wait_for_timeout(150)

            assert len(captured_rev_req) == 1
            cmt = captured_rev_req[0]["comments"][0]
            assert cmt["file"] == "mod.py"
            assert cmt["hunk"] == 3  # Re-anchored to 0-based index 3 (Hunk #4)!
            assert cmt["original_hunk"] == 2
            assert cmt["stale"] is False
            assert cmt["rev_token"]
            assert cmt["anchor_digest"]
            assert cmt["text"] == "Fix hunk three logic"
            page.close()
        finally:
            browser.close()
    assert errors == [], errors


@requires_pw
def test_playwright_w026_modified_commented_hunk_marked_stale_and_reattachable(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    before = "a = 1\nb = 2\n" + PAD10 + "c = 3\n"
    after = "a = 10\nb = 20\n" + PAD10 + "c = 30\n"
    _stage_file_diffs(gui, tmp_path, [("stale.py", before, after)], task="Stale comment test")

    captured_rev_req: list[dict] = []
    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_review_page(browser, base, errors)

            # Comment on Hunk 1 (data-hunk="0")
            page.locator('.pane:last-child .hunk-head[data-hunk="0"] .hunk-cmt-btn').click()
            page.locator('.hunk-cmt-box[data-hunk="0"] textarea.hunk-cmt-input').fill("Check a and b")
            page.locator('.hunk-cmt-box[data-hunk="0"] button.primary').click()

            # Edit Hunk 1 itself so its content no longer matches the anchor
            page.click("#editBtn")
            page.wait_for_selector("#editBox", state="visible")
            page.locator("#editBox").fill("a = 999\nb = 2\n" + PAD10 + "c = 30\n")
            page.click("#editBtn")
            page.wait_for_selector("#editBox", state="hidden")

            # Stale banner must appear clearly marking the unanchored comment as stale
            page.wait_for_selector("#staleCommentsBanner", state="visible")
            assert page.locator("#staleCommentsBanner").get_attribute("data-stale-count") == "1"
            assert "Check a and b" in page.locator("#staleCommentsBanner .stale-comment-item").inner_text()
            assert page.locator("#requestRevisionBtn").get_attribute("data-stale-count") == "1"
            # Must NOT silently stay attached to data-hunk="0"
            assert page.locator('.hunk-cmt-box[data-hunk="0"]').count() == 0

            # Re-attach test in a separate flow? First test Cancel on modal keeps review pending
            page.click("#requestRevisionBtn")
            page.wait_for_selector(".overlay .modal", state="visible")
            assert "Check a and b" in page.locator(".overlay .modal").inner_text()
            page.locator(".overlay .modal button", has_text="Cancel").click()
            page.wait_for_selector(".overlay", state="detached")

            # Re-attach stale comment onto Hunk 1 (index 0) via dropdown, then verify stale banner clears
            page.locator("#staleCommentsBanner .stale-reattach-sel").select_option("0")
            page.wait_for_timeout(80)
            assert page.locator("#staleCommentsBanner").count() == 0
            assert "Check a and b" in page.locator('.hunk-cmt-box[data-hunk="0"] .hunk-cmt-preview').inner_text()

            # Now edit Hunk 1 again so it becomes stale a second time, and test Send as unanchored
            page.click("#editBtn")
            page.wait_for_selector("#editBox", state="visible")
            page.locator("#editBox").fill("a = 777\nb = 2\n" + PAD10 + "c = 30\n")
            page.click("#editBtn")
            page.wait_for_selector("#editBox", state="hidden")
            page.wait_for_selector("#staleCommentsBanner", state="visible")

            # Clicking Request Revision opens the stale confirmation modal instead of silently mis-attaching
            page.click("#requestRevisionBtn")
            page.wait_for_selector(".overlay .modal", state="visible")
            assert "Check a and b" in page.locator(".overlay .modal").inner_text()

            # Intercept /api/review/request-revision and confirm "Send as unanchored"
            def handle_rev(route):
                captured_rev_req.append(json.loads(route.request.post_data or "{}"))
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "queued": False, "started": True}),
                )

            page.route("**/api/review/request-revision", handle_rev)
            page.locator(".overlay .modal button.primary").click()
            page.wait_for_timeout(150)

            assert len(captured_rev_req) == 1
            cmt = captured_rev_req[0]["comments"][0]
            assert cmt["hunk"] is None
            assert cmt["stale"] is True
            assert "[Stale" in cmt["text"] and "Check a and b" in cmt["text"]
            page.close()
        finally:
            browser.close()
    assert errors == [], errors


# --------------------------------------------------------------------------- #
# W027: Preserve unsaved edit buffer on failed save + Retry + beforeunload    #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_w027_failed_rediff_keeps_editor_open_buffer_intact_and_retries(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    _stage_file_diffs(
        gui,
        tmp_path,
        [
            ("a.py", "x = 1\n", "x = 2\n"),
            ("b.py", "y = 1\n", "y = 2\n"),
        ],
        task="Edit error preservation",
    )

    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_review_page(browser, base, errors)

            # Enter edit mode on a.py
            page.click("#editBtn")
            page.wait_for_selector("#editBox", state="visible")
            unsaved_buf = "x = 42\n# exact unsaved user buffer 🚀\n"
            page.locator("#editBox").fill(unsaved_buf)

            # beforeunload must protect unsaved edits
            prevented = page.evaluate(
                """() => {
                    const ev = new Event('beforeunload', { cancelable: true });
                    window.dispatchEvent(ev);
                    return ev.defaultPrevented;
                }"""
            )
            assert prevented is True

            # Mock /api/review/rediff to fail with HTTP 422
            fail_mode = {"fail": True, "calls": 0}

            def handle_rediff(route):
                fail_mode["calls"] += 1
                if fail_mode["fail"]:
                    route.fulfill(
                        status=422,
                        content_type="application/json",
                        body=json.dumps({"ok": False, "detail": "Validation error: forbidden token"}),
                    )
                else:
                    route.continue_()

            page.route("**/api/review/rediff", handle_rediff)

            # Click Show diff (save)
            page.click("#editBtn")
            page.wait_for_selector("#editErrorBanner", state="visible")

            # Editor MUST remain OPEN with exact unsaved buffer intact!
            assert page.locator("#editBox").is_visible()
            assert page.locator("#editBox").input_value() == unsaved_buf
            assert "Validation error: forbidden token" in page.locator("#editErrorBanner").inner_text()
            assert page.locator("#retryEditSaveBtn").is_visible()

            # Test Save & switch modal failure also preserves editor & stays on a.py
            page.locator('.fileitem', has_text="b.py").click()
            page.wait_for_selector(".overlay .modal", state="visible")
            page.locator(".overlay .modal button.primary").click()
            page.wait_for_timeout(150)
            assert page.locator("#editBox").is_visible()
            assert page.locator("#editBox").input_value() == unsaved_buf
            assert page.locator('.fileitem.on', has_text="a.py").count() == 1

            # Now allow server to succeed and click Retry
            fail_mode["fail"] = False
            page.click("#retryEditSaveBtn")
            page.wait_for_selector("#editBox", state="hidden")
            assert page.locator("#editErrorBanner").count() == 0
            assert fail_mode["calls"] == 3

            # Verify saved edit took effect in diff view & beforeunload is now clear
            assert "exact unsaved user buffer" in page.locator("#panes").inner_text()
            prevented_after = page.evaluate(
                """() => {
                    const ev = new Event('beforeunload', { cancelable: true });
                    window.dispatchEvent(ev);
                    return ev.defaultPrevented;
                }"""
            )
            assert prevented_after is False
            page.close()
        finally:
            browser.close()
    unexpected = [e for e in errors if "422 (Unprocessable Entity)" not in e]
    assert unexpected == [], unexpected


# --------------------------------------------------------------------------- #
# W028: In-flight button locking & 409 already_resolved handling              #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_w028_inflight_lock_and_409_already_resolved(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    # Part A: Real in-flight writer blocks /api/review/decide so Playwright verifies
    # all review buttons lock during flight and re-enable cleanly in finally.
    entered = threading.Event()
    release = threading.Event()
    write_calls = {"n": 0}

    status, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert status == 200
    target = tmp_path / "app.py"
    target.write_text("v = 1\n", encoding="utf-8")
    rows, added, removed, hunks = review_mod.build_diff("v = 1\n", "v = 2\n")
    fd = review_mod.FileDiff(
        rel="app.py", rows=rows, added=added, removed=removed,
        sha=hashlib.sha256(b"v = 1\n").hexdigest(),
        after_text="v = 2\n", message="update app.py",
        before_text="v = 1\n", hunks=hunks,
    )
    with core.STATE.lock:
        core.STATE.root = tmp_path
        core.STATE.cfg = Config(model="fake")

    def slow_writer():
        write_calls["n"] += 1
        entered.set()
        release.wait(timeout=5.0)
        return False, "transient failure"

    core.STATE.stage_review({
        "task": "Race test",
        "diffs": [fd],
        "writer": slow_writer,
        "partial_ok": True,
    })

    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_review_page(browser, base, errors)

            # Click Accept -> hits slow_writer on the real backend
            page.click("#acceptReviewBtn")
            assert entered.wait(timeout=5.0)
            page.wait_for_function("() => document.getElementById('acceptReviewBtn').disabled")

            # All decision/review buttons MUST be disabled while in flight
            assert page.locator("#acceptReviewBtn").is_disabled()
            assert page.locator("#rejectReviewBtn").is_disabled()
            assert page.locator("#reloadReviewBtn").is_disabled()
            assert page.locator("#editBtn").is_disabled()
            assert page.locator("#reviewBannerApplyBtn").is_disabled()
            assert page.locator("#reviewBannerRejectBtn").is_disabled()

            # Force-clicking Reject during in-flight lock must NOT submit a second request
            page.locator("#rejectReviewBtn").click(force=True)
            page.wait_for_timeout(50)
            assert write_calls["n"] == 1

            # Release slow_writer (returns transient failure) -> buttons re-enable via finally
            release.set()
            page.wait_for_function("() => !document.getElementById('acceptReviewBtn').disabled")
            assert not page.locator("#rejectReviewBtn").is_disabled()

            # Part B: Simulate concurrent tab already resolving the review -> 409 already_resolved
            with core.STATE.lock:
                rid = core.STATE.review.id

            def handle_already_resolved(route):
                core.STATE.decide_review(rid, "reject", None)
                route.fulfill(
                    status=409,
                    content_type="application/json",
                    body=json.dumps({
                        "ok": False,
                        "already_resolved": True,
                        "conflict": False,
                        "detail": "This review is already closed.",
                    }),
                )

            page.route("**/api/review/decide", handle_already_resolved)
            page.click("#acceptReviewBtn")

            # UI refreshes cleanly to resolved outcome without showing disk-conflict reload banner
            page.wait_for_selector(".badge-out", state="visible", timeout=5000)
            assert page.locator("#reviewConflictBanner").count() == 0
            assert page.locator("#acceptReviewBtn").count() == 0
            assert "rejected" in page.locator(".badge-out").inner_text().lower()
            page.close()
        finally:
            release.set()
            browser.close()
    unexpected = [e for e in errors if "409 (Conflict)" not in e]
    assert unexpected == [], unexpected


# --------------------------------------------------------------------------- #
# W029 & W013: Deletion-only hunk approval + Unicode/RTL logical copy         #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_w029_deletion_only_hunks_and_w013_unicode_rtl_copy(gui, tmp_path):
    from playwright.sync_api import sync_playwright

    del_before = "keep_top = 1\ndead_a = 1\n" + PAD15 + "dead_b = 2\nkeep_bot = 3\n"
    del_after = "keep_top = 1\n" + PAD15 + "keep_bot = 3\n"

    rtl_before = 'msg = "مرحبا 🚀 world"\n'
    rtl_after = 'msg = "مرحبا 🚀 שלום pedacito"\n'

    _stage_file_diffs(
        gui,
        tmp_path,
        [
            ("del_only.py", del_before, del_after),
            ("rtl_unicode.py", rtl_before, rtl_after),
        ],
        task="Deletion hunk & RTL copy",
    )

    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = _open_review_page(browser, base, errors)

            # 1. W013: Check Unicode/RTL rendering and logical copy on rtl_unicode.py
            page.locator(".fileitem", has_text="rtl_unicode.py").click()
            page.wait_for_function(
                "() => { const el = document.querySelector('#panes .pane:last-child .code'); return el && el.textContent.includes('pedacito'); }"
            )

            dom_check = page.evaluate(
                """() => {
                    window.__copiedTexts = [];
                    if (!navigator.clipboard) {
                        Object.defineProperty(navigator, 'clipboard', {
                            value: {}, configurable: true
                        });
                    }
                    navigator.clipboard.writeText = (txt) => {
                        window.__copiedTexts.push(txt);
                        return Promise.resolve();
                    };
                    const spans = Array.from(document.querySelectorAll('#panes .pane:last-child .code .t'));
                    const attrs = spans.map((el) => ({
                        dir: el.getAttribute('dir'),
                        bidi: el.style.unicodeBidi,
                        text: el.textContent,
                    }));
                    return attrs;
                }"""
            )
            assert dom_check
            assert any("مرحبا 🚀 שלום pedacito" in item["text"] for item in dom_check)
            bidi_controls = set("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
            for item in dom_check:
                assert item["dir"] == "auto"
                assert item["bidi"] == "isolate"
                assert not (set(item["text"]) & bidi_controls), item

            page.click("#copyTargetBtn")
            page.wait_for_timeout(50)
            copied = page.evaluate("() => window.__copiedTexts")
            assert copied == [rtl_after]

            # 2. W029: Switch to del_only.py (2 deletion-only hunks, +0/-2)
            page.locator(".fileitem", has_text="del_only.py").click()
            page.wait_for_selector('.pane:last-child .hunk-head[data-hunk="1"]', state="visible")

            # Uncheck Hunk 0 (dead_a = 1), keep Hunk 1 (dead_b = 2) checked
            chk0 = page.locator('.pane:last-child .hunk-head[data-hunk="0"] .hunk-chk')
            chk1 = page.locator('.pane:last-child .hunk-head[data-hunk="1"] .hunk-chk')
            assert chk0.is_checked() and chk1.is_checked()
            chk0.uncheck()
            assert not chk0.is_checked()
            assert chk1.is_checked()

            # Uncheck rtl_unicode.py so we only apply del_only.py's selected deletion hunk
            page.locator(".fileitem", has_text="rtl_unicode.py").locator('input[type="checkbox"]').uncheck()
            assert not page.locator("#acceptReviewBtn").is_disabled()

            page.click("#acceptReviewBtn")
            page.wait_for_selector(".badge-out.applied", state="visible", timeout=5000)

            written = (tmp_path / "del_only.py").read_text(encoding="utf-8")
            assert "dead_a = 1\n" in written      # Hunk 0 was deselected -> kept
            assert "dead_b = 2\n" not in written  # Hunk 1 (deletion-only) was approved -> deleted!
            assert (tmp_path / "rtl_unicode.py").read_text(encoding="utf-8") == rtl_before
            page.close()
        finally:
            browser.close()
    assert errors == [], errors


# --------------------------------------------------------------------------- #
# W030: Git commit staged-tree binding & 409 drift refresh (Playwright E2E)   #
# --------------------------------------------------------------------------- #

@requires_pw
def test_playwright_w030_git_commit_staged_tree_binding_and_409_drift_refresh(gui, tmp_path):
    import subprocess
    from playwright.sync_api import sync_playwright

    status, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert status == 200

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)

    with core.STATE.lock:
        core.STATE.root = tmp_path
        core.STATE.cfg = Config(model="")

    commit_requests: list[dict] = []
    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 860})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on(
                "console",
                lambda msg: errors.append(f"console: {msg.text}")
                if msg.type == "error"
                else None,
            )

            def _capture_commit(route):
                raw = route.request.post_data or "{}"
                try:
                    commit_requests.append(json.loads(raw))
                except json.JSONDecodeError:
                    commit_requests.append({"_raw": raw})
                route.continue_()

            page.route("**/api/git/commit", _capture_commit)
            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#gitBtn:not([disabled])", state="visible", timeout=15000)
            page.click("#gitBtn")

            page.wait_for_selector(".git-dialog #gitDraftBtn", state="visible", timeout=10000)
            assert "a.txt" in page.locator(".git-dialog").inner_text()

            # Draft message captures staged_tree and branch from preview response
            page.click("#gitDraftBtn")
            page.wait_for_function(
                "() => { const ta = document.querySelector('.git-dialog textarea'); return ta && ta.value.trim().length > 0; }",
                timeout=5000,
            )
            page.locator(".git-dialog textarea").fill("feat: add a.txt")

            # Collaborator stages b.txt externally after preview!
            (tmp_path / "b.txt").write_text("two\n", encoding="utf-8")
            subprocess.run(["git", "add", "b.txt"], cwd=tmp_path, check=True)

            # Click Commit -> must forward staged_tree + branch and get 409 drift!
            page.click("#gitCommitBtn")
            page.wait_for_selector("#gitDriftBanner", state="visible", timeout=5000)

            # Verify commit payload carried staged_tree & branch
            non_draft_reqs = [r for r in commit_requests if not r.get("draft_only")]
            assert len(non_draft_reqs) == 1, commit_requests
            assert non_draft_reqs[0].get("staged_tree"), non_draft_reqs
            assert non_draft_reqs[0].get("branch"), non_draft_reqs

            # No commit landed on 409!
            head_proc = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=tmp_path, capture_output=True)
            assert head_proc.returncode != 0

            # Dialog refreshed staged status to show BOTH a.txt and b.txt and preserved message
            page.wait_for_function(
                "() => { const dlg = document.querySelector('.git-dialog'); return dlg && dlg.textContent.includes('b.txt'); }",
                timeout=5000,
            )
            assert page.locator(".git-dialog textarea").input_value() == "feat: add a.txt"
            assert "Confirm" in page.locator("#gitCommitBtn").inner_text()

            # Explicit confirmation click now commits the refreshed staged tree
            page.click("#gitCommitBtn")
            page.wait_for_selector("#gitDriftBanner", state="detached", timeout=5000)
            head_proc2 = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=tmp_path, capture_output=True)
            assert head_proc2.returncode == 0
            non_draft_reqs2 = [r for r in commit_requests if not r.get("draft_only")]
            assert len(non_draft_reqs2) == 2
            assert non_draft_reqs2[1]["staged_tree"] != non_draft_reqs2[0]["staged_tree"]
            page.close()
        finally:
            browser.close()
    unexpected = [e for e in errors if "409 (Conflict)" not in e]
    assert unexpected == [], unexpected


@requires_pw
def test_playwright_w030_manual_message_and_stage_unstage_drift_409_without_draft(gui, tmp_path):
    import subprocess
    from playwright.sync_api import sync_playwright

    status, _ = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "demo-model",
        "vram_gb": "8",
    })
    assert status == 200

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("two\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)

    with core.STATE.lock:
        core.STATE.root = tmp_path
        core.STATE.cfg = Config(model="")

    commit_requests: list[dict] = []
    commit_statuses: list[int] = []
    status_responses: list[dict] = []
    stage_responses: list[dict] = []
    unstage_responses: list[dict] = []
    errors: list[str] = []
    base = f"http://127.0.0.1:{gui.port}/"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1360, "height": 860})
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on(
                "console",
                lambda msg: errors.append(f"console: {msg.text}")
                if msg.type == "error"
                else None,
            )

            def _capture_commit(route):
                raw = route.request.post_data or "{}"
                try:
                    commit_requests.append(json.loads(raw))
                except json.JSONDecodeError:
                    commit_requests.append({"_raw": raw})
                resp = route.fetch()
                commit_statuses.append(resp.status)
                route.fulfill(response=resp)

            def _capture_git_json(bucket):
                def _handler(route):
                    resp = route.fetch()
                    try:
                        bucket.append(resp.json())
                    except Exception:
                        pass
                    route.fulfill(response=resp)
                return _handler

            page.route("**/api/git/commit", _capture_commit)
            page.route("**/api/git/status", _capture_git_json(status_responses))
            page.route("**/api/git/stage", _capture_git_json(stage_responses))
            page.route("**/api/git/unstage", _capture_git_json(unstage_responses))

            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#gitBtn:not([disabled])", state="visible", timeout=15000)
            page.click("#gitBtn")

            page.wait_for_selector(".git-dialog #gitCommitBtn", state="visible", timeout=10000)
            assert status_responses and status_responses[-1].get("staged_tree")

            # Gate G2 scenario: type manual commit message WITHOUT clicking Draft message
            page.locator(".git-dialog textarea").fill("feat: manual commit a.txt")

            # External collaborator stages extra.txt after Git dialog opened
            (tmp_path / "extra.txt").write_text("unreviewed\n", encoding="utf-8")
            subprocess.run(["git", "add", "extra.txt"], cwd=tmp_path, check=True)

            page.click("#gitCommitBtn")
            page.wait_for_selector("#gitDriftBanner", state="visible", timeout=5000)

            assert commit_statuses == [409]
            assert all(not r.get("draft_only") for r in commit_requests)
            assert commit_requests[0].get("staged_tree") == status_responses[0]["staged_tree"]
            assert commit_requests[0].get("branch") == status_responses[0]["branch"]

            # Nothing was committed on 409 (HEAD still unborn; extra.txt NOT committed)
            head_proc = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=tmp_path, capture_output=True)
            assert head_proc.returncode != 0

            # Dialog refreshed to show extra.txt while preserving manual message
            page.wait_for_function(
                "() => { const dlg = document.querySelector('.git-dialog'); return dlg && dlg.textContent.includes('extra.txt'); }",
                timeout=5000,
            )
            assert page.locator(".git-dialog textarea").input_value() == "feat: manual commit a.txt"

            # Verify Unstage and Stage keep staged_tree updated rather than resetting it to null
            page.locator('.git-dialog .cp-file[title="extra.txt"] button', has_text="Unstage").click()
            page.wait_for_function(
                "() => !!document.querySelector('.git-dialog .cp-file[title=\"extra.txt\"] button') && document.querySelector('.git-dialog .cp-file[title=\"extra.txt\"] button').textContent === 'Stage'",
                timeout=5000,
            )
            assert unstage_responses and unstage_responses[-1].get("staged_tree")

            page.locator('.git-dialog .cp-file[title="b.txt"] button', has_text="Stage").click()
            page.wait_for_function(
                "() => !!document.querySelector('.git-dialog .cp-file[title=\"b.txt\"] button') && document.querySelector('.git-dialog .cp-file[title=\"b.txt\"] button').textContent === 'Unstage'",
                timeout=5000,
            )
            assert stage_responses and stage_responses[-1].get("staged_tree")
            assert stage_responses[-1]["staged_tree"] != unstage_responses[-1]["staged_tree"]

            # External git add after Stage MUST still trigger 409 drift (proving Stage kept staged_tree bound)
            subprocess.run(["git", "add", "extra.txt"], cwd=tmp_path, check=True)
            page.click("#gitCommitBtn")
            page.wait_for_selector("#gitDriftBanner", state="visible", timeout=5000)
            assert commit_statuses == [409, 409]
            assert commit_requests[1].get("staged_tree") == stage_responses[-1]["staged_tree"]
            head_proc2 = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=tmp_path, capture_output=True)
            assert head_proc2.returncode != 0

            # Unstage extra.txt again and commit only a.txt + b.txt
            page.locator('.git-dialog .cp-file[title="extra.txt"] button', has_text="Unstage").click()
            page.wait_for_selector("#gitDriftBanner", state="detached", timeout=5000)
            page.click("#gitCommitBtn")
            page.wait_for_function(
                "() => { const dlg = document.querySelector('.git-dialog'); return dlg && !dlg.querySelector('.cp-file[title=\"a.txt\"]'); }",
                timeout=5000,
            )
            assert commit_statuses == [409, 409, 200]
            committed_files = subprocess.run(
                ["git", "ls-tree", "-r", "--name-only", "HEAD"],
                cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", check=True,
            ).stdout.splitlines()
            assert sorted(committed_files) == ["a.txt", "b.txt"]
            assert "extra.txt" not in committed_files
            page.close()
        finally:
            browser.close()
    unexpected = [e for e in errors if "409 (Conflict)" not in e]
    assert unexpected == [], unexpected
