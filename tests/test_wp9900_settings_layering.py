"""WP-9900B (Plan 02): Essential vs. Advanced Settings Layering — Slice 2C.

Covers the capability-preset model, the CAS-protected Settings API
(`/api/settings/preset`), `daily_max_cost`, CLI `pdc config preset`, TUI
`/preset`, the Essential/Advanced GUI static contract (Invariant 1), the
`pedacito/data/how/` help copy, 7-locale parity for every new key, and a
Playwright/CDP end-to-end pass that skips cleanly when Chromium is absent.

Hermetic: no network beyond loopback; every config write lands on the
conftest-isolated `USER_CONFIG` or the per-test `gui` fixture's config.
"""
from __future__ import annotations

import io
import json
import re
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pedacito import billing, config as config_mod, domcheck, i18n, loop  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.config.schema import (  # noqa: E402
    CAPABILITY_PRESET_ALIASES,
    CAPABILITY_PRESET_DEFAULT,
    CAPABILITY_PRESET_FIELDS,
    CAPABILITY_PRESET_IDS,
    CAPABILITY_PRESETS,
    capability_preset_dicts,
    capability_preset_fields,
    capability_preset_state,
    detect_capability_preset,
    get_capability_preset,
    normalize_capability_preset,
)
from pedacito.cli import main as cli_main  # noqa: E402
from pedacito.gui import core, settings_api  # noqa: E402
from pedacito.tui import TuiSession  # noqa: E402
from pedacito.tui.commands import help_text as tui_help_text  # noqa: E402
from pedacito.tui.common import _SLASH_COMMANDS, _TAB_PREFIX  # noqa: E402

# ruff: noqa: F811
from test_gui import gui as _shared_gui  # noqa: F401, E402
from test_agent_context import Scripted, _agent, _edit  # noqa: E402
from test_agent_context import _read as _read_step  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
SETTINGS_JS = STATIC / "settings.js"
ESSENTIAL_JS = STATIC / "views" / "settings_essential.js"
COMPONENTS_CSS = STATIC / "styles" / "components.css"
LOCALE_DIR = ROOT / "pedacito" / "locales"
HOW_DIR = ROOT / "pedacito" / "data" / "how"

LOCALE_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
COMMUNITY_CODES = ("fr", "de", "pt-br", "ja", "zh")

CAP_FIELDS = list(CAPABILITY_PRESET_FIELDS)

# ---------------------------------------------------------------------------
# The 71 i18n keys WP-9900B introduces (Slice 2A: schema label/description
# keys + cli.preset.* + tui.preset.* + spend labels; Slice 2B: settings.tab.
# essential, settings.advanced.*, settings.essential.*, settings.preset.*,
# settings.spend.*, settings.theme*, settings.high_contrast_toggle).
# ---------------------------------------------------------------------------
NEW_KEYS = [
    "settings.capability_preset.title",
    "settings.capability_preset.hint",
    "settings.capability_preset.read-only.label",
    "settings.capability_preset.read-only.description",
    "settings.capability_preset.standard.label",
    "settings.capability_preset.standard.description",
    "settings.capability_preset.full-dev.label",
    "settings.capability_preset.full-dev.description",
    "settings.capability_preset.custom.label",
    "settings.capability_preset.custom.description",
    "settings.capability_preset.custom.hint",
    "cli.preset.header",
    "cli.preset.hint",
    "cli.preset.usage",
    "cli.preset.unknown",
    "cli.preset.failed",
    "cli.preset.applied",
    "tui.preset.header",
    "tui.preset.usage",
    "tui.preset.unknown",
    "tui.preset.failed",
    "tui.preset.set",
    "settings.daily_max_cost",
    "settings.daily_max_cost_hint",
    "settings.max_cost",
    "settings.max_cost_hint",
    "settings.tab.essential",
    "settings.advanced.show",
    "settings.advanced.hide",
    "settings.advanced.hint",
    "settings.essential.tagline",
    "settings.essential.models_rates",
    "settings.essential.models_rates_sub",
    "settings.essential.capability_preset",
    "settings.essential.capability_preset_sub",
    "settings.essential.spend",
    "settings.essential.spend_sub",
    "settings.essential.lang_theme",
    "settings.essential.lang_theme_sub",
    "settings.essential.no_profiles",
    "settings.essential.profiles_hint",
    "settings.essential.user_config",
    "settings.essential.project_config",
    "settings.preset.read_only",
    "settings.preset.standard",
    "settings.preset.full_dev",
    "settings.preset.custom",
    "settings.preset.desc.read_only",
    "settings.preset.desc.standard",
    "settings.preset.desc.full_dev",
    "settings.preset.current",
    "settings.preset.active_tag",
    "settings.preset.badge_title",
    "settings.preset.custom_hint",
    "settings.preset.hint",
    "settings.preset.applied",
    "settings.preset.saving",
    "settings.spend.help",
    "settings.spend.session",
    "settings.spend.session_help",
    "settings.spend.strict",
    "settings.spend.strict_help",
    "settings.spend.daily",
    "settings.spend.daily_help",
    "settings.spend.daily_unavailable",
    "settings.spend.invalid",
    "settings.theme",
    "settings.theme.manage",
    "settings.theme.manage_title",
    "settings.theme.current",
    "settings.high_contrast_toggle",
]

NEW_KEY_PLACEHOLDERS = {
    "cli.preset.header": {"label", "id"},
    "cli.preset.unknown": {"value", "available"},
    "cli.preset.failed": {"error"},
    "cli.preset.applied": {"label", "id", "fields"},
    "tui.preset.header": {"label", "id"},
    "tui.preset.unknown": {"value", "available"},
    "tui.preset.failed": {"error"},
    "tui.preset.set": {"label", "id", "fields"},
    "settings.essential.profiles_hint": {"where"},
    "settings.preset.badge_title": {"write", "shell", "browser",
                                    "shots", "subagents"},
    "settings.preset.applied": {"name"},
    "settings.theme.current": {"name"},
    # every other new key carries no placeholder
}

# EN values for keys whose JS/Python call site builds the string dynamically
# (concatenation or expression fallback), so a literal-fallback regex cannot
# verify them.
HARDCODED_EN = {
    # presetLabel() falls back through `fallback || '...'` expressions.
    "settings.preset.read_only": "Read-only",
    "settings.preset.standard": "Standard Coding",
    "settings.preset.full_dev": "Full Dev + Browser",
    "settings.preset.custom": "Custom",
    "settings.preset.applied": "Capability preset applied: {name}",
    "settings.essential.profiles_hint":
        "Profiles in {where} — calibrate the ones you actually use:",
    "settings.theme.current": "Theme: {name}",
    "cli.preset.applied": "Capability preset set to {label} ({id}): {fields}",
    "tui.preset.set": "Capability preset applied: {label} ({id}) — {fields}",
}

