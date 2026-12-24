"""WP-9626 budget-aware completion acceptance tests.

Mandatory fixture: $10 total with $7 implementation, $2 verification and $1
recovery, plus a zero-reserve ($10/$10/$0/$0) variant, concurrent thread and
process reservation races, refusal of workers/relabeling, authorized
verification, failed verification triggering recovery, late-receipt
reconciliation across restart without double counting, and complete
exhaustion producing a deterministic local handoff with zero paid calls.
"""
from __future__ import annotations

import dataclasses
import pickle
import subprocess
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path

import pytest

from pedacito import billing
from pedacito.budget_completion import (
    AllocationError,
    BudgetAllocation,
    BudgetCompletionController,
    BudgetCompletionRefusal,
    InvalidAmountError,
    LocalContinuationRefusal,
    UntrustedOperationRefusal,
)
from pedacito.config import Config
from pedacito.llm.tokens import estimate_tokens


def _cfg(*, model: str = "gpt-mock", provider: str = "openai") -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.provider = provider
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9626-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 10.0
    cfg.price_output_per_mtok = 30.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    return cfg


def _quote(
    bound_usd: Decimal | str | float,
    *,
    model: str = "gpt-mock",
    provider: str = "openai",
    root: str = "root",
    child: str = "",
    role: str = "",
    attempt_id: str = "",
    request_id: str = "",
    retry_of: str = "",
) -> billing.Quote:
    cfg = _cfg(model=model, provider=provider)
    q = billing.quote_attempt(
        cfg,
        payload={"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10},
        max_tokens=10,
        estimate_fn=estimate_tokens,
    )
    bound = float(Decimal(str(bound_usd)))
    qid = attempt_id or f"att_{abs(hash((bound, model, root, child, role, retry_of))) % 10_000_000}"
    rid = request_id or f"req_{qid}"
    return dataclasses.replace(
        q,
        quote_id=f"qt_{qid}",
        attempt_id=qid,
        request_id=rid,
        root_task_id=root,
        child_id=child,
        role=role,
        retry_of=retry_of,
        upper_bound_usd=bound,
        defensible_upper_bound_usd=bound,
        upper_bound_proven=True,
        count_confidence=billing.COUNT_DEFENSIBLE_UPPER_BOUND,
        unknown_components=(),
    )


def _cost(usd: Decimal | str | float) -> billing.AttemptCost:
    d = Decimal(str(usd))
    micro = billing.usd_to_micro(d, rounding="half_up") or 0
    return billing.AttemptCost(
        actual_usd=float(d),
        estimated_usd=float(d),
        usage_reported=True,
        is_estimated=False,
        prompt_tokens=100,
        completion_tokens=10,
        fresh_input_tokens=100,
        cached_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        provider_tool_usd=0.0,
        billing_mode=billing.BILLING_METERED_API,
        price_status=billing.PRICE_STATUS_KNOWN,
        actual_micro_usd=micro,
        estimated_micro_usd=micro,
    )


def _ledger(tmp_path: Path, cap: str = "10", *, strict: bool = True, name: str = "ledger.json"):
    return billing.BillingLedger(
        tmp_path / name,
        root_task_id="root",
        max_cost_usd=float(Decimal(cap)),
        strict=strict,
    )


def _controller(
    ledger: billing.BillingLedger,
    *,
    total: str = "10",
    implementation: str = "7",
    verification: str = "2",
    recovery: str = "1",
    **kwargs,
) -> BudgetCompletionController:
    return BudgetCompletionController(
        ledger,
        total_usd=Decimal(total),
        implementation_usd=Decimal(implementation),
        verification_usd=Decimal(verification),
        recovery_usd=Decimal(recovery),
        **kwargs,
    )


def _reserve_settle(
    ctrl: BudgetCompletionController,
    *,
    category: str = "implementation",
    caller: str = "worker",
    grant=None,
    bound: str = "1.5",
    actual: str = "1.0",
    root: str = "root",
    child: str = "",
    role: str = "",
    model: str = "gpt-mock",
    provider: str = "openai",
    retry_of: str = "",
    accepted: bool = True,
    verification_passed: bool | None = None,
    work_id: str = "",
):
    q = _quote(
        bound,
        root=root,
        child=child,
        role=role,
        model=model,
        provider=provider,
        retry_of=retry_of,
    )
    rid = ctrl.reserve(q, category, caller, grant)
    ctrl.mark_dispatched(rid)
    ctrl.record_wire_post(rid)
    entry = ctrl.settle(
        rid,
        _cost(actual),
        accepted=accepted,
        verification_passed=verification_passed,
        work_id=work_id,
    )
    return rid, entry


# ------------------------------------------------------------- allocations


def test_allocation_validation_exact_micro_and_no_silent_enlarge(tmp_path):
    alloc = BudgetAllocation.from_usd(
        total_usd=Decimal("10"),
        implementation_usd=Decimal("7"),
        verification_usd=Decimal("2"),
        recovery_usd=Decimal("1"),
    )
    assert alloc.total_micro_usd == 10_000_000
    assert alloc.implementation_micro_usd == 7_000_000
    assert alloc.verification_micro_usd == 2_000_000
    assert alloc.recovery_micro_usd == 1_000_000
    assert alloc.total_usd == Decimal("10")
    assert alloc.unallocated_micro_usd == 0

    # Decimal 0.1 + 0.2 == 0.3 with zero binary-float drift.
    exact = BudgetAllocation.from_usd(
        total_usd=0.3, implementation_usd=0.1, verification_usd=0.2, recovery_usd=0
    )
    assert exact.total_micro_usd == 300_000
    assert (
        exact.implementation_micro_usd
        + exact.verification_micro_usd
        + exact.recovery_micro_usd
        == 300_000
    )
    # Sum <= total is allowed; implementation may be omitted as remainder.
    partial = BudgetAllocation.from_usd(total_usd="10", verification_usd="2", recovery_usd="1")
    assert partial.implementation_micro_usd == 7_000_000
    assert partial.unallocated_micro_usd == 0

    with pytest.raises(AllocationError):
        BudgetAllocation.from_usd(total_usd="10", implementation_usd="8", verification_usd="2", recovery_usd="1")
    with pytest.raises(AllocationError):
        BudgetAllocation.from_usd(total_usd="10", implementation_usd="-1")
    with pytest.raises(AllocationError):
        BudgetAllocation.from_usd(total_usd="10", implementation_usd="0.0000001")
    with pytest.raises(AllocationError):
        BudgetAllocation.from_usd(total_usd="NaN", implementation_usd="1")
    with pytest.raises(AllocationError):
        BudgetAllocation.from_usd(total_usd="10", implementation_usd=True)

    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger)
    assert ctrl.verify_invariants()["ok"] is True
    # Reopening with the same allocation is idempotent.
    same = _controller(ledger)
    assert same.status()["allocation"]["total_micro_usd"] == 10_000_000
    # Refuse silently changing/enlarging allocations on reopen.
    with pytest.raises(AllocationError):
        _controller(ledger, implementation="8", verification="1", recovery="1")
    # Existing hard ceiling ($10) cannot be enlarged; ledger cap stays $10.
    tight = _ledger(tmp_path, cap="5", name="tight.json")
    with pytest.raises(AllocationError):
        _controller(tight)
    assert float(tight.max_cost_usd) == 5.0


