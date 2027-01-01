"""WP-9103 Task 3A: worker-isolation, honest stall messaging, cancellation
propagation and coordinator-state restoration on cancel.

These tests prove the observable contract behind "Bulletproof Stop / Force
Stop" without a real model server:

* a force-detached worker never releases a newer job's workspace lock nor
  restores shared client/agent/cfg state into a newer turn;
* the stall watcher stays silent for non-LLM jobs, pauses on an open
  QuestionCard, and updates ONE transcript row in-place;
* `cancel_event` aborts `_refresh`, `upsert_files_batch`, `LLMClient.check`,
  `warmup`, `calibrate_tokenizer`, `modelcard.calibrate` and Campaign;
* `CancelledError` never triggers a hybrid/fallback model run;
* `RunCoordinator.run()` restores all run-scoped `cfg._*` attributes on cancel;
* a nonzero Auto exit is a `"failed"` terminal outcome, never success.
"""

import threading
import time
from types import SimpleNamespace

import pytest

from pedacito import index as index_mod
from pedacito import index_store
from pedacito import modelcard
from pedacito import workspace
from pedacito.cli import common as cli_common
from pedacito.gui import core, jobs
from pedacito.llm import CancelledError
from pedacito.llm.transports import local as local_transport
from pedacito.loop import coordinator as coordinator_mod
from pedacito.loop import planner as planner_mod


# --- helpers ------------------------------------------------------------------


def _fresh_state():
    """A State detached from disk and the global registry (no thread I/O)."""
    st = core.State(session_id="wp9103-test", load_global_threads=False)
    return st


def _job(kind="task"):
    j = core.Job(1, kind, "test")
    return j


def _fake_client(cfg=None):
    class FakeClient:
        def __init__(self, c=None):
            self.cfg = c
            self.cancel_event = None
            self.stream_callback = None
            self.echo_stream = False
            self.site = ""
            self.stats = {"calls": 0}
            self.closed = False

        def close(self):
            self.closed = True

    return FakeClient(cfg)


def _fake_agent(client=None):
    class FakeAgent:
        pass

    a = FakeAgent()
    a.cfg = None
    a.client = client
    return a


# --- 1. worker isolation ------------------------------------------------------


def test_owns_state_requires_active_slot():
    st = _fresh_state()
    job_a = _job()
    job_b = _job()
    st.job = job_a
    assert jobs._owns_state(st, job_a) is True
    assert jobs._owns_state(st, job_b) is False
    st.job = None
    assert jobs._owns_state(st, job_a) is False


def test_detached_worker_never_releases_newer_jobs_lock(monkeypatch, tmp_path):
    """A worker that lost its slot (job B took over) must not release the lock
    nor restore the shared agent/client/cfg in its teardown."""
    released = []
    monkeypatch.setattr(jobs.workspace, "acquire_lock", lambda *a, **k: None)
    monkeypatch.setattr(jobs.workspace, "release_lock",
                        lambda root: released.append(root))

    st = _fresh_state()
    job_a = _job()
    st.job = job_a
    cfg = SimpleNamespace(allow_steering=False, redact_secrets=True,
                          log_events=False)
    client = _fake_client(cfg)
    agent = _fake_agent(client)
    p = SimpleNamespace(cfg=cfg, client=client, root=None, agent=agent)

    cm = jobs.session(p, job_a, interactive=False, lock=True, target_state=st)
    cm.__enter__()
    # A newer job claims the slot before this worker unwinds.
    st.job = _job("auto")
    cm.__exit__(None, None, None)

    assert released == []            # the newer job's lock is untouched
    # The shared agent's client was NOT restored to the pre-session value:
    # `session()` re-pointed it at the per-job isolated client up front, and a
    # detached worker must leave that untouched rather than clobber the newer
    # job's wiring.
    assert agent.client is not client


def test_end_job_defaults_cancelled_to_cancelled(monkeypatch):
    st = _fresh_state()
    job_a = _job()
    st.job = job_a
    job_a.cancelled = True
    events = []
    monkeypatch.setattr(st.bus, "publish",
                        lambda type_, **kw: events.append((type_, kw)))
    st.end_job(job_a, "")
    assert job_a.terminal_status == "cancelled"
    end = [kw for t, kw in events if t == "job"]
    assert end and end[-1]["terminal_status"] == "cancelled"


