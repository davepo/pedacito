"""WP-9902 Part A: telemetry redaction boundary, per-child accounting,
live running token/USD telemetry and session-bar scroll/inline rename.

Covers (Plan 05 — WP-9902 Part A):
1. Local ``.pedacito/events/*.jsonl`` keeps workspace/reference paths while
   scrubbing secrets; the shareable debug-report surface masks BOTH.
2. Per-child ``BillingLedger`` attribution: delegated receipts carry a
   non-empty ``child_id`` and a worker role (never ``""``/``"coordinator"``),
   reflected in ``by_child``/``by_role``, ``live_usage_summary`` and
   ``usage_for_child``.
3. ``sessions.db`` turns rows carry real ``tokens_in``/``tokens_out``/
   ``cost_usd`` on metered (subagent) turns.
4. Deduped ``subagent_start``/``subagent_finished`` (exactly one each,
   non-empty valid ``run_id``) and ``run_start``/``finish`` carrying
   model/provider/profile or an explicit ``internal_boot`` marker.
5. ``gui/jobs.py`` additive ``live_telemetry`` contract fields present and
   updated mid-run (status payload + SSE publish).
6. GUI/Desktop/TUI static wiring: live telemetry DOM hooks
   (data-live-usage/tokens/cost/headroom), session-bar scrolling, inline
   rename (double-click + Enter/Escape) and the rename routes persisting
   titles.
7. Seven-locale parity for the existing inline-rename keys and the new
   WP-9902 i18n keys referenced by the frontend/TUI code.
"""
from __future__ import annotations

import dataclasses
import json
import re
import sys
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy, billing, events, session_store  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, jobs  # noqa: E402
from pedacito.gui import server as gui_server  # noqa: E402
from pedacito.llm.tokens import estimate_tokens  # noqa: E402
from pedacito.tools import execution as exec_mod  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"
TUI_RENDER = ROOT / "pedacito" / "tui" / "render.py"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

PRIVATE_PATH = "/mnt/hdd/projects/reference/app.py"
SECRET = "sk-secret-canary-12345"

# The additive live_telemetry contract shared by jobs.py, /api/state and SSE.
_LIVE_TOP_KEYS = ("running", "tokens", "subagent_tokens", "cost_usd",
                  "subagent_cost_usd", "inclusive_cost_usd", "cap_usd",
                  "remaining_usd", "turn")
_LIVE_TOKEN_KEYS = ("input", "cached", "output", "reasoning", "total")
_LIVE_TURN_KEYS = ("tokens_in", "tokens_out", "cost_usd")


def _wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


def _event_records(root: Path) -> list[dict]:
    out: list[dict] = []
    for path in sorted((root / ".pedacito" / "events").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def _catalog(code: str) -> dict:
    data = json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))
    assert isinstance(data, dict), code
    return data


# ------------------------------------------------------------- billing setup --

def _wp_cfg(**extra) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9902-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 10.0
    cfg.price_output_per_mtok = 30.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    for k, v in extra.items():
        setattr(cfg, k, v)
    return cfg


def _quote(bound_usd: float, *, tag: str, child_id: str = "",
           role: str = "", root_task_id: str = "root-9902") -> billing.Quote:
    cfg = _wp_cfg()
    q = billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 10},
        max_tokens=10,
        estimate_fn=estimate_tokens,
    )
    return dataclasses.replace(
        q,
        quote_id=f"qt_{tag}",
        root_task_id=root_task_id,
        child_id=child_id,
        role=role,
        upper_bound_usd=bound_usd,
        defensible_upper_bound_usd=bound_usd,
        upper_bound_proven=True,
        count_confidence=billing.COUNT_DEFENSIBLE_UPPER_BOUND,
        unknown_components=(),
    )


def _settle(ledger: billing.BillingLedger, quote: billing.Quote, *,
            prompt: int, completion: int, cached: int = 0,
            reasoning: int = 0) -> dict:
    rid = ledger.reserve(quote)
    ledger.mark_dispatched(rid)
    ledger.record_wire_post(rid)
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
        "cache_write_tokens": 0,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }
    cost = billing.compute_actual_cost(quote, usage)
    return ledger.settle(rid, cost, accepted=True)


