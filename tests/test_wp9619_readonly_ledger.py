"""WP-9619 P0 — read-only ledger open regression.

Read-only reporting must open durable ledger state without rewriting the
ledger file, bumping its revision or mutating accounting state, while the
default writer behavior, strict enforcement, lock/authorization semantics,
fail-closed missing-ledger handling and the consumer read-only workaround
stay intact. No network and no paid probes: sockets are blocked during the
reporting phases and any attempt fails the test.
"""
from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing  # noqa: E402
from pedacito import usage_reporting as ur  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.price_input_per_mtok = 2.0
    cfg.price_output_per_mtok = 8.0
    cfg.price_cached_per_mtok = 0.5
    cfg.price_cache_write_per_mtok = 8.0
    cfg.sources["price_input_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_output_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_cached_per_mtok"] = "profile 'mock' (explicit)"
    cfg.sources["price_cache_write_per_mtok"] = "profile 'mock' (explicit)"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _quote(cfg: Config, **kw):
    kw.setdefault("max_tokens", 200)
    return billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}]},
        wire_model=cfg.model, **kw)


def _settle_attempt(ledger, cfg, *, usage=None, now=None, **quote_kw):
    quote = _quote(cfg, **quote_kw)
    rid = ledger.reserve(quote, now=now)
    ledger.mark_dispatched(rid, now=now)
    cost = billing.compute_actual_cost(quote, usage)
    entry = ledger.settle(rid, cost, seconds=0.1, now=now)
    return rid, quote, cost, entry


def _authorized_ledger(tmp_path, *, name="task_ro", strict=False,
                       max_cost_usd=0.0, project_id="proj_ro"):
    """Ledger inside the instance-authorized project state directory."""
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    path = root / ".pedacito" / "billing" / f"{name}.json"
    ledger = billing.create_task_ledger(
        name, max_cost_usd=max_cost_usd, strict=strict,
        ledger_path=path, project_id=project_id)
    return root, path, ledger


def _revision(path: Path) -> int:
    return int(json.loads(path.read_text(encoding="utf-8")).get("revision") or 0)


def _block_network(monkeypatch):
    """Any outbound socket use during reporting fails the test loudly."""

    def _blocked(*args, **kwargs):
        raise AssertionError(
            "report paths must never make network/inference calls")

    monkeypatch.setattr(socket, "socket", _blocked)


_R7_USAGE = {"prompt_tokens": 1000, "completion_tokens": 200,
             "cached_tokens": 400,
             "completion_tokens_details": {"reasoning_tokens": 80}}


# ------------------------------------------------- resolve is read-only


def test_resolve_project_ledger_never_mutates_bytes_or_revision(tmp_path):
    root, path, ledger = _authorized_ledger(tmp_path)
    cfg = _cfg()
    rid, _, _, _ = _settle_attempt(ledger, cfg, usage=_R7_USAGE)
    ledger.apply_receipt_correction({
        "source_id": "s_stmt", "sequence": 1, "version": 1,
        "reservation_id": rid, "actual_micro_usd": 2000})

    bytes0 = path.read_bytes()
    rev0 = _revision(path)

    led = ur.resolve_project_ledger(root, root_task_id="task_ro")
    assert led.read_only is True
    assert led.ledger_path == path.resolve() or led.ledger_path == path
    # The reported defect: constructing the ledger for a report scope used
    # to bump the revision and rewrite the file bytes.
    assert path.read_bytes() == bytes0
    assert _revision(path) == rev0

    rep = ur.project_usage(led, ur.UsageQuery())
    # Read-only open still reads the true durable state (correction applied).
    assert rep["detail"]["attempts"][0]["cost"]["actual_micro_usd"] == 2000
    assert rep["summary"]["known_cost"]["amount_micro_usd"] == 2000
    assert rep["identity"]["ledger_revision"] == rev0
    assert path.read_bytes() == bytes0
    assert _revision(path) == rev0


