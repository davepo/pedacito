"""WP-6004b: community UI locales, WCAG AAA high-contrast themes and the
screen-reader TUI.

Covers the seven interface catalogs (valid UTF-8 JSON, identical keys, the
same `{placeholder}` names as English, language names for every code), the
region-tagged language spellings, the two high-contrast themes (WCAG AAA
contrast and their GUI CSS twins), screen-reader detection from the
environment, the flag and the config, linear `[TAG]` output with no frame and
no ANSI, cp1252-safe encoding, and the `/a11y` toggle.
"""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import cli, i18n, themes
from pedacito import config as config_mod
from pedacito.config import Config
from pedacito.tui import TuiSession, run_tui
from pedacito.tui.common import (screen_reader_requested, sr_encode, sr_rows,
                                 sr_tag)

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "pedacito" / "locales"
STATIC = ROOT / "pedacito" / "gui" / "static"

UI_CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
COMMUNITY_CODES = ("fr", "de", "pt-br", "ja", "zh")
HC_THEMES = ("high_contrast_dark", "high_contrast_light")
SR_TAGS = ("[STATUS]", "[TOOL]", "[DIFF]", "[PERMISSION]")
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def _catalog(code: str) -> dict:
    data = json.loads((LOCALES / f"{code}.json").read_bytes().decode("utf-8"))
    assert isinstance(data, dict), code
    return data


# ------------------------------------------------------------ UI catalogs ----

def test_every_ui_locale_is_a_shipped_supported_language():
    assert i18n.SUPPORTED_LANGUAGES == UI_CODES
    assert tuple(config_mod._ENUM_FIELDS["language"]) == UI_CODES
    assert i18n.DOC_LANGUAGES == ("en", "es")


@pytest.mark.parametrize("code", UI_CODES)
def test_catalog_is_utf8_json_with_non_empty_strings(code):
    catalog = _catalog(code)
    assert catalog, code
    for key, value in catalog.items():
        assert isinstance(key, str) and key, (code, key)
        assert isinstance(value, str) and value.strip(), (code, key)


@pytest.mark.parametrize("code", UI_CODES)
def test_catalog_has_exactly_the_english_key_set(code):
    en = _catalog("en")
    other = _catalog(code)
    assert set(other) == set(en), {
        "missing": sorted(set(en) - set(other)),
        "extra": sorted(set(other) - set(en)),
    }


@pytest.mark.parametrize("code", UI_CODES)
def test_catalog_placeholders_match_english_per_key(code):
    en = _catalog("en")
    other = _catalog(code)
    mismatched = [
        (key, sorted(set(_PLACEHOLDER.findall(en[key]))),
         sorted(set(_PLACEHOLDER.findall(other[key]))))
        for key in en
        if set(_PLACEHOLDER.findall(en[key]))
        != set(_PLACEHOLDER.findall(other[key]))
    ]
    assert not mismatched, mismatched


@pytest.mark.parametrize("code", UI_CODES)
def test_catalog_names_every_shipped_language(code):
    catalog = _catalog(code)
    for name in UI_CODES:
        assert catalog[f"lang.{name}"].strip(), (code, name)


@pytest.mark.parametrize("code", COMMUNITY_CODES)
def test_community_catalog_is_translated_not_copied(code):
    en = _catalog("en")
    other = _catalog(code)
    same = [key for key in en if en[key] == other[key]]
    # Brand names, commands and bare technical tokens may stay as they are;
    # prose must not. Under a tenth of the strings may match English.
    assert len(same) / len(en) < 0.10, same[:25]


@pytest.mark.parametrize("code", UI_CODES)
def test_screen_reader_strings_keep_their_semantic_tags(code):
    on = i18n.t("tui.a11y.on", lang=code)
    for tag in SR_TAGS:
        assert tag in on, (code, tag)
    assert "/a11y" in i18n.t("tui.a11y.usage", lang=code)


# ------------------------------------------------ language detection (i18n) ---

@pytest.mark.parametrize("code", UI_CODES)
def test_every_code_round_trips_through_normalize_and_validate(code):
    assert i18n.normalize_lang(code) == code
    assert i18n.is_valid_lang(code) is True
    assert i18n.t("common.ok", lang=code)


@pytest.mark.parametrize("raw,code", [
    ("pt_BR", "pt-br"), ("pt-BR", "pt-br"), ("pt", "pt-br"),
    ("zh-CN", "zh"), ("zh-Hans", "zh"), ("ja-JP", "ja"),
    ("fr-FR", "fr"), ("de-DE", "de"), ("Deutsch", "de"),
    ("Fran\u00e7ais", "fr"), ("\u65e5\u672c\u8a9e", "ja"),
    ("\u4e2d\u6587", "zh"), ("Portugu\u00eas", "pt-br"),
])
def test_region_tags_and_native_names_resolve(raw, code):
    assert i18n.normalize_lang(raw) == code
    assert i18n.is_valid_lang(raw) is True