# --------------------------------------------------------------------- S1 ---
# Local events keep paths, scrub secrets; debug-report masks BOTH.

def test_local_event_jsonl_preserves_paths_and_scrubs_secrets(tmp_path):
    log = events.EventLog(tmp_path)
    log.emit("step", action="read", file=PRIVATE_PATH,
             note=f"inspect {PRIVATE_PATH} with {SECRET}",
             meta={"path": PRIVATE_PATH, "token": SECRET})
    recs = _event_records(tmp_path)
    assert recs, "the local event JSONL must be written"
    rec = recs[-1]
    assert rec["kind"] == "step"
    # Literal workspace/reference paths survive local logging untouched.
    assert rec["file"] == PRIVATE_PATH
    assert PRIVATE_PATH in rec["note"]
    assert rec["meta"]["path"] == PRIVATE_PATH
    blob = json.dumps(recs)
    assert SECRET not in blob
    assert "[REDACTED]" not in rec["file"]


def test_local_session_event_bus_preserves_paths_and_scrubs_secrets(tmp_path):
    log = events.EventLog(tmp_path)
    bus = events.SessionEventBus("run-9902-bus", sink=log)
    env = bus.emit("step", file=PRIVATE_PATH, token=SECRET)
    # The in-memory envelope itself is already path-preserving/secret-scrubbed.
    assert env.payload["file"] == PRIVATE_PATH
    assert SECRET not in json.dumps(env.payload)
    assert _wait_until(lambda: bool(_event_records(tmp_path)))
    rec = _event_records(tmp_path)[-1]
    assert rec["file"] == PRIVATE_PATH
    assert rec["session_id"] == "run-9902-bus"
    assert SECRET not in json.dumps(rec)
    bus.close()


def test_debug_report_surface_masks_paths_and_secrets(tmp_path):
    # Local storage keeps the path and scrubs the secret ...
    log = events.EventLog(tmp_path)
    log.emit("step", action="read", file=PRIVATE_PATH,
             note=f"inspect {PRIVATE_PATH} with {SECRET}")
    local_blob = json.dumps(_event_records(tmp_path))
    assert PRIVATE_PATH in local_blob and SECRET not in local_blob

    # ... while every shareable debug-report surface masks BOTH.
    cleaned = autopsy.redact_debug_text(
        f"inspect {PRIVATE_PATH} using {SECRET}")
    assert PRIVATE_PATH not in cleaned
    assert SECRET not in cleaned

    packet = autopsy.collect_debug_packet(tmp_path)
    report = autopsy.synthesize_debug_report(packet, use_model=False)
    assert PRIVATE_PATH not in report.markdown
    assert SECRET not in report.markdown


# --------------------------------------------------------------------- S2 ---
# Per-child BillingLedger attribution.

def test_child_attribution_never_empty_child_or_coordinator_role():
    # A legacy coordinator-role label on a child must never persist: the
    # conservative "worker" role wins whenever a child id is known.
    cfg = _wp_cfg()
    cfg._child_task_id = "child-9902-a"
    cfg._action_role = "coordinator"
    cid, role = billing.current_child_attribution(cfg)
    assert cid == "child-9902-a"
    assert role == "worker"

    cfg2 = _wp_cfg()
    cfg2._action_child_id = "child-9902-b"
    cid2, role2 = billing.current_child_attribution(cfg2)
    assert cid2 == "child-9902-b"
    assert role2 == "worker"

    # Explicit context binding (the subagent dispatch path) wins.
    with billing.use_child_attribution(child_id="child-ctx", role="general"):
        cid3, role3 = billing.current_child_attribution(None)
        assert (cid3, role3) == ("child-ctx", "general")

    # A blank coordinator (no child id anywhere) is left untouched.
    cid4, role4 = billing.current_child_attribution(_wp_cfg())
    assert cid4 == "" and role4 == ""


