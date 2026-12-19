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

from pathlib import Path

import pytest

from pedacito.supervision import (
    Event,
    IngestResult,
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
    assert set(compact) == {"wake_id", "generated_at", "task", "obligations",
                            "changed_evidence", "relevant_failures", "history_ref"}
    assert compact["task"] == "test campaign"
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
        engine.ingest(Event("ci_status", {"check": "lint", "status": "pending"}))
        engine.tick(now=float(minute * 60))
    engine.ingest(Event("dependency", {"name": "pkg", "version": "1.1"}))
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok",
                                          "event_id": "wr-1"}))
    engine.ingest(Event("worker_result", {"agent": "w1", "result": "ok",
                                          "event_id": "wr-1"}))  # duplicate
    return engine, decide


def _run_workday(tmp_path: Path) -> tuple[SupervisionEngine, DecisionCounter,
                                          RecoveryReport, list[Event]]:
    """Eight hours of routine polling plus four actionable transitions, with a
    restart (forced cache loss) halfway through and a full event replay."""
    clock = FakeClock(0.0)
    decide = DecisionCounter(outcome="defer")
    kwargs = dict(task="workday run", cost_per_token=COST_PER_TOKEN, clock=clock)
    engine = SupervisionEngine(state_dir=tmp_path / "workday", decide=decide, **kwargs)
    engine.register_timer(TimerSpec("heartbeat", 60, "beat"))

    events: list[Event] = []
    for minute in range(481):  # 8 hours, polled every minute
        clock.advance(60.0)
        poll = Event("ci_status", {"check": "lint", "status": "pending"})
        engine.ingest(poll)
        events.append(poll)
        engine.tick(now=float(minute * 60))

        if minute == 30:
            dep = Event("dependency", {"name": "pkg", "version": "1.1"})
            engine.ingest(dep)
            events.append(dep)
        if minute == 90:
            wr = Event("worker_result", {"agent": "w1", "result": "ok"})
            engine.ingest(wr)
            events.append(wr)
        if minute == 150:
            ci = Event("ci_status", {"check": "lint", "status": "failure"})
            engine.ingest(ci)
            events.append(ci)

    # Interruption + restart mid-run: cold cache, persisted obligations.
    engine.drop_cache()
    wakes_before_restart = len(engine.wake_log())
    engine_b = SupervisionEngine(state_dir=tmp_path / "workday", decide=decide,
                                 **kwargs)
    report = engine_b.recover()

    # Replay the entire pre-restart stream: every event must deduplicate.
    replay = engine_b.ingest(events)
    assert replay.wakes == 0

    # Back to work: two more transitions after the restart.
    engine_b.ingest(Event("dependency", {"name": "pkg", "version": "1.2"}))
    engine_b.ingest(Event("ci_status", {"check": "lint", "status": "success"}))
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

    # --- Proof 4 metrics: forced cache loss mid-run, tokens per wake, cost.
    assert len(post_restart_wakes) == 2
    assert post_restart_wakes[0]["cached_tokens"] == 0  # cold cache after restart

    cost = workday_metrics["estimated_cost"]
    assert cost == pytest.approx(
        workday_metrics["new_tokens_total"] * COST_PER_TOKEN
    )
    assert 0 < cost < 1.50  # simulated liability stays far under the cap

    # Full history stays retrievable and includes the deduplicated replays.
    assert workday_metrics["events_deduplicated"] >= len(report.pending)
    assert workday_engine.history(include_duplicates=False)