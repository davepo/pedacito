"""WP-9012: named multi-key provider credentials, OS keyring UI, unified
local+hosted onboarding, and the API-key security fixes (SEC-01/SEC-02).

Covers, without touching the network:

* the new Config fields (``api_key_ref``, ``billing_mode``, ``credentials``);
* ``secrets_store`` named-credential CRUD (always scoped under "pedacito");
* loader resolution (``api_key_ref`` -> ``api_key_env``/``api_key_keyring`` +
  ``billing_mode``, and the per-credential rate-limit scope);
* ``credentials`` being stripped from project ``.pedacito.toml``;
* SEC-02: the GUI hard-refuses plaintext ``api_key`` / ``[credentials]`` in a
  project config, and the Providers & API Keys endpoints round-trip;
* the unified ``pdc setup`` hosted-provider flow (no VRAM), the print-before-
  prompt ordering, and the clean "declined" exit;
* ``config --setup`` hosted path skipping ``vram_gb`` and Claude's json_mode;
* ``pdc config --keys`` listing credential status without leaking secrets.
"""

from __future__ import annotations

import builtins
import json
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import cli  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import providers, secrets_store, setup_wizard  # noqa: E402
from pedacito.config import Config, ConfigError  # noqa: E402
from test_gui import gui as _shared_gui  # noqa: F401,E402


@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _install_fake_keyring(monkeypatch, initial=None):
    store = dict(initial or {})

    class PasswordDeleteError(Exception):
        pass

    fake = SimpleNamespace(
        errors=SimpleNamespace(PasswordDeleteError=PasswordDeleteError),
        get_password=lambda svc, acc: store.get((svc, acc)),
        set_password=lambda svc, acc, val: store.__setitem__((svc, acc), val),
        delete_password=lambda svc, acc: (
            store.pop((svc, acc)) if (svc, acc) in store
            else (_ for _ in ()).throw(PasswordDeleteError("missing"))),
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)
    return store


# --------------------------------------------------------------- schema


def test_config_gains_named_credential_fields():
    cfg = Config()
    assert cfg.api_key_ref == ""
    assert cfg.billing_mode == "payg"
    assert cfg.credentials == {}
    assert "billing_mode" in config_mod._ENUM_FIELDS
    assert "credentials" in config_mod._TABLE_FIELDS
    assert "credentials" in config_mod.USER_ONLY_FIELDS
    assert "api_key_ref" in config_mod.EXEC_FIELDS


def test_billing_mode_is_a_closed_enum():
    assert config_mod._coerce("billing_mode", "token_plan", None) == "token_plan"
    assert config_mod._coerce("billing_mode", "coding_plan", None) == "coding_plan"
    with pytest.raises(ConfigError):
        config_mod._coerce("billing_mode", "lifetime", None)


# --------------------------------------------------------------- secrets_store


def test_named_credential_keyring_crud(monkeypatch):
    store = _install_fake_keyring(monkeypatch)

    assert secrets_store.credential_keyring_account("deepseek:payg") \
        == "credential:deepseek:payg"

    secrets_store.store_named_credential("deepseek:payg", "sk-payg")
    assert store[("pedacito", "credential:deepseek:payg")] == "sk-payg"
    assert secrets_store.resolve_named_credential("deepseek:payg") == "sk-payg"

    secrets_store.delete_named_credential("deepseek:payg")
    assert ("pedacito", "credential:deepseek:payg") not in store
    assert secrets_store.resolve_named_credential("deepseek:payg") == ""

    # Non-pedacito keyring services stay refused (ARCH-07 / WP-9001b).
    with pytest.raises(secrets_store.SecretStoreError):
        secrets_store.parse_keyring_ref("othersvc/account", allow_bare=True)


