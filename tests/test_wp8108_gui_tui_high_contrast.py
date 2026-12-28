"""WP-8108: GUI preview/layout polish, the universal high-contrast toggle, and
the TUI daily-driver fixes.

Covers the WCAG AAA palette transform across every built-in theme and a
synthetic corpus of custom palettes, the shared persistence (themes.json and
`gui_high_contrast`), the GUI routes and static wiring, the sandboxed preview
storage shim, the headless TUI output and the `/theme`, `/btw`, `/tree`,
`/plan` and `/checkpoints` changes, and EN/ES parity for every new key.

Hermetic: the theme store and user config live in a temp directory and the GUI
server binds to loopback only.
"""
from __future__ import annotations

import http.client
import io
import json
import random
import re
import shutil
import subprocess
import sys
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import btw as btw_mod  # noqa: E402
from pedacito import checkpoints as checkpoints_mod  # noqa: E402
from pedacito import config as config_mod  # noqa: E402
from pedacito import config_editor  # noqa: E402
from pedacito import i18n, themes  # noqa: E402
from pedacito import sessions as sessions_mod  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.gui import core, server, settings_api  # noqa: E402
from pedacito.gui import settings as gui_settings  # noqa: E402
from pedacito.tui import TuiSession, run_tui  # noqa: E402
from pedacito.tui import commands as commands_mod  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "pedacito" / "gui" / "static"
LOCALES = ROOT / "pedacito" / "locales"
CODES = ("en", "es", "fr", "de", "pt-br", "ja", "zh")
TEXT_TOKENS = ("text", "muted", "accent", "success", "warning", "danger")
SURFACES = ("bg", "surface", "surface_alt")
AAA = 7.0
BORDER = 3.0


def _lum(hex_color: str) -> float:
    return themes.relative_luminance(hex_color)


def _ratio(a: str, b: str) -> float:
    return themes.contrast_ratio(a, b)


def _assert_aaa(tokens: dict, label: str) -> None:
    for token in TEXT_TOKENS:
        for surface in SURFACES:
            ratio = _ratio(tokens[token], tokens[surface])
            assert ratio >= AAA, (label, token, surface, round(ratio, 2))
    for surface in SURFACES:
        ratio = _ratio(tokens["border"], tokens[surface])
        assert ratio >= BORDER, (label, "border", surface, round(ratio, 2))


def _synthetic_palettes() -> list[tuple[str, dict]]:
    """Deterministic custom palettes: random hues and lightness across the
    whole range, plus the edge cases a hand-written theme tends to hit."""
    rng = random.Random(8108)
    out: list[tuple[str, dict]] = []
    for index in range(120):
        palette = {key: "#%06x" % rng.randrange(1 << 24) for key in themes.THEME_KEYS}
        out.append((f"random-{index}", palette))
    fixed = {
        "mid-gray": "#808080",
        "pure-red": "#ff0000",
        "pure-blue": "#0000ff",
        "pure-yellow": "#ffff00",
        "all-white": "#ffffff",
        "all-black": "#000000",
        "threshold-ish": "#777777",
        "shorthand": "#abc",
    }
    for name, value in fixed.items():
        out.append((name, {key: value for key in themes.THEME_KEYS}))
    mixed = dict(themes.BUILTIN_THEMES["slate"])
    mixed.update({"bg": "#7a7a7a", "surface": "#6e6e6e", "surface_alt": "#858585"})
    out.append(("grey-mid-surfaces", mixed))
    return out


# ----------------------------------------------------- palette transform ----

def test_relative_luminance_and_contrast_match_wcag_reference_points():
    assert _lum("#000000") == pytest.approx(0.0)
    assert _lum("#ffffff") == pytest.approx(1.0)
    assert _ratio("#000000", "#ffffff") == pytest.approx(21.0, abs=0.01)
    assert _ratio("#777777", "#777777") == pytest.approx(1.0)


@pytest.mark.parametrize("name", sorted(themes.BUILTIN_THEMES))
def test_every_builtin_theme_becomes_wcag_aaa_under_high_contrast(name):
    out = themes.to_high_contrast(themes.BUILTIN_THEMES[name])
    assert tuple(out) == themes.THEME_KEYS
    for key, value in out.items():
        assert re.fullmatch(r"#[0-9a-f]{6}", value), (name, key, value)
    _assert_aaa(out, name)


