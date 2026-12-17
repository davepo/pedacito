"""v0.8.4 GUI/TUI polish (WP-8411).

Hermetic checks for: headless stdin commands piped while a prompt waits
(TUI-01), visible stall status for silent GUI jobs (GUI-01), `latest` trace
resolution (GUI-02), the seamless-preset 2x2 tile preview (GUI-03) and the
campaign Run button plus the takeover hand-off into the Task composer.
"""
# The `gui` fixture is test_gui's server, imported for each test below.
# ruff: noqa: F811
from __future__ import annotations

import io
import json
import re
import sys
import threading
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import events  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs, server  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from test_gui import fake_port, gui  # noqa: F401,E402  (shared server fixtures)

STATIC = Path(__file__).resolve().parents[1] / "pedacito" / "gui" / "static"
LOCALES = Path(__file__).resolve().parents[1] / "pedacito" / "locales"


# ----------------------------------------------------------------- TUI-01 ---

def test_headless_slash_command_piped_during_a_prompt_is_queued_not_dropped(tmp_path):
    # `with` restores the process-global permission broker the session
    # installs; leaking it would flip later tests in the same worker.
    with TuiSession(tmp_path, Config(), headless=True,
                    stdin=io.StringIO("/checkpoints\n/tree\ny\n"),
                    stdout=io.StringIO()) as session:
        assert session._read_answer_line() == "y"
        assert session._headless_pending == ["/checkpoints", "/tree"]


def test_headless_prompt_answer_at_eof_is_empty_and_commands_still_queue(tmp_path):
    with TuiSession(tmp_path, Config(), headless=True,
                    stdin=io.StringIO("/a11y status\n"),
                    stdout=io.StringIO()) as session:
        assert session._read_answer_line() is None
        assert session._headless_pending == ["/a11y status"]


def test_queued_headless_commands_run_in_order_after_the_task(tmp_path):
    out = io.StringIO()
    with TuiSession(tmp_path, Config(), headless=True,
                    stdin=io.StringIO("/quit\n"), stdout=out) as session:
        session._headless_pending.extend(["/keys", "/help"])
        assert session._run_headless() == 0
        text = out.getvalue()
        assert "Pedacito TUI commands" in text       # /help ran
        assert session._headless_pending == []


def test_quit_in_the_queue_keeps_later_commands_visible_not_silent(tmp_path):
    out = io.StringIO()
    with TuiSession(tmp_path, Config(), headless=True,
                    stdin=io.StringIO(""), stdout=out) as session:
        session._headless_pending.extend(["/quit", "/help"])
        session._run_headless()
        text = out.getvalue()
        assert "Pedacito TUI commands" not in text
        assert "not run (session ended before it could start): /help" in text


def test_headless_run_restores_previous_permission_broker_and_close_is_idempotent(
        tmp_path):
    from pedacito import security

    previous = security.permission_handler()
    sentinel = lambda info: (True, "allowed")  # noqa: E731
    security.install_permission_hook(sentinel)
    try:
        session = TuiSession(tmp_path, Config(), headless=True,
                             stdin=io.StringIO("/quit\n"),
                             stdout=io.StringIO())
        assert security.permission_handler() == session._permission_hook
        assert session.run() == 0
        assert security.permission_handler() is sentinel
        # A second close must not clobber the restored broker.
        session.close()
        assert security.permission_handler() is sentinel
    finally:
        security.install_permission_hook(previous)


# ----------------------------------------------------------------- GUI-01 ---

def test_stall_status_flags_a_silent_job_and_clears_when_tokens_flow():
    now = time.time()
    job = core.Job(1, "new", "build")
    job.started = now - 120
    text = jobs.stall_status(job, {"model": "Inkling-2-Mini"}, now)
    assert text.startswith("waiting on model / uncalibrated profile")
    assert "Inkling-2-Mini" in text and "no tokens for" in text

    job.live_tokens = 7
    assert jobs.stall_status(job, {}, now) == ""

    job.live_tokens = 0
    job.live_updated = now - 1
    assert jobs.stall_status(job, {}, now) == ""

    job.live_updated = now - 120
    job.active = False
    assert jobs.stall_status(job, {}, now) == ""


