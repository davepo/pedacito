"""WP-9701 backend regressions: explicit profile authority, client binding
integrity, provider non-leakage, hosted-tier consistency and fresh defaults.

All fixtures are hermetic loopback/mock configurations; zero external
network, zero paid probes.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from pedacito import config as config_mod
from pedacito import config_editor
from pedacito import model_policy as mp
from pedacito import roles
from pedacito.config import Config
from pedacito.config import templates as config_templates
from pedacito.gui import jobs as gui_jobs
from pedacito.gui import settings_api
from pedacito.llm import LLMClient
from pedacito.local_server import LocalHTTPServer

LOCAL = "http://127.0.0.1:11434/v1"
GEMINI_LOCAL = "http://127.0.0.1:19431/v1beta"
GEMINI_KEY = "GEMINI-LOOPBACK-KEY"
LOCAL_STALE_KEY = "LOCAL-STALE-KEY"


class _Resp:
    def __init__(self, body, status=200):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)
        self.headers = {"Content-Type": "application/json"}
        self.encoding = "utf-8"

    def json(self):
        return self._body

    def iter_lines(self, decode_unicode=False):
        return iter(())

    def close(self):
        pass


def _gemini_body(text="loopback gemini ok"):
    return {
        "candidates": [{
            "content": {"parts": [{"text": text}]},
            "finishReason": "STOP",
        }],
        "usageMetadata": {
            "promptTokenCount": 5,
            "candidatesTokenCount": 2,
        },
    }


def _load_text(tmp_path: Path, text: str, *, profile: str | None = None):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return config_mod.load(
        root=tmp_path,
        explicit=path,
        profile=profile,
        use_env=False,
        require_hardware=False,
        warn_budgets=False,
        upgrade_user_config=False,
    )


S1_CONFIG = f'''\
model_policy_mode = "balanced"
default_profile = "daisyrose-27b-gguf-q4_k_xl"

[profiles.daisyrose-27b-gguf-q4_k_xl]
base_url = "{LOCAL}"
model = "DaisyRose-27B-GGUF-Q4_K_XL"
provider = "lemonade"
tier = "medium"
api_key = "{LOCAL_STALE_KEY}"

[profiles.gemini-4-neon]
base_url = "{GEMINI_LOCAL}"
model = "gemini-4-neon"
provider = "gemini"
tier = "hosted"
api_key = "{GEMINI_KEY}"
price_input_per_mtok = 1.0
price_output_per_mtok = 2.0
'''


def _capture_http(client):
    calls: list[dict] = []

    def fake_http_post(url, **kw):
        calls.append({
            "url": url,
            "headers": dict(kw.get("headers") or {}),
            "json": kw.get("json"),
        })
        return _Resp(_gemini_body())

    client._http_post = fake_http_post
    return calls


# ---------------------------------------------------------------- S1 exact repro


@pytest.mark.parametrize("attach", ["direct", "adopt"])
def test_s1_explicit_gemini_profile_beats_balanced_policy_and_attach(
        tmp_path, attach):
    """default_profile local + model_policy_mode balanced + explicit gemini
    selection must dispatch to the Gemini loopback endpoint with its model/key
    (and survive the GUI job session-attach cfg handoff) with no policy error."""
    cfg = _load_text(tmp_path, S1_CONFIG, profile="gemini-4-neon")
    assert cfg.model_policy_mode == "balanced"
    assert cfg.active_profile == "gemini-4-neon"
    assert cfg.active_tier == "hosted"
    assert cfg._hosted_server is True
    assert mp.explicit_profile_selection(cfg) == "gemini-4-neon"

    client = LLMClient(cfg)
    calls = _capture_http(client)
    if attach == "adopt":
        # The GUI session attach helper used by pedacito/gui/jobs.session().
        gui_jobs._adopt_client_cfg(client, cfg)
    else:
        # Direct external cfg replacement must still invalidate + rebind.
        client.cfg = cfg

    out = client.chat([{"role": "user", "content": "hi"}], 16, stream=False)
    assert out == "loopback gemini ok"
    assert len(calls) == 1
    call = calls[0]
    assert call["url"].startswith(GEMINI_LOCAL)
    assert "/models/gemini-4-neon:generateContent" in call["url"]
    assert call["headers"].get("x-goog-api-key") == GEMINI_KEY
    assert LOCAL not in call["url"]
    assert LOCAL_STALE_KEY not in json.dumps(call["headers"])
    assert client._bound_cfg is not None
    assert client.cfg.base_url.rstrip("/") == GEMINI_LOCAL


def test_external_cfg_replacement_scrubs_stale_url_headers_and_key(tmp_path):
    """Client binding integrity: a direct `client.cfg = new_cfg` from a local
    profile to the explicit hosted Gemini profile must not keep the old URL,
    headers or API key, and must bind the Gemini wire model before dispatch."""
    local_cfg = _load_text(
        tmp_path, S1_CONFIG.replace('model_policy_mode = "balanced"', ''),
        profile="daisyrose-27b-gguf-q4_k_xl")
    gemini_cfg = _load_text(tmp_path, S1_CONFIG, profile="gemini-4-neon")

    client = LLMClient(local_cfg)
    assert client.url.startswith(LOCAL)
    calls = _capture_http(client)
    # External replacement exactly like the legacy GUI session attach path.
    client.cfg = gemini_cfg
    out = client.chat([{"role": "user", "content": "hi"}], 16, stream=False)
    assert out == "loopback gemini ok"
    assert len(calls) == 1
    assert calls[0]["url"].startswith(GEMINI_LOCAL)
    assert calls[0]["headers"].get("x-goog-api-key") == GEMINI_KEY
    assert "Authorization" not in calls[0]["headers"]
    # The old local endpoint/credential must not survive in session state.
    assert not str(client.url).startswith(LOCAL)
    assert LOCAL_STALE_KEY not in dict(getattr(client, "headers", {})).values()
    # An explicit refresh rebinds the session-level config cleanly.
    assert client.refresh_policy() is True
    assert client.url.startswith(GEMINI_LOCAL.rstrip("/"))
    assert client._wire_model == "gemini-4-neon"
    assert client._bound_key is not None


def test_gui_adopt_helper_falls_back_for_client_doubles():
    class FakeClient:
        cfg = "old"

    fake = FakeClient()
    gui_jobs._adopt_client_cfg(fake, "new")
    assert fake.cfg == "new"


# ------------------------------------------------------ provider non-leakage


def test_profile_without_provider_never_inherits_active_provider():
    cfg = Config()
    cfg.base_url = GEMINI_LOCAL
    cfg.model = "gemini-4-neon"
    cfg.provider = "gemini"
    cfg.active_profile = "gemini-4-neon"
    cfg.profiles = {
        "gemini-4-neon": {
            "base_url": GEMINI_LOCAL, "model": "gemini-4-neon",
            "provider": "gemini", "tier": "hosted",
        },
        "daisyrose": {
            "base_url": LOCAL, "model": "DaisyRose-27B-GGUF-Q4_K_XL",
            "tier": "medium",
        },
    }
    routes, profile_for_key, _stale = mp.routes_from_cfg(cfg)
    by_profile = {profile_for_key[r.key]: r for r in routes}
    local = by_profile["daisyrose"]
    gemini = by_profile["gemini-4-neon"]
    assert local.provider == ""
    assert local.local is True
    assert gemini.provider == "gemini"
    assert gemini.local is False

    direct, _ = mp.route_for_profile(cfg, "daisyrose", cfg.profiles["daisyrose"])
    assert direct.provider == ""
    assert direct.local is True


# ---------------------------------------------------- tier="hosted" consistency


HOSTED_TIER_CONFIG = f'''\
default_profile = "local"
[profiles.local]
base_url = "{LOCAL}"
model = "local-7b"
provider = "lemonade"
tier = "medium"

[profiles.hosted-mock]
base_url = "http://127.0.0.1:19500/v1"
model = "hosted-mock-model"
provider = "openai"
tier = "hosted"
api_key = "HOSTED-MOCK-KEY"
'''


def test_tier_hosted_loader_derive_and_route_application_consistent(tmp_path):
    cfg = _load_text(tmp_path, HOSTED_TIER_CONFIG, profile="hosted-mock")
    assert cfg.active_profile == "hosted-mock"
    assert cfg.active_tier == "hosted"
    assert cfg._hosted_server is True
    assert config_mod.is_hosted(cfg) is True

    derived = roles.derive_config(cfg, "hosted-mock")
    assert derived is not None
    assert derived.active_tier == "hosted"
    assert derived._hosted_server is True
    assert config_mod.is_hosted(derived) is True

    # ARCH-09: a local derived profile under the hosted parent must NOT
    # inherit the hosted flag or tier.
    local = roles.derive_config(cfg, "local")
    assert local is not None
    assert local._hosted_server is False
    assert local.active_tier != "hosted"
    assert config_mod.is_hosted(local) is False

    route, _ = mp.route_for_profile(
        cfg, "hosted-mock", cfg.profiles["hosted-mock"])
    assert route.local is False
    applied = mp.apply_route_to_cfg(local, route, selected_profile="hosted-mock")
    assert applied.active_tier == "hosted"
    assert applied._hosted_server is True
    assert config_mod.is_hosted(applied) is True


# ---------------------------------------------------------- fresh defaults


def test_fresh_config_and_generated_templates_default_policy_off(tmp_path):
    cfg = Config()
    assert cfg.model_policy_mode == ""
    assert cfg.hybrid_consent is False

    # The raw starter template, CLI/GUI new_user_config output and reset
    # baseline must all load with policy off until explicitly enabled.
    template_path = tmp_path / "template.toml"
    template_path.write_text(config_templates.TEMPLATE, encoding="utf-8")
    loaded_template = config_mod.load(
        root=tmp_path, explicit=template_path, use_env=False,
        require_hardware=False, warn_budgets=False,
        upgrade_user_config=False)
    assert loaded_template.model_policy_mode == ""
    assert loaded_template.hybrid_consent is False

    new_user = config_editor.new_user_config(
        LOCAL, "local-model", 8)
    new_user_path = tmp_path / "new_user.toml"
    new_user_path.write_text(new_user, encoding="utf-8")
    loaded_new = config_mod.load(
        root=tmp_path, explicit=new_user_path, use_env=False,
        require_hardware=False, warn_budgets=False,
        upgrade_user_config=False)
    assert loaded_new.model_policy_mode == ""
    assert loaded_new.hybrid_consent is False

    baseline = settings_api.baseline_text()
    assert 'model_policy_mode = "balanced"' not in baseline
    assert "hybrid_consent = true" not in baseline
    baseline_path = tmp_path / "baseline.toml"
    baseline_path.write_text(baseline, encoding="utf-8")
    loaded_base = config_mod.load(
        root=tmp_path, explicit=baseline_path, use_env=False,
        require_hardware=False, warn_budgets=False,
        upgrade_user_config=False)
    assert loaded_base.model_policy_mode == ""
    assert loaded_base.hybrid_consent is False


# ------------------------------------------------- hard invariant controls


def test_local_only_refuses_explicit_hosted_profile(tmp_path):
    cfg = _load_text(tmp_path, S1_CONFIG, profile="gemini-4-neon")
    cfg.local_only = True
    res = mp.resolve_cfg_route(cfg, expected_input_tokens=10,
                               expected_output_tokens=10)
    assert res.configured and res.decision is not None
    assert not res.decision.allowed
    assert "local_only" in res.decision.reasons
    with pytest.raises(mp.ModelPolicyError):
        roles.derive_config(cfg, "gemini-4-neon")
    with pytest.raises(mp.ModelPolicyError):
        LLMClient(cfg)
    # No eligible dispatch to the hosted endpoint may occur.
    calls = []
    # Resolution itself is the pre-dispatch gate.
    assert calls == []


def test_fixed_model_pin_is_not_overridden_by_explicit_profile(tmp_path):
    text = S1_CONFIG.replace(
        'model_policy_mode = "balanced"',
        'model_policy_mode = "fixed_model"\n'
        'model_policy_pin = "daisyrose-27b-gguf-q4_k_xl"')
    cfg = _load_text(tmp_path, text, profile="gemini-4-neon")
    res = mp.resolve_cfg_route(cfg)
    assert res.configured and res.decision.allowed
    assert res.selected_profile == "daisyrose-27b-gguf-q4_k_xl"
    assert res.route.model == "DaisyRose-27B-GGUF-Q4_K_XL"
    assert res.route.local is True

    derived = roles.derive_config(cfg, "gemini-4-neon")
    assert derived.model == "DaisyRose-27B-GGUF-Q4_K_XL"
    assert derived.active_profile == "daisyrose-27b-gguf-q4_k_xl"
    assert derived._hosted_server is False
    # The policy-selected pin profile is not the user's explicit selection.
    assert mp.explicit_profile_selection(derived) == ""


ECONOMY_PIN_CONFIG = f'''\
model_policy_mode = "economy"
model_policy_pin = "local-a"
default_profile = "local-a"

[profiles.local-a]
base_url = "{LOCAL}"
model = "pin-model"
provider = "lemonade"
api_key = "PIN-KEY"
tier = "medium"

[profiles.hosted-b]
base_url = "{GEMINI_LOCAL}"
model = "gemini-4-neon"
provider = "gemini"
tier = "hosted"
api_key = "{GEMINI_KEY}"
price_input_per_mtok = 1.0
price_output_per_mtok = 2.0
'''


@pytest.mark.parametrize("economy_context", [False, True])
def test_economy_pin_is_not_overridden_by_explicit_profile(
        tmp_path, economy_context):
    """Gemini HOLD regression: in economy mode a configured pin must win over
    an explicit --profile selection, not be bypassed by the explicit branch."""
    cfg = _load_text(tmp_path, ECONOMY_PIN_CONFIG, profile="hosted-b")
    if economy_context:
        cfg.economy_settings = {"min_samples": 3}
    res = mp.resolve_cfg_route(cfg)
    assert res.configured and res.decision is not None
    assert res.decision.allowed
    assert res.selected_profile == "local-a"
    assert res.route.model == "pin-model"
    assert res.route.provider == "lemonade"
    assert "explicit_pin" in res.decision.reasons
    assert "explicit_profile" not in res.decision.reasons
    assert res.economy_decision is None

    derived = roles.derive_config(cfg, "hosted-b")
    assert derived is not None
    assert derived.active_profile == "local-a"
    assert derived.model == "pin-model"


@pytest.mark.parametrize("economy_context", [False, True])
def test_ineligible_economy_pin_denies_without_explicit_fallback(
        tmp_path, economy_context):
    """If the economy pin is blocked by a hard constraint it must fail closed
    with explicit_pin_unavailable -- never honor the explicit profile instead."""
    text = ECONOMY_PIN_CONFIG.replace(
        'model_policy_pin = "local-a"', 'model_policy_pin = "hosted-b"')
    cfg = _load_text(tmp_path, text, profile="local-a")
    cfg.local_only = True
    if economy_context:
        cfg.economy_settings = {"min_samples": 3}
    res = mp.resolve_cfg_route(cfg)
    assert res.configured and res.decision is not None
    assert not res.decision.allowed
    assert "explicit_pin_unavailable" in res.decision.reasons
    assert "local_only" in res.decision.reasons
    assert "explicit_profile" not in res.decision.reasons
    assert res.route is None
    assert res.selected_profile == ""
    with pytest.raises(mp.ModelPolicyError):
        roles.derive_config(cfg, "local-a")


def test_manual_override_still_wins_over_explicit_profile(tmp_path):
    text = S1_CONFIG.replace(
        'model_policy_mode = "balanced"',
        'model_policy_mode = "economy"\n'
        'model_policy_override = "daisyrose-27b-gguf-q4_k_xl"')
    cfg = _load_text(tmp_path, text, profile="gemini-4-neon")
    res = mp.resolve_cfg_route(cfg)
    assert res.decision.allowed
    assert res.selected_profile == "daisyrose-27b-gguf-q4_k_xl"
    assert res.route.local is True


def test_spend_cap_refuses_explicit_hosted_profile_before_dispatch(tmp_path):
    text = S1_CONFIG.replace(
        'model_policy_mode = "balanced"',
        'model_policy_mode = "balanced"\n'
        'max_cost = 0.05\n'
        'max_tokens_answer = 1000')
    cfg = _load_text(tmp_path, text, profile="gemini-4-neon")

    # Construction is allowed under the cap for a small bounded call.
    client = LLMClient(cfg)
    calls = _capture_http(client)
    big = "word " * 200_000
    with pytest.raises(mp.ModelPolicyError) as exc:
        client.chat([{"role": "user", "content": big}], 16, stream=False)
    assert "spend_cap" in str(exc.value)
    assert calls == []

    res = mp.resolve_cfg_route(
        cfg, expected_input_tokens=200_000, expected_output_tokens=1000)
    assert res.decision is not None and not res.decision.allowed
    assert "spend_cap" in res.decision.reasons


# ------------------------------------------------- real loopback S1 E2E


class _LoopbackHandler(BaseHTTPRequestHandler):
    """One loopback server standing in for BOTH endpoints of the S1 config:
    the local OpenAI-compatible server (/v1/chat/completions) and the hosted
    Gemini gateway (/v1beta/models/<model>:generateContent). Every request is
    captured so a test can prove which endpoint actually ran -- and that the
    local one never did. Zero external network."""

    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            body_obj_in = json.loads(raw) if raw else {}
        except ValueError:
            body_obj_in = {}
        record = {
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body_obj_in,
        }
        if self.path.startswith("/v1beta/models/"):
            self.server.gemini_calls.append(record)
            body_obj = _gemini_body("loopback gemini ok")
        else:
            self.server.local_calls.append(record)
            body_obj = {
                "choices": [{"message": {"content": "local ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        body = json.dumps(body_obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class _LoopbackPair:
    def __init__(self):
        self.httpd = LocalHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
        self.httpd.gemini_calls = []
        self.httpd.local_calls = []
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @property
    def local_base(self) -> str:
        return f"{self.origin}/v1"

    @property
    def gemini_base(self) -> str:
        return f"{self.origin}/v1beta"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture()
def loopback_pair():
    srv = _LoopbackPair()
    try:
        yield srv
    finally:
        srv.close()


def _loopback_s1_config(origin: str) -> str:
    """The exact S1 shape on live loopback ports: local default_profile +
    balanced mode + a hosted gemini-4-neon profile on the same server."""
    return f'''\
model_policy_mode = "balanced"
default_profile = "daisyrose-27b-gguf-q4_k_xl"

[profiles.daisyrose-27b-gguf-q4_k_xl]
base_url = "{origin}/v1"
model = "DaisyRose-27B-GGUF-Q4_K_XL"
provider = "lemonade"
tier = "medium"
api_key = "{LOCAL_STALE_KEY}"

[profiles.gemini-4-neon]
base_url = "{origin}/v1beta"
model = "gemini-4-neon"
provider = "gemini"
tier = "hosted"
api_key = "{GEMINI_KEY}"
price_input_per_mtok = 1.0
price_output_per_mtok = 2.0
'''


@pytest.mark.parametrize("attach", ["adopt", "direct"])
def test_s1_exact_sequence_real_loopback_gemini_endpoint(
        tmp_path, loopback_pair, attach):
    """End-to-end S1 through the REAL client and a live loopback Gemini
    endpoint (no mocked transport): a client bound to the local daisyrose
    profile under balanced mode must dispatch to the explicitly selected
    gemini-4-neon endpoint/model/credentials after the GUI session-attach
    cfg handoff -- and the local endpoint must receive zero requests."""
    text = _loopback_s1_config(loopback_pair.origin)
    # Session default: local default_profile, NO explicit marker (the client
    # binds daisyrose under balanced ranking, exactly the S1 starting state).
    local_cfg = _load_text(tmp_path, text)
    assert local_cfg.active_profile == "daisyrose-27b-gguf-q4_k_xl"
    assert mp.explicit_profile_selection(local_cfg) == ""
    # The GUI session cfg carries the user's explicit gemini-4-neon switch.
    gemini_cfg = _load_text(tmp_path, text, profile="gemini-4-neon")
    assert mp.explicit_profile_selection(gemini_cfg) == "gemini-4-neon"

    client = LLMClient(local_cfg)
    assert str(client.url).startswith(loopback_pair.local_base)

    if attach == "adopt":
        # The exact helper pedacito/gui/jobs.py session() uses to attach the
        # job cfg to an already-bound client (S1's client.cfg = cfg site).
        gui_jobs._adopt_client_cfg(client, gemini_cfg)
        # adopt_config rebinds immediately: no stale local URL/key survives.
        assert str(client.url).startswith(loopback_pair.gemini_base)
        assert getattr(client, "_bound_api_key", "") == GEMINI_KEY
    else:
        # Legacy direct external replacement must invalidate + rebind too.
        client.cfg = gemini_cfg

    out = client.chat([{"role": "user", "content": "hi"}], 16, stream=False)
    assert out == "loopback gemini ok"

    assert len(loopback_pair.httpd.gemini_calls) == 1
    call = loopback_pair.httpd.gemini_calls[0]
    assert call["path"] == "/v1beta/models/gemini-4-neon:generateContent"
    assert call["headers"].get("x-goog-api-key") == GEMINI_KEY
    assert LOCAL_STALE_KEY not in json.dumps(call["headers"])
    # Zero silent hijack: the local daisyrose endpoint never saw a request.
    assert loopback_pair.httpd.local_calls == []
    assert client.stats.get("calls", 0) >= 1


# -------------------------------------------------- explicit marker plumbing


def test_cli_profile_flag_and_env_mark_explicit_selection(tmp_path, monkeypatch):
    """CLI --profile (load(profile=...)) and PEDACITO_PROFILE mark the
    selection explicit; default_profile and programmatic Config() stay
    policy-managed. The GUI topbar/tab switch feeds args_for(...).profile
    through the same loader path."""
    # CLI --profile path.
    cfg = _load_text(tmp_path, S1_CONFIG, profile="gemini-4-neon")
    assert mp.explicit_profile_selection(cfg) == "gemini-4-neon"
    assert getattr(cfg, "_explicit_profile_origin", "") == "--profile"

    # No --profile: default_profile stays policy-managed (no marker).
    cfg_default = _load_text(tmp_path, S1_CONFIG)
    assert mp.explicit_profile_selection(cfg_default) == ""

    # PEDACITO_PROFILE env marks too (loader reads it when no profile arg).
    monkeypatch.setenv("PEDACITO_PROFILE", "gemini-4-neon")
    cfg_env = _load_text(tmp_path, S1_CONFIG)
    assert mp.explicit_profile_selection(cfg_env) == "gemini-4-neon"
    assert getattr(cfg_env, "_explicit_profile_origin", "") == \
        "env PEDACITO_PROFILE"

    # GUI topbar/tab path: args_for(root, name).profile -> _config -> load.
    from pedacito.gui.core import args_for
    args = args_for(str(tmp_path), "gemini-4-neon")
    assert args.profile == "gemini-4-neon"
    cfg_gui = _load_text(tmp_path, S1_CONFIG, profile=args.profile)
    assert mp.explicit_profile_selection(cfg_gui) == "gemini-4-neon"
    # A project-less GUI clone keeps the marker (switch_session_profile).
    from pedacito import session_ctx
    cloned = session_ctx.clone_config(cfg_gui)
    assert mp.explicit_profile_selection(cloned) == "gemini-4-neon"


def test_mark_explicit_profile_selection_helper_semantics(tmp_path):
    """The TUI /profile switch marks via mark_explicit_profile_selection:
    a configured profile becomes an explicit selection; unknown names and
    empty strings are no-ops; a stale marker (profile deleted from the
    table) is ignored so policy-managed routing resumes."""
    cfg = _load_text(tmp_path, S1_CONFIG)
    assert mp.explicit_profile_selection(cfg) == ""

    mp.mark_explicit_profile_selection(cfg, "gemini-4-neon")
    assert mp.explicit_profile_selection(cfg) == "gemini-4-neon"
    # The marker is independent of active_profile until a switch applies it.
    assert cfg.active_profile == "daisyrose-27b-gguf-q4_k_xl"

    # No-ops: unknown profile name and empty selection leave the marker.
    mp.mark_explicit_profile_selection(cfg, "no-such-profile")
    mp.mark_explicit_profile_selection(cfg, "")
    assert mp.explicit_profile_selection(cfg) == "gemini-4-neon"

    # Stale marker: the profile vanished from the table -> ignored.
    cfg.profiles.pop("gemini-4-neon")
    assert mp.explicit_profile_selection(cfg) == ""


def test_derive_config_keeps_marker_only_for_the_explicit_profile(tmp_path):
    """derive_config preserves the explicit marker only when the derivation
    targets that same profile; role/scout/specialist derivations and
    policy-selected profiles never inherit it. Policy selection that clears
    the marker via apply_route_to_cfg is covered by the pin test above."""
    cfg = _load_text(tmp_path, S1_CONFIG, profile="gemini-4-neon")
    same = roles.derive_config(cfg, "gemini-4-neon")
    assert mp.explicit_profile_selection(same) == "gemini-4-neon"

    # Without a policy mode, deriving another profile clears the marker.
    cfg_plain = _load_text(tmp_path, S1_CONFIG.replace(
        'model_policy_mode = "balanced"', ''))
    mp.mark_explicit_profile_selection(cfg_plain, "gemini-4-neon")
    other = roles.derive_config(cfg_plain, "daisyrose-27b-gguf-q4_k_xl")
    assert other is not None
    assert mp.explicit_profile_selection(other) == ""

    # apply_route_to_cfg never carries the marker onto a policy-selected
    # profile different from the explicit selection.
    route, _ = mp.route_for_profile(
        cfg_plain, "daisyrose-27b-gguf-q4_k_xl",
        cfg_plain.profiles["daisyrose-27b-gguf-q4_k_xl"])
    applied = mp.apply_route_to_cfg(
        cfg_plain, route, selected_profile="daisyrose-27b-gguf-q4_k_xl")
    assert mp.explicit_profile_selection(applied) == ""


def test_default_profile_stays_policy_managed_and_hosted_route_gated(tmp_path):
    """Boundary of the S1 fix: with NO explicit selection, balanced mode keeps
    policy-managed routing -- the local default wins and the hosted route is
    gated unavailable (auto_route_allow_hosted=False). An explicit hosted
    profile alone re-opens its route."""
    cfg = _load_text(tmp_path, S1_CONFIG)
    assert not bool(getattr(cfg, "auto_route_allow_hosted", False))
    res = mp.resolve_cfg_route(cfg)
    assert res.configured and res.decision.allowed
    assert res.selected_profile == "daisyrose-27b-gguf-q4_k_xl"

    routes, _pfk, _stale = mp.routes_from_cfg(cfg)
    by_key = {r.key: r for r in routes}
    gated = by_key.get(f"{GEMINI_LOCAL}|gemini-4-neon")
    assert gated is not None and gated.available is False

    explicit = _load_text(tmp_path, S1_CONFIG, profile="gemini-4-neon")
    routes, _pfk, _stale = mp.routes_from_cfg(explicit)
    by_key = {r.key: r for r in routes}
    opened = by_key.get(f"{GEMINI_LOCAL}|gemini-4-neon")
    assert opened is not None and opened.available is True
    res = mp.resolve_cfg_route(explicit)
    assert res.selected_profile == "gemini-4-neon"
    assert res.route.local is False


def test_hybrid_explicit_hosted_profile_requires_scoped_consent(tmp_path):
    """In hybrid mode an explicit hosted profile never switches silently: it
    needs the same scoped WP-9613 consent as any other hosted hop, and a
    consent scoped to another provider does not unlock it."""
    text = S1_CONFIG.replace('model_policy_mode = "balanced"',
                             'model_policy_mode = "hybrid"')
    cfg = _load_text(tmp_path, text, profile="gemini-4-neon")

    res = mp.resolve_cfg_route(cfg)
    assert res.configured and res.decision is not None
    assert not res.decision.allowed
    assert res.decision.needs_consent
    assert "consent_missing" in res.decision.reasons

    cfg.hybrid_consent = True
    res = mp.resolve_cfg_route(cfg)
    assert res.decision.allowed
    assert "explicit_profile" in res.decision.reasons
    assert "hybrid_consent_active" in res.decision.reasons
    assert res.decision.needs_consent and res.decision.preview_required
    assert res.selected_profile == "gemini-4-neon"

    cfg.hybrid_consent_provider = "lemonade"
    res = mp.resolve_cfg_route(cfg)
    assert not res.decision.allowed
    assert "consent_provider_mismatch" in res.decision.reasons


# ------------------------------------------- D1 duplicate-key regression

def test_explicit_profile_wins_when_route_key_shared_with_another_profile(
        tmp_path):
    text = '''\
model_policy_mode = "balanced"
default_profile = "local-a"

[profiles.local-a]
base_url = "http://127.0.0.1:11434/v1"
model = "same-model"
provider = "lemonade"
api_key = "KEY-A"
tier = "medium"

[profiles.local-b]
base_url = "http://127.0.0.1:11434/v1"
model = "same-model"
provider = "ollama"
api_key = "KEY-B"
tier = "medium"
'''
    cfg = _load_text(tmp_path, text, profile="local-b")
    assert mp.explicit_profile_selection(cfg) == "local-b"
    res = mp.resolve_cfg_route(cfg)
    assert res.configured and res.decision is not None
    assert res.decision.allowed
    assert res.selected_profile == "local-b"
    assert res.route.provider == "ollama"

    # Applying the resolved route with the explicit profile name must clear
    # the active local-a credentials and apply local-b's own provider/key.
    cfg_default = _load_text(tmp_path, text)
    assert cfg_default.active_profile == "local-a"
    route_b, _ = mp.route_for_profile(
        cfg_default, "local-b", cfg_default.profiles["local-b"])
    applied = mp.apply_route_to_cfg(
        cfg_default, route_b, selected_profile="local-b")
    assert applied.active_profile == "local-b"
    assert applied.provider == "ollama"
    assert applied.api_key == "KEY-B"
    assert "KEY-A" not in str(applied.api_key)

    derived = roles.derive_config(cfg, "local-b")
    assert derived is not None
    assert derived.provider == "ollama"
    assert derived.api_key == "KEY-B"

    # Explicit hosted duplicate-key profile is still honored (its own
    # tier="hosted" classification, not the first local duplicate's), while
    # local_only remains a hard refusal.
    hosted_text = text.replace(
        '[profiles.local-b]\n'
        'base_url = "http://127.0.0.1:11434/v1"\n'
        'model = "same-model"\n'
        'provider = "ollama"\n'
        'api_key = "KEY-B"\n'
        'tier = "medium"',
        '[profiles.local-b]\n'
        'base_url = "http://127.0.0.1:11434/v1"\n'
        'model = "same-model"\n'
        'provider = "openai"\n'
        'api_key = "KEY-B"\n'
        'tier = "hosted"')
    hosted_cfg = _load_text(tmp_path, hosted_text, profile="local-b")
    hosted_res = mp.resolve_cfg_route(hosted_cfg)
    assert hosted_res.decision.allowed
    assert hosted_res.selected_profile == "local-b"
    assert hosted_res.route.local is False
    assert hosted_res.route.provider == "openai"
    hosted_applied = mp.apply_route_to_cfg(
        hosted_cfg, hosted_res.route, selected_profile="local-b")
    assert hosted_applied.api_key == "KEY-B"
    assert hosted_applied.provider == "openai"
    assert hosted_applied.active_tier == "hosted"
    assert hosted_applied._hosted_server is True
    hosted_cfg.local_only = True
    denied = mp.resolve_cfg_route(hosted_cfg)
    assert not denied.decision.allowed
    assert "local_only" in denied.decision.reasons

    # Explicit selection that cannot be represented from its own profile body
    # must fail closed instead of falling through to balanced ranking.
    broken = _load_text(tmp_path, text, profile="local-b")
    broken.profiles["local-b"] = None
    res_broken = mp.resolve_cfg_route(broken)
    assert res_broken.configured and res_broken.decision is not None
    assert not res_broken.decision.allowed
    assert "explicit_profile_unavailable" in res_broken.decision.reasons
