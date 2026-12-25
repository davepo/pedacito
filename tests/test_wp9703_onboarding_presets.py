"""WP-9703: onboarding profile naming, import defaults, hosted rescan and
provider presets (Mistral in, Anthropic preset out)."""
from __future__ import annotations

import json
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import cli, config as config_mod, config_editor, providers  # noqa: E402
from pedacito import setup_wizard  # noqa: E402
from pedacito.local_server import LocalHTTPServer  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401, E402


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _write_cfg(gui, text):
    gui.cfg_path.parent.mkdir(parents=True, exist_ok=True)
    gui.cfg_path.write_text(text, encoding="utf-8")


def _install_fake_keyring(monkeypatch, initial=None):
    store = dict(initial or {})

    class PasswordDeleteError(Exception):
        pass

    class FakeKeyring:
        errors = type("E", (), {"PasswordDeleteError": PasswordDeleteError})
        get_password = staticmethod(lambda svc, acc: store.get((svc, acc)))
        set_password = staticmethod(
            lambda svc, acc, val: store.__setitem__((svc, acc), val))
        delete_password = staticmethod(
            lambda svc, acc: store.pop((svc, acc)))

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring)
    return store


def _hosted_server(ids=("model-a", "model-b"), good_key="sk-good"):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            auth = self.headers.get("Authorization") or ""
            ok = good_key in auth or self.headers.get("x-api-key") == good_key
            body = json.dumps({"data": [{"id": mid} for mid in ids]}).encode()
            self.send_response(200 if ok else 401)
            if ok:
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if ok:
                self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = LocalHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def test_fresh_local_and_hosted_wizards_use_model_named_profiles(tmp_path):
    # Local GUI first-run starter
    text = config_editor.new_user_config(
        "http://127.0.0.1:11434/v1",
        "Qwen4-35B-A3B-GGUF-UD-IQ4-XS.gguf", 24)
    data = tomllib.loads(text)
    assert data["default_profile"] == "qwen4-35b-a3b-gguf-ud-iq4-xs"
    assert list(data["profiles"]) == ["qwen4-35b-a3b-gguf-ud-iq4-xs"]
    assert "[profiles.default]" not in text
    assert "Every profile-overridable setting" not in text

    # Local CLI setup wizard
    local = tmp_path / "local.toml"
    ok, name, err = setup_wizard._write_setup_config(
        local, base_url="http://127.0.0.1:11434/v1",
        model="Qwen4-35B-A3B-GGUF-UD-IQ4-XS.gguf", tier="medium",
        vram_gb=24, runtime="ollama")
    assert ok and not err
    assert name == "qwen4-35b-a3b-gguf-ud-iq4-xs"
    body = tomllib.loads(local.read_text(encoding="utf-8"))
    assert body["default_profile"] == name
    assert "[profiles.default]" not in local.read_text(encoding="utf-8")

    # Hosted CLI setup wizard
    hosted = tmp_path / "hosted.toml"
    ok, name, err = setup_wizard._write_hosted_config(
        hosted, base_url="https://api.mistral.ai/v1",
        model="mistral-large-latest", provider="mistral",
        api_key_env="MISTRAL_API_KEY", api_key_ref="", credential=None)
    assert ok and not err and name == "mistral-large-latest"
    body = tomllib.loads(hosted.read_text(encoding="utf-8"))
    assert body["default_profile"] == "mistral-large-latest"
    prof = body["profiles"]["mistral-large-latest"]
    assert prof["api_key_env"] == "MISTRAL_API_KEY"
    assert "vram_gb" not in prof
    assert "[profiles.default]" not in hosted.read_text(encoding="utf-8")


