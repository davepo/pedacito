"""R-203 regression tests for the v0.8.6 Cycle 2 dogfood fixes (B3, B14).

Deterministic, offline coverage for two Cycle 2 dogfood defects:

* B3 (P0) -- a GUI Task reading or writing an explicit external path
  (``/tmp/...``) must raise a ``CAT_EXTERNAL_READ`` / ``CAT_EXTERNAL_WRITE``
  permission modal (``pending_permission``), never silently return "permission
  denied" or drop the file. Two write gaps are pinned here:
  1. a review-mode external *create* used to carry an empty ``sha``, so
     ``review.diffs_from_results`` dropped it before it ever reached the review
     page -- no file, no modal, no error;
  2. a review-mode external *edit* reached the page but ``review.write_files``
     refused the absolute path on Apply, so the file was never written and the
     ``CAT_EXTERNAL_WRITE`` prompt never appeared. The hard-blocked host
     denylist and unattended (headless) refusal stay strictly enforced.

* B14 (P2) -- ``POST /api/gui/sessions/new`` ignored the optional ``profile``
  field, binding the new tab to the default/current profile. It must validate
  the profile and bind the new tab's isolated session/LLMClient to it without
  mutating any other tab.

Offline and deterministic: no model server, no network, no timing.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import edits as edits_mod  # noqa: E402
from pedacito import index as index_mod  # noqa: E402
from pedacito import review as review_mod  # noqa: E402
from pedacito import security, session_ctx  # noqa: E402
from pedacito.agent import Agent  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, server  # noqa: E402


def _iso_state(tmp_path: Path) -> Path:
    """Point USER_STATE_DIR at a throwaway folder so external backups and
    Always-Allow stores never leak between tests."""
    state = tmp_path / "user_state"
    state.mkdir(parents=True, exist_ok=True)
    return state


def _project_and_external(tmp_path: Path) -> tuple[Path, Path]:
    proj = tmp_path / "proj"
    proj.mkdir()
    ext = tmp_path / "external"
    ext.mkdir()
    return proj, ext


def _index(root: Path) -> index_mod.Index:
    cfg = Config()
    cfg.sources = {}
    cfg.log_events = False
    cfg.log_sessions = False
    return index_mod.build([str(root)], cfg, root=root, summarise=False,
                           verbose=False)


class _Scripted:
    """`chat_json` pops scripted gather steps; `chat` returns a fixed reply."""

    step_truncated = False
    stream_truncated = False

    def __init__(self, steps=(), reply: str = ""):
        self.steps = list(steps)
        self.reply = reply
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}

    def chat_json(self, messages, schema, max_tokens=0, **kw):
        step = self.steps.pop(0) if self.steps else {"action": "done"}
        return {"reasoning": "r", **step}

    def chat(self, messages, max_tokens=0, stream=False, **kw):
        return self.reply


def _wait_pending(state: core.State, timeout: float = 5.0) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with state.lock:
            pp = dict(state.pending_permission or {})
        if pp:
            return pp
        time.sleep(0.02)
    raise AssertionError("no pending permission request appeared")


# ===================================================================== B14
# POST /api/gui/sessions/new honours an optional `profile`.

def test_sessions_new_passes_profile_to_registry(monkeypatch):
    captured: dict = {}

    def fake_create_session(*, title="", profile="", **kw):
        captured["title"] = title
        captured["profile"] = profile
        return core.State(session_id="gui-test", load_global_threads=False)

    monkeypatch.setattr(core.REGISTRY, "create_session", fake_create_session)
    status, body = server.POST_ROUTES["/api/gui/sessions/new"](
        {}, {"title": "tab", "profile": "qwen3_5-4b"})
    assert status == 200 and body["ok"], body
    assert captured["title"] == "tab"
    assert captured["profile"] == "qwen3_5-4b"


def test_sessions_new_ignores_absent_profile(monkeypatch):
    captured: dict = {}

    def fake_create_session(*, title="", profile="", **kw):
        captured["profile"] = profile
        return core.State(session_id="gui-test", load_global_threads=False)

    monkeypatch.setattr(core.REGISTRY, "create_session", fake_create_session)
    status, body = server.POST_ROUTES["/api/gui/sessions/new"](
        {}, {"title": "tab"})
    assert status == 200 and body["ok"], body
    assert captured["profile"] == ""


def test_sessions_new_rejects_unknown_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, _ext = _project_and_external(tmp_path)
    (proj / "a.py").write_text("x = 1\n", encoding="utf-8")

    core.STATE.__init__()
    base = core.STATE._resolve()
    cfg = Config()
    cfg.sources = {}
    cfg.profiles = {"default": {"model": "base-model"}}
    try:
        with base.lock:
            base.root = proj
            base.cfg = cfg
        status, body = server.POST_ROUTES["/api/gui/sessions/new"](
            {}, {"title": "tab", "profile": "missing-profile"})
        assert status == 400 and not body["ok"], body
        assert "missing-profile" in body["detail"]
    finally:
        core.STATE.bus.close()


def test_create_session_binds_requested_profile(tmp_path, monkeypatch):
    """`create_session(profile=...)` loads that profile's FULL config (model)
    into the new tab's isolated cfg without mutating the base tab."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, _ext = _project_and_external(tmp_path)
    (proj / "a.py").write_text("x = 1\n", encoding="utf-8")

    core.STATE.__init__()
    base = core.STATE._resolve()
    base_cfg = Config()
    base_cfg.sources = {}
    base_cfg.profiles = {
        "default": {"model": "base-model"},
        "qwen": {"model": "qwen-model", "base_url": "http://localhost:1"},
    }

    def fake_load(*, root=None, profile=None, **kw):
        out = Config()
        out.sources = {}
        out.profiles = dict(base_cfg.profiles)
        out.active_profile = profile or "default"
        out.model = {"qwen": "qwen-model"}.get(profile, "base-model")
        return out

    monkeypatch.setattr(config_mod, "load", fake_load)
    try:
        with base.lock:
            base.root = proj
            base.cfg = base_cfg
        st = core.REGISTRY.create_session(title="t", profile="qwen")
        assert st.cfg.active_profile == "qwen"
        assert st.cfg.model == "qwen-model"
        # The base tab's config was never mutated.
        assert base.cfg.active_profile != "qwen"
        assert base.cfg.model != "qwen-model"
    finally:
        core.STATE.bus.close()
        for sid in list(core.REGISTRY.list_ids()):
            if sid != core.REGISTRY.default_id:
                core.REGISTRY.remove(sid)


