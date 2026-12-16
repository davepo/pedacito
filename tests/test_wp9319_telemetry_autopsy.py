"""WP-9319 (19A): Telemetry, canonical identity/revision, autopsy & trace store."""
from __future__ import annotations

import copy
import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import autopsy, cli, events, session_ctx, trace_store  # noqa: E402
from pedacito.loop.types import (  # noqa: E402
    TaskRunContext,
    WorkspaceRevision,
    _cancel_requested,
    detach_task_context,
    task_context,
)


def _write_log(root: Path, records: list[dict],
               name: str = "20260101-000000-1.jsonl") -> Path:
    d = root / ".pedacito" / events.EVENT_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return path


def _ev(kind: str, seq: int, t: float | None = None, **fields) -> dict:
    return {
        "t": float(t if t is not None else seq),
        "kind": kind,
        "session_id": "s1",
        "seq": seq,
        **fields,
    }


# ---------------------------------------------------------------------------
# 1. EventLog redaction: dict keys & live listeners
# ---------------------------------------------------------------------------

def test_clean_value_scrubs_dict_keys_and_values():
    secret = "sk-" + "A" * 32
    pypi_secret = "pypi-" + "B" * 28
    cleaned = events._clean_value(
        {
            secret: f"val {pypi_secret}",
            "nested": {pypi_secret: "ok", "safe": secret},
        },
        redact=True,
        cap=600,
    )
    blob = json.dumps(cleaned)
    assert secret not in blob
    assert pypi_secret not in blob
    assert "[REDACTED]" in blob


def test_event_log_passes_scrubbed_fields_to_live_listeners(tmp_path):
    secret = "sk-" + "Z" * 32
    pypi_secret = "pypi-" + "Y" * 28
    log = events.EventLog(tmp_path, enabled=True, redact=True, keep=5)
    seen: list[tuple[str, dict]] = []
    log.listeners.append(lambda kind, fields: seen.append((kind, fields)))

    log.emit(
        "step",
        action="read",
        detail=f"token={secret}",
        meta={pypi_secret: secret},
        **{secret: "top_val"},
    )
    assert len(seen) == 1
    kind, listener_fields = seen[0]
    assert kind == "step"
    listener_blob = json.dumps(listener_fields)
    assert secret not in listener_blob
    assert pypi_secret not in listener_blob
    assert "[REDACTED]" in listener_blob

    disk_blob = log.path.read_text(encoding="utf-8")
    assert secret not in disk_blob
    assert pypi_secret not in disk_blob


# ---------------------------------------------------------------------------
# 2. Canonical identity, WorkspaceRevision, and cancellation
# ---------------------------------------------------------------------------

def test_workspace_revision_to_dict_and_short():
    rev = WorkspaceRevision(index_generation=4, git_head="deadbeef12345678", mutation_seq=7)
    assert rev.to_dict() == {
        "index_generation": 4,
        "git_head": "deadbeef12345678",
        "mutation_seq": 7,
    }
    assert rev.short() == "idx4:deadbeef:m7"

    default_rev = WorkspaceRevision()
    assert default_rev.to_dict() == {
        "index_generation": 0,
        "git_head": "",
        "mutation_seq": 0,
    }
    assert default_rev.short() == "idx0:nogit:m0"


def test_task_context_mints_root_and_task_ids_and_mirrors_to_cfg():
    class Cfg:
        pass

    cfg = Cfg()
    ctx = task_context(cfg)
    assert isinstance(ctx, TaskRunContext)
    assert ctx.root_task_id.startswith("task_")
    assert ctx.task_id.startswith("task_")
    assert ctx.attempt_id == 1
    assert ctx.workspace_revision is None
    assert cfg._root_task_id == ctx.root_task_id
    assert cfg._task_id == ctx.task_id

    # Pre-seeded IDs on cfg are preserved and mirrored.
    cfg2 = Cfg()
    cfg2._root_task_id = "task_root_abc"
    ctx2 = task_context(cfg2)
    assert ctx2.root_task_id == "task_root_abc"
    assert ctx2.task_id == "task_root_abc"

    # Detach carries root_task_id + workspace_revision + attempt_id, fresh task_id.
    ctx.workspace_revision = WorkspaceRevision(1, "abcdef12", 2)
    ctx.attempt_id = 3
    child_cfg = copy.copy(cfg)
    child_ctx = detach_task_context(child_cfg)
    assert child_ctx is not ctx
    assert child_ctx.root_task_id == ctx.root_task_id
    assert child_ctx.task_id and child_ctx.task_id != ctx.task_id
    assert child_ctx.attempt_id == 3
    assert child_ctx.workspace_revision == ctx.workspace_revision


def test_cancel_requested_checks_session_cancel_event_safely():
    class Cfg:
        pass

    cfg = Cfg()
    assert _cancel_requested(cfg) is False

    sess = session_ctx.SessionContext(session_id="ses_cancel_test")
    with session_ctx.use_session(sess):
        assert _cancel_requested(cfg) is False
        sess.cancel_event.set()
        assert _cancel_requested(cfg) is True

    # Outside session, no longer cancelled.
    assert _cancel_requested(cfg) is False

    # TaskRunContext cancel_event also works.
    ev = threading.Event()
    ctx = task_context(cfg)
    ctx.cancel_event = ev
    assert _cancel_requested(cfg) is False
    ev.set()
    assert _cancel_requested(cfg) is True