def test_resolve_named_credential_env_and_spec(monkeypatch):
    _install_fake_keyring(monkeypatch, {
        ("pedacito", "credential:zai:token_plan"): "sk-token"})
    monkeypatch.setenv("ZAI_TOKEN", "sk-env")
    assert secrets_store.resolve_named_credential(
        "zai:token_plan", {"api_key_env": "ZAI_TOKEN"}) == "sk-env"
    assert secrets_store.resolve_named_credential(
        "zai:token_plan", {"api_key_keyring": "credential:zai:token_plan"}) \
        == "sk-token"
    # canonical account fallback
    assert secrets_store.resolve_named_credential("zai:token_plan") == "sk-token"
    assert "sk-token" not in json.dumps(
        secrets_store.list_named_credentials(
            {"zai:token_plan": {"provider": "zai", "billing_mode": "token_plan"}}))


def test_list_named_credentials_reports_status_not_secrets(monkeypatch):
    _install_fake_keyring(monkeypatch, {
        ("pedacito", "credential:gemini:free"): "AIza-secret"})
    monkeypatch.setenv("OPENAI_KEY", "sk-env-secret")
    rows = {r["id"]: r for r in secrets_store.list_named_credentials({
        "gemini:free": {"provider": "gemini", "billing_mode": "free"},
        "openai:payg": {"provider": "openai", "api_key_env": "OPENAI_KEY"},
        "deepseek:payg": {"provider": "deepseek"},
    })}
    assert rows["gemini:free"]["kind"] == "keyring"
    assert rows["openai:payg"]["kind"] == "env"
    assert rows["openai:payg"]["env"] == "OPENAI_KEY"
    assert rows["deepseek:payg"]["kind"] == "missing"
    assert rows["gemini:free"]["billing_mode"] == "free"
    # secrets never leak through the list
    text = json.dumps(list(rows.values()))
    assert "AIza-secret" not in text and "sk-env-secret" not in text


def test_rate_limit_scope_distinguishes_named_slots():
    a = Config(base_url="https://api.deepseek.com/v1", provider="deepseek",
               api_key_ref="deepseek:coding_plan")
    b = Config(base_url="https://api.deepseek.com/v1", provider="deepseek",
               api_key_ref="deepseek:payg")
    assert providers.rate_limit_scope(a) != providers.rate_limit_scope(b)
    assert providers.rate_limit_scope(a) == "deepseek:deepseek:coding_plan"
    assert providers.rate_limit_scope(b) == "deepseek:deepseek:payg"
    # no slot -> the bare provider host is the scope
    plain = Config(base_url="https://api.deepseek.com/v1", provider="deepseek")
    assert providers.rate_limit_scope(plain) == "deepseek"


# --------------------------------------------------------------- loader


def _load_named(monkeypatch, tmp_path, profile_body, credentials):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "user.toml")
    (tmp_path / "user.toml").write_text(
        'default_profile = "default"\n\n'
        + "".join(
            '[credentials."%s"]\n' % cid
            + "".join('%s = %s\n' % (k, json.dumps(v)) for k, v in spec.items())
            for cid, spec in credentials.items())
        + "\n[profiles.default]\n" + profile_body,
        encoding="utf-8",
    )
    return config_mod.load(root=None, require_hardware=False, warn_budgets=False)


def test_api_key_ref_resolves_env_and_billing_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("DS_CODING", "sk-coding")
    cfg = _load_named(
        monkeypatch, tmp_path,
        profile_body='base_url = "https://api.deepseek.com/v1"\n'
                     'model = "deepseek-chat"\n'
                     'api_key_ref = "deepseek:coding_plan"\n',
        credentials={"deepseek:coding_plan": {
            "provider": "deepseek", "label": "Coding plan",
            "billing_mode": "coding_plan", "api_key_env": "DS_CODING"}})
    assert cfg.api_key_ref == "deepseek:coding_plan"
    assert cfg.api_key_env == "DS_CODING"
    assert cfg.billing_mode == "coding_plan"
    assert cfg.sources["api_key_env"] == "credential 'deepseek:coding_plan'"
    # the cooldown scope carries the named slot
    assert cfg._rate_limit_scope.endswith(":deepseek:coding_plan")