def test_quote_attempt_binds_child_attribution_from_cfg():
    cfg = _wp_cfg()
    cfg._child_task_id = "child-9902-q"
    q = billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 10},
        max_tokens=10,
        estimate_fn=estimate_tokens,
    )
    assert q.child_id == "child-9902-q"
    assert q.role == "worker"
    # An explicit child/role pair is never overwritten.
    q2 = billing.quote_attempt(
        _wp_cfg(),
        payload={"model": "gpt-mock",
                 "messages": [{"role": "user", "content": "hi"}]},
        max_tokens=10,
        estimate_fn=estimate_tokens,
        child_id="child-explicit",
        role="verifier",
    )
    assert (q2.child_id, q2.role) == ("child-explicit", "verifier")


def test_ledger_by_child_by_role_reflect_delegated_spend(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "ledger.json", root_task_id="root-9902",
        max_cost_usd=10.0, strict=True, max_reservation_usd=2.0)
    _settle(led, _quote(0.01, tag="own", child_id="", role="coordinator"),
            prompt=1000, completion=100)
    _settle(led, _quote(0.02, tag="sub", child_id="child-9902-w",
                        role="worker"),
            prompt=2000, completion=500, cached=200, reasoning=50)

    snap = led.snapshot()
    # Delegated spend lands under the real child id and the worker role --
    # never under an empty child id or the coordinator bucket.
    assert "child-9902-w" in snap["by_child"]
    assert "root" in snap["by_child"]
    assert "worker" in snap["by_role"]
    assert "coordinator" in snap["by_role"]
    child_bucket = snap["by_child"]["child-9902-w"]
    worker_bucket = snap["by_role"]["worker"]
    assert child_bucket["metered_api_usd"] > 0.0
    assert worker_bucket["metered_api_usd"] > 0.0
    assert worker_bucket["attempts"] >= 1
    # Bucket totals reconcile with the settled spend.
    bucket_sum = sum(v["metered_api_usd"]
                     for v in snap["by_child"].values())
    assert abs(bucket_sum - snap["spent_usd"]) < 1e-6


def test_live_usage_summary_splits_own_and_subagent_spend(tmp_path):
    led = billing.BillingLedger(
        tmp_path / "ledger2.json", root_task_id="root-9902",
        max_cost_usd=10.0, strict=True, max_reservation_usd=2.0)
    _settle(led, _quote(0.01, tag="own2", child_id="", role="coordinator"),
            prompt=1000, completion=100)
    _settle(led, _quote(0.02, tag="sub2", child_id="child-9902-w",
                        role="worker"),
            prompt=2000, completion=500, cached=200, reasoning=50)

    summary = led.live_usage_summary()
    for bucket_name in ("own_tokens", "subagent_tokens"):
        assert set(summary[bucket_name]) >= set(_LIVE_TOKEN_KEYS)
        assert all(isinstance(v, int) for v in summary[bucket_name].values())
    assert summary["own_tokens"]["input"] >= 1000
    assert summary["subagent_tokens"]["input"] >= 2000
    assert summary["subagent_tokens"]["cached"] >= 200
    assert summary["subagent_tokens"]["reasoning"] >= 50
    assert summary["cost_usd"] > 0.0
    assert summary["subagent_cost_usd"] > 0.0
    assert abs(summary["inclusive_cost_usd"]
               - (summary["cost_usd"] + summary["subagent_cost_usd"])) < 1e-9
    assert summary["cap_usd"] == 10.0
    assert summary["remaining_usd"] is not None
    assert 0.0 < summary["remaining_usd"] < 10.0

    child_usage = led.usage_for_child("child-9902-w")
    assert child_usage["matched"] is True
    assert child_usage["tokens_in"] >= 2000
    assert child_usage["tokens_out"] >= 500
    assert child_usage["cost_usd"] > 0.0
    assert led.usage_for_child("")["matched"] is False


