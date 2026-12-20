"""WP-9619 section 3B: real TUI billing projection and accessible rendering."""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, session_ctx  # noqa: E402
from pedacito import usage_reporting as ur  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import LLMClient  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from pedacito.tui.common import _display_width  # noqa: E402
from pedacito.tui.session import _TuiBudgetScope  # noqa: E402
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402


R7_USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 200,
    "cached_tokens": 400,
    "cache_write_tokens": 0,
    "completion_tokens_details": {"reasoning_tokens": 80},
    "total_tokens": 1200,
}
ZERO_USAGE = {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "cached_tokens": 0,
    "cache_write_tokens": 0,
    "completion_tokens_details": {"reasoning_tokens": 0},
    "total_tokens": 0,
}


def _cfg() -> Config:
    cfg = Config(check_for_updates=False)
    cfg.base_url = "http://127.0.0.1:9999/v1"
    cfg.provider = "openai"
    cfg.model = "gpt-mock"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = "mock"
    cfg.api_key = "sk-mock-wp9619-tui-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.use_memory = False
    cfg.use_skills = False
    cfg.allow_mcp = False
    cfg.git_context = False
    cfg.auto_fit = False
    cfg.price_input_per_mtok = 2.0
    cfg.price_output_per_mtok = 8.0
    cfg.price_cached_per_mtok = 0.5
    cfg.price_cache_write_per_mtok = 8.0
    for key in ("price_input_per_mtok", "price_output_per_mtok",
                "price_cached_per_mtok", "price_cache_write_per_mtok"):
        cfg.sources[key] = "profile 'mock' (explicit)"
    return cfg


def _session(root: Path, cfg: Config, *, screen_reader: bool = False,
             width: int = 120) -> TuiSession:
    return TuiSession(
        root, cfg, headless=True, stdin=io.StringIO(""), stdout=io.StringIO(),
        width=width, height=30, lang="en", screen_reader=screen_reader)


def _quote(cfg: Config):
    return billing.quote_attempt(
        cfg,
        payload={"model": cfg.model,
                 "messages": [{"role": "user", "content": "hi"}]},
        max_tokens=200,
        wire_model=cfg.model,
    )


def _ledger(root: Path, cfg: Config, root_id: str, session_id: str):
    ledger = billing.create_task_ledger(
        root_id, workspace_root=root, strict=False, max_cost_usd=0.0)
    session_ctx.bind_usage_ledger(
        cfg, ledger, root_task_id=root_id, session_id=session_id,
        actor="tui", role="coordinator", site="tui")
    return ledger


def _settle(ledger, cfg: Config, usage: dict | None, *, out_est: int = 0):
    quote = _quote(cfg)
    reservation = ledger.reserve(quote)
    ledger.mark_dispatched(reservation)
    cost = billing.compute_actual_cost(
        quote, usage, out_tokens_est=out_est)
    ledger.settle(reservation, cost, seconds=0.1, site="tui")
    return reservation


def _usage_text(session: TuiSession) -> str:
    return "\n".join(text for kind, text in session.transcript
                     if kind == "usage")