def test_watch_stall_publishes_the_note_and_clears_it_when_the_job_ends(monkeypatch):
    monkeypatch.setattr(jobs, "_STALL_POLL_S", 0.01)
    monkeypatch.setattr(jobs, "STALL_NOTE_AFTER_S", 0.0)
    job = core.Job(2, "task", "t")
    messages: list[str] = []
    published: list[str] = []
    state = types.SimpleNamespace(
        lock=threading.RLock(), llm_call={"model": "m"}, note="",
        bus=types.SimpleNamespace(publish=lambda kind, **kw: published.append(kind)),
        add_message=lambda role, text="", **extra: messages.append(text))
    watcher = threading.Thread(target=jobs._watch_stall, args=(job, state))
    watcher.start()
    deadline = time.time() + 5
    while not messages and time.time() < deadline:
        time.sleep(0.01)
    assert state.note.startswith("waiting on model")
    assert published and set(published) == {"status"}
    job.active = False
    watcher.join(5)
    assert not watcher.is_alive()
    assert state.note == ""


# ----------------------------------------------------------------- GUI-02 ---

def _write_run(root: Path, session_id: str, name: str) -> None:
    d = root / ".pedacito" / events.EVENT_DIR
    d.mkdir(parents=True, exist_ok=True)
    recs = [
        {"t": 1000.0, "kind": "step", "session_id": session_id, "seq": 1,
         "action": "read", "file": "a.py"},
        {"t": 1001.0, "kind": "call", "session_id": session_id, "seq": 2,
         "prompt_tokens": 100, "completion_tokens": 20, "model": "m",
         "provider": "p", "seconds": 0.5},
        {"t": 1002.0, "kind": "exit", "session_id": session_id, "seq": 3,
         "code": 0},
    ]
    (d / name).write_text("".join(json.dumps(r) + "\n" for r in recs),
                          encoding="utf-8")