# ---------------------------------------------------------------------------
# 3. first_useful_action
# ---------------------------------------------------------------------------

def test_first_useful_action_skips_setup_and_prose_and_finds_lookup_repro_edit(tmp_path):
    # Skips setup, spinner, prose call, and rejected step; finds lookup.
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0),
        _ev("step", 2, t=0.2, action="setup", phase="setup"),
        _ev("step", 3, t=0.4, action="spinner"),
        _ev("call", 4, t=0.7, prompt_tokens=100, cached_tokens=20),
        _ev("step", 5, t=1.0, action="read", file="bad.py", error=True),
        _ev("step", 6, t=1.8, action="grep", file="app.py"),
        _ev("step", 7, t=2.5, action="edit", file="app.py"),
        _ev("finish", 8, t=3.0, ok=True),
    ])
    res = autopsy.autopsy(tmp_path, "last")
    assert res.first_useful_action_s == 1.8
    assert res.first_useful_action_kind == "lookup"
    body = autopsy.payload(res)
    assert body["first_useful_action"] == {"t_s": 1.8, "kind": "lookup"}

    # Finds test_repro when it comes before edit.
    _write_log(tmp_path, [
        _ev("session_start", 1, t=10.0),
        _ev("step", 2, t=10.5, action="prose"),
        _ev("test_result", 3, t=12.25, ok=False, stopped=""),
        _ev("step", 4, t=14.0, action="edit", file="app.py"),
        _ev("finish", 5, t=15.0, ok=False),
    ], name="20260101-000001-1.jsonl")
    res2 = autopsy.autopsy(tmp_path, "last")
    assert res2.first_useful_action_s == 2.25
    assert res2.first_useful_action_kind == "test_repro"

    # Finds edit when only valid edit exists.
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0),
        _ev("step", 2, t=0.9, action="write", file="x.py", ok=True),
        _ev("finish", 3, t=1.2, ok=True),
    ], name="20260101-000002-1.jsonl")
    res3 = autopsy.autopsy(tmp_path, "last")
    assert res3.first_useful_action_s == 0.9
    assert res3.first_useful_action_kind == "edit"

    # None when only setup/prose occurred.
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0),
        _ev("step", 2, t=0.3, action="setup", phase="setup"),
        _ev("call", 3, t=0.6, prompt_tokens=50),
        _ev("finish", 4, t=1.0, ok=False, changed_files=[]),
    ], name="20260101-000003-1.jsonl")
    res4 = autopsy.autopsy(tmp_path, "last")
    assert res4.first_useful_action_s is None
    assert res4.first_useful_action_kind is None
    assert autopsy.payload(res4)["first_useful_action"] is None


# ---------------------------------------------------------------------------
# 4. cache_hit_measured vs cache_hit_source
# ---------------------------------------------------------------------------

def test_cache_hit_source_distinguishes_measured_estimated_and_unknown(tmp_path):
    # Measured: cached_tokens / prompt_tokens reported.
    _write_log(tmp_path, [
        _ev("call", 1, prompt_tokens=200, cached_tokens=50, usage_reported=True, estimated=False),
        _ev("finish", 2, ok=True),
    ])
    res_m = autopsy.autopsy(tmp_path, "last")
    assert res_m.cache_hit_source == "measured"
    assert res_m.cache_hit_measured == 0.25

    # Unknown: cached_tokens omitted -> never fake 0!
    _write_log(tmp_path, [
        _ev("call", 1, prompt_tokens=200),
        _ev("finish", 2, ok=True),
    ], name="20260101-000001-1.jsonl")
    res_u = autopsy.autopsy(tmp_path, "last")
    assert res_u.cache_hit_source == "unknown"
    assert res_u.cache_hit_measured is None
    assert autopsy.payload(res_u)["cache_hit_measured"] is None

    # Estimated: usage_reported=False / estimated=True -> never fake measured!
    _write_log(tmp_path, [
        _ev("call", 1, prompt_tokens=200, cached_tokens=0, usage_reported=False, estimated=True),
        _ev("finish", 2, ok=True),
    ], name="20260101-000002-1.jsonl")
    res_e = autopsy.autopsy(tmp_path, "last")
    assert res_e.cache_hit_source == "estimated"
    assert res_e.cache_hit_measured is None


# ---------------------------------------------------------------------------
# 5. R5-NEW-07 (zero-edit runs) & R7V2-NEW-05 (clean completed traces)
# ---------------------------------------------------------------------------

