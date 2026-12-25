"""WP-9704: watchdog accuracy, event-log integrity and local transcript hygiene.

Repros S5 (pre-run route-escalation/permission wait must not emit a false stall
banner and elapsed idle seconds must be honest), S6 (sequential runs + index +
calibrate emit matched run_start/finish pairs with the correct run_id/model and
sessions.db turns carry model/profile), and S7 (local threads/sessions/logs/DB
keep user filesystem paths while redacting secrets; debug-report masks both).
"""
from __future__ import annotations

import json
import threading
import time
import types
from pathlib import Path

from pedacito import autopsy, events, export, safety, workspace
from pedacito import session_store
from pedacito.config import Config
from pedacito.gui import core, jobs


def _wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


# --------------------------------------------------------------------- S5 ---
def test_waiting_on_human_covers_route_escalation_and_all_modal_states():
    assert jobs._waiting_on_human(types.SimpleNamespace(
        pending_permission={"id": "perm-1"})) is True
    assert jobs._waiting_on_human(types.SimpleNamespace(
        _perm_slots={("s", "perm-1"): {}})) is True
    assert jobs._waiting_on_human(types.SimpleNamespace(
        permission_decision={"decision": "ask"})) is True
    assert jobs._waiting_on_human(types.SimpleNamespace(
        pending_confirmation={"kind": "route_escalation"})) is True
    assert jobs._waiting_on_human(types.SimpleNamespace(question_mid=3)) is True
    assert jobs._waiting_on_human(types.SimpleNamespace(_answers={1: {}})) is True
    assert jobs._waiting_on_human(types.SimpleNamespace(
        review=types.SimpleNamespace(outcome=""))) is True
    assert jobs._waiting_on_human(types.SimpleNamespace(
        review_queue=types.SimpleNamespace(pending_reviews=lambda: [1]))) is True
    assert jobs._waiting_on_human(types.SimpleNamespace()) is False


def test_stall_status_requires_in_flight_call_and_reports_accurate_idle():
    now = 10_000.0
    job = core.Job(1, "task", "t")
    job.started = now - 200.0
    # No LLM request in flight yet (pre-run route escalation / local work).
    assert jobs.stall_status(job, {}, now) == ""
    # An in-flight call that started 50s ago reports 50s, not job age (200s).
    text = jobs.stall_status(
        job, {"model": "m-test", "started": now - 50.0}, now)
    assert "no tokens for 50s" in text
    assert "m-test" in text


def test_watch_stall_silent_during_human_wait_and_clears_immediately(monkeypatch):
    monkeypatch.setattr(jobs, "_STALL_POLL_S", 0.01)
    monkeypatch.setattr(jobs, "STALL_NOTE_AFTER_S", 0.0)
    now = time.time()
    job = core.Job(2, "task", "t")
    job.started = now - 120.0
    job.stall_reset_at = now
    msgs: list[dict] = []
    published: list[str] = []
    state = types.SimpleNamespace(
        lock=threading.RLock(), note="", pending_permission={"id": "p1"},
        llm_call={"model": "m", "started": now - 120.0},
        bus=types.SimpleNamespace(publish=lambda kind, **kw: published.append(kind)),
        add_message=lambda role, text="", **extra: (
            msgs.append({"id": 1, "role": role, "text": text, **extra})
            or msgs[-1]),
        set_message=lambda mid, **fields: next(
            (m.update(fields) for m in msgs if m["id"] == mid), None),
        messages=msgs,
    )
    watcher = threading.Thread(target=jobs._watch_stall, args=(job, state))
    watcher.start()
    time.sleep(0.06)
    assert state.note == ""              # parked on permission -> no banner
    assert not any(m.get("kind") == "stall" for m in msgs)

    # Leaving the human wait starts an actual silent call -> notice appears.
    state.pending_permission = None
    assert _wait_until(lambda: state.note.startswith("waiting on model"))
    assert any(m.get("kind") == "stall" and m.get("text") for m in msgs)

    # Finish/cancel/error clears the note and the in-place stall row at once.
    job.active = False
    job.done_event.set()
    watcher.join(5)
    assert not watcher.is_alive()
    assert state.note == ""
    assert all(not m.get("text") for m in msgs if m.get("kind") == "stall")


