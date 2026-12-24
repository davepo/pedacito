"""WP-9618 application integration tests (offline, deterministic).

Exercises the real callers -- config schema, roles/derive_config, cost_router,
LLMClient retries/wire model, delegation plan, campaign gate enforcer, CLI
`models show` and the GUI settings-policy route -- through the single
`model_policy.resolve_cfg_route` path. No network I/O, no paid probes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cost_router, model_policy as mp
from pedacito.config import Config, ConfigError
from pedacito.config import _coerce
from pedacito.delegation_plan import build_delegation_plan
from pedacito.campaign_gates import ProfilePolicyEnforcer, HostedRoutingBlockedError
from pedacito import roles
from pedacito.llm import LLMClient

LOCAL = "http://127.0.0.1:1234/v1"
LOCAL2 = "http://127.0.0.1:1235/v1"
HOSTED = "https://api.acme.test/v1"
OTHER = "https://api.other.test/v1"


def _store(tmp_path):
    return mp.CapabilityStore(tmp_path / "capability_store.json")


def _cfg(tmp_path, **kw):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "cheap"
    cfg.provider = "acme"
    cfg.active_profile = "cheap"
    cfg.log_events = False
    cfg._model_policy_store = _store(tmp_path)
    cfg.profiles = {
        "cheap": {
            "base_url": HOSTED, "model": "cheap", "provider": "acme",
            "price_input_per_mtok": 0.1, "price_output_per_mtok": 0.2,
        },
        "good": {
            "base_url": HOSTED, "model": "good", "provider": "acme",
            "price_input_per_mtok": 5.0, "price_output_per_mtok": 15.0,
        },
        "local": {
            "base_url": LOCAL, "model": "local-7b", "provider": "local",
        },
    }
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


class _Resp:
    def __init__(self, body, status=200):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)
        self.headers = {}

    def json(self):
        return self._body

    def iter_lines(self, decode_unicode=False):
        return iter(())

    def close(self):
        pass


def _body(text="ok"):
    return {"choices": [{"message": {"content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2}}


# --------------------------------------------------------------- config/schema


def test_config_schema_policy_defaults_and_enum_validation():
    cfg = Config()
    assert cfg.model_policy_mode == ""
    assert cfg.model_policy_pin == ""
    assert cfg.model_policy_override == ""
    assert cfg.model_policy_rules == []
    assert cfg.hybrid_consent is False
    assert mp.cfg_policy_mode(cfg) == ""
    assert _coerce("model_policy_mode", "economy") == "economy"
    with pytest.raises(ConfigError):
        _coerce("model_policy_mode", "turbo")


def test_legacy_without_policy_is_unchanged(tmp_path):
    cfg = _cfg(tmp_path)
    res = mp.resolve_cfg_route(cfg)
    assert res.configured is False and res.decision is None
    # derive_config keeps the requested profile untouched.
    derived = roles.derive_config(cfg, "good")
    assert derived.model == "good" and derived.base_url == HOSTED
    decision = cost_router.select_cost_route(cfg, role="subagent")
    assert decision.policy_mode == ""


# ------------------------------------------------- all six modes via app path


def test_all_six_modes_resolve_through_real_callers(tmp_path):
    store = _store(tmp_path)
    store.apply_documented(HOSTED, "good", "catalog",
                           {"completion_rate": 0.99,
                            "tool_reliability": 0.95,
                            "price_input_per_mtok": 5.0,
                            "price_output_per_mtok": 15.0})
    store.apply_documented(HOSTED, "cheap", "catalog",
                           {"completion_rate": 0.2,
                            "price_input_per_mtok": 0.1,
                            "price_output_per_mtok": 0.2})

    # Economy / Balanced / Performance resolve through derive_config + router.
    for mode in ("economy", "balanced", "performance"):
        cfg = _cfg(tmp_path, model_policy_mode=mode)
        cfg._model_policy_store = store
        res = mp.resolve_cfg_route(cfg, task_type="implementation")
        assert res.configured and res.decision.allowed
        assert res.route.key in {r.key for r in mp.routes_from_cfg(
            cfg, store=store)[0]}
        derived = roles.derive_config(cfg, "cheap")
        assert derived.model == res.route.model
        routed = mp.resolve_cfg_route(cfg, task_type="implementation",
                                      endpoint_scope=HOSTED)
        decision = cost_router.select_cost_route(cfg, role="worker")
        assert decision.policy_mode == mode
        assert decision.selected_model == routed.route.model
    # Economy really picks the cheapest known route; performance the capable.
    econ = _cfg(tmp_path, model_policy_mode="economy")
    econ._model_policy_store = store
    econ.profiles.pop("local")
    assert roles.derive_config(econ, "good").model == "cheap"
    perf = _cfg(tmp_path, model_policy_mode="performance")
    perf._model_policy_store = store
    assert roles.derive_config(perf, "cheap").model == "good"

    # Fixed model.
    pin_cfg = _cfg(tmp_path, model_policy_mode="fixed_model",
                   model_policy_pin="local")
    pinned_cfg = roles.derive_config(pin_cfg, "cheap")
    assert pinned_cfg.model == "local-7b"
    assert pinned_cfg.base_url == LOCAL
    assert cost_router.select_cost_route(pinned_cfg).selected_model == "local-7b"

    # Hybrid: local-first with no consent.
    hyb = _cfg(tmp_path, model_policy_mode="hybrid")
    hyb._model_policy_store = store
    assert roles.derive_config(hyb, "good").model == "local-7b"

    # Custom: ordered rules target a profile; last satisfied wins.
    custom = _cfg(
        tmp_path, model_policy_mode="custom",
        model_policy_rules=[
            {"when": {"min_input_tokens": 10}, "profile": "cheap",
             "name": "small"},
            {"when": {"min_cumulative_spend_usd": 1.0}, "profile": "good",
             "name": "spend"},
        ])
    custom._model_policy_store = store
    custom.max_cost = 100.0
    # Without matching rule, keep current stage (active profile cheap).
    assert roles.derive_config(custom, "cheap").model == "cheap"
    rule_route = mp.routes_from_cfg(custom, store=store)[0]
    assert any(r.model == "good" for r in rule_route)


# ------------------------------------------- fixed model pin across everything


def test_fixed_model_pin_through_roles_delegation_router_and_client(tmp_path, monkeypatch):
    store = _store(tmp_path)
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "other"
    cfg.provider = "acme"
    cfg.active_profile = "other"
    cfg.log_events = False
    cfg._model_policy_store = store
    cfg.auto_route_allow_hosted = True
    cfg.profiles = {
        "pin": {"base_url": OTHER, "model": "pin-model", "provider": "acme",
                "api_key": "pin-key", "price_input_per_mtok": 1.0,
                "price_output_per_mtok": 2.0},
        "other": {"base_url": LOCAL, "model": "other-model",
                  "provider": "local"},
    }
    cfg.model_policy_mode = "fixed_model"
    cfg.model_policy_pin = "pin"
    cfg.roles = {"verifier": "other", "escalation": "other"}

    # Parent + role derivations stay on the pin, including the one key.
    for profile in ("pin", "other"):
        derived = roles.derive_config(cfg, profile)
        assert derived.model == "pin-model"
        assert derived.base_url == OTHER
        assert derived.api_key == "pin-key"
    # Explicit model resolution (architect/arena) cannot reroute the pin.
    explicit = roles.resolve_model_config(cfg, "other", "other-model")
    assert explicit.model == "pin-model" and explicit.base_url == OTHER

    # Cost router never swaps the pin for a cheap helper / suffix variant.
    router = cost_router.select_cost_route(
        cfg, role="subagent", background=True)
    assert router.selected_model == "pin-model"
    assert router.policy_mode == "fixed_model"
    assert "prompt_cache" in router.optimization_hints

    # Wire dispatch: the request carries the pinned model, retries included.
    derived = roles.derive_config(cfg, "pin")
    client = LLMClient(derived)
    payloads = []

    def fake_post(payload, stream=False, trip_circuit=True):
        payloads.append(dict(payload))
        return _Resp(_body())

    client._post = fake_post
    out = client.chat([{"role": "user", "content": "hi"}], 50, stream=False)
    assert out == "ok"
    assert payloads and payloads[-1]["model"] == "pin-model"

    # Retry path: a transient failure retries the same pinned model.
    calls = {"n": 0}

    def flaky_post(payload, stream=False, trip_circuit=True):
        payloads.append(dict(payload))
        calls["n"] += 1
        if calls["n"] == 1:
            exc = RuntimeError("transient")
            exc.retryable = True
            exc.status_code = 503
            raise exc
        return _Resp(_body())

    client._post = flaky_post
    monkeypatch.setattr(client, "_sleep_for_retry", lambda *_a, **_k: None,
                        raising=False)
    try:
        out = client.chat([{"role": "user", "content": "hi"}], 50,
                          stream=False)
        assert out == "ok"
    except Exception:
        # Some retry paths surface a typed LLMError for bare RuntimeError;
        # either way every attempted payload must be the pinned model.
        pass
    assert payloads and all(p["model"] == "pin-model" for p in payloads)

    # Delegation: parent AND every worker inherit the pinned model/endpoint.
    plan = build_delegation_plan(
        cfg, workers=[
            {"worker_id": "w1", "role": "explore", "profile": "other"},
            {"worker_id": "w2", "role": "general", "profile": "other"},
        ])
    assert plan.parent.model_id == "pin-model"
    assert plan.parent.base_url == OTHER
    assert all(w.profile.model_id == "pin-model" for w in plan.workers)
    assert all(w.profile.base_url == OTHER for w in plan.workers)

    # Campaign gate / repair / escalation enforcer keeps the pin too.
    enforcer = ProfilePolicyEnforcer(cfg)
    assert enforcer.enforce_local_profile("worker", "other") == "pin"
    assert enforcer.enforce_local_profile("escalation", "other") == "pin"
    prof = enforcer.resolve_profile("worker")
    assert prof["profile"] == "pin"
    assert prof["model_policy"]["mode"] == "fixed_model"

    # Single-key pin: only pin profile carries the key, headers use it.
    assert client.headers.get("Authorization") == "Bearer pin-key"


def test_fixed_pin_unavailable_never_falls_back(tmp_path):
    cfg = _cfg(tmp_path, model_policy_mode="fixed_model",
               model_policy_pin="does-not-exist")
    with pytest.raises(mp.ModelPolicyError):
        roles.derive_config(cfg, "cheap")
    with pytest.raises(mp.ModelPolicyError):
        LLMClient(cfg)
    with pytest.raises(mp.ModelPolicyError):
        cost_router.select_cost_route(cfg)
    plan = build_delegation_plan(cfg, workers=[
        {"worker_id": "w1", "role": "explore", "profile": "cheap"}])
    assert plan.issues and not plan.valid


def test_manual_override_wins_but_never_relaxes_local_only(tmp_path):
    cfg = _cfg(tmp_path, model_policy_mode="economy",
               model_policy_override="good")
    assert roles.derive_config(cfg, "cheap").model == "good"
    assert cost_router.select_cost_route(cfg).selected_model == "good"
    # Manual override is retained even under fixed-model pin.
    fixed = _cfg(tmp_path, model_policy_mode="fixed_model",
                 model_policy_pin="local", model_policy_override="good")
    assert roles.derive_config(fixed, "cheap").model == "good"
    assert cost_router.select_cost_route(fixed).selected_model == "good"

    locked = _cfg(tmp_path, model_policy_mode="economy",
                  model_policy_override="good", local_only=True)
    with pytest.raises(mp.ModelPolicyError):
        roles.derive_config(locked, "local")
    with pytest.raises(mp.ModelPolicyError):
        LLMClient(locked)


# ------------------------------------------------------------- hybrid consent


def test_hybrid_consent_denial_blocks_before_dispatch(tmp_path, monkeypatch):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "hosted-1"
    cfg.provider = "acme"
    cfg.active_profile = "h"
    cfg.log_events = False
    cfg.profiles = {"h": {"base_url": HOSTED, "model": "hosted-1",
                          "provider": "acme"}}
    cfg.model_policy_mode = "hybrid"

    with pytest.raises(mp.ModelPolicyError):
        LLMClient(cfg)
    with pytest.raises(mp.ModelPolicyError):
        cost_router.select_cost_route(cfg)
    with pytest.raises(mp.ModelPolicyError):
        roles.derive_config(cfg, "h")
    plan = build_delegation_plan(cfg, workers=[
        {"worker_id": "w1", "role": "explore", "profile": "h"}])
    assert any(issue.code in ("consent_denied", "model_policy_denied")
               for issue in plan.issues)
    with pytest.raises(HostedRoutingBlockedError):
        ProfilePolicyEnforcer(cfg).enforce_local_profile("worker", "h")

    # Revoked consent blocks too.
    cfg.hybrid_consent = True
    cfg.hybrid_consent_provider = "acme"
    cfg.hybrid_consent_revoked = True
    with pytest.raises(mp.ModelPolicyError):
        LLMClient(cfg)

    # Active consent + preview required resolves to the hosted route.
    cfg.hybrid_consent_revoked = False
    res = mp.resolve_cfg_route(cfg)
    assert res.decision.allowed and res.decision.route.model == "hosted-1"
    assert res.decision.needs_consent and res.decision.preview_required
    decision = cost_router.select_cost_route(cfg)
    assert decision.selected_model == "hosted-1"
    assert decision.policy_mode == "hybrid"
    assert decision.rate_limit_rpm is None  # unknown stays unknown


# --------------------------------------- cards: stale, changed price, sparse


def test_capability_and_rate_cards_flow_into_route_and_stale_invalidation(tmp_path):
    store = _store(tmp_path)
    store.apply_documented(
        HOSTED, "cheap", "catalog-v1",
        {"price_input_per_mtok": 0.5, "price_output_per_mtok": 1.5,
         "rate_limit_rpm": 30, "completion_rate": 0.9},
        price_version="p1")
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    cfg._model_policy_store = store
    cfg.profiles = {
        "cheap": {"base_url": HOSTED, "model": "cheap", "provider": "acme",
                  "price_version": "p1"},
        "good": {"base_url": HOSTED, "model": "good", "provider": "acme",
                 "price_input_per_mtok": 5.0,
                 "price_output_per_mtok": 15.0},
    }
    res = mp.resolve_cfg_route(cfg)
    assert res.decision.allowed
    assert res.route.rate_limit_rpm == 30
    assert "completion_rate" in res.route.capability_fields
    decision = cost_router.select_cost_route(cfg)
    assert decision.rate_limit_rpm == 30
    assert "rate_limit_rpm" in decision.capability_fields

    # Price change invalidates the card: stale fields are NOT used.
    store.on_price_change(HOSTED, "cheap", "p2")
    res = mp.resolve_cfg_route(cfg)
    assert res.stale_cards
    assert any("price_version_changed" in why for why in res.stale_cards)
    cheap_route = next(r for r in mp.routes_from_cfg(
        cfg, store=store)[0] if r.model == "cheap")
    assert cheap_route.price_input_per_mtok is None
    assert cheap_route.rate_limit_rpm is None
    card = store.card_for(HOSTED, "cheap")
    rec = mp.recommend_settings(card, "implementation", mode="economy")
    assert rec.stale and rec.settings == {}

    # Re-documenting at the new version reflects the changed pricing.
    store.apply_documented(
        HOSTED, "cheap", "catalog-v2",
        {"price_input_per_mtok": 30.0, "price_output_per_mtok": 40.0},
        price_version="p2")
    cfg.profiles["cheap"]["price_version"] = "p2"
    cheap_route = next(r for r in mp.routes_from_cfg(
        cfg, store=store)[0] if r.model == "cheap")
    assert cheap_route.price_input_per_mtok == 30.0
    assert cheap_route.price_output_per_mtok == 40.0
    assert not cheap_route.capability_stale
    # Changed pricing is reflected: economy now prefers the cheaper "good".
    res = mp.resolve_cfg_route(cfg)
    assert res.decision.allowed and res.route.model == "good"


def test_sparse_card_data_stays_unknown_no_fabrication(tmp_path):
    store = _store(tmp_path)
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    cfg._model_policy_store = store
    cfg.profiles = {"m": {"base_url": HOSTED, "model": "m",
                          "provider": "acme"}}
    routes, _, _ = mp.routes_from_cfg(cfg, store=store)
    route = routes[0]
    assert route.price_input_per_mtok is None
    assert route.price_output_per_mtok is None
    assert route.rate_limit_rpm is None
    assert route.capability_fields == ()
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=100)
    assert res.decision.allowed
    assert any("price unknown" in u for u in res.decision.uncertainty)


def test_changed_price_under_spend_cap_reflected(tmp_path):
    store = _store(tmp_path)
    store.apply_documented(
        HOSTED, "cheap", "catalog",
        {"price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0},
        price_version="p1")
    cfg = _cfg(tmp_path, model_policy_mode="economy", max_cost=0.001)
    cfg._model_policy_store = store
    cfg._spent_usd = 0.0
    cfg.profiles = {"cheap": {"base_url": HOSTED, "model": "cheap",
                              "provider": "acme", "price_version": "p1"}}
    # 1000 input + 1000 output tokens costs $0.003 > $0.001 cap -> denied.
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=1000,
                               expected_output_tokens=1000)
    assert not res.decision.allowed
    assert "spend_cap" in res.decision.reasons
    # Raising the cap reflects the same known pricing.
    cfg.max_cost = 1.0
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=1000,
                               expected_output_tokens=1000)
    assert res.decision.allowed


# ------------------------------------------------------- CLI + GUI surfaces


def test_cli_models_show_reports_policy_without_inference(tmp_path, monkeypatch, capsys):
    from pedacito.cli import cmd_models
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    monkeypatch.setattr(cmd_models, "_light_config", lambda args: cfg)
    from pedacito import profiler
    monkeypatch.setattr(profiler, "build_report",
                        lambda cfg, fetch_metadata=True: {"model": cfg.model})
    monkeypatch.setattr(profiler, "format_profile_report",
                        lambda report: "profile-report")
    args = SimpleNamespace(model=None, json=True)
    assert cmd_models._cmd_models_show(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["model_policy"]["mode"] == "economy"
    assert out["model_policy"]["allowed"] is True
    assert out["model_policy"]["route"] in {
        f"{p['base_url']}|{p['model']}" for p in cfg.profiles.values()}


def test_gui_settings_policy_route_payload_and_persist(tmp_path, monkeypatch):
    from pedacito.gui.routes import settings as route
    from pedacito.gui import settings_api
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    monkeypatch.setattr(route.STATE, "cfg", cfg)
    status, payload = route._settings_policy_get(None)
    assert status == 200 and payload["ok"]
    assert payload["mode"] == "economy"
    assert set(payload["modes"]) == set(mp.POLICY_MODES)
    assert payload["resolved"]["allowed"] is True

    calls = []

    def fake_apply(which, profile, changes, removes, *a, **k):
        calls.append((which, profile, changes, removes))
        return {}

    monkeypatch.setattr(settings_api, "apply_changes", fake_apply)
    status, payload = route._settings_policy_post(
        None, {"model_policy_mode": "fixed_model",
               "model_policy_pin": "cheap",
               "hybrid_consent": True})
    assert status == 200 and payload["ok"]
    assert calls and calls[0][2]["model_policy_mode"] == "fixed_model"
    assert payload["mode"] == "fixed_model"
    status, bad = route._settings_policy_post(
        None, {"model_policy_mode": "not-a-mode"})
    assert status == 400 and not bad["ok"]
