"""WP RP-06 regression tests.

Covers:
- Settings CAS revision propagation for language / high-contrast / theme,
  including stale cross-tab 409 preservation.
- First-run cleanup of stale ``vram_gb`` error and turn-failure ledger.
- Honest cancelled staged-review outcomes vs atomic-apply control.
- Restart UI reconnect polling and the W095 forced-exec HTTP 500 invariant.
"""
from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito.edits import Result  # noqa: E402
from pedacito.gui import core, jobs as gui_jobs, settings_api  # noqa: E402
from pedacito.gui.routes import jobs as gui_route_jobs  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402

ROOT = Path(__file__).resolve().parents[1]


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


def test_settings_language_high_contrast_theme_return_cas_revisions(gui):
    setup = _setup_config(gui)
    initial_rev = setup["user"]["revision"]
    assert initial_rev

    # ---- language write returns the new revision -------------------------
    st, lang = gui.post("/api/settings/language", {"language": "es"})
    assert st == 200 and lang.get("ok") is True, lang
    lang_rev = lang.get("revision")
    assert isinstance(lang_rev, str) and lang_rev
    assert lang_rev != initial_rev
    assert lang_rev == settings_api.file_info("user")["revision"]

    # Same open modal: saving another setting with that revision succeeds.
    st, saved = gui.post("/api/settings/set", {
        "file": "user", "profile": None,
        "changes": {"temperature": 0.21}, "removes": [],
        "expected_revision": lang_rev,
    })
    assert st == 200 and saved.get("ok") is True, saved
    # Cross-tab: the old revision is stale and still gets HTTP 409.
    st, conflict = gui.post("/api/settings/set", {
        "file": "user", "profile": None,
        "changes": {"temperature": 0.22}, "removes": [],
        "expected_revision": lang_rev,
    })
    assert st == 409 and conflict.get("stale") is True, conflict

    # ---- high-contrast write returns the new revision --------------------
    st, hc = gui.post("/api/themes/high-contrast", {"on": True})
    assert st == 200 and hc.get("ok") is True, hc
    hc_rev = hc.get("revision")
    assert isinstance(hc_rev, str) and hc_rev
    assert hc_rev == settings_api.file_info("user")["revision"]

    st, saved = gui.post("/api/settings/set", {
        "file": "user", "profile": None,
        "changes": {"temperature": 0.23}, "removes": [],
        "expected_revision": hc_rev,
    })
    assert st == 200 and saved.get("ok") is True, saved
    st, conflict = gui.post("/api/settings/set", {
        "file": "user", "profile": None,
        "changes": {"temperature": 0.24}, "removes": [],
        "expected_revision": hc_rev,
    })
    assert st == 409 and conflict.get("stale") is True, conflict

    # ---- theme write returns the new revision + enforces CAS -------------
    cur_rev = settings_api.file_info("user")["revision"]
    st, theme = gui.post("/api/settings/theme", {
        "gui_theme": "nord", "expected_revision": cur_rev,
    })
    assert st == 200 and theme.get("ok") is True, theme
    theme_rev = theme.get("revision")
    assert isinstance(theme_rev, str) and theme_rev
    assert theme_rev == settings_api.file_info("user")["revision"]

    st, saved = gui.post("/api/settings/set", {
        "file": "user", "profile": None,
        "changes": {"temperature": 0.25}, "removes": [],
        "expected_revision": theme_rev,
    })
    assert st == 200 and saved.get("ok") is True, saved
    st, conflict = gui.post("/api/settings/theme", {
        "gui_theme": "midnight", "expected_revision": theme_rev,
    })
    assert st == 409 and conflict.get("stale") is True, conflict


def test_first_run_cleanup_clears_stale_vram_gb_failure(
        tmp_path, monkeypatch):
    st = core.State()
    st.set_root(tmp_path)
    tid = st.thread_id
    failure = {
        "exit_code": 1,
        "error": "vram_gb is mandatory for local models",
        "detail": "missing VRAM_GB",
        "summary": "stale first-run",
    }
    with st.lock:
        st.error = "vram_gb is required before running"
        st.last_turn_failure = dict(failure)
        rec = st.threads[tid]
        rec["last_turn_failure"] = dict(failure)
    monkeypatch.setattr(settings_api, "STATE", st)

    settings_api._finalize_first_run_workspace()

    assert st.error == ""
    assert st.last_turn_failure is None
    assert st.threads[tid]["last_turn_failure"] is None
    thread_path = core.threads_dir(tmp_path) / f"{tid}.json"
    persisted = json.loads(thread_path.read_text(encoding="utf-8"))
    assert persisted["last_turn_failure"] is None


def test_first_run_cleanup_preserves_unrelated_failure(tmp_path, monkeypatch):
    st = core.State()
    st.set_root(tmp_path)
    tid = st.thread_id
    with st.lock:
        st.last_turn_failure = {"exit_code": 1, "error": "model server offline"}
        st.threads[tid]["last_turn_failure"] = {
            "exit_code": 1, "error": "model server offline"}
    monkeypatch.setattr(settings_api, "STATE", st)

    settings_api._finalize_first_run_workspace()

    assert st.last_turn_failure == {
        "exit_code": 1, "error": "model server offline"}


def _task_result(results, *, applied=False, settled=False, changed=None):
    return SimpleNamespace(
        results=list(results), applied=applied, settled=settled,
        changed=list(changed or []))


class _FakeState:
    def __init__(self, job):
        self.lock = threading.RLock()
        self.job = job
        self.messages = []

    def add_message(self, role, text="", **extra):
        self.messages.append((role, text, extra))