# ------------------------------------------------- mandatory $7/$2/$1 fixture


def test_seven_two_one_fixture_caps_trust_relabel_recovery_and_handoff(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger)
    st = ctrl.status()
    assert st["implementation"]["allocated_usd"] == 7.0
    assert st["verification"]["allocated_usd"] == 2.0
    assert st["recovery"]["allocated_usd"] == 1.0
    assert st["ledger_hard_ceiling_usd"] == 10.0

    # Spend $5.60 (80% of implementation) in four $1.40 attempts; warn before
    # exhaustion while verification/recovery remain protected.
    for _ in range(4):
        _reserve_settle(ctrl, bound="1.4", actual="1.4")
    st = ctrl.status()
    assert st["implementation"]["committed_usd"] == pytest.approx(5.6)
    assert st["implementation"]["remaining_usd"] == pytest.approx(1.4)
    assert any(
        w["code"] == "category_approaching_exhaustion" and w["category"] == "implementation"
        for w in st["warnings"]
    )
    assert st["verification"]["remaining_usd"] == pytest.approx(2.0)
    assert st["recovery"]["remaining_usd"] == pytest.approx(1.0)

    # Worker trying to spend verification funds directly is refused.
    with pytest.raises(UntrustedOperationRefusal) as exc:
        ctrl.reserve(_quote("0.5"), "verification", "worker")
    assert exc.value.reason_code == "untrusted_operation"
    # Worker relabeling quote role/child/retry/provider does not unlock
    # protected verification/recovery funds.
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.reserve(
            _quote("0.5", role="verifier", child="verify-child", retry_of="retry-9", model="verifier-model"),
            "verification",
            "worker",
        )
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.reserve(_quote("0.5", role="verifier"), "recovery", "worker")
    # A normal implementation call with misleading quote labels is still
    # classified as implementation (and capped by implementation allowance).
    rid_relabel, _ = _reserve_settle(
        ctrl, bound="0.5", actual="0.5", role="verifier", model="verifier-model",
        child="verify-child", retry_of="retry-9",
    )
    st = ctrl.status()
    assert st["verification"]["committed_usd"] == 0.0
    assert st["recovery"]["committed_usd"] == 0.0
    assert st["implementation"]["committed_usd"] == pytest.approx(6.1)
    # Still cannot exceed implementation while $3 protected remains.
    before = ledger.export_receipt()
    with pytest.raises(BudgetCompletionRefusal) as exc2:
        ctrl.reserve(_quote("1.0", attempt_id="impl-over"), "implementation", "worker")
    assert exc2.value.reason_code == "category_cap_exceeded"
    # Refused attempts never reached the billing ledger or created paid holds.
    after = ledger.export_receipt()
    assert after["entries"] == before["entries"]
    assert after["active_reservations"] == before["active_reservations"] == []

    # Authorized verification needs a controller-issued grant bound to the
    # trusted verifier caller and root; a worker cannot borrow the verifier's
    # grant token.
    vgrant = ctrl.authorize_verification(caller_id="verifier", root_task_id="root", reason="independent check")
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.reserve(_quote("1.0"), "verification", "worker", vgrant)
    # A retry/child not covered by the grant is refused even for the verifier.
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.reserve(_quote("1.0", retry_of="r1"), "verification", "verifier", vgrant)
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.reserve(_quote("1.0", child="sub"), "verification", "verifier", vgrant)
    # Authorized verification works and records verified work.
    ctrl.record_work("work-verified", description="add parser", status="implemented_unverified")
    _, ventry = _reserve_settle(
        ctrl, category="verification", caller="verifier", grant=vgrant,
        bound="1.5", actual="1.5", verification_passed=True, work_id="work-verified",
    )
    assert ventry["status"] == "settled"
    assert ctrl.status()["verification"]["committed_usd"] == pytest.approx(1.5)
    assert ctrl.status()["verification"]["remaining_usd"] == pytest.approx(0.5)
    # Grant is single-use; replay with same grant refused.
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.reserve(_quote("0.25"), "verification", "verifier", vgrant)

    # Failed verification triggers recovery allowance.
    with pytest.raises(BudgetCompletionRefusal) as no_failure:
        ctrl.authorize_recovery(caller_id="recovery")
    assert no_failure.value.reason_code == "recovery_not_eligible"
    vgrant2 = ctrl.authorize_verification(caller_id="verifier", root_task_id="root")
    _, _ = _reserve_settle(
        ctrl, category="verification", caller="verifier", grant=vgrant2,
        bound="0.5", actual="0.5", verification_passed=False, root="root",
    )
    st = ctrl.status()
    assert st["verification"]["committed_usd"] == pytest.approx(2.0)
    assert st["verification"]["exhausted"] is True
    assert len(st["verification_failures"]) == 1
    assert st["recovery"]["committed_usd"] == 0.0

    # Recovery now authorized, refused for workers, and capped at $1.
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.authorize_recovery(caller_id="worker")
    rgrant = ctrl.authorize_recovery(caller_id="recovery", reason="repair failed check")
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.reserve(_quote("0.5"), "recovery", "worker", rgrant)
    with pytest.raises(BudgetCompletionRefusal):
        ctrl.reserve(_quote("1.5"), "recovery", "recovery", rgrant)
    rid_rec, _ = _reserve_settle(
        ctrl, category="recovery", caller="recovery", grant=rgrant,
        bound="1.0", actual="1.0",
    )
    st = ctrl.status()
    assert st["recovery"]["committed_usd"] == pytest.approx(1.0)
    assert st["recovery"]["exhausted"] is True
    assert st["implementation"]["remaining_usd"] == pytest.approx(0.9)

    # Finish implementation ($0.90) to reach complete $10 exhaustion.
    _reserve_settle(ctrl, bound="0.9", actual="0.9")
    st = ctrl.status()
    assert st["zero_paid_headroom"] is True
    assert st["exhausted"] is True
    assert st["implementation"]["remaining_usd"] == 0.0
    assert st["total_remaining_usd"] == 0.0
    assert any(w["code"] == "zero_paid_headroom" for w in st["warnings"])

    # Never mark unverified work complete.
    rec = ctrl.record_work("work-unverified", description="manual fix", status="complete", verified=False)
    assert rec["verified"] is False
    assert rec["status"] == "implemented_unverified"
    with pytest.raises(BudgetCompletionRefusal) as unverified:
        ctrl.mark_complete("work-unverified")
    assert unverified.value.reason_code == "unverified_completion"

    # Local handoff at zero headroom: deterministic, useful, and ZERO paid calls.
    before_handoff = ledger.export_receipt()
    handoff = ctrl.handoff(
        objective="Finish the parser change and verify it",
        unverified_changes=["manual fix needs independent verification"],
        next_steps=["run local tests"],
    )
    after_handoff = ledger.export_receipt()
    assert handoff["paid_calls"] == 0
    assert handoff["paid_calls_in_handoff"] == 0
    assert handoff["zero_paid_headroom"] is True
    assert handoff["paid_headroom_usd"] == 0.0
    assert handoff["allocations_unchanged"] is True
    assert "Finish the parser change" in handoff["markdown"]
    assert "zero paid calls" in handoff["markdown"].lower()
    assert "work-unverified" in handoff["markdown"]
    assert "manual fix" in handoff["markdown"]
    assert any("work-verified" in str(x) for x in handoff["verified_changes"])
    assert not any("manual fix" in str(x) for x in handoff["verified_changes"])
    assert handoff["failed_attempts"]
    assert Path(handoff["handoff_path"]).exists()
    assert Path(handoff["path"]).exists()
    # No ledger entry or wire post was added by generating the handoff.
    assert after_handoff["entries"] == before_handoff["entries"]
    assert after_handoff["totals"]["wire_posts"] == before_handoff["totals"]["wire_posts"]
    assert after_handoff["totals"]["metered_api_usd"] == pytest.approx(10.0)
    assert handoff["budget"]["limits_unchanged"]["hard_ceiling_usd"] == 10.0
    assert handoff["budget"]["allocation"]["implementation_micro_usd"] == 7_000_000

    # Zero headroom does not auto-continue locally; explicit authorization does.
    assert ctrl.local_continuation_authorized() is False
    assert handoff["local_continuation_authorized"] is False
    with pytest.raises(LocalContinuationRefusal):
        ctrl.begin_local_continuation()
    local_grant = ctrl.authorize_local_continuation(authorized_by="owner", reason="local triage")
    started = ctrl.begin_local_continuation(local_grant)
    assert started["allowed"] is True
    assert started["mode"] == "local_only"
    assert started["paid_calls"] == 0
    final_receipt = ledger.export_receipt()
    assert final_receipt["entries"] == after_handoff["entries"]
    assert final_receipt["totals"]["wire_posts"] == after_handoff["totals"]["wire_posts"]
    assert ctrl.status()["allocation"]["implementation_micro_usd"] == 7_000_000
    assert float(ledger.max_cost_usd) == 10.0
    assert ctrl.verify_invariants()["ok"] is True


