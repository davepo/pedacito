"""Tests for `pedacito how` (help from README, QUICKSTART, docs/, code)."""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import how
from pedacito import how_index
from pedacito.cli import main
from pedacito.config import Config
from pedacito.llm import LLMError


FAKE = Path(__file__).resolve().parent / "fake_llm.py"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


MODULAR_DOCS = (
    "docs/ARCHITECTURE.md",
    "docs/CONFIG.md",
    "docs/INSTALLATION.md",
    "docs/SECURITY.md",
    "docs/USAGE.md",
)


def test_corpus_contains_docs_templates_and_source():
    chunks = how.build_corpus()
    files = {c.file for c in chunks}
    assert "README.md" in files
    assert "QUICKSTART.md" in files
    assert "MODEL_GUIDE.md" in files
    assert "pedacito/cli/__init__.py" in files
    assert "pedacito/config/templates.py" in files
    # The starter config template is a module-level string, not a function;
    # it is extracted specifically so config answers can quote it.
    assert any(c.file == "pedacito/config/templates.py"
               and c.qualname == "TEMPLATE"
               for c in chunks)
    # Every excerpt has real text and a usable line range.
    for c in chunks:
        assert c.source.strip()
        assert c.start >= 1 and c.end >= c.start


def test_corpus_includes_modular_docs():
    """The README split moved the long-form prose into docs/; those guides
    must be searchable, under their checkout-relative names, when present."""
    chunks = how.build_corpus()
    files = {c.file for c in chunks}
    for name in MODULAR_DOCS:
        assert name in files, name
    # Section chunks, not one opaque blob per file.
    config_titles = {c.qualname for c in chunks if c.file == "docs/CONFIG.md"}
    assert "Advanced system profiling and auto-tune" in config_titles
    assert any(c.file == "docs/INSTALLATION.md" and "pipx" in c.source
               for c in chunks)


def test_retrieval_grounds_installation_answer_in_docs():
    """A docs-only installation answer must reach the selected references.
    'installs the full core' appears in docs/INSTALLATION.md, not the root
    guides, so this fails if the modular docs never enter the corpus."""
    chunks = how.build_corpus()
    # Keep the question install-only: "GPU" would rank the backend section of
    # docs/INSTALLATION.md above the Install section this test pins.
    text, picked = how.select_references(
        "how do I install pedacito?", chunks, config_mod.Config())
    assert any(c.file == "docs/INSTALLATION.md" for c in picked), \
        [c.file for c in picked]
    assert "installs the full core" in text
    assert "pipx install pedacito" in text


def test_retrieval_grounds_config_answer_in_docs_and_code():
    chunks = how.build_corpus()
    text, picked = how.select_references(
        "how do I set up a config file with vram?", chunks, config_mod.Config())
    files = {c.file for c in picked}
    assert "README.md" in files
    assert "QUICKSTART.md" in files
    assert any(f.startswith("pedacito/") for f in files)
    assert "vram_gb" in text
    assert "pedacito config" in text


def test_retrieval_finds_command_answers():
    chunks = how.build_corpus()
    text, picked = how.select_references(
        "what command do I run to index a project?", chunks,
        config_mod.Config())
    assert any(c.file == "QUICKSTART.md" for c in picked)
    assert "pedacito index" in text
    assert "pedacito files" in text or "pedacito ask" in text


def test_config_snapshot_hides_api_key(tmp_path):
    cfg = config_mod.Config()
    cfg.api_key = "sk-do-not-leak"
    cfg.sources["api_key"] = "user config"
    text = how.config_snapshot(cfg, tmp_path)
    assert "sk-do-not-leak" not in text
    assert "api_key" in text and "(set)" in text


def test_direct_flags_override_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "missing.toml")
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(how, "auto_fit", lambda cfg, verbose=True: [])

    args = argparse.Namespace(config=None, profile=None,
                              url="http://example.test/v1",
                              api_key="secret", model="my-model",
                              vram_gb=12, question=[], question_opt=None)
    cfg = how.config_from_args(args)
    assert cfg.base_url == "http://example.test/v1"
    assert cfg.api_key == "secret"
    assert cfg.model == "my-model"
    assert cfg.vram_gb == 12
    assert cfg.sources["vram_gb"] == "--vram"