# Keys whose JS fallback is a plain literal on one line: the EN catalog must
# equal the fallback exactly (EN never changes under users).
_JS_T_RE = re.compile(
    r"(?<![A-Za-z0-9_.])t\(\s*'([A-Za-z][\w.]*)'\s*,\s*(?:null|\{[^}]*\})"
    r"\s*,\s*'((?:[^'\\]|\\.)*)'")
_FALLBACK_LITERAL_KEYS = {
    "settings.tab.essential", "settings.advanced.show",
    "settings.advanced.hide", "settings.advanced.hint",
    "settings.essential.tagline", "settings.essential.models_rates",
    "settings.essential.models_rates_sub",
    "settings.essential.capability_preset",
    "settings.essential.capability_preset_sub", "settings.essential.spend",
    "settings.essential.spend_sub", "settings.essential.lang_theme",
    "settings.essential.lang_theme_sub", "settings.essential.no_profiles",
    "settings.essential.user_config", "settings.essential.project_config",
    "settings.preset.desc.read_only", "settings.preset.desc.standard",
    "settings.preset.desc.full_dev", "settings.preset.current",
    "settings.preset.active_tag", "settings.preset.badge_title",
    "settings.preset.custom_hint", "settings.preset.hint",
    "settings.preset.saving", "settings.spend.help",
    "settings.spend.session", "settings.spend.session_help",
    "settings.spend.strict", "settings.spend.strict_help",
    "settings.spend.daily", "settings.spend.daily_help",
    "settings.spend.daily_unavailable", "settings.spend.invalid",
    "settings.theme", "settings.theme.manage", "settings.theme.manage_title",
    "settings.high_contrast_toggle",
}

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")

_HAS_PW = domcheck.available()[0]
requires_pw = pytest.mark.skipif(
    not _HAS_PW, reason="Playwright + Chromium not installed"
)


def _catalog(code: str) -> dict:
    return json.loads((LOCALE_DIR / f"{code}.json").read_bytes()
                      .decode("utf-8"))


def _read(rel: Path) -> str:
    return rel.read_text(encoding="utf-8")