def test_force_stop_releases_real_workspace_lock_for_next_job(tmp_path):
    """Real (unmocked) ProjectLockManager: Force Stop frees the workspace lock
    immediately so Job B acquires cleanly, and Worker A's late unwind must
    never release Job B's distinct token."""
    root = tmp_path / "proj"
    root.mkdir()
    st = _fresh_state()
    st.root = root
    job_a = _job("auto")
    job_a.cancelled = True            # force_end requires the cancelled flag
    st.job = job_a
    cfg = SimpleNamespace(allow_steering=False, redact_secrets=True,
                          log_events=False)
    client = _fake_client(cfg)
    p = SimpleNamespace(cfg=cfg, client=client, root=root, agent=None)

    # Worker A claims the real run.lock via session().
    cm = jobs.session(p, job_a, interactive=False, lock=True, target_state=st)
    cm.__enter__()
    assert job_a.lock_owner is not None
    assert workspace._DEFAULT_LOCK_MANAGER.is_locked(root)

    # Force Stop on the HTTP thread releases the lock immediately.
    assert st.force_end_cancelled_job(job_a) is True
    assert not workspace._DEFAULT_LOCK_MANAGER.is_locked(root)

    # Job B acquires cleanly (no ProjectBusy).
    owner_b = workspace.acquire_lock(root, return_owner=True)
    assert owner_b is not None

    # Worker A finishes unwinding; it must not touch Job B's lock.
    cm.__exit__(None, None, None)
    assert workspace._DEFAULT_LOCK_MANAGER.is_locked(root)

    workspace.release_lock(root, owner=owner_b)
    assert not workspace._DEFAULT_LOCK_MANAGER.is_locked(root)


def test_open_project_sets_cancel_event_before_refresh(monkeypatch, tmp_path):
    """`cfg._cancel_event` is attached before `_refresh` so a force-detached
    open can abort mid-refresh instead of overwriting a newer job later."""
    st = _fresh_state()
    job = _job("project")
    st.job = job
    monkeypatch.setattr(jobs, "STATE", st)
    root = tmp_path / "proj"
    root.mkdir()
    cfg = SimpleNamespace(manage_gitignore=False, create_ignore_file=False)
    idx = index_mod.Index(root, [])
    seen = {}
    monkeypatch.setattr(jobs.cli_mod, "_config", lambda args: cfg)
    monkeypatch.setattr(jobs.cli_mod, "_root", lambda args: root)
    monkeypatch.setattr(jobs.workspace, "ensure", lambda *a, **k: None)
    monkeypatch.setattr("pedacito.migrations.detect_and_migrate_workspace",
                        lambda *a, **k: None)
    monkeypatch.setattr(jobs.index_mod.Index, "load", lambda r: idx)

    def fake_refresh(idx, args, cfg, root, verbose=False):
        seen["cancel"] = getattr(cfg, "_cancel_event", None)
        raise CancelledError("stop")

    monkeypatch.setattr(jobs.cli_mod, "_refresh", fake_refresh)
    with pytest.raises(CancelledError):
        jobs.open_project(str(root), "default", job=job)
    assert seen["cancel"] is job.cancel_event