# --------------------------------------------------------------------- S3 ---
# sessions.db turns carry real metered usage.

def test_metered_child_turn_rows_carry_real_tokens_and_cost(tmp_path):
    cfg = Config()
    cfg.log_sessions = True
    exec_mod._persist_child_session_turns(
        tmp_path, cfg,
        session_id="ses_wp9902_child",
        is_followup=False,
        role="general",
        profile_name="prof-9902",
        model_id="model-9902",
        parent_session_id="gui-default",
        brief="inspect the redaction boundary",
        reply="paths kept, secrets scrubbed",
        status="done",
        tokens_in=1234,
        tokens_out=567,
        cost_usd=0.04321,
    )
    with session_store.SessionStore(tmp_path, read_only=True) as store:
        rec = store.get_session("ses_wp9902_child")
        assert rec is not None
        assert rec.metadata.get("subagent") is True
        turns = store.list_turns("ses_wp9902_child")
        by_role = {t.role: t for t in turns}
        assert "user" in by_role and "assistant" in by_role
        asst = by_role["assistant"]
        # Metered turns never persist 0/0/0.0 usage.
        assert asst.tokens_in == 1234
        assert asst.tokens_out == 567
        assert abs(asst.cost_usd - 0.04321) < 1e-9
        assert asst.metadata.get("role") == "general"
        assert asst.metadata.get("tokens_in") == 1234
        user = by_role["user"]
        assert user.model == "model-9902"
        assert user.profile == "prof-9902"


# --------------------------------------------------------------------- S4 ---
# Deduped subagent lifecycle events + run identity.

def test_subagent_lifecycle_events_are_deduped_with_valid_run_id(tmp_path):
    log = events.EventLog(tmp_path)
    # The v0.9.8 defect: two subagent_start/finished pairs ~1 ms apart.
    for _ in range(2):
        log.emit("subagent_start", run_id="run-9902", child_id="ses_c1",
                 role="general")
    for _ in range(2):
        log.emit("subagent_finished", run_id="run-9902", child_id="ses_c1",
                 role="general", ok=True)
    # Empty run_id must be resolved to a non-empty identity, never persisted.
    log.emit("subagent_start", run_id="", child_id="ses_c2", role="explore")

    recs = _event_records(tmp_path)
    starts_c1 = [r for r in recs
                 if r.get("kind") == "subagent_start"
                 and r.get("child_id") == "ses_c1"]
    finishes_c1 = [r for r in recs
                   if r.get("kind") == "subagent_finished"
                   and r.get("child_id") == "ses_c1"]
    assert len(starts_c1) == 1, "double-emitted subagent_start must dedupe"
    assert len(finishes_c1) == 1, "double-emitted subagent_finished must dedupe"
    assert starts_c1[0]["run_id"] == "run-9902"
    starts_c2 = [r for r in recs
                 if r.get("kind") == "subagent_start"
                 and r.get("child_id") == "ses_c2"]
    assert len(starts_c2) == 1
    assert str(starts_c2[0].get("run_id") or "").strip(), \
        "an empty run_id must be resolved to a non-empty identity"


def test_emit_subagent_event_writes_once_with_nonempty_run_id(tmp_path):
    cfg = Config()
    cfg.log_events = True
    exec_mod._emit_subagent_event(
        tmp_path, cfg, "subagent_start",
        parent_bus=None, parent_agent=None,
        run_id="", child_id="ses_c3", role="general")
    recs = [r for r in _event_records(tmp_path)
            if r.get("kind") == "subagent_start"]
    assert len(recs) == 1, "exactly one canonical emission per lifecycle event"
    assert str(recs[0].get("run_id") or "").strip()
    assert recs[0]["child_id"] == "ses_c3"
    events.close(tmp_path)