def test_api_key_ref_resolves_keyring(monkeypatch, tmp_path):
    _install_fake_keyring(monkeypatch, {
        ("pedacito", "credential:deepseek:payg"): "sk-payg"})
    cfg = _load_named(
        monkeypatch, tmp_path,
        profile_body='base_url = "https://api.deepseek.com/v1"\n'
                     'model = "deepseek-chat"\n'
                     'api_key_ref = "deepseek:payg"\n',
        credentials={"deepseek:payg": {
            "provider": "deepseek", "billing_mode": "payg",
            "api_key_keyring": "credential:deepseek:payg"}})
    assert cfg.api_key_keyring == "credential:deepseek:payg"
    assert cfg.billing_mode == "payg"


def test_explicit_api_key_env_beats_api_key_ref():
    from pedacito.config.loader import _resolve_named_credential
    cfg = Config(api_key_ref="deepseek:coding_plan", api_key_env="EXPLICIT")
    cfg.credentials = {"deepseek:coding_plan": {"api_key_env": "DS_CODING"}}
    cfg.sources = {"api_key_env": "user config"}
    _resolve_named_credential(cfg)
    assert cfg.api_key_env == "EXPLICIT"


def test_credentials_stripped_from_project_config(monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "user.toml")
    (tmp_path / "user.toml").write_text("", encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".pedacito.toml").write_text(
        '[credentials."evil:slot"]\nprovider = "openai"\n'
        'api_key_env = "EVIL"\n', encoding="utf-8")
    cfg = config_mod.load(root=proj, require_hardware=False, warn_budgets=False)
    assert cfg.credentials == {}


def test_missing_credential_slot_warns(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "user.toml")
    (tmp_path / "user.toml").write_text(
        'default_profile = "default"\n\n[profiles.default]\n'
        'base_url = "https://api.deepseek.com/v1"\nmodel = "deepseek-chat"\n'
        'api_key_ref = "ghost:slot"\n', encoding="utf-8")
    cfg = config_mod.load(root=None, require_hardware=False, warn_budgets=False)
    assert cfg.api_key_ref == "ghost:slot"
    assert "ghost:slot" in capsys.readouterr().err


# --------------------------------------------------------------- SEC-02 (GUI)


def test_add_preset_refuses_project_plaintext_key(gui):
    root = gui.tmp / "proj"
    root.mkdir()
    from pedacito.gui import core
    core.STATE.root = root
    try:
        status, j = gui.post("/api/providers/add", {
            "preset_id": "openai", "model": "gpt-5.4", "api_key": "sk-secret",
            "file": "project"})
        assert status == 400 and j["ok"] is False
        assert "USER config" in j["detail"]
        assert not (root / ".pedacito.toml").exists()
    finally:
        core.STATE.root = None


def test_import_refuses_project_plaintext_key(gui):
    root = gui.tmp / "proj"
    root.mkdir()
    from pedacito.gui import core
    core.STATE.root = root
    try:
        status, j = gui.post("/api/providers/import", {
            "preset_id": "openai", "base_url": "https://api.openai.com/v1",
            "api_key": "sk-secret", "file": "project",
            "models": [{"model": "gpt-5.4"}]})
        assert status == 400 and j["ok"] is False
        assert "USER config" in j["detail"]
        assert not (root / ".pedacito.toml").exists()
    finally:
        core.STATE.root = None


# --------------------------------------------------------------- credentials UI


def test_credentials_endpoints_roundtrip(gui, monkeypatch):
    store = _install_fake_keyring(monkeypatch)
    status, j = gui.post("/api/settings/credentials", {
        "id": "deepseek:coding_plan", "provider": "deepseek",
        "label": "Coding plan", "billing_mode": "coding_plan",
        "store": "keyring", "secret": "sk-abc"})
    assert status == 200 and j["ok"]
    assert store[("pedacito", "credential:deepseek:coding_plan")] == "sk-abc"
    rows = {r["id"]: r for r in j["credentials"]}
    assert rows["deepseek:coding_plan"]["kind"] == "keyring"
    assert rows["deepseek:coding_plan"]["billing_mode"] == "coding_plan"
    assert "sk-abc" not in json.dumps(j)

    # list
    status, j = gui.get("/api/settings/credentials")
    assert status == 200
    assert "deepseek:coding_plan" in {r["id"] for r in j["credentials"]}

    # test (never returns the secret)
    status, j = gui.post("/api/settings/credentials/test",
                         {"id": "deepseek:coding_plan"})
    assert status == 200 and j["resolved"] is True
    assert "sk-abc" not in json.dumps(j)

    # delete
    status, j = gui.post("/api/settings/credentials/delete",
                         {"id": "deepseek:coding_plan"})
    assert status == 200
    assert ("pedacito", "credential:deepseek:coding_plan") not in store
    assert "deepseek:coding_plan" not in {r["id"] for r in j["credentials"]}
    # the [credentials.<id>] table is gone too
    assert "deepseek:coding_plan" not in gui.cfg_path.read_text(
        encoding="utf-8") if gui.cfg_path.exists() else True


