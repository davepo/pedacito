"""WP-5403: busy-session prompt queue, per-session profile/model override, and
GPU lease wait-state telemetry on the GUI + TUI surfaces.

Covers ``State`` queue CRUD and the cap, the ``/api/sessions/<id>/queue`` and
``/api/sessions/<id>/profile`` routes, auto-fire on a clean job settle (with
pause on user cancel), the ``status()["lease_wait"]`` contention signal, and
the TUI ``/queue`` command. Runs 100% offline: no model, no GPU, no network.
"""
from __future__ import annotations

import io
import threading
import time
from types import SimpleNamespace

import pytest

from pedacito import leases
from pedacito.config import Config, ConfigError
from pedacito.gui import core, jobs
from pedacito.tui import TuiSession

from test_gui import gui  # noqa: F401  (the shared server fixture)


LOCAL = "http://127.0.0.1:19999/v1"


@pytest.fixture(autouse=True)
def _reset_leases():
    leases.reset_default_lease_manager()
    yield
    leases.reset_default_lease_manager()


@pytest.fixture
def tabs(gui):  # noqa: F811
    yield gui
    for sid in core.REGISTRY.list_ids():
        if sid != core.REGISTRY.default_id:
            core.REGISTRY.remove(sid)


def _state(session_id="q-test"):
    return core.State(session_id=session_id, load_global_threads=False)


