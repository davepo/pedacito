"""Managed team policy and secret-free shared model packs."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import model_packs, policy, security, team_policy  # noqa: E402
from pedacito.config.schema import Config, EXEC_FIELDS  # noqa: E402


def _managed_file(tmp_path, monkeypatch, content):
    path = tmp_path / "managed_policy.toml"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setenv("PEDACITO_MANAGED_POLICY", str(path))
    return path


def test_managed_policy_path_override_and_toml_loading(tmp_path, monkeypatch):
    path = _managed_file(
        tmp_path, monkeypatch,
        '[policy]\npermission_mode = "plan"\napproval_policy = "never"\n')
    assert team_policy.managed_policy_path() == path
    assert team_policy.load_managed_policy()["policy"]["permission_mode"] == "plan"


def test_managed_mode_and_allow_flags_cannot_be_loosened(tmp_path, monkeypatch):
    _managed_file(
        tmp_path, monkeypatch,
        'permission_mode = "danger"\n'
        '[capabilities]\nallow_shell = false\n')
    cfg = SimpleNamespace(
        permission_mode="danger", approval_policy="auto-classified",
        sandbox=False, sandbox_strict=False)
    engine = policy.PolicyEngine(cfg, root=tmp_path, policy_doc={})
    assert engine.mode == "danger"
    decision = engine.evaluate("run", "python -m pytest")
    assert decision.decision == "deny"
    assert decision.matched_rule == "managed_policy:capability"
    # A child with a more permissive-shaped config still inherits the managed
    # ceiling and can only tighten the parent's policy.
    cfg.permission_mode = "danger"
    child = engine.child_policy(role="builder")
    assert child.evaluate("run", "python -m pytest").decision == "deny"
    assert engine.child_policy(role="explore").mode == "plan"


def test_managed_path_and_command_allow_lists_are_hard_bounds(tmp_path, monkeypatch):
    _managed_file(
        tmp_path, monkeypatch,
        'permission_mode = "workspace-write"\n'
        '[paths]\nallow = ["src/**"]\ndeny = ["src/generated/**"]\n'
        '[commands]\nallow = ["pytest *", "ruff *"]\n')
    cfg = SimpleNamespace(
        permission_mode="workspace-write", approval_policy="ask",
        sandbox=False, sandbox_strict=False)
    engine = policy.PolicyEngine(cfg, root=tmp_path, policy_doc={})
    assert engine.evaluate("write", "src/main.py").decision == "allow"
    assert engine.evaluate("write", "docs/guide.md").decision == "deny"
    assert engine.evaluate("write", "src/generated/file.py").decision == "deny"
    assert engine.evaluate("run", "pytest -q").decision == "allow"
    assert engine.evaluate("run", "python tool.py").decision == "deny"


def test_malformed_managed_policy_fails_closed(tmp_path, monkeypatch):
    _managed_file(tmp_path, monkeypatch, "[policy\npermission_mode =")
    cfg = SimpleNamespace(
        permission_mode="danger", approval_policy="ask",
        sandbox=False, sandbox_strict=False)
    engine = policy.PolicyEngine(cfg, root=tmp_path, policy_doc={})
    assert engine.evaluate("write", "a.py").decision == "deny"
    assert engine.evaluate("read", "a.py").decision == "allow"


def test_otel_config_fields_are_trust_gated_and_in_templates():
    cfg = Config()
    for name in ("otel_enabled", "otel_endpoint", "otel_headers_env",
                 "otel_include_prompts"):
        assert hasattr(cfg, name)
        assert name in EXEC_FIELDS
    from pedacito.config.templates import REFERENCE_TEMPLATE, TEMPLATE
    for name in ("otel_enabled", "otel_endpoint", "otel_headers_env",
                 "otel_include_prompts"):
        assert name in TEMPLATE
        assert name in REFERENCE_TEMPLATE


def test_export_strips_credentials_and_writes_scrubbed_pack(tmp_path):
    raw_key = "sk-proj-" + "Z" * 36
    cfg = SimpleNamespace(
        profiles={
            "local": {
                "base_url": "http://127.0.0.1:1234/v1",
                "model": "local-model",
                "api_key": raw_key,
                "api_key_keyring": "pedacito/account",
                "api_key_env": "MODEL_API_KEY",
                "provider": "local",
            }
        },
        active_profile="local",
        base_url="",
    )
    destination = model_packs.export_model_pack(
        cfg, "portable", [], tmp_path / "portable.json")
    payload = json.loads(destination.read_text(encoding="utf-8"))
    body = payload["profiles"]["local"]
    assert "api_key" not in body
    assert "api_key_keyring" not in body
    assert body["api_key_env"] == "MODEL_API_KEY"
    serialized = destination.read_text(encoding="utf-8")
    assert raw_key not in serialized
    assert not security.scan_text_for_secrets(serialized)


def test_import_strips_empty_api_keys_but_refuses_raw_secret_values(tmp_path):
    raw_key = "sk-proj-" + "Q" * 36
    path = tmp_path / "pack.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "name": "shared",
        "description": "portable",
        "profiles": {
            "fast": {
                "base_url": "http://localhost:1234/v1",
                "model": "tiny-model",
                "api_key": "",
                "api_key_keyring": "",
            }
        },
        "cards": {},
    }), encoding="utf-8")
    pack = model_packs.import_model_pack(path)
    assert "api_key" not in pack.profiles["fast"]
    assert "api_key_keyring" not in pack.profiles["fast"]

    credential_bearing = tmp_path / "credential-bearing.json"
    credential_bearing.write_text(json.dumps({
        "schema_version": 1,
        "name": "credential-bearing",
        "description": "portable",
        "profiles": {
            "fast": {
                "base_url": "http://localhost:1234/v1",
                "model": "tiny-model",
                "api_key": raw_key,
            }
        },
        "cards": {},
    }), encoding="utf-8")
    with pytest.raises(model_packs.ModelPackError, match="raw secret"):
        model_packs.import_model_pack(credential_bearing)

    keyring_bearing = tmp_path / "keyring-bearing.json"
    keyring_bearing.write_text(json.dumps({
        "schema_version": 1,
        "name": "keyring-bearing",
        "description": "portable",
        "profiles": {"fast": {"api_key_keyring": "pedacito/local"}},
        "cards": {},
    }), encoding="utf-8")
    with pytest.raises(model_packs.ModelPackError, match="raw secret"):
        model_packs.import_model_pack(keyring_bearing)

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({
        "schema_version": 1, "name": "bad", "description": raw_key,
        "profiles": {}, "cards": {},
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="raw secret"):
        model_packs.import_model_pack(bad)


def test_import_apply_merges_profiles_and_cards_atomically(tmp_path, monkeypatch):
    from pedacito import config

    user_config = tmp_path / "config.toml"
    monkeypatch.setattr(config, "USER_CONFIG", user_config)
    pack_path = tmp_path / "apply.json"
    pack_path.write_text(json.dumps({
        "schema_version": 1,
        "name": "team",
        "description": "shared models",
        "profiles": {
            "team-small": {
                "base_url": "http://127.0.0.1:1234/v1",
                "model": "small-model",
            }
        },
        "cards": {
            "http://127.0.0.1:1234/v1|small-model": {
                "key": "http://127.0.0.1:1234/v1|small-model",
                "model": "small-model",
                "choices": {"prompt_pack": "tiny"},
            }
        },
    }), encoding="utf-8")
    result = model_packs.import_model_pack(pack_path, apply=True)
    assert result.name == "team"
    text = user_config.read_text(encoding="utf-8")
    assert "[profiles.team-small]" in text
    cards_path = user_config.parent / "model_cards.json"
    assert json.loads(cards_path.read_text(encoding="utf-8"))[
        "http://127.0.0.1:1234/v1|small-model"]["model"] == "small-model"


def test_cli_parser_exposes_model_pack_commands():
    from pedacito.cli.parser import build_parser

    args = build_parser("en").parse_args([
        "models", "pack", "export", "team", "--pack-profile", "fast",
        "--out", "team.json",
    ])
    assert args.action == "pack"
    assert args.target == "export"
    assert args.pack_target == "team"
    assert args.pack_profile == ["fast"]
    assert args.out == "team.json"