def _forbid_model(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("report-only TUI path initialized or called a model")

    monkeypatch.setattr(LLMClient, "chat", _boom)
    monkeypatch.setattr(TuiSession, "_ensure_client", _boom)
    monkeypatch.setattr(TuiSession, "_ensure_backend", _boom)


def test_real_billing_summary_drilldown_telemetry_and_no_model_calls(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    ledger = _ledger(root, cfg, "task_tree", "ses_tree")
    _settle(ledger, cfg, dict(R7_USAGE))
    # Input-only usage is partial and must not turn known cost into zero.
    _settle(ledger, cfg, {"prompt_tokens": 500}, out_est=100)
    session = _session(root, cfg)
    session._usage_root_task_id = "task_tree"
    session._usage_session_id = "ses_tree"
    session._hardware_perf_line = lambda _t, _w: ""
    _forbid_model(monkeypatch)
    revision = ledger.ledger_revision()
    ledger_bytes = ledger.ledger_path.read_bytes()
    try:
        session.handle_line("/cost tree task_tree")
        tree = _usage_text(session)
        assert "scope=tree" in tree
        assert "dispatched=2 complete=1 partial=1" in tree
        assert "1,000 in / 200 out / 1,200 total" in tree
        assert "400 cached" in tree and "80 reasoning" in tree
        assert "Known cost: $0.003000 [calculated] [at least]" in tree
        assert "Pending maximum liability" in tree and "[pending]" in tree
        assert "Attempt detail" in tree and "by_model_version:" in tree
        assert "by_provider:" in tree and "by_role:" in tree
        assert "Own:" in tree and "Inclusive:" in tree
        assert "Corrections:" in tree and "Protected allocations:" in tree
        assert "Missing receipts:" in tree and "Headroom: uncapped" in tree
        assert "session=ses_tree" in tree and "actor=tui" in tree
        assert "role=coordinator" in tree and "site=tui" in tree

        session.transcript.clear()
        session.handle_line("/cost session ses_tree")
        detail = _usage_text(session)
        assert "scope=session" in detail and "attempt=" in detail
        session.transcript.clear()
        # Localized action aliases remain drill-down aliases, not model prompts.
        session.handle_line("/cost sesion ses_tree")
        assert "scope=session" in _usage_text(session)

        status = session.status_report()
        assert "Usage report [wp9619.usage-report.v1]" in status
        assert "Cumulative tokens:" in status
        telemetry = session.telemetry()
        for legacy in ("last_prompt_tokens", "last_completion_tokens",
                       "session_prompt_tokens", "session_completion_tokens",
                       "cache_hit_pct", "cost", "stats", "ttft_s"):
            assert legacy in telemetry
        assert telemetry["usage_report"]["contract"] == ur.CONTRACT
        assert telemetry["usage_evidence"]["available"] is True
        assert telemetry["usage_coverage"]["dispatched_attempts"] == 2
        assert telemetry["cost_evidence"] == "calculated_from_reported_usage"
        assert telemetry["token_evidence"] in ("estimated", "unknown")
        assert "calculated" in "\n".join(session.telemetry_lines(48))
        assert ledger.ledger_revision() == revision
        assert ledger.ledger_path.read_bytes() == ledger_bytes
    finally:
        session.close()


def test_live_projection_is_cached_and_explicit_refresh_is_read_only(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    ledger = _ledger(root, cfg, "task_cache", "ses_cache")
    _settle(ledger, cfg, dict(R7_USAGE))
    session = _session(root, cfg)
    calls = 0
    real_project = ur.project_usage

    def _counting_project(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_project(*args, **kwargs)

    monkeypatch.setattr(ur, "project_usage", _counting_project)
    _forbid_model(monkeypatch)
    revision = ledger.ledger_revision()
    try:
        first = session._usage_report(
            scope="tree", root_task_id="task_cache", refresh=True)
        second = session._usage_report(
            scope="tree", root_task_id="task_cache", refresh=False)
        assert first["identity"]["ledger_revision"] == revision
        assert second["identity"]["ledger_revision"] == revision
        assert calls == 1
        third = session._usage_report(
            scope="tree", root_task_id="task_cache", refresh=True)
        assert third["contract"] == ur.CONTRACT
        assert calls == 2
        assert ledger.ledger_revision() == revision
    finally:
        session.close()


def test_uncapped_scope_binds_lineage_and_completion_preserves_receipt(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    cfg.strict_cost_budget = False
    cfg.max_cost = 0.0
    session = _session(root, cfg)
    session._store_sid = "ses_uncapped"
    holder: dict = {}
    _forbid_model(monkeypatch)
    try:
        with _TuiBudgetScope(session, holder) as scope:
            assert scope.active is False
            assert scope.ledger is not None
            assert scope.ledger.ledger_path.is_file()
            quote = _quote(cfg)
            reservation = scope.ledger.reserve(quote)
            scope.ledger.mark_dispatched(reservation)
            live = session._usage_report(
                scope="tree", root_task_id=scope.root_task_id, refresh=True)
            live_text = session._usage_report_text(live, detail=False)
            assert "reserved outstanding" in live_text
            assert "Pending maximum liability: $0.000000 [confirmed zero]" not in live_text
            assert "[pending]" in live_text
            cost = billing.compute_actual_cost(quote, dict(ZERO_USAGE))
            scope.ledger.settle(
                reservation, cost, seconds=0.1, site=scope.site)
        info = holder["budget"]
        assert info["mode"] == "uncapped"
        assert info["session_id"] == "ses_uncapped"
        assert info["actor"] == "tui"
        assert info["role"] == "coordinator"
        assert info["site"] == "tui"
        assert cfg._usage_lineage["site"] == "tui"
        assert Path(info["receipt_path"]).is_file()
        report = info["usage_report"]
        row = report["detail"]["attempts"][0]
        assert row["root_task_id"] == info["root_task_id"]
        assert row["session_id"] == "ses_uncapped"
        assert row["actor"] == "tui" and row["role"] == "coordinator"
        assert row["site"] == "tui"
        assert info["usage_evidence"]["available"] is True

        ledger = scope.ledger
        revision = ledger.ledger_revision()
        ledger_bytes = ledger.ledger_path.read_bytes()
        session._report_budget_telemetry(holder)
        completion = "\n".join(text for _kind, text in session.transcript)
        assert "uncapped" in completion.lower()
        assert "Known cost: $0.000000 [confirmed zero]" in completion
        assert ("Cumulative tokens: 0 in / 0 out / 0 cached / "
                "0 cache-write [confirmed]") in completion
        assert "cost receipt:" in completion.lower()
        assert ledger.ledger_revision() == revision
        assert ledger.ledger_path.read_bytes() == ledger_bytes
    finally:
        session.close()


def test_partial_usage_is_at_least_not_confirmed_zero(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    ledger = _ledger(root, cfg, "task_missing", "ses_missing")
    _settle(ledger, cfg, {"prompt_tokens": 500}, out_est=100)
    session = _session(root, cfg)
    _forbid_model(monkeypatch)
    revision = ledger.ledger_revision()
    try:
        report = session._usage_report(
            scope="tree", root_task_id="task_missing", refresh=True)
        text = session._usage_report_text(report, detail=True)
        assert "Known cost: $0.000000 [calculated] [at least]" in text
        assert "Known cost: unknown" not in text
        assert "confirmed zero" not in text
        assert "Pending maximum liability" in text and "[pending]" in text
        assert "at least" in text
        assert "missing=completion_tokens" in text
        assert "Missing receipts: 1" in text
        assert ledger.ledger_revision() == revision
    finally:
        session.close()


def test_serialized_report_narrow_wrapping_and_screen_reader_labels(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    ledger = _ledger(root, cfg, "task_serial", "ses_serial")
    reservation = _settle(ledger, cfg, dict(R7_USAGE))
    _settle(ledger, cfg, {"prompt_tokens": 500}, out_est=100)
    # Serialize the real projection, then add independent correction/statement
    # evidence to exercise every source label without another inference call.
    report = json.loads(json.dumps(ur.project_usage(
        ledger, ur.UsageQuery(scope="tree", root_task_id="task_serial"))))
    report["detail"]["adjustments"].append({
        "adjustment_id": "adj_serial",
        "source_id": "provider_stmt",
        "sequence": 1,
        "version": 1,
        "target_entry_id": report["detail"]["attempts"][0]["entry_id"],
        "reservation_id": reservation,
    })
    report["statement_comparison"] = {
        "matched": [{"entry_id": report["detail"]["attempts"][0]["entry_id"]}],
        "differing": [],
        "unmatched_ledger": [],
        "account_only": [],
        "note": "synthetic local statement; history is not repriced",
    }
    zero_ledger = _ledger(root, cfg, "task_zero", "ses_zero")
    _settle(zero_ledger, cfg, dict(ZERO_USAGE))
    zero_report = json.loads(json.dumps(ur.project_usage(
        zero_ledger, ur.UsageQuery(scope="tree", root_task_id="task_zero"))))
    session = _session(root, cfg, screen_reader=True, width=36)
    _forbid_model(monkeypatch)
    revision = ledger.ledger_revision()
    zero_revision = zero_ledger.ledger_revision()
    try:
        text = (session._usage_report_text(report, detail=True)
                + "\n" + session._usage_report_text(zero_report, detail=True))
        for label in ("unknown", "at least", "provisional", "pending",
                      "calculated", "reported", "invoice-matched",
                      "flat-rate", "local", "confirmed zero"):
            assert label in text, label
        wrapped = session._wrap_transcript_line("usage", text, 36)
        assert wrapped
        assert all(_display_width(row) <= 36 for row in wrapped)

        session._append_usage_text(text)
        session._redraw(force=True)
        output = session.stdout.getvalue()
        assert "[USAGE]" in output
        assert "\x1b" not in output
        assert "invoice-matched" in output and "confirmed zero" in output
        assert all(line.startswith("[USAGE]") for line in output.splitlines()
                   if line.strip())
        assert ledger.ledger_revision() == revision
        assert zero_ledger.ledger_revision() == zero_revision
    finally:
        session.close()


def test_real_uncapped_worker_then_report_only_refresh_has_zero_extra_calls(
        tmp_path):
    with LoopbackMultiProviderServer(default_scenario={
            "provider": "openai", "text": "ok",
            "usage": dict(R7_USAGE)}) as srv:
        root = tmp_path / "proj"
        root.mkdir()
        cfg = _cfg()
        cfg.base_url = srv.openai_base_url
        cfg.strict_cost_budget = False
        cfg.max_cost = 0.0
        cfg.context_tokens = 8192
        cfg.reserve_tokens = 2048
        cfg.max_tokens_answer = 64
        session = _session(root, cfg)
        try:
            session.handle_line("/ask Say ok")
            info = session.last_budget
            assert info["mode"] == "uncapped"
            assert srv.requests
            rows = info["usage_report"]["detail"]["attempts"]
            assert rows
            assert {row["root_task_id"] for row in rows} == {info["root_task_id"]}
            assert {row["session_id"] for row in rows} == {session._store_sid}
            assert {row["actor"] for row in rows} == {"tui"}
            assert {row["role"] for row in rows} == {"coordinator"}
            assert all(row["site"] for row in rows)
            assert cfg._usage_lineage["site"] == "tui"
            ledger = session_ctx.read_only_ledger(info["usage_ledger_path"])
            revision = ledger.ledger_revision()
            ledger_bytes = ledger.ledger_path.read_bytes()
            request_count = len(srv.requests)

            session.handle_line(f"/cost tree {info['root_task_id']}")
            session.transcript.clear()
            session.handle_line(f"/cost session {session._store_sid}")
            assert "scope=session" in _usage_text(session)
            session.status_report()
            session.telemetry_lines(42)
            assert len(srv.requests) == request_count
            assert ledger.ledger_revision() == revision
            assert ledger.ledger_path.read_bytes() == ledger_bytes
        finally:
            session.close()


def test_tui_usage_redacts_canary_actor_and_dynamic_fields(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    raw_canary = "sk-g6a-canary-not-a-real-credential-000000"
    ledger = _ledger(root, cfg, "task_privacy", "ses_privacy")
    session_ctx.bind_usage_ledger(
        cfg, ledger, root_task_id="task_privacy",
        session_id="ses_privacy", actor=f"worker-zero {raw_canary}")
    _settle(ledger, cfg, dict(R7_USAGE))
    report = json.loads(json.dumps(ur.project_usage(
        ledger, ur.UsageQuery(scope="tree", root_task_id="task_privacy"))))
    row = report["detail"]["attempts"][0]
    assert raw_canary in row["actor"]
    row["model"] = f"mock-model {raw_canary}"
    row["provider"] = f"mock-provider {raw_canary}"
    row["upstream"] = f"loopback {raw_canary}"
    row["corrections"] = [f"provider {raw_canary}"]
    report["warnings"].append(f"warning {raw_canary} /private/secret/path")
    report["detail"]["adjustments"].append({
        "adjustment_id": f"adj {raw_canary}",
        "source_id": f"src {raw_canary}",
        "sequence": 1,
        "version": 1,
        "target_entry_id": row["entry_id"],
    })
    session = _session(root, cfg)
    session._hardware_perf_line = lambda _t, _w: ""
    _forbid_model(monkeypatch)
    revision = ledger.ledger_revision()
    ledger_bytes = ledger.ledger_path.read_bytes()
    try:
        text = session._usage_report_text(report, detail=True)
        assert raw_canary not in text
        assert "worker-zero [redacted]" in text
        assert "private/secret/path" not in text
        assert "[redacted-path]" in text
        fetched = session._usage_report(
            scope="tree", root_task_id="task_privacy", refresh=True)
        assert fetched is not None
        assert raw_canary not in json.dumps(fetched)
        assert "worker-zero [redacted]" in json.dumps(fetched)
        session._append_usage_text(text)
        session._redraw(force=True)
        output = session.stdout.getvalue()
        assert raw_canary not in output
        assert "worker-zero [redacted]" in output
        # JSON/CSV export redaction remains unchanged.
        exported_json = ur.export_usage_json(report)
        exported_csv = ur.export_usage_csv(report)
        assert raw_canary not in exported_json and raw_canary not in exported_csv
        assert "worker-zero [redacted]" in exported_json
        assert "worker-zero [redacted]" in exported_csv
        assert ledger.ledger_revision() == revision
        assert ledger.ledger_path.read_bytes() == ledger_bytes
    finally:
        session.close()


def test_tui_unbound_multi_ledger_footer_fails_closed_and_follows_opened_cost(
        tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    cfg = _cfg()
    for attr in ("_usage_session_id", "_session_id",
                 "_root_task_id", "_usage_lineage"):
        if hasattr(cfg, attr):
            setattr(cfg, attr, "" if attr != "_usage_lineage" else {})

    def _settle_unbound(root_id, session_id, usage, *, project_id,
                        campaign_id, actor, child_id=""):
        ledger = billing.create_task_ledger(
            root_id, workspace_root=root, strict=False, max_cost_usd=0.0,
            project_id=project_id)
        quote = billing.quote_attempt(
            cfg,
            payload={"model": cfg.model,
                     "messages": [{"role": "user", "content": "hi"}]},
            max_tokens=200, wire_model=cfg.model,
            root_task_id=root_id, child_id=child_id,
            session_id=session_id, project_id=project_id,
            campaign_id=campaign_id, actor=actor)
        reservation = ledger.reserve(quote)
        ledger.mark_dispatched(reservation)
        cost = billing.compute_actual_cost(quote, usage)
        ledger.settle(reservation, cost, seconds=0.1, site="tui")
        return ledger

    main = _settle_unbound(
        "camp_main", "ses_main", dict(R7_USAGE),
        project_id="proj_main", campaign_id="camp_main",
        actor="coordinator")
    _settle_unbound(
        "camp_main", "ses_worker", {
            "prompt_tokens": 500, "completion_tokens": 100,
            "cached_tokens": 0, "total_tokens": 600},
        project_id="proj_main", campaign_id="camp_main",
        actor="worker", child_id="child_worker")
    sibling = _settle_unbound(
        "root_sibling", "ses_sibling", {
            "prompt_tokens": 800, "completion_tokens": 100,
            "cached_tokens": 0, "total_tokens": 900},
        project_id="proj_sibling", campaign_id="camp_sibling",
        actor="sibling-worker")
    # Make the sibling strictly newer so the old latest-ledger heuristic
    # would have selected it for an unbound footer.
    now = main.ledger_path.stat().st_mtime
    os.utime(main.ledger_path, (now, now))
    os.utime(sibling.ledger_path, (now + 30, now + 30))

    session = _session(root, cfg, width=140)
    session._hardware_perf_line = lambda _t, _w: ""
    _forbid_model(monkeypatch)
    try:
        assert session._usage_report() is None
        footer = "\n".join(session.telemetry_lines(140))
        assert "$0.002400" not in footer
        assert "unknown" in footer

        session.handle_line("/cost session ses_main")
        shown = _usage_text(session)
        assert "scope=session" in shown
        assert "Known cost: $0.003000 [calculated]" in shown
        footer = "\n".join(session.telemetry_lines(140))
        assert "$0.003000" in footer
        assert "$0.002400" not in footer
        assert "ses_sibling" not in footer

        session.transcript.clear()
        session.handle_line("/cost tree camp_main")
        shown = _usage_text(session)
        assert "scope=tree" in shown
        assert "Known cost: $0.004800 [calculated]" in shown
        footer = "\n".join(session.telemetry_lines(140))
        assert "$0.004800" in footer
        assert "$0.003000" not in footer  # footer follows the opened tree report
        assert "$0.002400" not in footer
        assert "ses_sibling" not in footer

        # A genuinely bound active session still drives the footer.
        session._usage_session_id = "ses_main"
        session._usage_root_task_id = "camp_main"
        session._usage_report_cache = {}
        footer = "\n".join(session.telemetry_lines(140))
        assert "$0.003000" in footer
        assert "$0.002400" not in footer
    finally:
        session.close()


def test_no_arg_cost_preserves_legacy_status_behavior(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    session = _session(root, _cfg())
    monkeypatch.setattr(session, "status_report", lambda: "legacy status report")
    try:
        session.handle_line("/cost")
        assert ("system", "legacy status report") in session.transcript
        assert not any(kind == "usage" for kind, _text in session.transcript)
    finally:
        session.close()