def test_gui_first_run_local_and_hosted_use_model_names(gui, monkeypatch):
    kr = _install_fake_keyring(monkeypatch)
    st, body = gui.post("/api/settings/setup", {
        "base_url": "http://127.0.0.1:1234/v1", "model": "qwen3-8b",
        "vram_gb": "8"})
    assert st == 200 and body["ok"]
    parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
    assert parsed["default_profile"] == "qwen3-8b"
    assert "qwen3-8b" in parsed["profiles"]
    assert "[profiles.default]" not in gui.cfg_path.read_text(encoding="utf-8")

    gui.cfg_path.unlink()
    st, body = gui.post("/api/settings/setup-hosted", {
        "preset_id": "custom", "base_url": "https://api.mistral.ai/v1",
        "model": "mistral-small-latest", "api_key": "sk-mistral"})
    assert st == 200 and body["ok"]
    parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
    assert parsed["default_profile"] == "mistral-small-latest"
    prof = parsed["profiles"]["mistral-small-latest"]
    assert prof["api_key_ref"] == "custom:first_run"
    assert "vram_gb" not in prof
    assert "sk-mistral" not in gui.cfg_path.read_text(encoding="utf-8")
    assert kr[("pedacito", "credential:custom:first_run")] == "sk-mistral"


def test_legacy_profiles_default_still_loads(tmp_path):
    cfg_path = tmp_path / "legacy.toml"
    cfg_path.write_text(
        '[profiles.default]\n'
        'base_url = "http://localhost:9/v1"\n'
        'model = "legacy-model"\n'
        'tier = "small"\n', encoding="utf-8")
    cfg = config_mod.load(explicit=cfg_path, use_env=False,
                          require_hardware=False, warn_budgets=False)
    assert cfg.active_profile == "default"
    assert cfg.model == "legacy-model"
    assert cfg.base_url == "http://localhost:9/v1"


def test_import_without_set_default_preserves_existing_default(gui):
    _write_cfg(gui,
        'default_profile = "keep-me"\n\n'
        '[profiles.keep-me]\n'
        'base_url = "http://127.0.0.1:1/v1"\n'
        'model = "keep-model"\n'
        'tier = "hosted"\n')
    st, body = gui.post("/api/providers/import", {
        "base_url": "http://127.0.0.1:1/v1", "api_key": "sk-x",
        "models": [{"model": "new-model", "profile_name": "new-model",
                    "set_default": False}]})
    assert st == 200 and body["imported"] == ["new-model"]
    parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
    assert parsed["default_profile"] == "keep-me"
    # Same contract for local scan import.
    st, body = gui.post("/api/models/import", {"models": [{
        "profile_name": "local-new", "base_url": "http://127.0.0.1:2/v1",
        "model": "local-new", "set_default": False}]})
    assert st == 200 and "local-new" in body["imported"]
    assert tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))[
        "default_profile"] == "keep-me"


def test_hosted_rescan_reuses_saved_credential_without_exposing_it(
        gui, monkeypatch):
    srv, base = _hosted_server()
    monkeypatch.setenv("RESCAN_TEST_KEY", "sk-good")
    try:
        _write_cfg(gui,
            'default_profile = "model-a"\n\n'
            '[profiles.model-a]\n'
            f'base_url = "{base}"\n'
            'model = "model-a"\n'
            'provider = "mistral"\n'
            'api_key_env = "RESCAN_TEST_KEY"\n'
            'tier = "hosted"\n')
        st, body = gui.post("/api/providers/rescan", {"profile": "model-a"})
        assert st == 200 and body["ok"] is True
        assert body["base_url"] == base
        assert body["default_profile"] == "model-a"
        assert body["keep_default"] is True
        rows = {m["id"]: m for m in body["models"]}
        assert rows["model-a"]["already_imported"] is True
        assert rows["model-b"]["already_imported"] is False
        assert "sk-good" not in json.dumps(body)

        # Re-importing a newly chosen model reuses the saved env credential
        # and leaves default_profile untouched.
        st, body = gui.post("/api/providers/import", {
            "reuse_profile": "model-a",
            "models": [{"model": "model-b", "profile_name": "model-b",
                        "set_default": False}]})
        assert st == 200 and body["imported"] == ["model-b"]
        parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
        assert parsed["default_profile"] == "model-a"
        new_prof = parsed["profiles"]["model-b"]
        assert new_prof["api_key_env"] == "RESCAN_TEST_KEY"
        assert new_prof["base_url"] == base
        assert "sk-good" not in json.dumps(body)
    finally:
        srv.shutdown()
        srv.server_close()


