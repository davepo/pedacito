"""WP-9612 acceptance tests: deterministic unattended supervision.

Covers the four roadmap acceptance proofs:

1. Unchanged pending CI incurs zero model calls across repeated polls/ticks.
2. Exactly one model decision wake on new actionable evidence, with duplicate
   events deduplicated.
3. Recovery after interruption/restart preserves every pending obligation.
4. Short vs workday runs with forced cache loss: input tokens per wake,
   simulated coordinator cost, lost obligations (= 0) and recovery status.

Nothing here touches the network or a live model: the ``decide`` callback is a
local counter and the clock is injected, so every run is deterministic.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from pedacito import supervision
from pedacito.supervision import (
    Event,
    RecoveryReport,
    SupervisionEngine,
    TimerSpec,
)


class FakeClock:
    """Deterministic injectable clock."""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> float:
        self.t += seconds
        return self.t


class DecisionCounter:
    """Records every model wake and returns a scripted outcome."""

    def __init__(self, outcome: str = "ack") -> None:
        self.outcome = outcome
        self.calls: list = []

    def __call__(self, wake) -> dict:
        self.calls.append(wake)
        return {"outcome": self.outcome}


def make_engine(tmp_path: Path, decide=None, clock=None, **kwargs) -> SupervisionEngine:
    return SupervisionEngine(
        state_dir=tmp_path / "state",
        clock=clock or FakeClock(),
        decide=decide or DecisionCounter(),
        task="test campaign",
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# Proof 1: unchanged pending CI => zero model calls                            #
# --------------------------------------------------------------------------- #
def test_unchanged_pending_ci_zero_model_calls(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    poll = Event("ci_status", {"check": "lint", "status": "pending"})

    for _ in range(40):
        result = engine.ingest(poll)
        assert result.wakes == 0
        # Empty ticks with no timers must also be free.
        assert engine.tick().wakes == 0

    assert decide.calls == []
    metrics = engine.metrics()
    assert metrics["model_calls"] == 0
    assert metrics["events_ingested"] == 40
    assert metrics["events_deduplicated"] == 39  # first poll is the baseline
    assert metrics["obligations_pending"] == 0


def test_ci_failure_then_repeated_same_failure_single_wake(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)

    engine.ingest(Event("ci_status", {"check": "lint", "status": "pending"}))
    assert decide.calls == []  # baseline pending is not evidence

    failure = Event("ci_status", {"check": "lint", "status": "failure"})
    assert engine.ingest(failure).wakes == 1
    for _ in range(20):  # repeated identical failing polls
        assert engine.ingest(failure).wakes == 0
    assert len(decide.calls) == 1

    engine.ingest(Event("ci_status", {"check": "lint", "status": "success"}))
    assert len(decide.calls) == 2  # transition back is new evidence, once


# --------------------------------------------------------------------------- #
# Proof 2: exactly one wake per new actionable evidence, dedup on top          #
# --------------------------------------------------------------------------- #
def test_duplicate_events_are_deduplicated(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    result_event = Event("worker_result", {"agent": "w1", "task": "build",
                                           "result": "ok"}, event_id="wr-1")

    assert engine.ingest(result_event).wakes == 1
    # Same event_id redelivered (retry/duplicate) => deduplicated, no wake.
    assert engine.ingest(result_event).wakes == 0
    # Same payload without event_id => fingerprint dedup still suppresses.
    twin = Event("worker_result", {"agent": "w1", "task": "build", "result": "ok"})
    assert engine.ingest(twin).wakes == 0
    assert len(decide.calls) == 1
    assert engine.metrics()["events_deduplicated"] == 2


def test_batch_of_actionable_events_raises_exactly_one_wake(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    events = [
        Event("dependency", {"name": "pkg", "version": "1.1"}),
        Event("ci_status", {"check": "lint", "status": "failure"}),
        Event("worker_result", {"agent": "w1", "result": "done"}),
    ]
    result = engine.ingest(events)
    assert result.wakes == 1
    assert result.actionable == 3
    assert len(decide.calls) == 1
    assert len(result.obligations) == 3
    assert len(engine.pending_obligations()) == 3


def test_timer_windows_dedup_and_non_actionable_timers(tmp_path):
    clock = FakeClock(0.0)
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide, clock=clock)
    engine.register_timer(TimerSpec("heartbeat", 60, "beat"))
    engine.register_timer(TimerSpec("review", 3600, "review", actionable=True))

    for minute in range(0, 121):  # two hours of ticking
        engine.tick(now=float(minute * 60))

    # Heartbeat never wakes; review fires once per hour window (0, 1, 2).
    assert len(decide.calls) == 3
    # Duplicate fires inside one window are collapsed at the source.
    engine.tick(now=7200.0)  # same window as the final tick
    assert len(decide.calls) == 3

    history = engine.history(kind="timer", include_duplicates=False)
    # 121 heartbeat fires + 3 review fires across the two hours.
    assert len(history) == 124


def test_dependency_change_only_wakes_on_change(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.0"}))
    assert len(decide.calls) == 1  # first observation is new evidence
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.0"}))
    assert len(decide.calls) == 1  # unchanged => deduplicated
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.1"}))
    assert len(decide.calls) == 2  # changed => exactly one wake


# --------------------------------------------------------------------------- #
# Proof 3: recovery preserves every pending obligation                         #
# --------------------------------------------------------------------------- #
def test_recovery_after_restart_preserves_pending_obligations(tmp_path):
    clock = FakeClock()
    decide_a = DecisionCounter(outcome="defer")
    engine_a = make_engine(tmp_path, decide=decide_a, clock=clock)
    engine_a.ingest([
        Event("ci_status", {"check": "lint", "status": "pending"}),
        Event("dependency", {"name": "pkg", "version": "1.1"}),
        Event("worker_result", {"agent": "w1", "result": "ok"}),
    ])
    before = engine_a.recover()
    assert before.status == "ok"
    assert before.lost_obligations == 0
    pending_before = {o.obligation_id for o in engine_a.pending_obligations()}
    assert len(pending_before) == 2  # defer keeps both obligations pending

    # Interruption/restart: fresh engine over the same persisted state.
    decide_b = DecisionCounter(outcome="defer")
    engine_b = make_engine(tmp_path, decide=decide_b, clock=clock)
    report: RecoveryReport = engine_b.recover()
    assert report.status == "ok"
    assert report.lost_obligations == 0
    assert set(report.pending) == pending_before
    assert report.rearmed == len(pending_before)

    # Replaying the whole pre-restart stream after recovery must not wake.
    replay = [
        Event("ci_status", {"check": "lint", "status": "pending"}),
        Event("dependency", {"name": "pkg", "version": "1.1"}),
        Event("worker_result", {"agent": "w1", "result": "ok"}),
    ]
    result = engine_b.ingest(replay)
    assert result.wakes == 0
    assert result.deduplicated == 3
    assert decide_b.calls == []
    assert len(engine_b.pending_obligations()) == len(pending_before)


def test_erroring_decision_keeps_obligations_recoverable(tmp_path):
    def exploding(wake):
        raise RuntimeError("model offline")

    engine = make_engine(tmp_path, decide=exploding)
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok"}))
    assert len(engine.pending_obligations()) == 1

    report = engine.recover()
    assert report.lost_obligations == 0
    assert report.rearmed == 1
    assert engine.wake_log()[0]["outcome"] == "error"


# --------------------------------------------------------------------------- #
# Compact wake state + retrievable full history                                #
# --------------------------------------------------------------------------- #
def test_compact_wake_state_and_history_retrieval(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    engine.ingest([
        Event("ci_status", {"check": "lint", "status": "pending"}),
        Event("ci_status", {"check": "lint", "status": "failure",
                            "log": "x" * 500}),
    ])
    wake = decide.calls[0]
    compact = wake.to_compact_dict()
    assert set(compact) == {"wake_id", "generated_at", "task", "constraints",
                            "obligations", "changed_evidence", "relevant_failures",
                            "history_ref"}
    assert compact["task"] == "test campaign"
    # Stable fields serialize before volatile ones (prefix-cache friendly).
    assert list(compact) == ["task", "constraints", "obligations", "history_ref",
                             "wake_id", "generated_at", "relevant_failures",
                             "changed_evidence"]
    assert compact["relevant_failures"][0]["summary"] == "CI lint: failure"
    evidence_payload = compact["changed_evidence"][-1]["payload"]
    assert len(evidence_payload["log"]) <= 161  # bounded, not the full log
    assert compact["history_ref"]["retrievable_on_demand"] is True

    # Full history stays retrievable on demand, including the unbounded log.
    rows = engine.history(obligation_id=wake.obligations[0]["id"])
    assert rows
    long_log = max(row["payload"].get("log", "") for row in rows)
    assert long_log == "x" * 500
    assert engine.history(kind="ci_status", include_duplicates=False)


# --------------------------------------------------------------------------- #
# Cache behaviour: prefix reuse and forced cache loss                          #
# --------------------------------------------------------------------------- #
def test_cache_reuse_and_forced_cache_loss(tmp_path):
    clock = FakeClock(500.0)
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide, clock=clock)
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok"}))
    engine.ingest(Event("worker_result", {"agent": "w2", "result": "ok"}))
    first, second = engine.wake_log()
    assert second["cached_tokens"] > 0
    assert second["new_tokens"] < second["input_tokens"]

    engine.drop_cache()
    engine.ingest(Event("worker_result", {"agent": "w3", "result": "ok"}))
    third = engine.wake_log()[-1]
    assert third["cached_tokens"] == 0
    assert third["new_tokens"] == third["input_tokens"]

    # A restart is a cold cache: the prefix cache is not persisted.
    engine_b = make_engine(tmp_path, decide=decide, clock=clock)
    engine_b.ingest(Event("worker_result", {"agent": "w4", "result": "ok"}))
    assert engine_b.wake_log()[-1]["cached_tokens"] == 0


# --------------------------------------------------------------------------- #
# Proof 4: short vs workday runs with forced cache loss                        #
# --------------------------------------------------------------------------- #
COST_PER_TOKEN = 3e-6  # simulated coordinator cost ($/input token)


def _run_short(tmp_path: Path) -> tuple[SupervisionEngine, DecisionCounter]:
    clock = FakeClock(0.0)
    decide = DecisionCounter(outcome="defer")
    engine = SupervisionEngine(state_dir=tmp_path / "short", decide=decide,
                               clock=clock, task="short run",
                               cost_per_token=COST_PER_TOKEN)
    for minute in range(11):  # a short 10-minute window
        engine.ingest(Event("ci_status", {"check": "lint", "status": "pending"},
                               event_id=f"poll-{minute}"))
        engine.tick(now=float(minute * 60))
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.1"},
                        event_id="dep-short"))
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok"},
                        event_id="wr-1"))
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok"},
                        event_id="wr-1"))  # duplicate delivery
    return engine, decide


def _run_workday(tmp_path: Path) -> tuple[SupervisionEngine, DecisionCounter,
                                          RecoveryReport, list[dict]]:
    """Eight hours of routine polling plus actionable transitions, with a
    restart and a forced cache loss on the *active* engine, then a full event
    replay (every event carries an explicit event_id, as real sources do)."""
    clock = FakeClock(0.0)
    decide = DecisionCounter(outcome="defer")
    kwargs = dict(task="workday run", cost_per_token=COST_PER_TOKEN, clock=clock)
    engine = SupervisionEngine(state_dir=tmp_path / "workday", decide=decide, **kwargs)
    engine.register_timer(TimerSpec("heartbeat", 60, "beat"))

    events: list[Event] = []
    for minute in range(481):  # 8 hours, polled every minute
        clock.advance(60.0)
        poll = Event("ci_status", {"check": "lint", "status": "pending"},
                     event_id=f"poll-{minute}")
        engine.ingest(poll)
        events.append(poll)
        engine.tick(now=float(minute * 60))

        if minute == 30:
            dep = Event("dependency", {"name": "pkg", "version": "1.1"},
                        event_id="dep-30")
            engine.ingest(dep)
            events.append(dep)
        if minute == 90:
            wr = Event("worker_result", {"agent": "w1", "result": "ok"},
                       event_id="wr-90")
            engine.ingest(wr)
            events.append(wr)
        if minute == 150:
            ci = Event("ci_status", {"check": "lint", "status": "failure"},
                       event_id="ci-150")
            engine.ingest(ci)
            events.append(ci)

    # Interruption + restart mid-run: persisted obligations, and the forced
    # cache loss acts on the engine that is actually active afterwards.
    wakes_before_restart = len(engine.wake_log())
    engine_b = SupervisionEngine(state_dir=tmp_path / "workday", decide=decide,
                                 **kwargs)
    engine_b.drop_cache()
    report = engine_b.recover()

    # Replay the entire pre-restart stream: every event must deduplicate.
    replay = engine_b.ingest(events)
    assert replay.wakes == 0

    # Back to work: two more transitions after the restart.
    engine_b.ingest(Event("dependency", {"name": "pkg", "version": "1.2"},
                          event_id="dep-480"))
    engine_b.ingest(Event("ci_status", {"check": "lint", "status": "success"},
                          event_id="ci-480"))
    post_restart_wakes = engine_b.wake_log()[wakes_before_restart:]
    return engine_b, decide, report, post_restart_wakes


def test_short_vs_workday_forced_cache_loss_metrics(tmp_path):
    short_engine, short_decide = _run_short(tmp_path)
    workday_engine, workday_decide, report, post_restart_wakes = _run_workday(tmp_path)

    short_metrics = short_engine.metrics()
    workday_metrics = workday_engine.metrics()

    # --- Proof 1 holds at workday scale: 481 unchanged pending CI polls.
    assert workday_metrics["model_calls"] == len(workday_decide.calls)
    assert short_metrics["model_calls"] == len(short_decide.calls)

    # --- Proof 2: exactly one wake per actionable transition.
    # Short: dependency (1) + worker result (2); duplicate suppressed.
    assert short_metrics["wakes"] == 2
    # Workday: dependency x2 + worker result + CI failure + CI success = 5.
    assert workday_metrics["wakes"] == 5
    # Nothing else ever reached the model (heartbeat timer is non-actionable).
    assert all(w["outcome"] == "defer" for w in workday_engine.wake_log())

    # --- Proof 3: recovery after the mid-run restart.
    assert isinstance(report, RecoveryReport)
    assert report.status == "ok"
    assert report.lost_obligations == 0
    assert report.rearmed == len(report.pending) >= 1

    # --- Proof 4 metrics: input tokens per wake, cache reuse, forced loss, cost.
    short_per_wake = short_metrics["input_tokens_per_wake"]
    workday_per_wake = workday_metrics["input_tokens_per_wake"]
    assert short_per_wake == [w["input_tokens"] for w in short_engine.wake_log()]
    assert workday_per_wake == [w["input_tokens"] for w in workday_engine.wake_log()]
    assert len(short_per_wake) == 2 and len(workday_per_wake) == 5
    # Wakes stay compact in both runs (< 1000 estimated tokens each).
    assert all(tokens < 1000 for tokens in short_per_wake + workday_per_wake)
    # Cache reuse on the stable prefix while the cache is warm...
    assert workday_engine.wake_log()[1]["cached_tokens"] > 0
    assert short_engine.wake_log()[1]["cached_tokens"] > 0
    # ...and forced cache loss bills the next wake in full.
    assert len(post_restart_wakes) == 2
    assert post_restart_wakes[0]["cached_tokens"] == 0  # cold cache after restart

    short_cost = short_metrics["estimated_cost"]
    workday_cost = workday_metrics["estimated_cost"]
    assert workday_cost == pytest.approx(
        workday_metrics["new_tokens_total"] * COST_PER_TOKEN
    )
    assert 0 < short_cost < workday_cost < 1.50  # under the liability cap

    # Full history stays retrievable and includes the deduplicated replays.
    assert workday_metrics["events_deduplicated"] >= len(report.pending)
    assert workday_engine.history(include_duplicates=False)


# --------------------------------------------------------------------------- #
# Repair 1 regression: CRITICAL #1 — resolved obligation reopens on new evidence
# --------------------------------------------------------------------------- #
def test_resolved_obligation_reopens_on_new_actionable_evidence(tmp_path):
    outcomes = iter(["resolved", "defer"])

    def decide(wake):
        return {"outcome": next(outcomes)}

    engine = make_engine(tmp_path, decide=decide)
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.0"}))
    assert engine.metrics()["obligations_resolved"] == 1
    assert engine.pending_obligations() == []

    # New actionable evidence for the SAME scope must reopen the obligation.
    engine.ingest(Event("dependency", {"name": "pkg", "version": "2.0"}))
    pending = engine.pending_obligations()
    assert len(pending) == 1
    assert pending[0].status == "pending"
    assert engine.metrics()["obligations_resolved"] == 0

    # And it stays pending across a restart (defer keeps it pending).
    engine_b = make_engine(tmp_path, decide=DecisionCounter(outcome="defer"))
    report = engine_b.recover()
    assert report.lost_obligations == 0
    assert len(report.pending) == 1


# --------------------------------------------------------------------------- #
# Repair 1 regression: CRITICAL #2 — crash mid-wake loses no obligation
# --------------------------------------------------------------------------- #
class _SimulatedCrash(BaseException):
    """Not an Exception subclass: mimics KeyboardInterrupt / hard crash."""


def test_crash_mid_wake_preserves_pending_obligations(tmp_path):
    def crash(wake):
        raise _SimulatedCrash

    engine = make_engine(tmp_path, decide=crash)
    with pytest.raises(_SimulatedCrash):
        engine.ingest([
            Event("worker_result", {"agent": "w1", "result": "ok"}),
            Event("ci_status", {"check": "lint", "status": "failure"}),
        ])

    # Write-ahead checkpoint: the state file already exists with the ingested
    # events and pending obligations BEFORE the model was invoked.
    state_file = tmp_path / "state" / "supervision_state.json"
    assert state_file.exists()

    engine_b = make_engine(tmp_path, decide=DecisionCounter(outcome="defer"))
    report = engine_b.recover()
    assert report.status == "ok"
    assert report.lost_obligations == 0
    assert report.rearmed == 2  # both obligations were persisted pre-crash
    assert len(engine_b.pending_obligations()) == 2
    assert len(engine_b.history()) == 2


# --------------------------------------------------------------------------- #
# Repair 1 regression: HIGH #3 — unsafe persistence (symlinks, perms, temp)
# --------------------------------------------------------------------------- #
def test_save_refuses_symlinked_state_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        SupervisionEngine(state_dir=link, decide=DecisionCounter())


def test_save_refuses_symlinked_state_file(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("{}", encoding="utf-8")
    (state_dir / "supervision_state.json").symlink_to(elsewhere)
    with pytest.raises(ValueError, match="symlink"):
        SupervisionEngine(state_dir=state_dir, decide=DecisionCounter())


def test_state_file_is_private_and_temp_is_unique(tmp_path):
    engine = make_engine(tmp_path, decide=DecisionCounter())
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok"}))
    state_file = tmp_path / "state" / "supervision_state.json"
    import os
    assert state_file.is_file()
    if os.name == "posix":
        # Windows stat exposes a synthetic mode, not the file ACL.
        assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    # No leftover temp files in the state dir (unique PID/UUID temps cleaned up).
    leftovers = [p.name for p in (tmp_path / "state").iterdir()
                 if p.name != "supervision_state.json"]
    assert leftovers == []


# --------------------------------------------------------------------------- #
# Repair 1 regression: HIGH #4 — corrupt state file must not crash startup
# --------------------------------------------------------------------------- #
def test_corrupt_state_file_is_quarantined_not_fatal(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "supervision_state.json").write_text(
        '{"version": 1, "obligations": [truncated', encoding="utf-8"
    )
    engine = SupervisionEngine(state_dir=state_dir, decide=DecisionCounter())
    report = engine.recover()
    assert report.status == "degraded"
    assert "quarantined" in report.note
    # The corrupt file was moved aside, not left in place.
    assert not (state_dir / "supervision_state.json").exists()
    quarantined = list(state_dir.glob("supervision_state.corrupt.*.json"))
    assert len(quarantined) == 1
    # Startup continues and the engine is usable.
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok"}))
    assert engine.metrics()["model_calls"] == 1


def test_bad_schema_state_is_quarantined_not_fatal(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "supervision_state.json").write_text(
        json.dumps({"version": 1, "obligations": "not-a-list"}), encoding="utf-8"
    )
    engine = SupervisionEngine(state_dir=state_dir, decide=DecisionCounter())
    report = engine.recover()
    assert report.status == "degraded"
    assert report.obligations_total == 0
    assert len(list(state_dir.glob("supervision_state.corrupt.*.json"))) == 1


# --------------------------------------------------------------------------- #
# Repair 1 regression: HIGH #5 — no permanent fingerprint blacklist
# --------------------------------------------------------------------------- #
def test_ci_failure_success_failure_wakes_each_transition(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    statuses = ["pending", "failure", "success", "failure"]
    for status in statuses:
        engine.ingest(Event("ci_status", {"check": "lint", "status": status}))
    # pending (baseline) + failure + success + failure-regression = 3 wakes.
    assert len(decide.calls) == 3


def test_dependency_revert_wakes_each_transition(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    for version in ["1.0", "1.1", "1.0"]:  # revert must wake again
        engine.ingest(Event("dependency", {"name": "pkg", "version": version}))
    assert len(decide.calls) == 3


# --------------------------------------------------------------------------- #
# Repair 1 regression: HIGH #6 — dependency version key consistency
# --------------------------------------------------------------------------- #
def test_dependency_metadata_only_change_does_not_wake(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.0",
                                       "source": "registry"}))
    assert len(decide.calls) == 1
    # Same version, new metadata => consecutive-state duplicate, no wake.
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.0",
                                       "source": "mirror"}))
    assert len(decide.calls) == 1
    # A real version change wakes and reports [old, new] versions.
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.1",
                                       "source": "mirror"}))
    assert len(decide.calls) == 2
    changed = decide.calls[1].changed_evidence[-1]["changed"]
    assert changed == {"version": ["1.0", "1.1"]}


# --------------------------------------------------------------------------- #
# Repair 1 regression: HIGH #7 — compact wake bounding & determinism
# --------------------------------------------------------------------------- #
def test_compact_payload_recursively_bounded_and_deterministic():
    deep = {"level3": {"level4": {"level5": {"leaf": "x" * 5000}}}}
    payload_a = {"z": 1, "a": deep, "m": list(range(100)), "s": "y" * 5000}
    payload_b = {"a": deep, "m": list(range(100)), "s": "y" * 5000, "z": 1}
    compact_a = supervision._compact_payload(payload_a)
    compact_b = supervision._compact_payload(payload_b)
    assert compact_a == compact_b  # insertion order does not leak out
    assert list(compact_a) == sorted(compact_a)  # keys sorted before slicing
    assert len(compact_a["s"]) <= 161
    assert len(compact_a["m"]) <= supervision._MAX_PAYLOAD_ITEMS + 1
    # Deep nesting is cut off, not carried whole.
    leaf_text = json.dumps(compact_a["a"])
    assert "x" * 5000 not in leaf_text
    assert len(leaf_text) < 2000


def test_wake_obligations_deduplicated_and_byte_bounded(tmp_path):
    decide = DecisionCounter()
    engine = make_engine(tmp_path, decide=decide)
    # Two actionable events in one batch hitting the SAME obligation scope.
    events = [
        Event("worker_result", {"agent": "w1", "result": "ok"}),
        Event("worker_result", {"agent": "w1", "result": "done"}),
    ]
    result = engine.ingest(events)
    assert result.wakes == 1
    wake = decide.calls[0]
    ids = [o["id"] for o in wake.obligations]
    assert len(ids) == len(set(ids)) == 1  # no duplicate obligation entries

    # Many fat evidence items in one wake: the total byte budget bounds the
    # compact state even before per-payload truncation kicks in.
    decide2 = DecisionCounter()
    engine2 = make_engine(tmp_path, decide=decide2)
    fat = [
        Event("alert", {"key": f"k{i}", "blob": "z" * 5000,
                        "extra": list(range(50))})
        for i in range(10)
    ]
    engine2.ingest(fat)
    compact = json.dumps(decide2.calls[0].to_compact_dict(), default=str)
    assert len(compact) <= supervision._MAX_WAKE_BYTES + 2048


# --------------------------------------------------------------------------- #
# Repair 1 regression: MEDIUM #8 — metrics layout + prefix-cache reuse
# --------------------------------------------------------------------------- #
def test_metrics_expose_input_tokens_per_wake(tmp_path):
    engine = make_engine(tmp_path, decide=DecisionCounter())
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok"}))
    engine.ingest(Event("worker_result", {"agent": "w2", "result": "ok"}))
    metrics = engine.metrics()
    assert "input_tokens_per_wake" in metrics
    assert metrics["input_tokens_per_wake"] == [
        w["input_tokens"] for w in engine.wake_log()
    ]
    assert len(metrics["input_tokens_per_wake"]) == 2
    # Stable-prefix layout: the second wake reuses the task/constraints prefix.
    assert engine.wake_log()[1]["cached_tokens"] > 0


# --------------------------------------------------------------------------- #
# Repair 1 regression: LOW #10 — rearmed bookkeeping + explicit now pass-through
# --------------------------------------------------------------------------- #
def test_recover_rearmed_excludes_lost_obligations(tmp_path):
    engine = make_engine(tmp_path, decide=DecisionCounter(outcome="defer"))
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok"}))
    # Simulate ledger loss for the pending obligation's evidence.
    obligation = engine.pending_obligations()[0]
    engine._seen.pop(f"fp:{obligation.last_fingerprint}", None)
    engine._seen.pop(obligation.last_fingerprint, None)
    report = engine.recover()
    assert report.lost_obligations == 1
    assert report.rearmed == 0  # max(0, pending - lost)
    assert report.status == "degraded"


def test_tick_and_ingest_honor_explicit_now(tmp_path):
    engine = make_engine(tmp_path, decide=DecisionCounter(outcome="ack"))
    engine.register_timer(TimerSpec("review", 60, "review", actionable=True))
    result = engine.tick(now=5000.0)
    assert result.wakes == 1
    # The wake and the recorded event both honor the explicit `now`.
    assert engine.wake_log()[0]["at"] == 5000.0
    timer_rows = engine.history(kind="timer", include_duplicates=False)
    assert timer_rows[-1]["at"] == 5000.0
    # ingest() also accepts an explicit now.
    engine.ingest(Event("worker_result", {"agent": "w9", "result": "ok"}),
                  now=7777.0)
    assert engine.wake_log()[-1]["at"] == 7777.0