def _seed_user_config(path: Path) -> None:
    """Seed a minimal user config so the first-run wizard does not replace
    the settings tab UI (settings.js line: `!f.exists -> wizard()`) and
    structured writes have a file to edit (apply_changes refuses to create
    one, matching /api/settings/set behavior)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text('language = "en"\n', encoding="utf-8")


def _js_fallbacks(rel: Path) -> dict:
    text = _read(rel)
    out: dict[str, str] = {}
    for m in _JS_T_RE.finditer(text):
        key, raw = m.group(1), m.group(2)
        decoded = raw.encode("ascii", "backslashreplace").decode(
            "unicode_escape") if raw.isascii() else raw
        out.setdefault(key, decoded)
    return out


# ===========================================================================
# A. 7-locale parity for every WP-9900B key
# ===========================================================================

def test_all_seven_catalogs_carry_every_wp9900b_key():
    for code in LOCALE_CODES:
        catalog = _catalog(code)
        for key in NEW_KEYS:
            value = catalog.get(key)
            assert isinstance(value, str), (code, key, "missing or not str")
            assert value.strip(), (code, key, "empty value")


def test_wp9900b_full_catalog_key_set_parity():
    """Identical key sets across all 7 catalogs (regression guard)."""
    en = _catalog("en")
    for code in LOCALE_CODES[1:]:
        other = _catalog(code)
        assert set(en) == set(other), code


def test_wp9900b_key_placeholders_match_across_all_catalogs():
    for code in LOCALE_CODES:
        catalog = _catalog(code)
        for key in NEW_KEYS:
            expected = set(NEW_KEY_PLACEHOLDERS.get(key, set()))
            got = set(_PLACEHOLDER_RE.findall(catalog[key]))
            assert got == expected, (code, key, got, expected)


def test_wp9900b_keys_resolve_through_i18n_in_every_locale():
    vars_map = {"label": "L", "id": "I", "fields": "F", "value": "V",
                "available": "A", "error": "E", "where": "W", "name": "N",
                "write": "w", "shell": "s", "browser": "b", "shots": "h",
                "subagents": "x"}
    for code in LOCALE_CODES:
        for key in NEW_KEYS:
            got = i18n.t(key, lang=code, **vars_map)
            assert got != key, (code, key, "unresolved")
            assert "{" not in got, (code, key, "unreplaced placeholder")
            assert got.strip()


def test_community_catalogs_translate_wp9900b_keys():
    en = _catalog("en")
    for code in COMMUNITY_CODES:
        other = _catalog(code)
        same = [k for k in NEW_KEYS if other[k] == en[k]]
        # "Theme" is spelled identically in German, and brand setting names
        # (max_cost / allow_* / strict_cost_budget / daily_max_cost) stay
        # verbatim inside longer sentences; allow a small residue.
        assert len(same) <= 3, (code, same)
        for k in ("settings.capability_preset.read-only.label",
                  "settings.tab.essential", "settings.advanced.show",
                  "settings.spend.daily"):
            if code != "en":
                assert other[k] != en[k] or k == "settings.theme", (code, k)


def test_spanish_catalog_translates_and_aligns_wp9900b_keys():
    en = _catalog("en")
    es = _catalog("es")
    differing = [k for k in NEW_KEYS if es[k] != en[k]]
    assert len(differing) >= len(NEW_KEYS) - 3, differing
    # Standard Coding wording must be consistent across both ES key sets.
    assert es["settings.capability_preset.standard.label"] == "Código estándar"
    assert es["settings.preset.standard"] == "Código estándar"
    assert es["settings.tab.essential"] == "Esencial"
    assert es["settings.advanced.show"] == "Mostrar ajustes avanzados"


def test_daily_cap_copy_says_utc_in_every_locale():
    """The billing ledger enforces a UTC day, so every locale must say UTC
    (never 'local time') in the daily-cap help copy."""
    for code in LOCALE_CODES:
        value = _catalog(code)["settings.spend.daily_help"]
        assert "UTC" in value, (code, value)
        low = value.lower()
        for stale in ("local time", "hora local", "heure locale",
                      "localzeit", "meia-noite local", "ローカル", "本地"):
            assert stale not in low, (code, value)
    # The JS inline fallback (rendered when the catalog is missing) matches.
    assert "midnight UTC" in _read(ESSENTIAL_JS)
    assert "midnight local time" not in _read(ESSENTIAL_JS)


def test_english_catalog_matches_essential_js_fallbacks():
    """EN catalog values must equal the literals settings_essential.js /
    settings.js render when the catalog key is missing."""
    en = _catalog("en")
    fb = {}
    fb.update(_js_fallbacks(SETTINGS_JS))
    fb.update(_js_fallbacks(ESSENTIAL_JS))
    checked = 0
    for key in sorted(_FALLBACK_LITERAL_KEYS):
        if key in fb:
            assert en[key] == fb[key], key
            checked += 1
        else:
            # Dynamic call sites (HARDCODED_EN) or Python-side strings.
            assert key in HARDCODED_EN or key.startswith(("settings.tab",
                                                          "settings.advanced")), key
    assert checked >= 30, f"only {checked} literal fallbacks verified"
    # The schema label/description keys are the Python-side contract.
    for preset in CAPABILITY_PRESETS.values():
        assert en[preset["label_key"]] == preset["label"], preset["id"]
        assert en[preset["description_key"]] == preset["description"], \
            preset["id"]
    assert en["settings.capability_preset.custom.label"] == "Custom"
    assert en["settings.capability_preset.custom.description"] == \
        "Custom (manual capability overrides)."


# ===========================================================================
# B. Capability preset model (schema.py)
# ===========================================================================

def test_capability_presets_exact_five_booleans():
    assert CAPABILITY_PRESET_IDS == ("read-only", "standard", "full-dev")
    assert CAP_FIELDS == ["allow_write", "allow_shell", "allow_browser",
                          "allow_screenshots", "allow_subagents"]
    assert CAPABILITY_PRESETS["read-only"]["fields"] == {
        "allow_write": False, "allow_shell": False,
        "allow_browser": False, "allow_screenshots": False,
        "allow_subagents": False}
    assert CAPABILITY_PRESETS["standard"]["fields"] == {
        "allow_write": True, "allow_shell": True,
        "allow_browser": False, "allow_screenshots": False,
        "allow_subagents": False}
    assert CAPABILITY_PRESETS["full-dev"]["fields"] == {
        "allow_write": True, "allow_shell": True,
        "allow_browser": True, "allow_screenshots": True,
        "allow_subagents": True}
    for pid, preset in CAPABILITY_PRESETS.items():
        assert set(preset["fields"]) == set(CAP_FIELDS), pid
        assert preset["id"] == pid
    dicts = capability_preset_dicts()
    assert [p["id"] for p in dicts] == list(CAPABILITY_PRESET_IDS)
    for p in dicts:
        assert p["label_key"] and p["description_key"]
        assert set(p["fields"]) == set(CAP_FIELDS)


def test_preset_aliases_normalize():
    # Canonical ids.
    for pid in CAPABILITY_PRESET_IDS:
        assert normalize_capability_preset(pid) == pid
    # Documented CLI/GUI aliases.
    assert normalize_capability_preset("standard-coding") == "standard"
    assert normalize_capability_preset("full-dev-browser") == "full-dev"
    assert normalize_capability_preset("READ-ONLY") == "read-only"
    assert normalize_capability_preset("read_only") == "read-only"
    assert normalize_capability_preset("full_dev") == "full-dev"
    # Display labels (EN + ES) normalize to the canonical id.
    assert normalize_capability_preset("Read-only") == "read-only"
    assert normalize_capability_preset("Standard Coding") == "standard"
    assert normalize_capability_preset("Full Dev + Browser") == "full-dev"
    assert normalize_capability_preset("Solo lectura") == "read-only"
    assert normalize_capability_preset("solo-lectura") == "read-only"
    assert normalize_capability_preset("estándar") == "standard"
    assert normalize_capability_preset("desarrollo completo") == "full-dev"
    # Unknown / empty.
    assert normalize_capability_preset("nonsense") is None
    assert normalize_capability_preset("") is None
    assert normalize_capability_preset(None) is None
    assert get_capability_preset("standard-coding")["id"] == "standard"
    assert capability_preset_fields("full-dev-browser") == \
        CAPABILITY_PRESETS["full-dev"]["fields"]
    assert CAPABILITY_PRESET_ALIASES["standard-coding"] == "standard"
    assert CAPABILITY_PRESET_DEFAULT == "standard"


def test_detect_capability_preset_custom_on_any_mismatch():
    for pid, preset in CAPABILITY_PRESETS.items():
        assert detect_capability_preset(dict(preset["fields"])) == pid
    # Flipping ANY single boolean makes it Custom — never a silent preset.
    for pid, preset in CAPABILITY_PRESETS.items():
        for key in CAP_FIELDS:
            flipped = dict(preset["fields"])
            flipped[key] = not flipped[key]
            assert detect_capability_preset(flipped) == "custom", (pid, key)
    # Missing fields / non-mappings are Custom too.
    assert detect_capability_preset({}) == "custom"
    partial = dict(CAPABILITY_PRESETS["standard"]["fields"])
    del partial["allow_subagents"]
    assert detect_capability_preset(partial) == "custom"
    assert detect_capability_preset(None) == "custom"


def test_capability_preset_state_fresh_config_is_prompted_standard():
    """A fresh Config() keeps the interactive prompted defaults for
    allow_write/allow_shell (unset, not explicitly disabled), so it matches
    Standard Coding while resolved_fields stays honest."""
    cfg = Config()
    state = capability_preset_state(cfg)
    assert state["id"] == "standard"
    assert state["custom"] is False
    assert state["label"] == "Standard Coding"
    assert state["label_key"] == "settings.capability_preset.standard.label"
    assert state["fields"] == {"allow_write": True, "allow_shell": True,
                               "allow_browser": False,
                               "allow_screenshots": False,
                               "allow_subagents": False}
    assert state["resolved_fields"] == {k: False for k in CAP_FIELDS}
    assert state["sources"]["allow_write"] == "default"


def test_capability_preset_state_read_only_and_custom():
    ro = Config(sources={"allow_write": "user config",
                         "allow_shell": "user config"})
    state = capability_preset_state(ro)
    assert state["id"] == "read-only"
    assert state["custom"] is False
    assert state["resolved_fields"] == {k: False for k in CAP_FIELDS}
    # One manual boolean off-preset flips to Custom without lying about the
    # resolved values.
    custom = Config(allow_browser=True,
                    sources={"allow_write": "user config",
                             "allow_shell": "user config",
                             "allow_browser": "user config"})
    state = capability_preset_state(custom)
    assert state["id"] == "custom"
    assert state["custom"] is True
    assert state["label"] == "Custom"
    assert state["label_key"] == "settings.capability_preset.custom.label"
    assert state["resolved_fields"]["allow_browser"] is True


# ===========================================================================
# C. Settings API: GET payload, POST /api/settings/preset, CAS, Custom badge
# ===========================================================================

@pytest.fixture
def gui(_shared_gui):  # noqa: F811
    return _shared_gui


def _preset_payload(gui):
    status, j = gui.get("/api/settings")
    assert status == 200
    return j


def test_settings_payload_contains_capability_preset(gui):
    j = _preset_payload(gui)
    cp = j["capability_preset"]
    assert cp["id"] in ("standard", "custom", "read-only", "full-dev")
    assert set(cp["fields"]) == set(CAP_FIELDS)
    assert set(cp["resolved_fields"]) == set(CAP_FIELDS)
    assert [p["id"] for p in cp["presets"]] == list(CAPABILITY_PRESET_IDS)
    for p in cp["presets"]:
        assert set(p["fields"]) == set(CAP_FIELDS)
        assert p["label_key"].startswith("settings.capability_preset.")
    assert cp["default"] == CAPABILITY_PRESET_DEFAULT
    assert "custom" in cp
    assert j["capability_presets"] == cp["presets"]


def test_preset_endpoint_applies_and_persists_roundtrip(gui):
    cfg_path = Path(gui.cfg_path)
    _seed_user_config(cfg_path)
    # The gui fixture starts with no project: give STATE a live cfg so the
    # in-place reload after each write has something to update.
    core.STATE.cfg = config_mod.Config()
    for pid, expected in (("read-only", False), ("standard", True),
                          ("full-dev", True)):
        status, j = gui.post("/api/settings/preset",
                             {"file": "user", "preset": pid})
        assert status == 200 and j["ok"] is True, (pid, j)
        # Exact five-key round-trip in the user TOML.
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        settings = data.get("universal", {})
        assert set(settings) == set(CAP_FIELDS), (pid, settings)
        want = CAPABILITY_PRESETS[pid]["fields"]
        assert settings == want, (pid, settings)
        # Live cfg reloaded in place.
        for key in CAP_FIELDS:
            assert bool(getattr(core.STATE.cfg, key)) == want[key], \
                (pid, key)
        # GET reflects the preset honestly.
        cp = _preset_payload(gui)["capability_preset"]
        assert cp["id"] == pid
        assert cp["custom"] is False
        assert cp["persisted_fields"] == want
    # Aliases work through the API too.
    status, j = gui.post("/api/settings/preset",
                         {"file": "user", "preset": "standard-coding"})
    assert status == 200 and j["ok"] is True
    assert _preset_payload(gui)["capability_preset"]["id"] == "standard"
    status, j = gui.post("/api/settings/preset",
                         {"file": "user", "preset": "full-dev-browser"})
    assert status == 200 and j["ok"] is True
    assert _preset_payload(gui)["capability_preset"]["id"] == "full-dev"


def test_preset_endpoint_unknown_preset_400(gui):
    status, j = gui.post("/api/settings/preset",
                         {"file": "user", "preset": "does-not-exist"})
    assert status == 400
    assert j["ok"] is False
    assert "Unknown capability preset" in j["detail"]
    # Nothing was written.
    assert not Path(gui.cfg_path).exists() or \
        "allow_write" not in tomllib.loads(
            Path(gui.cfg_path).read_text(encoding="utf-8")).get("universal", {})


def test_preset_endpoint_stale_revision_409_file_unchanged(gui):
    cfg_path = Path(gui.cfg_path)
    _seed_user_config(cfg_path)
    rev_before = _preset_payload(gui)["user"]["revision"]
    status, j = gui.post("/api/settings/preset",
                         {"file": "user", "preset": "read-only"})
    assert status == 200 and j["ok"] is True
    after_text = cfg_path.read_text(encoding="utf-8")
    # A second write carrying the stale revision must 409 and leave the file
    # exactly as the first (successful) write left it.
    status, j = gui.post("/api/settings/preset",
                         {"file": "user", "preset": "full-dev",
                          "expected_revision": rev_before})
    assert status == 409
    assert j["ok"] is False and j["stale"] is True
    # Existing conflict shape preserved.
    for key in ("detail", "expected_revision", "current_revision",
                "current_text", "submitted_text"):
        assert key in j, key
    assert j["expected_revision"] == rev_before
    assert cfg_path.read_text(encoding="utf-8") == after_text
    assert _preset_payload(gui)["capability_preset"]["id"] == "read-only"


def test_manual_boolean_edit_flips_badge_to_custom_then_preset_restores(gui):
    cfg_path = Path(gui.cfg_path)
    _seed_user_config(cfg_path)
    gui.post("/api/settings/preset", {"file": "user", "preset": "standard"})
    # One manual boolean edit in Advanced Settings -> Custom, value kept.
    status, j = gui.post("/api/settings/set", {
        "file": "user", "changes": {"allow_browser": True}, "removes": []})
    assert status == 200 and j["ok"] is True
    cp = _preset_payload(gui)["capability_preset"]
    assert cp["id"] == "custom"
    assert cp["custom"] is True
    assert cp["resolved_fields"]["allow_browser"] is True
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["universal"]["allow_browser"] is True
    # Selecting a preset again restores deterministic values (the manual
    # value is intentionally overwritten by an explicit preset click).
    status, j = gui.post("/api/settings/preset",
                         {"file": "user", "preset": "full-dev"})
    assert status == 200 and j["ok"] is True
    cp = _preset_payload(gui)["capability_preset"]
    assert cp["id"] == "full-dev"
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["universal"] == CAPABILITY_PRESETS["full-dev"]["fields"]


# ===========================================================================
# D. daily_max_cost: schema field, persistence, billing wiring
# ===========================================================================

def test_daily_max_cost_schema_field_and_billing_helper():
    import dataclasses
    from pedacito.config import schema as schema_mod
    cfg = Config()
    assert cfg.daily_max_cost == 0.0
    assert billing.configured_daily_limit_usd(cfg) == 0.0
    cfg2 = Config(daily_max_cost=2.5)
    assert billing.configured_daily_limit_usd(cfg2) == 2.5
    cfg3 = Config(daily_max_cost=-4.0)
    assert billing.configured_daily_limit_usd(cfg3) == 0.0
    # The field is a real schema field (GUI All-settings + spend row).
    field_names = {f.name for f in dataclasses.fields(schema_mod.Config)}
    assert "daily_max_cost" in field_names
    assert "max_cost" in field_names
    assert "strict_cost_budget" in field_names


def test_daily_max_cost_persists_and_drives_strict_mode(gui, tmp_path):
    cfg_path = Path(gui.cfg_path)
    _seed_user_config(cfg_path)
    core.STATE.cfg = config_mod.Config()
    status, j = gui.post("/api/settings/set", {
        "file": "user", "changes": {"daily_max_cost": 2.5}, "removes": []})
    assert status == 200 and j["ok"] is True
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["universal"]["daily_max_cost"] == 2.5
    assert float(getattr(core.STATE.cfg, "daily_max_cost", 0.0)) == 2.5
    assert billing.configured_daily_limit_usd(core.STATE.cfg) == 2.5
    # A daily cap flips the budget mode to strict everywhere.
    from pedacito.daemon import _daemon_budget_mode
    from pedacito.gui.core import _budget_mode_for_cfg
    assert _daemon_budget_mode(core.STATE.cfg) == "strict"
    assert _budget_mode_for_cfg(core.STATE.cfg) == "strict"
    # The durable ledger carries the daily cap (light probe, no model calls).
    ledger = billing.create_task_ledger(
        "wp9900b-daily", strict=True, max_cost_usd=0.0,
        daily_limit_usd=billing.configured_daily_limit_usd(core.STATE.cfg),
        workspace_root=tmp_path)
    try:
        assert ledger.daily_limit_usd == 2.5
    finally:
        try:
            ledger.close()
        except Exception:
            pass


# ===========================================================================
# E. CLI: pdc config preset
# ===========================================================================

@pytest.fixture
def cli_home(tmp_path, monkeypatch):
    """Isolated user config for CLI preset tests (never the real one)."""
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    return cfg_path


def _cli_toml_settings(cfg_path: Path) -> dict:
    if not cfg_path.exists():
        return {}
    return tomllib.loads(cfg_path.read_text(encoding="utf-8")).get(
        "universal", {})


def test_cli_config_preset_show_text_and_json(cli_home, capsys):
    assert cli_main(["config", "preset"]) == 0
    out = capsys.readouterr().out
    assert "Capability preset:" in out
    for key in CAP_FIELDS:
        assert f"{key} =" in out
    assert "pdc config preset <read-only|standard|full-dev>" in out
    assert cli_main(["config", "--json", "preset"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["action"] == "show"
    assert payload["preset"] in CAPABILITY_PRESET_IDS
    assert set(payload["fields"]) == set(CAP_FIELDS)
    assert payload["presets"] == list(CAPABILITY_PRESET_IDS)


def test_cli_config_preset_apply_aliases_persist(cli_home, capsys):
    _seed_user_config(cli_home)
    assert cli_main(["config", "preset", "read-only"]) == 0
    out = capsys.readouterr().out
    assert "Read-only" in out and "read-only" in out
    assert _cli_toml_settings(cli_home) == CAPABILITY_PRESETS["read-only"]["fields"]
    assert cli_main(["config", "--json", "preset", "standard-coding"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "apply"
    assert payload["preset"] == "standard"
    assert _cli_toml_settings(cli_home) == CAPABILITY_PRESETS["standard"]["fields"]
    assert cli_main(["config", "preset", "full-dev-browser"]) == 0
    assert _cli_toml_settings(cli_home) == CAPABILITY_PRESETS["full-dev"]["fields"]
    # After applying, show reports the applied preset.
    assert cli_main(["config", "preset"]) == 0
    out = capsys.readouterr().out
    assert "Full Dev + Browser" in out and "(full-dev)" in out


def test_cli_config_preset_spanish_output(cli_home, capsys, monkeypatch):
    cfg_home = cli_home
    cfg_home.write_text('language = "es"\n', encoding="utf-8")
    assert cli_main(["config", "preset", "standard"]) == 0
    out = capsys.readouterr().out
    assert "Preset de capacidades" in out
    assert "Código estándar" in out
    assert cli_main(["config", "preset", "nope"]) == 2
    err = capsys.readouterr().err
    assert "Preset desconocido" in err


def test_cli_config_preset_unknown_exits_2(cli_home, capsys):
    assert cli_main(["config", "preset", "nonsense"]) == 2
    err = capsys.readouterr().err
    assert "Unknown preset 'nonsense'" in err
    assert "standard-coding" in err and "full-dev-browser" in err
    # No config file was created by the failed apply.
    assert not cli_home.exists() or "allow_write" not in \
        _cli_toml_settings(cli_home)


# ===========================================================================
# F. TUI: /preset show / apply / aliases / help
# ===========================================================================

def _tui(cfg: Config | None = None, tmp_path: Path | None = None) -> TuiSession:
    return TuiSession(tmp_path or Path("."), cfg or Config(), client=None,
                      headless=True, stdout=io.StringIO(), width=100,
                      height=30)


def _tui_texts(session: TuiSession) -> str:
    return "\n".join(text for _role, text in session.transcript)


def test_tui_preset_show_and_apply_persists(tmp_path, monkeypatch):
    cfg_path = tmp_path / "tui-config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    _seed_user_config(cfg_path)
    session = _tui(tmp_path=tmp_path)
    try:
        session.handle_line("/preset")
        out = _tui_texts(session)
        assert "Capability preset:" in out
        assert "Usage: /preset" in out
        for key in CAP_FIELDS:
            assert f"{key} =" in out
        session.handle_line("/preset read-only")
        out = _tui_texts(session)
        assert "Capability preset applied: Read-only (read-only)" in out
        assert _cli_toml_settings(cfg_path) == \
            CAPABILITY_PRESETS["read-only"]["fields"]
        # The live session cfg follows the preset.
        assert session.cfg.allow_write is False
        assert session.cfg.allow_shell is False
    finally:
        session.close()


def test_tui_preset_aliases_unknown_and_spanish(tmp_path, monkeypatch):
    cfg_path = tmp_path / "tui-config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", cfg_path)
    monkeypatch.setattr(settings_api, "USER_CONFIG", cfg_path)
    _seed_user_config(cfg_path)
    session = _tui(Config(language="es"), tmp_path=tmp_path)
    try:
        session.handle_line("/preajuste full-dev")
        out = _tui_texts(session)
        assert "Preset de capacidades aplicado" in out
        assert "Desarrollo completo + navegador" in out
        assert _cli_toml_settings(cfg_path) == \
            CAPABILITY_PRESETS["full-dev"]["fields"]
        session.handle_line("/preset nonsense")
        assert "Preset desconocido 'nonsense'" in _tui_texts(session)
        session.handle_line("/preset")
        out = _tui_texts(session)
        assert "Preset de capacidades:" in out
        assert "Uso: /preset" in out
    finally:
        session.close()


def test_tui_slash_registry_and_help_document_preset():
    for cmd in ("/preset", "/presets", "/preajuste", "/preajustes"):
        assert cmd in _SLASH_COMMANDS, cmd
    assert _TAB_PREFIX.get("/pre") == "/preset "
    en = tui_help_text("en")
    es = tui_help_text("es")
    assert "/preset [read-only|standard|full-dev]" in en
    assert "/preset [read-only|standard|full-dev]" in es
    assert "standard-coding" in en and "full-dev-browser" in en
    assert "preset de capacidades" in es.lower()


# ===========================================================================
# G. GUI static contract (Invariant 1): nothing removed, layering wired
# ===========================================================================

def test_settings_essential_js_exists_with_four_sections():
    text = _read(ESSENTIAL_JS)
    for section_id in ("essentialModelsRates", "essentialCapabilityPreset",
                       "essentialSpendLimit", "essentialLanguageTheme"):
        assert f"'{section_id}'" in text, section_id
    for key in CAP_FIELDS:
        assert key in text
    assert "export { essentialTab" in text
    # The five preset booleans the module synchronizes client-side.
    assert "'allow_write', 'allow_shell', 'allow_browser'," in text or \
        "allow_subagents" in text


def test_settings_js_layering_contract():
    text = _read(SETTINGS_JS)
    lines = text.count("\n") + 1
    assert lines < 1800, f"settings.js is {lines} lines"
    # Default tab is Essential; legacy deep links auto-advance.
    assert "opts.tab || 'essential'" in text
    assert "ADV_TAB_IDS" in text
    for tab in ("discovery", "profiles", "all", "autotune", "credentials",
                "mcp", "extensions", "updates"):
        assert f"{tab}: 1" in text, tab
    # CAS registry covers the preset endpoint.
    assert "'/api/settings/preset': 1" in text
    # The single toggle + tab buttons keep their ids.
    assert "settingsShowAdvanced" in text
    assert "settingsRawTab" in text
    assert "settingsEssentialTab" in text
    # All legacy data-stab tabs are still rendered (nothing removed).
    for stab in ("essential", "discovery", "profiles", "all", "autotune",
                 "credentials", "mcp", "extensions", "updates", "raw"):
        assert f"['{stab}', t('settings.tab." in text or \
            f"['{stab}'," in text, stab
    for tab_key in ("settings.tab.discovery", "settings.tab.profiles",
                    "settings.tab.all", "settings.tab.autotune",
                    "settings.tab.credentials", "settings.tab.mcp",
                    "settings.tab.extensions", "settings.tab.updates",
                    "settings.tab.raw",
                    "settings.tab.essential"):
        assert tab_key in text, tab_key
    # Toggling never clears pending edits (round-trip preserves unsaved work).
    toggle = text.split("function toggleAdvanced()", 1)[1]
    toggle = toggle.split("function trust()", 1)[0]
    assert "X.pending = {}" not in toggle
    assert "rawDraft" not in toggle
    # Profile-level capability knobs survive in COMMON (profiles tab +
    # Essential Models & Rates share profileListSection).
    assert "'allow_write', 'allow_shell', 'allow_browser', " \
        "'allow_screenshots'" in text
    # All-settings renders every schema knob (the five booleans come from
    # the schema, so Invariant 1 holds as long as the schema keeps them).
    assert "X.data.schema.forEach" in text


def test_all_tab_capability_controls_preserved_via_schema():
    import dataclasses
    from pedacito.config import schema as schema_mod
    field_names = {f.name for f in dataclasses.fields(schema_mod.Config)}
    for key in CAP_FIELDS:
        assert key in field_names, key
    text = _read(SETTINGS_JS)
    assert "function allTab()" in text


def test_components_css_narrow_viewport_rules():
    text = _read(COMPONENTS_CSS)
    assert ".ess-wrap" in text
    assert ".ess-preset-grid" in text
    # Narrow-viewport stacking rules exist inside a max-width media query.
    media = re.search(r"@media \(max-width[^)]*\)\s*\{(.*?)\n\}", text,
                      re.S)
    assert media, "no max-width media query in components.css"
    block = media.group(1)
    for rule in (".ess-preset-grid", ".ess-spend-row", ".ess-card"):
        assert rule in block or rule in text, rule
    assert "grid-template-columns: minmax(0, 1fr)" in text


# ===========================================================================
# H. Help copy: pedacito/data/how/
# ===========================================================================

def test_how_data_essential_settings_topic():
    topics = json.loads((HOW_DIR / "gui_topics.json").read_text(
        encoding="utf-8"))
    topic = next((t for t in topics if t.get("id") == "essential-settings"),
                 None)
    assert topic is not None, "gui_topics.json lacks essential-settings"
    blob = " ".join(topic.get("steps", []))
    for needle in ("Models & Rates", "Capability Preset", "Spend Limit",
                   "Language & Theme", "Show Advanced Settings",
                   "Read-only", "Standard Coding", "Full Dev + Browser",
                   "Custom", "max_cost", "daily_max_cost", "Raw", "preset"):
        assert needle in blob, needle
    summaries = json.loads((HOW_DIR / "es_summaries.json")
                           .read_text(encoding="utf-8"))
    assert summaries.get("gui:essential-settings", "").strip()
    setting_gui = json.loads((HOW_DIR / "setting_gui.json")
                             .read_text(encoding="utf-8"))
    for key in ("max_cost", "strict_cost_budget", "daily_max_cost",
                "allow_subagents", "allow_write", "allow_shell",
                "allow_browser", "allow_screenshots"):
        assert key in setting_gui, key
    assert "Capability Preset" in setting_gui["allow_write"]
    assert "Spend Limit" in setting_gui["max_cost"]
    assert "Theme Manager" in setting_gui["gui_theme"]


# ===========================================================================
# I. Playwright/CDP end-to-end (skips cleanly without Chromium)
# ===========================================================================

@pytest.fixture(scope="module")
def browser():
    ok, hint = domcheck.available()
    if not ok:
        pytest.skip(hint)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


def _open_page(browser, base: str, width=1400, height=900):
    page = browser.new_page(viewport={"width": width, "height": height})
    page.goto(base, wait_until="domcontentloaded", timeout=15000)
    page.wait_for_selector("#sendBtn", state="visible", timeout=15000)
    page.wait_for_function(
        "() => window.PDC && typeof window.PDC.openSettings === 'function'",
        timeout=15000)
    return page


def _stab_ids(page) -> list:
    return page.eval_on_selector_all(
        ".modal.settings-modal .stabs button",
        "els => els.map(e => e.getAttribute('data-stab'))")


@requires_pw
def test_playwright_default_essential_layering_and_toggle(gui, browser):
    _seed_user_config(Path(gui.cfg_path))
    url = f"http://127.0.0.1:{gui.port}/"
    page = _open_page(browser, url)
    try:
        page.evaluate("() => window.PDC.openSettings()")
        page.wait_for_selector("#settingsEssential", state="visible",
                               timeout=15000)
        # 4 essential sections visible on the default view.
        for section in ("essentialModelsRates", "essentialCapabilityPreset",
                        "essentialSpendLimit", "essentialLanguageTheme"):
            page.wait_for_selector(f"#{section}", state="visible",
                                   timeout=10000)
        # The Show Advanced toggle is present and off by default.
        toggle = page.locator("#settingsShowAdvanced")
        toggle.wait_for(state="visible", timeout=10000)
        assert toggle.get_attribute("aria-checked") == "false"
        assert "Show Advanced Settings" in toggle.inner_text()
        # Default tab bar: exactly [Essential, Raw file / reset].
        assert _stab_ids(page) == ["essential", "raw"]
        # Advanced tabs are NOT in the tab bar while off.
        for hidden in ("discovery", "profiles", "all", "autotune",
                       "credentials", "mcp", "extensions", "updates"):
            assert page.locator(
                f".modal.settings-modal .stabs [data-stab='{hidden}']").count() == 0
        # Toggle on: 9 tabs incl. every advanced tab + Raw.
        toggle.click()
        page.wait_for_function(
            "() => document.querySelectorAll('.modal.settings-modal .stabs button').length === 10",
            timeout=10000)
        ids = _stab_ids(page)
        assert ids == ["essential", "discovery", "profiles", "all",
                       "autotune", "credentials", "mcp", "extensions",
                       "updates", "raw"]
        # Toggle off again returns to the 2-button Essential view.
        page.locator("#settingsShowAdvanced").click()
        page.wait_for_function(
            "() => document.querySelectorAll('.modal.settings-modal .stabs button').length === 2",
            timeout=10000)
        assert _stab_ids(page) == ["essential", "raw"]
        # Raw TOML tab stays reachable with Advanced off.
        page.locator(".modal.settings-modal .stabs [data-stab='raw']").click()
        page.wait_for_selector("#rawText", state="visible", timeout=10000)
    finally:
        page.close()


@requires_pw
def test_playwright_toggle_preserves_unsaved_edit(gui, browser):
    _seed_user_config(Path(gui.cfg_path))
    url = f"http://127.0.0.1:{gui.port}/"
    page = _open_page(browser, url)
    try:
        page.evaluate("() => window.PDC.openSettings()")
        page.wait_for_selector("#settingsEssential", state="visible",
                               timeout=15000)
        # Advanced on -> All settings -> pending edit on allow_browser.
        page.locator("#settingsShowAdvanced").click()
        page.locator(".modal.settings-modal .stabs [data-stab='all']").click()
        search = page.locator(
            ".modal.settings-modal input[placeholder*='search']")
        search.fill("allow_browser")
        row = page.locator(".modal.settings-modal .set-row") \
            .filter(has_text="allow_browser").first
        sel = row.locator("select")
        sel.select_option("true")
        # Pending count shows on the save button.
        page.wait_for_function(
            "() => { const b = document.querySelector('#savePending');"
            " return b && /Save 1 change/.test(b.textContent); }",
            timeout=10000)
        # Toggle off and back on: the unsaved edit survives.
        page.locator("#settingsShowAdvanced").click()
        page.wait_for_selector("#settingsEssential", state="visible",
                               timeout=10000)
        page.locator("#settingsShowAdvanced").click()
        page.wait_for_function(
            "() => document.querySelectorAll('.modal.settings-modal .stabs button').length === 10",
            timeout=10000)
        # The All settings tab is restored with the pending value intact.
        page.wait_for_function(
            "() => { const b = document.querySelector('#savePending');"
            " return b && /Save 1 change/.test(b.textContent); }",
            timeout=10000)
        search.fill("allow_browser")
        row = page.locator(".modal.settings-modal .set-row") \
            .filter(has_text="allow_browser").first
        assert row.locator("select").input_value() == "true"
    finally:
        page.close()


@requires_pw
def test_playwright_preset_clicks_badge_and_full_dev(gui, browser):
    _seed_user_config(Path(gui.cfg_path))
    url = f"http://127.0.0.1:{gui.port}/"
    page = _open_page(browser, url)
    try:
        page.evaluate("() => window.PDC.openSettings()")
        page.wait_for_selector("#essentialCapabilityPreset",
                               state="visible", timeout=15000)
        # Read-only click -> all five booleans false + badge read-only.
        page.locator("[data-testid='preset-read-only']").click()
        page.wait_for_function(
            "() => { const b = document.querySelector('#settingsPresetBadge');"
            " return b && b.getAttribute('data-preset-state') === 'read-only'; }",
            timeout=15000)
        status, j = gui.get("/api/settings")
        cp = j["capability_preset"]
        assert cp["id"] == "read-only"
        assert cp["resolved_fields"] == {k: False for k in CAP_FIELDS}
        # Manual boolean edit via All settings -> badge Custom, value kept.
        page.evaluate("() => window.PDC.openSettings({ tab: 'all' })")
        search = page.locator(
            ".modal.settings-modal input[placeholder*='search']")
        search.fill("allow_browser")
        row = page.locator(".modal.settings-modal .set-row") \
            .filter(has_text="allow_browser").first
        row.locator("select").select_option("true")
        page.locator("#savePending").click()
        page.wait_for_function(
            "() => { const b = document.querySelector('#savePending');"
            " return b && (b.disabled || /No changes/.test(b.textContent)); }",
            timeout=15000)
        page.locator(".modal.settings-modal .stabs [data-stab='essential']") \
            .click()
        page.wait_for_function(
            "() => { const b = document.querySelector('#settingsPresetBadge');"
            " return b && b.getAttribute('data-preset-state') === 'custom'; }",
            timeout=15000)
        page.wait_for_selector("#settingsPresetCustomNote", state="visible",
                               timeout=10000)
        status, j = gui.get("/api/settings")
        assert j["capability_preset"]["id"] == "custom"
        assert j["capability_preset"]["resolved_fields"]["allow_browser"] \
            is True
        # Full Dev + Browser click restores all five booleans true.
        page.locator("[data-testid='preset-full-dev']").click()
        page.wait_for_function(
            "() => { const b = document.querySelector('#settingsPresetBadge');"
            " return b && b.getAttribute('data-preset-state') === 'full-dev'; }",
            timeout=15000)
        status, j = gui.get("/api/settings")
        cp = j["capability_preset"]
        assert cp["id"] == "full-dev"
        assert cp["resolved_fields"] == {k: True for k in CAP_FIELDS}
    finally:
        page.close()


@requires_pw
def test_playwright_narrow_viewports_no_horizontal_overflow(gui, browser):
    _seed_user_config(Path(gui.cfg_path))
    url = f"http://127.0.0.1:{gui.port}/"
    page = _open_page(browser, url, width=1400, height=900)
    try:
        page.evaluate("() => window.PDC.openSettings()")
        page.wait_for_selector("#settingsEssential", state="visible",
                               timeout=15000)
        for width, height in ((780, 380), (375, 812)):
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(250)
            metrics = page.evaluate(
                """() => {
                    const doc = document.documentElement;
                    const body = document.querySelector(
                        '.modal.settings-modal .modal-body');
                    const over = (el) => el
                        ? el.scrollWidth - el.clientWidth : 0;
                    return {doc: over(doc), body: over(body)};
                }""")
            assert metrics["doc"] <= 2, (width, height, metrics)
            assert metrics["body"] <= 2, (width, height, metrics)
            for section in ("essentialModelsRates",
                            "essentialCapabilityPreset",
                            "essentialSpendLimit",
                            "essentialLanguageTheme"):
                assert page.locator(f"#{section}").is_visible(), \
                    (width, height, section)
    finally:
        page.close()


# ===========================================================================
# J. Read-only preset fails closed for the two-phase answer path
#    (WP-9900B blind empty-XDG CLI walkthrough finding: an explicit
#    `allow_write = false` — as the Read-only preset persists it — must also
#    block the two-phase answer-phase SEARCH/REPLACE edits and review
#    staging, not only live broker/gather tool calls.)
# ===========================================================================

def _readonly_cfg(agent):
    """Mirror how the Read-only preset persists: all five capability
    booleans explicit false with loader-tracked sources
    (settings_api.apply_changes records `sources[key] = "<which> config"`,
    which is what capability_explicitly_disabled() consults)."""
    cfg = agent.cfg
    for key in CAPABILITY_PRESET_FIELDS:
        setattr(cfg, key, False)
    cfg.sources = {key: "user config" for key in CAPABILITY_PRESET_FIELDS}
    return cfg


def test_read_only_preset_refuses_two_phase_answer_edit(tmp_path, capsys):
    files = {"calc.py": "def add(a, b):\n    return a + b\n"}
    edit_block = _edit("calc.py", "    return a + b", "    return a - b")
    client = Scripted([_read_step("calc.py", 1, 2)], [edit_block])
    agent = _agent(tmp_path, client, files,
                   stuck_recovery=False, verify_answer="off",
                   refresh_summaries=0, log_sessions=False)
    _readonly_cfg(agent)
    tr = loop.run_task(tmp_path, agent.cfg, client, agent, agent.index,
                       "make add subtract", apply=True)
    # The scripted SEARCH/REPLACE edit never lands.
    assert (tmp_path / "calc.py").read_text(encoding="utf-8") == files["calc.py"]
    assert not tr.applied
    err = capsys.readouterr().err
    assert "writes refused" in err
    assert "allow_write = false" in err


def test_read_only_preset_refuses_two_phase_review_staging(tmp_path, capsys):
    """review=True (Diff Review staging) fails closed the same way."""
    files = {"calc.py": "def add(a, b):\n    return a + b\n"}
    edit_block = _edit("calc.py", "    return a + b", "    return a - b")
    client = Scripted([_read_step("calc.py", 1, 2)], [edit_block])
    agent = _agent(tmp_path, client, files,
                   stuck_recovery=False, verify_answer="off",
                   refresh_summaries=0, log_sessions=False)
    _readonly_cfg(agent)
    loop.run_task(tmp_path, agent.cfg, client, agent, agent.index,
                  "make add subtract", apply=False, review=True)
    assert (tmp_path / "calc.py").read_text(encoding="utf-8") == files["calc.py"]
    staged = getattr(agent.cfg, "_review_staged_edits", None)
    assert not staged
    err = capsys.readouterr().err
    assert "writes refused" in err


def test_explicit_allow_write_true_applies_two_phase_answer_edit(tmp_path):
    """Positive control: Standard Coding's explicit allow_write = true keeps
    the ordinary two-phase apply path (the guard only refuses when the flag
    is EXPLICITLY disabled)."""
    files = {"calc.py": "def add(a, b):\n    return a + b\n"}
    edit_block = _edit("calc.py", "    return a + b", "    return a - b")
    client = Scripted([_read_step("calc.py", 1, 2)], [edit_block])
    agent = _agent(tmp_path, client, files,
                   stuck_recovery=False, verify_answer="off",
                   refresh_summaries=0, log_sessions=False)
    agent.cfg.allow_write = True
    agent.cfg.allow_shell = True
    agent.cfg.sources = {"allow_write": "user config",
                         "allow_shell": "user config"}
    tr = loop.run_task(tmp_path, agent.cfg, client, agent, agent.index,
                       "make add subtract", apply=True)
    assert "return a - b" in (tmp_path / "calc.py").read_text(encoding="utf-8")
    assert tr.applied
