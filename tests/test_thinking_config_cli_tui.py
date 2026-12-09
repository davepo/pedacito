"""WP-8603a: Config schema, CLI --think/profile:level, and TUI /think tests.

Hermetic and offline (no real model server, no network).
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod  # noqa: E402
from pedacito import thinking  # noqa: E402
from pedacito.cli import dispatch  # noqa: E402
from pedacito.cli.parser import build_parser  # noqa: E402
from pedacito.config import Config, ConfigError  # noqa: E402
from pedacito.llm.thinking_wire import resolve_requested_thinking_level  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402


def _write_cfg(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def _load(tmp_path: Path, body: str, *, profile: str | None = None,
          use_env: bool = False) -> Config:
    path = _write_cfg(tmp_path, body)
    return config_mod.load(
        explicit=path,
        use_env=use_env,
        profile=profile,
        require_hardware=False,
        warn_budgets=False,
    )


# --------------------------------------------------------------------------- #
# 1. Config schema, validation, profile overrides & backwards compatibility
# --------------------------------------------------------------------------- #

def test_config_defaults_and_fields():
    cfg = Config()
    assert cfg.thinking_level == "default"
    assert cfg.max_thinking_level == "high"
    assert cfg.allow_orchestrator_thinking_override is True
    assert "thinking_level" in config_mod._FIELDS
    assert "max_thinking_level" in config_mod._FIELDS
    assert "allow_orchestrator_thinking_override" in config_mod._FIELDS


@pytest.mark.parametrize("raw,expected", [
    ("default", "default"),
    ("auto", "default"),
    ("off", "off"),
    ("none", "off"),
    ("on", "on"),
    ("minimal", "low"),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
    ("max", "xhigh"),
    ("xhigh", "xhigh"),
])
def test_thinking_level_coercion_and_aliases(tmp_path, raw, expected):
    cfg = _load(tmp_path, f'[universal]\nthinking_level = "{raw}"\n')
    assert cfg.thinking_level == expected


def test_max_thinking_level_allows_xhigh_over_default_max_effort(tmp_path):
    cfg = _load(tmp_path, '[universal]\nmax_thinking_level = "xhigh"\nthinking_level = "xhigh"\n')
    assert cfg.max_thinking_level == "xhigh"
    assert resolve_requested_thinking_level(cfg) == "xhigh"


def test_thinking_level_invalid_and_non_str_rejected(tmp_path):
    with pytest.raises(ConfigError, match="thinking_level"):
        _load(tmp_path, '[universal]\nthinking_level = "turbo"\n')
    with pytest.raises(ConfigError, match="thinking_level"):
        _load(tmp_path, "[universal]\nthinking_level = true\n")
    with pytest.raises(ConfigError, match="max_thinking_level"):
        _load(tmp_path, '[universal]\nmax_thinking_level = "default"\n')
    with pytest.raises(ConfigError, match="allow_orchestrator_thinking_override"):
        _load(tmp_path, '[universal]\nallow_orchestrator_thinking_override = "yes"\n')


def test_legacy_config_compatibility_preserved(tmp_path):
    cfg_off = _load(tmp_path, "[universal]\ndisable_thinking = true\n")
    assert cfg_off.thinking_level == "default"
    assert resolve_requested_thinking_level(cfg_off) == "off"

    cfg_eff = _load(tmp_path, '[universal]\nreasoning_effort = "low"\nmax_effort_level = "medium"\n')
    assert resolve_requested_thinking_level(cfg_eff) == "low"
    assert resolve_requested_thinking_level(cfg_eff, thinking_level="high") == "medium"

    cfg_unified_off = _load(tmp_path, '[universal]\nthinking_level = "off"\n')
    assert cfg_unified_off.disable_thinking is True


def test_profile_and_env_overrides(tmp_path, monkeypatch):
    toml = (
        '[profiles.p1]\n'
        'base_url = "https://api.openai.com/v1"\n'
        'model = "gpt-5"\n'
        'thinking_level = "xhigh"\n'
        'max_thinking_level = "xhigh"\n'
        'allow_orchestrator_thinking_override = false\n'
    )
    cfg = _load(tmp_path, toml, profile="p1")
    assert cfg.thinking_level == "xhigh"
    assert cfg.max_thinking_level == "xhigh"
    assert cfg.allow_orchestrator_thinking_override is False

    monkeypatch.setenv("PEDACITO_THINKING_LEVEL", "low")
    monkeypatch.setenv("PEDACITO_ALLOW_ORCHESTRATOR_THINKING_OVERRIDE", "true")
    cfg_env = _load(tmp_path, toml, profile="p1", use_env=True)
    assert cfg_env.thinking_level == "low"
    assert cfg_env.allow_orchestrator_thinking_override is True


# --------------------------------------------------------------------------- #
# 2. Inline `profile:level` & `model:tag` preservation
# --------------------------------------------------------------------------- #

def test_parse_inline_thinking_preserves_ollama_tags_and_urls():
    cases = {
        "qwen3:32b": ("qwen3:32b", ""),
        "llama3:latest": ("llama3:latest", ""),
        "Qwen4-35B:latest": ("Qwen4-35B:latest", ""),
        "deepseek-r1:14b-q4": ("deepseek-r1:14b-q4", ""),
        "https://example.test/model:high": ("https://example.test/model:high", ""),
        "qwen3:32b:low": ("qwen3:32b", "low"),
        "deepseek:off": ("deepseek", "off"),
        "gemini:high": ("gemini", "high"),
        "local:low": ("local", "low"),
        "profile:xhigh": ("profile", "xhigh"),
        "profile:on": ("profile", "on"),
        "profile:default": ("profile", "default"),
        "profile:minimal": ("profile", "low"),
        "profile:max": ("profile", "xhigh"),
        "profile:none": ("profile", "off"),
    }
    for raw, expected in cases.items():
        assert thinking.parse_inline_thinking(raw) == expected, raw


def test_load_profile_inline_level_and_dispatch(tmp_path, monkeypatch):
    cfg_path = _write_cfg(
        tmp_path,
        '[profiles.deepseek]\n'
        'base_url = "https://api.deepseek.com/v1"\n'
        'model = "deepseek-reasoner"\n'
        '[profiles.gemini]\n'
        'base_url = "https://generativelanguage.googleapis.com/v1beta"\n'
        'provider = "gemini"\n'
        'model = "gemini-3-pro"\n'
        'max_thinking_level = "xhigh"\n'
        '[profiles.local]\n'
        'base_url = "http://127.0.0.1:11434/v1"\n'
        'model = "qwen3:32b"\n'
        'vram_gb = 24\n',
    )

    cfg_ds = config_mod.load(explicit=cfg_path, profile="deepseek:off",
                             use_env=False, require_hardware=False)
    assert cfg_ds.active_profile == "deepseek"
    assert cfg_ds.thinking_level == "off"
    assert cfg_ds.disable_thinking is True

    cfg_gem = config_mod.load(explicit=cfg_path, profile="gemini:xhigh",
                              use_env=False, require_hardware=False)
    assert cfg_gem.active_profile == "gemini"
    assert cfg_gem.thinking_level == "xhigh"

    cfg_loc = config_mod.load(explicit=cfg_path, profile="local:low",
                              use_env=False, require_hardware=False)
    assert cfg_loc.active_profile == "local"
    assert cfg_loc.model == "qwen3:32b"
    assert cfg_loc.thinking_level == "low"

    # CLI dispatch with --profile local:off and --think xhigh clamping
    captured: list[Config] = []
    monkeypatch.setattr(
        "pedacito.cli.dispatch.evalrun" if False else "pedacito.evalrun.run_cli",
        lambda args, cfg: captured.append(cfg) or 0,
    )
    rc = dispatch.main([
        "eval", ".", "--config", str(cfg_path), "--profile", "gemini:low",
        "--think", "xhigh",
    ])
    assert rc == 0
    assert captured[-1].thinking_level == "xhigh"

    # When max_thinking_level defaults to high, --think xhigh clamps to high.
    rc2 = dispatch.main([
        "eval", ".", "--config", str(cfg_path), "--profile", "deepseek:off",
        "--think", "high",
    ])
    assert rc2 == 0
    # deepseek-reasoner is toggle -> clamps high -> on
    assert captured[-1].thinking_level == "on"
    assert captured[-1].disable_thinking is False


# --------------------------------------------------------------------------- #
# 3. CLI --think / --effort / --no-think parsing & dispatch
# --------------------------------------------------------------------------- #

def test_cli_think_and_effort_and_no_think_flags():
    parser = build_parser()
    for cmd_base in (
        ["ask", ".", "-t", "task"],
        ["chat", "."],
        ["tui", "."],
        ["auto", "."],
        ["goal", ".", "-c", "done"],
        ["plan", "."],
        ["eval", "."],
    ):
        for level in ("default", "off", "on", "low", "medium", "high", "xhigh",
                      "minimal", "max"):
            ns = parser.parse_args([*cmd_base, "--think", level])
            assert ns.effort == level
            ns_eff = parser.parse_args([*cmd_base, "--effort", level])
            assert ns_eff.effort == level
        if cmd_base[0] != "eval":
            ns_nt = parser.parse_args([*cmd_base, "--no-think"])
            assert ns_nt.no_think is True


def test_cli_dispatch_always_on_model_clamps_no_think_to_low(tmp_path, monkeypatch):
    cfg_path = _write_cfg(
        tmp_path,
        '[profiles.oss]\n'
        'base_url = "http://127.0.0.1:11434/v1"\n'
        'model = "gpt-oss-120b"\n'
        'vram_gb = 48\n',
    )
    seen: list[Config] = []
    monkeypatch.setattr(
        "pedacito.cli.dispatch._run_eval" if False else "pedacito.evalrun.run_cli",
        lambda args, cfg: seen.append(cfg) or 0,
    )
    rc = dispatch.main([
        "eval", ".", "--config", str(cfg_path), "--profile", "oss",
        "--think", "off",
    ])
    assert rc == 0
    assert seen[-1].thinking_level == "low"
    assert seen[-1].disable_thinking is False


# --------------------------------------------------------------------------- #
# 4. TUI /think across all 4 model classes, clamping & hints
# --------------------------------------------------------------------------- #

def _tui(tmp_path: Path, cfg: Config) -> TuiSession:
    return TuiSession(tmp_path, cfg, headless=True, stdout=io.StringIO())


def _transcript_text(session: TuiSession) -> str:
    return "\n".join(line for _kind, line in session.transcript)


def test_tui_think_no_args_reports_all_four_model_classes(tmp_path):
    # 1. none
    cfg_none = Config()
    cfg_none.model = "llama-3.1-8b"
    sess = _tui(tmp_path, cfg_none)
    try:
        sess.handle_line("/think")
        out = _transcript_text(sess)
        assert "mode: none" in out
        assert "N/A (non-thinking)" in out
    finally:
        sess.close()

    # 2. toggle (plus llama-server --reasoning ui_hint)
    cfg_tog = Config()
    cfg_tog.model = "qwen3-8b"
    cfg_tog.provider = "llama-server"
    cfg_tog.thinking_level = "off"
    sess = _tui(tmp_path, cfg_tog)
    try:
        sess.handle_line("/think")
        out = _transcript_text(sess)
        assert "mode: toggle" in out
        assert "default | off | on" in out
        assert "--reasoning off" in out
    finally:
        sess.close()

    # 3. always_on_levels
    cfg_always = Config()
    cfg_always.model = "gpt-oss-120b"
    sess = _tui(tmp_path, cfg_always)
    try:
        sess.handle_line("/think")
        out = _transcript_text(sess)
        assert "mode: always_on_levels" in out
        assert "default | low | medium | high" in out
    finally:
        sess.close()

    # 4. levels
    cfg_lvl = Config()
    cfg_lvl.model = "gemini-3-pro"
    cfg_lvl.provider = "gemini"
    cfg_lvl.base_url = "https://generativelanguage.googleapis.com/v1beta"
    sess = _tui(tmp_path, cfg_lvl)
    try:
        sess.handle_line("/think")
        out = _transcript_text(sess)
        assert "mode: levels" in out
        assert "default | off | low | medium | high | xhigh" in out
    finally:
        sess.close()


def test_tui_think_no_args_reports_lmstudio_server_toggle_hint(tmp_path):
    cfg = Config()
    cfg.model = "custom-model"
    cfg.provider = "lmstudio"
    cfg._card = {
        "thinking_verified": True,
        "thinking_mode": "toggle",
        "supported_thinking_levels": ["off", "on"],
        "thinking_default": "on",
        "thinking_wire_mechanism": "server_toggle_only",
        "thinking_ui_hint": "Set thinking in LM Studio's model settings.",
    }
    sess = _tui(tmp_path, cfg)
    try:
        sess.handle_line("/think")
        out = _transcript_text(sess)
        assert "LM Studio" in out
    finally:
        sess.close()


def test_tui_think_set_validation_clamping_and_no_disk_mutation(tmp_path):
    disk_cfg = _write_cfg(
        tmp_path,
        '[profiles.p]\nbase_url = "http://127.0.0.1:11434/v1"\n'
        'model = "qwen3-8b"\nthinking_level = "on"\n',
    )
    before_text = disk_cfg.read_text(encoding="utf-8")

    # Non-thinking refuses concrete levels cleanly
    cfg_none = Config()
    cfg_none.model = "llama-3.1-8b"
    sess_none = _tui(tmp_path, cfg_none)
    try:
        sess_none.handle_line("/think high")
        assert cfg_none.thinking_level == "default"
        assert "does not support thinking controls" in _transcript_text(sess_none)
    finally:
        sess_none.close()

    # always_on_levels refuses "off" cleanly and lists valid levels
    cfg_always = Config()
    cfg_always.model = "gpt-oss-120b"
    sess_always = _tui(tmp_path, cfg_always)
    try:
        sess_always.handle_line("/think off")
        out = _transcript_text(sess_always)
        assert "always-thinking" in out
        assert "low, medium, high" in out
        assert cfg_always.thinking_level != "off"
        assert cfg_always.disable_thinking is False
    finally:
        sess_always.close()

    # levels clamped by max_thinking_level
    cfg_lvl = Config()
    cfg_lvl.model = "gemini-3-pro"
    cfg_lvl.provider = "gemini"
    cfg_lvl.base_url = "https://generativelanguage.googleapis.com/v1beta"
    cfg_lvl.max_thinking_level = "medium"
    sess_lvl = _tui(tmp_path, cfg_lvl)
    try:
        sess_lvl.handle_line("/think xhigh")
        out = _transcript_text(sess_lvl)
        assert cfg_lvl.thinking_level == "medium"
        assert "clamped by max_thinking_level (medium)" in out
    finally:
        sess_lvl.close()

    # toggle updates live session cfg without mutating saved profile on disk
    cfg_tog = config_mod.load(explicit=disk_cfg, profile="p",
                              use_env=False, require_hardware=False)
    sess_tog = _tui(tmp_path, cfg_tog)
    try:
        sess_tog.handle_line("/think off")
        assert cfg_tog.thinking_level == "off"
        assert cfg_tog.disable_thinking is True
        assert disk_cfg.read_text(encoding="utf-8") == before_text
        # /status surfaces thinking_level
        assert "thinking off" in sess_tog.status_report()
    finally:
        sess_tog.close()
