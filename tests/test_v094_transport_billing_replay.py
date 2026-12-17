"""WP04 (v0.9.4) — Billable transport replay and reservation integrity.

R07 regression: the ``ConnectionError`` handlers in the shared HTTP transport
reset a reused pooled session and silently replayed the POST beneath the
billing boundary (3 wire POSTs for 2 settled attempts), hiding the first
POST's potential liability from the durable ledger.

WP04 guarantees verified here against real loopback sockets:

- A potentially accepted (post-accept ambiguous) billable POST is NEVER
  hidden-replayed beneath a BillingLedger or strict RunBudget boundary, on
  every provider branch (OpenAI-compat, Anthropic, Gemini) and on both the
  buffered and streaming transport paths.
- The ambiguous liability is recorded durably (survives ledger reopen) and
  counts against the strict cap, so a further billable attempt is only
  possible through a fresh authorized quote/reservation.
- A failure that provably predates request acceptance (connection refused)
  still retries once on a fresh session even under the boundary, and every
  wire dispatch is durably counted (``wire_posts``) so receipts can prove
  dispatches map 1:1 onto ledger entries.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.llm import BudgetExceeded, LLMClient, LLMError  # noqa: E402
from pedacito.session_ctx import RunBudget, set_run_budget  # noqa: E402
from tests.helpers.v092_harnesses import LoopbackMultiProviderServer  # noqa: E402

USAGE_SMALL = {"prompt_tokens": 100, "completion_tokens": 50}
# 100 * $10/Mtok + 50 * $30/Mtok = $0.0025 per settled attempt.
ACTUAL_SMALL = 0.0025


def _hosted_cfg(
    base_url: str,
    *,
    provider: str = "openai",
    model: str = "gpt-mock",
    price_in: float | None = None,
    price_out: float | None = None,
    profile: str = "mock",
    tmp_path: Path | None = None,
    **extra,
) -> Config:
    cfg = Config()
    cfg.base_url = base_url
    cfg.provider = provider
    cfg.model = model
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.active_profile = profile
    cfg.api_key = "sk-mock-wp04-000000000000"
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    if tmp_path is not None:
        cfg._root = str(tmp_path)
    if price_in is not None:
        cfg.price_input_per_mtok = price_in
        cfg.sources["price_input_per_mtok"] = f"profile '{profile}' (explicit)"
    if price_out is not None:
        cfg.price_output_per_mtok = price_out
        cfg.sources["price_output_per_mtok"] = f"profile '{profile}' (explicit)"
    for k, v in extra.items():
        setattr(cfg, k, v)
    return cfg


class _FakeResp:
    """Minimal buffered chat-completions response for fake-session tests."""

    def __init__(self, status=200, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text or (json.dumps(body) if body is not None else "")
        self.headers = {}
        self.encoding = "utf-8"

    def json(self):
        return self._body

    def iter_lines(self, *args, **kwargs):
        return iter(())

    def close(self):
        pass


def _ok_resp(text="replayed ok"):
    return _FakeResp(200, {
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": dict(USAGE_SMALL),
    })


class _RefusingSession:
    """Pooled session whose POSTs fail BEFORE any request byte is accepted
    (connection refused): provably unbilled, replay-safe."""

    def __init__(self, calls):
        self._calls = calls

    def post(self, url, **kw):
        self._calls.append("refused")
        raise requests.exceptions.ConnectionError(
            "<urllib3.connection.HTTPSConnection object>: Failed to establish "
            "a new connection: [Errno 111] Connection refused")

    def close(self):
        pass


class _OkSession:
    def __init__(self, calls):
        self._calls = calls

    def post(self, url, **kw):
        self._calls.append("ok")
        return _ok_resp()

    def close(self):
        pass


# ------------------------------------------------------------------ 1. R07 core


@pytest.mark.parametrize(
    "provider,url_attr,model",
    [
        ("openai", "openai_base_url", "gpt-mock"),
        ("anthropic", "anthropic_base_url", "claude-mock"),
        ("gemini", "gemini_base_url", "gemini-2.5-flash-mock"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
def test_post_accept_drop_is_never_hidden_replayed(
    tmp_path, provider, url_attr, model, stream
):
    """R07: a reused session whose POST is accepted then dropped must NOT be
    silently replayed beneath the billing boundary -- on every provider
    branch and on both the buffered and streaming paths."""
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"provider": provider, "text": "first ok", "usage": dict(USAGE_SMALL)},
            {"provider": provider, "tcp_drop": True},
        )
        cfg = _hosted_cfg(
            getattr(srv, url_attr), provider=provider, model=model,
            price_in=10.0, price_out=30.0, tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            f"wp04-replay-{provider}-{int(stream)}",
            max_cost_usd=0.5, strict=True, workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert client.chat([{"role": "user", "content": "hi"}], 50,
                               stream=stream) == "first ok"
            assert len(srv.requests) == 1

            # Second attempt on the REUSED session: the server accepts the
            # request bytes, then drops the connection (post-accept ambiguous).
            with pytest.raises(LLMError):
                client.chat([{"role": "user", "content": "hi"}], 200,
                            stream=stream)

            # The dropped POST is NOT hidden-replayed: exactly one wire POST
            # for the failed attempt (old code reset the session and replayed,
            # producing a second, unrecorded billable dispatch).
            assert len(srv.requests) == 2
            snap = ledger.snapshot()
            assert snap["ambiguous_liability_usd"] > 0.0
            assert snap["reserved_usd"] == 0.0

        receipt = ledger.export_receipt()
        totals = receipt["totals"]
        assert totals["settled_attempts"] == 1
        assert totals["ambiguous_attempts"] == 1
        # Every wire dispatch maps onto a ledger entry: 2 POSTs, 2 entries.
        assert totals["wire_posts"] == 2 == len(srv.requests)
        settled = [e for e in receipt["entries"] if e["status"] == "settled"]
        assert len(settled) == 1
        assert settled[0]["wire_posts"] == 1
        amb = [e for e in receipt["entries"]
               if e["status"] == "ambiguous_retained"]
        assert len(amb) == 1
        assert amb[0]["wire_posts"] == 1
        assert amb[0]["actual_usd"] is None
        assert amb[0]["retained_liability_usd"] > 0.0


def test_fresh_authorized_attempt_after_ambiguous_drop(tmp_path):
    """After the refused replay, the next billable attempt only goes out
    through a fresh authorized quote/reservation -- and the receipt then
    accounts for every wire POST (R07: 3 wire POSTs, 3 recorded entries)."""
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"provider": "openai", "text": "first ok", "usage": dict(USAGE_SMALL)},
            {"provider": "openai", "tcp_drop": True},
            {"provider": "openai", "text": "third ok", "usage": dict(USAGE_SMALL)},
        )
        cfg = _hosted_cfg(
            srv.openai_base_url, price_in=10.0, price_out=30.0, tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            "wp04-fresh-attempt", max_cost_usd=0.5, strict=True,
            workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert client.chat([{"role": "user", "content": "hi"}], 50,
                               stream=False) == "first ok"
            with pytest.raises(LLMError):
                client.chat([{"role": "user", "content": "hi"}], 200,
                            stream=False)
            assert len(srv.requests) == 2
            # A further attempt is authorized only through the ledger again:
            # fresh quote + reservation, then dispatch.
            assert client.chat([{"role": "user", "content": "hi"}], 50,
                               stream=False) == "third ok"
            assert len(srv.requests) == 3

        receipt = ledger.export_receipt()
        totals = receipt["totals"]
        assert totals["settled_attempts"] == 2
        assert totals["ambiguous_attempts"] == 1
        assert totals["wire_posts"] == 3 == len(srv.requests)
        settled = [e for e in receipt["entries"] if e["status"] == "settled"]
        assert all(e.get("wire_posts") == 1 for e in settled)
        snap = ledger.snapshot()
        assert snap["reserved_usd"] == 0.0
        assert abs(
            snap["committed_usd"]
            - (snap["spent_usd"] + snap["ambiguous_liability_usd"])
        ) < 1e-12


def test_ambiguous_liability_is_durable_and_gates_unauthorized_followup(tmp_path):
    """The retained liability survives a ledger reopen and counts against the
    strict cap: a follow-up attempt that would exceed it is refused BEFORE any
    wire dispatch, and only reconciliation re-opens the fresh reservation."""
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"provider": "openai", "text": "small ok", "usage": dict(USAGE_SMALL)},
            {"provider": "openai", "tcp_drop": True},
            {"provider": "openai", "text": "after reconcile ok",
             "usage": dict(USAGE_SMALL)},
        )
        cfg = _hosted_cfg(
            srv.openai_base_url, price_in=10.0, price_out=30.0, tmp_path=tmp_path,
        )
        cap = 0.012
        ledger_path = tmp_path / ".pedacito" / "billing" / "wp04_gate.json"
        ledger = billing.BillingLedger(
            ledger_path, root_task_id="wp04-gate", max_cost_usd=cap, strict=True,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert client.chat([{"role": "user", "content": "hi"}], 50,
                               stream=False) == "small ok"
            with pytest.raises(LLMError):
                client.chat([{"role": "user", "content": "hi"}], 200,
                            stream=False)
        assert len(srv.requests) == 2

        # Liability must be durable across ledger reopen.
        reopened = billing.BillingLedger(
            ledger_path, root_task_id="wp04-gate", max_cost_usd=cap, strict=True,
        )
        snap = reopened.snapshot()
        assert snap["ambiguous_liability_usd"] > 0.0

        # Spent $0.0025 + retained ~$0.006 bound leaves no room for a fresh
        # ~$0.006 quote under the $0.012 cap: refuse BEFORE any wire dispatch.
        with billing.use_ledger(reopened, cfg):
            with pytest.raises(BudgetExceeded):
                LLMClient(cfg).chat([{"role": "user", "content": "hi"}], 200,
                                    stream=False)
        assert len(srv.requests) == 2

        receipt = reopened.export_receipt()
        amb = [e for e in receipt["entries"]
               if e["status"] == "ambiguous_retained"]
        assert len(amb) == 1
        assert reopened.reconcile_ambiguous(
            amb[0]["reservation_id"], 0.001, note="wp04 invoice reconciliation")

        # Reconciled: the fresh authorized attempt now fits and dispatches.
        with billing.use_ledger(reopened, cfg):
            client2 = LLMClient(cfg)
            client2.echo_stream = False
            assert client2.chat([{"role": "user", "content": "hi"}], 200,
                                stream=False) == "after reconcile ok"
        assert len(srv.requests) == 3
        final = reopened.snapshot()
        assert final["ambiguous_liability_usd"] == 0.0
        assert abs(final["spent_usd"] - (ACTUAL_SMALL + 0.001 + ACTUAL_SMALL)) < 1e-9


# ------------------------------------------------------------------ 2. Boundary gates


def test_pre_connect_refusal_still_retries_under_billing_boundary(
    tmp_path, monkeypatch
):
    """A failure that provably predates acceptance (connection refused) keeps
    the stale-session retry even under the boundary -- and both wire
    dispatches are durably counted on the settled entry."""
    calls: list[str] = []
    cfg = _hosted_cfg(
        "http://127.0.0.1:9/v1", price_in=10.0, price_out=30.0, tmp_path=tmp_path,
    )
    ledger = billing.create_task_ledger(
        "wp04-preconnect", max_cost_usd=0.5, strict=True, workspace_root=tmp_path,
    )
    client = LLMClient(cfg)
    client.echo_stream = False
    client._session = _RefusingSession(calls)
    client._session_used = True
    monkeypatch.setattr(requests, "Session", lambda: _OkSession(calls))
    with billing.use_ledger(ledger, cfg):
        assert client.chat([{"role": "user", "content": "hi"}], 50,
                           stream=False) == "replayed ok"
    assert calls == ["refused", "ok"]
    receipt = ledger.export_receipt()
    assert receipt["totals"]["settled_attempts"] == 1
    assert receipt["totals"]["ambiguous_attempts"] == 0
    settled = [e for e in receipt["entries"] if e["status"] == "settled"]
    assert len(settled) == 1
    # Both dispatches counted: the refused one was provably never accepted,
    # so the replay hides no liability.
    assert settled[0]["wire_posts"] == 2
    assert abs(receipt["totals"]["metered_api_usd"] - ACTUAL_SMALL) < 1e-9


def test_dead_server_under_billing_boundary_releases_unbilled_after_retry(
    tmp_path, monkeypatch
):
    """A genuinely dead server still fails the call once the provably-unaccepted
    retry also fails, releasing the reservation at $0 with both dispatches
    durably counted."""
    calls: list[str] = []
    cfg = _hosted_cfg(
        "http://127.0.0.1:9/v1", price_in=10.0, price_out=30.0, tmp_path=tmp_path,
    )
    ledger = billing.create_task_ledger(
        "wp04-dead-server", max_cost_usd=0.5, strict=True,
        workspace_root=tmp_path,
    )
    client = LLMClient(cfg)
    client.echo_stream = False
    client._session = _RefusingSession(calls)
    client._session_used = True
    monkeypatch.setattr(requests, "Session", lambda: _RefusingSession(calls))
    with billing.use_ledger(ledger, cfg):
        with pytest.raises(LLMError):
            client.chat([{"role": "user", "content": "hi"}], 50, stream=False)
    assert calls == ["refused", "refused"]
    receipt = ledger.export_receipt()
    assert receipt["totals"]["released_unbilled_attempts"] == 1
    assert receipt["totals"]["ambiguous_attempts"] == 0
    assert receipt["totals"]["settled_attempts"] == 0
    released = [e for e in receipt["entries"]
                if e["status"] == "released_unbilled"]
    assert len(released) == 1
    assert released[0]["actual_usd"] == 0.0
    assert released[0]["retained_liability_usd"] == 0.0
    assert released[0]["wire_posts"] == 2


def test_strict_run_budget_boundary_also_prohibits_hidden_replay(tmp_path):
    """The replay prohibition covers a strict RunBudget boundary even with no
    durable ledger bound."""
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"provider": "openai", "text": "first ok", "usage": dict(USAGE_SMALL)},
            {"provider": "openai", "tcp_drop": True},
        )
        cfg = _hosted_cfg(
            srv.openai_base_url, price_in=10.0, price_out=30.0, tmp_path=tmp_path,
        )
        rb = RunBudget(max_cost_usd=1.0)
        set_run_budget(rb, cfg)
        client = LLMClient(cfg)
        client.echo_stream = False
        assert client.chat([{"role": "user", "content": "hi"}], 50,
                           stream=False) == "first ok"
        with pytest.raises(LLMError):
            client.chat([{"role": "user", "content": "hi"}], 200, stream=False)
        # No hidden replay beneath the RunBudget boundary either, and the
        # retained reservation keeps holding its upper bound.
        assert len(srv.requests) == 2
        assert rb.snapshot()["reserved_usd"] > 0.0


def test_advisory_ledger_also_prohibits_hidden_replay(tmp_path):
    """The billing boundary exists in advisory mode too: a potentially
    accepted POST is never hidden-replayed, and the ambiguity is recorded."""
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"provider": "openai", "text": "first ok", "usage": dict(USAGE_SMALL)},
            {"provider": "openai", "tcp_drop": True},
        )
        cfg = _hosted_cfg(
            srv.openai_base_url, price_in=10.0, price_out=30.0, tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger("wp04-advisory", workspace_root=tmp_path)
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            assert client.chat([{"role": "user", "content": "hi"}], 50,
                               stream=False) == "first ok"
            with pytest.raises(LLMError):
                client.chat([{"role": "user", "content": "hi"}], 200,
                            stream=False)
        assert len(srv.requests) == 2
        snap = ledger.snapshot()
        assert snap["ambiguous_liability_usd"] > 0.0
        assert snap["spent_usd"] > 0.0


# ------------------------------------------------------------------ 3. Audit invariant


def test_wire_dispatch_counter_maps_one_to_one_with_ledger_entries(tmp_path):
    """Clean sequential attempts on one client: every wire POST is counted on
    exactly one settled entry (dispatches == entries, no hidden replay)."""
    with LoopbackMultiProviderServer() as srv:
        srv.enqueue(
            {"provider": "openai", "text": "a", "usage": dict(USAGE_SMALL)},
            {"provider": "openai", "text": "b", "usage": dict(USAGE_SMALL)},
            {"provider": "openai", "text": "c", "usage": dict(USAGE_SMALL)},
        )
        cfg = _hosted_cfg(
            srv.openai_base_url, price_in=10.0, price_out=30.0, tmp_path=tmp_path,
        )
        ledger = billing.create_task_ledger(
            "wp04-counter", max_cost_usd=0.5, strict=True, workspace_root=tmp_path,
        )
        with billing.use_ledger(ledger, cfg):
            client = LLMClient(cfg)
            client.echo_stream = False
            for expected in ("a", "b", "c"):
                assert client.chat([{"role": "user", "content": "hi"}], 50,
                                   stream=False) == expected
        assert len(srv.requests) == 3
        receipt = ledger.export_receipt()
        totals = receipt["totals"]
        assert totals["settled_attempts"] == 3
        assert totals["wire_posts"] == 3 == len(srv.requests)
        settled = [e for e in receipt["entries"] if e["status"] == "settled"]
        assert all(e.get("wire_posts") == 1 for e in settled)
        snap = ledger.snapshot()
        assert snap["reserved_usd"] == 0.0
        assert snap["ambiguous_liability_usd"] == 0.0
        assert abs(snap["committed_usd"] - snap["spent_usd"]) < 1e-12


def test_record_wire_post_counts_dispatches_on_active_reservation(tmp_path):
    """Unit-level contract of the durable audit counter: increments only the
    active reservation, copies onto the settled entry, no-op when unknown."""
    ledger_path = tmp_path / ".pedacito" / "billing" / "wp04_wire.json"
    ledger = billing.BillingLedger(
        ledger_path, root_task_id="wp04-wire", max_cost_usd=1.0, strict=True,
    )
    quote = billing.quote_attempt(
        _hosted_cfg("http://127.0.0.1:1/v1", price_in=10.0, price_out=30.0,
                    tmp_path=tmp_path),
        payload={"model": "gpt-mock",
                 "messages": [{"role": "user", "content": "hi"}],
                 "max_tokens": 100},
        max_tokens=100,
    )
    res_id = ledger.reserve(quote)
    assert ledger.record_wire_post(res_id) == 1
    assert ledger.record_wire_post(res_id) == 2
    assert ledger.record_wire_post("res_unknown") == 0
    cost = billing.compute_actual_cost(quote, dict(USAGE_SMALL))
    entry = ledger.settle(res_id, cost)
    assert entry["wire_posts"] == 2
    receipt = ledger.export_receipt()
    assert receipt["totals"]["wire_posts"] == 2