# ---------------------------------------------------- zero reserve variant


def test_zero_reserve_variant_separate_caps_and_handoff(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger, total="10", implementation="10", verification="0", recovery="0")
    st = ctrl.status()
    assert st["implementation"]["allocated_usd"] == 10.0
    assert st["verification"]["allocated_usd"] == 0.0
    assert st["recovery"]["allocated_usd"] == 0.0

    _reserve_settle(ctrl, bound="1.0", actual="1.0")
    vgrant = ctrl.authorize_verification(caller_id="verifier", root_task_id="root")
    with pytest.raises(BudgetCompletionRefusal) as verr:
        ctrl.reserve(_quote("0.5"), "verification", "verifier", vgrant)
    assert verr.value.reason_code == "category_cap_exceeded"
    assert ctrl.status()["verification"]["committed_usd"] == 0.0

    # Failed verification (recorded locally) still cannot borrow from the
    # zero recovery allowance.
    ctrl.record_verification("work-zero", passed=False, reason="check failed")
    rgrant = ctrl.authorize_recovery(caller_id="recovery")
    with pytest.raises(BudgetCompletionRefusal) as rerr:
        ctrl.reserve(_quote("0.5"), "recovery", "recovery", rgrant)
    assert rerr.value.reason_code == "category_cap_exceeded"

    # Implementation can use the full $10; each reservation <= $2 cap.
    _reserve_settle(ctrl, bound="2.0", actual="2.0")
    _reserve_settle(ctrl, bound="2.0", actual="2.0")
    _reserve_settle(ctrl, bound="2.0", actual="2.0")
    _reserve_settle(ctrl, bound="2.0", actual="2.0")
    _reserve_settle(ctrl, bound="1.0", actual="1.0")
    st = ctrl.status()
    assert st["implementation"]["committed_usd"] == pytest.approx(10.0)
    assert st["zero_paid_headroom"] is True
    before = ledger.export_receipt()
    handoff = ctrl.handoff(objective="zero reserve variant", verified_changes=["verified change"])
    after = ledger.export_receipt()
    assert handoff["paid_calls"] == 0
    assert handoff["zero_paid_headroom"] is True
    assert handoff["paid_headroom_usd"] == 0.0
    assert "verified change" in handoff["verified_changes"]
    assert after["entries"] == before["entries"]
    assert after["totals"]["wire_posts"] == before["totals"]["wire_posts"]