def test_hosted_rescan_resolves_named_keyring_credential(gui, monkeypatch):
    srv, base = _hosted_server()
    _install_fake_keyring(monkeypatch, {
        ("pedacito", "credential:mistral:rescan"): "sk-good"})
    try:
        _write_cfg(gui,
            'default_profile = "model-a"\n\n'
            '[credentials."mistral:rescan"]\n'
            'provider = "mistral"\n'
            'billing_mode = "payg"\n'
            'api_key_keyring = "credential:mistral:rescan"\n\n'
            '[profiles.model-a]\n'
            f'base_url = "{base}"\n'
            'model = "model-a"\n'
            'provider = "mistral"\n'
            'api_key_ref = "mistral:rescan"\n'
            'tier = "hosted"\n')
        st, body = gui.post("/api/providers/rescan", {"provider": "mistral"})
        assert st == 200 and body["ok"] is True
        assert {m["id"] for m in body["models"]} == {"model-a", "model-b"}
        assert "sk-good" not in json.dumps(body)
        assert body["credential_source"] == "named_credential"
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_models_scan_provider_rescans_without_changing_default(
        tmp_path, monkeypatch):
    srv, base = _hosted_server()
    monkeypatch.setenv("RESCAN_TEST_KEY", "sk-good")
    cfgfile = tmp_path / "config.toml"
    cfgfile.write_text(
        'default_profile = "model-a"\n\n'
        '[profiles.model-a]\n'
        f'base_url = "{base}"\n'
        'model = "model-a"\n'
        'provider = "mistral"\n'
        'api_key_env = "RESCAN_TEST_KEY"\n'
        'tier = "hosted"\n', encoding="utf-8")
    try:
        rc = cli.main([
            "models", "scan", "--provider", "mistral", "--yes",
            "--calibrate", "none", "--config", str(cfgfile)])
        assert rc == 0
        parsed = tomllib.loads(cfgfile.read_text(encoding="utf-8"))
        assert parsed["default_profile"] == "model-a"
        assert "model-b" in parsed["profiles"]
        assert parsed["profiles"]["model-b"]["api_key_env"] == "RESCAN_TEST_KEY"
        assert "sk-good" not in cfgfile.read_text(encoding="utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


def test_presets_include_mistral_and_exclude_anthropic():
    presets = providers.provider_presets()
    ids = [p["id"] for p in presets]
    assert "mistral" in ids
    assert "anthropic" not in ids
    mistral = next(p for p in presets if p["id"] == "mistral")
    assert mistral["label"] == "Mistral"
    assert mistral["base_url"] == "https://api.mistral.ai/v1"
    assert mistral["api_key_env"] == "MISTRAL_API_KEY"
    # OpenRouter's curated suggestions no longer nudge toward Anthropic.
    openrouter = next(p for p in presets if p["id"] == "openrouter")
    assert all("anthropic" not in m.lower() for m in openrouter["models"])
    # Existing custom/registry support for Anthropic remains intact.
    assert providers.provider_by_id("anthropic") is not None
    assert providers.provider_for("https://api.anthropic.com/v1").id == "anthropic"


def test_policy_copy_is_opt_in_in_english_and_spanish():
    view = (Path(__file__).resolve().parents[1] / "pedacito" / "gui" /
            "static" / "views" / "settings_policy.js").read_text(encoding="utf-8")
    exact = ("Explicit profile (default — uses the model you pick). "
             "Policy modes below are optional automatic routing tools.")
    assert exact in view
    assert "No policy mode configured (legacy routing)" not in view
    for code, needle in (("en", exact),
                         ("es", "Perfil explícito"),
                         ("fr", "Profil explicite"),
                         ("de", "Explizites Profil"),
                         ("pt-br", "Perfil explícito"),
                         ("ja", "明示プロファイル"),
                         ("zh", "显式配置")):
        catalog = json.loads((Path(__file__).resolve().parents[1] /
                              "pedacito" / "locales" /
                              f"{code}.json").read_text(encoding="utf-8"))
        assert needle in catalog["settings.policy.explicit_profile_note"]


def test_hosted_wizard_existing_config_matches_normalized_profile(tmp_path):
    """Re-running hosted setup with a trailing-slash URL must find the
    existing model-named profile instead of defaulting to the first table."""
    target = tmp_path / "config.toml"
    target.write_text(
        '[profiles.zzz-first]\n'
        'base_url = "https://api.openai.com/v1"\n'
        'model = "gpt-5.4"\n'
        'tier = "hosted"\n\n'
        '[profiles.mistral]\n'
        'base_url = "https://api.mistral.ai/v1"\n'
        'model = "mistral-large-latest"\n'
        'tier = "hosted"\n', encoding="utf-8")
    ok, name, err = setup_wizard._write_hosted_config(
        target, base_url="https://api.mistral.ai/v1/",
        model="mistral-large-latest", provider="mistral",
        api_key_env="MISTRAL_API_KEY", api_key_ref="", credential=None)
    assert ok and not err and name == "mistral"
    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    assert parsed["default_profile"] == "mistral"
    assert list(parsed["profiles"]).count("mistral") == 1


def test_rescan_and_reuse_refuse_base_url_override(gui, monkeypatch):
    srv, base = _hosted_server()
    monkeypatch.setenv("RESCAN_TEST_KEY", "sk-good")
    try:
        _write_cfg(gui,
            'default_profile = "model-a"\n\n'
            '[profiles.model-a]\n'
            f'base_url = "{base}"\n'
            'model = "model-a"\n'
            'provider = "mistral"\n'
            'api_key_env = "RESCAN_TEST_KEY"\n'
            'tier = "hosted"\n')
        before = gui.cfg_path.read_text(encoding="utf-8")
        st, body = gui.post("/api/providers/rescan", {
            "profile": "model-a", "base_url": "http://127.0.0.1:1/v1"})
        assert st == 400 and body["ok"] is False
        assert "saved profile base_url" in body["detail"]
        st, body = gui.post("/api/providers/import", {
            "reuse_profile": "model-a",
            "base_url": "http://127.0.0.1:1/v1",
            "models": [{"model": "model-b", "profile_name": "model-b"}]})
        assert st == 400 and body["ok"] is False
        assert "saved profile base_url" in body["detail"]
        assert gui.cfg_path.read_text(encoding="utf-8") == before
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_provider_rescan_without_default_selects_first(tmp_path, monkeypatch):
    srv, base = _hosted_server()
    monkeypatch.setenv("RESCAN_TEST_KEY", "sk-good")
    cfgfile = tmp_path / "config.toml"
    cfgfile.write_text(
        '[profiles.model-a]\n'
        f'base_url = "{base}"\n'
        'model = "model-a"\n'
        'provider = "mistral"\n'
        'api_key_env = "RESCAN_TEST_KEY"\n'
        'tier = "hosted"\n', encoding="utf-8")
    try:
        rc = cli.main([
            "models", "scan", "--provider", "mistral", "--yes",
            "--calibrate", "none", "--config", str(cfgfile)])
        assert rc == 0
        parsed = tomllib.loads(cfgfile.read_text(encoding="utf-8"))
        assert parsed["default_profile"] == "model-a"
        assert "model-b" in parsed["profiles"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_reuse_import_preserves_custom_provider_label(gui):
    _write_cfg(gui,
        'default_profile = "claude-main"\n\n'
        '[profiles.claude-main]\n'
        'base_url = "https://api.anthropic.com/v1"\n'
        'model = "claude-sonnet-4-5"\n'
        'provider = "anthropic"\n'
        'api_key_env = "ANTHROPIC_API_KEY"\n'
        'tier = "hosted"\n')
    st, body = gui.post("/api/providers/import", {
        "reuse_profile": "claude-main",
        "models": [{"model": "claude-haiku-4-5", "profile_name": "claude-haiku"}]})
    assert st == 200 and "claude-haiku" in body["imported"]
    parsed = tomllib.loads(gui.cfg_path.read_text(encoding="utf-8"))
    assert parsed["profiles"]["claude-haiku"]["provider"] == "anthropic"
    assert parsed["profiles"]["claude-haiku"]["api_key_env"] == "ANTHROPIC_API_KEY"
    assert parsed["default_profile"] == "claude-main"


def test_model_profile_name_collision_and_edges():
    assert config_editor.model_profile_name("org/Qwen3.8:latest") == "qwen3_8"
    taken = {"qwen3_8"}
    assert config_editor.model_profile_name("Qwen3.8", taken) == "qwen3_8_2"
    assert config_editor.model_profile_name("") == "model"
