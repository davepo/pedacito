"""WP-9618 Repair 2 adversarial regressions (offline, deterministic).

Covers all 5 verified blockers from gates/WP-9618-review2.md (2 P0, 3 P1) plus
the bounded P2 notes:
  1. [P0] Cross-endpoint request-time policy switch rebinding (hosted->other,
          hosted->local, min_cumulative_spend_usd, min_input_tokens, zero
          leaked API key or old endpoint; refresh_policy Anthropic/context/MoE).
  2. [P0] GUI POST /api/settings/policy invalidates ALL cached client snapshots
          (_role_clients, _scout_clients, _specialist_clients) + revision/hash
          validation in scout_client and switch_specialist_client.
  3. [P1] LLMClient._policy_signature covers ALL policy-affecting fields
          (consent, revocation, provider, local_only, offline, max_cost,
          auto_route_allow_hosted, nested model_policy_rules) and propagates to
          derived LLMClient instances before dispatch.
  4. [P1] Subagent empty-profile bypass fixed in _spec_target and
          _prepare_child_plan_item (hosted-only hybrid_consent=False denies
          before spawn; hosted-active + local profile hybrid resolves local
          client/base_cfg).
  5. [P1] Direct resolve_route and _fixed_optimization_hints check
          price_version/model_version mismatch and invalidated cards even when
          Route.capability_stale is not pre-populated.
  P2: LAN hostname + explicit local provider under active_tier="hosted";
      trailing slash endpoint|model pin normalization; genuine _Transient/429
      retry + rate_limit_rpm cadence + mid-retry consent revocation; real
      settings_api TOML roundtrip + expected_revision 409 conflict; empty-mode
      + override consistency.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cost_router, model_policy as mp, roles, subagent
from pedacito.config import Config
from pedacito.llm import LLMClient
from pedacito.llm.errors import _Transient
from pedacito.tools import execution

LOCAL = "http://127.0.0.1:1234/v1"
HOSTED = "https://api.acme.test/v1"
OTHER = "https://api.other.test/v1"
ANTHROPIC = "https://api.anthropic.com/v1"


def _store(tmp_path):
    return mp.CapabilityStore(tmp_path / "capability_store.json")


class _Resp:
    def __init__(self, body, status=200, headers=None):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)
        self.headers = dict(headers or {})

    def json(self):
        return self._body

    def iter_lines(self, decode_unicode=False):
        return iter(())

    def close(self):
        pass


def _body(text="ok"):
    return {
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }


def _multi_cfg(tmp_path, **kw):
    cfg = Config()
    cfg.base_url = HOSTED
    cfg.model = "acme-model"
    cfg.provider = "acme"
    cfg.active_profile = "acme"
    cfg.api_key = "SECRET-ACME-KEY"
    cfg.log_events = False
    cfg._model_policy_store = _store(tmp_path)
    cfg.profiles = {
        "acme": {
            "base_url": HOSTED,
            "model": "acme-model",
            "provider": "acme",
            "api_key": "SECRET-ACME-KEY",
            "price_input_per_mtok": 1.0,
            "price_output_per_mtok": 2.0,
        },
        "other": {
            "base_url": OTHER,
            "model": "other-model",
            "provider": "otherco",
            "api_key_env": "WP9618_OTHER_KEY",
            "price_input_per_mtok": 0.5,
            "price_output_per_mtok": 1.0,
        },
        "local": {
            "base_url": LOCAL,
            "model": "local-7b",
            "provider": "local",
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
    cfg.api_key = "SECRET-ACME-KEY"
    cfg.log_events = False
    cfg._model_policy_store = _store(tmp_path)
    cfg.profiles = {
        "h": {
            "base_url": HOSTED,
            "model": "hosted-1",
            "provider": "acme",
            "api_key": "SECRET-ACME-KEY",
        },
    }
    for key, value in kw.items():
        setattr(cfg, key, value)
    return cfg


# ============================================================================
# Blocker 1 [P0]: cross-endpoint request-time policy switch rebinding
# ============================================================================


def test_cross_endpoint_spend_rule_rebinds_hosted_to_other_no_key_leak(
    tmp_path, monkeypatch
):
    """Custom min_cumulative_spend_usd switching hosted -> other rebinds URL,
    headers/credentials, and wire model; old ACME key never leaks."""
    monkeypatch.setenv("WP9618_OTHER_KEY", "OTHER-SECRET-999")
    cfg = _multi_cfg(
        tmp_path,
        model_policy_mode="custom",
        model_policy_rules=[
            {
                "name": "spend-to-other",
                "when": {"min_cumulative_spend_usd": 0.50},
                "profile": "other",
            },
        ],
    )
    client = LLMClient(cfg)
    dispatches = []

    def fake_session_post(url, headers=None, json=None, **kw):
        dispatches.append({
            "url": url,
            "headers": dict(headers or {}),
            "model": (json or {}).get("model"),
        })
        return _Resp(_body())

    monkeypatch.setattr(client._session, "post", fake_session_post)

    # Below spend threshold: stays on ACME endpoint + ACME key + acme-model.
    out1 = client.chat([{"role": "user", "content": "hello"}], 50, stream=False)
    assert out1 == "ok"
    assert dispatches[-1]["url"] == f"{HOSTED}/chat/completions"
    assert dispatches[-1]["model"] == "acme-model"
    assert dispatches[-1]["headers"].get("Authorization") == "Bearer SECRET-ACME-KEY"

    # Cross spend threshold: MUST rebind to OTHER endpoint + OTHER key + other-model.
    client.stats["cost"] = 0.75
    out2 = client.chat([{"role": "user", "content": "hello again"}], 50, stream=False)
    assert out2 == "ok"
    assert dispatches[-1]["url"] == f"{OTHER}/chat/completions"
    assert dispatches[-1]["model"] == "other-model"
    assert dispatches[-1]["headers"].get("Authorization") == "Bearer OTHER-SECRET-999"
    assert "SECRET-ACME-KEY" not in str(dispatches[-1]["headers"])
    assert HOSTED not in dispatches[-1]["url"]


def test_cross_endpoint_input_tokens_rule_rebinds_hosted_to_local_and_back(
    tmp_path, monkeypatch
):
    """Custom min_input_tokens switching hosted -> local rebinds URL to LOCAL,
    strips hosted Authorization header, flips local/hosted flags, and restores
    baseline route on subsequent small prompt."""
    cfg = _multi_cfg(
        tmp_path,
        model_policy_mode="custom",
        model_policy_rules=[
            {
                "name": "large-to-local",
                "when": {"min_input_tokens": 500},
                "profile": "local",
            },
        ],
    )
    client = LLMClient(cfg)
    dispatches = []

    def fake_session_post(url, headers=None, json=None, **kw):
        dispatches.append({
            "url": url,
            "headers": dict(headers or {}),
            "model": (json or {}).get("model"),
            "hosted_flag": bool(getattr(client.cfg, "_hosted_server", False)),
        })
        return _Resp(_body())

    monkeypatch.setattr(client._session, "post", fake_session_post)

    # Large prompt (>500 tokens): MUST switch to local with NO Authorization header.
    big_prompt = "token " * 1200
    out1 = client.chat([{"role": "user", "content": big_prompt}], 50, stream=False)
    assert out1 == "ok"
    assert dispatches[-1]["url"] == f"{LOCAL}/chat/completions"
    assert dispatches[-1]["model"] == "local-7b"
    assert "Authorization" not in dispatches[-1]["headers"]
    assert "SECRET-ACME-KEY" not in str(dispatches[-1]["headers"])
    assert dispatches[-1]["hosted_flag"] is False

    # Small prompt afterwards: returns to baseline ACME endpoint cleanly.
    out2 = client.chat([{"role": "user", "content": "hi"}], 50, stream=False)
    assert out2 == "ok"
    assert dispatches[-1]["url"] == f"{HOSTED}/chat/completions"
    assert dispatches[-1]["model"] == "acme-model"
    assert dispatches[-1]["headers"].get("Authorization") == "Bearer SECRET-ACME-KEY"


def test_refresh_policy_updates_anthropic_headers_provider_context_and_moe(tmp_path):
    """refresh_policy rebinds Anthropic headers (x-api-key, anthropic-version),
    provider/context_manager, and drops Anthropic headers when switching away."""
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model", model_policy_pin="acme")
    cfg.profiles["claude"] = {
        "base_url": ANTHROPIC,
        "model": "claude-sonnet-4-5",
        "provider": "anthropic",
        "api_key": "SK-ANT-SECRET",
    }
    cfg.profiles["strata_moe"] = {
        "base_url": LOCAL,
        "model": "qwen3-235b-a22b",
        "provider": "strata",
    }
    client = LLMClient(cfg)
    assert "x-api-key" not in client.headers

    # Switch pin -> Anthropic: gains Anthropic headers + context_manager provider.
    cfg.model_policy_pin = "claude"
    assert client.refresh_policy() is True
    assert client.url == f"{ANTHROPIC}/chat/completions"
    assert client.headers.get("x-api-key") == "SK-ANT-SECRET"
    assert client.headers.get("anthropic-version") == "2023-06-01"
    assert client.headers.get("Authorization") == "Bearer SK-ANT-SECRET"
    assert "SECRET-ACME-KEY" not in str(client.headers)
    assert client.context_manager.provider_kind == "anthropic"

    # Switch pin -> local Strata MoE: drops Anthropic/auth headers & sets local_moe.
    cfg.model_policy_pin = "strata_moe"
    assert client.refresh_policy() is True
    assert client.url == f"{LOCAL}/chat/completions"
    assert "x-api-key" not in client.headers
    assert "anthropic-version" not in client.headers
    assert "Authorization" not in client.headers
    assert client.local_moe is True
    assert client.max_concurrency == 1


# ============================================================================
# Blocker 2 [P0]: GUI POST /api/settings/policy cache invalidation
# ============================================================================


def test_gui_policy_post_invalidates_cached_scout_and_blocks_dispatch(
    tmp_path, monkeypatch
):
    """Cached hosted scout must be invalidated on POST /api/settings/policy
    hybrid_consent='false' -> both scout_client() and held client deny with
    zero HTTP dispatch."""
    from pedacito.gui import settings_api
    from pedacito.gui.routes import settings as route

    cfg = _hosted_only_cfg(
        tmp_path,
        model_policy_mode="",
        scout_profile="scout_h",
    )
    cfg.profiles["scout_h"] = {
        "base_url": OTHER,
        "model": "scout-hosted",
        "provider": "otherco",
        "api_key": "SCOUT-KEY",
    }
    worker = LLMClient(cfg)
    monkeypatch.setattr(LLMClient, "check", lambda self, warn=False: True)
    monkeypatch.setattr(LLMClient, "warmup", lambda self: True)

    scout = roles.scout_client(cfg, worker)
    assert scout is not worker
    assert scout.cfg.model == "scout-hosted"
    assert "scout_h" in cfg.__dict__.get("_scout_clients", {})

    # Wire GUI STATE + stub apply_changes.
    monkeypatch.setattr(route.STATE, "cfg", cfg)
    monkeypatch.setattr(route.STATE, "client", worker)
    monkeypatch.setattr(settings_api, "apply_changes", lambda *a, **k: {})

    prev_rev = int(getattr(cfg, "_policy_revision", 0) or 0)
    status, payload = route._settings_policy_post(
        None,
        {"model_policy_mode": "hybrid", "hybrid_consent": "false"},
    )
    assert status == 200 and payload["ok"] is True
    assert int(getattr(cfg, "_policy_revision", 0) or 0) == prev_rev + 1
    assert cfg.__dict__.get("_scout_clients") == {}

    # Re-requesting scout_client() must now deny (no stale hosted scout).
    with pytest.raises(mp.ModelPolicyError):
        roles.scout_client(cfg, worker)

    # Even the previously held scout reference must deny before any HTTP post.
    sent = []
    monkeypatch.setattr(
        scout._session, "post", lambda *a, **k: sent.append(a) or _Resp(_body())
    )
    with pytest.raises(mp.ModelPolicyError):
        scout.chat([{"role": "user", "content": "hi"}], 50, stream=False)
    assert sent == []


def test_gui_policy_post_and_inplace_pin_invalidate_cached_specialist(
    tmp_path, monkeypatch
):
    """Cached hosted specialist must be invalidated on fixed_model pin to local
    both via GUI POST /api/settings/policy and via in-place config mutation."""
    from pedacito.gui import settings_api
    from pedacito.gui.routes import settings as route

    monkeypatch.setenv("WP9618_OTHER_KEY", "OTHER-SPEC-KEY")
    cfg = _multi_cfg(tmp_path, model_policy_mode="")
    worker = LLMClient(cfg)
    monkeypatch.setattr(LLMClient, "check", lambda self, warn=False: True)
    monkeypatch.setattr(LLMClient, "warmup", lambda self: True)

    spec1 = roles.switch_specialist_client(cfg, worker, "other")
    assert spec1.cfg.base_url == OTHER
    assert spec1.cfg.model == "other-model"
    assert "other" in cfg.__dict__.get("_specialist_clients", {})

    monkeypatch.setattr(route.STATE, "cfg", cfg)
    monkeypatch.setattr(route.STATE, "client", worker)
    monkeypatch.setattr(settings_api, "apply_changes", lambda *a, **k: {})

    status, payload = route._settings_policy_post(
        None,
        {"model_policy_mode": "fixed_model", "model_policy_pin": "local"},
    )
    assert status == 200 and payload["ok"] is True
    assert cfg.__dict__.get("_specialist_clients") == {}

    spec2 = roles.switch_specialist_client(cfg, worker, "other")
    assert spec2 is not spec1
    assert spec2.cfg.base_url == LOCAL
    assert spec2.cfg.model == "local-7b"
    assert "Authorization" not in spec2.headers

    # Also test direct in-place mutation WITHOUT GUI POST / revision bump:
    cfg2 = _multi_cfg(tmp_path, model_policy_mode="")
    worker2 = LLMClient(cfg2)
    s_cached = roles.switch_specialist_client(cfg2, worker2, "other")
    assert s_cached.cfg.base_url == OTHER
    cfg2.model_policy_mode = "fixed_model"
    cfg2.model_policy_pin = "local"
    s_pinned = roles.switch_specialist_client(cfg2, worker2, "other")
    assert s_pinned.cfg.base_url == LOCAL
    assert s_pinned.cfg.model == "local-7b"


# ============================================================================
# Blocker 3 [P1]: _policy_signature covers ALL policy-affecting fields
# ============================================================================


def test_policy_signature_propagates_constraints_consent_and_nested_rules_to_derived_client(
    tmp_path, monkeypatch
):
    """In-place mutations to local_only, offline, hybrid_consent_revoked,
    max_cost, auto_route_allow_hosted, and nested model_policy_rules on source
    cfg must trigger refresh_policy and block/rebind derived LLMClient."""
    # 1. Derived client (source active_profile='acme', policy selects 'other'
    #    in economy mode because 'other' is cheaper): local_only=True blocks.
    cfg = _multi_cfg(tmp_path, model_policy_mode="economy")
    cfg.profiles.pop("local")
    monkeypatch.setenv("WP9618_OTHER_KEY", "OTHER-KEY")
    client = LLMClient(cfg)
    assert client.cfg is not cfg  # derived to 'other'
    assert client.cfg.base_url == OTHER
    assert client.cfg.model == "other-model"

    sent = []
    monkeypatch.setattr(
        client._session, "post", lambda *a, **k: sent.append(a) or _Resp(_body())
    )
    cfg.local_only = True
    with pytest.raises(mp.ModelPolicyError):
        client.chat([{"role": "user", "content": "blocked"}], 50, stream=False)
    assert sent == []

    # 2. Derived client under hybrid consent=True -> hybrid_consent_revoked=True blocks.
    cfg2 = _hosted_only_cfg(
        tmp_path,
        model_policy_mode="hybrid",
        hybrid_consent=True,
        hybrid_consent_provider="otherco",
    )
    cfg2.profiles = {
        "other": {
            "base_url": OTHER,
            "model": "other-model",
            "provider": "otherco",
            "api_key": "K2",
        },
        "h": {
            "base_url": HOSTED,
            "model": "hosted-1",
            "provider": "acme",
            "api_key": "K1",
        },
    }
    client2 = LLMClient(cfg2)
    assert client2.cfg is not cfg2
    assert client2.cfg.base_url == OTHER

    sent2 = []
    monkeypatch.setattr(
        client2._session, "post", lambda *a, **k: sent2.append(a) or _Resp(_body())
    )
    cfg2.hybrid_consent_revoked = True
    with pytest.raises(mp.ModelPolicyError):
        client2.chat([{"role": "user", "content": "revoked"}], 50, stream=False)
    assert sent2 == []

    # 3. Nested custom rule mutation in-place changes _policy_signature.
    cfg3 = _multi_cfg(
        tmp_path,
        model_policy_mode="custom",
        model_policy_rules=[
            {"name": "r1", "when": {"min_input_tokens": 9999}, "profile": "local"},
        ],
    )
    sig_before = LLMClient._policy_signature(cfg3)
    cfg3.model_policy_rules[0]["when"]["min_input_tokens"] = 1
    sig_after = LLMClient._policy_signature(cfg3)
    assert sig_before != sig_after

    # Verify offline, max_cost, auto_route_allow_hosted, hybrid_consent_provider
    # all alter the signature as well.
    for attr, val in (
        ("offline", True),
        ("max_cost", 0.01),
        ("auto_route_allow_hosted", True),
        ("hybrid_consent_provider", "acme"),
        ("hybrid_consent", True),
    ):
        base = LLMClient._policy_signature(cfg3)
        setattr(cfg3, attr, val)
        assert LLMClient._policy_signature(cfg3) != base, f"{attr} missing from signature"


# ============================================================================
# Blocker 4 [P1]: subagent empty-profile bypass
# ============================================================================


def test_spec_target_enforces_policy_when_profile_is_empty(tmp_path):
    """_spec_target with spec.profile == '' must still resolve/enforce policy:
    hybrid_consent=False hosted-only denies; hosted+local resolves local-first."""
    # Hosted-only hybrid_consent=False -> denies before spawn.
    cfg = _hosted_only_cfg(
        tmp_path, model_policy_mode="hybrid", hybrid_consent=False
    )
    parent_ctx = SimpleNamespace(
        cfg=cfg, client=None, root=tmp_path, session_id="ses_empty", idx=0
    )
    empty_spec = subagent.SubagentSpec(
        role="general", brief="inspect", profile="", child_id="c_empty"
    )
    with pytest.raises(mp.ModelPolicyError):
        subagent._spec_target(parent_ctx, empty_spec)

    # Scheduler construction must also deny before spawning any worker.
    with pytest.raises(mp.ModelPolicyError):
        subagent.SubagentScheduler(parent_ctx, [empty_spec])

    # Hosted-active + local profile under hybrid -> empty profile resolves local-first.
    cfg_hyb = _multi_cfg(
        tmp_path, model_policy_mode="hybrid", hybrid_consent=False
    )
    parent_ctx_hyb = SimpleNamespace(
        cfg=cfg_hyb, client=None, root=tmp_path, session_id="ses_hyb", idx=0
    )
    target = subagent._spec_target(parent_ctx_hyb, empty_spec)
    assert target["is_hosted"] is False
    assert target["base_url"].rstrip("/") == LOCAL.rstrip("/")
    assert target["model"] == "local-7b"
    assert target["profile"] == "local"
    assert target["child_cfg"].base_url.rstrip("/") == LOCAL.rstrip("/")


def test_prepare_child_plan_item_empty_profile_hybrid_uses_local_not_hosted(tmp_path):
    """_prepare_child_plan_item with empty profile on hosted-active + local
    profile hybrid config must use resolved local base_cfg and NOT assign the
    hosted parent client/base_cfg; hosted-only denies."""
    # 1. Hosted-only hybrid_consent=False -> denied.
    cfg_denied = _hosted_only_cfg(
        tmp_path,
        model_policy_mode="hybrid",
        hybrid_consent=False,
        allow_subagents=True,
    )
    hosted_client = SimpleNamespace(cfg=cfg_denied, url=f"{HOSTED}/chat/completions")
    out, err = execution._prepare_child_plan_item(
        0,
        cfg_denied,
        hosted_client,
        {"role": "general", "content": "work"},
        parent_policy=None,
        root=tmp_path,
    )
    assert out is None
    assert err and "ERROR" in err

    # 2. Hosted-active + local profile hybrid -> empty profile resolves local
    #    base_cfg and defers local client instead of reusing hosted parent client.
    cfg_hyb = _multi_cfg(
        tmp_path,
        model_policy_mode="hybrid",
        hybrid_consent=False,
        allow_subagents=True,
    )
    hosted_parent_client = SimpleNamespace(
        cfg=cfg_hyb, url=f"{HOSTED}/chat/completions"
    )
    prepared, err = execution._prepare_child_plan_item(
        0,
        cfg_hyb,
        hosted_parent_client,
        {"role": "general", "content": "work"},
        parent_policy=None,
        root=tmp_path,
    )
    assert err == ""
    assert prepared is not None
    assert prepared["profile"].is_hosted is False
    assert prepared["profile"].base_url.rstrip("/") == LOCAL.rstrip("/")
    assert prepared["base_cfg"].base_url.rstrip("/") == LOCAL.rstrip("/")
    assert prepared["base_cfg"].model == "local-7b"
    assert prepared["client"] is not hosted_parent_client
    assert prepared["client"] is None
    assert prepared["needs_client"] is True


# ============================================================================
# Blocker 5 [P1]: direct resolve_route & _fixed_optimization_hints stale cards
# ============================================================================


def test_direct_resolve_route_ignores_stale_cards_without_prepopulated_flag(tmp_path):
    """Direct resolve_route must treat price_version/model_version mismatched
    and invalidated cards as unknown across economy/balanced/performance and
    fixed_model hints even when Route.capability_stale is empty."""
    store = _store(tmp_path)
    store.apply_documented(
        HOSTED,
        "stale-cheap",
        "old-catalog",
        {
            "price_input_per_mtok": 0.01,
            "price_output_per_mtok": 0.02,
            "completion_rate": 0.99,
            "tool_reliability": 0.99,
            "latency_p50_s": 0.5,
        },
        price_version="p1",
        model_version="m1",
    )
    store.apply_documented(
        HOSTED,
        "fresh-good",
        "catalog",
        {
            "price_input_per_mtok": 2.0,
            "price_output_per_mtok": 4.0,
            "completion_rate": 0.80,
            "tool_reliability": 0.85,
            "latency_p50_s": 1.0,
        },
        price_version="p2",
        model_version="m2",
    )

    # Note: capability_stale is NOT pre-populated (default empty tuple)!
    r_price_stale = mp.Route(
        provider="acme", endpoint=HOSTED, model="stale-cheap", price_version="p9"
    )
    r_model_stale = mp.Route(
        provider="acme", endpoint=HOSTED, model="stale-cheap", model_version="m9"
    )
    r_fresh = mp.Route(
        provider="acme",
        endpoint=HOSTED,
        model="fresh-good",
        price_input_per_mtok=2.0,
        price_output_per_mtok=4.0,
        price_version="p2",
        model_version="m2",
    )

    for stale_route in (r_price_stale, r_model_stale):
        for mode in ("economy", "balanced", "performance"):
            dec = mp.resolve_route(
                mode, routes=[stale_route, r_fresh], store=store
            )
            assert dec.allowed is True
            assert dec.route.model == "fresh-good", (
                f"{mode} picked stale card route instead of fresh-good"
            )
            assert any("price unknown" in u for u in dec.uncertainty)
            assert any("capability unknown" in u for u in dec.uncertainty)

        # Fixed optimization hints must ignore stale card latency too.
        dec_pin = mp.resolve_route(
            "fixed_model",
            routes=[stale_route],
            pinned=mp.FixedModelPin(route=stale_route),
            task_type="campaign",
            store=store,
        )
        assert dec_pin.allowed is True
        assert "batch_for_latency_tolerant_campaign" not in dec_pin.optimization_hints

    # Fresh matching card still provides the campaign batch hint.
    dec_fresh_pin = mp.resolve_route(
        "fixed_model",
        routes=[r_fresh],
        pinned=mp.FixedModelPin(route=r_fresh),
        task_type="campaign",
        store=store,
    )
    assert "batch_for_latency_tolerant_campaign" in dec_fresh_pin.optimization_hints

    # Invalidated card is also ignored in fixed hints and ranking.
    store.card_for(HOSTED, "fresh-good").invalidate("retracted")
    dec_inv_pin = mp.resolve_route(
        "fixed_model",
        routes=[r_fresh],
        pinned=mp.FixedModelPin(route=r_fresh),
        task_type="campaign",
        store=store,
    )
    assert "batch_for_latency_tolerant_campaign" not in dec_inv_pin.optimization_hints


# ============================================================================
# Bounded P2 notes
# ============================================================================


def test_p2_lan_hostname_explicit_local_provider_and_trailing_slash_pin(tmp_path):
    """LAN DNS hostname with explicit local provider stays local=True under
    active_tier='hosted'; trailing slash in endpoint|model pin normalizes."""
    cfg = _multi_cfg(tmp_path)
    cfg.active_tier = "hosted"
    lan_body = {
        "base_url": "http://gpu-box.lan:11434/v1",
        "model": "qwen-14b",
        "provider": "ollama",
    }
    lan_route, _ = mp.route_for_profile(cfg, "lan_ollama", lan_body)
    assert lan_route.local is True

    # Known public hosted API host is NEVER local even with stale local provider.
    cloud_body = {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o",
        "provider": "ollama",
    }
    cloud_route, _ = mp.route_for_profile(cfg, "cloud_stale", cloud_body)
    assert cloud_route.local is False

    # Trailing slash in endpoint|model pin works even when active is local and
    # auto_route_allow_hosted=False.
    pin_cfg = _multi_cfg(
        tmp_path,
        base_url=LOCAL,
        model="local-7b",
        provider="local",
        active_profile="local",
        auto_route_allow_hosted=False,
        model_policy_mode="fixed_model",
        model_policy_pin=f"{OTHER}/|other-model",
    )
    res = mp.resolve_cfg_route(pin_cfg)
    assert res.decision.allowed is True
    assert res.route.endpoint == OTHER
    assert res.route.model == "other-model"


def test_p2_genuine_transient_429_retry_rpm_cadence_and_mid_retry_revocation(
    tmp_path, monkeypatch
):
    """Genuine _Transient 429 retry respects rate_limit_rpm cadence and keeps
    the pinned model; mid-retry hybrid consent revocation blocks retry #2."""
    from pedacito.llm import cooldowns as _cooldowns

    registered_cooldowns = []
    monkeypatch.setattr(
        _cooldowns,
        "register_ex",
        lambda p, c, r: registered_cooldowns.append((p, c, r)) or (r, 1),
    )
    monkeypatch.setattr(_cooldowns, "forget", lambda *a, **k: True)

    store = _store(tmp_path)
    store.apply_documented(
        HOSTED,
        "acme-model",
        "catalog",
        {"rate_limit_rpm": 6.0},
    )
    cfg = _multi_cfg(
        tmp_path,
        model_policy_mode="fixed_model",
        model_policy_pin="acme",
    )
    cfg._model_policy_store = store
    client = LLMClient(cfg)

    sleeps = []
    monkeypatch.setattr(
        client,
        "_sleep_cancelable",
        lambda seconds, *a, **k: sleeps.append(float(seconds)),
    )
    attempts = []

    def fake_post(payload, stream=False, trip_circuit=True):
        attempts.append(dict(payload))
        if len(attempts) == 1:
            err = _Transient(
                "429 Too Many Requests",
                retry_after=0.1,
                rate_limited=True,
            )
            err.status_code = 429
            raise err
        return _Resp(_body("recovered"))

    client._post = fake_post
    out = client.chat([{"role": "user", "content": "hi"}], 50, stream=False)
    assert out == "recovered"
    assert len(attempts) == 2
    assert all(p["model"] == "acme-model" for p in attempts)
    # rate_limit_rpm=6.0 -> min cadence 60/6 = 10.0s.
    assert sleeps and sleeps[0] >= 10.0
    assert registered_cooldowns, "429 should register shared cooldown"

    # Mid-retry consent revocation blocks attempt #2 before any HTTP send.
    hyb_cfg = _hosted_only_cfg(
        tmp_path, model_policy_mode="hybrid", hybrid_consent=True
    )
    hyb_cfg.base_url = OTHER
    hyb_cfg.profiles = {
        "h": {
            "base_url": OTHER,
            "model": "hosted-1",
            "provider": "otherco",
            "api_key": "SECRET-OTHER-KEY",
        }
    }
    hyb_client = LLMClient(hyb_cfg)
    monkeypatch.setattr(hyb_client, "_sleep_cancelable", lambda *a, **k: None)
    monkeypatch.setattr(hyb_client, "_await_shared_cooldown", lambda *a, **k: None)
    hyb_attempts = []

    def flaky_then_revoked(payload, stream=False, trip_circuit=True):
        hyb_attempts.append(dict(payload))
        # Operator revokes consent while waiting to retry.
        hyb_cfg.hybrid_consent_revoked = True
        err = _Transient(
            "429 Too Many Requests",
            retry_after=0.05,
            rate_limited=True,
        )
        err.status_code = 429
        raise err

    hyb_client._post = flaky_then_revoked
    with pytest.raises(mp.ModelPolicyError):
        hyb_client.chat([{"role": "user", "content": "retry me"}], 50, stream=False)
    assert len(hyb_attempts) == 1, "retry #2 dispatched after consent revocation"