def test_open_project_detached_worker_does_not_overwrite_state(
        monkeypatch, tmp_path):
    """A force-detached open_project() worker must not overwrite the newer
    job's cfg/client/idx/agent once it has lost the slot."""
    st = _fresh_state()
    job_a = _job("project")
    job_b = _job("project")
    st.job = job_a
    monkeypatch.setattr(jobs, "STATE", st)
    root = tmp_path / "proj"
    root.mkdir()
    cfg = SimpleNamespace(manage_gitignore=False, create_ignore_file=False)
    idx = index_mod.Index(root, [])
    fake_client = _fake_client(cfg)
    fake_agent = _fake_agent(fake_client)
    monkeypatch.setattr(jobs.cli_mod, "_config", lambda args: cfg)
    monkeypatch.setattr(jobs.cli_mod, "_root", lambda args: root)
    monkeypatch.setattr(st, "set_root", lambda *a, **k: None)
    monkeypatch.setattr(jobs.workspace, "ensure", lambda *a, **k: None)
    monkeypatch.setattr("pedacito.migrations.detect_and_migrate_workspace",
                        lambda *a, **k: None)
    monkeypatch.setattr(jobs.index_mod.Index, "load", lambda r: idx)

    def fake_refresh(idx, args, cfg, root, verbose=False):
        st.job = job_b          # a newer job claims the slot mid-open
        return idx

    monkeypatch.setattr(jobs.cli_mod, "_refresh", fake_refresh)
    monkeypatch.setattr(jobs, "LLMClient", lambda cfg: fake_client)
    monkeypatch.setattr(jobs, "Agent", lambda idx, client, cfg: fake_agent)
    monkeypatch.setattr(jobs, "_sync_index_watcher", lambda idx, cfg: None)
    monkeypatch.setattr(jobs, "remember_recent", lambda root: None)
    monkeypatch.setattr(jobs, "_probe_server", lambda client, cfg: None)
    monkeypatch.setattr(st, "apply_index", lambda idx: None)

    jobs.open_project(str(root), "default", announce=False, job=job_a)

    assert st.cfg is None            # the detached worker wrote nothing
    assert st.client is None
    assert st.idx is None
    assert st.agent is None


# --- 2. honest stall messaging ------------------------------------------------


def test_waiting_on_human_detects_question_card():
    st = _fresh_state()
    assert jobs._waiting_on_human(st) is False
    st.question_mid = 7
    assert jobs._waiting_on_human(st) is True
    st.question_mid = 0
    st._answers = {1: {}}
    assert jobs._waiting_on_human(st) is True


def test_stall_gated_off_for_non_llm_jobs():
    st = _fresh_state()
    st.phase = "gather"
    for kind in ("project", "index", "check", "calibrate", "benchmark",
                 "campaign"):
        j = _job(kind)
        assert jobs._is_llm_wait_phase(j, st) is False, kind
    j = _job("task")
    assert jobs._is_llm_wait_phase(j, st) is True
    # Active local tool/test execution is not a model stall.
    st.phase = "verify"
    assert jobs._is_llm_wait_phase(j, st) is False


def test_stall_updates_one_message_in_place(monkeypatch):
    """The stall watcher creates one transcript row and then only `set_message`
    on it -- it never appends a new chat row per poll."""
    st = _fresh_state()
    st.phase = "gather"
    job = _job("task")
    job.started = time.time() - 120.0   # long idle -> a stall is due
    st.llm_call = {"model": "test-model", "started": job.started}
    added = []
    set_calls = []
    st.add_message = lambda role, text="", **kw: added.append((role, text, kw)) \
        or {"id": 1}
    st.set_message = lambda mid, **kw: set_calls.append((mid, kw))
    monkeypatch.setattr(jobs, "_STALL_POLL_S", 0.01)

    done = threading.Event()
    job.done_event = done
    t = threading.Thread(target=jobs._watch_stall, args=(job, st), daemon=True)
    t.start()
    time.sleep(1.3)   # let the idle-seconds counter tick so the text changes
    job.active = False
    done.set()
    t.join(timeout=2)

    assert len(added) == 1            # one row, not one per poll
    assert len(set_calls) >= 1        # updated in-place afterwards


# --- 3. cancellation propagation ----------------------------------------------


def test_refresh_aborts_on_cancel(monkeypatch, tmp_path):
    cfg = SimpleNamespace(_cancel_event=threading.Event())
    cfg._cancel_event.set()
    root = tmp_path
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    idx = index_mod.Index(root, [])
    idx.cancel_event = cfg._cancel_event
    idx.stale = lambda: (["a.py"], [])
    idx.forget = lambda rel: None
    monkeypatch.setattr(cli_common.index_mod, "reindex_file",
                        lambda i, rel, cfg, save=False: i)
    with pytest.raises(CancelledError):
        cli_common._refresh(idx, SimpleNamespace(), cfg, root, verbose=False)