# ===================================================================== B3 read
# A GUI task reading an external absolute path raises CAT_EXTERNAL_READ.

def test_gui_task_external_read_raises_cat_external_read(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"port": 8080, "debug": false}\n', encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.log_events = False
    cfg.log_sessions = False
    idx = _index(proj)

    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        client = _Scripted([{"action": "read", "file": str(target)},
                            {"action": "done"}])
        agent = Agent(idx, client, cfg)
        with st.lock:
            st.root = proj
            st.cfg = cfg
            st.idx = idx
            st.client = client
            st.agent = agent

        result: dict = {}

        def fn(job):
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id=st.session_id, root=proj, cfg=cfg)):
                try:
                    result["out"] = agent.gather("read the app.json",
                                                 verbose=False)
                except Exception as exc:  # pragma: no cover - diagnostics
                    result["err"] = repr(exc)

        job = jobs.spawn("task", "read external", fn)
        assert job is not None
        pp = _wait_pending(st)
        assert pp["category"] == security.CAT_EXTERNAL_READ
        assert pp["target_path"] == str(target.resolve())

        ok, _detail = st.decide_permission(pp["id"], "allow_once")
        assert ok
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and st.job is not None \
                and st.job.active:
            time.sleep(0.02)
        assert "err" not in result, result.get("err")
        assert '"port": 8080' in result["out"]
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


# ===================================================================== B3 write
# A review-mode external edit (and create) routes through CAT_EXTERNAL_WRITE
# on Apply instead of being silently dropped.