def test_unknown_languages_stay_invalid_and_fall_back_to_english():
    assert i18n.is_valid_lang("klingon") is False
    assert i18n.normalize_lang("klingon") == "en"


def test_config_language_accepts_region_tags(monkeypatch):
    monkeypatch.delenv("PEDACITO_LANG", raising=False)
    monkeypatch.setenv("PEDACITO_LANGUAGE", "pt_BR")
    cfg = config_mod.load(use_env=True, require_hardware=False,
                          warn_budgets=False)
    assert cfg.language == "pt-br"


# --------------------------------------------------- high-contrast themes ---

def _luminance(hex_color: str) -> float:
    channels = []
    for value in themes.hex_to_rgb(hex_color):
        c = value / 255
        channels.append(c / 12.92 if c <= 0.03928
                        else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast_ratio(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


_TEXT_TOKENS = ("text", "muted", "accent", "success", "warning", "danger")
_SURFACES = ("bg", "surface", "surface_alt")


@pytest.mark.parametrize("name", HC_THEMES)
def test_high_contrast_theme_is_a_complete_palette(name):
    tokens = themes.BUILTIN_THEMES[name]
    assert set(tokens) == set(themes.THEME_KEYS)
    assert name in config_mod._ENUM_FIELDS["gui_theme"]


@pytest.mark.parametrize("name", HC_THEMES)
def test_high_contrast_text_meets_wcag_aaa_on_every_surface(name):
    tokens = themes.BUILTIN_THEMES[name]
    for token in _TEXT_TOKENS:
        for surface in _SURFACES:
            ratio = contrast_ratio(tokens[token], tokens[surface])
            assert ratio >= 7.0, (name, token, surface, round(ratio, 2))


@pytest.mark.parametrize("name", HC_THEMES)
def test_high_contrast_borders_stay_visible(name):
    tokens = themes.BUILTIN_THEMES[name]
    assert contrast_ratio(tokens["border"], tokens["bg"]) >= 3.0


@pytest.mark.parametrize("name", HC_THEMES)
def test_high_contrast_css_block_mirrors_the_engine_palette(name):
    css = "\n".join(
        p.read_text(encoding="utf-8")
        for p in ([STATIC / "app.css"] + sorted((STATIC / "styles").glob("*.css")))
    )
    block = re.search(r'html\[data-theme="%s"\] \{(.*?)\n\}' % name, css, re.S)
    assert block, name
    props = dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})",
                            block.group(1)))
    tokens = themes.BUILTIN_THEMES[name]
    assert props["bg"] == tokens["bg"]
    assert props["panel"] == tokens["surface"]
    assert props["panel2"] == tokens["surface_alt"]
    assert props["text"] == tokens["text"]
    assert props["muted"] == tokens["muted"]
    assert props["accent"] == tokens["accent"]
    assert props["line"] == tokens["border"]
    assert props["ok"] == tokens["success"]
    assert props["warn"] == tokens["warning"]
    assert props["err"] == tokens["danger"]


@pytest.mark.parametrize("name", HC_THEMES)
def test_high_contrast_scheme_is_wired_into_the_gui_lists(name):
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    theme = (STATIC / "theme.js").read_text(encoding="utf-8")
    assert f"'{name}'" in app
    assert f"'{name}'" in theme
    assert re.search(r"\b" + name + r":\s*\{\s*label:", app)


# ------------------------------------------- screen-reader detection (env) ---

@pytest.mark.parametrize("environ,expected", [
    ({"ACCESSIBLE": "1"}, True),
    ({"PEDACITO_SCREEN_READER": "1"}, True),
    ({"PEDACITO_SCREEN_READER": "On"}, True),
    ({"ACCESSIBLE": "0"}, False),
    ({"PEDACITO_SCREEN_READER": "no"}, False),
    ({}, False),
])
def test_screen_reader_environment_detection(environ, expected):
    assert screen_reader_requested(Config(), environ=environ) is expected


def test_screen_reader_config_flag_is_a_plain_bool():
    cfg = Config()
    assert cfg.screen_reader_mode is False
    cfg.screen_reader_mode = True
    assert screen_reader_requested(cfg, environ={}) is True


def test_screen_reader_mode_is_not_a_trust_gated_field():
    assert "screen_reader_mode" not in config_mod.EXEC_FIELDS