def test_run_event_identity_fills_model_provider_profile_or_internal_boot():
    # A real model run carries non-empty model/provider/profile.
    cfg = _wp_cfg()
    cfg.model = "model-9902"
    cfg.active_profile = "profile-9902"
    cfg.provider = "provider-9902"
    ident = jobs._run_event_identity(cfg, core.Job(1, "task", "t"))
    assert ident["model"] == "model-9902"
    assert ident["profile"] == "profile-9902"
    assert ident["provider"] == "provider-9902"
    assert not ident.get("internal_boot")

    # Internal non-model boot jobs are explicitly marked, never blank.
    blank = Config()
    blank.model = ""
    blank.active_profile = ""
    blank.provider = ""
    ident2 = jobs._run_event_identity(blank, core.Job(2, "index", "indexing"))
    assert ident2.get("internal_boot") is True
    assert ident2["model"] == "internal"
    assert ident2.get("job_kind") == "index"
    assert ident2["profile"].strip() and ident2["provider"].strip()

    blank2 = Config()
    blank2.model = ""
    blank2.active_profile = ""
    blank2.provider = ""
    ident3 = jobs._run_event_identity(blank2, core.Job(3, "task", "t"))
    assert ident3.get("internal_boot") is True
    assert all(str(ident3[k]).strip() for k in ("model", "provider", "profile"))


def test_spawned_run_start_carries_identity_or_internal_boot_marker(tmp_path):
    st = core.State(session_id="wp9902-runid", load_global_threads=False)
    st.root = tmp_path
    cfg = Config()
    cfg.model = "target-model-9902"
    cfg.active_profile = "target-profile-9902"
    cfg.provider = "target-provider-9902"
    st.cfg = cfg
    st.client = types.SimpleNamespace(close=lambda: None)
    try:
        j = jobs.spawn("task", "identity", lambda job: None, _target_state=st)
        assert j is not None and j.thread is not None
        j.thread.join(10)
        assert _wait_until(lambda: not j.active)
    finally:
        st.root = None

    recs = _event_records(tmp_path)
    starts = [r for r in recs if r.get("kind") == "run_start"
              and r.get("run_id") == j.run_id]
    finishes = [r for r in recs if r.get("kind") == "finish"
                and r.get("run_id") == j.run_id]
    assert len(starts) == 1 and len(finishes) == 1
    for rec in (starts[0], finishes[0]):
        assert rec.get("internal_boot") is True or (
            str(rec.get("model") or "").strip()
            and str(rec.get("provider") or "").strip()
            and str(rec.get("profile") or "").strip()
        ), rec
    # With a real model config the fields are populated, not just marked.
    assert starts[0].get("model") == "target-model-9902"
    assert starts[0].get("provider") == "target-provider-9902"
    assert starts[0].get("profile") == "target-profile-9902"


# --------------------------------------------------------------------- S5 ---
# gui/jobs.py live_telemetry contract.

def test_live_telemetry_snapshot_contract_fields():
    state = types.SimpleNamespace(cfg=None, client=None, job=None, bus=None)
    job = core.Job(1, "task", "live")
    job.active = True
    snap = jobs.live_telemetry_snapshot(state, job)
    assert isinstance(snap, dict)
    for key in _LIVE_TOP_KEYS:
        assert key in snap, key
    assert snap["running"] is True
    for bucket_name in ("tokens", "subagent_tokens"):
        for k in _LIVE_TOKEN_KEYS:
            assert k in snap[bucket_name], (bucket_name, k)
            assert isinstance(snap[bucket_name][k], int)
    for key in ("cost_usd", "subagent_cost_usd", "inclusive_cost_usd"):
        assert isinstance(snap[key], float)
    assert snap["inclusive_cost_usd"] >= snap["cost_usd"]
    for k in _LIVE_TURN_KEYS:
        assert k in snap["turn"], k
    # cap/remaining are None (uncapped) or numeric -- never missing.
    for key in ("cap_usd", "remaining_usd"):
        assert snap[key] is None or isinstance(snap[key], float)
    # The snapshot is cached on the job for the status payload.
    assert job.live_telemetry == snap


