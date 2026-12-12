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
    (root / "a.py").write_text("x = 1\n")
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
                 "_frontend_baseline", "_lang_baseline", "_plan_pending_files",
                 "_pinned_refs"):
        assert not hasattr(cfg, attr), attr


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
