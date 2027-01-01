"""WP-8008: v0.8.0 release hygiene.

Guards the lazy-loading contract for the optional voice and trace-inspector
modules, EoCC prefix-cache stability over a long simulated session, the
`0.8.0` version and changelog, the perf-budget ceilings, and that every v0.8.0
Config field, CLI card, GUI label and bilingual doc is present. Hermetic: the
only subprocess is a cold import of `pedacito` and `pedacito.cli`.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import __version__, fold, how_index, i18n  # noqa: E402
from pedacito import safety  # noqa: E402
from pedacito.cli import build_parser  # noqa: E402
from pedacito.config import EXEC_FIELDS, Config  # noqa: E402
from pedacito.config import templates  # noqa: E402
from pedacito.context_manager import ContextManager  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")

V080_CONFIG_FIELDS = (
    "short_context_compaction", "compaction_regime", "eocc_ceiling_tokens",
    "eocc_trigger_tokens", "auto_resume_rate_limits", "voice_backend",
    "voice_model", "whisper_cpp_bin", "cost_optimization", "service_tier",
    "provider_plan", "hosted_scratch_threshold_chars", "role_max_tokens",
    "unified_chat_default_mode",
)
V080_CLI_CARDS = ("create-skill", "audit", "package")
V080_TOPICS = (
    "trace-inspector", "rate-limit-auto-resume", "creator-mode",
    "security-audit", "eocc-compaction", "size-agnostic-tiers",
    "hosted-cost-minimization", "unified-chat-composer", "local-voice",
)
V080_GUI_PREFIXES = ("gui.voice.", "gui.rate_limit.", "gui.trace.",
                     "gui.route.", "gui.help.")


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _catalog(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))


def _prefix_bytes(messages: list[dict]) -> bytes:
    return json.dumps(messages[:2], sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def test_v080_optional_voice_and_trace_lazy_loaded():
    """Cold `pedacito` and `pedacito.cli` imports never load the optional
    speech engine, the voice adapter or the trace-inspector store."""
    probe = (
        "import json, sys\n"
        "import pedacito, pedacito.cli\n"
        "heavy = ('faster_whisper', 'pedacito.voice', 'pedacito.trace_store')\n"
        "print(json.dumps([m for m in heavy if m in sys.modules]))\n"
    )
    env = safety.child_env(SimpleNamespace(scrub_env=False))
    done = subprocess.run(
        [sys.executable, "-c", probe], cwd=str(ROOT), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, shell=False, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1]) == []


def test_v080_eocc_warm_prefix_stability_over_long_session():
    """Twelve simulated turns of real EoCC compaction keep `messages[0:2]`
    byte-identical, so the server's warm KV prefix survives every reset."""
    manager = ContextManager(Config())
    msgs = [
        {"role": "system", "content": "You are Pedacito. Stable system prompt."},
        {"role": "user", "content": "Stable repo map and task: fix the login bug."},
    ]
    prefix_bytes = _prefix_bytes(msgs)
    prefix_digest = manager.prefix_hash(msgs)
    compacted_turns = 0
    for turn in range(12):
        msgs.append({"role": "assistant", "content": json.dumps(
            {"action": "read", "file": f"src/module_{turn}.py"})})
        msgs.append({"role": "user", "content": f"RESULT {turn}:\n"
                     + "tool output line\n" * 60})
        result = manager.compact(msgs, mode="eocc", anchors={
            "user_goal": "fix the login bug",
            "plan_progress": f"- [x] step {turn}",
            "modified_files": [f"src/module_{turn}.py"],
            "recent_failures": [f"FAILED tests/test_login.py::test_{turn}"],
        })
        assert result.prefix_preserved, f"turn {turn}"
        assert _prefix_bytes(msgs) == prefix_bytes, f"turn {turn}"
        assert manager.prefix_hash(msgs) == prefix_digest, f"turn {turn}"
        compacted_turns += int(result.compacted)
    # Turn 0 has only 4 messages (static prefix + 1 lookup pair) and is skipped
    # by the EoCC safety floor (`len(messages) > 4`); turns 1..11 compact cleanly.
    assert compacted_turns == 11
    assert any(str(m.get("content", "")).startswith(fold.EOCC_HANDOFF_HEAD)
               for m in msgs)


def test_current_version_matches_0_9_1():
    assert __version__ == "0.9.10"
    pyproject = _read("pyproject.toml")
    assert re.search(r'^version = "0\.9\.10"$', pyproject, re.M)
    changelog = _read("CHANGELOG.md")
    assert re.search(r"^## v0\.9\.1\b", changelog, re.M)
    assert re.search(r"^## v0\.9\.0\b", changelog, re.M)
    assert re.search(r"^## v0\.8\.6\b", changelog, re.M)
    for older in ("0.8.1", "0.8.2", "0.8.3", "0.8.4"):
        assert not re.search(rf"^## v{re.escape(older)}\b", changelog, re.M), older


def test_v080_perf_budget_ceilings_are_unchanged():
    """The ceilings are pinned, not loosened: a regression must fail here
    before it can reach the quality gate."""
    budgets = json.loads(_read("perf_budget.json"))["budgets"]
    assert budgets["cold_import_pedacito_ms"]["max_ms"] == 250
    assert budgets["cold_import_cli_ms"]["max_ms"] == 300
    assert budgets["gui_api_state_poll_ms"]["max_ms"] == 40
    assert budgets["session_store_query_ms"]["max_ms"] == 150
    assert budgets["lean_prompt_max_tokens"]["max_tokens"] == 1450
    assert budgets["standard_gather_prompt_max_tokens"]["max_tokens"] == 3600