def test_live_telemetry_updates_mid_run_and_reaches_status_payload(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    st = core.State(session_id="wp9902-live", load_global_threads=False)
    st.set_root(proj)
    st.cfg = Config()
    client = types.SimpleNamespace(
        stats={"prompt_tokens": 100, "completion_tokens": 20,
               "cached_tokens": 5, "cost": 0.005},
        last_prompt_tokens=0, last_completion_tokens=0,
        close=lambda: None)
    st.client = client
    job = st.begin_job("task", "live run")
    assert job is not None
    try:
        # Mid-run events fold into the live accumulators (own turn + subagent).
        jobs.update_live_telemetry_event(
            st, "call",
            {"prompt_tokens": 120, "completion_tokens": 34, "cost": 0.011},
            job=job)
        jobs.update_live_telemetry_event(
            st, "subagent_finished",
            {"tokens_in": 500, "tokens_out": 120, "cost_usd": 0.004},
            job=job)
        payload = st.status(lite=True)
        lt = payload.get("live_telemetry")
        assert isinstance(lt, dict) and lt, \
            "/api/state must carry the additive live_telemetry field"
        for key in _LIVE_TOP_KEYS:
            assert key in lt, key
        assert lt["running"] is True
        assert lt["tokens"]["input"] == 100
        assert lt["tokens"]["output"] == 20
        assert lt["cost_usd"] == 0.005
        assert lt["subagent_tokens"]["input"] >= 500
        assert lt["subagent_cost_usd"] >= 0.004
        assert lt["inclusive_cost_usd"] >= \
            lt["cost_usd"] + lt["subagent_cost_usd"] - 1e-9
        assert lt["turn"]["tokens_in"] == 120
        assert lt["turn"]["tokens_out"] == 34
        # The per-job payload carries the same additive field.
        assert "live_telemetry" in (payload.get("job") or {})
    finally:
        st.end_job(job)


def test_publish_live_telemetry_emits_sse_event():
    published: list[tuple[str, dict]] = []

    class _Bus:
        def publish(self, kind, **fields):
            published.append((kind, fields))

    state = types.SimpleNamespace(cfg=None, client=None, job=None, bus=_Bus())
    job = core.Job(2, "task", "publish")
    job.active = True
    job._live_turn = {"tokens_in": 5, "tokens_out": 2, "cost_usd": 0.001}
    snap = jobs.publish_live_telemetry(state, job=job)
    assert published, "publish_live_telemetry must emit on the SSE bus"
    kind, fields = published[-1]
    assert kind == "live_telemetry"
    lt = fields.get("live_telemetry")
    assert isinstance(lt, dict)
    for key in _LIVE_TOP_KEYS:
        assert key in lt, key
    assert lt["turn"]["tokens_in"] == 5
    assert snap["turn"]["tokens_out"] == 2


# --------------------------------------------------------------------- S6 ---
# GUI/Desktop/TUI static wiring.

def test_app_js_wires_live_telemetry_strip_and_session_bar_scrolling():
    src = (STATIC / "app.js").read_text(encoding="utf-8")
    ws = (STATIC / "views" / "workspace.js").read_text(encoding="utf-8")
    for token in (
        "LiveTelemetryStrip", "liveTelemetryOf",
        # Session-bar scrolling: wheel over the horizontal track + keyboard
        # cycling that keeps the focused tab in view.
        "wheelSessionTabs", "sessionBarKeyDown",
        "onWheel=${wheelSessionTabs}", "scrollIntoView",
    ):
        assert token in src, token
    # Live telemetry strip/DOM hooks may live in the extracted workspace view
    # module (app.js LOC guard) and are re-used by app.js.
    for token in (
        # CDP dogfood DOM hooks for mid-run token/USD assertions.
        "data-live-usage", "data-live-tokens", "data-live-cost",
        "data-live-headroom", "addEventListener('live_telemetry'",
    ):
        assert token in (src + ws), token


def test_chat_js_renders_live_usage_inside_running_turn_card():
    src = (STATIC / "views" / "chat.js").read_text(encoding="utf-8")
    for token in (
        "LiveUsageLine", "liveUsageLine", "live-usage-line",
        "data-live-usage", "data-live-tokens", "data-live-cost",
        "data-live-headroom", "liveTelemetryOf",
    ):
        assert token in src, token


def test_sessions_js_wires_inline_tab_rename_with_enter_escape():
    src = (STATIC / "views" / "sessions.js").read_text(encoding="utf-8")
    for token in (
        "startGuiTabRename", "cancelGuiTabRename", "saveGuiTabRename",
        "focusRenameEditor",
        "sess-tab-rename-input", "sess-tab-rename",
        "data-rename-active",
        "onDblClick=${() => startGuiTabRename(row)}",
        "e.key === 'Enter'", "e.key === 'Escape'",
        "/api/sessions/gui-tab/",
        "gui.session.rename",
    ):
        assert token in src, token


def test_components_css_carries_scroll_rename_and_live_strip_rules():
    css = (STATIC / "styles" / "components.css").read_text(encoding="utf-8")
    # Session-bar/sidebar scrolling: the capped column may shrink before its
    # own overflow-y can scroll all 20+ sessions.
    assert "WP-9902" in css
    sess_list = re.search(r"\.sess-list \{([^}]*)\}", css)
    assert sess_list, ".sess-list rule missing"
    assert "min-height: 0" in sess_list.group(1)
    assert "overflow-y: auto" in sess_list.group(1)
    assert "overscroll-behavior: contain" in sess_list.group(1)
    # Inline rename editor + live telemetry strip styles.
    for token in (".sess-tab-rename", ".sess-tab-rename-input",
                  ".sess-rename-input", ".live-tele"):
        assert token in css, token
    # The horizontal tab track itself scrolls (browser GUI + desktop webview).
    app_css = (STATIC / "app.css").read_text(encoding="utf-8")
    tabs = re.search(r"\.session-tabs \{([^}]*)\}", app_css)
    assert tabs and "overflow-x: auto" in tabs.group(1)


def test_tui_render_reports_live_running_usage():
    src = TUI_RENDER.read_text(encoding="utf-8")
    for token in (
        "live_running", "live_tokens_in", "live_tokens_cached",
        "live_tokens_out", "live_tokens_reasoning", "live_tokens_total",
        "live_cost_usd", "live_inclusive_cost_usd", "live_headroom_usd",
        "_live_segments", "tui.footer.live",
    ):
        assert token in src, token


# --------------------------------------------------------------------- S7 ---
# Rename routes persist titles (browser GUI + PySide6 desktop share them).

def test_gui_tab_rename_route_persists_title_across_reload(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    sid = "gui-wp9902-rename"
    st = core.REGISTRY.create_session(session_id=sid, root=proj,
                                      title="Before rename")
    assert st is not None
    try:
        code, body = gui_server._sessions_route(
            "POST", f"/api/sessions/gui-tab/{sid}/rename", {},
            {"title": "Renamed inline"})
        assert code == 200 and body["ok"] is True
        assert body["title"] == "Renamed inline"
        # The registry State keeps the title, so /api/gui/sessions serves it
        # across page reloads (no full sessions menu involved).
        summaries = {r["session_id"]: r
                     for r in core.REGISTRY.list_summaries()}
        assert summaries[sid]["title"] == "Renamed inline"

        # Blank titles are refused; unknown tabs 404.
        code2, body2 = gui_server._sessions_route(
            "POST", f"/api/sessions/gui-tab/{sid}/rename", {},
            {"title": "   "})
        assert code2 == 400 and body2["ok"] is False
        code3, _ = gui_server._sessions_route(
            "POST", "/api/sessions/gui-tab/gui-nope-9902/rename", {},
            {"title": "x"})
        assert code3 == 404
    finally:
        core.REGISTRY.remove(sid)


def test_store_session_rename_route_persists_title(tmp_path, monkeypatch):
    with session_store.SessionStore(tmp_path) as store:
        sess = store.create_session(title="Old title", mode="gui")
    monkeypatch.setattr(gui_server, "_project_root", lambda: tmp_path)
    code, body = gui_server._sessions_route(
        "POST", f"/api/sessions/{sess.session_id}/rename", {},
        {"title": "Inline saved"})
    assert code == 200 and body["ok"] is True
    with session_store.SessionStore(tmp_path, read_only=True) as store:
        rec = store.get_session(sess.session_id)
        assert rec is not None
        assert rec.title == "Inline saved"
    # Missing id / title are refused without touching the store.
    code2, body2 = gui_server._sessions_route(
        "POST", f"/api/sessions/{sess.session_id}/rename", {}, {})
    assert code2 == 400 and body2["ok"] is False


# --------------------------------------------------------------------- S8 ---
# Seven-locale parity: existing rename keys + the new WP-9902 keys.

_RENAME_KEYS = (
    "gui.session.rename",
    "gui.session.rename_prompt",
    "gui.session.save",
    "gui.session.cancel",
    "gui.session.action_error",
    "gui.session.sidebar",
)

# i18n key families the WP-9902 frontend/TUI code references. The scan is
# dynamic so 5B's exact final key list is enforced without hardcoding.
_WP9902_KEY_FAMILIES = ("gui.tele.live", "gui.session.rename_",
                        "tui.footer.live")
_PDC_T_KEY = re.compile(r"PDC\.t\(\s*'([^']+)'")
_TUI_KEY = re.compile(
    r"(?:self\._tt|i18n\.t)\(\s*['\"]((?:tui|gui|cli)\.[^'\"]+)['\"]")
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def _wp9902_referenced_keys() -> set[str]:
    keys: set[str] = set()
    for rel in ("app.js", "views/chat.js", "views/sessions.js"):
        src = (STATIC / rel).read_text(encoding="utf-8")
        for key in _PDC_T_KEY.findall(src):
            if any(key.startswith(fam) for fam in _WP9902_KEY_FAMILIES):
                keys.add(key)
    tui_src = TUI_RENDER.read_text(encoding="utf-8")
    for key in _TUI_KEY.findall(tui_src):
        if any(key.startswith(fam) for fam in _WP9902_KEY_FAMILIES):
            keys.add(key)
    return keys


@pytest.mark.parametrize("code", UI_CODES)
def test_seven_locale_catalogs_parse_with_existing_rename_keys(code):
    catalog = _catalog(code)
    assert catalog
    for key in _RENAME_KEYS:
        val = catalog.get(key)
        assert isinstance(val, str) and val.strip(), (code, key)


@pytest.mark.parametrize("code", UI_CODES)
def test_seven_locale_catalogs_share_identical_key_sets(code):
    en = _catalog("en")
    other = _catalog(code)
    assert set(other) == set(en), {
        "missing": sorted(set(en) - set(other)),
        "extra": sorted(set(other) - set(en)),
    }


def test_wp9902_new_i18n_keys_exist_in_all_seven_locales():
    referenced = _wp9902_referenced_keys()
    assert referenced, \
        "WP-9902 frontend/TUI code must reference its i18n keys"
    en = _catalog("en")
    catalogs = {code: _catalog(code) for code in UI_CODES}
    missing_by_key: dict[str, list[str]] = {}
    for key in sorted(referenced):
        for code, catalog in catalogs.items():
            val = catalog.get(key)
            if not (isinstance(val, str) and val.strip()):
                missing_by_key.setdefault(key, []).append(code)
    assert not missing_by_key, (
        "WP-9902 i18n keys referenced by code but missing from locales "
        f"(key -> locales missing it): {missing_by_key}")
    # Placeholder names match English per key (same rule as the a11y suite).
    mismatched = [
        (key, sorted(set(_PLACEHOLDER.findall(en[key]))),
         sorted(set(_PLACEHOLDER.findall(catalogs[code][key]))))
        for key in referenced
        for code in UI_CODES
        if set(_PLACEHOLDER.findall(en[key]))
        != set(_PLACEHOLDER.findall(catalogs[code][key]))
    ]
    assert not mismatched, mismatched