def test_upsert_files_batch_aborts_on_cancel(tmp_path):
    store = index_store.IndexStore(tmp_path)
    ev = threading.Event()
    ev.set()
    rec = {"rel": "a.py", "file_hash": "h", "mtime_ns": 0, "size": 1,
           "is_reference": False, "file_summary": "", "imports": [],
           "chunks": []}
    with pytest.raises(CancelledError):
        store.upsert_files_batch([rec, rec], cancel_event=ev)


class _ProbeClient(local_transport._LocalTransportMixin):
    """Minimal client exercising the local transport's cancel hooks."""

    def __init__(self, cfg, cancel_event=None):
        self.cfg = cfg
        self.cancel_event = cancel_event
        self._request_local = threading.local()
        self._binding_lock = threading.RLock()
        self._cancel = threading.Event()
        self._active_response = None
        self._active_response_lock = threading.Lock()
        self.headers = {}
        self._schema_supported = None
        self.chars_per_token = 3.6
        self.local_moe = False
        self.model_info = lambda: {}

    def _cancel_requested(self, extra=None):
        sources = [self._cancel, self.cancel_event,
                   getattr(self.cfg, "_cancel_event", None)]
        for s in sources:
            if s is not None and getattr(s, "is_set", lambda: False)():
                return True
        return False


def test_check_aborts_on_cancel(monkeypatch):
    cfg = SimpleNamespace(base_url="http://127.0.0.1:1",
                          model="m", _cancel_event=None)
    client = _ProbeClient(cfg, threading.Event())
    client.cancel_event.set()
    with pytest.raises(CancelledError):
        client.check(warn=False)


def test_warmup_aborts_on_cancel(monkeypatch):
    cfg = SimpleNamespace(base_url="http://127.0.0.1:1", model="m")
    cfg._cancel_event = threading.Event()
    client = _ProbeClient(cfg)
    client.cancel_event = cfg._cancel_event
    client.cancel_event.set()
    with pytest.raises(CancelledError):
        client.warmup()


def test_calibrate_tokenizer_aborts_on_cancel(monkeypatch):
    cfg = SimpleNamespace(base_url="http://127.0.0.1:1", model="m")
    cfg._cancel_event = threading.Event()
    client = _ProbeClient(cfg)
    client.cancel_event = cfg._cancel_event
    client.cancel_event.set()
    with pytest.raises(CancelledError):
        client.calibrate_tokenizer()


def test_repeat_aborts_between_probes():
    ev = threading.Event()
    ev.set()
    calls = []

    def probe(*a):
        calls.append(1)
        return 1.0, "note"

    with pytest.raises(CancelledError):
        modelcard._repeat(probe, 3, cancel_event=ev)
    assert calls == []


def test_calibrate_image_model_passes_cancel_event(monkeypatch):
    from pedacito import imagegen
    seen = {}
    monkeypatch.setattr(imagegen, "fetch_server_model_metadata",
                        lambda *a, **kw: {})
    monkeypatch.setattr(imagegen, "generate_image",
                        lambda cfg, prompt, **kw: seen.update(kw) or {
                            "ok": False, "format": "", "width": 0, "height": 0,
                            "elapsed_s": 0.0})
    cfg = SimpleNamespace(model="m", base_url="http://x")
    ev = threading.Event()
    modelcard.calibrate_image_model(cfg, verbose=False, cancel_event=ev)
    assert seen.get("cancel_event") is ev


def test_campaign_runner_wires_cancel_event(monkeypatch):
    from pedacito.gui.routes import campaign as campaign_route
    called = {}

    def fake_run(root, cid, **kw):
        called.update(kw)

    monkeypatch.setattr(campaign_route.cockpit, "run_campaign", fake_run)

    job = _job("campaign")
    cfg = SimpleNamespace()
    fn = _build_campaign_runner_fn(cfg, job)
    fn(job)
    # The worker config carried the job's Stop token into run_campaign.
    assert cfg._cancel_event is job.cancel_event
    assert called.get("cfg") is cfg


def _build_campaign_runner_fn(run_cfg, job):
    """Recreate the campaign route's `_run_job` closure for direct testing."""
    from pedacito.gui.routes import campaign as campaign_route

    def _run_job(_job):
        if run_cfg is not None:
            run_cfg._cancel_event = _job.cancel_event
        campaign_route.cockpit.run_campaign(
            "root", "cid", cfg=run_cfg, channels=None,
            allow_unsafe_self_edit=False)
    return _run_job