def test_v080_whisper_cpp_bin_is_trust_gated():
    assert "whisper_cpp_bin" in EXEC_FIELDS
    for field in V080_CONFIG_FIELDS:
        if field != "whisper_cpp_bin":
            assert field not in EXEC_FIELDS, field


@pytest.mark.parametrize("doc", ["docs/CONFIG.md", "docs/es/CONFIG.md"])
def test_v080_config_fields_are_documented_in_both_languages(doc):
    text = _read(doc)
    for field in V080_CONFIG_FIELDS:
        assert f"`{field}`" in text, f"{doc} does not document {field}"


def test_v080_config_fields_render_in_templates_and_how_index():
    help_by = templates._config_field_help()
    reference = templates.REFERENCE_TEMPLATE
    settings = {item["key"] for item in how_index.settings_dictionary()}
    for field in V080_CONFIG_FIELDS:
        assert help_by.get(field, "").strip(), field
        assert re.search(rf"^# {field} = ", reference, re.M), field
        assert field in settings, field


def test_v080_cli_subcommands_have_cards_and_docs():
    parser = build_parser()
    sub = next(a for a in parser._actions
               if isinstance(a, argparse._SubParsersAction))
    subcommands = sub.choices
    cards = {card["name"] for card in how_index.CLI_COMMANDS}
    for name in V080_CLI_CARDS:
        assert name in subcommands, name
        assert name in cards, name
    usage = _read("docs/USAGE.md").split("### The CLI at a glance", 1)[1]
    usage = usage.split("\n## ", 1)[0]
    for name in V080_CLI_CARDS:
        assert name in usage, name
    for rel in ("README.md", "QUICKSTART.md", "README.es.md", "QUICKSTART.es.md"):
        text = _read(rel)
        for name in ("audit", "create-skill", "package"):
            assert f"pedacito {name}" in text or f"`{name}" in text, (rel, name)


def test_v080_how_topics_cover_the_new_features():
    topics = {topic["id"]: topic for topic in how_index.GUI_TOPICS}
    cli_names = {card["name"] for card in how_index.CLI_COMMANDS}
    setting_keys = {item["key"] for item in how_index.settings_dictionary()}
    for topic_id in V080_TOPICS:
        topic = topics[topic_id]
        assert topic["steps"], topic_id
        for name in topic.get("cli", []):
            assert name in cli_names, (topic_id, name)
        for key in topic.get("settings", []):
            assert key in setting_keys, (topic_id, key)


def test_v080_gui_labels_present_in_all_seven_catalogs():
    catalogs = {code: _catalog(code) for code in UI_CODES}
    en = catalogs["en"]
    v080_keys = sorted(k for k in en if k.startswith(V080_GUI_PREFIXES))
    assert len(v080_keys) >= 80, len(v080_keys)
    for code in UI_CODES:
        assert set(catalogs[code]) == set(en), code
        for key in v080_keys:
            assert catalogs[code][key].strip(), (code, key)


def test_v080_chat_mode_pill_is_in_every_catalog():
    for code in UI_CODES:
        assert _catalog(code)["gui.mode.pill_aria"].strip(), code
        assert i18n.t("gui.mode.pill_aria", lang=code).strip(), code


@pytest.mark.parametrize("en_rel,es_rel,en_marker,es_marker", [
    ("docs/CONFIG.md", "docs/es/CONFIG.md",
     "## v0.8.0 settings", "## Ajustes de v0.8.0"),
    ("docs/USAGE.md", "docs/es/USAGE.md",
     "## v0.8.0 features", "## Funciones de v0.8.0"),
    ("docs/ARCHITECTURE.md", "docs/es/ARCHITECTURE.md",
     "## v0.8.0 architecture", "## Arquitectura de v0.8.0"),
    ("docs/SECURITY.md", "docs/es/SECURITY.md",
     "## v0.8.0 trust boundaries", "## Límites de confianza de v0.8.0"),
    ("docs/INSTALLATION.md", "docs/es/INSTALLATION.md",
     "## Optional local voice", "## Voz local opcional"),
    ("docs/SKILLS_AND_TOOLS.md", "docs/es/SKILLS_AND_TOOLS.md",
     "## Creator Mode and the security-audit pack",
     "## Modo creador y el paquete de auditoría de seguridad"),
    ("README.md", "README.es.md",
     "## What's new in 0.8.0", "## Novedades en 0.8.0"),
    ("QUICKSTART.md", "QUICKSTART.es.md",
     "## v0.8.0 quick tour", "## Recorrido de v0.8.0"),
    ("MODEL_GUIDE.md", "MODEL_GUIDE.es.md",
     "## Size bands and cost (v0.8.0)", "## Bandas de tamaño y costo (v0.8.0)"),
    ("TECHNIQUES.md", "TECHNIQUES.es.md",
     "## v0.8.0 techniques", "## Técnicas de v0.8.0"),
])
def test_v080_sections_mirror_in_english_and_spanish(
        en_rel, es_rel, en_marker, es_marker):
    assert en_marker in _read(en_rel), (en_rel, en_marker)
    assert es_marker in _read(es_rel), (es_rel, es_marker)
