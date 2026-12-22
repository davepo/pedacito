"""R05 regression: consumer-bound usage lineage must not break cutover commit.

The active chain binds durable WP-9619 lineage onto the ledger before a
WP-9621 cutover reservation is committed.  ``commit_attempt`` reserves with
``routing_check``/``routing_update`` under the ledger lock; the lineage wrapper
must forward those callbacks instead of raising TypeError before dispatch.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import billing, session_ctx  # noqa: E402
from pedacito import session_cutover as sc  # noqa: E402
from pedacito.config import Config  # noqa: E402


def _cfg() -> Config:
    cfg = Config()
    cfg.log_sessions = False
    cfg.log_events = False
    cfg.circuit_breaker = False
    cfg.active_profile = "astra"
    cfg.tier = "hosted"
    cfg.active_tier = "hosted"
    cfg.provider = "openai"
    cfg.model = "astra-model"
    cfg.base_url = "http://127.0.0.1:1/v1"
    cfg.api_key = "sk-astra-loopback-000000000000"
    cfg.price_input_per_mtok = 1.0
    cfg.price_output_per_mtok = 0.0
    cfg.price_cached_per_mtok = 0.0
    cfg.price_cache_write_per_mtok = 0.0
    cfg.context_tokens = 400000
    for key in ("price_input_per_mtok", "price_output_per_mtok",
                "price_cached_per_mtok", "price_cache_write_per_mtok"):
        cfg.sources[key] = "test explicit"
    cfg.profiles = {
        "astra": {
            "base_url": cfg.base_url,
            "provider": "openai",
            "model": "astra-model",
            "tier": "hosted",
            "api_key": "sk-astra-loopback-000000000000",
            "price_input_per_mtok": 1.0,
            "price_output_per_mtok": 0.0,
            "price_cached_per_mtok": 0.0,
            "price_cache_write_per_mtok": 0.0,
            "context_tokens": 400000,
        },
    }
    return cfg


def test_bound_lineage_ledger_forwards_cutover_routing_callbacks(tmp_path):
    cfg = _cfg()
    ledger = billing.create_task_ledger(
        "task_r05_chain", max_cost_usd=0.0, strict=False,
        ledger_path=tmp_path / "r05_chain.json", project_id="proj_r05")
    policy = {
        "schema": sc.POLICY_SCHEMA,
        "revision": 0,
        "enabled": True,
        "initial_route": "astra",
        "rules": [],
    }
    sc.save_policy(ledger, cfg, policy, expected_revision=0, owner=True)

    session_ctx.bind_usage_ledger(
        cfg, ledger,
        root_task_id="task_r05_chain",
        session_id="ses_r05_chain",
        campaign_id="camp_r05",
        actor="chain-worker",
        role="worker",
    )

    payload = {
        "model": "astra-model",
        "messages": [{"role": "user", "content": "chain dispatch"}],
    }
    digest = sc.payload_digest(payload)
    quote = billing.quote_attempt(
        cfg,
        payload=payload,
        max_tokens=10,
        wire_model="astra-model",
        endpoint=cfg.base_url + "/chat/completions",
    )
    prepared = sc.prepare_attempt(
        ledger, cfg, quote,
        payload_digest_value=digest,
        payload=payload,
    )
    assert prepared["status"] == "ready"

    committed = sc.commit_attempt(
        ledger, cfg, quote, prepared,
        payload_digest_value=digest,
        payload=payload,
    )

    assert committed["permit_id"]
    assert committed["reservation_id"]
    with ledger._locked_state(mutate=False) as state:
        active = state.get("active_reservations") or {}
        # One authorized local reservation: no duplicate hold from retries.
        assert len(active) == 1
        reservation = active[committed["reservation_id"]]
        assert reservation["cutover"]["permit_id"] == committed["permit_id"]
        stored = reservation["quote"]
        # WP-9619 lineage is still enriched before the billing reserve.
        assert stored["root_task_id"] == "task_r05_chain"
        assert stored["session_id"] == "ses_r05_chain"
        assert stored["campaign_id"] == "camp_r05"
        assert stored["actor"] == "chain-worker"
        assert stored["role"] == "worker"
        routing = state["routing"]
        assert routing["permits"][committed["permit_id"]]["state"] == "issued"
        assert routing["last_decision"]["reservation_id"] == \
            committed["reservation_id"]