def test_screen_reader_config_field_loads_from_its_env_var(monkeypatch):
    monkeypatch.setenv("PEDACITO_SCREEN_READER_MODE", "1")
    cfg = config_mod.load(use_env=True, require_hardware=False,
                          warn_budgets=False)
    assert cfg.screen_reader_mode is True


def test_tui_screen_reader_flag_parses():
    parser = cli.build_parser("en")
    assert parser.parse_args(["tui", "--screen-reader"]).screen_reader is True
    assert parser.parse_args(["tui"]).screen_reader is False


# ----------------------------------------------- linear output (rendering) ---

def test_linear_rows_are_tagged_and_free_of_box_art():
    rows = sr_rows("TOOL", "[1] \u2713 read_file\n    \u2502 first line\n"
                           "\u2500\u2500\u2500")
    assert rows == ["[TOOL] [1] ok read_file",
                    "[TOOL]     | first line",
                    "[TOOL] ---"]


def test_rows_are_classified_by_kind_and_text():
    assert sr_tag("tool_card", "__TOOL_CARD__:3") == "TOOL"
    assert sr_tag("diff", "+added line") == "DIFF"
    assert sr_tag("activity", "[Permission Required: shell]") == "PERMISSION"
    assert sr_tag("receipt", "permission: allowed once") == "PERMISSION"
    assert sr_tag("error", "boom") == "ERROR"
    assert sr_tag("assistant", "Here is the fix.") == "ANSWER"
    assert sr_tag("system", "Theme: nord (saved)") == "STATUS"


def test_linear_rows_encode_on_a_cp1252_console():
    line = sr_rows("STATUS", "caf\u00e9 \u2192 ok \U0001F600 \u4e2d", "cp1252")[0]
    assert "\U0001F600" not in line and "\u4e2d" not in line
    assert "caf\u00e9" in line and "->" in line
    line.encode("cp1252")
    assert sr_encode("plain", "no-such-codec") == "plain"


def test_screen_reader_session_prints_no_frame_and_no_ansi(tmp_path):
    out = io.StringIO()
    code = run_tui(tmp_path, Config(check_for_updates=False), headless=True,
                   screen_reader=True, stdin=io.StringIO("/help\n/quit\n"),
                   stdout=out)
    assert code == 0
    text = out.getvalue()
    assert "\x1b" not in text
    assert "TRANSCRIPT" not in text
    assert not re.search(r"[\u2500-\u257f]", text)
    assert "[STATUS] \u00bb /help" in text
    assert "[STATUS] Goodbye." in text


def test_screen_reader_session_writes_cp1252_without_raising(tmp_path):
    buf = io.BytesIO()
    out = io.TextIOWrapper(buf, encoding="cp1252", write_through=True)
    code = run_tui(tmp_path, Config(check_for_updates=False), headless=True,
                   screen_reader=True, stdin=io.StringIO("/\U0001F600\n/quit\n"),
                   stdout=out)
    assert code == 0
    out.flush()
    text = buf.getvalue().decode("cp1252")
    assert "[ERROR] Unknown command" in text


def test_a11y_command_toggles_linear_output_mid_session(tmp_path):
    out = io.StringIO()
    run_tui(tmp_path, Config(check_for_updates=False), headless=True,
            screen_reader=False,
            stdin=io.StringIO("/a11y\n/help\n/a11y off\n/quit\n"), stdout=out)
    text = out.getvalue()
    on_at = text.index("[STATUS] Screen-reader mode on:")
    off_at = text.index("Screen-reader mode off:")
    assert "TRANSCRIPT" not in text[on_at:off_at]
    assert "TRANSCRIPT" not in text             # headless never repaints a frame
    assert "[STATUS]" not in text[off_at:]      # linear tags stop after /a11y off


def test_a11y_status_and_usage_errors(tmp_path):
    out = io.StringIO()
    run_tui(tmp_path, Config(check_for_updates=False), headless=True,
            screen_reader=True,
            stdin=io.StringIO("/a11y status\n/a11y maybe\n/quit\n"), stdout=out)
    text = out.getvalue()
    assert "[STATUS] Screen-reader mode is on." in text
    assert "[ERROR] Usage: /a11y [on|off]" in text


def test_screen_reader_session_drops_colour_and_reads_the_environment(
        tmp_path, monkeypatch):
    monkeypatch.setenv("ACCESSIBLE", "1")
    session = TuiSession(tmp_path, Config(check_for_updates=False),
                         headless=False, color=True, width=100, height=28,
                         stdin=io.StringIO(""), stdout=io.StringIO())
    try:
        assert session.screen_reader is True
        assert session.headless is True
        assert session.interactive is False
        assert session.color is False
        assert session._style("text", "accent") == "text"
    finally:
        session.close()