@pytest.mark.parametrize("label,palette", _synthetic_palettes(),
                         ids=lambda item: item if isinstance(item, str) else "")
def test_synthetic_custom_palettes_meet_wcag_aaa(label, palette):
    out = themes.to_high_contrast(palette)
    _assert_aaa(out, label)


@pytest.mark.parametrize("label,palette", _synthetic_palettes()[:40],
                         ids=lambda item: item if isinstance(item, str) else "")
def test_high_contrast_is_idempotent(label, palette):
    once = themes.to_high_contrast(palette)
    assert themes.to_high_contrast(once) == once, label


@pytest.mark.parametrize("name", ("high_contrast_dark", "high_contrast_light"))
def test_high_contrast_presets_are_already_compliant_and_unchanged(name):
    preset = themes.BUILTIN_THEMES[name]
    assert themes.to_high_contrast(preset) == preset


def test_polarity_comes_from_the_background_luminance():
    dark = themes.to_high_contrast(themes.BUILTIN_THEMES["nord"])
    light = themes.to_high_contrast(themes.BUILTIN_THEMES["daylight"])
    assert _lum(dark["bg"]) < 0.02 and _lum(dark["text"]) > 0.4
    assert _lum(light["bg"]) > 0.9 and _lum(light["text"]) < 0.1
    assert dark["bg"] != themes.BUILTIN_THEMES["nord"]["bg"]
    assert light["bg"] != themes.BUILTIN_THEMES["daylight"]["bg"]


def test_surfaces_move_toward_the_extreme_for_headroom():
    slate = themes.BUILTIN_THEMES["slate"]
    out = themes.to_high_contrast(slate)
    assert _lum(out["bg"]) < _lum(slate["bg"])
    assert _lum(out["surface"]) < _lum(slate["surface"])
    assert _lum(out["bg"]) < 0.005
    light = themes.to_high_contrast(themes.BUILTIN_THEMES["jazz_solo"])
    assert _lum(light["bg"]) > _lum(themes.BUILTIN_THEMES["jazz_solo"]["bg"])


def test_adjusted_accent_keeps_its_hue():
    accent = themes.BUILTIN_THEMES["slate"]["accent"]
    out = themes.to_high_contrast(themes.BUILTIN_THEMES["slate"])["accent"]
    import colorsys
    def hue(hex_color):
        r, g, b = (v / 255 for v in themes.hex_to_rgb(hex_color))
        return colorsys.rgb_to_hls(r, g, b)[0]
    assert abs(hue(out) - hue(accent)) < 0.02


def test_to_high_contrast_is_pure_and_validates_its_input():
    source = dict(themes.BUILTIN_THEMES["jazz_solo"])
    snapshot = dict(source)
    themes.to_high_contrast(source)
    assert source == snapshot
    with pytest.raises(ValueError, match="missing color token"):
        themes.to_high_contrast({"bg": "#000000"})


# ------------------------------------------------------------ persistence ----

