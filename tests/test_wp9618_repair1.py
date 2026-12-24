"""WP-9618 Repair 1 adversarial regressions (offline, deterministic).

One genuine regression per verified review blocker (3 P0, 5 P1) plus the
bounded non-blocking notes wired in Repair 1. No network I/O, no paid probes,
no self-certification: every assertion reproduces a verified failure from
gates/WP-9618-review1.md and must now hold.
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
from pedacito.campaign_gates import ProfilePolicyEnforcer
from pedacito import roles
from pedacito.llm import LLMClient

LOCAL = "http://127.0.0.1:1234/v1"
LOCAL2 = "http://127.0.0.1:1235/v1"
HOSTED = "https://api.acme.test/v1"
OTHER = "https://api.other.test/v1"
EVIL = "https://unconfigured.evil.test/v1"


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


def _hosted_only_cfg(tmp_path, **kw):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "hosted-1"
    cfg.provider = "acme"
    cfg.active_profile = "h"
    cfg.log_events = False
    cfg._model_policy_store = _store(tmp_path)
    cfg.profiles = {"h": {"base_url": HOSTED, "model": "hosted-1",
                          "provider": "acme"}}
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


# ============================================================================
# Blocker 1 [P0]: denials swallowed before HTTP dispatch + stale clients.
# ============================================================================


def test_spend_cap_denial_blocks_before_any_http_dispatch(tmp_path):
    """A prompt-size spend_cap denial must stop the request BEFORE _post.

    Review repro: the old ``except Exception: cost_decision=None`` in
    ``_chat_once`` swallowed the ModelPolicyError from cost_route and the
    dispatch still called _post once.
    """
    store = _store(tmp_path)
    store.apply_documented(HOSTED, "cheap", "catalog",
                           {"price_input_per_mtok": 1.0,
                            "price_output_per_mtok": 2.0},
                           price_version="p1")
    cfg = _cfg(tmp_path, model_policy_mode="economy", max_cost=0.005)
    cfg._model_policy_store = store
    cfg.max_tokens_answer = 1000
    cfg.profiles = {"cheap": {"base_url": HOSTED, "model": "cheap",
                              "provider": "acme", "price_version": "p1"}}
    # Construction passes: (0 input + 1000 output) * p1 = $0.002 < $0.005.
    client = LLMClient(cfg)
    sent = []

    def fake_post(payload, stream=False, trip_circuit=True):
        sent.append(dict(payload))
        return _Resp(_body())

    client._post = fake_post
    # A large prompt pushes the bounded estimate far over the cap: the denial
    # must surface and NOTHING may be sent.
    big = "word " * 200_000
    with pytest.raises(mp.ModelPolicyError):
        client.chat([{"role": "user", "content": big}], 50, stream=False)
    assert sent == [], "spend_cap denial dispatched anyway"
    # The resolver itself denies on the same prompt-size evidence.
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=200_000,
                               expected_output_tokens=1000)
    assert not res.decision.allowed and "spend_cap" in res.decision.reasons


def test_custom_min_input_tokens_denial_and_spent_wiring(tmp_path):
    """Custom rules see the real prompt size / cumulative spend.

    A rule gated on ``min_input_tokens`` above the prompt must not select its
    target; with no other eligible stage the resolution denies instead of
    silently dispatching. ``spent_usd`` from runtime stats reaches the rule
    context (bounded note: cumulative rules were always seeing 0.0).
    """
    cfg = _cfg(
        tmp_path, model_policy_mode="custom", max_cost=0.001,
        model_policy_rules=[
            {"when": {"min_input_tokens": 1_000_000}, "profile": "good",
             "name": "big-prompts"},
        ])
    cfg.max_tokens_answer = 1000
    # Hosted-only: the current stage (synthesized active route, unknown price)
    # is itself ineligible under the tiny cap -> no fallback stage to keep.
    cfg.profiles = {"good": {"base_url": HOSTED, "model": "good",
                             "provider": "acme",
                             "price_input_per_mtok": 5.0,
                             "price_output_per_mtok": 15.0}}
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=100,
                               expected_output_tokens=1000)
    assert not res.decision.allowed
    assert "no_rule_matched" in res.decision.reasons

    # spent_usd wiring: a cumulative-spend rule only fires with real spend.
    cfg2 = _cfg(
        tmp_path, model_policy_mode="custom", max_cost=100.0,
        model_policy_rules=[
            {"when": {"min_cumulative_spend_usd": 50.0}, "profile": "good",
             "name": "spent-enough"},
        ])
    cfg2.max_tokens_answer = 1000
    res0 = mp.resolve_cfg_route(cfg2, spent_usd=0.0)
    assert res0.decision.allowed and res0.route.model == "cheap"  # keep stage
    res1 = mp.resolve_cfg_route(cfg2, spent_usd=75.0)
    assert res1.decision.allowed and res1.route.model == "good"
    # Router forwards the runtime spend into the policy resolver.
    decision = cost_router.select_cost_route(
        cfg2, role="worker", prompt_tokens=10, spent_usd=75.0)
    assert decision.selected_model == "good"


def test_inplace_policy_update_repoints_client_no_stale_dispatch(tmp_path):
    """A fixed_model pin changed in place must re-point the live client.

    Review repro: the GUI mutated STATE.cfg in place; the existing client kept
    the old hosted endpoint/model. The client must refresh (revision bump OR
    field-signature change) or refuse, never dispatch on the stale route.
    """
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    cfg.profiles.pop("local")   # economy must start on the hosted endpoint
    client = LLMClient(cfg)
    assert client.url.startswith(HOSTED)
    assert client._wire_model == "cheap"

    # In-place pin update exactly as the GUI settings route does it.
    cfg.profiles["local"] = {"base_url": LOCAL, "model": "local-7b",
                             "provider": "local"}
    cfg.model_policy_mode = "fixed_model"
    cfg.model_policy_pin = "local"
    cfg._policy_revision = int(getattr(cfg, "_policy_revision", 0) or 0) + 1
    assert client.refresh_policy() is True
    assert client.cfg.base_url == LOCAL
    assert client._wire_model == "local-7b"
    assert client.url == LOCAL.rstrip("/") + "/chat/completions"

    sent = []

    def fake_post(payload, stream=False, trip_circuit=True):
        sent.append(dict(payload))
        return _Resp(_body())

    client._post = fake_post
    out = client.chat([{"role": "user", "content": "hi"}], 50, stream=False)
    assert out == "ok"
    assert sent and sent[-1]["model"] == "local-7b"
    assert not client.url.startswith(HOSTED)

    # Signature-only change (no revision bump) is detected too, and a policy
    # update that DENIES blocks the next dispatch instead of reusing the
    # stale client route.
    cfg2 = _hosted_only_cfg(tmp_path, model_policy_mode="economy")
    client2 = LLMClient(cfg2)
    assert client2.url.startswith(HOSTED)
    cfg2.model_policy_mode = "hybrid"   # hosted-only would deny without
    with pytest.raises(mp.ModelPolicyError):
        client2.refresh_policy()
    # Refresh refused: the client was NOT silently re-pointed at anything.
    assert client2.url.startswith(HOSTED)


# ============================================================================
# Blocker 2 [P0]: endpoint_scope dropped pinned/overridden/custom/hybrid routes.
# ============================================================================


def test_endpoint_scope_keeps_other_configured_endpoints(tmp_path):
    """cfg.base_url scoping must not drop routes on OTHER configured endpoints."""
    cfg = _cfg(tmp_path)
    cfg.profiles["cloud"] = {
        "base_url": OTHER, "model": "cloud-pro", "provider": "otherco",
        "price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0,
    }
    # fixed_model pin on another configured endpoint resolves (and the
    # ProfilePolicyEnforcer worker resolves through the same route).
    cfg.model_policy_mode = "fixed_model"
    cfg.model_policy_pin = f"{OTHER}|cloud-pro"
    res = mp.resolve_cfg_route(cfg, endpoint_scope=HOSTED)
    assert res.decision.allowed
    assert res.decision.route.endpoint == OTHER
    assert res.decision.route.model == "cloud-pro"
    enforcer = ProfilePolicyEnforcer(cfg)
    prof = enforcer.resolve_profile("worker")
    assert prof["profile"] == "cloud"
    assert prof["model_policy"]["mode"] == "fixed_model"
    assert prof["cost_route"] is not None

    # hybrid local-first from a hosted cfg selects local without consent.
    hyb = _cfg(tmp_path, model_policy_mode="hybrid")
    res = mp.resolve_cfg_route(hyb, endpoint_scope=HOSTED)
    assert res.decision.allowed
    assert res.decision.route.local is True
    assert res.decision.route.endpoint == LOCAL

    # override + custom rules targeting the other endpoint resolve as well.
    ov = _cfg(tmp_path, model_policy_mode="economy",
              model_policy_override=f"{OTHER}|cloud-pro")
    ov.profiles["cloud"] = cfg.profiles["cloud"]
    res = mp.resolve_cfg_route(ov, endpoint_scope=HOSTED)
    assert res.decision.allowed and res.decision.route.endpoint == OTHER

    cu = _cfg(
        tmp_path, model_policy_mode="custom",
        model_policy_rules=[{"when": {"task_type": "review"},
                             "profile": "cloud", "name": "cloud-review"}])
    cu.profiles["cloud"] = cfg.profiles["cloud"]
    res = mp.resolve_cfg_route(cu, endpoint_scope=HOSTED,
                               task_type="review")
    assert res.decision.allowed and res.decision.route.endpoint == OTHER

    # Unconfigured routes stay blocked even with the scope parameter present.
    bad = _cfg(tmp_path, model_policy_mode="fixed_model",
               model_policy_pin=f"{EVIL}|exfil-model",
               auto_route_allow_hosted=False)
    res = mp.resolve_cfg_route(bad, endpoint_scope=HOSTED)
    assert res.decision is not None and not res.decision.allowed
    with pytest.raises(mp.ModelPolicyError):
        roles.derive_config(bad, "cheap")


# ============================================================================
# Blocker 3 [P0]: route_for_profile leaked cfg.active_tier onto local profiles.
# ============================================================================


def test_local_profile_stays_local_despite_hosted_active_tier(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.active_tier = "hosted"
    route, _stale = mp.route_for_profile(cfg, "local", cfg.profiles["local"])
    assert route.local is True, "inherited hosted tier leaked onto loopback"

    # hybrid / economy / local_only must all keep the loopback route usable.
    hyb = _cfg(tmp_path, model_policy_mode="hybrid")
    hyb.active_tier = "hosted"
    res = mp.resolve_cfg_route(hyb)
    assert res.decision.allowed and res.decision.route.local is True

    eco = _cfg(tmp_path, model_policy_mode="economy")
    eco.active_tier = "hosted"
    res = mp.resolve_cfg_route(eco)
    assert res.decision.allowed and res.decision.route.local is True

    lo = _cfg(tmp_path, model_policy_mode="economy", local_only=True)
    lo.active_tier = "hosted"
    res = mp.resolve_cfg_route(lo)
    assert res.decision.allowed and res.decision.route.local is True

    # A genuinely hosted endpoint is still classified hosted under the
    # inherited tier (no reverse leak).
    hosted_route, _ = mp.route_for_profile(
        cfg, "cheap", cfg.profiles["cheap"])
    assert hosted_route.local is False


# ============================================================================
# Blocker 4 [P1]: subagent delegation bypassed policy/hybrid-consent denials.
# ============================================================================


def test_child_plan_item_blocks_on_hybrid_consent_denial(tmp_path):
    from pedacito.tools import execution
    cfg = _hosted_only_cfg(tmp_path, model_policy_mode="hybrid")
    cfg.hybrid_consent = False
    item = {"role": "explore", "content": "do the work"}
    out, err = execution._prepare_child_plan_item(
        0, cfg, None, item, parent_policy=None, root=tmp_path)
    assert out is None
    assert err and "ERROR" in err
    assert "policy" in err.lower() or "consent" in err.lower()


def test_spec_target_blocks_hosted_target_without_consent(tmp_path):
    from pedacito import subagent
    cfg = _hosted_only_cfg(tmp_path, model_policy_mode="hybrid")
    cfg.hybrid_consent = False
    parent_ctx = SimpleNamespace(cfg=cfg, client=None, root=tmp_path,
                                 session_id="ses_repair1", idx=0)
    spec = subagent.SubagentSpec(role="general", brief="work", profile="h",
                                 child_id="c1")
    with pytest.raises(mp.ModelPolicyError):
        subagent._spec_target(parent_ctx, spec)

    # With a local profile present, hybrid resolves local-first: the spec
    # target is local and never silently hosted.
    cfg.profiles["local"] = {"base_url": LOCAL, "model": "local-7b",
                             "provider": "local"}
    target = subagent._spec_target(parent_ctx, spec)
    assert target["is_hosted"] is False
    assert target["base_url"].rstrip("/") == LOCAL.rstrip("/")


# ============================================================================
# Blocker 5 [P1]: stale/invalidated cards fed pricing/ranking + CLI versions.
# ============================================================================


def test_stale_cards_never_price_or_rank(tmp_path):
    store = _store(tmp_path)
    store.apply_documented(
        HOSTED, "cheap", "old-catalog",
        {"price_input_per_mtok": 0.01, "price_output_per_mtok": 0.02,
         "completion_rate": 0.99, "tool_reliability": 0.99},
        price_version="p1")
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    cfg._model_policy_store = store
    cfg.profiles = {
        # price_version mismatch -> the p1 card is stale for this route.
        "cheap": {"base_url": HOSTED, "model": "cheap", "provider": "acme",
                  "price_version": "p9"},
        "good": {"base_url": HOSTED, "model": "good", "provider": "acme",
                 "price_input_per_mtok": 5.0,
                 "price_output_per_mtok": 15.0},
    }
    res = mp.resolve_cfg_route(cfg)
    assert res.decision.allowed
    # The stale 0.01/0.02 card must NOT make "cheap" the cheapest known
    # route; unknown prices stay unknown and "good" (documented) wins.
    assert res.route.model == "good"
    assert any("price unknown" in u for u in res.decision.uncertainty)
    assert any("price_version_changed" in why for why in res.stale_cards)

    # Invalidated cards never win performance ranking either.
    card = store.card_for(HOSTED, "cheap")
    card.invalidate("retracted by vendor")
    perf = _cfg(tmp_path, model_policy_mode="performance")
    perf._model_policy_store = store
    perf.profiles = cfg.profiles
    res = mp.resolve_cfg_route(perf)
    assert res.decision.allowed
    assert res.route.model == "good"
    assert any("capability unknown" in u for u in res.decision.uncertainty)


def test_cli_models_show_reports_stale_version_mismatch(tmp_path, monkeypatch,
                                                        capsys):
    from pedacito.cli import cmd_models
    store = _store(tmp_path)
    store.apply_documented(
        HOSTED, "cheap", "old-catalog",
        {"price_input_per_mtok": 0.5, "price_output_per_mtok": 1.5},
        price_version="p1")
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    cfg._model_policy_store = store
    cfg.profiles = {"cheap": {"base_url": HOSTED, "model": "cheap",
                              "provider": "acme", "price_version": "p9"}}
    monkeypatch.setattr(cmd_models, "_light_config", lambda args: cfg)
    from pedacito import profiler
    monkeypatch.setattr(profiler, "build_report",
                        lambda cfg, fetch_metadata=True: {"model": cfg.model})
    monkeypatch.setattr(profiler, "format_profile_report",
                        lambda report: "profile-report")
    args = SimpleNamespace(model=None, json=True)
    assert cmd_models._cmd_models_show(args) == 0
    out = json.loads(capsys.readouterr().out)
    rec = out["model_policy"]["recommendation"]
    # The route bound price_version p9 vs the card's p1 -> stale, empty.
    assert rec["stale"] is True
    assert rec["settings"] == {}


# ============================================================================
# Blocker 6 [P1]: _find_route synthesized unconfigured routes / blocked valid
# endpoint|model pins.
# ============================================================================


def test_find_route_refuses_unconfigured_allows_configured_keys(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.profiles["cloud"] = {
        "base_url": OTHER, "model": "cloud-pro", "provider": "otherco",
        "price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0,
    }
    routes, profile_for_key, _ = mp.routes_from_cfg(
        cfg, store=cfg._model_policy_store)

    # Arbitrary unconfigured endpoint|model is refused (no phantom route).
    route, _ = mp._find_route(f"{EVIL}|exfil-model", cfg, routes,
                              profile_for_key)
    assert route is None

    # Legitimate configured endpoint|model pins resolve to the real route.
    route, pname = mp._find_route(f"{OTHER}|cloud-pro", cfg, routes,
                                  profile_for_key)
    assert route is not None
    assert route.model == "cloud-pro" and route.endpoint == OTHER
    assert pname == "cloud"

    # End-to-end: pin to the evil endpoint is denied even with
    # auto_route_allow_hosted=False; the configured hosted pin while the
    # active endpoint is local stays available and resolves.
    bad = _cfg(tmp_path, model_policy_mode="fixed_model",
               model_policy_pin=f"{EVIL}|exfil-model",
               auto_route_allow_hosted=False)
    res = mp.resolve_cfg_route(bad)
    assert not res.decision.allowed

    loc = _cfg(tmp_path, model_policy_mode="fixed_model",
               model_policy_pin=f"{OTHER}|cloud-pro",
               auto_route_allow_hosted=False)
    loc.base_url = LOCAL
    loc.model = "local-7b"
    loc.provider = "local"
    loc.active_profile = "local"
    loc.profiles["local"] = {"base_url": LOCAL, "model": "local-7b",
                             "provider": "local"}
    loc.profiles["cloud"] = cfg.profiles["cloud"]
    routes2, _pfk2, _ = mp.routes_from_cfg(loc)
    cloud = next(r for r in routes2 if r.model == "cloud-pro")
    assert cloud.available is True, "configured pin marked unavailable"
    res2 = mp.resolve_cfg_route(loc)
    assert res2.decision.allowed
    assert res2.decision.route.endpoint == OTHER
    assert res2.decision.route.model == "cloud-pro"


# ============================================================================
# Blocker 7 [P1]: apply_route_to_cfg leaked the prior endpoint API key.
# ============================================================================


def test_apply_route_to_cfg_never_leaks_prior_credentials(tmp_path):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "cheap"
    cfg.provider = "acme"
    cfg.api_key = "SECRET-ACME-KEY"
    cfg.api_key_env = "ACME_KEY"
    cfg.active_profile = "cheap"
    cfg.log_events = False
    cfg.profiles = {
        "cheap": {"base_url": HOSTED, "model": "cheap", "provider": "acme"},
        "other": {"base_url": OTHER, "model": "other-model",
                  "provider": "otherco", "api_key_env": "OTHER_KEY"},
        "local": {"base_url": LOCAL, "model": "local-7b",
                  "provider": "local"},
    }
    route, _ = mp.route_for_profile(cfg, "other", cfg.profiles["other"])

    # Profile switch: the ACME key must not ride along to the OTHER endpoint.
    new = mp.apply_route_to_cfg(cfg, route, selected_profile="other")
    assert new.base_url == OTHER
    assert getattr(new, "api_key", "") == ""
    assert getattr(new, "api_key_env", "") == "OTHER_KEY"

    # Local switch: no credentials at all.
    lroute, _ = mp.route_for_profile(cfg, "local", cfg.profiles["local"])
    new2 = mp.apply_route_to_cfg(cfg, lroute, selected_profile="local")
    assert getattr(new2, "api_key", "") == ""
    assert getattr(new2, "api_key_env", "") == ""

    # Endpoint switch without a selected profile also clears the old key.
    new3 = mp.apply_route_to_cfg(cfg, route)
    assert getattr(new3, "api_key", "") == ""

    # resolve_model_config goes through the same apply path.
    cfg.model_policy_mode = "economy"
    cfg.model_policy_override = "other"
    resolved = roles.resolve_model_config(cfg, "otherco", "other-model")
    assert resolved is not None
    assert resolved.base_url == OTHER
    assert getattr(resolved, "api_key", "") == ""
    assert getattr(resolved, "api_key_env", "") == "OTHER_KEY"


# ============================================================================
# Blocker 8 [P1]: GUI POST /api/settings/policy coerced "false"/"0" to True.
# ============================================================================


def test_gui_policy_post_strict_booleans_no_hosted_dispatch(tmp_path,
                                                            monkeypatch):
    from pedacito.gui.routes import settings as route
    from pedacito.gui import settings_api
    cfg = _hosted_only_cfg(tmp_path, model_policy_mode="hybrid")
    monkeypatch.setattr(route.STATE, "cfg", cfg)
    calls = []

    def fake_apply(which, profile, changes, removes, *a, **k):
        calls.append(dict(changes))
        return {}

    monkeypatch.setattr(settings_api, "apply_changes", fake_apply)

    status, payload = route._settings_policy_post(None,
                                                  {"hybrid_consent": "false"})
    assert status == 200 and payload["ok"]
    assert calls[-1]["hybrid_consent"] is False
    assert cfg.hybrid_consent is False
    status, payload = route._settings_policy_post(None, {"hybrid_consent": "0"})
    assert calls[-1]["hybrid_consent"] is False
    status, payload = route._settings_policy_post(
        None, {"hybrid_consent_revoked": 0})
    assert calls[-1]["hybrid_consent_revoked"] is False
    status, payload = route._settings_policy_post(
        None, {"hybrid_consent": "true"})
    assert calls[-1]["hybrid_consent"] is True
    cfg.hybrid_consent = False  # explicit refusal stands
    # Invalid booleans are rejected, not coerced.
    status, bad = route._settings_policy_post(None,
                                              {"hybrid_consent": "maybe"})
    assert status == 400 and not bad["ok"]

    # No hosted dispatch against the explicit false consent.
    res = mp.resolve_cfg_route(cfg)
    assert not res.decision.allowed
    assert "consent_missing" in res.decision.reasons


# ============================================================================
# Bounded notes wired in Repair 1.
# ============================================================================


def test_loader_validates_model_policy_rules_list_of_dicts():
    assert _coerce("model_policy_rules", None) == []
    assert _coerce("model_policy_rules",
                   [{"when": {"min_input_tokens": 1}}]) == [
        {"when": {"min_input_tokens": 1}}]
    with pytest.raises(ConfigError):
        _coerce("model_policy_rules", "not-a-list")
    with pytest.raises(ConfigError):
        _coerce("model_policy_rules", [{"no_when": 1}])
    with pytest.raises(ConfigError):
        _coerce("model_policy_rules", ["string-entry"])


def test_hosted_policy_switch_recomputes_credentials(tmp_path):
    """has_credentials must not keep the local profile's True on a hosted
    policy switch (delegation_plan bounded note)."""
    cfg = Config()
    cfg.base_url = LOCAL
    cfg.model = "local-7b"
    cfg.provider = "local"
    cfg.active_profile = "local"
    cfg.log_events = False
    cfg.auto_route_allow_hosted = True
    cfg.profiles = {
        "local": {"base_url": LOCAL, "model": "local-7b",
                  "provider": "local"},
        "cloud": {"base_url": OTHER, "model": "cloud-pro",
                  "provider": "otherco"},
    }
    cfg.model_policy_mode = "economy"
    cfg.model_policy_override = "cloud"
    plan = build_delegation_plan(cfg, workers=[
        {"worker_id": "w1", "role": "explore", "profile": "cloud"}])
    assert plan.workers
    prof = plan.workers[0].profile
    assert prof.is_hosted is True
    assert prof.has_credentials is False


def test_deadline_constraint_denies_slow_route(tmp_path):
    store = _store(tmp_path)
    store.apply_documented(HOSTED, "slow", "catalog",
                           {"price_input_per_mtok": 1.0,
                            "price_output_per_mtok": 2.0,
                            "latency_p95_s": 60.0},
                           price_version="p1")
    cfg = _cfg(tmp_path, model_policy_mode="economy")
    cfg._model_policy_store = store
    cfg.profiles = {"slow": {"base_url": HOSTED, "model": "slow",
                             "provider": "acme", "price_version": "p1"}}
    cfg.active_profile = "slow"
    cfg.model = "slow"
    res = mp.resolve_cfg_route(cfg, deadline_s=5.0)
    assert not res.decision.allowed
    assert "deadline_too_tight" in res.decision.reasons