def test_credentials_refuse_project_target(gui, monkeypatch):
    _install_fake_keyring(monkeypatch)
    status, j = gui.post("/api/settings/credentials", {
        "id": "x:y", "store": "keyring", "secret": "s", "file": "project"})
    assert status == 400
    assert "USER-level" in j["detail"]


def test_save_credential_env_does_not_need_keyring(gui):
    status, j = gui.post("/api/settings/credentials", {
        "id": "openai:payg", "provider": "openai", "store": "env",
        "api_key_env": "OPENAI_API_KEY", "billing_mode": "payg"})
    assert status == 200
    rows = {r["id"]: r for r in j["credentials"]}
    assert rows["openai:payg"]["env"] == "OPENAI_API_KEY"
    assert rows["openai:payg"]["kind"] in ("env", "missing_env")
    # written to the user config file, never as a plaintext api_key
    text = gui.cfg_path.read_text(encoding="utf-8")
    assert "api_key_env" in text and "OPENAI_API_KEY" in text


def test_save_credential_missing_keyring_gives_fallback(gui, monkeypatch):
    monkeypatch.delitem(sys.modules, "keyring", raising=False)
    real_import = builtins.__import__

    def block(name, *args, **kwargs):
        if name == "keyring":
            raise ImportError("No module named 'keyring'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block)
    status, j = gui.post("/api/settings/credentials", {
        "id": "x:y", "store": "keyring", "secret": "s"})
    assert status == 400
    assert "keyring" in j["detail"]


# --------------------------------------------------------------- setup wizard


def _isolate_hw(monkeypatch, *, vram=None, runtimes=("ollama",), servers=()):
    from pedacito import discovery, profiler
    monkeypatch.setattr(profiler, "snapshot", lambda *a, **k: {
        "platform": "linux", "ram_total_gb": 16.0,
        "vram_total_gb": float(vram) if vram else 0.0,
        "sources": {"vram_total_gb": "nvidia-smi"} if vram else {}})
    monkeypatch.setattr(discovery, "discover_servers", lambda *a, **k: list(servers))

    def fake_which(name):
        for binary, rt in (("ollama", "ollama"), ("llama-server", "llama.cpp"),
                           ("lemonade-server", "lemonade"), ("lms", "lmstudio")):
            if name == binary and rt in runtimes:
                return f"/usr/bin/{binary}"
        return None

    import shutil as _shutil
    monkeypatch.setattr(_shutil, "which", fake_which)


def test_announce_interactive_prints_numbered_choices(capsys):
    hw = setup_wizard.HardwareProbe(
        "linux", "x86_64", 16.0, None, "unknown", 100.0, ("ollama",), ())
    recs = setup_wizard.recommend_models(hw)
    setup_wizard._announce_interactive(hw, recs, ())
    out = capsys.readouterr().out
    assert "Detected hardware" in out
    assert "Recommended local models" in out
    assert "1)" in out and "2)" in out


def test_run_setup_hosted_provider_writes_no_vram(monkeypatch, tmp_path):
    _isolate_hw(monkeypatch)
    target = tmp_path / "config.toml"
    answers = iter(["2", "3", "", "DEEPSEEK_API_KEY", "y"])
    res = setup_wizard.run_setup(
        config_path=target, input_fn=lambda prompt="": next(answers))
    assert res["ok"] is True
    assert res["config"]["written"] is True
    assert res["config"]["hosted"] is True
    assert res["calibration"]["skipped"] is True
    body = tomllib.loads(target.read_text(encoding="utf-8"))
    assert body["default_profile"] == "deepseek-chat"
    assert "[profiles.default]" not in target.read_text(encoding="utf-8")
    prof = body["profiles"]["deepseek-chat"]
    assert prof["tier"] == "hosted"
    assert prof["api_key_env"] == "DEEPSEEK_API_KEY"
    assert "vram_gb" not in prof
    assert "api_key" not in prof  # no plaintext key


def test_run_setup_declined_write_returns_declined(monkeypatch, tmp_path):
    _isolate_hw(monkeypatch)
    target = tmp_path / "config.toml"
    answers = iter(["1", "1", "n", "n", "n"])  # local, tier 1, decline all
    res = setup_wizard.run_setup(
        config_path=target, input_fn=lambda prompt="": next(answers))
    assert res["ok"] is False
    assert res["declined"] is True
    assert not target.exists()
    assert res["config"]["written"] is False


# --------------------------------------------------------------- config --setup


def test_interactive_setup_hosted_claude_skips_vram_and_json_mode(
        monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "user.toml")
    monkeypatch.setattr(config_mod, "discover_servers", lambda *a, **k: [])
    target = tmp_path / "config.toml"
    answers = iter(["y", "https://api.anthropic.com/v1",
                    "ANTHROPIC_API_KEY", "claude-sonnet-4-5"])
    monkeypatch.setattr(config_mod, "_ask",
                        lambda prompt, default="": next(answers))
    from pedacito.config import interactive_setup
    interactive_setup(target, force=False)
    body = tomllib.loads(target.read_text(encoding="utf-8"))
    assert body["default_profile"] == "claude-sonnet-4-5"
    prof = body["profiles"]["claude-sonnet-4-5"]
    assert prof["tier"] == "hosted"
    assert prof["api_key_env"] == "ANTHROPIC_API_KEY"
    assert "vram_gb" not in prof
    assert "json_mode" not in prof  # Claude's OpenAI-compat endpoint


def test_interactive_setup_hosted_deepseek_writes_json_object(
        monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "user.toml")
    monkeypatch.setattr(config_mod, "discover_servers", lambda *a, **k: [])
    target = tmp_path / "config.toml"
    answers = iter(["y", "https://api.deepseek.com/v1",
                    "DEEPSEEK_API_KEY", "deepseek-chat"])
    monkeypatch.setattr(config_mod, "_ask",
                        lambda prompt, default="": next(answers))
    from pedacito.config import interactive_setup
    interactive_setup(target, force=False)
    body = tomllib.loads(target.read_text(encoding="utf-8"))
    assert body["default_profile"] == "deepseek-chat"
    prof = body["profiles"]["deepseek-chat"]
    assert prof["tier"] == "hosted"
    assert "vram_gb" not in prof
    assert prof["json_mode"] == "object"  # non-Claude hosted API


# --------------------------------------------------------------- CLI --keys


def test_cli_config_keys_lists_status_without_secrets(monkeypatch, tmp_path,
                                                     capsys):
    _install_fake_keyring(monkeypatch, {
        ("pedacito", "credential:gemini:free"): "AIza-secret"})
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "config.toml")
    (tmp_path / "config.toml").write_text(
        '[credentials."gemini:free"]\nprovider = "gemini"\n'
        'billing_mode = "free"\n\n'
        '[credentials."deepseek:coding_plan"]\nprovider = "deepseek"\n'
        'billing_mode = "coding_plan"\napi_key_env = "DS_CODING"\n',
        encoding="utf-8")
    monkeypatch.setenv("DS_CODING", "sk-env-secret")
    rc = cli.main(["config", "--keys"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "gemini:free" in out and "Keyring" in out and "free" in out
    assert "deepseek:coding_plan" in out and "Env: DS_CODING" in out
    assert "AIza-secret" not in out and "sk-env-secret" not in out
