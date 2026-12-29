"""WP-9804 (Slice 7C): real-world vs advertised cost benchmark tests.

Deterministic, offline and hermetic coverage for the WP-9804 cost benchmark
spike in ``pedacito.economy_benchmark`` and its CLI / GUI / TUI / locale /
model-card surfaces:

* cache-read dominance fixture (82% cache-read spike), reasoning-inflation
  fixture (folded reasoning multiplier > 1) and clean control (no drivers,
  multiplier 1.0), plus repeated-run determinism;
* exact ``Decimal`` reconciliation with ``BillingLedger`` receipts, money
  fields parsed as exact decimals, full token breakdown and an independent
  reconstruction of spend from tokens and advertised rates; includes a
  high-precision huge-magnitude rate fixture proving exact Decimal equality
  (``difference_usd == "0"``) with no float drift;
* strict hosted consent/cap guard: missing consent, missing cap, zero,
  negative, non-finite and tiny over-cap refusals all refuse with ``0`` sends
  and zero client/network/ledger dispatch; explicit consent + finite cap on a
  recorded fixture succeeds as a recorded replay with ``0`` sends, zero
  ``live_dispatch`` and zero real network;
* default runs are offline with ``0`` sends/live calls and
  ``execution_mode == "recorded_replay"``; a loopback profile with a
  hosted-looking name/tier stays local; model-card evidence is bound strictly
  to the matched profile/model (no fallback leakage or stale wrong-model
  sidecar/card entries); TUI ``/bench cost`` stays offline-default even when
  the active configured profile is hosted;
* readable text, exact-label JSON (``wp9804.cost_benchmark.v1``), CSV parsed
  via ``csv.DictReader``, UTF-8/LF file exports, CLI formats/export/refusals;
* GUI route registration/methods, GET catalog, POST refusals, POST runs and
  JSON/CSV exports; model-card evidence reaching the settings payload;
* JS wiring strings, TUI ``/bench cost`` summary with zero network and
  7-locale parity for ``gui.benchcost.*`` / ``tui.bench_cost.*``.

All tests use only deterministic local fixtures; no network or paid calls are
ever made (and the ``forbidden_io`` fixture fails them if attempted).
"""
from __future__ import annotations

import csv
import io
import json
import re
import socket
import sys
import urllib.request
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import economy_benchmark as eb  # noqa: E402
from pedacito import i18n  # noqa: E402
from pedacito.cli import main  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, server  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LABEL = "Measured benchmark evidence (not a settled invoice)"
SCHEMA = "wp9804.cost_benchmark.v1"
TOKEN_KEYS = (
    "fresh_input", "cache_read", "cache_write", "visible_output", "reasoning",
)
CSV_REQUIRED_COLUMNS = {
    "record_type", "schema", "label", "fixture", "profile", "model",
    "simulated", "refused", "sends", "live_calls",
    "advertised_input_per_mtok", "advertised_output_per_mtok",
    "advertised_cache_read_per_mtok", "advertised_cache_write_per_mtok",
    "advertised_reasoning_per_mtok",
    "workload", "task_id", "verified", "total_spend_usd",
    "effective_cost_multiplier", "naive_list_price_usd", "cache_hit_ratio",
    "retry_overhead_usd", "fresh_input", "cache_read", "cache_write",
    "visible_output", "reasoning", "requests", "turns",
    "max_prompt_tokens", "summary_total_spend_usd",
    "summary_verified_tasks", "summary_effective_cost_per_verified_task",
    "summary_effective_cost_multiplier", "summary_cache_hit_ratio",
    "summary_retry_overhead_usd", "summary_naive_list_price_usd",
    "ledger_total_usd", "computed_total_usd", "ledger_reconciled",
    "receipt_count", "root_task_id", "hidden_drivers",
}


# --------------------------------------------------------------------------- #
# Helpers and fixtures
# --------------------------------------------------------------------------- #


def _cfg() -> Config:
    """Hermetic config with local, hosted and loopback-hosted-looking profiles."""
    cfg = Config()
    cfg.base_url = "http://127.0.0.1:9/v1"
    cfg.model = "fake-local-model"
    cfg.api_key = "lm-studio"
    cfg.api_key_env = ""
    cfg.vram_gb = 8
    cfg.max_cost = 0.0
    cfg.profiles = {
        "localish": {
            "base_url": "http://127.0.0.1:9/v1",
            "model": "fake-local-model",
        },
        "cloudy": {
            "base_url": "https://api.cloudhost.test/v1",
            "provider": "openai",
            "model": "cloud-model",
            "tier": "hosted",
        },
        "hosted-mock": {
            "base_url": "http://127.0.0.1:9/v1",
            "model": "fake-local-model",
            "tier": "hosted",
        },
    }
    cfg.active_profile = "localish"
    return cfg


def _write_user_profiles() -> Path:
    path = Path(config_mod.USER_CONFIG)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[profiles.localish]\n'
        'base_url = "http://127.0.0.1:9/v1"\n'
        'model = "fake-local-model"\n\n'
        '[profiles.cloudy]\n'
        'base_url = "https://api.cloudhost.test/v1"\n'
        'provider = "openai"\n'
        'model = "cloud-model"\n'
        'tier = "hosted"\n',
        encoding="utf-8")
    return path


