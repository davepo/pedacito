"""Offline adversarial regressions for the Repair 2 certification findings."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest
import requests

from pedacito import cost_router, model_policy as mp, roles, subagent
from pedacito.gui import settings_api
from pedacito.gui.routes import settings
from pedacito.llm import LLMClient
from pedacito.llm.errors import LLMError
from test_wp9618_repair2 import (
    HOSTED, LOCAL, OTHER, _Resp, _body, _hosted_only_cfg, _multi_cfg,
)


def _chat(client, text="hi", limit=50):
    return client.chat([{"role": "user", "content": text}], limit, stream=False)


def _capture(monkeypatch, client):
    sent = []

    def post(url, headers, json, **kwargs):
        sent.append((url, dict(headers), json))
        return _Resp(_body())

    monkeypatch.setattr(client._session, "post", post)
    return sent


def _custom(tmp_path, target):
    return _multi_cfg(tmp_path, model_policy_mode="custom", model_policy_rules=[
        {"when": {"min_input_tokens": 500}, "profile": target}])


def _gui(monkeypatch, cfg, worker, **changes):
    monkeypatch.setattr(settings.STATE, "cfg", cfg)
    monkeypatch.setattr(settings.STATE, "client", worker)
    monkeypatch.setattr(settings_api, "apply_changes", lambda *a, **kw: {})
    status, result = settings._settings_policy_post(None, changes)
    assert status == 200 and result["ok"]


def test_paused_local_guard_cannot_be_retargeted_by_hosted_request(tmp_path, monkeypatch):
    client = LLMClient(_custom(tmp_path, "local"))
    sent = _capture(monkeypatch, client)
    guard = client._apply_outbound_guard
    pause = Barrier(2, timeout=5)

    def paused(payload):
        checked = guard(payload)
        if "private" in str(payload):
            assert client.cfg.base_url == LOCAL
            pause.wait()
            pause.wait()
        return checked

    monkeypatch.setattr(client, "_apply_outbound_guard", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        large = pool.submit(_chat, client, "private " * 1200)
        pause.wait()
        try:
            assert _chat(client) == "ok"
            assert len(sent) == 1
            assert sent[0][0] == HOSTED + "/chat/completions"
            assert sent[0][1]["Authorization"] == "Bearer SECRET-ACME-KEY"
            assert "private" not in str(sent[0][2])
        finally:
            pause.wait()
        assert large.result(timeout=5) == "ok"
    assert len(sent) == 2
    url, headers, payload = sent[1]
    assert url == LOCAL + "/chat/completions"
    assert "Authorization" not in headers
    assert payload["model"] == "local-7b" and "private" in str(payload)


def test_missing_target_key_never_falls_back(tmp_path, monkeypatch):
    monkeypatch.delenv("WP9618_OTHER_KEY", raising=False)
    client = LLMClient(_custom(tmp_path, "other"))
    sent = _capture(monkeypatch, client)
    with pytest.raises(LLMError, match="WP9618_OTHER_KEY"):
        _chat(client, "private " * 1200)
    assert sent == []


def test_compaction_failure_never_skips_local_rule(tmp_path, monkeypatch):
    client = LLMClient(_custom(tmp_path, "local"))
    sent = _capture(monkeypatch, client)

    def fail(*args):
        raise RuntimeError("compaction failed")

    monkeypatch.setattr(client.context_manager, "maybe_context_cliff_compact", fail)
    with pytest.raises(RuntimeError, match="compaction failed"):
        _chat(client, "private " * 1200)
    assert sent == []


@pytest.mark.parametrize("changes", [{"hybrid_consent": "false"},
                                     {"hybrid_consent_revoked": True}])
def test_gui_with_held_clients_cannot_override_consent(tmp_path, monkeypatch, changes):
    cfg = _multi_cfg(tmp_path, scout_profile="other")
    monkeypatch.setenv("WP9618_OTHER_KEY", "KEY2")
    monkeypatch.setattr(LLMClient, "check", lambda *a, **kw: True)
    monkeypatch.setattr(LLMClient, "warmup", lambda *a, **kw: True)
    worker = LLMClient(cfg)
    specialist = roles.switch_specialist_client(cfg, worker, "other")
    scout = roles.scout_client(cfg, worker)
    assert worker is not specialist and worker is not scout
    _gui(monkeypatch, cfg, worker, model_policy_mode="hybrid",
         hybrid_consent=True, model_policy_override="acme")
    active = mp.resolve_cfg_route(cfg).decision
    assert active.allowed and active.needs_consent and active.preview_required
    _gui(monkeypatch, cfg, worker, **changes)
    denied = mp.resolve_cfg_route(cfg).decision
    assert not denied.allowed and denied.needs_consent
    for client in (worker, specialist, scout):
        sent = _capture(monkeypatch, client)
        with pytest.raises(mp.ModelPolicyError):
            _chat(client)
        assert not sent


@pytest.mark.parametrize("kwargs", [
    {"local_only": True}, {"offline": True}, {"max_cost": 0.000001},
    {"hybrid_consent_provider": "wrong"},
])
def test_hosted_override_preserves_constraints(tmp_path, kwargs):
    cfg = _multi_cfg(tmp_path, model_policy_mode="hybrid", hybrid_consent=True,
                     model_policy_override="acme", **kwargs)
    assert not mp.resolve_cfg_route(cfg, expected_output_tokens=50).decision.allowed


@pytest.mark.parametrize("transport", [None, "anthropic", "gemini", "openai_responses"])
def test_pooled_replay_rechecks_consent(tmp_path, monkeypatch, transport):
    from pedacito.llm.transports import openai_compat

    cfg = _hosted_only_cfg(tmp_path, model_policy_mode="hybrid", hybrid_consent=True)
    client = LLMClient(cfg)
    sent = []

    def post(url, **kwargs):
        sent.append(url)
        if len(sent) == 1:
            return _Resp(_body())
        cfg.hybrid_consent_revoked = True
        raise requests.exceptions.ConnectTimeout("stale connection")

    monkeypatch.setattr(client, "_http_post", post)
    assert _chat(client) == "ok"
    assert client._session_used
    monkeypatch.setattr(openai_compat, "_native_transport", lambda cfg: transport)
    with pytest.raises(mp.ModelPolicyError):
        _chat(client)
    assert len(sent) == 2


def test_pooled_replay_unchanged_route_still_recovers(tmp_path, monkeypatch):
    cfg = _hosted_only_cfg(tmp_path, model_policy_mode="hybrid", hybrid_consent=True)
    client = LLMClient(cfg)
    sent = []

    def post(url, headers, json, **kwargs):
        sent.append((url, headers, json))
        if len(sent) == 2:
            raise requests.exceptions.ConnectTimeout("stale connection")
        return _Resp(_body())

    monkeypatch.setattr(client, "_http_post", post)
    assert _chat(client) == _chat(client) == "ok"
    assert len(sent) == 3 and sent[1] == sent[2]


def test_pooled_replay_refuses_changed_key_then_fresh_request_rotates(tmp_path, monkeypatch):
    monkeypatch.setenv("WP9618_OTHER_KEY", "KEY2")
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model", model_policy_pin="other")
    client = LLMClient(cfg)
    sent = []

    def post(url, headers, **kwargs):
        sent.append(headers["Authorization"])
        if len(sent) == 2:
            monkeypatch.setenv("WP9618_OTHER_KEY", "KEY3")
            raise requests.exceptions.ConnectTimeout("stale connection")
        return _Resp(_body())

    monkeypatch.setattr(client, "_http_post", post)
    assert _chat(client) == "ok"
    with pytest.raises(mp.ModelPolicyError, match="credentials"):
        _chat(client)
    assert sent == ["Bearer KEY2", "Bearer KEY2"]
    assert _chat(client) == "ok"
    assert sent[-1] == "Bearer KEY3"


def test_disable_policy_retained_role_and_legacy_configs_clear_credentials(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model", model_policy_pin="acme")
    worker = LLMClient(cfg)
    held = LLMClient(roles.derive_config(cfg, "local"))
    assert held.cfg.base_url == HOSTED
    _gui(monkeypatch, cfg, worker, model_policy_mode="")
    sent = _capture(monkeypatch, held)
    assert _chat(held) == "ok"
    assert sent[0][0] == LOCAL + "/chat/completions"
    assert sent[0][2]["model"] == "local-7b"
    assert "Authorization" not in sent[0][1]
    for target in (roles.derive_config(cfg, "local"),
                   roles.resolve_model_config(cfg, "local", "local-7b"),
                   roles.resolve_model_config(cfg, LOCAL, "local-7b")):
        assert not target.api_key and not target.api_key_env and not target.api_key_keyring
    del cfg.profiles["local"]
    with pytest.raises(mp.ModelPolicyError, match="unknown role profile"):
        _chat(held)
    assert len(sent) == 1


def test_fixed_route_uses_rotated_key(tmp_path, monkeypatch):
    monkeypatch.setenv("WP9618_OTHER_KEY", "KEY2")
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model", model_policy_pin="other")
    client = LLMClient(cfg)
    sent = _capture(monkeypatch, client)
    assert _chat(client) == "ok"
    monkeypatch.setenv("WP9618_OTHER_KEY", "KEY3")
    assert _chat(client) == "ok"
    assert [s[1]["Authorization"] for s in sent] == ["Bearer KEY2", "Bearer KEY3"]
    assert all(s[0].startswith(OTHER) for s in sent)


def test_output_request_exceeding_cap_is_denied(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model", model_policy_pin="acme",
                     max_tokens_answer=50, max_cost=0.001)
    decision = mp.resolve_cfg_route(cfg, expected_output_tokens=2000).decision
    assert not decision.allowed and "spend_cap" in decision.reasons
    with pytest.raises(mp.ModelPolicyError, match="spend_cap"):
        cost_router.select_cost_route(cfg, expected_output_tokens=2000)
    client = LLMClient(cfg)
    sent = _capture(monkeypatch, client)
    with pytest.raises(mp.ModelPolicyError, match="spend_cap"):
        _chat(client, limit=2000)
    assert sent == []


@pytest.mark.parametrize("change", ["invalidate", "price_version", "model_version"])
def test_materialized_card_prices_revalidated_before_ranking_and_cap(tmp_path, change):
    cfg = _hosted_only_cfg(tmp_path)
    store = cfg._model_policy_store
    for model, price, score in [("hosted-1", 0.01, 0.99), ("fresh", 2, 0.8)]:
        store.apply_documented(HOSTED, model, "catalog", {
            "price_input_per_mtok": price, "price_output_per_mtok": price,
            "completion_rate": score}, price_version="p1", model_version="m1")
    cheap, _ = mp.route_for_profile(cfg, "h", cfg.profiles["h"], store=store)
    fresh, _ = mp.route_for_profile(cfg, "fresh", {"model": "fresh", "base_url": HOSTED},
                                    store=store)
    assert cheap.price_known
    card = store.card_for(HOSTED, "hosted-1")
    if change == "invalidate":
        card.invalidate("withdrawn")
    else:
        setattr(card, change, "v2")
    for mode in ("economy", "performance", "balanced"):
        dec = mp.resolve_route(mode, routes=[cheap, fresh], store=store)
        assert dec.route == fresh and any("price unknown" in u for u in dec.uncertainty)
    for mode, kwargs in [("economy", {}), ("fixed_model", {"pinned": mp.FixedModelPin(cheap)}),
                         ("economy", {"override_route": cheap})]:
        dec = mp.resolve_route(mode, routes=[cheap], store=store, expected_output_tokens=100,
                               constraints=mp.PolicyConstraints(spend_cap_usd=0.01), **kwargs)
        assert not dec.allowed and "price_unknown_under_cap" in dec.reasons


def test_unknown_explicit_child_never_keeps_hosted_parent(tmp_path):
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model", model_policy_pin="local")
    ctx = SimpleNamespace(cfg=cfg, client=None, root=tmp_path)
    spec = subagent.SubagentSpec(role="general", brief="inspect", profile="missing")
    with pytest.raises(mp.ModelPolicyError, match="unknown subagent profile"):
        subagent._spec_target(ctx, spec)
    with pytest.raises(mp.ModelPolicyError, match="unknown subagent profile"):
        subagent._child_context(ctx, replace(spec, role="verifier"))


def test_unavailable_override_with_duplicate_key_is_refused():
    route = mp.Route(provider="acme", endpoint=HOSTED, model="x")
    decision = mp.resolve_route("hybrid", routes=[route],
                                override_route=replace(route, available=False),
                                consent=mp.HybridConsent(granted=True))
    assert not decision.allowed and "route_unavailable" in decision.reasons