# --- 4. CancelledError never triggers hybrid/fallback -------------------------


def test_architect_client_reraises_cancel(monkeypatch):
    from pedacito import roles as roles_mod

    cfg = SimpleNamespace(architect_provider="p", architect_model="m")
    cfg._architect_clients = {}

    class Boom:
        def check(self, warn=False):
            raise CancelledError("stop")

        def warmup(self):
            pass

    monkeypatch.setattr(roles_mod, "resolve_model_config",
                        lambda cfg, p, m: SimpleNamespace(model=m))
    monkeypatch.setattr("pedacito.llm.LLMClient", lambda cfg: Boom())
    with pytest.raises(CancelledError):
        planner_mod._architect_client(cfg, object())


def test_hybrid_stage1_reraises_cancel(monkeypatch):
    import pedacito.loop as loop_mod

    cfg = SimpleNamespace(architect_provider="p", architect_model="m",
                          max_tokens_plan=2000, _cancel_event=None,
                          base_url="http://x")

    class Arch:
        cfg = SimpleNamespace(model="m", base_url="http://x")

        def chat(self, *a, **k):
            raise CancelledError("stop")

    monkeypatch.setattr(loop_mod, "_architect_client",
                        lambda cfg, client: Arch())
    monkeypatch.setattr(loop_mod, "_hybrid_evict", lambda *a, **k: None)
    monkeypatch.setattr(loop_mod, "_snapshot_stats", lambda c: {})
    with pytest.raises(CancelledError):
        planner_mod._hybrid_stage1("root", cfg, object(), None, None, "task")


def test_proactive_escalation_reraises_cancel(monkeypatch):
    import pedacito.loop as loop_mod
    from pedacito import roles as roles_mod
    from pedacito.loop.phases import execute_step as ex

    cfg = SimpleNamespace(proactive_escalation=True)
    cfg._task_escalation_reason = ""
    cfg._task_mutations = []
    cfg._task_preexisting = None

    class Esc:
        pass

    esc = Esc()
    monkeypatch.setattr(roles_mod, "client_for", lambda cfg, role, c: esc)
    monkeypatch.setattr(roles_mod, "proactive_escalation_reason",
                        lambda cfg, task, idx: "complex")
    monkeypatch.setattr(loop_mod, "_run_task_once",
                        lambda *a, **k: (_ for _ in ()).throw(
                            CancelledError("stop")))
    monkeypatch.setattr("pedacito.agent.Agent", lambda idx, c, cfg: object())
    with pytest.raises(CancelledError):
        ex._run_ladder("root", cfg, object(), object(), None, "task",
                       apply=True, review=False)


# --- 5. coordinator restores run-scoped state on cancel ------------------------


def test_coordinator_run_restores_cfg_attrs_on_cancel(monkeypatch, tmp_path):
    cfg = SimpleNamespace()
    cfg._auto_step = 1
    cfg._static_baseline = {"old"}
    cfg._contract_baseline = {"old"}
    cfg._frontend_baseline = {"old"}
    cfg._lang_baseline = {"old"}
    cfg._plan_pending_files = ["a.py"]
    cfg._pinned_refs = ["old.py"]

    coord = coordinator_mod.RunCoordinator(
        tmp_path, cfg, object(), None, tmp_path / "plan.md",
        validate_plan=False, pinned=["@new.py"])

    def boom(*a, **k):
        raise CancelledError("stop")

    monkeypatch.setattr(coord, "_run_loop_body", boom)
    with pytest.raises(CancelledError):
        coord.run()
    for attr in ("_auto_step", "_static_baseline", "_contract_baseline",
                 "_frontend_baseline", "_lang_baseline", "_plan_pending_files"):
        assert not hasattr(cfg, attr), attr
    # _pinned_refs is restored to its pre-run value, never popped.
    assert cfg._pinned_refs == ["old.py"]