# ------------------------------------------------------------ concurrency


def test_concurrent_thread_reservations_never_overspend_category(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger, total="10", implementation="1", verification="8", recovery="1")
    assert ctrl.status()["implementation"]["allocated_usd"] == 1.0
    barrier = threading.Barrier(8)
    results: list[str] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        local = BudgetCompletionController(
            ledger,
            total_usd=Decimal("10"),
            implementation_usd=Decimal("1"),
            verification_usd=Decimal("8"),
            recovery_usd=Decimal("1"),
        )
        q = _quote("0.6", attempt_id=f"thread-att-{i}", request_id=f"thread-req-{i}")
        barrier.wait()
        try:
            local.reserve(q, "implementation", "worker")
            outcome = "ok"
        except BudgetCompletionRefusal as exc:
            outcome = exc.reason_code
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not any(t.is_alive() for t in threads)
    assert results.count("ok") == 1
    assert results.count("category_cap_exceeded") == 7
    st = ctrl.status()
    assert st["implementation"]["committed_usd"] == pytest.approx(0.6)
    assert st["implementation"]["remaining_usd"] == pytest.approx(0.4)
    receipt = ledger.export_receipt()
    assert len(receipt["active_reservations"]) == 1
    assert receipt["totals"]["reserved_usd"] == pytest.approx(0.6)