def test_trace_latest_resolves_to_the_newest_real_run(tmp_path, monkeypatch):
    _write_run(tmp_path, "gui-default", "20260101-000000-1.jsonl")
    state = types.SimpleNamespace(root=tmp_path, session_id="gui-default",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    for q in ({"run": ["latest"]}, {"run": ["last"]}, {}):
        status, payload = server._trace(q)
        assert status == 200 and payload["ok"] is True
        trace = payload["trace"]
        assert trace["run_id"] == "gui-default"
        assert trace["started_at"] > 0
        assert trace["spans"]


def test_trace_latest_prefers_this_session_then_any_session(tmp_path, monkeypatch):
    _write_run(tmp_path, "other-session", "20260102-000000-1.jsonl")
    _write_run(tmp_path, "mine", "20260101-000000-1.jsonl")
    state = types.SimpleNamespace(root=tmp_path, session_id="mine",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    assert server._trace({"run": ["latest"]})[1]["trace"]["run_id"] == "mine"
    state.session_id = "unknown"
    assert server._trace({"run": ["latest"]})[1]["trace"]["run_id"] == "other-session"


def test_trace_latest_with_zero_runs_falls_back_gracefully(tmp_path, monkeypatch):
    state = types.SimpleNamespace(root=tmp_path, session_id="gui-default",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    status, payload = server._trace({"run": ["latest"]})
    assert status == 200 and payload["ok"] is True
    assert payload["trace"]["spans"] == []


# ----------------------------------------------------------------- GUI-03 ---

def test_seamless_preset_checks_the_2x2_tile_preview():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    start = app.index("presetSel.addEventListener('change'")
    handler = app[start:app.index("const profSel", start)]
    assert "tileChk.checked = true" in handler
    assert "paintPreview()" in handler
    assert handler.index("tileChk.checked = true") < handler.index("const current")


# ------------------------------------------------- campaign Run & takeover ---

def test_campaign_view_wires_run_and_the_takeover_hand_off():
    view = (STATIC / "views" / "campaign.js").read_text(encoding="utf-8")
    assert "'/api/campaign/run', { id: c.campaign_id }" in view
    assert "'running', 'paused', 'completed'" in view
    assert "setPromptDraft(tt('takeover_prompt'" in view
    assert "setView('chat')" in view
    assert "PDC.openWsTab('campaign')" in view
    assert "banner_resume" in view


def test_takeover_prompt_carries_the_wp_context_keys():
    text = (LOCALES / "en.json").read_text(encoding="utf-8")
    catalog = json.loads(text)
    prompt = catalog["gui.campaign.takeover_prompt"]
    for placeholder in ("{wp}", "{id}", "{files}", "{worktree}", "{checkpoint}"):
        assert placeholder in prompt
    assert "Resume Campaign" in prompt


def test_new_campaign_labels_exist_in_every_locale():
    keys = ("gui.campaign.act_run", "gui.campaign.done_run",
            "gui.campaign.takeover_prompt")
    for path in sorted(LOCALES.glob("*.json")):
        catalog = json.loads(path.read_text(encoding="utf-8"))
        for key in keys:
            assert catalog.get(key), (path.name, key)
        placeholders = set(re.findall(r"\{\w+\}",
                                      catalog["gui.campaign.takeover_prompt"]))
        assert placeholders == {"{wp}", "{id}", "{files}", "{worktree}",
                                "{checkpoint}"}, path.name


# ---------------------------------------------- GUI-06 / GUI-09 / GUI-07 ---

def test_trace_envelope_mirrors_the_nested_run_identity(tmp_path, monkeypatch):
    _write_run(tmp_path, "gui-default", "20260101-000000-1.jsonl")
    state = types.SimpleNamespace(root=tmp_path, session_id="gui-default",
                                  lock=threading.RLock())
    monkeypatch.setattr(server, "STATE", state)
    status, payload = server._trace({"run": ["latest"]})
    trace = payload["trace"]
    assert status == 200
    assert payload["run"] == trace["run_id"] == "gui-default"
    assert payload["model"] == trace["model"]
    assert payload["provider"] == trace["provider"]
    assert payload["started_at"] == trace["started_at"] > 0


def test_servers_top_level_all_models_loaded_aggregates_every_server(monkeypatch):
    from pedacito import profiler, servers
    from pedacito.gui.routes import servers as servers_routes
    snap = {"vram": {}, "ram": {}}
    monkeypatch.setattr(profiler, "snapshot", lambda **kw: snap)
    monkeypatch.setattr(servers, "hardware_label", lambda mem, states: "hw")
    monkeypatch.setattr(servers, "memory_badge", lambda mem: "hw")
    monkeypatch.setattr(servers, "server_summary", lambda config, memory=None: {
        "ok": True, "servers": [
            {"base_url": "http://a", "all_models_loaded": ["m1", "m2"]},
            {"base_url": "http://b", "all_models_loaded": ["m2", "m3"]}]})
    payload = servers_routes._server_payload(None)
    assert payload["all_models_loaded"] == ["m1", "m2", "m3"]
    assert payload["servers"][0]["all_models_loaded"] == ["m1", "m2"]

    monkeypatch.setattr(servers, "server_summary", lambda config, memory=None: {
        "ok": True, "servers": [{"base_url": "http://a",
                                 "all_models_loaded": []}]})
    assert servers_routes._server_payload(None)["all_models_loaded"] == []


def test_new_build_stamps_the_scaffold_phase_before_the_build(gui, monkeypatch):
    class _Client:
        def __init__(self, cfg):
            self.cfg = cfg
            self.stats = {"calls": 0, "prompt_tokens": 0,
                          "completion_tokens": 0, "cost": 0.0, "seconds": 0.0}
            self.stream_callback = None
            self.echo_stream = False
            self.site = ""

        def check(self, warn=True):
            return ""

        def warmup(self):
            return None

        def cancel(self):
            return None

    seen = {}

    def fake_run_new(root, cfg, client, spec, **kw):
        seen["phase"] = core.STATE.job.stream_phase
        seen["updated"] = core.STATE.job.live_updated
        (Path(root) / "main.py").write_text("x = 1\n", encoding="utf-8")
        return 0

    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(
        'default_profile = "fast"\n\n[universal]\nvram_gb = 8\n\n'
        '[profiles.fast]\nmodel = "fast-model"\ntier = "small"\n',
        encoding="utf-8")
    monkeypatch.setattr(jobs, "LLMClient", _Client)
    monkeypatch.setattr(jobs.scaffold, "run_new", fake_run_new)
    target = gui.tmp / "phase-app"
    status, _ = gui.post("/api/new", {"text": "a tiny app",
                                      "project": str(target),
                                      "build": "build"})
    assert status == 202 and gui.wait_idle(30)
    assert "phase" in seen, gui.get("/api/state")[1]["error"]
    assert seen["phase"] == "scaffold"
    assert seen["updated"] > 0


# ---------------------------------------------------- TUI-07 / TUI-10 ---

def test_theme_on_then_off_in_one_process_persists_off(tmp_path, monkeypatch):
    from pedacito import config as config_mod
    from pedacito import themes
    path = tmp_path / "cfg" / "themes.json"
    monkeypatch.setattr(themes, "THEMES_FILE", path)
    monkeypatch.setattr(config_mod, "USER_CONFIG",
                        tmp_path / "cfg" / "config.toml")
    monkeypatch.delenv("PEDACITO_THEMES_FILE", raising=False)
    assert themes.set_user_high_contrast(True) is True
    assert themes.set_user_high_contrast(False) is False
    assert json.loads(path.read_text(encoding="utf-8"))["high_contrast"] is False
    assert themes.high_contrast_enabled() is False


def test_rapid_concurrent_theme_toggles_leave_a_valid_store(tmp_path, monkeypatch):
    from pedacito import themes
    path = tmp_path / "cfg" / "themes.json"
    monkeypatch.setattr(themes, "THEMES_FILE", path)
    monkeypatch.delenv("PEDACITO_THEMES_FILE", raising=False)
    errors = []

    def toggle(flag):
        try:
            for _ in range(20):
                themes.set_high_contrast(flag)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=toggle, args=(i % 2 == 0,))
               for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["high_contrast"] in (True, False)
    assert not list(path.parent.glob("*.pedacito-tmp"))


def test_status_router_line_says_fallback_when_model2vec_is_missing(
        tmp_path, monkeypatch):
    from pedacito import i18n
    from pedacito import semantic_router as semantic_router_mod
    monkeypatch.setattr(semantic_router_mod, "router_available", lambda: False)
    cfg = Config()
    cfg.semantic_router_enabled = True
    with TuiSession(tmp_path, cfg, headless=True,
                    stdin=io.StringIO(""), stdout=io.StringIO()) as session:
        tr = lambda key, **kw: i18n.t(f"tui.status.{key}", lang="en", **kw)  # noqa: E731
        line = session._router_status_lines(tr)[0]
    assert "fallback -> heuristic" in line
    assert "ON (model2vec)" not in line
    assert i18n.t("tui.status.router_pkg_missing", lang="en") in line


# --------------------------------------------------------- WP-8422 ---

def test_preview_storage_shim_defaults_image_cross_origin():
    assert "OrigImage=window.Image" in server.PREVIEW_STORAGE_SHIM
    assert "crossOrigin='anonymous'" in server.PREVIEW_STORAGE_SHIM


def test_trace_latest_populates_top_level_fields_from_nested_trace(
        gui, monkeypatch):
    from pedacito import trace_store
    with core.STATE.lock:
        core.STATE.root = str(gui.tmp)
    monkeypatch.setattr(
        trace_store, "build_execution_trace",
        lambda *a, **kw: types.SimpleNamespace(
            run_id="r-42", model="", provider="", started_at=0.0,
            routing={"model": "m-nested", "provider": "p-nested"},
            spans=[{"started_at": 1234.5}],
        ))
    monkeypatch.setattr(
        trace_store, "trace_to_dict",
        lambda t: {
            "run_id": "",
            "model": "",
            "provider": "",
            "started_at": 0.0,
            "summary": {"run_id": "r-42", "started_at": 1234.5},
            "routing": t.routing,
            "spans": t.spans,
        })
    status, data = gui.get("/api/trace?run=latest")
    assert status == 200
    assert data["run"] == "r-42"
    assert data["model"] == "m-nested"
    assert data["provider"] == "p-nested"
    assert data["started_at"] == 1234.5


def test_post_api_chat_accepts_text_field(gui, fake_port):
    status, _ = gui.post("/api/settings/setup", {
        "base_url": f"http://127.0.0.1:{fake_port}/v1",
        "model": "fake-model", "vram_gb": "8",
    })
    assert status == 200
    status, data = gui.post("/api/chat", {"text": "hello via text"})
    assert status == 202
    assert data.get("ok") is True
    assert gui.wait_idle(30)


def test_status_formats_model_card_score_on_ten_point_scale(tmp_path):
    cfg = Config()
    cfg._card = {"measured": {"overall": 1.0}}
    out_buf = io.StringIO()
    with TuiSession(tmp_path, cfg, headless=True,
                    stdin=io.StringIO("/status\n"), stdout=out_buf) as session:
        session.run()
    out = out_buf.getvalue()
    assert "10.0 / 10" in out
    assert "1.0 / 10" not in out