def test_committed_files_from_result_staged_review_and_apply_control():
    staged = _task_result([
        Result(True, "README.md", "not written (cancelled)"),
        Result(True, "staged.md", "staged edit"),
        Result(True, "dry.md", "dry run"),
        Result(True, "plain.md", "applied 1 edit(s)"),
    ], applied=False, settled=False, changed=["README.md"])
    assert gui_jobs._committed_files_from_result(staged, reviewing=True) == []
    # Non-review still skips not-written/staged/dry-run results.
    assert gui_jobs._committed_files_from_result(staged) == ["plain.md"]

    review_applied = _task_result([
        Result(True, "alpha.py", "applied via review"),
        Result(True, "README.md", "not written (left out of the review)"),
    ], applied=True, settled=True, changed=["alpha.py", "README.md"])
    assert gui_jobs._committed_files_from_result(
        review_applied, reviewing=True) == ["alpha.py"]

    # No fallback to changed unless applied or settled.
    no_edit = _task_result([], applied=False, settled=False,
                           changed=["README.md"])
    assert gui_jobs._committed_files_from_result(no_edit) == []
    settled = _task_result([], applied=False, settled=True,
                           changed=["touched.py"])
    assert gui_jobs._committed_files_from_result(settled) == ["touched.py"]


def test_cancel_note_honest_for_staged_review_and_atomic_apply(monkeypatch):
    job = gui_jobs.Job(1, "task", "edit")
    fake = _FakeState(job)
    monkeypatch.setattr(gui_jobs, "STATE", fake)
    gui_jobs._note_cancelled_after_commit(job, [], reviewing=True)
    msg = fake.messages[-1][1]
    assert msg == (
        "Stopped by user. The staged review was not applied; no files "
        "were changed.")
    assert "committed" not in msg

    job2 = gui_jobs.Job(2, "task", "edit")
    fake2 = _FakeState(job2)
    monkeypatch.setattr(gui_jobs, "STATE", fake2)
    gui_jobs._note_cancelled_after_commit(job2, [])
    assert fake2.messages[-1][1] == "Stopped by user. No files were changed."

    job3 = gui_jobs.Job(3, "task", "edit")
    fake3 = _FakeState(job3)
    monkeypatch.setattr(gui_jobs, "STATE", fake3)
    applied = _task_result(
        [Result(True, "alpha.py", "applied 1 block(s)")],
        applied=True, settled=True, changed=["alpha.py"])
    files = gui_jobs._committed_files_from_result(applied)
    assert files == ["alpha.py"]
    gui_jobs._note_cancelled_after_commit(job3, files)
    assert fake3.messages[-1][1].startswith(
        "Cancelled after the atomic edit batch committed 1 file(s) "
        "(alpha.py).")


def test_restart_ui_and_settings_js_contracts():
    workspace = (ROOT / "pedacito" / "gui" / "static" / "views"
                 / "workspace.js").read_text(encoding="utf-8")
    assert "S.ui.restarting" in workspace
    assert "Restarting Pedacito" in workspace
    assert "RESTART_POLL_INTERVAL_MS = 250" in workspace
    assert "RESTART_POLL_TIMEOUT_MS = 15000" in workspace
    assert "'/api/state'" in workspace
    assert "window.location.reload()" in workspace
    match = re.search(r"const restart = \(\) => \{.*?\n  \};",
                      workspace, re.S)
    assert match, "restart handler missing"
    block = match.group(0)
    assert ".catch(" in block
    assert "S.ui.restarting = false" in block
    assert "PDC.toast((j && j.detail)" in block

    settings_js = (ROOT / "pedacito" / "gui" / "static"
                   / "settings.js").read_text(encoding="utf-8")
    assert "PDC.syncSettingsRevision = function" in settings_js
    assert "waitForRevisionWrites()" in settings_js
    # WP-9900B Slice 2B: the language / high-contrast widgets moved into the
    # Essential settings module; the CAS-tracked writes live there now.
    essential_js = (ROOT / "pedacito" / "gui" / "static" / "views"
                    / "settings_essential.js").read_text(encoding="utf-8")
    assert "trackRevisionWrite(PDC.setLang" in essential_js
    assert "trackRevisionWrite(PDC.setHighContrast" in essential_js


def test_update_restart_forced_exec_oserror_returns_500_and_keeps_server(
        monkeypatch):
    events = []
    monkeypatch.setattr(gui_route_jobs, "_restart_argv",
                        lambda: [sys.executable])
    monkeypatch.setattr(gui_route_jobs.time, "sleep", lambda _s: None)
    monkeypatch.setattr(gui_route_jobs.os, "name", "posix")

    def _fail_exec(*_args):
        raise OSError("exec denied")

    monkeypatch.setattr(gui_route_jobs.os, "execv", _fail_exec)
    monkeypatch.setattr(gui_route_jobs, "_close_for_restart",
                        lambda: events.append("close"))
    with gui_route_jobs.STATE.lock:
        prev_run = dict(gui_route_jobs.STATE.update_run)
        prev_job = gui_route_jobs.STATE.job
        gui_route_jobs.STATE.update_run = {"ok": True, "running": False}
        gui_route_jobs.STATE.job = None
    try:
        status, body = gui_route_jobs._update_restart({})
        assert status == 500, body
        assert body.get("ok") is False
        assert "Could not restart Pedacito" in body.get("detail", "")
        assert events == []  # old listener left serving for honest 500
    finally:
        with gui_route_jobs.STATE.lock:
            gui_route_jobs.STATE.update_run = prev_run
            gui_route_jobs.STATE.job = prev_job