def test_how_does_not_require_vram_for_local_help(monkeypatch, tmp_path,
                                                 capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "missing.toml")
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)
    args = argparse.Namespace(config=None, profile=None,
                              url="http://localhost:1234/v1",
                              api_key=None, model="m", vram_gb=None,
                              question=[], question_opt=None)
    cfg = how.config_from_args(args)
    assert cfg.vram_gb == 0
    assert "vram_gb is not set" in capsys.readouterr().err


def _names(matches, bucket):
    return [item.get("name") or item.get("id") or item.get("key")
            for item in matches[bucket]]


def test_structured_index_covers_cli_gui_and_settings():
    from pedacito import how_index
    from pedacito.cli import build_parser
    from pedacito.config import Config
    from dataclasses import fields

    # Drift guard: the expected command set is derived from the real
    # argparse subparsers, so adding a subcommand without a how-card
    # fails here instead of silently shipping undocumented.
    parser = build_parser()
    sub = next(a for a in parser._actions
               if isinstance(a, argparse._SubParsersAction))
    cards = {c["name"]: c for c in how_index.CLI_COMMANDS}
    for name, p in sub.choices.items():
        action_arg = next((a for a in p._actions
                           if a.dest == "action" and a.choices), None)
        if name == "models":
            # `models` is only usable with an action; its card is named
            # after the action ("models scan").
            assert action_arg is not None
            expected = {f"{name} {act}" for act in action_arg.choices}
        else:
            expected = {name}
        assert expected <= set(cards), \
            f"CLI command {name!r} has no how-card"
        if action_arg is not None and name != "models":
            # Every action choice must be documented in the card.
            card = cards[name]
            doc = card["usage"] + " " + " ".join(
                f["flag"] + " " + f["help"] for f in card["flags"])
            for act in action_arg.choices:
                assert act in doc, (name, act)
    assert {"disable-thinking", "import-models", "reset-config", "undo-run",
            "reference-file"} <= {t["id"] for t in how_index.GUI_TOPICS}
    setting_keys = {s["key"] for s in how_index.settings_dictionary()}
    for field in fields(Config):
        if field.name in ("sources", "profiles", "active_profile",
                          "active_tier", "model_size_bytes",
                          "_hosted_server"):
            continue
        assert field.name in setting_keys


@pytest.mark.parametrize("question,gui_words,cli_names,setting", [
    ("how to disable thinking",
     ("Settings", "Profiles", "Reasoning & Execution Overrides",
      "disable_thinking"),
     {"config"}, "disable_thinking"),
    ("how to import models",
     ("Model discovery", "Scan local servers", "Import Selected"),
     {"models scan"}, "base_url"),
    ("how to reset settings",
     ("Raw file / reset", "Reset to baseline"),
     {"reset", "config"}, "default_profile"),
    ("how do I undo an Auto or Edit run?",
     ("Workspace", "Backups", "Restore"),
     {"restore"}, "backup"),
    ("how do I reference a file in chat?",
     ("Files tab", "@"),
     {"chat", "files"}, "include_references"),
])
def test_offline_answers_include_gui_cli_and_settings(
        question, gui_words, cli_names, setting):
    result = how.answer_structured(question, use_model=False)
    assert result["used_model"] is False
    assert result["mode"] == "deterministic"
    assert "**In the GUI**" in result["answer"]
    assert "**In the Terminal (CLI)**" in result["answer"]
    assert "**Relevant Settings (`config.toml`)**" in result["answer"]
    gui_text = " ".join(
        " ".join(item["steps"]) + " " + item["title"]
        for item in result["matches"]["gui"])
    for word in gui_words:
        assert word in gui_text
    assert cli_names <= set(_names(result["matches"], "cli"))
    assert setting in _names(result["matches"], "settings")


def test_cli_how_offline_needs_no_config_or_model(monkeypatch, tmp_path,
                                                   capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "missing.toml")
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)

    code = main(["how", "--offline", "how do I import models?"])
    assert code == 0
    out = capsys.readouterr().out
    assert "In the GUI" in out and "In the Terminal (CLI)" in out
    assert "Model discovery" in out
    assert "pedacito models scan" in out
    assert not (tmp_path / ".pedacito").exists()