def test_r5_new_07_zero_edit_failed_runs_never_say_edit_failed(tmp_path, capsys):
    # Failed zero-edit run via finish(ok=False, changed_files=[]).
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0),
        _ev("step", 2, t=0.5, action="read", file="a.py"),
        _ev("task", 3, t=1.0, applied=False, edits_ok=0, edits_failed=0),
        _ev("finish", 4, t=1.1, ok=False, stop_reason="no_progress", changed_files=[], applied=False),
        _ev("exit", 5, t=1.2, code=1),
    ])
    res = autopsy.autopsy(tmp_path, "last")
    assert res.category != "edit_failed"
    assert res.category == "zero_edits"
    assert res.incomplete is False

    assert cli.main(["autopsy", "--last", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "an edit landed" not in out
    assert "edit_failed" not in out

    # Failed zero-edit run stopped by max_total_model_calls reports budget_stop.
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0),
        _ev("finish", 2, t=1.0, ok=False, stop_reason="max_total_model_calls", changed_files=[]),
        _ev("exit", 3, t=1.1, code=1),
    ], name="20260101-000001-1.jsonl")
    res_budget = autopsy.autopsy(tmp_path, "last")
    assert res_budget.category == "budget_stop"


def test_r7v2_new_05_clean_completed_runs_report_incomplete_false(tmp_path, capsys):
    # Clean finish(ok=True)
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0),
        _ev("step", 2, t=0.5, action="read", file="a.py"),
        _ev("finish", 3, t=1.0, ok=True, changed_files=["a.py"]),
    ])
    res1 = autopsy.autopsy(tmp_path, "last")
    assert res1.incomplete is False
    assert autopsy.payload(res1)["incomplete"] is False

    assert cli.main(["autopsy", "--last", "--json", str(tmp_path)]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["incomplete"] is False

    # Clean run_end without error/cancel
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0),
        _ev("step", 2, t=0.5, action="read", file="a.py"),
        _ev("run_end", 3, t=1.0, code=0),
    ], name="20260101-000001-1.jsonl")
    assert autopsy.autopsy(tmp_path, "last").incomplete is False

    # Clean outcome="done"
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0),
        _ev("exit", 2, t=1.0, code=0, outcome="done"),
    ], name="20260101-000002-1.jsonl")
    assert autopsy.autopsy(tmp_path, "last").incomplete is False


# ---------------------------------------------------------------------------
# 6. trace_store v0.9.3 fields & pre-v0.9.3 backward compatibility
# ---------------------------------------------------------------------------

def test_trace_store_preserves_v093_fields_and_loads_legacy_traces(tmp_path):
    rev = WorkspaceRevision(index_generation=3, git_head="cafebabe1234", mutation_seq=2)
    _write_log(tmp_path, [
        _ev("session_start", 1, t=0.0, root_task_id="task_root_99", attempt_id=2),
        _ev("step", 2, t=0.4, action="setup", phase="setup", duration_ms=400.0),
        _ev("step", 3, t=1.0, action="read", file="x.py", phase="gather",
            duration_ms=250.0, root_task_id="task_root_99", attempt_id=2,
            workspace_revision=rev.to_dict(), strategy_reason="escalate_on_miss"),
        _ev("call", 4, t=1.5, prompt_tokens=100, cached_tokens=50,
            phase="answer", duration_ms=500.0, model="m", provider="p",
            root_task_id="task_root_99", attempt_id=2),
        _ev("finish", 5, t=2.0, ok=True, changed_files=["x.py"]),
    ])
    trace = trace_store.build_execution_trace(tmp_path)
    assert trace.incomplete is False
    assert trace.root_task_id == "task_root_99"
    assert trace.attempt_id == 2
    assert trace.workspace_revision == rev.to_dict()
    assert trace.strategy_reason == "escalate_on_miss"
    assert trace.phase_timings == {"setup": 400.0, "gather": 250.0, "answer": 500.0}
    assert trace.first_useful_action == {"t_s": 1.0, "kind": "lookup"}
    assert trace.cache_hit_measured == 0.5
    assert trace.cache_hit_source == "measured"

    d = trace_store.trace_to_dict(trace)
    assert d["root_task_id"] == "task_root_99"
    assert d["attempt_id"] == 2
    assert d["workspace_revision"] == rev.to_dict()
    assert d["strategy_reason"] == "escalate_on_miss"
    assert d["phase_timings"] == {"setup": 400.0, "gather": 250.0, "answer": 500.0}
    assert d["first_useful_action"] == {"t_s": 1.0, "kind": "lookup"}
    assert d["incomplete"] is False

    # Pre-v0.9.3 legacy event log without any new fields loads cleanly.
    _write_log(tmp_path, [
        _ev("step", 1, t=0.5, action="read", file="legacy.py"),
        _ev("call", 2, t=1.2, prompt_tokens=80, completion_tokens=10, model="old"),
        _ev("exit", 3, t=1.5, code=0),
    ], name="20260101-000001-1.jsonl")
    legacy = trace_store.build_execution_trace(tmp_path)
    legacy_d = trace_store.trace_to_dict(legacy)
    assert legacy_d["root_task_id"] == ""
    assert legacy_d["attempt_id"] == 1
    assert legacy_d["workspace_revision"] is None
    assert legacy_d["strategy_reason"] == ""
    assert legacy_d["phase_timings"] == {}
    assert legacy_d["first_useful_action"] == {"t_s": 0.5, "kind": "lookup"}
    assert legacy_d["cache_hit_measured"] is None
    assert legacy_d["cache_hit_source"] == "unknown"