def _wait_until(pred, timeout=20.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


# ---------------------------------------------------------------- State CRUD
def test_state_queue_crud_and_cap(tabs):
    st = _state()
    with pytest.raises(ValueError):
        st.enqueue_prompt("   ")

    item = st.enqueue_prompt("hello", mode="task")
    assert item["id"].startswith("q_")
    assert item["text"] == "hello" and item["mode"] == "task"

    st.enqueue_prompt("second", pinned=["file:app.py"])
    view = st.list_prompt_queue()
    assert [q["text"] for q in view] == ["hello", "second"]
    assert view[1]["pinned"] == ["file:app.py"]

    # edit in place
    edited = st.edit_queued_prompt(item["id"], "hello edited")
    assert edited is not None and edited["text"] == "hello edited"
    assert st.edit_queued_prompt("q_missing", "x") is None

    # cancel removes exactly one
    assert st.cancel_queued_prompt(view[1]["id"]) is True
    assert st.cancel_queued_prompt(view[1]["id"]) is False
    assert len(st.list_prompt_queue()) == 1

    # clear
    assert st.clear_prompt_queue() == 1
    assert st.list_prompt_queue() == []

    # max cap
    for i in range(core.MAX_QUEUED_PROMPTS):
        st.enqueue_prompt(f"prompt {i}")
    with pytest.raises(core.QueueFullError):
        st.enqueue_prompt("overflow")

    # pop_next_prompt returns the oldest raw item
    first = st.pop_next_prompt()
    assert first["text"] == "prompt 0"
    assert len(st.list_prompt_queue()) == core.MAX_QUEUED_PROMPTS - 1
    assert st.pop_next_prompt() is not None


def test_queue_text_is_redacted_on_the_view_only(tabs):
    st = _state()
    st.enqueue_prompt("token sk-abcdefghijklmnopqrstuvwxyz123456 here")
    view = st.list_prompt_queue()[0]
    assert "[REDACTED]" in view["text"]
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in view["text"]
    # the raw intent stays in memory for the actual run
    raw = st.pop_next_prompt()
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" in raw["text"]


def test_status_exposes_queue_override_and_lease_wait(tabs):
    st = _state("q-status")
    st.enqueue_prompt("queued text")
    st.model_override = "my-model"
    status = st.status()
    assert status["model_override"] == "my-model"
    assert status["prompt_queue"][0]["text"] == "queued text"
    assert status["lease_wait"] is False


# ------------------------------------------------------------ HTTP queue route
def test_queue_routes_crud_and_status_codes(tabs):
    sid = core.REGISTRY.create_session(session_id="tab-queue").session_id
    base = f"/api/sessions/{sid}/queue"

    status, body = tabs.post(base, {"text": "hello", "mode": "task"})
    assert status == 200 and body["ok"] and body["item"]["text"] == "hello"

    status, body = tabs.get(base)
    assert status == 200 and body["ok"] and body["queue"][0]["text"] == "hello"
    item_id = body["queue"][0]["id"]

    status, body = tabs.post(base, {"action": "edit", "item_id": item_id,
                                    "text": "hello edited"})
    assert status == 200 and body["item"]["text"] == "hello edited"

    status, body = tabs.post(base, {"action": "cancel", "item_id": item_id})
    assert status == 200 and body["queue"] == []

    # 404 unknown session (GET and POST)
    assert tabs.get("/api/sessions/ghost/queue")[0] == 404
    assert tabs.post("/api/sessions/ghost/queue", {"text": "x"})[0] == 404

    # 400 empty text, 404 unknown item, 400 unknown action
    assert tabs.post(base, {"text": "   "})[0] == 400
    assert tabs.post(base, {"action": "cancel", "item_id": "q_nope"})[0] == 404
    assert tabs.post(base, {"action": "bogus"})[0] == 400

    # clear
    tabs.post(base, {"text": "a"})
    tabs.post(base, {"text": "b"})
    status, body = tabs.post(base, {"action": "clear"})
    assert status == 200 and body["cleared"] == 2 and body["queue"] == []

    # 429 over cap
    for i in range(core.MAX_QUEUED_PROMPTS):
        assert tabs.post(base, {"text": f"p{i}"})[0] == 200
    status, body = tabs.post(base, {"text": "overflow"})
    assert status == 429 and body["ok"] is False


# --------------------------------------------------------------- auto-fire
def test_auto_fire_on_clean_completion(tabs, monkeypatch):
    ran = []
    monkeypatch.setattr(jobs, "run_task", lambda job, opts: ran.append(opts.get("text")))
    monkeypatch.setattr(jobs, "run_explain", lambda job, opts: ran.append(opts.get("text")))
    monkeypatch.setattr(jobs, "run_auto", lambda job, opts: ran.append(opts.get("text")))

    st = core.REGISTRY.default()
    st.enqueue_prompt("first follow-up")
    st.enqueue_prompt("second follow-up")

    started = threading.Event()

    def noop(job):
        started.set()

    assert jobs.spawn("task", "noop", noop) is not None
    assert started.wait(5)
    # both queued prompts auto-fire in order once the first job settles
    assert _wait_until(lambda: ran == ["first follow-up", "second follow-up"])
    assert _wait_until(lambda: not (core.STATE.job and core.STATE.job.active))
    assert st.list_prompt_queue() == []


def test_user_cancel_leaves_the_queue_intact(tabs, monkeypatch):
    ran = []
    monkeypatch.setattr(jobs, "run_task", lambda job, opts: ran.append(opts.get("text")))

    st = core.REGISTRY.default()
    st.enqueue_prompt("should not run")
    started = threading.Event()

    def spin(job):
        started.set()
        while not job.cancel_event.is_set():
            time.sleep(0.02)

    assert jobs.spawn("task", "spinning", spin) is not None
    assert started.wait(5)
    assert jobs.stop_job() is True
    assert tabs.wait_idle(10)
    assert ran == []
    assert [q["text"] for q in st.list_prompt_queue()] == ["should not run"]


# ------------------------------------------------------------ profile override
def test_switch_session_profile_is_isolated(tabs, tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()

    def fake_config(args):
        name = str(getattr(args, "profile", None) or "").strip()
        if name == "ghost":
            raise ConfigError(f"no profile named {name!r}")
        return SimpleNamespace(
            active_profile=name or "default",
            model="model-" + (name or "default"),
            profiles={"default": {}, "local-gpu": {}, "hosted": {}},
            base_url="http://127.0.0.1:1/v1",
        )

    monkeypatch.setattr(jobs.cli_mod, "_config", fake_config)
    monkeypatch.setattr(jobs, "LLMClient",
                        lambda cfg: SimpleNamespace(cfg=cfg))
    monkeypatch.setattr(jobs, "Agent",
                        lambda idx, client, cfg: SimpleNamespace(cfg=cfg))

    st = _state("tab-a")
    sibling = _state("tab-b")
    st.root = sibling.root = root
    st.cfg = sibling.cfg = SimpleNamespace(
        active_profile="default", model="model-default",
        profiles={"default": {}})

    res = jobs.switch_session_profile(st, "local-gpu")
    assert res["ok"] is True and res["session_id"] == "tab-a"
    assert res["profile"] == "local-gpu" and res["model"] == "model-local-gpu"
    assert st.cfg.active_profile == "local-gpu"
    assert st.model_override == ""
    # sibling tab is untouched
    assert sibling.cfg.active_profile == "default"
    assert sibling.model_override == ""

    # explicit model override lands on this tab only
    res2 = jobs.switch_session_profile(st, "local-gpu", model="custom-model")
    assert res2["model"] == "custom-model"
    assert st.model_override == "custom-model"
    assert st.cfg.model == "custom-model"
    assert sibling.model_override == "" and sibling.cfg.model == "model-default"

    # unknown profile is refused without touching the tab
    with pytest.raises(ConfigError):
        jobs.switch_session_profile(st, "ghost")
    assert st.cfg.active_profile == "local-gpu"


def test_profile_route_returns_404_and_400(tabs, monkeypatch):
    sid = core.REGISTRY.create_session(session_id="tab-prof").session_id
    st = core.REGISTRY.get(sid)
    root = tabs.tmp / "proj"
    root.mkdir()
    st.root = root
    st.cfg = SimpleNamespace(active_profile="default", model="m",
                             profiles={"default": {}})

    def fake_config(args):
        name = str(getattr(args, "profile", None) or "").strip()
        if name == "ghost":
            raise ConfigError(f"no profile named {name!r}")
        return SimpleNamespace(active_profile=name or "default",
                               model="model-" + (name or "default"),
                               profiles={"default": {}, "local": {}},
                               base_url="http://x/v1")

    monkeypatch.setattr(jobs.cli_mod, "_config", fake_config)
    monkeypatch.setattr(jobs, "LLMClient",
                        lambda cfg: SimpleNamespace(cfg=cfg))
    monkeypatch.setattr(jobs, "Agent",
                        lambda idx, client, cfg: SimpleNamespace(cfg=cfg))

    assert tabs.post("/api/sessions/ghost/profile", {"profile": "local"})[0] == 404
    status, body = tabs.post(f"/api/sessions/{sid}/profile",
                             {"profile": "ghost"})
    assert status == 400 and body["ok"] is False
    status, body = tabs.post(f"/api/sessions/{sid}/profile",
                             {"profile": "local"})
    assert status == 200 and body["ok"] is True
    assert body["profile"] == "local" and body["session_id"] == sid


# -------------------------------------------------------------- lease_wait
def test_status_lease_wait_reflects_live_contention(tabs):
    st = _state("s-leaser")
    assert st.status()["lease_wait"] is False

    mgr = leases.default_lease_manager()
    held = mgr.acquire("holder", LOCAL, "model-a")
    got: dict = {}

    def block():
        try:
            h = mgr.acquire("s-leaser", LOCAL, "model-b", timeout_s=0.0)
            got["ok"] = True
            h.release()
        except BaseException as exc:  # noqa: BLE001
            got["err"] = type(exc).__name__

    thread = threading.Thread(target=block, name="pdc-test-leaser")
    thread.start()
    try:
        assert _wait_until(lambda: mgr.wait_state("s-leaser") is not None, 5.0)
        lw = st.status()["lease_wait"]
        assert lw and lw["waiting"] is True
        assert lw["session_id"] == "s-leaser"
        assert lw["holder_session_id"] == "holder"
        assert lw["holder_model"] == "model-a"
        assert lw["requested_model"] == "model-b"
    finally:
        held.release()
        thread.join(5)
    assert mgr.wait_state("s-leaser") is None
    assert st.status()["lease_wait"] is False


def test_list_summaries_lease_wait_follows_contention(tabs):
    sid = core.REGISTRY.create_session(session_id="tab-lw").session_id
    rows = {r["session_id"]: r for r in core.REGISTRY.list_summaries()}
    assert rows[sid]["lease_wait"] is False
    assert rows[sid]["queue_len"] == 0

    core.REGISTRY.get(sid).enqueue_prompt("parked")
    rows = {r["session_id"]: r for r in core.REGISTRY.list_summaries()}
    assert rows[sid]["queue_len"] == 1


# ------------------------------------------------------------------- TUI
def _tui(tmp_path) -> TuiSession:
    cfg = Config()
    cfg.model = "qwen3-coder"
    cfg.active_profile = "default"
    return TuiSession(tmp_path, cfg, headless=True, width=110, height=30,
                      stdout=io.StringIO())


def test_tui_queue_command_add_list_edit_cancel_clear(tmp_path):
    s = _tui(tmp_path)
    try:
        s.handle_line("/queue add first task")
        s.handle_line("/queue add second task")
        assert [q["text"] for q in s._prompt_queue] == ["first task",
                                                         "second task"]

        s.handle_line("/queue list")
        s.handle_line("/queue edit 1 edited first")
        assert s._prompt_queue[0]["text"] == "edited first"

        s.handle_line("/queue cancel 2")
        assert [q["text"] for q in s._prompt_queue] == ["edited first"]

        s.handle_line("/queue clear")
        assert s._prompt_queue == []
    finally:
        s.close()


def test_tui_queue_badge_and_lease_badge(tmp_path):
    s = _tui(tmp_path)
    try:
        assert s._queue_badge() == ""
        s.queue_add("hello")
        assert "[Q:1]" in s._queue_badge()
        assert s._lease_wait_badge() == ""   # no contention
        s.queue_clear()
        assert s._queue_badge() == ""
    finally:
        s.close()