def test_cli_how_offline_json_is_structured(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "missing.toml")
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)

    code = main(["how", "--offline", "--json",
                 "how do I reset my config?"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["used_model"] is False
    assert payload["query"] == "how do I reset my config?"
    assert payload["matches"]["gui"][0]["id"] == "reset-config"
    assert "Reset to baseline" in " ".join(
        payload["matches"]["gui"][0]["steps"])
    assert "config" in _names(payload["matches"], "cli")
    assert "default_profile" in _names(payload["matches"], "settings")


# BUG-008: the install question had no card to retrieve, so both the offline
# and the model-assisted answer omitted `pip install pedacito` even though
# docs/INSTALLATION.md leads with it.
@pytest.mark.parametrize("question", [
    "how do I install pedacito?",
    "install pedacito",
    "how to install pedacito with pip",
])
def test_install_question_answers_with_the_install_commands(question):
    matches = how_index.search(question)
    assert matches["gui"], question
    assert matches["gui"][0]["id"] == "install-pedacito", question
    answer = how_index.render_answer(question, matches)
    assert "pip install pedacito" in answer, question
    assert "pipx install pedacito" in answer, question
    assert "playwright install chromium" in answer, question
    # The model-assisted path synthesises from the same retrieved facts.
    context = how_index.model_context(matches)
    assert "pip install pedacito" in context, question


def test_cli_how_offline_install_answer_carries_the_commands(monkeypatch,
                                                             tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "missing.toml")
    for key in list(os.environ):
        if key.startswith("PEDACITO_"):
            monkeypatch.delenv(key, raising=False)

    code = main(["how", "--offline", "how do I install pedacito?"])
    assert code == 0
    out = capsys.readouterr().out
    assert "pip install pedacito" in out
    assert "pipx install pedacito" in out
    assert not (tmp_path / ".pedacito").exists()


@pytest.mark.network
def test_how_cli_runs_with_minimal_config_and_direct_flags(
        tmp_path, monkeypatch, capsys):
    port = _free_port()
    reply = (
        "**In the GUI**\nOpen ⚙ Settings → Raw file / reset.\n\n"
        "**In the Terminal (CLI)**\n"
        "Run `pedacito config --init` to write a starter config.\n\n"
        "**Relevant Settings (`config.toml`)**\n`base_url`, `model`.")
    env = dict(os.environ, FAKE_PORT=str(port), FAKE_REPLY=reply)
    env.pop("FAKE_ACTIONS", None)
    proc = subprocess.Popen([sys.executable, str(FAKE)], env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), 0.5):
                    break
            except OSError:
                if proc.poll() is not None:
                    pytest.fail("fake_llm exited early")
                time.sleep(0.1)
        else:
            pytest.fail("fake_llm did not start")

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(config_mod, "USER_CONFIG", tmp_path / "none.toml")
        for key in list(os.environ):
            if key.startswith("PEDACITO_"):
                monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(how, "auto_fit", lambda cfg, verbose=True: [])

        # A bare-minimum config file: server, model, and vram only.
        cfgfile = tmp_path / "min.toml"
        cfgfile.write_text(
            f'base_url = "http://127.0.0.1:{port}/v1"\n'
            'model = "fake-model"\n'
            'vram_gb = 8\n', encoding="utf-8")
        code = main(["how", "how do I set up a config file?",
                     "--config", str(cfgfile)])
        assert code == 0
        out = capsys.readouterr().out
        assert "pedacito config --init" in out

        # And with no config at all, everything passed directly.
        monkeypatch.setattr(config_mod, "USER_CONFIG",
                            tmp_path / "still-missing.toml")
        code = main(["how", "--url", f"http://127.0.0.1:{port}/v1",
                     "--api-key", "test-key", "--model", "fake-model",
                     "--vram", "8", "what command indexes a project?"])
        assert code == 0
        out = capsys.readouterr().out
        assert "pedacito config --init" in out
        assert not (tmp_path / ".pedacito").exists(), \
            "help must not create a project index/workspace"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_how_index_covers_refine_permissions_ratchet_and_benchmarks():
    from pedacito import how_index
    cases = {
        "how do I refine my prompt into a spec": "refine-prompt",
        "what does the permission requested dialog want me to click": "permission-dialog",
        "how do I allow web access fetch url": "web-access",
        "how do I see an auto step that was rolled back": "green-ratchet",
        "how do I run the pelican svg benchmark": "run-benchmarks",
    }
    for question, topic in cases.items():
        ids = [m["id"] for m in how_index.search(question)["gui"]]
        assert topic in ids, (question, ids)
    flags = {f["flag"] for name in ("ask", "new", "auto")
             for cmd in how_index.CLI_COMMANDS if cmd["name"] == name
             for f in cmd["flags"]}
    assert "--refine" in flags


# --- setting lookups: "what does <key> do?" -----------------------------------

@pytest.mark.parametrize("query,key,default,syntax", [
    ("what does collapse_repair_turns do?", "collapse_repair_turns",
     "true", "collapse_repair_turns = true"),
    ("what is small_context_tokens?", "small_context_tokens",
     "16384", "small_context_tokens = 16384"),
    ("explain auto_green_ratchet", "auto_green_ratchet",
     "true", "auto_green_ratchet = true"),
    ("what does max_whole_file_lines do?", "max_whole_file_lines",
     "120", "max_whole_file_lines = 120"),
    ("enable_prompt_lookup", "enable_prompt_lookup",
     "false", "enable_prompt_lookup = false"),
    ("what is escalation_zero_edit_runs?", "escalation_zero_edit_runs",
     "3", "escalation_zero_edit_runs = 3"),
    ("scout_profile", "scout_profile", '""', 'scout_profile = ""'),
    ("verify_dom", "verify_dom", "false", "verify_dom = false"),
])
def test_named_setting_queries_rank_first_and_explain_themselves(
        query, key, default, syntax):
    result = how.answer_structured(query, use_model=False)
    assert result["used_model"] is False
    assert result["setting"]["key"] == key
    assert result["matches"]["settings"][0]["key"] == key
    answer = result["answer"]
    # A direct explanation, not a procedural card.
    assert f"**`{key}`**" in answer
    assert "**What it does**" in answer
    assert "**Why / when to change it**" in answer
    assert f"**Default:** `{default}`" in answer
    assert "```toml" in answer and syntax in answer
    assert "Open in Settings" in answer
    assert result["setting"]["gui"].startswith("⚙ Settings")


def test_generic_setting_words_keep_procedural_answers():
    # "model" is a setting key, but "how do I import models?" is a procedure:
    # the named-setting pin must not hijack it.
    result = how.answer_structured("how do I import models?", use_model=False)
    assert result["setting"] is None
    assert result["matches"]["gui"][0]["id"] == "import-models"
    assert "**In the Terminal (CLI)**" in result["answer"]


def test_setting_index_has_a_card_for_every_config_key():
    """`how` explains every setting in Config: key, default, type, help, a
    config.toml example and an exact GUI location."""
    from dataclasses import fields
    from pedacito import how_index
    from pedacito.config import Config
    skip = {"sources", "profiles", "active_profile", "active_tier",
            "model_size_bytes", "_hosted_server"}
    cards = {c["key"]: c for c in how_index.settings_dictionary()}
    for field in fields(Config):
        if field.name in skip or field.name.startswith("_"):
            continue
        card = cards[field.name]
        assert card["title"] == field.name.replace("_", " ")
        assert card["default_text"] != ""
        assert card["type"]
        assert card["help"].strip()
        assert card["toml"].strip()
        assert "Settings" in card["gui"]


# --- hosted model synthesis (WP-7006) ----------------------------------------
# The old fast `/models` preflight only makes sense for a local OpenAI-compatible
# server. A hosted provider must be called through its native transport instead,
# and the local probe must normalize Gemini-style `models/` ids and resolve the
# same auth (api_key / api_key_env / api_key_keyring) the client uses.

_SYNTH_THREE_SECTIONS = (
    "**In the GUI**\nOpen Settings.\n\n"
    "**In the Terminal (CLI)**\nRun `pedacito models scan`.\n\n"
    "**Relevant Settings (`config.toml`)**\n`model`."
)


class _FakeSynthesisClient:
    def __init__(self, answer: str = _SYNTH_THREE_SECTIONS, exc=None):
        self.answer = answer
        self.exc = exc
        self.calls: list[dict] = []

    def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.answer


def _no_probe(*_a, **_k):
    pytest.fail("the local /models preflight must not run for a hosted provider")


@pytest.mark.parametrize("base_url,provider,model", [
    ("https://generativelanguage.googleapis.com/v1beta", "gemini",
     "models/gemini-2.5-flash"),
    ("https://api.anthropic.com/v1", "anthropic", "claude-sonnet-4"),
])
def test_hosted_model_synthesis_skips_the_local_models_probe(
        monkeypatch, base_url, provider, model):
    cfg = Config(base_url=base_url, provider=provider, model=model,
                 api_key="test-key", timeout=12.0)
    assert how._should_probe_local_models(cfg) is False
    monkeypatch.setattr(how, "_server_models", _no_probe)
    fake = _FakeSynthesisClient()
    seen = {}

    def factory(fast):
        seen["cfg"] = fast
        return fake

    monkeypatch.setattr(how, "LLMClient", factory)
    answer, error = how._model_synthesis(
        "how do I import models?", how_index.search("how do I import models?"),
        cfg)
    assert error == ""
    assert answer == _SYNTH_THREE_SECTIONS
    # The configured id (including Gemini's `models/` prefix) reaches the
    # client untouched; the transport strips the prefix itself.
    assert seen["cfg"].model == model
    assert seen["cfg"].timeout == 12.0
    assert fake.calls and fake.calls[0]["disable_thinking"] is True


def test_should_probe_local_models_only_for_self_hosted_openai_servers():
    assert how._should_probe_local_models(
        Config(base_url="http://127.0.0.1:1234/v1")) is True
    assert how._should_probe_local_models(
        Config(base_url="https://api.anthropic.com/v1",
               provider="anthropic")) is False
    assert how._should_probe_local_models(
        Config(base_url="https://generativelanguage.googleapis.com/v1beta",
               provider="gemini")) is False


def test_normalize_model_id_strips_only_the_models_prefix():
    assert how._normalize_model_id("models/gemini-2.5-flash") \
        == "gemini-2.5-flash"
    assert how._normalize_model_id("gemini-2.5-flash") == "gemini-2.5-flash"
    assert how._normalize_model_id("  models/foo/bar  ") == "foo/bar"
    assert how._normalize_model_id("") == ""


@pytest.mark.parametrize("configured,served", [
    ("models/local-qwen", ["local-qwen", "other"]),
    ("local-qwen", ["models/local-qwen", "other"]),
])
def test_local_model_synthesis_normalizes_the_models_prefix(
        monkeypatch, configured, served):
    cfg = Config(base_url="http://127.0.0.1:1234/v1", model=configured,
                 api_key="lm-studio")
    assert how._should_probe_local_models(cfg) is True
    monkeypatch.setattr(how, "_server_models",
                        lambda _cfg, timeout=1.5: served)
    fake = _FakeSynthesisClient()

    def factory(fast):
        assert fast.model == configured
        return fake

    monkeypatch.setattr(how, "LLMClient", factory)
    answer, error = how._model_synthesis(
        "how do I import models?", how_index.search("how do I import models?"),
        cfg)
    assert error == ""
    assert answer == _SYNTH_THREE_SECTIONS


def test_local_model_synthesis_still_reports_a_missing_model(monkeypatch):
    cfg = Config(base_url="http://127.0.0.1:1234/v1", model="absent")
    monkeypatch.setattr(how, "_server_models",
                        lambda _cfg, timeout=1.5: ["models/present"])
    monkeypatch.setattr(how, "LLMClient",
                        lambda _cfg: pytest.fail("must not call the model"))
    answer, error = how._model_synthesis(
        "how do I import models?", how_index.search("how do I import models?"),
        cfg)
    assert answer == ""
    assert "not in the server's list" in error


def test_server_models_resolves_auth_through_routing(monkeypatch):
    monkeypatch.setenv("PEDCITO_TEST_HOW_KEY", "secret-env-key")
    cfg = Config(base_url="http://127.0.0.1:1234/v1", api_key="",
                 api_key_env="PEDCITO_TEST_HOW_KEY")
    seen = {}

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": "local-model"}]}

    def fake_get(url, headers=None, timeout=None):
        seen["url"] = url
        seen["headers"] = dict(headers or {})
        return _Response()

    monkeypatch.setattr("requests.get", fake_get)
    assert how._server_models(cfg) == ["local-model"]
    assert seen["url"] == "http://127.0.0.1:1234/v1/models"
    assert seen["headers"]["Authorization"] == "Bearer secret-env-key"


def test_model_synthesis_falls_back_on_llm_error():
    cfg = Config(timeout=5.0)
    client = _FakeSynthesisClient(
        exc=LLMError("the model did not answer within 5s"))
    answer, error = how._model_synthesis(
        "how do I import models?", how_index.search("how do I import models?"),
        cfg, client=client)
    assert answer == ""
    assert "did not answer within 5s" in error


def test_model_synthesis_falls_back_on_timeout_error():
    cfg = Config(timeout=5.0)
    client = _FakeSynthesisClient(exc=TimeoutError())
    answer, error = how._model_synthesis(
        "how do I import models?", how_index.search("how do I import models?"),
        cfg, client=client)
    assert answer == ""
    assert "did not answer within 5s" in error


# --- GUI regression: How pane scrolling and the clear button -----------------

def test_how_pane_scrolls_and_clear_does_not_touch_the_coding_thread():
    static = Path(__file__).resolve().parents[1] / "pedacito" / "gui" / "static"
    css = (static / "app.css").read_text(encoding="utf-8")
    js = (static / "app.js").read_text(encoding="utf-8")

    pane = re.search(r"#howPane\s*\{([^}]*)\}", css)
    assert pane, "#howPane rule is missing"
    assert "flex: 1 1 0" in pane.group(1)
    assert "min-height: 0" in pane.group(1)
    assert "overflow-y: auto" in pane.group(1)

    composer = re.search(r"#composer\s*\{([^}]*)\}", css)
    assert composer, "#composer rule is missing"
    assert "flex: 0 0 auto" in composer.group(1)
    assert "max-height: 55vh" in composer.group(1)

    assert "function clearHow()" in js
    assert "S.mode === 'how' ? clearHow() : PDC.api('/api/clear', {})" in js
    assert "gui.how.clear_title" in js


# --- BUG-06: warm corpus cache must not skip useful model synthesis -----------

def _how_cli_args(**overrides):
    values = dict(offline=False, no_model=False, fast=False, json=True,
                  lang=None, url=None, api_key=None, model=None,
                  profile=None, question=[])
    values.update(overrides)
    return argparse.Namespace(**values)


def _warm_how_cache(monkeypatch):
    monkeypatch.setattr(how, "cached_corpus", lambda *a, **k: ([], True))
    monkeypatch.setattr(how, "config_from_args",
                        lambda args, quiet=False: Config())


def _record_how_synthesis(monkeypatch, calls):
    def fake(question, matches, cfg, client=None):
        calls.append(question)
        return _SYNTH_THREE_SECTIONS, ""

    monkeypatch.setattr(how, "_model_synthesis", fake)


def test_cli_how_explicit_profile_synthesizes_even_on_warm_cache(
        monkeypatch, capsys):
    _warm_how_cache(monkeypatch)
    calls: list[str] = []
    _record_how_synthesis(monkeypatch, calls)
    args = _how_cli_args(profile="deepseek-flash",
                         question=["how do I import models?"])
    assert how.run_cli(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["used_model"] is True
    assert calls == ["how do I import models?"]


def test_cli_how_unmatched_question_synthesizes_even_on_warm_cache(
        monkeypatch, capsys):
    _warm_how_cache(monkeypatch)
    calls: list[str] = []
    _record_how_synthesis(monkeypatch, calls)
    monkeypatch.setattr(
        how_index, "search",
        lambda *a, **k: {"gui": [], "cli": [], "settings": []})
    args = _how_cli_args(question=["explain the zorblax protocol"])
    assert how.run_cli(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["used_model"] is True
    assert calls == ["explain the zorblax protocol"]


def test_cli_how_matched_question_keeps_warm_cache_fast_path(
        monkeypatch, capsys):
    _warm_how_cache(monkeypatch)
    calls: list[str] = []
    _record_how_synthesis(monkeypatch, calls)
    args = _how_cli_args(question=["how do I import models?"])
    assert how.run_cli(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["used_model"] is False
    assert payload["mode"] == "deterministic"
    assert calls == []