def test_report_paths_refresh_export_compare_never_mutate(
        tmp_path, monkeypatch):
    root, path, ledger = _authorized_ledger(tmp_path)
    cfg = _cfg()
    rid, _, _, _ = _settle_attempt(ledger, cfg, usage=_R7_USAGE)

    bytes0 = path.read_bytes()
    rev0 = _revision(path)

    _block_network(monkeypatch)
    led = ur.resolve_project_ledger(root, root_task_id="task_ro")
    rep = ur.project_usage(led, ur.UsageQuery())
    assert rep["summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert rep["coverage"]["dispatched_attempts"] == 1
    ur.export_usage_json(rep)
    ur.export_usage_csv(rep)
    ur.rule_counters(rep)
    cmp = ur.compare_statement(rep, [
        {"charge_id": "c1", "reservation_id": rid, "micro_usd": 3000},
        {"charge_id": "c2", "micro_usd": 777},  # account-only synthetic
    ])
    assert len(cmp["matched"]) == 1 and len(cmp["account_only"]) == 1
    hr = ur.compute_headroom(led)
    assert hr["status"] in ("uncapped", "unbounded", "bounded")
    agg = ur.aggregate_usage([led])
    assert agg["identity"]["revision_consistent"] is True
    assert agg["identity"]["ledger_revision"] == rev0
    # Refresh: re-resolve and re-project the durable snapshot again.
    led2 = ur.resolve_project_ledger(root, root_task_id="task_ro")
    rep2 = ur.project_usage(led2, ur.UsageQuery(scope="project"))
    assert rep2["identity"]["ledger_revision"] == rev0

    # Nothing above may touch ledger bytes, revision or the network.
    assert path.read_bytes() == bytes0
    assert _revision(path) == rev0


# --------------------------------------------------- mutation is refused


def test_readonly_handle_refuses_mutating_operations(tmp_path):
    root, path, ledger = _authorized_ledger(tmp_path)
    cfg = _cfg()
    _settle_attempt(ledger, cfg, usage=_R7_USAGE)
    bytes0 = path.read_bytes()
    rev0 = _revision(path)

    led = ur.resolve_project_ledger(root, root_task_id="task_ro")
    quote = _quote(cfg)
    with pytest.raises(billing.BillingError):
        led.reserve(quote)
    with pytest.raises(billing.BillingError):
        led.mark_dispatched("rid_unknown")
    with pytest.raises(billing.BillingError):
        led.apply_receipt_correction({
            "source_id": "s_x", "sequence": 1, "version": 1,
            "reservation_id": "rid_unknown", "actual_micro_usd": 1})
    # Bytes and revision survive the refused mutations untouched.
    assert path.read_bytes() == bytes0
    assert _revision(path) == rev0
    # Read paths on the same handle keep working.
    assert led.ledger_revision() == rev0
    assert led.snapshot()["poisoned"] is False
    assert ur.project_usage(led, ur.UsageQuery())[
        "summary"]["known_cost"]["amount_micro_usd"] == 3000
    assert path.read_bytes() == bytes0


# ------------------------------------------------------- strict semantics


def test_strict_mode_semantics_preserved(tmp_path):
    root, path, strict_led = _authorized_ledger(
        tmp_path, name="task_strict", strict=True, max_cost_usd=0.01)
    cfg = _cfg()
    _settle_attempt(strict_led, cfg,
                    usage={"prompt_tokens": 10, "completion_tokens": 5})
    # Strict cap refusal still enforced on the writer handle (WP-9611).
    with pytest.raises(billing.StrictBudgetRefusal):
        strict_led.reserve(_quote(cfg, max_tokens=100000))
    assert json.loads(path.read_text(encoding="utf-8"))["budget_mode"] == "strict"

    bytes0 = path.read_bytes()
    rev0 = _revision(path)
    # Read-only open mirrors persisted strictness; never weakens it.
    ro = ur.resolve_project_ledger(root, root_task_id="task_strict")
    assert ro.strict is True
    ro2 = billing.BillingLedger.open_read_only(path)
    assert ro2.strict is True
    hr = ur.compute_headroom(ro)
    assert hr["enforcement"] == "strict"
    assert hr["guarantee"] is True
    assert hr["status"] == "bounded"
    # strict=True on a read-only open tightens the in-memory view only.
    advisory_root, advisory_path, advisory = _authorized_ledger(
        tmp_path, name="task_advisory")
    _settle_attempt(advisory, cfg, usage=_R7_USAGE)
    a_bytes0 = advisory_path.read_bytes()
    a_rev0 = _revision(advisory_path)
    ro_a = billing.BillingLedger.open_read_only(advisory_path, strict=True)
    assert ro_a.strict is True
    assert json.loads(advisory_path.read_text(encoding="utf-8"))["budget_mode"] == "advisory"
    assert advisory_path.read_bytes() == a_bytes0
    assert _revision(advisory_path) == a_rev0
    assert path.read_bytes() == bytes0
    assert _revision(path) == rev0


# -------------------------------------------------- default writer intact


def test_default_writer_behavior_unchanged(tmp_path):
    path = tmp_path / "writer.json"
    cfg = _cfg()
    ledger = billing.BillingLedger(
        path, root_task_id="task_w", max_cost_usd=0.0, project_id="proj_w")
    assert ledger.read_only is False
    _settle_attempt(ledger, cfg, usage=_R7_USAGE)
    bytes0 = path.read_bytes()
    rev0 = _revision(path)
    # Writer reopens keep persisting root metadata and bumping revision
    # (pre-existing semantics for execution callers).
    reopened = billing.BillingLedger(
        path, root_task_id="task_w", max_cost_usd=0.0, project_id="proj_w")
    assert reopened.read_only is False
    assert _revision(path) > rev0
    assert path.read_bytes() != bytes0
    # Writer-handle reporting remains non-mutating (WP-9619 contract).
    rev1 = reopened.ledger_revision()
    bytes1 = path.read_bytes()
    rep = ur.project_usage(reopened, ur.UsageQuery())
    ur.export_usage_json(rep)
    ur.export_usage_csv(rep)
    assert reopened.ledger_revision() == rev1
    assert path.read_bytes() == bytes1
    assert rep["summary"]["known_cost"]["amount_micro_usd"] == 3000


# ------------------------------------------- missing/corrupt fail-closed


def test_readonly_open_missing_and_corrupt_states(tmp_path):
    missing = tmp_path / "nope.json"
    with pytest.raises(billing.BillingError):
        billing.BillingLedger.open_read_only(missing)
    assert not missing.exists()  # read-only open never creates the file

    root, path, ledger = _authorized_ledger(tmp_path)
    cfg = _cfg()
    _settle_attempt(ledger, cfg, usage=_R7_USAGE)
    # Missing ledger authorization stays fail-closed.
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root, project_id="missing_proj")
    with pytest.raises(ur.UsageAuthorizationError):
        ur.resolve_project_ledger(root, root_task_id="missing_task")

    # Corrupt durable state: visible uncertainty, never a rewrite.
    # WP-9619 Repair 1 (F03): corrupt state must NOT masquerade as fresh
    # exact $0 spend — reported amounts stay unknown and the corrupt file
    # is never overwritten.
    path.write_text("{corrupt json", encoding="utf-8")
    ro = ur.resolve_project_ledger(root, root_task_id="task_ro")
    rep = ur.project_usage(ro, ur.UsageQuery())
    assert rep["coverage"]["dispatched_attempts"] == 0
    assert rep["identity"]["freshness"] == "corrupt"
    assert rep["summary"]["known_cost"]["amount_micro_usd"] is None
    assert rep["summary"]["known_cost"]["source"] == "unknown"
    assert rep["warnings"]
    assert rep["headroom"]["status"] == "unavailable"
    spend = ur.rule_counters(rep)["counters"]["cumulative_settled_spend"]
    assert spend["evidence"] == "unknown"
    assert "corrupt_ledger" in spend["blocking_reasons"]
    assert path.read_text(encoding="utf-8") == "{corrupt json"


# ------------------------------------------- consumer workaround intact


def test_consumer_read_only_workaround_still_compatible(tmp_path):
    from pedacito import session_ctx

    root, path, ledger = _authorized_ledger(tmp_path)
    cfg = _cfg()
    _settle_attempt(ledger, cfg, usage=_R7_USAGE)
    bytes0 = path.read_bytes()
    rev0 = _revision(path)

    view = session_ctx.read_only_ledger(path)
    rep = ur.project_usage(view, ur.UsageQuery())
    assert rep["summary"]["known_cost"]["amount_micro_usd"] == 3000
    resolved = session_ctx.resolve_read_only_ledger(
        root, root_task_id="task_ro")
    rep2 = ur.project_usage(resolved, ur.UsageQuery())
    assert rep2["identity"]["ledger_revision"] == rev0
    assert path.read_bytes() == bytes0
    assert _revision(path) == rev0