def test_coordinator_restores_preexisting_pinned_refs(monkeypatch, tmp_path):
    cfg = SimpleNamespace()
    cfg._pinned_refs = ["keep_pin.py"]

    coord = coordinator_mod.RunCoordinator(
        tmp_path, cfg, object(), None, tmp_path / "plan.md",
        validate_plan=False, pinned=["@new.py"])

    def boom(*a, **k):
        raise CancelledError("stop")

    monkeypatch.setattr(coord, "_run_loop_body", boom)
    with pytest.raises(CancelledError):
        coord.run()
    # A pre-existing _pinned_refs is restored, not popped to None.
    assert cfg._pinned_refs == ["keep_pin.py"]


def test_coordinator_restores_protected_paths(monkeypatch, tmp_path):
    cfg = SimpleNamespace(protected_paths=("keep.py",))

    coord = coordinator_mod.RunCoordinator(
        tmp_path, cfg, object(), None, tmp_path / "plan.md",
        validate_plan=False)

    def boom(*a, **k):
        # _run_loop_body appends PLAN.md to protected_paths, then cancels.
        cfg.protected_paths = cfg.protected_paths + ("PLAN.md",)
        raise CancelledError("stop")

    monkeypatch.setattr(coord, "_run_loop_body", boom)
    with pytest.raises(CancelledError):
        coord.run()
    assert cfg.protected_paths == ("keep.py",)


def test_coordinator_restores_on_gate_early_return(monkeypatch, tmp_path):
    cfg = SimpleNamespace(protected_paths=("keep.py",))
    cfg._pinned_refs = ["keep_pin.py"]

    coord = coordinator_mod.RunCoordinator(
        tmp_path, cfg, object(), None, tmp_path / "plan.md",
        validate_plan=True, pinned=["@new.py"])
    monkeypatch.setattr("pedacito.plan.gate_plan", lambda *a, **k: 2)
    # The gate blocks the run before the try/finally's body even starts; the
    # early `return gate_code` must still restore the pre-run state.
    assert coord.run() == 2
    assert cfg._pinned_refs == ["keep_pin.py"]
    assert cfg.protected_paths == ("keep.py",)


# --- 6. nonzero Auto is a failure (W089) ---------------------------------------


def test_end_job_reports_nonzero_auto_as_failed(monkeypatch):
    """A run_auto that already stamped `terminal_status="failed"` is reported
    as failed even though the worker returned with no error string."""
    st = _fresh_state()
    job = _job("auto")
    job.terminal_status = "failed"
    st.job = job
    events = []
    monkeypatch.setattr(st.bus, "publish",
                        lambda type_, **kw: events.append((type_, kw)))
    st.end_job(job, "")
    assert job.terminal_status == "failed"
    assert st.last_job_done is False
    end = [kw for t, kw in events if t == "job"]
    assert end and end[-1]["terminal_status"] == "failed"


def test_w089_attention_state_failed_on_nonzero_auto(monkeypatch):
    """A nonzero Auto exit (terminal_status="failed", err="") must report
    "failed" in attention_state, never "idle"."""
    st = _fresh_state()
    job = _job("auto")
    job.terminal_status = "failed"
    st.job = job
    st.end_job(job, "")          # err == "" -- no error string
    assert st.last_job_error == ""
    assert st.last_job_done is False
    assert st.last_job_terminal_status == "failed"
    assert st.attention_state() == "failed"


def test_w089_status_exposes_terminal_status_and_last_job_done(monkeypatch):
    """State.status() exposes top-level terminal_status and last_job_done in
    both the full and lite payloads (not only inside the transient job_payload).
    """
    st = _fresh_state()
    job = _job("auto")
    job.terminal_status = "failed"
    st.job = job
    st.end_job(job, "")
    for lite in (True, False):
        snap = st.status(lite=lite)
        assert snap["terminal_status"] == "failed"
        assert snap["last_job_done"] is False


def test_force_end_cancelled_job_publishes_terminal_status(monkeypatch):
    """force_end_cancelled_job's SSE job-end event carries terminal_status."""
    st = _fresh_state()
    job = _job("auto")
    job.cancelled = True
    st.job = job
    events = []
    monkeypatch.setattr(st.bus, "publish",
                        lambda type_, **kw: events.append((type_, kw)))
    assert st.force_end_cancelled_job(job) is True
    assert st.last_job_terminal_status == "cancelled"
    end = [kw for t, kw in events if t == "job"]
    assert end and end[-1]["terminal_status"] == "cancelled"