def test_concurrent_process_reservations_never_overspend_category(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger, total="10", implementation="1", verification="8", recovery="1")
    state_path = ctrl.state_path
    worker_code = """
import pathlib, pickle, sys, time
from decimal import Decimal
from pedacito import billing
from pedacito.budget_completion import BudgetCompletionController, BudgetCompletionRefusal
payload = pickle.loads(pathlib.Path(sys.argv[1]).read_bytes())
pathlib.Path(payload["ready_path"]).write_text("ready", encoding="utf-8")
barrier = pathlib.Path(payload["barrier_path"])
deadline = time.time() + 30.0
while not barrier.exists():
    if time.time() > deadline:
        raise SystemExit(3)
    time.sleep(0.002)
ledger = billing.BillingLedger(
    payload["ledger_path"], root_task_id="root", max_cost_usd=10.0, strict=True
)
ctrl = BudgetCompletionController(
    ledger,
    total_usd=Decimal("10"),
    implementation_usd=Decimal("1"),
    verification_usd=Decimal("8"),
    recovery_usd=Decimal("1"),
    state_path=payload["state_path"],
)
try:
    ctrl.reserve(payload["quote"], "implementation", "worker")
    out = "ok"
except BudgetCompletionRefusal as exc:
    out = exc.reason_code
pathlib.Path(payload["result_path"]).write_text(out, encoding="utf-8")
"""
    barrier = tmp_path / "barrier.flag"
    procs = []
    result_paths = []
    for i in range(4):
        ready = tmp_path / f"ready_{i}.flag"
        result = tmp_path / f"result_{i}.txt"
        payload_path = tmp_path / f"payload_{i}.pkl"
        q = _quote("0.6", attempt_id=f"proc-att-{i}", request_id=f"proc-req-{i}")
        payload_path.write_bytes(pickle.dumps({
            "ledger_path": str(ledger.ledger_path),
            "state_path": str(state_path),
            "quote": q,
            "ready_path": str(ready),
            "barrier_path": str(barrier),
            "result_path": str(result),
        }))
        procs.append(subprocess.Popen(
            [sys.executable, "-c", worker_code, str(payload_path)],
            cwd=str(Path.cwd()),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ))
        result_paths.append(result)
    deadline = time.time() + 30.0
    while not all((tmp_path / f"ready_{i}.flag").exists() for i in range(4)):
        if time.time() > deadline:
            for proc in procs:
                proc.kill()
            pytest.fail("subprocess workers did not reach the concurrent barrier")
        time.sleep(0.005)
    barrier.write_text("go", encoding="utf-8")
    outputs = []
    for proc, result in zip(procs, result_paths):
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, stderr or stdout
        outputs.append(result.read_text(encoding="utf-8").strip())
    assert outputs.count("ok") == 1
    assert outputs.count("category_cap_exceeded") == 3
    st = ctrl.status()
    assert st["implementation"]["committed_usd"] == pytest.approx(0.6)
    receipt = ledger.export_receipt()
    assert len(receipt["active_reservations"]) == 1


# -------------------------------------------- restart / late receipts