def test_state_end_job_clears_stall_note_and_row():
    st = core.State(session_id="wp9704-clear", load_global_threads=False)
    job = st.begin_job("task", "stall clear")
    assert job is not None
    with st.lock:
        st.note = "waiting on model / uncalibrated profile (m): no tokens for 60s."
    msg = st.add_message("system", "stalled", kind="stall")
    assert msg["id"]
    st.end_job(job, error="boom")
    assert st.note == ""
    row = next(m for m in st.messages if m.get("id") == msg["id"])
    assert row.get("text") == ""


# --------------------------------------------------------------------- S6 ---
def _event_records(root: Path) -> list[dict]:
    out: list[dict] = []
    for path in sorted((root / ".pedacito" / "events").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def test_sequential_runs_and_index_emit_matched_run_start_finish(tmp_path):
    st = core.State(session_id="wp9704-s6", load_global_threads=False)
    st.root = tmp_path
    cfg = Config()
    cfg.model = "target-model-x"
    cfg.active_profile = "target-profile-x"
    cfg.provider = "target-provider-x"
    st.cfg = cfg
    st.client = types.SimpleNamespace(close=lambda: None)
    try:
        def fail_worker(job):
            raise RuntimeError("boom")

        j1 = jobs.spawn("task", "fail", fail_worker, _target_state=st)
        assert j1 is not None and j1.thread is not None
        j1.thread.join(10)
        assert _wait_until(lambda: not j1.active)

        j2 = jobs.spawn("task", "ok", lambda job: None, _target_state=st)
        assert j2 is not None and j2.thread is not None
        j2.thread.join(10)
        assert _wait_until(lambda: not j2.active)

        j3 = jobs.spawn("index", "index", lambda job: None, _target_state=st)
        assert j3 is not None and j3.thread is not None
        j3.thread.join(10)
        assert _wait_until(lambda: not j3.active)
    finally:
        st.root = None

    recs = _event_records(tmp_path)
    starts = [r for r in recs if r.get("kind") == "run_start"
              and r.get("run_id") in {j1.run_id, j2.run_id, j3.run_id}]
    finishes = [r for r in recs if r.get("kind") == "finish"
                and r.get("run_id") in {j1.run_id, j2.run_id, j3.run_id}]
    assert len(starts) == 3 and len(finishes) == 3
    for job in (j1, j2, j3):
        s = [r for r in starts if r.get("run_id") == job.run_id]
        f = [r for r in finishes if r.get("run_id") == job.run_id]
        assert len(s) == 1 and len(f) == 1
        assert s[0].get("model") == f[0].get("model") == "target-model-x"
        assert f[0].get("session_id") == job.run_id
        assert f[0].get("ok") is (job is not j1)
        assert f[0].get("stop_reason")
    # No finish event may carry another run's session_id/run_id.
    run_ids = {j1.run_id, j2.run_id, j3.run_id}
    for f in finishes:
        assert f.get("session_id") not in (run_ids - {f.get("run_id")})


def test_stale_session_event_adapter_never_leaks_previous_run_id(tmp_path):
    from pedacito import session_ctx
    log = events.EventLog(tmp_path, keep=5)
    old_bus = events.SessionEventBus("old-run", sink=log)
    stale_adapter = events._SessionEventAdapter(
        log, session_id="gui-tab", bus=old_bus)
    old_bus.close()

    new_bus = events.SessionEventBus("new-run", sink=log)
    ctx = session_ctx.SessionContext(
        session_id="gui-tab", root=tmp_path, event_bus=new_bus)
    with session_ctx.use_session(ctx):
        stale_adapter.emit("finish", ok=True, stop_reason="completed")
    rec = json.loads(log.path.read_text(encoding="utf-8").splitlines()[-1])
    assert rec["kind"] == "finish"
    assert rec["session_id"] == "new-run"
    assert rec["session_id"] != "old-run"


def test_calibrate_emits_matched_finish_with_stop_reason(tmp_path, monkeypatch):
    messages: list[dict] = []

    class FakeState:
        lock = threading.RLock()
        root = tmp_path

        def __init__(self, current_cfg):
            self.cfg = current_cfg

        def add_message(self, role, text="", **extra):
            msg = {"role": role, "text": text, **extra}
            messages.append(msg)
            return msg

    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "probe-model-x"
    cfg.provider = "probe-provider-x"
    cfg.active_profile = "probe-profile-x"
    monkeypatch.setattr(jobs, "STATE", FakeState(cfg))
    from pedacito import config as config_mod
    from pedacito import modelcard
    monkeypatch.setattr(config_mod, "load",
                        lambda **kw: cfg)
    from pedacito.gui import settings_api
    monkeypatch.setattr(settings_api, "hosted_profile_error",
                        lambda name: "")
    monkeypatch.setattr(jobs, "_profile_is_image_model", lambda c, **kw: False)

    class FakeClient:
        def __init__(self, c):
            self.cfg = c
            self.cancel_event = None

        def check(self, warn=False):
            return ""

        def warmup(self):
            return None

    monkeypatch.setattr(jobs, "LLMClient", FakeClient)
    monkeypatch.setattr(modelcard, "calibrate",
                        lambda client, c, **kw: {
                            "model": c.model, "measured": {"overall": 1.0}})
    monkeypatch.setattr(modelcard, "save_card",
                        lambda card: tmp_path / "card.json")
    monkeypatch.setattr(modelcard, "apply", lambda c: None)
    from pedacito import leases as leases_mod

    class FakeLease:
        def release(self):
            return None

    monkeypatch.setattr(
        leases_mod.default_lease_manager(), "acquire",
        lambda *a, **kw: FakeLease())
    monkeypatch.setattr(
        "pedacito.llm.diagnostics.verified_unload_model",
        lambda *a, **kw: None)

    job = core.Job(9, "calibrate", "calibrating")
    job.run_id = "wp9704-calibrate-run"
    jobs.run_calibrate(job, {"profile": "probe-profile-x", "mode": "quick"})
    recs = [r for r in _event_records(tmp_path)
            if r.get("run_id") == "wp9704-calibrate-run"]
    starts = [r for r in recs if r.get("kind") == "run_start"]
    finishes = [r for r in recs if r.get("kind") == "finish"]
    assert len(starts) == 1 and len(finishes) == 1
    assert starts[0]["model"] == finishes[0]["model"] == "probe-model-x"
    assert finishes[0]["ok"] is True
    assert finishes[0].get("stop_reason")


def test_gui_session_store_turns_carry_model_and_profile(tmp_path):
    st = core.State(session_id="wp9704-meta", load_global_threads=False)
    st.set_root(tmp_path)
    cfg = Config()
    cfg.model = "qwen-meta-model"
    cfg.active_profile = "qwen-meta-profile"
    with st.lock:
        st.cfg = cfg
    tid = st.thread_id
    try:
        st.add_message("user", "hello")
        st.add_message("assistant", "world")
        sid = st.threads[tid]["session_store_id"]
        with session_store.SessionStore(tmp_path) as store:
            turns = store.list_turns(sid)
            assert len(turns) == 2
            assert all(t.model == "qwen-meta-model" for t in turns)
            assert all(t.profile == "qwen-meta-profile" for t in turns)
    finally:
        st.delete_thread(tid)


# --------------------------------------------------------------------- S7 ---
def test_local_surfaces_keep_paths_redact_secrets_and_debug_report_masks_both(
        tmp_path):
    private = "/mnt/hdd/projects/reference/"
    secret = "sk-secret-canary-12345"
    text = f"inspect {private} using {secret}"

    # safety scope helpers
    assert safety.redact_secrets_only(text) == f"inspect {private} using [REDACTED]"
    assert private not in safety.redact_for_export(text)
    assert secret not in safety.redact_for_export(text)
    assert private not in export.scrub(text)
    assert secret not in export.scrub(text)

    # 1) local GUI thread JSON
    st = core.State(session_id="wp9704-s7", load_global_threads=False)
    st.set_root(tmp_path)
    tid = st.thread_id
    st.add_message("user", text)
    thread_json = core.threads_dir(tmp_path).joinpath(tid + ".json").read_text(
        encoding="utf-8")
    assert private in thread_json and secret not in thread_json
    # 2) legacy session markdown
    session_md = workspace.write_session(
        tmp_path, text, [f"read {private}"], f"reply {secret} {private}",
        [], None, "20260101-000000")
    md = session_md.read_text(encoding="utf-8")
    assert private in md and secret not in md
    # 3) .pedacito/log.txt
    workspace.log_event(tmp_path, text)
    log_txt = workspace.run_log_path(tmp_path).read_text(encoding="utf-8")
    assert private in log_txt and secret not in log_txt
    # 4) sessions.db turns_fts
    sid = st.threads[tid]["session_store_id"]
    with session_store.SessionStore(tmp_path) as store:
        turns = store.list_turns(sid)
        assert private in turns[0].content
        assert secret not in turns[0].content
        hits = store.search("reference")
        assert hits and any(h.session_id == sid for h in hits)
        assert store.search("canary") == []
    st.delete_thread(tid)

    # debug-report masks BOTH the private path and the secret.
    packet = autopsy.collect_debug_packet(tmp_path)
    report = autopsy.synthesize_debug_report(packet, use_model=False)
    assert private not in report.markdown
    assert secret not in report.markdown


def test_short_secret_in_gui_thread_title_and_rename_is_redacted(tmp_path):
    st = core.State(session_id="wp9704-title", load_global_threads=False)
    st.set_root(tmp_path)
    tid = st.thread_id
    try:
        # Secret is within the 48-char title truncation window.
        st.add_message("user", "check sk-canary-9999 now")
        data = core.threads_dir(tmp_path).joinpath(tid + ".json").read_text(
            encoding="utf-8")
        assert "sk-canary-9999" not in data
        assert "sk-canary-9999" not in st.threads[tid]["title"]
        assert "sk-canary-9999" not in str(st.threads_summary())
        # A hand-typed rename (up to 120 chars) must scrub secrets too.
        renamed = st.rename_thread(
            tid, "Debug sk-secret-canary-12345 at /mnt/hdd/projects/reference/")
        assert renamed and "sk-secret-canary-12345" not in renamed
        assert "/mnt/hdd/projects/reference/" in renamed
        data = core.threads_dir(tmp_path).joinpath(tid + ".json").read_text(
            encoding="utf-8")
        assert "sk-secret-canary-12345" not in data
        assert "/mnt/hdd/projects/reference/" in data
    finally:
        st.delete_thread(tid)


def test_legacy_thread_json_with_secret_title_is_scrubbed_on_load(tmp_path):
    import json as _json
    st = core.State(session_id="wp9704-legacy", load_global_threads=False)
    st.set_root(tmp_path)
    tid = st.thread_id
    try:
        st.add_message("user", "hello")
        path = core.threads_dir(tmp_path).joinpath(tid + ".json")
        data = _json.loads(path.read_text(encoding="utf-8"))
        data["title"] = "legacy sk-canary-9999 /mnt/hdd/projects/reference/"
        path.write_text(_json.dumps(data), encoding="utf-8")
        loaded = core.read_thread_file(path)
        assert loaded and "sk-canary-9999" not in loaded["title"]
        assert "/mnt/hdd/projects/reference/" in loaded["title"]
        # Tab-bar summary also scrubs an already-in-memory raw title.
        reg = core.SessionRegistry(default_id="wp9704-reg")
        rst = reg.default()
        rst.set_root(tmp_path)
        with rst.lock:
            rst.threads[rst.thread_id]["title"] = (
                "raw sk-secret-canary-12345 /mnt/hdd/projects/reference/")
        summaries = reg.list_summaries()
        assert len(summaries) == 1
        assert "sk-secret-canary-12345" not in summaries[0]["title"]
        assert "/mnt/hdd/projects/reference/" in summaries[0]["title"]
        rst.delete_thread(rst.thread_id)
        rst.bus.close()
    finally:
        st.delete_thread(tid)


def test_shareable_session_exports_mask_private_paths_and_secrets(tmp_path):
    import json as _json
    from pedacito.gui.routes import sessions as session_routes

    private = "/mnt/hdd/projects/reference/app.py"
    secret = "sk-secret-canary-12345"
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(
            title=f"edit {private} {secret}", mode="gui")
        store.append_turn(
            sess.session_id, "user",
            f"inspect {private} using {secret}",
            metadata={"path": private, "note": secret})
        # Local storage keeps the path and scrubs the secret.
        turns = store.list_turns(sess.session_id)
        assert private in turns[0].content
        assert secret not in turns[0].content
        # Export JSONL scrubs BOTH path and secret.
        out = store.export_jsonl(sess.session_id)
        blob = out.read_text(encoding="utf-8")
        assert private not in blob and secret not in blob
        # Distilled summary (outbound to another model) scrubs both.
        distilled = store.distill_summary(sess.session_id)
        assert private not in distilled["summary"]
        assert secret not in distilled["summary"]
        assert private not in distilled["title"]
        assert secret not in distilled["title"]
        # GUI session export route renderer scrubs both in md and json.
        sess = store.get_session(sess.session_id)
        turns = store.list_turns(sess.session_id)
        for fmt in ("md", "json"):
            rendered = session_routes._render_export(sess, turns, fmt)
            assert private not in rendered
            assert secret not in rendered
            if fmt == "json":
                assert _json.loads(rendered)["turns"]


def test_secret_scanner_does_not_corrupt_benign_dash_words_or_paths():
    from pedacito import security

    benign = ("/mnt/hdd/projects/task-12345678/app.py "
              "/mnt/hdd/projects/flask-app-2026/main.py "
              "task-20260101 disk-00001234 mask-12345678")
    assert safety.redact_secrets_only(benign) == benign
    assert security.redact_secrets_in_text(benign) == benign
    assert security.scan_text_for_secrets(benign) == []
    # Real short canaries still redact.
    assert "sk-canary-9999" not in safety.redact_secrets_only(
        "key sk-canary-9999")
    assert "sk-secret-canary-12345" not in safety.redact_secrets_only(
        "key sk-secret-canary-12345")
    # Colon-prefixed private paths are masked on export surfaces.
    colon_path = f"error:{'/mnt/hdd/projects/reference/app.py'}"
    cleaned = safety.redact_for_export(colon_path)
    assert "/mnt/hdd/projects/reference/app.py" not in cleaned


def test_cli_session_mirror_identity_updates_after_switch(tmp_path):
    from pedacito.cli.dispatch import _SessionMirror

    mirror = _SessionMirror(
        tmp_path, "chat", "", model="model-a", profile="profile-a").start()
    try:
        mirror.new_user_turn("first")
        mirror.turn("assistant", "reply a")
        mirror.set_identity(model="model-b", profile="profile-b")
        mirror.new_user_turn("second")
        mirror.turn("assistant", "reply b")
        with session_store.SessionStore(tmp_path) as store:
            turns = store.list_turns(mirror.session_id)
            assert [(t.model, t.profile) for t in turns] == [
                ("model-a", "profile-a"), ("model-a", "profile-a"),
                ("model-b", "profile-b"), ("model-b", "profile-b"),
            ]
    finally:
        mirror.close()


def test_gui_interleaved_task_finish_becomes_task_finish():
    from pedacito import interleaved

    emitted: list[tuple[str, dict]] = []

    class _Events:
        def emit(self, kind, **fields):
            emitted.append((kind, fields))

    loop = object.__new__(interleaved._Loop)
    loop.cfg = types.SimpleNamespace(
        _gui_job_run=object(), model="m", provider="p",
        active_profile="prof")
    loop.agent = types.SimpleNamespace(events=_Events())
    loop.on_event = None
    loop._action_recorder = None
    loop.result = types.SimpleNamespace(turns=1)
    fake_job = core.Job(1, "task", "t")
    loop.cfg._gui_job_run = fake_job
    loop.emit("finish", ok=False, stop_reason="no_progress", summary="done",
              model="m", provider="p", profile="prof", error="stuck")
    assert emitted and emitted[-1][0] == "task_finish"
    assert emitted[-1][1]["model"] == "m"
    assert fake_job.last_task_ok is False
    assert fake_job.last_task_stop_reason == "no_progress"
    # State keeps task_finish diagnostics in the interleaved feed.
    st = core.State(session_id="wp9704-taskfinish", load_global_threads=False)
    st._note_interleaved("task_finish", emitted[-1][1])
    assert st.interleaved[-1]["kind"] == "task_finish"
    assert st.interleaved[-1]["ok"] is False
    assert st.interleaved[-1]["stop_reason"] == "no_progress"


def test_failed_task_result_makes_terminal_finish_ok_false(tmp_path):
    st = core.State(session_id="wp9704-finish-verdict",
                    load_global_threads=False)
    st.root = tmp_path
    cfg = Config()
    cfg.model = "model-v"
    cfg.active_profile = "profile-v"
    cfg.provider = "provider-v"
    st.cfg = cfg
    st.client = types.SimpleNamespace(close=lambda: None)
    try:
        def failed_task(job):
            job.last_task_ok = False
            job.last_task_stop_reason = "no_progress"
            job.last_task_error = "stuck"
        job = jobs.spawn("task", "fail-verdict", failed_task, _target_state=st)
        assert job is not None and job.thread is not None
        job.thread.join(10)
        assert _wait_until(lambda: not job.active)
    finally:
        st.root = None
    finishes = [r for r in _event_records(tmp_path)
                if r.get("kind") == "finish"
                and r.get("run_id") == job.run_id]
    assert len(finishes) == 1
    assert finishes[0]["ok"] is False
    assert finishes[0]["stop_reason"] == "no_progress"
    assert finishes[0]["model"] == "model-v"