@pytest.fixture
def forbidden_io(monkeypatch):
    """Fail loudly on any model-client construction or network attempt."""
    calls: list = []

    def boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("unexpected network/model-client access")

    import pedacito.llm as llm_pkg
    monkeypatch.setattr(llm_pkg, "LLMClient", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket.socket, "connect_ex", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    try:
        import requests
    except Exception:
        pass
    else:
        monkeypatch.setattr(requests.Session, "request", boom)
    return calls


@pytest.fixture
def gui_state():
    core.STATE.__init__()
    core.STATE._benchmark_cost_lock = None
    core.STATE.benchmark_cost = None
    yield core.STATE
    job = core.STATE.job
    if job is not None and getattr(job, "thread", None) is not None:
        job.thread.join(5)


def _reconstruct_cost(tokens: dict, rates: dict) -> tuple[Decimal, Decimal]:
    """Reconstruct exact spend/naive list price from tokens + exact rates."""
    def rate(key: str) -> Decimal:
        exact = rates.get(key + "_exact")
        if exact is not None:
            return Decimal(str(exact))
        value = rates.get(key)
        assert value is not None, key
        return Decimal(str(value))

    million = Decimal("1000000")
    p_in = rate("input_per_mtok")
    p_out = rate("output_per_mtok")
    p_cr = rate("cache_read_per_mtok")
    p_cw = rate("cache_write_per_mtok")
    fresh = Decimal(int(tokens["fresh_input"]))
    cr = Decimal(int(tokens["cache_read"]))
    cw = Decimal(int(tokens["cache_write"]))
    visible = Decimal(int(tokens["visible_output"]))
    reasoning = Decimal(int(tokens["reasoning"]))
    # Reasoning is billed as part of completion output in the fixtures.
    total = (fresh * p_in + cr * p_cr + cw * p_cw
             + (visible + reasoning) * p_out) / million
    naive = ((fresh + cr + cw) * p_in + visible * p_out) / million
    return total, naive


def _assert_exact_money(value) -> Decimal:
    assert isinstance(value, str), f"money must be an exact decimal string: {value!r}"
    assert value.strip() != ""
    dec = Decimal(value)
    assert dec.is_finite()
    assert Decimal(str(value)) == dec
    # Must parse cleanly to the exact cent.
    dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return dec


def _tui_session(tmp_path, cfg):
    return TuiSession(
        tmp_path, cfg,
        client=SimpleNamespace(stats={}, cancel_event=None, echo_stream=True),
        headless=True, stdin=io.StringIO(""), stdout=io.StringIO(),
        width=120, height=30, color=False)


def _transcript(session) -> str:
    return "\n".join(line for _kind, line in session.transcript)


def _assert_recorded_replay_zero(report: dict) -> None:
    """Every recorded/offline cost replay reports zero sends and live dispatch."""
    assert report["sends"] == 0
    assert report["live_calls"] == 0
    assert report["live_dispatch"] is False
    assert report["execution_mode"] == "recorded_replay"


def _write_cost_fixture(path: Path, *, fixture: str, model: str,
                        rates: dict, tasks: list,
                        description: str = "") -> Path:
    """Write a recorded JSON cost fixture with explicit UTF-8."""
    payload = {
        "schema": eb.COST_FIXTURE_SCHEMA,
        "fixture": fixture,
        "label": fixture.replace("_", " "),
        "description": description or f"{fixture} deterministic test fixture",
        "model": model,
        "simulated": True,
        "rates": rates,
        "tasks": tasks,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _write_matching_fixture(tmp_path: Path, model: str = "fake-local-model",
                            *, fixture: str = "match_local") -> Path:
    """Custom fixture whose model matches the configured localish profile."""
    return _write_cost_fixture(
        tmp_path / f"{fixture}.json",
        fixture=fixture,
        model=model,
        rates={
            "input_per_mtok": "2",
            "output_per_mtok": "6",
            "cache_read_per_mtok": "0.2",
            "cache_write_per_mtok": "2",
        },
        tasks=[{
            "task_id": "short_bug_fix",
            "workload": "short_bug_fix",
            "title": "Short bug fix",
            "verified": True,
            "attempts": [{
                "attempt_id": "match-att-01",
                "turns": [{
                    "turn": 1,
                    "fresh_input": 1000,
                    "prompt_tokens": 1000,
                    "cache_read": 0,
                    "cache_write": 0,
                    "visible_output": 100,
                    "reasoning": 0,
                    "completion_tokens": 100,
                    "requests": 1,
                }],
            }],
        }],
    )


# --------------------------------------------------------------------------- #
# 1. Deterministic fixtures: cache spike, reasoning inflation, clean control
# --------------------------------------------------------------------------- #


def test_cost_fixtures_catalog_and_validation():
    assert set(eb.COST_FIXTURE_NAMES) == {
        "all", "clean_control", "cache_read_dominance", "reasoning_inflation",
    }
    catalog = eb.list_cost_fixtures()
    assert [row["id"] for row in catalog] == list(eb.COST_FIXTURE_NAMES)
    for row in catalog:
        assert row["schema"] == eb.COST_FIXTURE_SCHEMA
        assert row["simulated"] is True
        assert row["description"]
        assert list(row["workloads"]) == list(eb.COST_WORKLOADS)
    for name in eb.COST_FIXTURE_NAMES:
        raw = eb._build_cost_fixture(name)
        assert eb.validate_cost_fixture(raw) == []
        assert raw["schema"] == eb.COST_FIXTURE_SCHEMA
        assert raw["simulated"] is True
        assert len(raw["tasks"]) == len(eb.COST_WORKLOADS)


def test_cache_read_dominance_fixture_flags_driver_and_hit_ratio():
    report = eb.run_cost_benchmark(
        fixture="cache_read_dominance", persist=False)
    assert report["schema"] == SCHEMA
    assert report["label"] == LABEL
    assert report["ok"] is True and report["refused"] is False
    assert report["hosted"] is False and report["simulated"] is True
    _assert_recorded_replay_zero(report)
    summary = report["summary"]
    driver_ids = [d["id"] for d in summary["hidden_drivers"]]
    assert driver_ids == ["cache_read_dominance"]
    assert [d["id"] for d in report["hidden_drivers"]] == driver_ids
    assert [d["id"] for d in report["drivers"]] == driver_ids
    driver = summary["hidden_drivers"][0]
    assert driver["severity"] == "high"
    assert driver["evidence"]["cache_read_input_share"] == pytest.approx(0.82)
    assert driver["evidence"]["cache_read_tokens"] == 213200
    assert driver["evidence"]["input_tokens"] == 260000
    assert summary["cache_hit_ratio"] == pytest.approx(0.82)
    tokens = summary["token_breakdown"]
    assert tokens["fresh_input"] == 46800
    assert tokens["cache_read"] == 213200
    assert tokens["cache_write"] == 0
    assert tokens["reasoning"] == 0
    assert summary["cache_hit_ratio"] == pytest.approx(
        tokens["cache_read"]
        / (tokens["fresh_input"] + tokens["cache_read"] + tokens["cache_write"]))
    assert report["advertised_list_rates"]["input_per_mtok"] == 2.0
    assert report["advertised_list_rates"]["cache_read_per_mtok"] == 0.2
    assert "reasoning_inflation" not in driver_ids


def test_reasoning_inflation_fixture_flags_driver_and_multiplier():
    report = eb.run_cost_benchmark(
        fixture="reasoning_inflation", persist=False)
    assert report["schema"] == SCHEMA and report["label"] == LABEL
    assert report["ok"] is True
    _assert_recorded_replay_zero(report)
    summary = report["summary"]
    driver_ids = [d["id"] for d in summary["hidden_drivers"]]
    assert driver_ids == ["reasoning_inflation"]
    driver = summary["hidden_drivers"][0]
    assert driver["severity"] == "high"
    assert driver["evidence"]["reasoning_share_of_completion"] == pytest.approx(
        0.75)
    assert driver["evidence"]["reasoning_tokens"] == 51900
    assert driver["evidence"]["visible_output_tokens"] == 17300
    tokens = summary["token_breakdown"]
    assert tokens["reasoning"] == 51900
    assert tokens["visible_output"] == 17300
    assert tokens["reasoning"] > tokens["visible_output"]
    assert summary["effective_cost_multiplier"] > 1.0
    total = Decimal(str(summary["total_spend_usd"]))
    naive = Decimal(str(summary["naive_list_price_usd"]))
    assert total > naive
    assert summary["effective_cost_multiplier"] == pytest.approx(
        float(total / naive), abs=1e-6)
    assert "cache_read_dominance" not in driver_ids


def test_clean_control_fixture_has_no_hidden_drivers_and_unit_multiplier():
    report = eb.run_cost_benchmark(fixture="clean_control", persist=False)
    assert report["schema"] == SCHEMA and report["label"] == LABEL
    assert report["ok"] is True and report["refused"] is False
    _assert_recorded_replay_zero(report)
    summary = report["summary"]
    assert summary["hidden_drivers"] == []
    assert report["hidden_drivers"] == []
    assert report["drivers"] == []
    assert summary["effective_cost_multiplier"] == 1.0
    total = Decimal(str(summary["total_spend_usd"]))
    naive = Decimal(str(summary["naive_list_price_usd"]))
    assert total == naive
    assert summary["cache_hit_ratio"] == 0.0
    tokens = summary["token_breakdown"]
    assert tokens["cache_read"] == 0
    assert tokens["cache_write"] == 0
    assert tokens["reasoning"] == 0
    assert tokens["fresh_input"] > 0 and tokens["visible_output"] > 0
    rec = summary["ledger_reconciliation"]
    assert rec["reconciled"] is True and rec["receipt_count"] > 0


def test_cost_fixture_runs_are_deterministic():
    for name in ("cache_read_dominance", "reasoning_inflation",
                 "clean_control"):
        first = eb.run_cost_benchmark(fixture=name, persist=False)
        second = eb.run_cost_benchmark(fixture=name, persist=False)
        assert first == second, name
        assert eb.render_cost_json(first) == eb.render_cost_json(second), name
        assert eb.render_cost_text(first) == eb.render_cost_text(second), name
        assert eb.render_cost_csv(first) == eb.render_cost_csv(second), name
        assert first["summary"]["ledger_reconciliation"] == (
            second["summary"]["ledger_reconciliation"])


# --------------------------------------------------------------------------- #
# 2. Exact Decimal reconciliation with BillingLedger receipts
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("fixture_name", (
    "cache_read_dominance", "reasoning_inflation", "clean_control",
))
def test_decimal_reconciliation_with_ledger_receipts(fixture_name):
    report = eb.run_cost_benchmark(fixture=fixture_name, persist=False)
    summary = report["summary"]
    rec = summary["ledger_reconciliation"]
    assert rec["reconciled"] is True
    assert rec["exact_match"] is True
    assert rec["cent_match"] is True
    assert isinstance(rec["receipt_count"], int)
    assert rec["receipt_count"] > 0
    assert rec["receipt_count"] == sum(
        row["turns"] for row in report["workloads"])
    assert rec["root_task_id"].startswith("wp9804-cost-")

    total = _assert_exact_money(summary["total_spend_usd"])
    ledger_total = _assert_exact_money(rec["ledger_total_usd"])
    computed_total = _assert_exact_money(rec["computed_total_usd"])
    assert total == ledger_total == computed_total
    # Reconciliation is exact Decimal equality; exact_match mirrors it and
    # difference_usd is literally "0". Cent fields are separate.
    assert rec["reconciled"] == (ledger_total == computed_total)
    assert rec["exact_match"] == rec["reconciled"]
    assert rec["difference_usd"] == "0"
    assert _assert_exact_money(rec["difference_usd"]) == Decimal("0")
    cent = Decimal("0.01")
    expected_cent = total.quantize(cent, rounding=ROUND_HALF_UP)
    ledger_cent = _assert_exact_money(rec["ledger_cent_usd"])
    computed_cent = _assert_exact_money(rec["computed_cent_usd"])
    assert ledger_cent == expected_cent == computed_cent
    assert rec["cent_match"] == (ledger_cent == computed_cent)

    money_fields = (
        "total_spend_usd", "naive_list_price_usd",
        "advertised_expectation_usd", "retry_overhead_usd",
        "effective_cost_per_verified_task",
    )
    for field in money_fields:
        assert summary[field] is not None, field
        _assert_exact_money(summary[field]).quantize(
            cent, rounding=ROUND_HALF_UP)

    workloads = report["workloads"]
    assert summary["verified_tasks"] == len(workloads) == 4
    expected_per_task = (total / Decimal(summary["verified_tasks"])).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP)
    assert _assert_exact_money(
        summary["effective_cost_per_verified_task"]) == expected_per_task
    assert sum((Decimal(str(row["total_spend_usd"]))
                for row in workloads), Decimal("0")) == total
    assert sum((Decimal(str(row["naive_list_price_usd"]))
                for row in workloads), Decimal("0")) == _assert_exact_money(
                    summary["naive_list_price_usd"])
    for row in workloads:
        for field in ("total_spend_usd", "naive_list_price_usd",
                      "advertised_expectation_usd", "retry_overhead_usd"):
            _assert_exact_money(row[field])

    # Full token breakdown on report, summary and every workload.
    for breakdown in (report["token_breakdown"], summary["token_breakdown"]):
        assert set(TOKEN_KEYS) <= set(breakdown)
        assert all(isinstance(breakdown[key], int) and breakdown[key] >= 0
                   for key in TOKEN_KEYS)
    assert report["token_breakdown"] == summary["token_breakdown"]
    for key in TOKEN_KEYS:
        assert sum(row["token_breakdown"][key] for row in workloads) == (
            report["token_breakdown"][key])

    # Independent Decimal reconstruction from token breakdown + list rates.
    rates = report["advertised_list_rates"]
    rebuilt_total, rebuilt_naive = _reconstruct_cost(
        summary["token_breakdown"], rates)
    assert rebuilt_total == total
    assert rebuilt_naive == _assert_exact_money(
        summary["naive_list_price_usd"])
    for row in workloads:
        row_total, row_naive = _reconstruct_cost(row["token_breakdown"], rates)
        assert row_total == Decimal(str(row["total_spend_usd"]))
        assert row_naive == Decimal(str(row["naive_list_price_usd"]))

    naive = _assert_exact_money(summary["naive_list_price_usd"])
    assert summary["effective_cost_multiplier"] == pytest.approx(
        float(total / naive), abs=1e-6)


def test_high_precision_huge_rate_exact_decimal_reconciliation(tmp_path):
    """Regression for Neon's float-drift finding (12345678901.234568 vs
    .23456789): exact Decimal settlement must agree across ledger, computed,
    summary total and workload sums with difference_usd == "0"."""
    tokens = 10 ** 17
    rate = "0.1234567890123456789"
    fixture_path = _write_cost_fixture(
        tmp_path / "high_precision.json",
        fixture="high_precision",
        model="high-precision-model",
        description="High-precision huge-magnitude rate control fixture",
        rates={
            "input_per_mtok": rate,
            "output_per_mtok": "0",
            "cache_read_per_mtok": "0",
            "cache_write_per_mtok": "0",
        },
        tasks=[{
            "task_id": "short_bug_fix",
            "workload": "short_bug_fix",
            "title": "Short bug fix",
            "verified": True,
            "attempts": [{
                "attempt_id": "hp-att-01",
                "turns": [{
                    "turn": 1,
                    "fresh_input": tokens,
                    "prompt_tokens": tokens,
                    "cache_read": 0,
                    "cache_write": 0,
                    "visible_output": 0,
                    "reasoning": 0,
                    "completion_tokens": 0,
                    "requests": 1,
                }],
            }],
        }],
    )
    report = eb.run_cost_benchmark(fixture=str(fixture_path), persist=False)
    assert report["ok"] is True and report["refused"] is False
    assert report["fixture"] == "high_precision"
    assert report["model"] == "high-precision-model"
    _assert_recorded_replay_zero(report)
    assert report["advertised_list_rates"]["input_per_mtok_exact"] == rate

    summary = report["summary"]
    rec = summary["ledger_reconciliation"]
    raw = (Decimal(tokens) * Decimal(rate) / Decimal("1000000"))
    rounded_nano = raw.quantize(
        Decimal("0.000000001"), rounding=ROUND_HALF_UP)
    expected_micro = int(
        (rounded_nano / Decimal("0.000001")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP))
    expected = Decimal(expected_micro) * Decimal("0.000001")
    assert raw == Decimal("12345678901.23456789")
    assert rounded_nano == Decimal("12345678901.234567890")
    assert expected_micro == 12345678901234568
    assert expected == Decimal("12345678901.234568")

    total = _assert_exact_money(summary["total_spend_usd"])
    ledger_total = _assert_exact_money(rec["ledger_total_usd"])
    computed_total = _assert_exact_money(rec["computed_total_usd"])
    # Ledger, computed and summary all settle at the exact micro total.
    assert summary["total_spend_usd"] == "12345678901.234568"
    assert rec["ledger_total_usd"] == "12345678901.234568"
    assert rec["computed_total_usd"] == "12345678901.234568"
    assert summary["total_spend_usd"] != "12345678901.23456789"
    assert total == ledger_total == computed_total == expected
    assert rec["reconciled"] is True and rec["exact_match"] is True
    assert rec["reconciled"] == (ledger_total == computed_total)
    assert rec["exact_match"] == rec["reconciled"]
    assert rec["difference_usd"] == "0"
    assert rec["cent_match"] is True
    assert _assert_exact_money(rec["ledger_cent_usd"]) == Decimal(
        "12345678901.23")
    assert _assert_exact_money(rec["computed_cent_usd"]) == Decimal(
        "12345678901.23")
    assert rec["receipt_count"] == 1
    assert summary["verified_tasks"] == 1
    assert Decimal(str(summary["naive_list_price_usd"])) == rounded_nano

    # Total, computed and every workload all equal the ledger micro sum.
    micro_unit = Decimal("1000000")
    ledger_micro = int(Decimal(str(rec["ledger_total_usd"])) * micro_unit)
    assert ledger_micro == expected_micro
    assert int(Decimal(str(summary["total_spend_usd"])) * micro_unit) == (
        expected_micro)
    assert int(Decimal(str(rec["computed_total_usd"])) * micro_unit) == (
        expected_micro)
    workloads = report["workloads"]
    workload_micros = [
        int(Decimal(str(row["total_spend_usd"])) * micro_unit)
        for row in workloads
    ]
    assert sum(workload_micros) == ledger_micro
    assert all(micro == expected_micro for micro in workload_micros)
    assert sum((Decimal(str(row["total_spend_usd"])) for row in workloads),
               Decimal("0")) == total


# --------------------------------------------------------------------------- #
# 3. Strict hosted guard / cap matrix and explicit consent success
# --------------------------------------------------------------------------- #


def test_hosted_guard_refusals_zero_sends_and_no_dispatch(
        monkeypatch, forbidden_io):
    cfg = _cfg()
    recorded: list = []

    def boom(*args, **kwargs):
        recorded.append((args, kwargs))
        raise AssertionError("ledger/dispatch must not run for refused run")

    monkeypatch.setattr(eb, "_record_cost_projected_spend", boom)
    cases = [
        ({}, "consent"),
        ({"allow_hosted": True}, "max_cost"),
        ({"allow_hosted": True, "max_cost": 0}, "max_cost"),
        ({"allow_hosted": True, "max_cost": -1}, "max_cost"),
        ({"allow_hosted": True, "max_cost": float("nan")}, "max_cost"),
        ({"allow_hosted": True, "max_cost": float("inf")}, "max_cost"),
        ({"allow_hosted": True, "max_cost": Decimal("-0.01")}, "max_cost"),
        ({"allow_hosted": True, "max_cost": True}, "max_cost"),
        ({"allow_hosted": True, "max_cost": "abc"}, "max_cost"),
        ({"allow_hosted": True, "max_cost": Decimal("0.000001")}, "cap"),
    ]
    for kwargs, needle in cases:
        result = eb.run_cost_benchmark(
            profile="cloudy", fixture="cache_read_dominance", cfg=cfg,
            persist=False, **kwargs)
        assert result["refused"] is True, kwargs
        assert result["ok"] is False
        assert result["completed"] is False
        _assert_recorded_replay_zero(result)
        assert result["guard"]["allowed"] is False
        assert result["guard"]["sends"] == 0
        assert result["guard"]["live_calls"] == 0
        assert result["guard"]["live_dispatch"] is False
        assert result["guard"]["execution_mode"] == "recorded_replay"
        assert result["consent"]["sends"] == 0
        assert result["consent"]["live_calls"] == 0
        assert needle in result["detail"].lower(), (kwargs, result["detail"])
        assert result["summary"]["ledger_reconciliation"]["receipt_count"] == 0

    # A tiny explicit cap refuses an otherwise-local run in preflight too.
    local_over = eb.run_cost_benchmark(
        profile="localish", fixture="cache_read_dominance", cfg=cfg,
        max_cost=Decimal("0.000001"), persist=False)
    assert local_over["refused"] is True
    _assert_recorded_replay_zero(local_over)
    assert "cap" in local_over["detail"].lower()

    assert forbidden_io == []
    assert recorded == []


def test_hosted_allow_with_consent_and_cap_is_recorded_replay_offline(
        forbidden_io):
    cfg = _cfg()
    result = eb.run_cost_benchmark(
        profile="cloudy", fixture="cache_read_dominance", cfg=cfg,
        allow_hosted=True, max_cost=Decimal("1.00"), persist=False)
    assert result["ok"] is True and result["refused"] is False
    assert result["hosted"] is True and result["schema"] == SCHEMA
    assert result["label"] == LABEL
    # Recorded/offline fixtures NEVER dispatch, even with hosted consent + cap.
    _assert_recorded_replay_zero(result)
    assert result["hosted"] is True
    assert result["guard"]["allowed"] is True
    assert result["guard"]["hosted"] is True
    assert result["guard"]["allow_hosted"] is True
    assert result["guard"]["sends"] == 0
    assert result["guard"]["live_calls"] == 0
    assert result["guard"]["live_dispatch"] is False
    assert result["guard"]["execution_mode"] == "recorded_replay"
    assert Decimal(str(result["guard"]["max_cost_usd"])) == Decimal("1")
    assert result["summary"]["ledger_reconciliation"]["reconciled"] is True
    assert "cache_read_dominance" in [
        driver["id"] for driver in result["summary"]["hidden_drivers"]]

    # A finite max_cost configured on the cfg also satisfies the cap rule.
    cfg2 = _cfg()
    cfg2.max_cost = 2.5
    result2 = eb.run_cost_benchmark(
        profile="cloudy", fixture="clean_control", cfg=cfg2,
        allow_hosted=True, persist=False)
    assert result2["ok"] is True and result2["hosted"] is True
    _assert_recorded_replay_zero(result2)
    assert result2["guard"]["sends"] == 0
    assert result2["guard"]["live_calls"] == 0
    assert result2["guard"]["live_dispatch"] is False
    assert result2["guard"]["execution_mode"] == "recorded_replay"
    assert Decimal(str(result2["guard"]["max_cost_usd"])) == Decimal("2.5")
    assert forbidden_io == []


# --------------------------------------------------------------------------- #
# 4. Zero silent live calls by default / hosted flag not implied by name
# --------------------------------------------------------------------------- #


def test_default_run_is_offline_zero_sends_and_profile_name_not_hosted(
        forbidden_io):
    default = eb.run_cost_benchmark(
        fixture="cache_read_dominance", persist=False)
    assert default["ok"] is True and default["refused"] is False
    assert default["hosted"] is False and default["simulated"] is True
    _assert_recorded_replay_zero(default)
    assert Decimal(default["summary"]["total_spend_usd"]) > 0

    cfg = _cfg()
    assert eb.profile_is_hosted("hosted-mock", cfg) is False
    loopback_named_hosted = eb.run_cost_benchmark(
        profile="hosted-mock", fixture="reasoning_inflation", cfg=cfg,
        persist=False)
    assert loopback_named_hosted["ok"] is True
    assert loopback_named_hosted["refused"] is False
    assert loopback_named_hosted["hosted"] is False
    _assert_recorded_replay_zero(loopback_named_hosted)
    assert loopback_named_hosted["profile"] == "hosted-mock"

    # Empty/default profile is always the offline replay even when the active
    # configured profile is hosted.
    hosted_active = _cfg()
    hosted_active.active_profile = "cloudy"
    hosted_active.default_profile = "cloudy"
    hosted_active.base_url = "https://api.cloudhost.test/v1"
    hosted_active.provider = "openai"
    hosted_active.model = "cloud-model"
    hosted_active.tier = "hosted"
    hosted_active.active_tier = "hosted"
    offline_on_hosted = eb.run_cost_benchmark(
        fixture="cache_read_dominance", cfg=hosted_active, persist=False)
    assert offline_on_hosted["ok"] is True
    assert offline_on_hosted["refused"] is False
    assert offline_on_hosted["hosted"] is False
    assert offline_on_hosted["profile"] == "default"
    _assert_recorded_replay_zero(offline_on_hosted)
    assert forbidden_io == []


# --------------------------------------------------------------------------- #
# 5. Outputs: text / JSON / CSV helpers, file export and CLI surfaces
# --------------------------------------------------------------------------- #


def test_render_and_export_helpers_text_json_csv(tmp_path):
    cache = eb.run_cost_benchmark(
        fixture="cache_read_dominance", persist=False)
    reasoning = eb.run_cost_benchmark(
        fixture="reasoning_inflation", persist=False)
    clean = eb.run_cost_benchmark(fixture="clean_control", persist=False)

    text = eb.render_cost_text(cache)
    assert "WP-9804" in text
    assert LABEL in text
    assert "fixture: cache_read_dominance" in text
    assert "Hidden cost drivers:" in text
    assert "cache_read_dominance" in text
    for workload in eb.COST_WORKLOADS:
        assert workload in text
    text.encode("cp1252")  # human-readable, cp1252-safe
    assert "reasoning_inflation" in eb.render_cost_text(reasoning)
    assert "Hidden cost drivers: none" in eb.render_cost_text(clean)

    payload_text = eb.render_cost_json(cache)
    payload = json.loads(payload_text)
    assert payload["schema"] == SCHEMA == "wp9804.cost_benchmark.v1"
    assert payload["label"] == LABEL == (
        "Measured benchmark evidence (not a settled invoice)")
    assert payload["fixture"] == "cache_read_dominance"
    assert payload["summary"]["hidden_drivers"][0]["id"] == (
        "cache_read_dominance")
    assert eb.cost_export_content(cache, "json") == payload_text
    assert eb.cost_export_content(cache, "csv") == eb.render_cost_csv(cache)
    assert eb.cost_export_content(cache, "text") == text
    with pytest.raises(ValueError):
        eb.cost_export_content(cache, "yaml")

    csv_text = eb.render_cost_csv(cache)
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 5
    assert CSV_REQUIRED_COLUMNS <= set(rows[0].keys())
    assert rows[0]["record_type"] == "summary"
    assert rows[0]["schema"] == SCHEMA
    assert rows[0]["label"] == LABEL
    assert rows[0]["ledger_reconciled"] == "True"
    assert int(rows[0]["receipt_count"]) > 0
    assert "cache_read_dominance" in rows[0]["hidden_drivers"]
    assert rows[0]["summary_total_spend_usd"] == (
        cache["summary"]["total_spend_usd"])
    workload_rows = [row for row in rows if row["record_type"] == "workload"]
    assert len(workload_rows) == 4
    assert {row["workload"] for row in workload_rows} == set(
        eb.COST_WORKLOADS)
    assert all(row["schema"] == SCHEMA and row["label"] == LABEL
               for row in rows)
    assert all(row["fixture"] == "cache_read_dominance" for row in rows)
    clean_rows = list(csv.DictReader(
        io.StringIO(eb.render_cost_csv(clean))))
    assert clean_rows[0]["hidden_drivers"] == ""
    reasoning_rows = list(csv.DictReader(
        io.StringIO(eb.render_cost_csv(reasoning))))
    assert "reasoning_inflation" in reasoning_rows[0]["hidden_drivers"]

    json_path = tmp_path / "cost.json"
    out = eb.export_cost_report(cache, json_path, fmt="json")
    assert Path(out).name == "cost.json"
    assert b"\r\n" not in json_path.read_bytes()
    json_content = json_path.read_text(encoding="utf-8")
    assert json_content == payload_text
    assert tmp_path.as_posix() not in json_content.replace("\\", "/")

    csv_path = tmp_path / "cost.csv"
    eb.export_cost_report(cache, csv_path, fmt="csv")
    csv_content = csv_path.read_text(encoding="utf-8")
    assert csv_content == csv_text
    assert tmp_path.as_posix() not in csv_content.replace("\\", "/")

    inferred = tmp_path / "inferred.json"
    eb.export_cost_report(cache, inferred)
    assert json.loads(inferred.read_text(encoding="utf-8"))["schema"] == SCHEMA


def test_cli_cost_formats_and_export(
        monkeypatch, tmp_path, capsys, forbidden_io):
    _write_user_profiles()
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    base = ["bench", "cost", "--profile", "localish",
            "--fixture", "cache_read_dominance"]
    capsys.readouterr()

    # The canonical no-profile invocation also works and stays offline.
    assert main(["bench", "cost", "--fixture", "cache_read_dominance",
                 "--format", "json"]) == 0
    plain = capsys.readouterr()
    plain_payload = json.loads(plain.out)
    assert plain_payload["schema"] == SCHEMA
    assert plain_payload["label"] == LABEL
    assert plain_payload["fixture"] == "cache_read_dominance"
    _assert_recorded_replay_zero(plain_payload)
    assert plain_payload["hosted"] is False
    assert plain.err.strip() == ""
    assert forbidden_io == []

    assert main([*base, "--format", "json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["schema"] == SCHEMA and payload["label"] == LABEL
    assert payload["fixture"] == "cache_read_dominance"
    _assert_recorded_replay_zero(payload)
    assert payload["hosted"] is False
    assert payload["summary"]["hidden_drivers"][0]["id"] == (
        "cache_read_dominance")
    assert captured.err.strip() == ""
    assert forbidden_io == []

    assert main([*base, "--format", "text"]) == 0
    captured = capsys.readouterr()
    assert LABEL in captured.out
    assert "cache_read_dominance" in captured.out
    assert "Hidden cost drivers:" in captured.out
    assert captured.err.strip() == ""

    assert main([*base, "--format", "csv"]) == 0
    captured = capsys.readouterr()
    rows = list(csv.DictReader(io.StringIO(captured.out)))
    assert len(rows) == 5
    assert rows[0]["record_type"] == "summary"
    assert rows[0]["label"] == LABEL and rows[0]["schema"] == SCHEMA
    assert "cache_read_dominance" in rows[0]["hidden_drivers"]

    json_target = tmp_path / "cli-cost.json"
    json_target_arg = json_target.as_posix()
    assert main([*base, "--format", "json",
                 "--export", json_target_arg]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Cost benchmark export written" in captured.err
    assert json_target_arg in captured.err.replace("\\", "/")
    json_text = json_target.read_text(encoding="utf-8")
    assert tmp_path.as_posix() not in json_text.replace("\\", "/")
    parsed = json.loads(json_text)
    assert parsed["schema"] == SCHEMA and parsed["label"] == LABEL

    csv_target = tmp_path / "cli-cost.csv"
    csv_target_arg = csv_target.as_posix()
    assert main([*base, "--format", "csv",
                 "--export", csv_target_arg]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert csv_target_arg in captured.err.replace("\\", "/")
    csv_text = csv_target.read_text(encoding="utf-8")
    assert tmp_path.as_posix() not in csv_text.replace("\\", "/")
    csv_rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(csv_rows) == 5 and csv_rows[0]["label"] == LABEL
    assert forbidden_io == []


def test_cli_cost_hosted_refusals_nonzero_zero_sends(
        monkeypatch, tmp_path, capsys, forbidden_io):
    _write_user_profiles()
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    recorded: list = []

    def boom(*args, **kwargs):
        recorded.append((args, kwargs))
        raise AssertionError("ledger/dispatch must not run for CLI refusal")

    monkeypatch.setattr(eb, "_record_cost_projected_spend", boom)
    base = ["bench", "cost", "--profile", "cloudy",
            "--fixture", "cache_read_dominance"]
    capsys.readouterr()

    assert main(base) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Refused:")
    assert "consent" in captured.err and "sends: 0" in captured.err

    assert main([*base, "--allow-hosted"]) == 2
    captured = capsys.readouterr()
    assert "Refused" in captured.err and "max_cost" in captured.err

    assert main([*base, "--allow-hosted", "--max-cost", "0"]) == 2
    captured = capsys.readouterr()
    assert "Refused" in captured.err

    assert main([*base, "--allow-hosted", "--max-cost", "0.000001"]) == 2
    captured = capsys.readouterr()
    assert "Refused" in captured.err and "cap" in captured.err.lower()

    assert main([*base, "--allow-hosted", "--max-cost", "0.000001",
                 "--format", "json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["refused"] is True
    _assert_recorded_replay_zero(payload)
    assert payload["guard"]["sends"] == 0
    assert payload["guard"]["live_calls"] == 0
    assert "Refused" in captured.err and "sends: 0" in captured.err

    for bad in ("-1", "nan", "inf"):
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            main([*base, "--allow-hosted", "--max-cost", bad])
        assert exc.value.code == 2
        capsys.readouterr()
    assert recorded == [] and forbidden_io == []


# --------------------------------------------------------------------------- #
# 6. GUI routes: registration, GET catalog, refusals, runs and exports
# --------------------------------------------------------------------------- #


def test_cost_routes_registered():
    assert "/api/benchmarks/cost" in server.GET_ROUTES
    assert "/api/benchmarks/cost/run" in server.POST_ROUTES
    assert "/api/benchmarks/cost/export" in server.GET_ROUTES
    assert "/api/benchmarks/cost/export" not in server.POST_ROUTES
    assert "/api/benchmarks/cost" not in server.POST_ROUTES
    assert "/api/benchmarks/cost/run" not in server.GET_ROUTES


def test_gui_cost_get_route_readonly_catalog(
        monkeypatch, gui_state, forbidden_io):
    gui_state.cfg = _cfg()
    persisted: list = []

    def no_persist(*args, **kwargs):
        persisted.append((args, kwargs))
        raise AssertionError("GET /api/benchmarks/cost must not persist")

    monkeypatch.setattr(eb, "_persist_cost_evidence", no_persist)
    spy: list = []
    real_run = eb.run_cost_benchmark

    def run_spy(*args, **kwargs):
        spy.append((args, kwargs))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(eb, "run_cost_benchmark", run_spy)
    status, data = server.GET_ROUTES["/api/benchmarks/cost"]({})
    assert status == 200 and data["ok"] is True
    assert data["schema"] == SCHEMA
    assert data["label"] == LABEL
    assert data["report"]["schema"] == SCHEMA
    assert data["report"]["label"] == LABEL
    _assert_recorded_replay_zero(data["report"])
    assert data["last_run"] == data["report"]
    assert data["fixtures"] == list(eb.COST_FIXTURE_NAMES)
    assert {row["id"] for row in data["catalog"]} == set(
        eb.COST_FIXTURE_NAMES)
    assert set(data["profiles"]) == {"cloudy", "hosted-mock", "localish"}
    assert data["hosted_profiles"] == ["cloudy"]
    assert data["local_profiles"] == ["hosted-mock", "localish"]
    guard = data["guard"]
    assert guard["hosted_requires_consent"] is True
    assert guard["requires_finite_max_cost"] is True
    assert guard["loopback_allowed"] is True and guard["local_offline"] is True
    assert guard["default_max_cost"] == 1.0
    assert guard["hosted_profiles"] == ["cloudy"]
    assert data["default_max_cost"] == 1.0
    assert data["supported_formats"] == ["json", "csv"]
    assert data["job"] is None
    assert len(spy) == 1 and spy[0][1].get("persist") is False
    assert persisted == [] and forbidden_io == []


def test_gui_cost_get_route_hosted_active_default_offline(
        gui_state, forbidden_io):
    cfg = _cfg()
    cfg.active_profile = "cloudy"
    cfg.default_profile = "cloudy"
    cfg.base_url = "https://api.cloudhost.test/v1"
    cfg.provider = "openai"
    cfg.model = "cloud-model"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    gui_state.cfg = cfg
    status, data = server.GET_ROUTES["/api/benchmarks/cost"]({})
    assert status == 200 and data["ok"] is True
    assert data["report"]["ok"] is True
    assert data["report"]["refused"] is False
    assert data["report"]["hosted"] is False
    _assert_recorded_replay_zero(data["report"])
    assert data["guard"]["hosted"] is False
    assert data["guard"]["allowed"] is True
    assert forbidden_io == []


def test_gui_cost_run_refusals_zero_sends(
        monkeypatch, gui_state, forbidden_io):
    gui_state.cfg = _cfg()
    recorded: list = []

    def boom(*args, **kwargs):
        recorded.append((args, kwargs))
        raise AssertionError("ledger/dispatch must not run for GUI refusal")

    monkeypatch.setattr(eb, "_record_cost_projected_spend", boom)
    post = server.POST_ROUTES["/api/benchmarks/cost/run"]
    refusal_bodies = [
        {"profile": "cloudy", "fixture": "cache_read_dominance"},
        {"profile": "cloudy", "fixture": "cache_read_dominance",
         "allow_hosted": True},
        {"profile": "cloudy", "fixture": "cache_read_dominance",
         "allow_hosted": True, "max_cost": 0},
        {"profile": "cloudy", "fixture": "cache_read_dominance",
         "allow_hosted": True, "max_cost": -1},
        {"profile": "cloudy", "fixture": "cache_read_dominance",
         "allow_hosted": True, "max_cost": 0.000001},
    ]
    for body in refusal_bodies:
        status, data = post({}, body)
        assert status == 403, body
        assert data["ok"] is False and data["refused"] is True
        _assert_recorded_replay_zero(data)
        assert data["report"]["refused"] is True
        _assert_recorded_replay_zero(data["report"])
        assert data["guard"]["live_calls"] == 0
        assert data["guard"]["sends"] == 0
        assert data["guard"]["live_dispatch"] is False
    invalid_bodies = [
        {"profile": "cloudy", "fixture": "cache_read_dominance",
         "allow_hosted": True, "max_cost": value}
        for value in (True, "abc", "nan", "inf", "-inf")
    ]
    for body in invalid_bodies:
        status, data = post({}, body)
        assert status == 400, body
        assert data["ok"] is False
        assert "finite" in str(data.get("detail", "")).lower()
    status, data = post({}, {"profile": "no_such_profile"})
    assert status == 400 and "no profile named" in data["detail"]
    assert recorded == [] and forbidden_io == []


def test_gui_cost_run_local_and_export_json_csv(gui_state, forbidden_io):
    gui_state.cfg = _cfg()
    post = server.POST_ROUTES["/api/benchmarks/cost/run"]
    status, data = post(
        {}, {"profile": "localish", "fixture": "cache_read_dominance"})
    assert status == 200 and data["ok"] is True and data["refused"] is False
    report = data["report"]
    assert report["schema"] == SCHEMA and report["label"] == LABEL
    assert report["fixture"] == "cache_read_dominance"
    assert report["hosted"] is False
    _assert_recorded_replay_zero(data)
    _assert_recorded_replay_zero(report)
    assert report["summary"]["hidden_drivers"][0]["id"] == (
        "cache_read_dominance")

    export = server.GET_ROUTES["/api/benchmarks/cost/export"]
    status, data = export({"format": "json"})
    assert status == 200 and data["ok"] is True and data["format"] == "json"
    assert data["filename"] == "cost-benchmark.json"
    parsed = json.loads(data["content"])
    assert parsed["schema"] == SCHEMA and parsed["label"] == LABEL
    assert parsed["fixture"] == "cache_read_dominance"

    status, data = export({"format": "csv"})
    assert status == 200 and data["ok"] is True and data["format"] == "csv"
    assert data["filename"] == "cost-benchmark.csv"
    rows = list(csv.DictReader(io.StringIO(data["content"])))
    assert len(rows) == 5
    assert rows[0]["record_type"] == "summary" and rows[0]["label"] == LABEL
    assert "cache_read_dominance" in rows[0]["hidden_drivers"]

    status, data = export({"format": "yaml"})
    assert status == 400 and data["ok"] is False
    assert "format" in data["detail"]
    assert forbidden_io == []


def test_gui_cost_run_hosted_allowed_recorded_replay_offline(
        gui_state, forbidden_io):
    gui_state.cfg = _cfg()
    post = server.POST_ROUTES["/api/benchmarks/cost/run"]
    status, data = post({}, {
        "profile": "cloudy",
        "fixture": "cache_read_dominance",
        "allow_hosted": True,
        "max_cost": 1.0,
    })
    assert status == 200 and data["ok"] is True and data["refused"] is False
    assert data["hosted"] is True
    # Recorded replays always report zero sends/live dispatch, even hosted+cap.
    _assert_recorded_replay_zero(data)
    _assert_recorded_replay_zero(data["report"])
    assert data["guard"]["sends"] == 0
    assert data["guard"]["live_calls"] == 0
    assert data["guard"]["live_dispatch"] is False
    assert data["guard"]["execution_mode"] == "recorded_replay"
    assert data["guard"]["allowed"] is True
    assert data["report"]["hosted"] is True
    assert data["report"]["summary"]["ledger_reconciliation"]["reconciled"] is True
    assert forbidden_io == []


def test_default_run_does_not_bind_unrelated_profile_cards(tmp_path):
    """Default/no-profile cache_read_dominance (model mistral-large-latest)
    must never write evidence onto configured localish/cloudy model cards."""
    from pedacito import modelcard
    cfg = _cfg()
    assert modelcard._path().parent == Path(config_mod.USER_CONFIG).parent
    localish_key = "http://127.0.0.1:9/v1|fake-local-model"
    cloudy_key = "https://api.cloudhost.test/v1|cloud-model"
    modelcard.save_card({
        "version": modelcard.CARD_VERSION,
        "key": localish_key,
        "url": "http://127.0.0.1:9/v1",
        "model": "fake-local-model",
        "metadata_only": True,
    })
    report = eb.run_cost_benchmark(
        fixture="cache_read_dominance", cfg=cfg, persist=True,
        measured_at="2026-01-03T00:00:00+00:00")
    assert report["profile"] == "default"
    assert report["model"] == "mistral-large-latest"
    _assert_recorded_replay_zero(report)

    cards = modelcard._load_all()
    assert localish_key in cards
    assert "benchmark_efficiency" not in cards[localish_key]
    assert "measured_benchmark_evidence" not in cards[localish_key]
    cloudy_card = cards.get(cloudy_key, {})
    assert "benchmark_efficiency" not in cloudy_card
    assert "measured_benchmark_evidence" not in cloudy_card
    assert eb.load_benchmark_evidence(cfg) == {}
    assert eb.load_benchmark_evidence(
        cfg, profiles=["localish", "cloudy"]) == {}

    sidecar = modelcard._path().parent / "benchmark_evidence.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    profiles = data.get("profiles", {})
    assert "localish" not in profiles
    assert "cloudy" not in profiles
    assert localish_key not in data.get("cards", {})
    assert cloudy_key not in data.get("cards", {})
    fixture_entry = profiles["fixture:mistral-large-latest"]
    assert fixture_entry["matched_configured_profile"] is False
    assert fixture_entry["model"] == "mistral-large-latest"
    assert fixture_entry["profile"] == "fixture:mistral-large-latest"


def test_explicit_matching_profile_persists_bound_evidence(tmp_path):
    """An explicit profile whose model matches the fixture persists and is
    returned for that profile (and only that matched identity)."""
    from pedacito import modelcard
    cfg = _cfg()
    cfg.profiles.pop("hosted-mock", None)
    fixture_path = _write_matching_fixture(tmp_path, "fake-local-model")
    report = eb.run_cost_benchmark(
        profile="localish", fixture=str(fixture_path), cfg=cfg,
        persist=True, measured_at="2026-01-04T00:00:00+00:00")
    assert report["ok"] is True and report["refused"] is False
    assert report["profile"] == "localish"
    assert report["model"] == "fake-local-model"
    _assert_recorded_replay_zero(report)

    evidence = eb.load_benchmark_evidence(cfg)
    assert set(evidence) == {"localish"}
    ev = evidence["localish"]
    assert ev["model"] == "fake-local-model"
    assert ev["profile"] == "localish"
    assert ev["bound_profile"] == "localish"
    assert ev["matched_configured_profile"] is True
    assert ev["label"] == LABEL
    assert ev["measured_at"] == "2026-01-04T00:00:00+00:00"
    assert ev["effective_multiplier"] == (
        report["summary"]["effective_cost_multiplier"])
    assert eb.load_benchmark_evidence(cfg, profiles=["cloudy"]) == {}

    localish_key = "http://127.0.0.1:9/v1|fake-local-model"
    card = modelcard._load_all()[localish_key]
    assert card["model"] == "fake-local-model"
    assert card["measured_benchmark_evidence"]["model"] == (
        "fake-local-model")
    assert card["benchmark_efficiency"]["bound_profile"] == "localish"
    sidecar = modelcard._path().parent / "benchmark_evidence.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    assert "localish" in data["profiles"]
    assert "cloudy" not in data["profiles"]


def test_load_benchmark_evidence_no_fallback_leak_to_unknown_profiles(
        tmp_path):
    """Neon defect 3 + 7C fallback leak: unknown/file-only profile names must
    not inherit localish evidence via endpoint fallback."""
    from pedacito import modelcard
    cfg = _cfg()
    cfg.profiles.pop("hosted-mock", None)
    fixture_path = _write_matching_fixture(tmp_path, "fake-local-model")
    eb.run_cost_benchmark(
        profile="localish", fixture=str(fixture_path), cfg=cfg,
        persist=True, measured_at="2026-01-06T00:00:00+00:00")
    loaded = eb.load_benchmark_evidence(
        cfg, profiles=["localish", "file_only_profile"])
    assert set(loaded) == {"localish"}
    assert "file_only_profile" not in loaded
    assert eb.load_benchmark_evidence(
        cfg, profiles=["file_only_profile"]) == {}
    assert eb.load_benchmark_evidence(cfg, profiles=["unknown"]) == {}
    assert modelcard._path().parent == Path(config_mod.USER_CONFIG).parent


def test_stale_or_wrong_model_evidence_entries_are_filtered():
    """Wrong-model/missing-model sidecar entries and mismatched model cards
    are ignored instead of surfacing stale evidence."""
    from pedacito import modelcard
    cfg = _cfg()
    cfg.profiles.pop("hosted-mock", None)
    sidecar = modelcard._path().parent / "benchmark_evidence.json"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(json.dumps({
        "label": LABEL,
        "profiles": {
            "localish": {
                "model": "wrong-model",
                "effective_multiplier": 9.99,
                "measured_at": "2026-01-05T00:00:00+00:00",
            },
            "cloudy": {
                "effective_multiplier": 8.88,
                "measured_at": "2026-01-05T00:00:00+00:00",
            },
            "file_only_profile": {
                "model": "fake-local-model",
                "effective_multiplier": 7.77,
                "measured_at": "2026-01-05T00:00:00+00:00",
            },
        },
        "cards": {},
    }), encoding="utf-8")
    # Card at the localish key with the wrong model field is ignored.
    modelcard.save_card({
        "version": modelcard.CARD_VERSION,
        "key": "http://127.0.0.1:9/v1|fake-local-model",
        "url": "http://127.0.0.1:9/v1",
        "model": "wrong-model",
        "metadata_only": True,
        "measured_benchmark_evidence": {
            "model": "fake-local-model",
            "effective_multiplier": 6.66,
            "measured_at": "2026-01-05T00:00:00+00:00",
            "label": LABEL,
        },
        "benchmark_efficiency": {
            "model": "fake-local-model",
            "effective_multiplier": 6.66,
            "measured_at": "2026-01-05T00:00:00+00:00",
            "label": LABEL,
        },
    })
    # Card model matches but stored evidence model is stale/wrong: ignored.
    modelcard.save_card({
        "version": modelcard.CARD_VERSION,
        "key": "https://api.cloudhost.test/v1|cloud-model",
        "url": "https://api.cloudhost.test/v1",
        "model": "cloud-model",
        "metadata_only": True,
        "measured_benchmark_evidence": {
            "model": "fake-local-model",
            "effective_multiplier": 5.55,
            "measured_at": "2026-01-05T00:00:00+00:00",
            "label": LABEL,
        },
    })
    assert eb.load_benchmark_evidence(cfg) == {}
    assert eb.load_benchmark_evidence(
        cfg, profiles=["localish", "cloudy", "file_only_profile"]) == {}


def test_model_card_evidence_reaches_settings_payload(gui_state, tmp_path):
    cfg = _cfg()
    cfg.profiles.pop("hosted-mock", None)
    gui_state.cfg = cfg
    fixture_path = _write_matching_fixture(tmp_path, "fake-local-model")
    report = eb.run_cost_benchmark(
        profile="localish", fixture=str(fixture_path), cfg=cfg,
        persist=True, measured_at="2026-01-01T00:00:00+00:00")
    from pedacito.gui import settings_api
    payload = settings_api.payload()
    cal = payload["calibration"]
    assert "localish" in cal
    ev = cal["localish"].get("benchmark_efficiency")
    assert isinstance(ev, dict)
    assert ev["effective_multiplier"] == (
        report["summary"]["effective_cost_multiplier"])
    assert ev["label"] == LABEL and ev["simulated"] is True
    assert ev["model"] == "fake-local-model"
    assert ev["measured_at"] == "2026-01-01T00:00:00+00:00"
    assert cal["localish"].get("measured_benchmark_evidence", {}).get(
        "label") == LABEL
    assert cal["cloudy"].get("benchmark_efficiency") is None
    bundle = payload.get("benchmark_evidence")
    assert isinstance(bundle, dict) and bundle["label"] == LABEL
    assert "localish" in bundle["profiles"]
    assert "cloudy" not in bundle["profiles"]
    assert bundle["latest"]["effective_multiplier"] == (
        report["summary"]["effective_cost_multiplier"])


def test_policy_payload_and_preview_expose_benchmark_evidence(
        gui_state, tmp_path, forbidden_io):
    cfg = _cfg()
    cfg.profiles.pop("hosted-mock", None)
    gui_state.cfg = cfg
    fixture_path = _write_matching_fixture(
        tmp_path, "fake-local-model", fixture="match_policy")
    report = eb.run_cost_benchmark(
        profile="localish", fixture=str(fixture_path), cfg=cfg,
        persist=True, measured_at="2026-01-02T00:00:00+00:00")
    multiplier = report["summary"]["effective_cost_multiplier"]

    status, policy = server.GET_ROUTES["/api/settings/policy"]({})
    assert status == 200 and policy["ok"] is True
    bundle = policy.get("benchmark_evidence")
    assert isinstance(bundle, dict) and bundle["label"] == LABEL
    assert bundle["profiles"]["localish"]["effective_multiplier"] == multiplier
    assert bundle["profiles"]["localish"]["model"] == "fake-local-model"
    assert "cloudy" not in bundle["profiles"]
    assert bundle["latest"]["measured_at"] == "2026-01-02T00:00:00+00:00"
    assert policy.get("measured_benchmark_evidence") == bundle

    status, preview = server.POST_ROUTES["/api/settings/policy/preview"](
        {}, {"model_policy_mode": "balanced"})
    assert status == 200 and preview["ok"] is True and preview["preview"] is True
    preview_bundle = preview.get("benchmark_evidence")
    assert isinstance(preview_bundle, dict)
    assert preview_bundle["label"] == LABEL
    assert set(preview_bundle["profiles"]) == {"localish"}
    assert preview_bundle["profiles"]["localish"]["effective_multiplier"] == (
        multiplier)
    assert preview_bundle["profiles"]["localish"]["model"] == (
        "fake-local-model")
    assert "cloudy" not in preview_bundle["profiles"]
    assert preview_bundle["latest"]["simulated"] is True
    assert preview_bundle["latest"]["workload_suite"] == "match_policy"
    assert forbidden_io == []


# --------------------------------------------------------------------------- #
# 7. JS / TUI / 7-locale parity
# --------------------------------------------------------------------------- #


def test_cost_benchmark_js_wiring_and_policy_label():
    bench_js = (ROOT / "pedacito" / "gui" / "static" / "views" /
                "benchmarks.js").read_text(encoding="utf-8")
    for needle in (
        "/api/benchmarks/cost", "/api/benchmarks/cost/run",
        "/api/benchmarks/cost/export", "benchCostConsent",
        "benchCostMaxCost", "gui.benchcost.",
        "Measured benchmark evidence (not a settled invoice)",
        "cache_read_dominance", "reasoning_inflation", "uncached_rebuilds",
        "tool_turn_churn", "long_context_cliff", "usage_discrepancy",
        "downloadText", "isCostHosted", "costMaxTouched",
        "if (!wanted) return false;",
        "const sendCap = (hosted || st.costMaxTouched) ? cap : null;",
        "allow_hosted: hosted && costConsent.checked",
    ):
        assert needle in bench_js, needle
    assert "innerHTML" not in bench_js

    settings_js = (ROOT / "pedacito" / "gui" / "static" /
                   "settings.js").read_text(encoding="utf-8")
    # The model-card evidence helpers live in a dedicated module; settings.js
    # imports and calls them at the discovery/edit rows.
    assert ("from './views/settings_bench_cost.js'"
            in settings_js)
    for needle in (
        "benchmarkEvidenceForProfile(",
        "benchmarkEvidenceInfo(",
        "benchmarkEvidenceChip(",
        "benchmarkEvidenceLine(",
    ):
        assert needle in settings_js, needle

    cost_js_path = (ROOT / "pedacito" / "gui" / "static" / "views" /
                    "settings_bench_cost.js")
    assert cost_js_path.is_file()
    cost_js = cost_js_path.read_text(encoding="utf-8")
    for needle in (
        "benchmarkEvidenceFrom", "benchmarkEvidenceForProfile",
        "benchmarkEvidenceInfo", "benchmarkEvidenceChip",
        "benchmarkEvidenceLine", "benchmarkEvidenceMultiplier",
        "measured_benchmark_evidence", "model_card_evidence",
        "benchmark_evidence", "gui.benchcost.label",
        "gui.benchcost.badge_text", "gui.benchcost.badge_title",
        "Measured benchmark evidence (not a settled invoice)",
    ):
        assert needle in cost_js, needle
    assert "innerHTML" not in cost_js
    assert "window.PDC" not in cost_js
    assert "http://" not in cost_js and "https://" not in cost_js
    cost_js_lower = cost_js.lower()
    for cdn in ("cdn.", "unpkg", "jsdelivr", "cdnjs"):
        assert cdn not in cost_js_lower, cdn

    sw_js = (ROOT / "pedacito" / "gui" / "static" /
             "sw.js").read_text(encoding="utf-8")
    assert "'/views/settings_bench_cost.js'" in sw_js
    assert "'/static/views/settings_bench_cost.js'" in sw_js
    assert "precacheShell" in sw_js

    policy_js = (ROOT / "pedacito" / "gui" / "static" / "views" /
                 "settings_policy.js").read_text(encoding="utf-8")
    for needle in (
        "pickBenchmarkEvidence", "benchmarkEvidenceView",
        "benchmark_evidence", "measured_benchmark_evidence",
        "model_card_evidence", "policyBenchmarkEvidence",
        "gui.benchcost.label", "gui.benchcost.policy_heading",
        "Measured benchmark evidence (not a settled invoice)",
    ):
        assert needle in policy_js, needle


def test_tui_bench_command_registered():
    from pedacito.tui import common as tui_common
    assert "/bench" in tui_common._SLASH_COMMANDS


def test_tui_bench_cost_summary_zero_network(tmp_path, forbidden_io):
    cfg = _cfg()
    session = _tui_session(tmp_path, cfg)
    assert session.handle_command("/bench cost cache_read_dominance") is True
    text = _transcript(session)
    assert "Real-world vs. advertised cost benchmark" in text
    assert LABEL in text
    assert "effective multiplier" in text.lower()
    assert "cache hit" in text.lower() and "82.0%" in text
    assert "Hidden cost drivers" in text
    assert "cache_read_dominance" in text
    # WP-91000 plain copy: the TUI never says "Reconciled to the exact cent".
    assert "Cost matches the billing ledger to the exact cent" in text
    assert "Reconciled" not in text
    assert "short_bug_fix" in text

    before = len(session.transcript)
    assert session.handle_command("/bench cost reasoning_inflation") is True
    delta = "\n".join(line for _kind, line in session.transcript[before:])
    assert "reasoning_inflation" in delta
    assert "1.63x" in delta
    assert "Hidden cost drivers" in delta
    assert forbidden_io == []


def test_tui_bench_cost_offline_default_on_hosted_active_config(
        tmp_path, forbidden_io):
    """No explicit --profile => offline default replay even when the active
    configured profile is hosted (no refusal, zero network)."""
    cfg = _cfg()
    cfg.active_profile = "cloudy"
    cfg.default_profile = "cloudy"
    cfg.base_url = "https://api.cloudhost.test/v1"
    cfg.provider = "openai"
    cfg.model = "cloud-model"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    assert eb.profile_is_hosted("cloudy", cfg) is True
    session = _tui_session(tmp_path, cfg)
    assert session.handle_command("/bench cost cache_read_dominance") is True
    text = _transcript(session)
    assert "Real-world vs. advertised cost benchmark" in text
    assert LABEL in text
    assert "Refused" not in text
    assert "effective multiplier" in text.lower()
    assert "cache hit" in text.lower()
    assert "Hidden cost drivers" in text
    assert "cache_read_dominance" in text
    assert "short_bug_fix" in text
    assert forbidden_io == []

    # An explicit hosted --profile is still guarded (refused, zero network).
    before = len(session.transcript)
    assert session.handle_command(
        "/bench cost --profile cloudy cache_read_dominance") is True
    delta = "\n".join(line for _kind, line in session.transcript[before:])
    assert "Refused" in delta
    assert "consent" in delta.lower()
    assert forbidden_io == []


def test_locale_parity_for_benchcost_keys():
    locs = ROOT / "pedacito" / "locales"
    langs = i18n.SUPPORTED_LANGUAGES
    assert langs == ("en", "es", "fr", "de", "pt-br", "ja", "zh")
    ref_keys = None
    ref_placeholders = None
    ref_counts = None
    for code in langs:
        data = json.loads(
            (locs / f"{code}.json").read_text(encoding="utf-8"))
        gui_keys = {k for k in data if k.startswith("gui.benchcost.")}
        tui_keys = {k for k in data if k.startswith("tui.bench_cost.")}
        assert len(gui_keys) >= 60, code
        assert len(tui_keys) >= 20, code
        keys = gui_keys | tui_keys
        placeholders = {
            key: sorted(set(re.findall(r"\{(\w+)\}", str(data[key]))))
            for key in keys
        }
        empty = [key for key in keys if not str(data[key]).strip()]
        assert not empty, (code, empty)
        counts = (len(gui_keys), len(tui_keys))
        if ref_keys is None:
            ref_keys = keys
            ref_placeholders = placeholders
            ref_counts = counts
        else:
            assert keys == ref_keys, code
            assert placeholders == ref_placeholders, code
            assert counts == ref_counts, code
        assert str(i18n.t("gui.benchcost.label", lang=code)).strip()
        assert str(i18n.t("gui.benchcost.guard", lang=code)).strip()
        header = str(i18n.t("tui.bench_cost.header", lang=code))
        assert header.strip()
        refused = str(i18n.t("tui.bench_cost.refused", lang=code, detail="X9"))
        assert "X9" in refused
    en = json.loads((locs / "en.json").read_text(encoding="utf-8"))
    assert en["gui.benchcost.label"] == LABEL
    assert en["tui.bench_cost.label"] == LABEL