def test_late_receipts_and_replay_reconcile_once_across_restart(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl1 = _controller(ledger)
    rid_amb, _ = None, None
    q1 = _quote("1.0", attempt_id="late-1", request_id="late-req-1")
    rid_amb = ctrl1.reserve(q1, "implementation", "worker")
    ctrl1.mark_dispatched(rid_amb)
    ctrl1.record_wire_post(rid_amb)
    ctrl1.retain_ambiguous(rid_amb, reason="post-accept disconnect")
    st = ctrl1.status()
    assert st["implementation"]["committed_usd"] == pytest.approx(1.0)

    # Restart: new process/controller reopens durable ledger and state.
    ledger2 = _ledger(tmp_path, cap="10")
    ctrl2 = _controller(ledger2)
    st = ctrl2.status()
    assert st["implementation"]["committed_usd"] == pytest.approx(1.0)
    applied = ctrl2.reconcile_late_receipt(rid_amb, "0.4", note="late provider receipt")
    assert applied["applied"] is True
    assert applied["category"] == "implementation"
    assert applied["charge_micro_usd"] == 400_000
    st = ctrl2.status()
    assert st["implementation"]["committed_usd"] == pytest.approx(0.4)
    # Replaying the same late receipt does not double count.
    replay = ctrl2.reconcile_late_receipt(rid_amb, "0.4", note="duplicate replay")
    assert replay["applied"] is False
    assert ctrl2.status()["implementation"]["committed_usd"] == pytest.approx(0.4)

    # Settle a second reservation, restart again, replay settle and import
    # receipt: all idempotent, totals unchanged.
    q2 = _quote("0.5", attempt_id="late-2", request_id="late-req-2")
    rid2 = ctrl2.reserve(q2, "implementation", "worker")
    ctrl2.mark_dispatched(rid2)
    ctrl2.settle(rid2, _cost("0.25"))
    assert ctrl2.status()["implementation"]["committed_usd"] == pytest.approx(0.65)
    receipt_before = ledger2.export_receipt()

    ledger3 = _ledger(tmp_path, cap="10")
    ctrl3 = _controller(ledger3)
    assert ctrl3.status()["implementation"]["committed_usd"] == pytest.approx(0.65)
    replayed = ctrl3.settle(rid2, _cost("0.9"))
    assert replayed["actual_usd"] == pytest.approx(0.25)
    assert ctrl3.status()["implementation"]["committed_usd"] == pytest.approx(0.65)
    imported = ctrl3.import_receipt(receipt_before)
    assert imported["totals"]["metered_api_usd"] == pytest.approx(0.65)
    assert ctrl3.status()["implementation"]["committed_usd"] == pytest.approx(0.65)
    imported_again = ctrl3.import_receipt(receipt_before)
    assert imported_again["totals"]["metered_api_usd"] == pytest.approx(0.65)
    st = ctrl3.status()
    assert st["implementation"]["remaining_usd"] == pytest.approx(6.35)
    assert ctrl3.verify_invariants()["ok"] is True


# ------------------------------------------- forecast and warnings


def test_forecast_from_comparable_observed_work_with_uncertainty_bounds(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger, total="10", implementation="4", verification="4", recovery="2")
    for bound, usd, model in (
        ("1.0", "0.5", "gpt-mock"),
        ("1.0", "1.0", "gpt-mock"),
        ("1.5", "1.5", "gpt-mock"),
        ("1.0", "0.2", "gpt-mock"),
        ("0.1", "0.01", "other-model"),
    ):
        _reserve_settle(ctrl, bound=bound, actual=usd, model=model)
    st = ctrl.status()
    # 3.2 of 4.0 = 80% -> warning before exhaustion.
    assert st["implementation"]["committed_usd"] == pytest.approx(3.21)
    assert any(
        w["code"] == "category_approaching_exhaustion" and w["category"] == "implementation"
        for w in st["warnings"]
    )
    assert st["implementation"]["exhausted"] is False

    fc = ctrl.forecast("implementation", remaining_steps=2, comparable_to=_quote("1.0", model="gpt-mock"))
    assert fc["comparable_observations"] == 4
    assert fc["matched_by"] == "category+identity"
    assert fc["mean_cost_usd"] == pytest.approx(0.8)
    assert fc["expected_cost_usd"] == pytest.approx(1.6)
    assert fc["low_cost_usd"] == pytest.approx(0.4)
    assert fc["high_cost_usd"] == pytest.approx(3.0)
    assert fc["uncertainty"] == "observed_min_max_range_not_guarantee"
    assert fc["expected_within_remaining"] is False
    assert fc["high_within_remaining"] is False
    assert fc["guarantee"] is False
    # Sparse/no observations stays unknown rather than guessing.
    empty = ctrl.forecast("recovery", remaining_steps=1)
    assert empty["comparable_observations"] == 0
    assert empty["expected_cost_usd"] is None
    assert empty["uncertainty"] == "unknown_insufficient_observations"
    # Exhaustion warning appears only once fully exhausted.
    _reserve_settle(ctrl, bound="0.79", actual="0.79")
    st = ctrl.status()
    assert st["implementation"]["exhausted"] is True
    assert any(w["code"] == "category_exhausted" for w in st["warnings"])
    assert any(w["code"] == "zero_paid_headroom" for w in st["warnings"]) is False


# ------------------------------------------------- WP-9626 repair 1 regressions


def test_repair1_total_ceiling_enforced_and_verify_invariants(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger)
    assert ctrl.verify_invariants()["ok"] is True
    assert ctrl.verify_invariants()["total_within_ceiling"] is True

    # Simulate an otherwise category-fitting reservation when mapped category
    # commitment is corrupted above the total ceiling: total check must refuse.
    monkeypatch.setattr(
        ctrl,
        "_committed_by_category_locked",
        lambda state, lstate: {
            "implementation": 0,
            "verification": 10_000_001,
            "recovery": 0,
        },
    )
    with pytest.raises(BudgetCompletionRefusal) as exc:
        ctrl.reserve(_quote("2.0"), "implementation", "worker")
    assert exc.value.reason_code == "total_ceiling_exceeded"
    assert ledger.export_receipt()["active_reservations"] == []

    inv = ctrl.verify_invariants()
    assert inv["ok"] is False
    assert inv["total_within_ceiling"] is False
    assert inv["total_committed_micro_usd"] == 10_000_001
    assert inv["total_allocated_micro_usd"] == 10_000_000


def test_repair1_quote_bound_fallback_and_non_positive_refusal(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger, total="10", implementation="3", verification="3", recovery="3")
    # defensible=None falls back to upper_bound_usd (1.5).
    q_none = dataclasses.replace(_quote("1.5"), defensible_upper_bound_usd=None)
    rid = ctrl.reserve(q_none, "implementation", "worker")
    ctrl.settle(rid, _cost("1.5"))
    assert ctrl.status()["implementation"]["committed_usd"] == pytest.approx(1.5)
    # defensible=0 also falls back to positive upper_bound_usd (2.0 > 1.5 left).
    q_zero_def = dataclasses.replace(_quote("2.0"), defensible_upper_bound_usd=0.0)
    before = ledger.export_receipt()
    with pytest.raises(BudgetCompletionRefusal) as exc:
        ctrl.reserve(q_zero_def, "implementation", "worker")
    assert exc.value.reason_code == "category_cap_exceeded"
    # Positive defensible+upper uses the conservative positive maximum.
    q_max = dataclasses.replace(
        _quote("1.6"), defensible_upper_bound_usd=1.0, upper_bound_usd=1.6
    )
    with pytest.raises(BudgetCompletionRefusal) as exc_max:
        ctrl.reserve(q_max, "implementation", "worker")
    assert exc_max.value.reason_code == "category_cap_exceeded"
    # Non-positive metered bounds are refused (never treated as a free call).
    for q_bad in (
        dataclasses.replace(_quote("1.0"), defensible_upper_bound_usd=0.0, upper_bound_usd=0.0),
        dataclasses.replace(_quote("1.0"), defensible_upper_bound_usd=None, upper_bound_usd=None),
        dataclasses.replace(_quote("1.0"), defensible_upper_bound_usd=-1.0, upper_bound_usd=0.0),
    ):
        with pytest.raises(BudgetCompletionRefusal) as bad:
            ctrl.reserve(q_bad, "implementation", "worker")
        assert bad.value.reason_code == "non_positive_bound"
    assert ledger.export_receipt()["entries"] == before["entries"]


def test_repair1_grant_scope_rejects_empty_quote_root_or_child(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger)
    grant = ctrl.authorize_verification(
        caller_id="verifier", root_task_id="root", child_id="verify-child"
    )
    # Grant binds root, quote root empty -> must not bypass.
    with pytest.raises(BudgetCompletionRefusal) as root_empty:
        ctrl.reserve(
            _quote("0.5", root="", child="verify-child"),
            "verification",
            "verifier",
            grant,
        )
    assert root_empty.value.reason_code == "grant_scope_mismatch"
    # Grant binds child, quote child empty -> must not bypass.
    with pytest.raises(BudgetCompletionRefusal) as child_empty:
        ctrl.reserve(
            _quote("0.5", root="root", child=""),
            "verification",
            "verifier",
            grant,
        )
    assert child_empty.value.reason_code == "grant_scope_mismatch"
    assert ledger.export_receipt()["active_reservations"] == []
    st = ctrl.status()
    assert st["verification"]["committed_micro_usd"] == 0
    # Authorized matching scope still works and consumes the grant once.
    ok_rid = ctrl.reserve(
        _quote("0.5", root="root", child="verify-child"),
        "verification",
        "verifier",
        grant,
    )
    assert ok_rid


def test_repair1_late_receipt_rejects_invalid_amount_without_wiping_liability(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger)
    rid = ctrl.reserve(_quote("1.0"), "implementation", "worker")
    ctrl.mark_dispatched(rid)
    ctrl.record_wire_post(rid)
    ctrl.retain_ambiguous(rid, reason="awaiting late receipt")
    assert ctrl.status()["implementation"]["committed_usd"] == pytest.approx(1.0)
    for bad in (None, True, False, -0.01, "-1", "NaN", "Infinity", "not-a-number", "", object()):
        with pytest.raises((InvalidAmountError, ValueError, BudgetCompletionRefusal)):
            ctrl.reconcile_late_receipt(rid, bad)
        assert ctrl.status()["implementation"]["committed_usd"] == pytest.approx(1.0)
        ent = ledger.export_receipt()["entries"][0]
        assert ent["status"] == "ambiguous_retained"
        assert ent["retained_liability_usd"] == pytest.approx(1.0)
    applied = ctrl.reconcile_late_receipt(rid, "0.4")
    assert applied["applied"] is True
    assert ctrl.status()["implementation"]["committed_usd"] == pytest.approx(0.4)


def test_repair1_record_work_invalidates_prior_verification(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger)
    ctrl.record_work("work-a", description="first revision")
    verified = ctrl.record_verification("work-a", passed=True, evidence=["bundle:rev1"])
    assert verified["verified"] is True
    assert ctrl.mark_complete("work-a")["completed"] is True
    # Any new update invalidates prior verification (and attempted completion).
    updated = ctrl.record_work(
        "work-a", description="second revision", status="complete", verified=True
    )
    assert updated["verified"] is False
    assert updated["status"] == "implemented_unverified"
    with pytest.raises(BudgetCompletionRefusal) as exc:
        ctrl.mark_complete("work-a")
    assert exc.value.reason_code == "unverified_completion"
    reverified = ctrl.record_verification("work-a", passed=True, evidence=["bundle:rev2"])
    assert reverified["verified"] is True
    assert ctrl.mark_complete("work-a")["completed"] is True


def test_repair1_paid_headroom_consistent_with_unallocated_and_ledger_min(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger, total="10", implementation="5", verification="2", recovery="1")
    st = ctrl.status()
    assert st["paid_headroom_usd"] == pytest.approx(8.0)
    assert st["unallocated_headroom_usd"] == pytest.approx(2.0)
    assert st["total_remaining_usd"] == pytest.approx(10.0)
    assert st["zero_paid_headroom"] is False
    _reserve_settle(ctrl, bound="2.0", actual="2.0")
    _reserve_settle(ctrl, bound="1.0", actual="1.0")
    st = ctrl.status()
    assert st["categories"]["implementation"]["remaining_usd"] == pytest.approx(2.0)
    assert st["paid_headroom_usd"] == pytest.approx(5.0)
    assert st["unallocated_headroom_usd"] == pytest.approx(2.0)
    # Direct ledger exposure outside controller categories lowers ledger
    # remaining below category headroom and becomes the binding minimum.
    ext1 = ledger.reserve(_quote("1.5", attempt_id="ext-1", request_id="ext-req-1"))
    ext2 = ledger.reserve(_quote("1.5", attempt_id="ext-2", request_id="ext-req-2"))
    assert ext1 and ext2
    st = ctrl.status()
    assert st["ledger_remaining_micro_usd"] == 4_000_000
    assert st["paid_headroom_micro_usd"] == 4_000_000
    assert st["paid_headroom_usd"] == pytest.approx(4.0)
    assert st["zero_paid_headroom"] is False

    # All spendable categories exhausted while unallocated remainder stays
    # separate: paid_headroom is zero and consistent with zero_paid_headroom.
    ledger2 = _ledger(tmp_path, cap="10", name="unallocated.json")
    ctrl2 = _controller(
        ledger2, total="10", implementation="5", verification="0", recovery="0"
    )
    _reserve_settle(ctrl2, bound="2.0", actual="2.0")
    _reserve_settle(ctrl2, bound="2.0", actual="2.0")
    _reserve_settle(ctrl2, bound="1.0", actual="1.0")
    st2 = ctrl2.status()
    assert st2["paid_headroom_usd"] == 0.0
    assert st2["paid_headroom_micro_usd"] == 0
    assert st2["zero_paid_headroom"] is True
    assert st2["unallocated_headroom_usd"] == pytest.approx(5.0)
    assert st2["total_remaining_usd"] == pytest.approx(5.0)
    handoff = ctrl2.handoff(objective="allocated categories exhausted")
    assert handoff["paid_headroom_usd"] == 0.0
    assert handoff["paid_headroom_micro_usd"] == 0
    assert handoff["zero_paid_headroom"] is True
    assert handoff["unallocated_headroom_usd"] == pytest.approx(5.0)
    assert handoff["budget"]["paid_headroom_usd"] == 0.0
    assert handoff["budget"]["unallocated_usd"] == pytest.approx(5.0)
    assert "Spendable paid headroom remaining: **$0.000000**" in handoff["markdown"]
    assert "unallocated $5.000000" in handoff["markdown"]


def test_repair1_from_micro_rejects_bool_and_float_values():
    ok = BudgetAllocation.from_micro(
        total_micro_usd=10,
        implementation_micro_usd=5,
        verification_micro_usd=3,
        recovery_micro_usd=2,
    )
    assert ok.total_micro_usd == 10
    for kwargs in (
        dict(total_micro_usd=True, implementation_micro_usd=1, verification_micro_usd=0, recovery_micro_usd=0),
        dict(total_micro_usd=10.0, implementation_micro_usd=5, verification_micro_usd=3, recovery_micro_usd=2),
        dict(total_micro_usd=10, implementation_micro_usd=5.0, verification_micro_usd=3, recovery_micro_usd=2),
        dict(total_micro_usd=10, implementation_micro_usd=5, verification_micro_usd=False, recovery_micro_usd=2),
    ):
        with pytest.raises(AllocationError):
            BudgetAllocation.from_micro(**kwargs)


def test_repair1_forecast_filters_comparable_work_by_role(tmp_path):
    ledger = _ledger(tmp_path, cap="10")
    ctrl = _controller(ledger, total="10", implementation="4", verification="3", recovery="3")
    _reserve_settle(ctrl, bound="1.0", actual="0.5", role="reviewer")
    _reserve_settle(ctrl, bound="1.0", actual="1.0", role="")
    _reserve_settle(ctrl, bound="1.5", actual="1.5", role="reviewer")
    fc = ctrl.forecast(
        "implementation", remaining_steps=1, comparable_to={"role": "reviewer"}
    )
    assert fc["comparable_observations"] == 2
    assert fc["matched_by"] == "category+identity"
    assert fc["mean_cost_usd"] == pytest.approx(1.0)
    assert fc["low_cost_usd"] == pytest.approx(0.5)
    assert fc["high_cost_usd"] == pytest.approx(1.5)
    fc_quote = ctrl.forecast(
        "implementation", remaining_steps=1, comparable_to=_quote("1.0", role="reviewer")
    )
    assert fc_quote["comparable_observations"] == 2