@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "cfg" / "themes.json"
    monkeypatch.setattr(themes, "THEMES_FILE", path)
    user_config = tmp_path / "cfg" / "config.toml"
    monkeypatch.setattr(config_mod, "USER_CONFIG", user_config)
    # The GUI modules hold their own imported copy of the path.
    monkeypatch.setattr(core, "USER_CONFIG", user_config)
    monkeypatch.setattr(settings_api, "USER_CONFIG", user_config)
    monkeypatch.delenv("PEDACITO_THEMES_FILE", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    return path


def test_high_contrast_flag_round_trips_and_keeps_other_store_keys(store):
    assert themes.high_contrast_enabled() is False
    themes.save_custom_theme("keep-me", themes.BUILTIN_THEMES["nord"])
    themes.set_active_theme("keep-me")
    themes.set_high_contrast(True)
    data = json.loads(store.read_text(encoding="utf-8"))
    assert data["high_contrast"] is True
    assert data["active_theme"] == "keep-me"
    assert "keep-me" in data["custom_themes"]
    themes.save_custom_theme("second", themes.BUILTIN_THEMES["slate"])
    assert themes.high_contrast_enabled() is True
    themes.set_high_contrast(False)
    assert themes.high_contrast_enabled() is False


@pytest.mark.parametrize("name", sorted(themes.BUILTIN_THEMES))
def test_get_active_theme_applies_the_transform_when_the_flag_is_on(store, name):
    themes.set_active_theme(name)
    assert themes.get_active_theme() == themes.BUILTIN_THEMES[name]
    themes.set_high_contrast(True)
    assert themes.get_active_theme() == themes.to_high_contrast(
        themes.BUILTIN_THEMES[name])


def test_user_toggle_writes_config_and_the_shared_flag(store):
    themes.set_user_high_contrast(True)
    cfg_text = config_mod.USER_CONFIG.read_text(encoding="utf-8")
    assert re.search(r"^gui_high_contrast\s*=\s*true", cfg_text, re.M)
    assert themes.high_contrast_enabled() is True
    themes.set_user_high_contrast(False)
    cfg_text = config_mod.USER_CONFIG.read_text(encoding="utf-8")
    assert re.search(r"^gui_high_contrast\s*=\s*false", cfg_text, re.M)
    assert themes.high_contrast_enabled() is False


def test_gui_high_contrast_is_a_config_bool_with_a_settings_entry():
    assert Config().gui_high_contrast is False
    assert "gui_high_contrast" in config_mod.TEMPLATE
    item = next(i for i in gui_settings.schema() if i["name"] == "gui_high_contrast")
    assert item["type"] == "bool"
    assert item["default"] is False
    assert "High Contrast" in item["label"]


# ---------------------------------------------------------------- GUI API ----

class _Http:
    def __init__(self, port: int):
        self.port = port

    def req(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        merged = {"Content-Type": "application/json"}
        merged.update(headers or {})
        data = json.dumps(body) if body is not None else None
        conn.request(method, path, body=data, headers=merged)
        response = conn.getresponse()
        payload = response.read()
        result = (response.status, dict(response.getheaders()), payload)
        conn.close()
        return result

    def get(self, path: str):
        status, headers, payload = self.req("GET", path)
        return status, json.loads(payload or b"{}")

    def post(self, path: str, body=None):
        status, headers, payload = self.req("POST", path, body or {})
        return status, json.loads(payload or b"{}")


@pytest.fixture
def gui(store, tmp_path):
    core.STATE.__init__()
    core.STATE.root = tmp_path / "project"
    core.STATE.root.mkdir()
    srv = server.create_server(0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield _Http(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)
        core.STATE.__init__()


def test_api_toggle_returns_the_high_contrast_palette_for_the_active_theme(gui):
    status, body = gui.post("/api/themes/select", {"name": "nord"})
    assert status == 200 and body["active_theme"] == "nord"
    status, body = gui.post("/api/themes/high-contrast", {"on": True})
    assert status == 200
    assert body["high_contrast"] is True
    tokens = body["high_contrast_tokens"]
    assert tokens["nord"] == themes.to_high_contrast(themes.BUILTIN_THEMES["nord"])
    assert set(config_mod._ENUM_FIELDS["gui_theme"]) <= set(tokens)
    for name, palette in tokens.items():
        _assert_aaa(palette, name)
    assert gui.get("/api/state")[1]["gui_high_contrast"] is True
    assert themes.high_contrast_enabled() is True
    assert re.search(r"^gui_high_contrast\s*=\s*true",
                     config_mod.USER_CONFIG.read_text(encoding="utf-8"), re.M)

    status, body = gui.post("/api/themes/high-contrast", {"on": False})
    assert status == 200 and body["high_contrast"] is False
    assert body["high_contrast_tokens"] is None
    assert themes.high_contrast_enabled() is False


def test_api_toggle_rejects_a_non_boolean(gui):
    status, body = gui.post("/api/themes/high-contrast", {"on": "yes"})
    assert status == 400
    assert "true or false" in body.get("detail", "")
    assert themes.high_contrast_enabled() is False


# ------------------------------------------- UTF-8 BOM configs (Windows) ----

_BOM_CONFIG = (
    "[universal]\n"
    'gui_theme = "jazz_solo"\n'
    "# gui_high_contrast = false\n"
)


def test_validate_text_and_set_values_accept_a_utf8_bom():
    text = "\ufeff" + _BOM_CONFIG
    flat, _profiles = config_editor.validate_text(text)
    assert flat["gui_theme"] == "jazz_solo"
    new = config_editor.set_values(text, {"gui_high_contrast": True})
    assert not new.startswith("\ufeff")
    data = tomllib.loads(new)
    assert data["universal"]["gui_theme"] == "jazz_solo"
    assert data["universal"]["gui_high_contrast"] is True


def test_api_high_contrast_toggle_survives_a_bom_prefixed_config(gui):
    path = config_mod.USER_CONFIG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xef\xbb\xbf" + _BOM_CONFIG.encode("utf-8"))

    status, body = gui.post("/api/themes/high-contrast", {"enabled": True})
    assert status == 200, body
    assert body["high_contrast"] is True
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    data = tomllib.loads(text)
    assert data["universal"]["gui_theme"] == "jazz_solo"
    assert data["universal"]["gui_high_contrast"] is True
    assert re.search(r"^gui_high_contrast\s*=\s*true", text, re.M)
    assert themes.high_contrast_enabled() is True

    status, body = gui.post("/api/themes/high-contrast", {"enabled": False})
    assert status == 200, body
    assert body["high_contrast"] is False
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8")
    data = tomllib.loads(text)
    assert data["universal"]["gui_theme"] == "jazz_solo"
    assert data["universal"]["gui_high_contrast"] is False
    assert re.search(r"^gui_high_contrast\s*=\s*false", text, re.M)
    assert themes.high_contrast_enabled() is False


def test_saved_gui_scheme_is_mirrored_into_themes_json_and_reported(gui):
    status, _body = gui.post("/api/settings/theme", {"gui_theme": "nord"})
    assert status == 200
    assert themes.get_active_theme_name() == "nord"
    body = gui.get("/api/themes")[1]
    assert body["gui_theme"] == "nord"
    assert body["active_theme"] == "nord"


def test_gui_theme_stays_the_label_source_when_the_tui_picks_another(gui):
    gui.post("/api/settings/theme", {"gui_theme": "nord"})
    themes.set_active_theme("midnight")
    body = gui.get("/api/themes")[1]
    assert body["active_theme"] == "midnight"
    assert body["gui_theme"] == "nord"


def test_index_page_paints_the_high_contrast_attribute_before_polling(gui):
    gui.post("/api/themes/high-contrast", {"on": True})
    status, headers, payload = gui.req("GET", "/")
    assert status == 200
    assert b'data-high-contrast="true"' in payload


def test_runner_preview_answers_the_opaque_origin_for_module_scripts(gui):
    (core.STATE.root / "index.html").write_text(
        '<!doctype html><html><head></head><body>'
        '<script type="module" src="app.js"></script></body></html>',
        encoding="utf-8")
    (core.STATE.root / "app.js").write_text("export const x = 1;\n",
                                            encoding="utf-8")
    status, headers, payload = gui.req(
        "GET", "/api/runner/preview/app.js", headers={"Origin": "null"})
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == "null"
    assert "javascript" in headers.get("Content-Type", "")
    assert b"export const x" in payload


def test_preview_html_gets_the_storage_shim_inside_head(gui):
    (core.STATE.root / "index.html").write_text(
        '<!doctype html><html><head><title>t</title></head><body>'
        '<p>hi</p></body></html>', encoding="utf-8")
    status, headers, payload = gui.req(
        "GET", "/api/runner/preview/index.html", headers={"Origin": "null"})
    assert status == 200
    text = payload.decode("utf-8")
    assert "localStorage" in text and "sessionStorage" in text
    assert text.index("<head>") < text.index("<script>(function(){function mem")
    assert text.index("<script>(function(){function mem") < text.index("<title>")
    assert int(headers["Content-Length"]) == len(payload)
    assert "<p>hi</p>" in text


def test_non_html_assets_are_never_rewritten(gui):
    (core.STATE.root / "data.json").write_text('{"a": 1}', encoding="utf-8")
    status, headers, payload = gui.req(
        "GET", "/api/runner/preview/data.json", headers={"Origin": "null"})
    assert status == 200 and payload == b'{"a": 1}'


def test_storage_shim_placement_follows_the_document_head():
    html = b"<!doctype html><html><body>x</body></html>"
    out = server._with_storage_shim(html)
    assert out.startswith(b"<!doctype html>")
    assert out.index(b"<!doctype html>") < out.index(b"<script>")
    bare = server._with_storage_shim(b"<p>no head</p>")
    assert bare.startswith(b"<script>") and bare.endswith(b"<p>no head</p>")


def _node() -> str | None:
    return shutil.which("node")


@pytest.mark.skipif(_node() is None, reason="node is needed to run the shim")
def test_storage_shim_survives_a_refusing_localstorage_in_node():
    shim = server.PREVIEW_STORAGE_SHIM
    body = shim[len("<script>"):-len("</script>")]
    program = (
        "const shim = process.argv[1];"
        "const fake = { get localStorage(){ throw new Error('SecurityError'); },"
        " get sessionStorage(){ throw new Error('SecurityError'); } };"
        "global.window = fake;"
        "new Function(shim)();"
        "const ls = window.localStorage;"
        "ls.setItem('k', 1); if (ls.getItem('k') !== '1') process.exit(3);"
        "if (ls.length !== 1 || ls.key(0) !== 'k') process.exit(4);"
        "ls.removeItem('k'); if (ls.getItem('k') !== null) process.exit(5);"
        "window.sessionStorage.setItem('a','b');"
        "if (window.sessionStorage.getItem('a') !== 'b') process.exit(6);"
    )
    proc = subprocess.run([_node(), "-e", program, body],
                          capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")


# ------------------------------------------------------------- static GUI ----

def test_security_notice_is_capped_and_clears_the_composer_footer():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    notice = re.search(r"#securityNotice \{(.*?)\}", css, re.S).group(1)
    assert "max-height: 30vh" in notice
    assert "overflow: auto" in notice
    notice_z = int(re.search(r"z-index: (\d+)", notice).group(1))
    composer = re.search(r"#composerBtns \{(.*?)\}", css, re.S).group(1)
    footer = re.search(r"#telemetryBar \{(.*?)\}", css, re.S).group(1)
    composer_z = int(re.search(r"z-index: (\d+)", composer).group(1))
    assert composer_z > notice_z
    assert "position: relative" in footer


def test_workspace_opens_with_a_progressive_state_not_no_project():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "statusLoaded: false" in app
    assert "S.statusLoaded = true" in app
    assert "gui.opening_workspace" in app
    assert "gui.indexing_files" in app
    assert app.index("!S.statusLoaded ? html`<span class=\"chip\" id=\"workspaceChip\"") \
        < app.index("!s.root ? html`<span class=\"chip\" id=\"workspaceChip\"")


def test_high_contrast_is_wired_through_app_settings_and_css():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    settings_js = (STATIC / "settings.js").read_text(encoding="utf-8")
    # WP-9900B Slice 2B: the high-contrast checkbox lives in the Essential
    # settings module now; settings.js keeps the advanced-header label.
    essential_js = (STATIC / "views"
                    / "settings_essential.js").read_text(encoding="utf-8")
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert "/api/themes/high-contrast" in app
    assert "function applyHighContrast" in app
    assert "data-high-contrast" in app
    assert "PDC.setHighContrast" in app
    assert "PDC.setHighContrast" in essential_js
    assert "settings.high_contrast" in settings_js
    assert "gui.theme.high_contrast" in app
    block = css[css.index('html[data-high-contrast="true"] *,'):]
    assert "background-image: none !important" in block
    assert "outline: 2px solid var(--accent) !important" in block
    assert "--accent-soft" in css and "data-high-contrast" in css


def test_theme_manager_active_label_reads_the_css_scheme_first():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "isCssScheme(initial.gui_theme)" in app
    assert "const activeName = st.mode === 'css' && st.cssActive" in app
    assert "isCssScheme(payload.gui_theme)" in app


# ------------------------------------------------------------------ TUI ----

def _run(tmp_path, script: str, cfg=None, **kwargs) -> str:
    out = io.StringIO()
    run_tui(tmp_path, cfg or Config(check_for_updates=False), headless=True,
            stdin=io.StringIO(script), stdout=out, **kwargs)
    return out.getvalue()


def test_theme_high_contrast_command_toggles_the_shared_flag(tmp_path, store):
    text = _run(tmp_path, "/theme high-contrast on\n/theme high-contrast\n"
                          "/theme high-contrast off\n/quit\n")
    assert "High contrast: on." in text
    assert "High contrast: off." in text
    assert themes.high_contrast_enabled() is False
    assert re.search(r"^gui_high_contrast\s*=\s*false",
                     config_mod.USER_CONFIG.read_text(encoding="utf-8"), re.M)


def test_theme_high_contrast_applies_to_the_tui_palette(tmp_path, store):
    _run(tmp_path, "/theme nord\n/theme high-contrast on\n/quit\n")
    assert themes.get_active_theme(tmp_path) == themes.to_high_contrast(
        themes.BUILTIN_THEMES["nord"])
    session = TuiSession(tmp_path, Config(check_for_updates=False),
                         headless=True, stdout=io.StringIO())
    try:
        assert session.theme == themes.to_high_contrast(
            themes.BUILTIN_THEMES["nord"])
    finally:
        session.close()


def test_theme_high_contrast_rejects_bad_arguments_and_lists_state(tmp_path, store):
    text = _run(tmp_path, "/theme\n/theme high-contrast maybe\n/quit\n")
    assert "High contrast: off." in text
    assert "Usage: /theme high-contrast [on|off]" in text


def test_a11y_status_links_to_the_high_contrast_toggle(tmp_path, store):
    text = _run(tmp_path, "/a11y status\n/quit\n", )
    assert "/theme high-contrast" in text


def test_headless_prints_each_row_once_not_a_repainted_frame(tmp_path, store):
    text = _run(tmp_path, "/help\n/status\n/quit\n")
    assert text.count("system: Pedacito TUI commands") == 1
    assert "Pedacito TUI telemetry" in text
    assert not re.search(r"[\u2500-\u257f]", text)
    assert "pdc tui (default) >" not in text


def test_headless_telemetry_line_is_written_only_when_it_changes(tmp_path, store):
    text = _run(tmp_path, "/status\n/status\n/quit\n")
    assert text.count("telemetry: ") == 1


def test_btw_in_headless_writes_a_btw_block_outside_the_transcript(
        tmp_path, store, monkeypatch):
    monkeypatch.setattr(btw_mod, "ask_btw", lambda *a, **k: SimpleNamespace(
        ok=True, answer="forty-two", error=""))
    out = io.StringIO()
    session = TuiSession(tmp_path, Config(check_for_updates=False),
                         headless=True, stdin=io.StringIO("/btw what is it?\n/quit\n"),
                         stdout=out)
    try:
        session.run()
        rows = [text for _kind, text in session.transcript]
    finally:
        session.close()
    text = out.getvalue()
    assert "[BTW] question: what is it?" in text
    assert "[BTW] answer: forty-two" in text
    assert not any("forty-two" in row for row in rows)


def test_btw_block_is_linear_in_screen_reader_mode(tmp_path, store, monkeypatch):
    monkeypatch.setattr(btw_mod, "ask_btw", lambda *a, **k: SimpleNamespace(
        ok=True, answer="ok", error=""))
    text = _run(tmp_path, "/btw ping\n/quit\n", screen_reader=True)
    assert "[BTW] answer: ok" in text
    assert "\x1b" not in text


def test_tree_lists_markdown_session_records_beside_the_store(tmp_path, store):
    session_dir = sessions_mod.session_dir(tmp_path)
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "20260101-120000.md").write_text(
        "# session\n", encoding="utf-8")
    text = _run(tmp_path, "/tree\n/quit\n")
    assert "Markdown session records (1)" in text
    assert "20260101-120000" in text
    shown = _run(tmp_path, "/tree 20260101-120000\n/quit\n")
    assert "has markdown records only" in shown


def test_plan_goal_drops_completed_scaffold_and_restores_the_mode(
        tmp_path, store, monkeypatch):
    from test_tui import FakeClient
    plans = tmp_path / ".pedacito" / "plans"
    plans.mkdir(parents=True)
    previous = plans / "previous.md"
    previous.write_text("# Plan\n\n- [x] Scaffold package\n- [ ] Old item\n",
                        encoding="utf-8")
    monkeypatch.setattr(commands_mod.loop, "generate_tasks",
                        lambda *a, **k: ["Scaffold package", "Write tests"])
    monkeypatch.setattr(commands_mod.roles_mod, "client_for",
                        lambda cfg, role, client: client)
    cfg = Config(check_for_updates=False)
    cfg.permission_mode = "ask"
    session = TuiSession(tmp_path, cfg, client=FakeClient(), headless=True,
                         stdin=io.StringIO(""), stdout=io.StringIO())
    try:
        monkeypatch.setattr(session, "_ensure_backend",
                            lambda: (FakeClient(), None, None))
        monkeypatch.setattr(session, "_refresh_warmup", lambda client: None)
        session._active_plan_path = previous
        session.handle_line("/plan build the widget")
        created = session._active_plan_path
        assert created != previous and created.parent == plans
        body = created.read_text(encoding="utf-8")
        assert "- [ ] Write tests" in body
        assert "Scaffold package" not in body
        assert cfg.permission_mode == "ask"
        text = "\n".join(text for _k, text in session.transcript)
        assert "Dropped 1 completed scaffold task" in text
        assert "restored to ask" in text
    finally:
        session.close()


def test_restore_after_plan_only_acts_while_plan_mode_is_active(tmp_path, store):
    cfg = Config(check_for_updates=False)
    session = TuiSession(tmp_path, cfg, headless=True, stdout=io.StringIO())
    try:
        cfg.permission_mode = "ask"
        session._restore_mode_after_plan("workspace-write")
        assert cfg.permission_mode == "ask"
        cfg.permission_mode = "plan"
        session._restore_mode_after_plan("workspace-write")
        assert cfg.permission_mode == "workspace-write"
    finally:
        session.close()


def test_checkpoints_paginate_to_ten_with_a_summary_and_all_flag(
        tmp_path, monkeypatch):
    entries = [{"id": f"cp-{i}"} for i in range(25)]
    monkeypatch.setattr(checkpoints_mod, "list_checkpoints",
                        lambda root: entries)
    monkeypatch.setattr(checkpoints_mod, "render_list",
                        lambda root, limit=0: f"rows limit={limit}")
    default = _run(tmp_path, "/checkpoints\n/quit\n")
    assert "Showing the last 10 of 25 checkpoints" in default
    assert "rows limit=10" in default
    everything = _run(tmp_path, "/checkpoints --all\n/quit\n")
    assert "Showing all 25 checkpoints." in everything
    assert "rows limit=0" in everything
    five = _run(tmp_path, "/checkpoints 5\n/quit\n")
    assert "Showing the last 5 of 25 checkpoints" in five
    assert "rows limit=5" in five


def test_help_lists_the_new_theme_and_checkpoint_forms():
    from pedacito.tui import commands
    assert "/theme high-contrast [on|off]" in commands.HELP_TEXT
    assert "/theme high-contrast [on|off]" in commands.HELP_TEXT_ES
    assert "/checkpoints [N|--all]" in commands.HELP_TEXT
    assert "/checkpoints [N|--all]" in commands.HELP_TEXT_ES


# ------------------------------------------------------------ locale parity ---

NEW_KEYS = (
    "tui.theme.hc_on", "tui.theme.hc_off", "tui.theme.hc_usage",
    "tui.theme.hc_save_failed", "tui.a11y.hc_link", "tui.btw.question",
    "tui.btw.answer", "tui.tree.markdown_only", "tui.tree.markdown_header",
    "tui.tree.markdown_more", "tui.plan.scaffold_dropped", "tui.plan.restored",
    "tui.checkpoints.summary", "tui.checkpoints.summary_all",
    "gui.opening_workspace", "gui.indexing_files", "gui.theme.high_contrast",
    "settings.high_contrast", "settings.high_contrast_hint",
    "settings.high_contrast_on", "settings.high_contrast_off",
    "settings.high_contrast_failed",
)
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def _catalog(code: str) -> dict:
    return json.loads((LOCALES / f"{code}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("code", CODES)
def test_new_wp8108_keys_exist_in_every_catalog_with_matching_placeholders(code):
    en = _catalog("en")
    other = _catalog(code)
    for key in NEW_KEYS:
        assert key in other, (code, key)
        assert other[key].strip(), (code, key)
        assert sorted(set(_PLACEHOLDER.findall(en[key]))) == \
            sorted(set(_PLACEHOLDER.findall(other[key]))), (code, key)


def test_spanish_and_english_differ_for_every_new_key():
    en = _catalog("en")
    es = _catalog("es")
    for key in NEW_KEYS:
        assert es[key] != en[key], key


def test_new_keys_resolve_through_i18n_in_spanish():
    assert "contraste" in i18n.t("tui.theme.hc_on", lang="es").lower()
    assert "pregunta" in i18n.t("tui.btw.question", lang="es", text="x")
    assert "Usage" not in i18n.t("tui.theme.hc_usage", lang="es")