def test_review_apply_external_create_raises_cat_external_write(tmp_path,
                                                                monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "notes.txt"

    cfg = Config()
    cfg.sources = {}
    cfg.backup = True

    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        with st.lock:
            st.root = proj
            st.cfg = cfg

        # The answer phase's dry-run computes the external creation diff.
        results = edits_mod.apply_edits(
            proj, [edits_mod.Edit(str(target), "", "hello notes\n")],
            dry_run=True, cfg=cfg)
        assert results and results[0].ok, results

        # B3: an external CREATE (empty preimage) must still reach the review
        # page instead of being silently dropped for its empty sha.
        diffs = review_mod.diffs_from_results(results, proj)
        assert diffs, "the external creation was silently dropped from review"

        result: dict = {}

        def worker():
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id=st.session_id, root=proj, cfg=cfg)):
                rv = st.stage_review({
                    "task": "create notes.txt",
                    "diffs": diffs,
                    "writer": lambda: review_mod.write_files(
                        proj, diffs, None),
                })
                result["rv_id"] = rv.id
                ok, detail = st.decide_review(rv.id, "apply", None)
                result["ok"] = ok
                result["detail"] = detail

        t = threading.Thread(target=worker)
        t.start()

        pp = _wait_pending(st)
        assert pp["category"] == security.CAT_EXTERNAL_WRITE
        assert pp["target_path"] == str(target.resolve())
        assert "hello notes" in pp["diff_preview"]

        ok, _detail = st.decide_permission(pp["id"], "allow_once")
        assert ok
        t.join(5.0)
        assert not t.is_alive(), "review apply stalled after allow_once"
        assert result.get("ok") is True, result.get("detail")
        assert target.read_text(encoding="utf-8") == "hello notes\n"
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


def test_review_apply_external_edit_raises_cat_external_write(tmp_path,
                                                              monkeypatch):
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    proj, ext = _project_and_external(tmp_path)
    target = ext / "app.json"
    target.write_text('{"debug": false}\n', encoding="utf-8")

    cfg = Config()
    cfg.sources = {}
    cfg.backup = True

    core.STATE.__init__()
    core.install_permission_broker()
    st = core.STATE._resolve()
    try:
        with st.lock:
            st.root = proj
            st.cfg = cfg

        results = edits_mod.apply_edits(
            proj,
            [edits_mod.Edit(str(target), '"debug": false',
                            '"debug": true')],
            dry_run=True, cfg=cfg)
        assert results and results[0].ok, results
        diffs = review_mod.diffs_from_results(results, proj)
        assert diffs

        result: dict = {}

        def worker():
            with session_ctx.use_session(session_ctx.SessionContext(
                    session_id=st.session_id, root=proj, cfg=cfg)):
                rv = st.stage_review({
                    "task": "update app.json",
                    "diffs": diffs,
                    "writer": lambda: review_mod.write_files(
                        proj, diffs, None),
                })
                result["rv_id"] = rv.id
                ok, detail = st.decide_review(rv.id, "apply", None)
                result["ok"] = ok
                result["detail"] = detail

        t = threading.Thread(target=worker)
        t.start()

        pp = _wait_pending(st)
        assert pp["category"] == security.CAT_EXTERNAL_WRITE
        assert pp["target_path"] == str(target.resolve())
        assert '"debug": false' in pp["diff_preview"]
        assert '"debug": true' in pp["diff_preview"]

        ok, _detail = st.decide_permission(pp["id"], "allow_once")
        assert ok
        t.join(5.0)
        assert not t.is_alive(), "review apply stalled after allow_once"
        assert result.get("ok") is True, result.get("detail")
        assert target.read_text(encoding="utf-8") == '{"debug": true}\n'
    finally:
        core.uninstall_permission_broker()
        core.STATE.bus.close()


def test_external_write_denylist_still_refused_headless(tmp_path, monkeypatch):
    """The hard-blocked host denylist refuses an external edit to ``~/.ssh``
    before any prompt or write, even when the broker is active."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, _ext = _project_and_external(tmp_path)
    target = Path.home() / ".ssh" / "pedacito_probe.conf"

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(target), "", "pwned")], cfg=Config())

    assert results and not results[0].ok
    assert "protected system path" in results[0].message
    assert not target.exists()


def test_external_write_refused_without_broker(tmp_path, monkeypatch):
    """An unattended (headless) external create is refused with the canonical
    denial, never silently performed."""
    monkeypatch.setattr(config_mod, "USER_STATE_DIR", _iso_state(tmp_path))
    security.install_permission_hook(None)
    proj, ext = _project_and_external(tmp_path)
    target = ext / "notes.txt"

    results = edits_mod.apply_edits(
        proj, [edits_mod.Edit(str(target), "", "hello notes\n")],
        cfg=Config())

    assert results and not results[0].ok
    assert security.EXTERNAL_WRITE_DENIED_MESSAGE in results[0].message
    assert not target.exists()