def test_p2_real_settings_toml_roundtrip_and_expected_revision_409(
    tmp_path, monkeypatch
):
    """Real settings_api TOML persistence roundtrips policy fields + nested
    rules, and a stale expected_revision returns HTTP 409 without mutating cfg."""
    from pedacito import config as config_mod
    from pedacito.gui import settings_api
    from pedacito.gui.routes import settings as route

    user_toml = tmp_path / "config.toml"
    user_toml.write_text(
        '[universal]\nmodel = "acme-model"\nbase_url = "https://api.acme.test/v1"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(settings_api, "USER_CONFIG", user_toml)
    monkeypatch.setattr(settings_api, "config_path", lambda which="user": user_toml)
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_toml)

    cfg = _multi_cfg(tmp_path)
    monkeypatch.setattr(route.STATE, "cfg", cfg)
    monkeypatch.setattr(route.STATE, "client", None)

    rules = [
        {
            "name": "big-local",
            "when": {"min_input_tokens": 2000},
            "profile": "local",
        }
    ]
    status, payload = route._settings_policy_post(
        None,
        {
            "model_policy_mode": "custom",
            "model_policy_pin": "local",
            "model_policy_rules": rules,
            "hybrid_consent": "false",
        },
    )
    assert status == 200 and payload["ok"] is True

    # Reload real TOML from disk and verify exact roundtrip.
    reloaded = config_mod.load(root=tmp_path)
    assert reloaded.model_policy_mode == "custom"
    assert reloaded.model_policy_pin == "local"
    assert reloaded.hybrid_consent is False
    assert reloaded.model_policy_rules == rules

    # Stale expected_revision must return 409 conflict and leave STATE.cfg intact.
    prev_mode = cfg.model_policy_mode
    status_409, conflict = route._settings_policy_post(
        None,
        {
            "model_policy_mode": "economy",
            "expected_revision": "bogus-stale-revision",
        },
    )
    assert status_409 == 409
    assert conflict["ok"] is False and conflict["stale"] is True
    assert cfg.model_policy_mode == prev_mode


def test_p2_empty_mode_with_override_is_consistent_across_modules(tmp_path):
    """When model_policy_mode == '', a leftover model_policy_override must NOT
    activate policy behavior in roles.py while model_policy treats policy as off."""
    cfg = _multi_cfg(
        tmp_path,
        model_policy_mode="",
        model_policy_override="other",
        auto_route_specialties=True,
        scout_profile="other",
    )
    res = mp.resolve_cfg_route(cfg)
    assert res.configured is False
    assert roles._policy_override_active(cfg) is False
    # Cost router also stays in legacy mode.
    dec = cost_router.select_cost_route(cfg, role="worker")
    assert dec.policy_mode == ""
