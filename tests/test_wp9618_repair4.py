"""WP-9618 Repair 4 adversarial regressions (offline, deterministic).

Covers the two Repair 3 certification blockers plus bounded P2 notes:
  1. [P0] LLMClient.embed() enforces request-local policy/consent/local_only/
          credential binding before dispatch; revoked hybrid consent or
          local_only blocks hosted embeddings with 0 POSTs; allowed local/pinned
          embed works; credential rotation/headers are correct; GUI policy
          refresh failures scrub stale bound clients; semantic/modelcard
          callers covered.
  2. [P1] LLMClient.vision() and probe_json_modes() bind request-local policy
          under fixed/hybrid/economy routes; denied routes fail closed with 0
          POSTs; probe_json_modes never sets _schema_supported=False or writes
          schema_supported:false to server_modes.json on policy denial.
  P2: token-less _enforce_model_policy prechecks no longer falsely deny valid
      custom-rule/cap calls; resolve_model_config raw-URL carries
      _policy_parent_cfg; policy_signature includes api_key_ref.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from pedacito import config as config_mod
from pedacito import model_policy as mp, roles, semantic, modelcard
from pedacito.gui import settings_api
from pedacito.gui.routes import settings
from pedacito.llm import LLMClient
from test_wp9618_repair2 import (
    HOSTED, LOCAL, OTHER, _Resp, _body, _multi_cfg,
)


def _embed_body(n=1):
    return {"data": [{"index": i, "embedding": [float(i + 1), 0.5]}
                     for i in range(n)]}


def _json_body(text='{"action": "done", "file": "", "reasoning": "probe"}'):
    return {"choices": [{"message": {"content": text},
                         "finish_reason": "stop"}]}


def _capture_embed(monkeypatch, client):
    sent = []

    def post(url, headers=None, json=None, **kwargs):
        sent.append((url, dict(headers or {}), json))
        n = len((json or {}).get("input") or [])
        return _Resp(_embed_body(max(1, n)))

    monkeypatch.setattr(client._session, "post", post)
    return sent


def _capture_post(monkeypatch, client, body=None):
    sent = []

    def post(url, headers=None, json=None, **kwargs):
        sent.append((url, dict(headers or {}), json))
        return _Resp(body if body is not None else _body("described"))

    monkeypatch.setattr(client._session, "post", post)
    return sent


def _gui(monkeypatch, cfg, worker, **changes):
    monkeypatch.setattr(settings.STATE, "cfg", cfg)
    monkeypatch.setattr(settings.STATE, "client", worker)
    monkeypatch.setattr(settings_api, "apply_changes", lambda *a, **kw: {})
    status, result = settings._settings_policy_post(None, changes)
    assert status == 200 and result["ok"]


# ============================================================================
# Blocker 1 [P0]: embed() policy / consent / local_only / GUI stale binding
# ============================================================================


def test_embed_revoked_consent_via_gui_blocks_hosted_with_zero_posts(
        tmp_path, monkeypatch):
    """worker on hybrid consent/override acme -> GUI revoke -> embed is denied
    with 0 hosted POSTs (and no stale hosted binding remains on the client)."""
    for change in ({"hybrid_consent_revoked": True},
                   {"hybrid_consent": False}):
        cfg = _multi_cfg(
            tmp_path, model_policy_mode="hybrid", hybrid_consent=True,
            model_policy_override="acme")
        worker = LLMClient(cfg)
        assert worker.cfg.base_url == HOSTED
        sent = _capture_embed(monkeypatch, worker)

        # Allowed hosted route still works before revocation.
        assert worker.embed(["allowed chunk"]) == [[1.0, 0.5]]
        assert sent[-1][0] == HOSTED + "/embeddings"
        assert sent[-1][1].get("Authorization") == "Bearer SECRET-ACME-KEY"

        _gui(monkeypatch, cfg, worker, **change)
        # The failed refresh must scrub the stale hosted binding/key.
        assert "Authorization" not in worker.headers
        assert worker.cfg.base_url != HOSTED

        sent.clear()
        with pytest.raises(mp.ModelPolicyError):
            worker.embed(["PRIVATE_REPO_CODE_SECRET"])
        assert sent == [], "revoked consent still POSTed embeddings to hosted"


@pytest.mark.parametrize("mutation", [
    {"local_only": True},
    {"offline": True},
    {"hybrid_consent_revoked": True},
    {"hybrid_consent_provider": "otherco"},
])
def test_embed_direct_constraints_and_revocation_block_hosted_zero_posts(
        tmp_path, monkeypatch, mutation):
    cfg = _multi_cfg(
        tmp_path, model_policy_mode="hybrid", hybrid_consent=True,
        model_policy_override="acme")
    worker = LLMClient(cfg)
    sent = _capture_embed(monkeypatch, worker)
    for key, value in mutation.items():
        setattr(cfg, key, value)
    with pytest.raises(mp.ModelPolicyError):
        worker.embed(["PRIVATE_REPO_CODE_SECRET"])
    assert sent == []


@pytest.mark.parametrize("kwargs", [
    {"model_policy_mode": "fixed_model", "model_policy_pin": "local"},
    {"model_policy_mode": "hybrid"},
    {"model_policy_mode": "economy"},
])
def test_embed_allowed_local_routes_work(tmp_path, monkeypatch, kwargs):
    cfg = _multi_cfg(tmp_path, **kwargs)
    worker = LLMClient(cfg)
    assert worker.cfg.base_url == LOCAL
    sent = _capture_embed(monkeypatch, worker)
    assert worker.embed(["a", "b"]) == [[1.0, 0.5], [2.0, 0.5]]
    assert sent[-1][0] == LOCAL + "/embeddings"
    assert "Authorization" not in sent[-1][1]
    assert sent[-1][2]["model"] == "local-7b"


def test_embed_allowed_hosted_fixed_route_and_key_rotation(tmp_path,
                                                             monkeypatch):
    monkeypatch.setenv("WP9618_OTHER_KEY", "KEY2")
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model",
                     model_policy_pin="other")
    worker = LLMClient(cfg)
    sent = _capture_embed(monkeypatch, worker)
    assert worker.embed(["one"]) == [[1.0, 0.5]]
    assert sent[-1][0] == OTHER + "/embeddings"
    assert sent[-1][1].get("Authorization") == "Bearer KEY2"
    monkeypatch.setenv("WP9618_OTHER_KEY", "KEY3")
    assert worker.embed(["two"]) == [[1.0, 0.5]]
    assert sent[-1][0] == OTHER + "/embeddings"
    assert sent[-1][1].get("Authorization") == "Bearer KEY3"
    assert sent[-1][2]["model"] == "other-model"


def test_embed_legacy_without_policy_still_works(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path)
    worker = LLMClient(cfg)
    sent = _capture_embed(monkeypatch, worker)
    assert worker.embed(["legacy"]) == [[1.0, 0.5]]
    assert sent[-1][0] == HOSTED + "/embeddings"


def test_semantic_and_modelcard_callers_are_policy_guarded(tmp_path,
                                                           monkeypatch):
    cfg = _multi_cfg(
        tmp_path, model_policy_mode="hybrid", hybrid_consent=True,
        model_policy_override="acme")
    worker = LLMClient(cfg)
    sent = _capture_embed(monkeypatch, worker)
    cfg.hybrid_consent_revoked = True
    cfg.local_only = True

    chunk = SimpleNamespace(
        file="pkg/app.py", qualname="secret_fn", signature="def secret_fn()",
        docline="private", summary="", source="PRIVATE_REPO_CODE_SECRET",
        sha="abc123", kind="function", start=1, end=2, scope_end=2)
    index = SimpleNamespace(root=tmp_path, chunks=[chunk], hydrate=None)
    with pytest.raises(mp.ModelPolicyError):
        semantic.hybrid_search(index, cfg, worker, "private query", [chunk])
    assert sent == []

    raw_posts = []

    def raw_post(*args, **kwargs):
        raw_posts.append((args, kwargs))
        return _Resp(_json_body())

    monkeypatch.setattr("requests.post", raw_post)
    caps = modelcard._t_capabilities(worker, cfg)
    assert caps["embeddings"] is False
    assert raw_posts == []
    assert sent == []


def test_modelcard_capabilities_follow_allowed_local_policy(tmp_path,
                                                              monkeypatch):
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model",
                     model_policy_pin="local")
    raw = []

    class RawResp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "ok",
                                             "tool_calls": []}}]}

    def fake_post(url, headers=None, timeout=None, json=None):
        raw.append((url, dict(headers or {}), dict(json or {})))
        return RawResp()

    monkeypatch.setattr("requests.post", fake_post)

    class FakeClient:
        def embed(self, texts):
            return [[1.0]]

    caps = modelcard._t_capabilities(FakeClient(), cfg)
    assert caps["embeddings"] is True and caps["images"] is True
    assert raw and all(url.startswith(LOCAL) for url, _h, _j in raw)
    assert all("Authorization" not in h for _u, h, _j in raw)
    assert all(p["model"] == "local-7b" for _u, _h, p in raw)


# ============================================================================
# Blocker 2 [P1]: vision() and probe_json_modes() under configured policy
# ============================================================================


@pytest.mark.parametrize("kwargs", [
    {"model_policy_mode": "fixed_model", "model_policy_pin": "local"},
    {"model_policy_mode": "hybrid"},
    {"model_policy_mode": "economy"},
])
def test_vision_allowed_local_policy_routes(tmp_path, monkeypatch, kwargs):
    cfg = _multi_cfg(tmp_path, **kwargs)
    worker = LLMClient(cfg)
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nnot-a-real-png")
    sent = _capture_post(monkeypatch, worker)
    assert worker.vision("describe the window", img) == "described"
    assert sent[-1][0] == LOCAL + "/chat/completions"
    assert sent[-1][2]["model"] == "local-7b"
    assert "Authorization" not in sent[-1][1]


def test_vision_allowed_fixed_hosted_route(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model",
                     model_policy_pin="acme")
    worker = LLMClient(cfg)
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nnot-a-real-png")
    sent = _capture_post(monkeypatch, worker)
    assert worker.vision("describe", img) == "described"
    assert sent[-1][0] == HOSTED + "/chat/completions"
    assert sent[-1][1].get("Authorization") == "Bearer SECRET-ACME-KEY"


@pytest.mark.parametrize("mutation", [
    {"hybrid_consent_revoked": True},
    {"local_only": True},
])
def test_vision_denied_hosted_route_zero_posts(tmp_path, monkeypatch,
                                               mutation):
    cfg = _multi_cfg(tmp_path, model_policy_mode="hybrid",
                     hybrid_consent=True, model_policy_override="acme")
    worker = LLMClient(cfg)
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nnot-a-real-png")
    sent = _capture_post(monkeypatch, worker)
    for key, value in mutation.items():
        setattr(cfg, key, value)
    with pytest.raises(mp.ModelPolicyError):
        worker.vision("describe", img)
    assert sent == []


@pytest.mark.parametrize("kwargs", [
    {"model_policy_mode": "fixed_model", "model_policy_pin": "local"},
    {"model_policy_mode": "hybrid"},
    {"model_policy_mode": "economy"},
])
def test_probe_json_modes_allowed_policy_routes_and_cache(tmp_path,
                                                          monkeypatch, kwargs):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    cfg = _multi_cfg(tmp_path, **kwargs)
    worker = LLMClient(cfg)
    sent = _capture_post(monkeypatch, worker, body=_json_body())
    results = worker.probe_json_modes()
    assert [(m, ok) for m, ok, _d in results] == [
        ("json_schema", True), ("json_object", True), ("prompt", True)]
    assert worker._schema_supported is True
    assert len(sent) == 3 and all(u == LOCAL + "/chat/completions"
                                 for u, _h, _j in sent)
    assert all(j["model"] == "local-7b" for _u, _h, j in sent)
    assert all("Authorization" not in h for _u, h, _j in sent)
    from pedacito import llm as llm_mod
    assert llm_mod._load_mode_cache(LOCAL, "local-7b") is True


def test_probe_json_modes_policy_denial_zero_posts_and_preserves_cache(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    from pedacito import llm as llm_mod
    llm_mod._save_mode_cache(HOSTED, "acme-model", True)
    cache_path = tmp_path / "server_modes.json"
    before = cache_path.read_bytes()

    cfg = _multi_cfg(tmp_path, model_policy_mode="hybrid",
                     hybrid_consent=True, model_policy_override="acme")
    worker = LLMClient(cfg)
    sent = _capture_post(monkeypatch, worker, body=_json_body())
    cfg.hybrid_consent_revoked = True
    results = worker.probe_json_modes()
    assert len(results) == 3 and all(not ok for _m, ok, _d in results)
    assert any("policy" in d.lower() for _m, _ok, d in results)
    assert sent == []
    assert worker._schema_supported is not False
    assert cache_path.read_bytes() == before


def test_probe_json_modes_policy_denial_never_creates_false_cache(
        tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    cfg = _multi_cfg(tmp_path, model_policy_mode="hybrid",
                     hybrid_consent=True, model_policy_override="acme")
    worker = LLMClient(cfg)
    sent = _capture_post(monkeypatch, worker, body=_json_body())
    cfg.local_only = True
    results = worker.probe_json_modes()
    assert all(not ok for _m, ok, _d in results)
    assert sent == []
    assert getattr(worker, "_schema_supported", None) is not False
    assert not (tmp_path / "server_modes.json").exists()


def test_probe_json_modes_allowed_negative_still_caches_false(tmp_path,
                                                               monkeypatch):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model",
                     model_policy_pin="local")
    worker = LLMClient(cfg)
    _capture_post(monkeypatch, worker, body=_json_body("not json at all"))
    results = worker.probe_json_modes()
    assert all(not ok for _m, ok, _d in results)
    assert worker._schema_supported is False
    from pedacito import llm as llm_mod
    assert llm_mod._load_mode_cache(LOCAL, "local-7b") is False


def test_check_under_policy_denial_fails_closed(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path, model_policy_mode="hybrid",
                     hybrid_consent=True, model_policy_override="acme")
    worker = LLMClient(cfg)
    cfg.hybrid_consent_revoked = True
    gets = []
    monkeypatch.setattr("requests.get",
                        lambda *a, **k: gets.append((a, k)) or _Resp(_body()))
    with pytest.raises(mp.ModelPolicyError):
        worker.check(warn=False)
    assert gets == []


# ============================================================================
# Bounded P2 notes
# ============================================================================


def test_tokenless_precheck_no_false_denial_custom_rule_and_cap(tmp_path,
                                                                monkeypatch):
    cfg = _multi_cfg(tmp_path)
    worker = LLMClient(cfg)          # built in legacy mode, then policy added
    cfg.model_policy_mode = "custom"
    cfg.model_policy_rules = [
        {"when": {"min_input_tokens": 5000}, "profile": "local"}]
    cfg.max_cost = 0.001
    cfg.max_tokens_answer = 3000
    sent = _capture_post(monkeypatch, worker, body=_body("ok"))
    # Small prompt + 10 output tokens fits the cap; a token-less precheck
    # would have used max_tokens_answer and falsely denied.
    assert worker.chat([{"role": "user", "content": "hi"}], 10,
                       stream=False) == "ok"
    assert len(sent) == 1 and sent[0][0] == HOSTED + "/chat/completions"
    sent.clear()
    assert worker.complete_once([{"role": "user", "content": "hi"}], 10) == "ok"
    assert len(sent) == 1 and sent[0][0] == HOSTED + "/chat/completions"


def test_resolve_model_config_raw_url_carries_policy_parent(tmp_path):
    cfg = _multi_cfg(tmp_path, model_policy_mode="fixed_model",
                     model_policy_pin="local")
    resolved = roles.resolve_model_config(cfg, LOCAL, "local-7b")
    assert resolved is not None
    assert resolved._policy_parent_cfg is cfg
    assert resolved.base_url == LOCAL and resolved.model == "local-7b"


def test_policy_signature_includes_api_key_ref(tmp_path):
    cfg = _multi_cfg(tmp_path)
    before = mp.policy_signature(cfg)
    cfg.api_key_ref = "provider-acme"
    assert mp.policy_signature(cfg) != before
